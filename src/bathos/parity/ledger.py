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
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from bathos.ledger import AppendOnlyLedger
from bathos.parity.schema import canonical_json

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

    The entry id is claimed with an exclusive create, so two appenders can never
    write the same id or fork the chain; the loser re-reads the tail and retries.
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
