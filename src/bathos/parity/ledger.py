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

Supported filesystem semantics:
- Requires a POSIX-compliant local or shared filesystem with atomic ``os.link`` (exclusive
  hard-link create), atomic ``os.replace``, and ``os.fsync`` durability.
- ``ledger_lock`` uses ``fcntl.flock``, which is advisory and local to one host/kernel.
  Because ``flock`` cannot be relied upon alone across remote/network filesystems (such as
  NFS), ``append_declaration_once`` and ``append_registration_once`` re-check their duplicate
  keys and ``supersedes`` links inside ``append_entry``'s ``os.link`` retry loop on every
  retry.
"""

from __future__ import annotations

import errno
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
from typing import Any, overload

import pyarrow as pa
import pyarrow.parquet as pq

from bathos.ledger import AppendOnlyLedger
from bathos.parity.schema import canonical_json, resolve_authoritative_reference
from bathos.parity.store import ParityStore, atomic_write_json, resolve_parity_store
from bathos.run_clock import current_watch

LEDGER_DIRNAME = "ledger"
FRAGMENT_PREFIX = "entry"
GENESIS_HASH = "0" * 64
ID_WIDTH = 12
MAX_APPEND_ATTEMPTS = 1000

KIND_DECLARATION = "declaration"
KIND_REGISTRATION = "registration"
KIND_DISCREPANCY = "discrepancy"
KIND_ATTRIBUTION = "attribution"
KIND_CLEANROOM_SESSION = "cleanroom_session"
KIND_INVARIANT_FINDING = "invariant_finding"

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


def readable_entries(store_root: Path | str) -> Iterator[ParityLedgerEntry]:
    """Every entry that can be read, in id order. An unreadable one is skipped, not raised."""
    for entry_id in _listed_ids(store_root):
        try:
            yield _read_entry_file(_entry_path(store_root, entry_id))
        except Exception:  # noqa: BLE001 - a damaged entry can raise many things
            continue


def high_water_mark(store_root: Path | str) -> str | None:
    """Return the id of the newest entry, or ``None`` for an empty ledger."""
    ids = _listed_ids(store_root)
    return ids[-1] if ids else None


def entry_hash_at(store_root: Path | str, entry_id: str) -> str | None:
    """The hash of one entry, or ``None`` when it cannot be read."""
    try:
        return _read_entry_file(_entry_path(store_root, entry_id)).entry_hash
    except Exception:  # noqa: BLE001 - an unreadable entry only means no order witness
        return None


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


def _quota_store(
    store_root: Path | str | ParityStore,
    *,
    store: ParityStore | None = None,
) -> ParityStore:
    """Resolve a :class:`ParityStore` with configured quota caps for ledger write checks."""
    if store is not None:
        return store
    if isinstance(store_root, ParityStore):
        return store_root
    root = Path(store_root)
    res = resolve_parity_store(explicit=root)
    return ParityStore(root, max_files=res.max_files, max_bytes=res.max_bytes)


@overload
def append_entry(
    store_root: Path | str | ParityStore,
    *,
    kind: str,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    supersedes: str = "",
    store: ParityStore | None = None,
    dedupe_check: None = None,
) -> ParityLedgerEntry: ...


@overload
def append_entry(
    store_root: Path | str | ParityStore,
    *,
    kind: str,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    supersedes: str = "",
    store: ParityStore | None = None,
    dedupe_check: Callable[[list[ParityLedgerEntry]], tuple[bool, str]],
) -> ParityLedgerEntry | None: ...


def append_entry(
    store_root: Path | str | ParityStore,
    *,
    kind: str,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    supersedes: str = "",
    store: ParityStore | None = None,
    dedupe_check: Callable[[list[ParityLedgerEntry]], tuple[bool, str]] | None = None,
) -> ParityLedgerEntry | None:
    """Append one hash-chained entry and return it (or ``None`` if ``dedupe_check`` hits).

    The entry id is claimed with an exclusive create (``os.link``). A second appender for the same
    id fails the link and re-reads the tail, so the chain does not fork. When ``dedupe_check`` is
    supplied, it is re-evaluated inside the retry loop on every attempt so duplicate-key avoidance
    does not depend solely on local advisory ``fcntl.flock``.
    """
    quota_store = _quota_store(store_root, store=store)
    root = quota_store.root if isinstance(store_root, ParityStore) else Path(store_root)
    payload_json = canonical_json(payload)
    quota_checked = False
    for _ in range(MAX_APPEND_ATTEMPTS):
        effective_supersedes = supersedes
        entries: list[ParityLedgerEntry] | None = None
        if dedupe_check is not None:
            entries = read_entries(root)
            is_dup, effective_supersedes = dedupe_check(entries)
            if is_dup:
                return None
        tail = high_water_mark(root)
        if (
            dedupe_check is not None
            and tail is not None
            and (entries is None or not entries or entries[-1].entry_id != tail)
        ):
            entries = read_entries(root)
            is_dup, effective_supersedes = dedupe_check(entries)
            if is_dup:
                return None
            tail = entries[-1].entry_id if entries else None
        seq = 1 if tail is None else int(tail) + 1
        prev_hash = (
            GENESIS_HASH if tail is None else _read_entry_file(_entry_path(root, tail)).entry_hash
        )
        if (watch := current_watch()) is not None:
            watch.sample()  # bracket the stamp: a step can be very short
        appended_at = datetime.now(UTC).isoformat()
        # debt 4439: an entry whose writer saw the wall clock step says so, so its stamp is not
        # trusted. Sampled after the stamp is read.
        watch = current_watch()
        jump = watch.jump_s() if watch is not None else 0.0
        if jump:
            payload_json = canonical_json({**payload, "clock_jump_s": jump})
        fields: dict[str, Any] = {
            "entry_id": format_entry_id(seq),
            "kind": kind,
            "record_id": record_id,
            "declaration_sha256": declaration_sha256,
            "supersedes": effective_supersedes,
            "pair_key": pair_key,
            "payload": payload_json,
            "appended_at": appended_at,
            "prev_hash": prev_hash,
        }
        entry = ParityLedgerEntry(**fields, entry_hash=entry_hash_of(fields))
        if not quota_checked:
            est_bytes = len(canonical_json(asdict(entry)).encode("utf-8"))
            quota_store.check_quota(additional_files=1, additional_bytes=est_bytes)
            quota_checked = True
        try:
            PARITY_LEDGER.write_fragment(entry, root, exclusive=True)
        except FileExistsError:
            _note_claim_retry()
            continue
        return entry
    raise ParityLedgerAppendError(
        f"could not claim a free entry id under {root} after {MAX_APPEND_ATTEMPTS} tries"
    )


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


def _verify_and_read_entries(
    store_root: Path | str, *, up_to: str | None = None
) -> tuple[ChainVerdict, list[ParityLedgerEntry]]:
    """Verify the ledger chain and return ``(verdict, entries)`` in a single pass."""
    ids = _listed_ids(store_root)
    if up_to is not None:
        ids = [i for i in ids if i <= up_to]
    expected_prev = GENESIS_HASH
    prev_id: str | None = None
    entries: list[ParityLedgerEntry] = []
    for seq, present in enumerate(ids, start=1):
        want = format_entry_id(seq)
        if present != want:
            return (
                ChainVerdict(
                    False, seq - 1, want, f"missing entry {want} (next on disk is {present})"
                ),
                entries,
            )
        try:
            entry = _read_entry_file(_entry_path(store_root, want))
        except Exception as exc:  # noqa: BLE001 - any unreadable entry is a broken link
            return ChainVerdict(False, seq - 1, want, f"unreadable entry: {exc}"), entries
        if entry.entry_id != want:
            return (
                ChainVerdict(
                    False, seq - 1, want, f"file entry_{want} holds entry_id {entry.entry_id}"
                ),
                entries,
            )
        if entry_hash_of(asdict(entry)) != entry.entry_hash:
            return (
                ChainVerdict(
                    False, seq - 1, want, "entry_hash does not match this entry's content"
                ),
                entries,
            )
        if entry.prev_hash != expected_prev:
            where = f"predecessor {prev_id}" if prev_id is not None else "the genesis hash"
            return (
                ChainVerdict(
                    False,
                    seq - 1,
                    want,
                    f"prev_hash does not match the entry_hash of {where}; an earlier entry was edited, "
                    "reordered or removed",
                ),
                entries,
            )
        expected_prev = entry.entry_hash
        prev_id = want
        entries.append(entry)
    return ChainVerdict(True, len(ids), None, None), entries


def verify_chain(store_root: Path | str, *, up_to: str | None = None) -> ChainVerdict:
    """Walk the ledger in id order and name the first entry that breaks the chain.

    Checks, per entry: the file parses, its id is the expected sequence number
    (a gap is a break at the missing id), its ``entry_hash`` matches its content,
    and its ``prev_hash`` equals the predecessor's ``entry_hash``.

    With ``up_to`` the walk stops at that id (inclusive), so an entry appended after a grade's
    high-water mark cannot break a replay of that grade.
    """
    verdict, _entries = _verify_and_read_entries(store_root, up_to=up_to)
    return verdict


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
    primary_ref = (
        resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    )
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


def _declarations_dir_digest(store_root: Path | str) -> str:
    """Deterministic digest of ``<store>/declarations/`` listing and ``first.json`` contents."""
    decl_root = Path(store_root) / "declarations"
    items: list[Any] = []
    if decl_root.is_dir():
        for rec_dir in sorted(decl_root.iterdir(), key=lambda p: p.name):
            if not rec_dir.is_dir():
                continue
            non_first = sorted(jf.name for jf in rec_dir.glob("*.json") if jf.name != "first.json")
            first = rec_dir / "first.json"
            if first.is_file():
                try:
                    first_tag = hashlib.sha256(first.read_bytes()).hexdigest()
                except OSError:
                    first_tag = "<unreadable>"
            else:
                first_tag = "<absent>"
            items.append([rec_dir.name, non_first, first_tag])
    return hashlib.sha256(canonical_json(items).encode("utf-8")).hexdigest()


def _tail_id_and_hash(
    store_root: Path | str, entries: list[ParityLedgerEntry] | None = None
) -> tuple[str | None, str | None]:
    """Return ``(tail_entry_id, tail_entry_hash)`` reading at most the single tail fragment."""
    if entries is not None:
        if not entries:
            return None, None
        tail = entries[-1]
        return tail.entry_id, tail.entry_hash
    tail_id = high_water_mark(store_root)
    if tail_id is None:
        return None, None
    tail_entry = _read_entry_file(_entry_path(store_root, tail_id))
    return tail_id, tail_entry.entry_hash


def _compute_coverage_gaps(
    store_root: Path | str, entries: list[ParityLedgerEntry]
) -> list[tuple[str, str]]:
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
    in_ledger = {(e.record_id, e.declaration_sha256) for e in entries if e.kind == KIND_DECLARATION}
    return sorted((on_disk - in_ledger) | gaps)


def _build_coverage_gap_cache(
    store_root: Path | str,
    entries: list[ParityLedgerEntry],
    *,
    tail_id: str | None,
    tail_hash: str | None,
    decl_digest: str | None = None,
) -> dict[str, Any]:
    digest = decl_digest if decl_digest is not None else _declarations_dir_digest(store_root)
    gaps = _compute_coverage_gaps(store_root, entries)
    return {
        "tail_entry_id": tail_id,
        "tail_entry_hash": tail_hash,
        "declarations_dir_digest": digest,
        "gaps": [[rid, sha] for rid, sha in gaps],
    }


def _coverage_gap_cache_matches(
    cache: Any,
    *,
    tail_id: str | None,
    tail_hash: str | None,
    decl_digest: str,
) -> list[tuple[str, str]] | None:
    if not isinstance(cache, dict):
        return None
    if (
        cache.get("tail_entry_id") != tail_id
        or cache.get("tail_entry_hash") != tail_hash
        or cache.get("declarations_dir_digest") != decl_digest
    ):
        return None
    raw_gaps = cache.get("gaps")
    if not isinstance(raw_gaps, list):
        return None
    parsed: list[tuple[str, str]] = []
    for item in raw_gaps:
        if not isinstance(item, list) or len(item) != 2:
            return None
        parsed.append((str(item[0]), str(item[1])))
    return parsed


def refresh_index(
    store_root: Path | str | ParityStore,
    *,
    persist: bool,
    entries: list[ParityLedgerEntry] | None = None,
    store: ParityStore | None = None,
) -> dict[str, Any]:
    """Return the store index, brought up to the ledger high-water mark.

    The mark is an entry id together with that entry's ``entry_hash``. The index is current only
    if the mark's id is on disk with the same hash, so a lost-and-reused tail id cannot leave a
    stale index. A missing, malformed or stale index is rebuilt from the declaration entries; a
    current index whose mark is behind the tail is extended with only the later entries.

    Also maintains ``coverage_gap_cache`` keyed by
    ``(tail_entry_id, tail_entry_hash, declarations_dir_digest)`` when ``persist=True``.

    ``persist=False`` computes in memory and writes nothing. Only ``declare`` and the audit check
    pass ``persist=True``; grading must not write to the store.
    """
    quota_store = _quota_store(store_root, store=store)
    root = quota_store.root if isinstance(store_root, ParityStore) else Path(store_root)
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
    decl_digest = _declarations_dir_digest(root) if persist else None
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
        if not persist:
            return stored
        assert decl_digest is not None
        if (
            _coverage_gap_cache_matches(
                stored.get("coverage_gap_cache"),
                tail_id=tail,
                tail_hash=tail_hash,
                decl_digest=decl_digest,
            )
            is not None
        ):
            return stored
        idx = stored
    if persist:
        idx["coverage_gap_cache"] = _build_coverage_gap_cache(
            root,
            entries,
            tail_id=tail,
            tail_hash=tail_hash,
            decl_digest=decl_digest,
        )
        idx_path = _index_path(root)
        serialized_bytes = (
            json.dumps(idx, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")
        quota_store.check_quota(
            additional_files=0 if idx_path.is_file() else 1,
            additional_bytes=len(serialized_bytes),
        )
        atomic_write_json(idx_path, idx)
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
        if (
            first.is_file()
            and json.loads(first.read_text(encoding="utf-8")).get("declaration_sha256") == sha
        ):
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
        raise PriorDeclarationBlobError(
            prior_blob_error_message(entry.declaration_sha256, meta, exc)
        ) from exc


def ledger_coverage_gap(
    store_root: Path | str, entries: list[ParityLedgerEntry] | None = None
) -> list[tuple[str, str]]:
    """Declaration versions on disk that the ledger does not hold.

    Every ``declarations/<record_id>/<sha>.json`` and the sha named by ``first.json`` count as
    versions. Blobs are not read. An unreadable ``first.json`` is reported as a gap, so the scan
    still decides and raises on it. A non-empty result means the index cannot answer alone.

    Uses ``coverage_gap_cache`` in ``ledger_index.json`` when
    ``(tail_entry_id, tail_entry_hash, declarations_dir_digest)`` matches, avoiding a full read
    of all ledger parquet fragments.
    """
    decl_digest = _declarations_dir_digest(store_root)
    tail_id, tail_hash = _tail_id_and_hash(store_root, entries)
    stored = _read_index(store_root)
    if stored is not None:
        cached = _coverage_gap_cache_matches(
            stored.get("coverage_gap_cache"),
            tail_id=tail_id,
            tail_hash=tail_hash,
            decl_digest=decl_digest,
        )
        if cached is not None:
            return cached
    if entries is None:
        entries = read_entries(store_root)
    return _compute_coverage_gaps(store_root, entries)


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
            False,
            0,
            rid,
            f"{len(gaps)} declaration version(s) with no ledger entry; first is {rid} {sha}",
        )
    stored = _read_index(root)
    if stored is not None:
        mark = stored["high_water"]
        mark_entry = next((e for e in entries if e.entry_id == mark), None)
        if mark is None or (
            mark_entry is not None and mark_entry.entry_hash == stored.get("high_water_hash")
        ):
            # The file claims to be the ledger as of its mark: its pairs must be exactly that.
            as_of: dict[str, list[str]] = {}
            _fold_into_pairs(
                as_of,
                [
                    e
                    for e in entries
                    if e.kind == KIND_DECLARATION and mark is not None and e.entry_id <= mark
                ],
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
        sha = latest[rid].declaration_sha256
        try:
            decl = tomllib.loads(store.get_bytes(sha).decode("utf-8"))
        except (FileNotFoundError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            meta = _scan_order_meta_path(root, rid, sha)
            return IndexVerdict(False, checked, rid, prior_blob_error_message(sha, meta, exc))
        key = pair_identity_key(decl)
        indexed = (
            0
            if not key[0]
            else sum(1 for other in idx["pairs"].get(pair_key_string(key), []) if other != rid)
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
    chain, entries = _verify_and_read_entries(store_root, up_to=up_to)
    if not chain.ok:
        raise ParityLedgerError(
            f"parity ledger chain is broken at {chain.first_broken}: {chain.reason}; "
            "refusing to count prior records from it"
        )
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


_NOT_WRITABLE = (errno.EACCES, errno.EPERM, errno.EROFS)


def not_writable_text(exc: OSError, doing: str) -> str:
    """What to say when *doing* needs to write and cannot; ``""`` for any other error."""
    if exc.errno not in _NOT_WRITABLE:
        return ""
    return (
        f"No access to {exc.filename} ({exc.strerror}). {doing} needs to write in the parity "
        "store and the catalog. Make that place writable (check the mount and who owns it), or "
        "run this command where it can be written."
    )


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
    store_root: Path | str | ParityStore,
    *,
    record_id: str,
    declaration_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    store: ParityStore | None = None,
) -> ParityLedgerEntry | None:
    """Append a declaration version unless ``(record_id, declaration_sha256)`` is already held.

    The dedupe check and the append run under :func:`ledger_lock` and are also re-checked inside
    :func:`append_entry`'s exclusive-create retry loop on every retry, so two concurrent declares of
    the same bytes yield one entry and two versions yield a linear supersedes chain even when
    advisory ``flock`` is unavailable or bypassed.
    Returns the new entry, or ``None`` when the version was already present.
    """

    def _dedupe(entries: list[ParityLedgerEntry]) -> tuple[bool, str]:
        if any(
            e.kind == KIND_DECLARATION
            and e.record_id == record_id
            and e.declaration_sha256 == declaration_sha256
            for e in entries
        ):
            return True, ""
        prior = latest_per_record(entries).get(record_id)
        return False, prior.entry_id if prior is not None else ""

    lock_root = store_root.root if isinstance(store_root, ParityStore) else store_root
    with ledger_lock(lock_root):
        return append_entry(
            store_root,
            kind=KIND_DECLARATION,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            pair_key=pair_key,
            payload=payload,
            store=store,
            dedupe_check=_dedupe,
        )


def append_registration_once(
    store_root: Path | str | ParityStore,
    *,
    record_id: str,
    declaration_sha256: str,
    result_sha256: str,
    pair_key: str,
    payload: dict[str, Any],
    store: ParityStore | None = None,
) -> ParityLedgerEntry | None:
    """Append a ``registration`` ledger entry unless this ``(record_id, decl_sha, result_sha)``
    was already registered.

    Serialized under :func:`ledger_lock` and re-checked inside :func:`append_entry`'s retry loop
    on every retry, chaining ``supersedes`` onto the latest entry for ``record_id``.
    """

    def _dedupe(entries: list[ParityLedgerEntry]) -> tuple[bool, str]:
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
                    return True, ""
        prior = max(
            (e for e in entries if e.record_id == record_id), key=lambda e: e.entry_id, default=None
        )
        return False, prior.entry_id if prior is not None else ""

    lock_root = store_root.root if isinstance(store_root, ParityStore) else store_root
    with ledger_lock(lock_root):
        return append_entry(
            store_root,
            kind=KIND_REGISTRATION,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            pair_key=pair_key,
            payload=payload,
            store=store,
            dedupe_check=_dedupe,
        )


def append_discrepancy_entry(
    store_root: Path | str | ParityStore,
    *,
    record_id: str,
    discrepancy_id: str,
    discrepancy_sha256: str,
    pair_key: str = "",
    payload: Mapping[str, Any] | None = None,
    supersedes: str = "",
    store: ParityStore | None = None,
) -> ParityLedgerEntry:
    """Append a ``discrepancy`` ledger entry (WP44, §3.14.2 / §3.17.6).

    Idempotency / supersession is managed under :func:`ledger_lock` using ``entry_id`` as the
    discrepancy's ``created`` ordering stamp against evidence runs.
    """
    body = dict(payload or {})
    body.setdefault("discrepancy_id", discrepancy_id)
    body.setdefault("discrepancy_sha256", discrepancy_sha256)
    lock_root = store_root.root if isinstance(store_root, ParityStore) else store_root
    with ledger_lock(lock_root):
        return append_entry(
            store_root,
            kind=KIND_DISCREPANCY,
            record_id=record_id,
            declaration_sha256=discrepancy_sha256,
            pair_key=pair_key,
            payload=body,
            supersedes=supersedes,
            store=store,
        )


def append_attribution_entry(
    store_root: Path | str | ParityStore,
    *,
    record_id: str,
    discrepancy_id: str,
    attribution_sha256: str,
    pair_key: str = "",
    payload: Mapping[str, Any] | None = None,
    supersedes: str = "",
    store: ParityStore | None = None,
) -> ParityLedgerEntry:
    """Append a Stage-B ``attribution`` ledger entry for ``pre_ablation`` discrepancies."""
    body = dict(payload or {})
    body.setdefault("discrepancy_id", discrepancy_id)
    body.setdefault("attribution_sha256", attribution_sha256)
    lock_root = store_root.root if isinstance(store_root, ParityStore) else store_root
    with ledger_lock(lock_root):
        return append_entry(
            store_root,
            kind=KIND_ATTRIBUTION,
            record_id=record_id,
            declaration_sha256=attribution_sha256,
            pair_key=pair_key,
            payload=body,
            supersedes=supersedes,
            store=store,
        )
