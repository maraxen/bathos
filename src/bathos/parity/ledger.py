"""Append-only, hash-chained parity ledger (spec 261123 WP02, debt #1474).

The ledger lives inside the resolved parity store, never in a bathos catalog:

    <store>/ledger/entry_<entry_id>.parquet

Storage is the landed :class:`bathos.ledger.AppendOnlyLedger` fragment writer,
used with ``exclusive=True`` so an entry id can never be overwritten. The warm
DuckDB tier and the runlog path are deliberately not used: a parity store is not
a catalog, and ``append_record`` would route writes through the catalog's writers
lock and mode flag (see ``bathos/runlog/emit.py``), not the store.

Entry ids are zero-padded sequence numbers (``000000000001``), so lexical order is
append order and an id doubles as the ledger high-water mark (spec §3.11).

Each entry stores ``prev_hash`` (the ``entry_hash`` of its predecessor, all zeros
for the first) and its own ``entry_hash`` (sha256 over its canonical JSON without
``entry_hash``). :func:`verify_chain` walks the entries in order and reports the first
failing entry and why. What it catches, and what it does not:

- An edit that keeps the stored ``entry_hash`` is named at that entry (its hash no longer
  matches its content).
- An edit that also recomputes that entry's ``entry_hash`` passes its own check. It is caught
  at the next entry, by ``prev_hash`` mismatch, and the verdict names that next entry.
- A recomputed tail, or a truncated tail, is not caught without an external anchor of the
  tail hash. The chain is tamper-evident in the middle, not against rewriting the end.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import threading
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from bathos.ledger import AppendOnlyLedger
from bathos.parity.schema import canonical_json
from bathos.parity.store import ParityStore, atomic_write_json

LEDGER_DIRNAME = "ledger"
FRAGMENT_PREFIX = "entry"
GENESIS_HASH = "0" * 64
ID_WIDTH = 12
MAX_APPEND_ATTEMPTS = 1000

KIND_DECLARATION = "declaration"
KIND_REGISTRATION = "registration"

_COLUMNS: tuple[str, ...] = (
    "entry_id",
    "kind",
    "record_id",
    "declaration_sha256",
    "supersedes",
    "pair_key",
    "payload",
    "appended_at",
    "prev_hash",
    "entry_hash",
)

_SCHEMA = pa.schema([pa.field(c, pa.string()) for c in _COLUMNS])


class ParityLedgerError(RuntimeError):
    """Raised when the parity ledger cannot be appended to or read safely."""


class ParityLedgerAppendError(ParityLedgerError):
    """Raised when an append cannot claim a free entry id."""


class ParityLedgerTamperedError(ParityLedgerError):
    """Raised by operations that refuse to mutate an existing entry."""


@dataclass(frozen=True)
class ParityLedgerEntry:
    """One ledger entry; every field is a string so the Parquet schema is flat."""

    entry_id: str
    kind: str
    record_id: str
    declaration_sha256: str
    supersedes: str
    pair_key: str
    payload: str
    appended_at: str
    prev_hash: str
    entry_hash: str


@dataclass(frozen=True)
class ChainVerdict:
    """Result of :func:`verify_chain`. ``first_broken`` names the entry that fails."""

    ok: bool
    entries_checked: int
    first_broken: str | None
    reason: str | None


def _no_warm_tier(_catalog_dir: Path | str) -> Any:
    raise ParityLedgerError("parity ledger has no warm tier; it is read from fragments only")


def _entry_from_values(values: Mapping[str, Any]) -> ParityLedgerEntry:
    return ParityLedgerEntry(**{c: str(values[c]) for c in _COLUMNS})


# The base fragment writer. Only the parity-specific pieces are declared here.
PARITY_LEDGER: AppendOnlyLedger[ParityLedgerEntry] = AppendOnlyLedger(
    table_name="parity_ledger",
    fragments_dirname=LEDGER_DIRNAME,
    fragment_prefix=FRAGMENT_PREFIX,
    pk_col="entry_id",
    order_col="entry_id",
    columns=_COLUMNS,
    fragment_schema=_SCHEMA,
    runlog_kind="parity.ledger.append",
    telemetry_prefix="parity_ledger",
    connect_fn=_no_warm_tier,
    record_from_values=_entry_from_values,
    append_event_fields=lambda e: {"entry_id": e.entry_id, "record_id": e.record_id},
)


def entry_hash_of(fields: dict[str, Any]) -> str:
    """sha256 over the canonical JSON of *fields* (which must not contain ``entry_hash``)."""
    body = {k: v for k, v in fields.items() if k != "entry_hash"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def format_entry_id(seq: int) -> str:
    """Return the zero-padded entry id for sequence number *seq* (1-based)."""
    return f"{seq:0{ID_WIDTH}d}"


def _ledger_dir(store_root: Path | str) -> Path:
    return Path(store_root) / LEDGER_DIRNAME


def _entry_path(store_root: Path | str, entry_id: str) -> Path:
    return _ledger_dir(store_root) / f"{FRAGMENT_PREFIX}_{entry_id}.parquet"


def _read_entry_file(path: Path) -> ParityLedgerEntry:
    tbl = pq.read_table(path)
    if tbl.num_rows != 1:
        raise ParityLedgerError(f"{path} must hold exactly one entry, found {tbl.num_rows}")
    pydict = tbl.to_pydict()
    return _entry_from_values({c: pydict[c][0] for c in _COLUMNS})


def _listed_ids(store_root: Path | str) -> list[str]:
    """Entry ids present on disk, ascending. Temp files are excluded."""
    d = _ledger_dir(store_root)
    if not d.is_dir():
        return []
    ids: list[str] = []
    for f in d.glob(f"{FRAGMENT_PREFIX}_*.parquet"):
        if f.name.endswith(".tmp.parquet"):
            continue
        candidate = f.name[len(FRAGMENT_PREFIX) + 1 : -len(".parquet")]
        if len(candidate) != ID_WIDTH or not candidate.isdigit():
            raise ParityLedgerError(
                f"stray file {f} in the parity ledger: expected entry_<{ID_WIDTH} digits>.parquet; "
                "move it out of the ledger directory"
            )
        ids.append(candidate)
    return sorted(ids)


def read_entries(store_root: Path | str, *, up_to: str | None = None) -> list[ParityLedgerEntry]:
    """Read entries in append order, stopping at the high-water mark *up_to* (inclusive).

    A corrupt file raises: unlike the base ``read_fragments``, this never skips an
    entry silently, because a skipped entry would hide a broken chain.
    """
    entries: list[ParityLedgerEntry] = []
    for entry_id in _listed_ids(store_root):
        if up_to is not None and entry_id > up_to:
            continue
        entries.append(_read_entry_file(_entry_path(store_root, entry_id)))
    return entries


def high_water_mark(store_root: Path | str) -> str | None:
    """Return the id of the newest entry, or ``None`` for an empty ledger."""
    ids = _listed_ids(store_root)
    return ids[-1] if ids else None


def latest_per_record(entries: Iterable[ParityLedgerEntry]) -> dict[str, ParityLedgerEntry]:
    """Fold-latest: the newest declaration entry for each ``record_id`` (append order decides)."""
    latest: dict[str, ParityLedgerEntry] = {}
    for e in entries:
        if e.kind != KIND_DECLARATION:
            continue
        cur = latest.get(e.record_id)
        if cur is None or e.entry_id > cur.entry_id:
            latest[e.record_id] = e
    return latest


def _ids_up_to_newest_first(store_root: Path | str, up_to: str) -> list[str]:
    """Entry ids at or below ``up_to``, newest first. Listing reads no entry file."""
    return [i for i in reversed(_listed_ids(store_root)) if i <= up_to]


def _read_entry_for_lookup(store_root: Path | str, entry_id: str) -> ParityLedgerEntry:
    """Read one entry for a lookup. Any failure (bad parquet, missing column) is a
    :class:`ParityLedgerError`, so a caller can record ``ledger_unreadable``."""
    try:
        return _read_entry_file(_entry_path(store_root, entry_id))
    except ParityLedgerError:
        raise
    except Exception as exc:
        raise ParityLedgerError(f"ledger entry {entry_id} is unreadable: {exc}") from exc


def find_declaration_entry(
    store_root: Path | str,
    record_id: str,
    declaration_sha256: str,
    *,
    up_to: str,
    check: Callable[[], None] | None = None,
) -> ParityLedgerEntry | None:
    """The declaration entry for ``(record_id, declaration_sha256)`` at or below ``up_to``.

    Newest first, stopping at the first match: a lookup reads only the entries newer than its
    match, not the whole ledger. Matching by sha rather than by latest is what makes a revert to
    an older version (v1, v2, back to v1) resolve to v1. ``check`` is called before each entry
    read; it may raise to stop the lookup (the run's deadline).
    """
    for entry_id in _ids_up_to_newest_first(store_root, up_to):
        if check is not None:
            check()
        entry = _read_entry_for_lookup(store_root, entry_id)
        if (
            entry.kind == KIND_DECLARATION
            and entry.record_id == record_id
            and entry.declaration_sha256 == declaration_sha256
        ):
            return entry
    return None


def has_record_entry(
    store_root: Path | str,
    record_id: str,
    *,
    up_to: str,
    check: Callable[[], None] | None = None,
) -> bool:
    """True when any declaration entry for ``record_id`` exists at or below ``up_to``."""
    for entry_id in _ids_up_to_newest_first(store_root, up_to):
        if check is not None:
            check()
        entry = _read_entry_for_lookup(store_root, entry_id)
        if entry.kind == KIND_DECLARATION and entry.record_id == record_id:
            return True
    return False


_retry_lock = threading.Lock()
_claim_retries = 0


def _note_claim_retry() -> None:
    global _claim_retries
    with _retry_lock:
        _claim_retries += 1


def claim_retry_count() -> int:
    """Number of times an append lost its id claim and retried (process-wide, for tests)."""
    with _retry_lock:
        return _claim_retries


def append_entry(
    store_root: Path | str,
    *,
    kind: str,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    supersedes: str = "",
) -> ParityLedgerEntry:
    """Append one hash-chained entry and return it.

    The entry id is claimed with an exclusive create (``os.link``). A second appender for the same
    id fails the link and re-reads the tail, so the chain does not fork. This is tested with
    threads on one host. It is not tested across hosts on network filesystems.
    """
    root = Path(store_root)
    for _ in range(MAX_APPEND_ATTEMPTS):
        tail = high_water_mark(root)
        seq = 1 if tail is None else int(tail) + 1
        prev_hash = GENESIS_HASH if tail is None else _read_entry_file(_entry_path(root, tail)).entry_hash
        fields: dict[str, Any] = {
            "entry_id": format_entry_id(seq),
            "kind": kind,
            "record_id": record_id,
            "declaration_sha256": declaration_sha256,
            "supersedes": supersedes,
            "pair_key": pair_key,
            "payload": canonical_json(payload),
            "appended_at": datetime.now(UTC).isoformat(),
            "prev_hash": prev_hash,
        }
        entry = ParityLedgerEntry(**fields, entry_hash=entry_hash_of(fields))
        try:
            PARITY_LEDGER.write_fragment(entry, root, exclusive=True)
        except FileExistsError:
            _note_claim_retry()
            continue
        return entry
    raise ParityLedgerAppendError(f"could not claim a free entry id under {root} after {MAX_APPEND_ATTEMPTS} tries")


def update_entry(store_root: Path | str, entry_id: str, **_changes: Any) -> None:
    """Refuse: parity ledger entries are immutable. Supersede with :func:`append_entry`."""
    raise ParityLedgerTamperedError(
        f"refusing to update ledger entry {entry_id} under {store_root}: entries are immutable; "
        "append a superseding entry instead"
    )


def delete_entry(store_root: Path | str, entry_id: str) -> None:
    """Refuse: parity ledger entries cannot be deleted through the API."""
    raise ParityLedgerTamperedError(
        f"refusing to delete ledger entry {entry_id} under {store_root}: entries are append-only"
    )


def verify_chain(store_root: Path | str, *, up_to: str | None = None) -> ChainVerdict:
    """Walk the ledger in id order and name the first entry that breaks the chain.

    Checks, per entry: the file parses, its id is the expected sequence number
    (a gap is a break at the missing id), its ``entry_hash`` matches its content,
    and its ``prev_hash`` equals the predecessor's ``entry_hash``.

    With ``up_to`` the walk stops at that id (inclusive), so an entry appended after a grade's
    high-water mark cannot break a replay of that grade.
    """
    ids = _listed_ids(store_root)
    if up_to is not None:
        ids = [i for i in ids if i <= up_to]
    expected_prev = GENESIS_HASH
    prev_id: str | None = None
    for seq, present in enumerate(ids, start=1):
        want = format_entry_id(seq)
        if present != want:
            return ChainVerdict(False, seq - 1, want, f"missing entry {want} (next on disk is {present})")
        try:
            entry = _read_entry_file(_entry_path(store_root, want))
        except Exception as exc:  # noqa: BLE001 - any unreadable entry is a broken link
            return ChainVerdict(False, seq - 1, want, f"unreadable entry: {exc}")
        if entry.entry_id != want:
            return ChainVerdict(
                False, seq - 1, want, f"file entry_{want} holds entry_id {entry.entry_id}"
            )
        if entry_hash_of(asdict(entry)) != entry.entry_hash:
            return ChainVerdict(False, seq - 1, want, "entry_hash does not match this entry's content")
        if entry.prev_hash != expected_prev:
            where = f"predecessor {prev_id}" if prev_id is not None else "the genesis hash"
            return ChainVerdict(
                False,
                seq - 1,
                want,
                f"prev_hash does not match the entry_hash of {where}; an earlier entry was edited, "
                "reordered or removed",
            )
        expected_prev = entry.entry_hash
        prev_id = want
    return ChainVerdict(True, len(ids), None, None)


# ---------------------------------------------------------------------------
# Comparator identity key and the store index (spec 3.17.1, WP02 step 3)
# ---------------------------------------------------------------------------

INDEX_FILENAME = "ledger_index.json"
INDEX_SCHEMA = 1


def pair_identity_key(declaration: Mapping[str, Any]) -> tuple[str, str, str]:
    """Comparator identity: (implementation.repo, primary reference kind, canonical identity).

    Moved unchanged from ``bathos.parity.grader._pair_identity_key`` so declare and the grader
    share one definition. An empty repo means "no pair" and counts as zero.
    """
    impl_repo = str(declaration.get("implementation", {}).get("repo", "")).strip()
    refs = declaration.get("reference", [])
    primary_ref = refs[0] if refs and isinstance(refs[0], Mapping) else {}
    ref_kind = str(primary_ref.get("kind", "")).strip()
    ref_identity = primary_ref.get("identity", {})
    ident_json = canonical_json(ref_identity) if isinstance(ref_identity, Mapping) else "{}"
    return (impl_repo, ref_kind, ident_json)


def pair_key_string(key: tuple[str, str, str]) -> str:
    """Canonical string form of a pair identity, used as the ledger ``pair_key`` and index key."""
    return canonical_json(list(key))


def _index_path(store_root: Path | str) -> Path:
    return Path(store_root) / INDEX_FILENAME


def _read_index(store_root: Path | str) -> dict[str, Any] | None:
    """Return the stored index, or ``None`` when it is missing, malformed or another schema."""
    path = _index_path(store_root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != INDEX_SCHEMA:
        return None
    if not isinstance(data.get("pairs"), dict):
        return None
    mark = data.get("high_water")
    if mark is not None and not isinstance(mark, str):
        return None
    return data


def _normalised(pairs: Mapping[str, Any]) -> dict[str, list[str]]:
    """Order-free form of a pairs mapping, for comparing a stored index with the ledger."""
    return {k: sorted(v) for k, v in pairs.items()}


def _fold_into_pairs(pairs: dict[str, list[str]], entries: Iterable[ParityLedgerEntry]) -> None:
    for e in entries:
        if e.kind != KIND_DECLARATION:
            continue
        bucket = pairs.setdefault(e.pair_key, [])
        if e.record_id not in bucket:
            bucket.append(e.record_id)


def refresh_index(
    store_root: Path | str,
    *,
    persist: bool,
    entries: list[ParityLedgerEntry] | None = None,
) -> dict[str, Any]:
    """Return the store index, brought up to the ledger high-water mark.

    The mark is an entry id together with that entry's ``entry_hash``. The index is current only
    if the mark's id is on disk with the same hash, so a lost-and-reused tail id cannot leave a
    stale index. A missing, malformed or stale index is rebuilt from the declaration entries; a
    current index whose mark is behind the tail is extended with only the later entries.

    ``persist=False`` computes in memory and writes nothing. Only ``declare`` and the audit check
    pass ``persist=True``; grading must not write to the store.
    """
    root = Path(store_root)
    if entries is None:
        entries = read_entries(root)
    tail_entry = entries[-1] if entries else None
    tail = tail_entry.entry_id if tail_entry else None
    tail_hash = tail_entry.entry_hash if tail_entry else None
    stored = _read_index(root)
    if stored is not None and stored["high_water"] is not None:
        mark_entry = next((e for e in entries if e.entry_id == stored["high_water"]), None)
        if mark_entry is None or mark_entry.entry_hash != stored.get("high_water_hash"):
            stored = None  # dangling or replaced mark: the index is stale
    if stored is None:
        idx: dict[str, Any] = {
            "schema": INDEX_SCHEMA,
            "high_water": tail,
            "high_water_hash": tail_hash,
            "pairs": {},
        }
        _fold_into_pairs(idx["pairs"], entries)
    elif stored["high_water"] != tail:
        idx = stored
        mark = idx["high_water"]
        _fold_into_pairs(idx["pairs"], [e for e in entries if mark is None or e.entry_id > mark])
        idx["high_water"] = tail
        idx["high_water_hash"] = tail_hash
    else:
        return stored
    if persist:
        atomic_write_json(_index_path(root), idx)
    return idx


class PriorDeclarationBlobError(ParityLedgerError):
    """A ledgered declaration version's blob is missing, corrupt or unparsable."""


def prior_blob_error_message(sha: str, meta_path: Path | str, exc: BaseException) -> str:
    """The one message for an unloadable prior declaration blob, shared by the scan and the index."""
    return f"Failed to load prior declaration blob {sha} referenced by {meta_path}: {exc}"


def _scan_order_meta_path(store_root: Path | str, record_id: str, sha: str) -> Path:
    """The metadata file the Ring 0 scan reaches first for this sha: ``first.json`` when it holds it."""
    rec_dir = Path(store_root) / "declarations" / record_id
    first = rec_dir / "first.json"
    try:
        if first.is_file() and json.loads(first.read_text(encoding="utf-8")).get("declaration_sha256") == sha:
            return first
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        pass
    return rec_dir / f"{sha}.json"


def _verify_ledgered_blob(store: ParityStore, entry: ParityLedgerEntry) -> None:
    """Raise, with the scan's message, when a counted version's blob cannot be loaded and parsed."""
    try:
        raw = store.get_bytes(entry.declaration_sha256)
        tomllib.loads(raw.decode("utf-8"))
    except (FileNotFoundError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        meta = _scan_order_meta_path(store.root, entry.record_id, entry.declaration_sha256)
        raise PriorDeclarationBlobError(prior_blob_error_message(entry.declaration_sha256, meta, exc)) from exc


def ledger_coverage_gap(
    store_root: Path | str, entries: list[ParityLedgerEntry] | None = None
) -> list[tuple[str, str]]:
    """Declaration versions on disk that the ledger does not hold.

    Every ``declarations/<record_id>/<sha>.json`` and the sha named by ``first.json`` count as
    versions. Blobs are not read. An unreadable ``first.json`` is reported as a gap, so the scan
    still decides and raises on it. A non-empty result means the index cannot answer alone.
    """
    decl_root = Path(store_root) / "declarations"
    on_disk: set[tuple[str, str]] = set()
    gaps: set[tuple[str, str]] = set()
    if decl_root.is_dir():
        for rec_dir in decl_root.iterdir():
            if not rec_dir.is_dir():
                continue
            for jf in rec_dir.glob("*.json"):
                if jf.name != "first.json":
                    on_disk.add((rec_dir.name, jf.stem))
            first = rec_dir / "first.json"
            if first.is_file():
                try:
                    sha = json.loads(first.read_text(encoding="utf-8"))["declaration_sha256"]
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
                    gaps.add((rec_dir.name, "<unreadable first.json>"))
                else:
                    on_disk.add((rec_dir.name, str(sha)))
    if entries is None:
        entries = read_entries(store_root)
    in_ledger = {(e.record_id, e.declaration_sha256) for e in entries if e.kind == KIND_DECLARATION}
    return sorted((on_disk - in_ledger) | gaps)


@dataclass(frozen=True)
class IndexVerdict:
    """Result of :func:`check_index_against_scan`. ``first_mismatch`` names the record that disagrees."""

    ok: bool
    records_checked: int
    first_mismatch: str | None
    reason: str | None


def check_index_against_scan(
    store_root: Path | str,
    scan_count: Callable[[ParityStore, Mapping[str, Any], str], int],
) -> IndexVerdict:
    """Check the index against an independent count, for each record's latest declaration.

    *scan_count* is the Ring 0 scan (``store, declaration, record_id``), injected so this module
    does not import the grader. The check fails if a declaration version has no ledger entry (the
    index cannot answer), or if any record's indexed count differs from the scan. Blobs are read
    here, so this is the audit-side check; grading does not read them.
    """
    root = Path(store_root)
    entries = read_entries(root)
    gaps = ledger_coverage_gap(root, entries)
    if gaps:
        rid, sha = gaps[0]
        return IndexVerdict(
            False, 0, rid, f"{len(gaps)} declaration version(s) with no ledger entry; first is {rid} {sha}"
        )
    stored = _read_index(root)
    if stored is not None:
        mark = stored["high_water"]
        mark_entry = next((e for e in entries if e.entry_id == mark), None)
        if mark is None or (mark_entry is not None and mark_entry.entry_hash == stored.get("high_water_hash")):
            # The file claims to be the ledger as of its mark: its pairs must be exactly that.
            as_of: dict[str, list[str]] = {}
            _fold_into_pairs(
                as_of,
                [e for e in entries if e.kind == KIND_DECLARATION and mark is not None and e.entry_id <= mark],
            )
            if _normalised(stored["pairs"]) != _normalised(as_of):
                return IndexVerdict(
                    False,
                    0,
                    None,
                    f"{_index_path(root).name} pairs differ from the ledger as of its mark {mark}; "
                    "the file was edited or is corrupt",
                )
    idx = refresh_index(root, persist=True, entries=entries)
    store = ParityStore(root)
    latest = latest_per_record(entries)
    checked = 0
    for rid in sorted(latest):
        decl = tomllib.loads(store.get_bytes(latest[rid].declaration_sha256).decode("utf-8"))
        key = pair_identity_key(decl)
        indexed = 0 if not key[0] else sum(
            1 for other in idx["pairs"].get(pair_key_string(key), []) if other != rid
        )
        scanned = scan_count(store, decl, rid)
        checked += 1
        if indexed != scanned:
            return IndexVerdict(False, checked, rid, f"indexed {indexed} != scanned {scanned}")
    return IndexVerdict(True, checked, None, None)


def indexed_prior_count(
    store_root: Path | str,
    declaration: Mapping[str, Any],
    record_id: str,
    *,
    up_to: str | None = None,
) -> int | None:
    """Count other records sharing this record's comparator identity, read from the index.

    Returns ``None`` when a declaration version on disk has no ledger entry, because the index
    cannot give the scan's answer then. The caller falls back to the scan. It never undercounts
    silently.

    With ``up_to`` (a replay at a recorded mark) the chain check, the entries and the blob checks stop
    at that entry, and the coverage gap is not consulted: a declaration on disk whose entry lies after
    the mark is outside the replayed view, not a gap.
    """
    key = pair_identity_key(declaration)
    if not key[0]:
        return 0
    chain = verify_chain(store_root, up_to=up_to)
    if not chain.ok:
        raise ParityLedgerError(
            f"parity ledger chain is broken at {chain.first_broken}: {chain.reason}; "
            "refusing to count prior records from it"
        )
    entries = read_entries(store_root, up_to=up_to)
    if up_to is None and ledger_coverage_gap(store_root, entries):
        return None
    # Grading folds the pairs from the ledger entries it has just verified. The persisted
    # ledger_index.json is never read here: it is a cache, checked by check_index_against_scan.
    pairs: dict[str, list[str]] = {}
    _fold_into_pairs(pairs, entries)
    pk = pair_key_string(key)
    counted = sorted({rid for rid in pairs.get(pk, []) if rid != record_id})
    # The scan opens every counted record's blob; so does this path, so a corrupt blob
    # raises here too instead of being silently counted.
    store = ParityStore(store_root)
    for entry in entries:
        if entry.kind == KIND_DECLARATION and entry.record_id in counted and entry.pair_key == pk:
            _verify_ledgered_blob(store, entry)
    return len(counted)


@contextmanager
def ledger_lock(store_root: Path | str) -> Iterator[None]:
    """Exclusive advisory lock on ``<store>/ledger/.lock`` for read-then-append sequences.

    Held across processes with ``flock``. The lock file's name starts with a dot, so the entry
    glob never sees it.
    """
    d = _ledger_dir(store_root)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_declaration_once(
    store_root: Path | str,
    *,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
) -> ParityLedgerEntry | None:
    """Append a declaration version unless ``(record_id, declaration_sha256)`` is already held.

    The dedupe check and the append are one step under :func:`ledger_lock`, so two concurrent
    declares of the same bytes yield one entry, and two versions yield a linear supersedes chain.
    Returns the new entry, or ``None`` when the version was already present.
    """
    with ledger_lock(store_root):
        entries = read_entries(store_root)
        if any(
            e.kind == KIND_DECLARATION
            and e.record_id == record_id
            and e.declaration_sha256 == declaration_sha256
            for e in entries
        ):
            return None
        prior = latest_per_record(entries).get(record_id)
        return append_entry(
            store_root,
            kind=KIND_DECLARATION,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            pair_key=pair_key,
            payload=payload,
            supersedes=prior.entry_id if prior is not None else "",
        )


def append_registration_once(
    store_root: Path | str,
    *,
    record_id: str,
    declaration_sha256: str,
    result_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
) -> ParityLedgerEntry | None:
    """Append a ``registration`` ledger entry unless this ``(record_id, decl_sha, result_sha)``
    was already registered.

    Serialized under :func:`ledger_lock` and chained via ``supersedes`` onto the latest entry
    for ``record_id``.
    """
    with ledger_lock(store_root):
        entries = read_entries(store_root)
        for e in entries:
            if (
                e.kind == KIND_REGISTRATION
                and e.record_id == record_id
                and e.declaration_sha256 == declaration_sha256
            ):
                try:
                    existing_payload = json.loads(e.payload)
                except (ValueError, TypeError):
                    existing_payload = {}
                if existing_payload.get("result_sha256") == result_sha256:
                    return None
        prior = max((e for e in entries if e.record_id == record_id), key=lambda e: e.entry_id, default=None)
        return append_entry(
            store_root,
            kind=KIND_REGISTRATION,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            pair_key=pair_key,
            payload=payload,
            supersedes=prior.entry_id if prior is not None else "",
        )
