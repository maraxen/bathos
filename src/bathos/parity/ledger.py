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
``entry_hash``). :func:`verify_chain` walks the entries in order and reports the
first entry whose own hash or predecessor link fails, so an edited middle entry is
named as itself, not merely caught at its successor.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Callable, Iterable, Mapping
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


def _entry_from_values(values: dict[str, Any]) -> ParityLedgerEntry:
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
        ids.append(f.name[len(FRAGMENT_PREFIX) + 1 : -len(".parquet")])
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
    """Fold-latest: the newest entry for each ``record_id`` (append order decides)."""
    latest: dict[str, ParityLedgerEntry] = {}
    for e in entries:
        cur = latest.get(e.record_id)
        if cur is None or e.entry_id > cur.entry_id:
            latest[e.record_id] = e
    return latest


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


def verify_chain(store_root: Path | str) -> ChainVerdict:
    """Walk the ledger in id order and name the first entry that breaks the chain.

    Checks, per entry: the file parses, its id is the expected sequence number
    (a gap is a break at the missing id), its ``entry_hash`` matches its content,
    and its ``prev_hash`` equals the predecessor's ``entry_hash``.
    """
    ids = _listed_ids(store_root)
    expected_prev = GENESIS_HASH
    for seq, present in enumerate(ids, start=1):
        want = format_entry_id(seq)
        if present != want:
            return ChainVerdict(False, seq - 1, want, f"missing entry {want} (next on disk is {present})")
        try:
            entry = _read_entry_file(_entry_path(store_root, want))
        except Exception as exc:  # noqa: BLE001 - any unreadable entry is a broken link
            return ChainVerdict(False, seq - 1, want, f"unreadable entry: {exc}")
        fields = asdict(entry)
        if entry_hash_of(fields) != entry.entry_hash:
            return ChainVerdict(False, seq - 1, want, "entry_hash does not match entry content")
        if entry.prev_hash != expected_prev:
            return ChainVerdict(False, seq - 1, want, "prev_hash does not match predecessor entry_hash")
        expected_prev = entry.entry_hash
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


def _fold_into_pairs(pairs: dict[str, list[str]], entries: Iterable[ParityLedgerEntry]) -> None:
    for e in entries:
        bucket = pairs.setdefault(e.pair_key, [])
        if e.record_id not in bucket:
            bucket.append(e.record_id)


def refresh_index(store_root: Path | str) -> dict[str, Any]:
    """Return the store index, brought up to the ledger high-water mark.

    A missing, malformed or dangling index (its mark no longer on disk) is rebuilt from the
    declaration entries. A present index whose mark is still on disk is extended with only
    the entries after the mark. The index is derived: deleting it loses nothing.
    """
    root = Path(store_root)
    tail = high_water_mark(root)
    idx = _read_index(root)
    listed = set(_listed_ids(root))
    if idx is None or (idx["high_water"] is not None and idx["high_water"] not in listed):
        pairs: dict[str, list[str]] = {}
        _fold_into_pairs(pairs, read_entries(root))
        idx = {"schema": INDEX_SCHEMA, "high_water": tail, "pairs": pairs}
        atomic_write_json(_index_path(root), idx)
        return idx
    if idx["high_water"] != tail:
        mark = idx["high_water"]
        after = [e for e in read_entries(root) if mark is None or e.entry_id > mark]
        _fold_into_pairs(idx["pairs"], after)
        idx["high_water"] = tail
        atomic_write_json(_index_path(root), idx)
    return idx


def ledger_coverage_gap(store_root: Path | str) -> list[tuple[str, str]]:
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
    in_ledger = {(e.record_id, e.declaration_sha256) for e in read_entries(store_root)}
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
    gaps = ledger_coverage_gap(root)
    if gaps:
        rid, sha = gaps[0]
        return IndexVerdict(
            False, 0, rid, f"{len(gaps)} declaration version(s) with no ledger entry; first is {rid} {sha}"
        )
    idx = refresh_index(root)
    store = ParityStore(root)
    latest = latest_per_record(read_entries(root))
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
    store_root: Path | str, declaration: Mapping[str, Any], record_id: str
) -> int | None:
    """Count other records sharing this record's comparator identity, read from the index.

    Returns ``None`` when a declaration version on disk has no ledger entry, because the index
    cannot give the scan's answer then. The caller falls back to the scan. It never undercounts
    silently.
    """
    key = pair_identity_key(declaration)
    if not key[0]:
        return 0
    if ledger_coverage_gap(store_root):
        return None
    idx = refresh_index(store_root)
    bucket = idx["pairs"].get(pair_key_string(key), [])
    return sum(1 for rid in bucket if rid != record_id)
