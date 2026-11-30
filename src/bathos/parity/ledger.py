"""Hash-chained append-only parity ledger (WP02, backlog #6832).

Adopts :class:`bathos.ledger.AppendOnlyLedger` (cool-tier immutable Parquet
fragments + warm-tier DuckDB table + AC-25 runlog emission) and adds:

- Chronological SHA-256 hash chaining (``prev_hash == ""`` for genesis, else the
  previous entry's ``entry_hash``; ``entry_hash = sha256(canonical_json(...))``).
- ``append_parity_entry`` and ``supersede_parity_entry`` write helpers.
- ``read_parity_ledger(..., high_water_mark=...)`` returning ordered entries up to
  and including ``high_water_mark``, excluding anything after it.
- ``fold_latest_parity_entries`` returning the latest active record per
  ``(entity_type, entity_id)``.
- ``verify_parity_ledger_chain`` walking chronologically and raising
  :class:`ParityLedgerChainBrokenError` naming any tampered entry.
- Explicit immutability refusal helpers raising
  :class:`ParityLedgerImmutableError` on attempted in-place update or delete.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import duckdb
import pyarrow as pa

from bathos.errors import (
    ParityLedgerChainBrokenError,
    ParityLedgerError,
    ParityLedgerImmutableError,
)
from bathos.index import connect_read
from bathos.ledger import AppendOnlyLedger, now_iso
from bathos.parity.schema import canonical_json
from bathos.parity.store import reentrant_file_lock

_LEDGER_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS parity_ledger (
    entry_id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    supersedes_entry_id TEXT,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    recorded_at TEXT NOT NULL
)
"""

_LEDGER_FRAGMENTS_DIRNAME = "parity_ledger"

_LEDGER_COLUMNS = (
    "entry_id",
    "entity_type",
    "entity_id",
    "action",
    "payload_json",
    "supersedes_entry_id",
    "prev_hash",
    "entry_hash",
    "recorded_at",
)

_LEDGER_FRAGMENT_SCHEMA = pa.schema(
    [
        pa.field("entry_id", pa.string()),
        pa.field("entity_type", pa.string()),
        pa.field("entity_id", pa.string()),
        pa.field("action", pa.string()),
        pa.field("payload_json", pa.string()),
        pa.field("supersedes_entry_id", pa.string()),
        pa.field("prev_hash", pa.string()),
        pa.field("entry_hash", pa.string()),
        pa.field("recorded_at", pa.string()),
    ]
)

VALID_ACTIONS = frozenset({"append", "supersede"})


def _now_iso() -> str:
    return now_iso()


@dataclass(frozen=True)
class ParityLedgerRecord:
    """One immutable, hash-chained entry in the parity ledger."""

    entry_id: str
    entity_type: str
    entity_id: str
    action: str  # "append" | "supersede"
    payload_json: str
    supersedes_entry_id: str | None = None
    prev_hash: str = ""
    entry_hash: str = ""
    recorded_at: str = field(default_factory=_now_iso)


def compute_parity_entry_hash(
    *,
    entry_id: str,
    entity_type: str,
    entity_id: str,
    action: str,
    payload_json: str,
    supersedes_entry_id: str | None,
    prev_hash: str,
    recorded_at: str,
) -> str:
    """Compute the canonical SHA-256 digest for a parity ledger entry."""
    material = {
        "entry_id": entry_id,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "action": action,
        "payload_json": payload_json,
        "supersedes_entry_id": supersedes_entry_id,
        "prev_hash": prev_hash,
        "recorded_at": recorded_at,
    }
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()


def _connect(catalog_dir: Path | str) -> duckdb.DuckDBPyConnection:
    cat = Path(catalog_dir)
    cat.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(cat / "bathos.db"))
    con.execute(_LEDGER_TABLE_SCHEMA)
    return con


def _record_from_values(values: Mapping[str, Any]) -> ParityLedgerRecord:
    sup = values.get("supersedes_entry_id")
    return ParityLedgerRecord(
        entry_id=str(values["entry_id"]),
        entity_type=str(values["entity_type"]),
        entity_id=str(values["entity_id"]),
        action=str(values["action"]),
        payload_json=str(values["payload_json"]),
        supersedes_entry_id=str(sup) if sup is not None else None,
        prev_hash=str(values.get("prev_hash") or ""),
        entry_hash=str(values.get("entry_hash") or ""),
        recorded_at=str(values["recorded_at"]),
    )


_LEDGER: AppendOnlyLedger[ParityLedgerRecord] = AppendOnlyLedger(
    table_name="parity_ledger",
    fragments_dirname=_LEDGER_FRAGMENTS_DIRNAME,
    fragment_prefix="parity_ledger",
    pk_col="entry_id",
    order_col="recorded_at",
    columns=_LEDGER_COLUMNS,
    fragment_schema=_LEDGER_FRAGMENT_SCHEMA,
    runlog_kind="parity_ledger.recorded",
    telemetry_prefix="parity_ledger",
    connect_fn=_connect,
    record_from_values=_record_from_values,
    append_event_fields=lambda r: {
        "entry_id": r.entry_id,
        "entity_type": r.entity_type,
        "entity_id": r.entity_id,
        "action": r.action,
    },
)


def write_ledger_fragment(record: ParityLedgerRecord, catalog_dir: Path | str) -> None:
    """Write an immutable cool-tier Parquet fragment for one parity ledger record."""
    _LEDGER.write_fragment(record, catalog_dir)


def read_ledger_fragments(catalog_dir: Path | str) -> list[ParityLedgerRecord]:
    """Read every cool-tier parity ledger fragment, unfolded."""
    return _LEDGER.read_fragments(catalog_dir)


def _parse_iso_utc(raw_ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _sort_key(record: ParityLedgerRecord) -> tuple[float, str, str]:
    dt = _parse_iso_utc(record.recorded_at)
    ts_num = dt.timestamp() if dt is not None else 0.0
    return (ts_num, record.recorded_at, record.entry_id)


def _sort_chronologically(records: Sequence[ParityLedgerRecord]) -> list[ParityLedgerRecord]:
    return sorted(records, key=_sort_key)


def _fetch_all_from_conn(con: duckdb.DuckDBPyConnection) -> list[ParityLedgerRecord]:
    cols_sql = ", ".join(_LEDGER_COLUMNS)
    rows = con.execute(
        f"SELECT {cols_sql} FROM parity_ledger ORDER BY recorded_at ASC, entry_id ASC"  # noqa: S608
    ).fetchall()
    return [_record_from_values(dict(zip(_LEDGER_COLUMNS, row, strict=True))) for row in rows]


def _parity_ledger_lock(catalog_dir: Path | str):
    return reentrant_file_lock(Path(catalog_dir) / "parity_ledger.lock")


def _read_index_db_records(cat: Path) -> list[ParityLedgerRecord]:
    con = connect_read(cat, read_only=True, wire_validity=False, missing="empty")
    try:
        return _sort_chronologically(_fetch_all_from_conn(con))
    except duckdb.Error as exc:
        if _LEDGER.is_missing_table_error(exc):
            return []
        raise
    finally:
        con.close()


def _read_warm_db_records(cat: Path) -> list[ParityLedgerRecord]:
    db_path = cat / "bathos.db"
    if not db_path.exists():
        return []
    try:
        con = connect_read(cat, read_only=True, wire_validity=False)
    except duckdb.ConnectionException as exc:
        if "different configuration" not in str(exc).lower():
            raise
        con = connect_read(cat, read_only=False, wire_validity=False)
    try:
        return _sort_chronologically(_fetch_all_from_conn(con))
    except duckdb.Error as exc:
        if _LEDGER.is_missing_table_error(exc):
            return []
        raise
    finally:
        con.close()


def _read_log_mode_event_records(cat: Path) -> list[ParityLedgerRecord]:
    from bathos.runlog.envelope import compute_envelope_sha256
    from bathos.runlog.fold_ledgers import fold_parity_ledger
    from bathos.runlog.ingest import discover_roots

    seen_eids: dict[str, str] = {}
    events_by_entry_id: dict[str, list[dict[str, Any]]] = {}
    for _root_kind, _root_id, log_dir in discover_roots(cat):
        if not log_dir.is_dir():
            continue
        for seg in sorted(log_dir.glob("*.jsonl")):
            try:
                raw_lines = seg.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for raw in raw_lines:
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    if "parity_ledger." in stripped:
                        raise ParityLedgerChainBrokenError(
                            f"Parity ledger (runlog) corrupt JSONL event in {seg}: {exc}"
                        ) from exc
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("kind") not in ("parity_ledger.recorded", "parity_ledger.imported"):
                    continue
                entity = obj.get("entity")
                eid = obj.get("eid")
                if (
                    not isinstance(entity, list)
                    or len(entity) != 1
                    or not isinstance(entity[0], str)
                    or not isinstance(eid, str)
                ):
                    raise ParityLedgerChainBrokenError(
                        f"Parity ledger (runlog) malformed event envelope in {seg}"
                    )
                entry_id = entity[0]
                env_sha = compute_envelope_sha256(obj)
                prior_sha = seen_eids.get(eid)
                if prior_sha is not None and prior_sha != env_sha:
                    raise ParityLedgerChainBrokenError(
                        f"Parity ledger (runlog) equivocating event eid={eid!r} for entry {entry_id!r} in {seg}",
                        entry_id=entry_id,
                    )
                seen_eids[eid] = env_sha
                events_by_entry_id.setdefault(entry_id, []).append(obj)

    records: list[ParityLedgerRecord] = []
    for entry_id, evs in events_by_entry_id.items():
        folded = fold_parity_ledger(evs)
        if folded is None:
            continue
        if folded.get("entry_id") != entry_id:
            raise ParityLedgerChainBrokenError(
                f"Parity ledger (runlog) event payload entry_id={folded.get('entry_id')!r} "
                f"disagrees with entity {entry_id!r}",
                entry_id=entry_id,
            )
        records.append(_record_from_values(folded))
    return _sort_chronologically(records)


def _read_all_records(catalog_dir: Path | str) -> list[ParityLedgerRecord]:
    from bathos.runlog.mode import is_log_mode

    cat = Path(catalog_dir)
    if is_log_mode(cat):
        idx_recs = _read_index_db_records(cat)
        ev_recs = _read_log_mode_event_records(cat)
        merged = {r.entry_id: r for r in idx_recs}
        merged.update({r.entry_id: r for r in ev_recs})
        return _sort_chronologically(list(merged.values()))

    frag_recs = _LEDGER.read_fragments(cat)
    warm_recs = _read_warm_db_records(cat)
    merged = {r.entry_id: r for r in frag_recs}
    merged.update({r.entry_id: r for r in warm_recs})
    return _sort_chronologically(list(merged.values()))


def _normalize_payload(payload: Mapping[str, Any] | str) -> str:
    if isinstance(payload, str):
        try:
            json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ParityLedgerError(f"Parity ledger payload_json is not valid JSON: {exc}") from exc
        return payload
    if isinstance(payload, Mapping):
        return canonical_json(dict(payload))
    raise ParityLedgerError(f"Parity ledger payload must be a Mapping or JSON str, got {type(payload).__name__}")


def _next_recorded_at(existing: Sequence[ParityLedgerRecord]) -> str:
    now_dt = datetime.now(UTC)
    if existing:
        last_dt = _parse_iso_utc(existing[-1].recorded_at)
        if last_dt is not None and now_dt <= last_dt:
            now_dt = last_dt + timedelta(microseconds=1)
    return now_dt.isoformat()


def append_parity_entry(
    catalog_dir: Path | str,
    *,
    entity_type: str,
    entity_id: str,
    payload: Mapping[str, Any] | str,
    action: str = "append",
    supersedes_entry_id: str | None = None,
    entry_id: str | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
    cwd: Path | None = None,
) -> ParityLedgerRecord:
    """Append a hash-chained entry to the parity ledger."""
    if action not in VALID_ACTIONS:
        raise ParityLedgerError(
            f"Invalid parity ledger action {action!r} (expected one of {sorted(VALID_ACTIONS)})"
        )
    if not entity_type or not entity_type.strip():
        raise ParityLedgerError("entity_type must be a non-empty string")
    if not entity_id or not entity_id.strip():
        raise ParityLedgerError("entity_id must be a non-empty string")
    if action == "supersede" and not supersedes_entry_id:
        raise ParityLedgerError("action='supersede' requires supersedes_entry_id")
    if action == "append" and supersedes_entry_id is not None:
        raise ParityLedgerError("action='append' cannot set supersedes_entry_id")

    payload_json = _normalize_payload(payload)
    with _parity_ledger_lock(catalog_dir):
        existing = _read_all_records(catalog_dir)
        if supersedes_entry_id is not None and not any(
            r.entry_id == supersedes_entry_id for r in existing
        ):
            raise ParityLedgerError(
                f"Cannot supersede unknown parity ledger entry: {supersedes_entry_id!r}"
            )

        new_entry_id = entry_id or str(uuid.uuid4())
        if any(r.entry_id == new_entry_id for r in existing):
            raise ParityLedgerImmutableError(
                f"Parity ledger entry {new_entry_id!r} already exists; in-place overwrite is forbidden"
            )

        prev_hash = existing[-1].entry_hash if existing else ""
        recorded_at = _next_recorded_at(existing)
        entry_hash = compute_parity_entry_hash(
            entry_id=new_entry_id,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            payload_json=payload_json,
            supersedes_entry_id=supersedes_entry_id,
            prev_hash=prev_hash,
            recorded_at=recorded_at,
        )
        record = ParityLedgerRecord(
            entry_id=new_entry_id,
            entity_type=entity_type,
            entity_id=entity_id,
            action=action,
            payload_json=payload_json,
            supersedes_entry_id=supersedes_entry_id,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_at=recorded_at,
        )
        return _LEDGER.append_record(record, catalog_dir, con=con, cwd=cwd)


def supersede_parity_entry(
    catalog_dir: Path | str,
    supersedes_entry_id: str,
    *,
    payload: Mapping[str, Any] | str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    entry_id: str | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
    cwd: Path | None = None,
) -> ParityLedgerRecord:
    """Append a ``supersede`` entry pointing to ``supersedes_entry_id``."""
    with _parity_ledger_lock(catalog_dir):
        existing = _read_all_records(catalog_dir)
        target = next((r for r in existing if r.entry_id == supersedes_entry_id), None)
        if target is None:
            raise ParityLedgerError(
                f"Cannot supersede unknown parity ledger entry: {supersedes_entry_id!r}"
            )
        eff_type = entity_type if entity_type is not None else target.entity_type
        eff_id = entity_id if entity_id is not None else target.entity_id
        if eff_type != target.entity_type or eff_id != target.entity_id:
            raise ParityLedgerError(
                f"Supersession target ({target.entity_type}, {target.entity_id}) does not match "
                f"({eff_type}, {eff_id})"
            )
        return append_parity_entry(
            catalog_dir,
            entity_type=eff_type,
            entity_id=eff_id,
            payload=payload,
            action="supersede",
            supersedes_entry_id=supersedes_entry_id,
            entry_id=entry_id,
            con=con,
            cwd=cwd,
        )


def read_parity_ledger(
    catalog_dir: Path | str,
    *,
    high_water_mark: str | None = None,
) -> list[ParityLedgerRecord]:
    """Return ordered parity ledger entries, optionally capped at ``high_water_mark`` (inclusive)."""
    entries = _read_all_records(catalog_dir)
    if high_water_mark is None:
        return entries
    for idx, rec in enumerate(entries):
        if rec.entry_id == high_water_mark:
            return entries[: idx + 1]
    raise ParityLedgerError(f"Unknown parity ledger high-water mark: {high_water_mark!r}")


def fold_latest_parity_entries(
    source: Path | str | Sequence[ParityLedgerRecord],
    *,
    entity_type: str | None = None,
    entity_id: str | None = None,
    high_water_mark: str | None = None,
) -> dict[tuple[str, str], ParityLedgerRecord]:
    """Fold ordered parity ledger entries to the latest active record per ``(entity_type, entity_id)``."""
    if isinstance(source, (Path, str)):
        entries = read_parity_ledger(source, high_water_mark=high_water_mark)
    else:
        entries = _sort_chronologically(source)
        if high_water_mark is not None:
            cutoff = next(
                (i for i, r in enumerate(entries) if r.entry_id == high_water_mark),
                None,
            )
            if cutoff is None:
                raise ParityLedgerError(
                    f"Unknown parity ledger high-water mark: {high_water_mark!r}"
                )
            entries = entries[: cutoff + 1]

    superseded_ids = {
        rec.supersedes_entry_id
        for rec in entries
        if rec.action == "supersede" and rec.supersedes_entry_id
    }
    folded: dict[tuple[str, str], ParityLedgerRecord] = {}
    for rec in entries:
        if entity_type is not None and rec.entity_type != entity_type:
            continue
        if entity_id is not None and rec.entity_id != entity_id:
            continue
        if rec.entry_id in superseded_ids:
            continue
        folded[(rec.entity_type, rec.entity_id)] = rec
    return folded


def _verify_entry_integrity(rec: ParityLedgerRecord, *, source_label: str) -> None:
    if rec.action not in VALID_ACTIONS:
        raise ParityLedgerChainBrokenError(
            f"Parity ledger ({source_label}) entry {rec.entry_id!r} has invalid action {rec.action!r}",
            entry_id=rec.entry_id,
        )
    expected_hash = compute_parity_entry_hash(
        entry_id=rec.entry_id,
        entity_type=rec.entity_type,
        entity_id=rec.entity_id,
        action=rec.action,
        payload_json=rec.payload_json,
        supersedes_entry_id=rec.supersedes_entry_id,
        prev_hash=rec.prev_hash,
        recorded_at=rec.recorded_at,
    )
    if rec.entry_hash != expected_hash:
        raise ParityLedgerChainBrokenError(
            f"Parity ledger ({source_label}) entry {rec.entry_id!r} hash mismatch: "
            f"stored={rec.entry_hash!r} != computed={expected_hash!r}",
            entry_id=rec.entry_id,
        )


def _verify_records_chain(records: Sequence[ParityLedgerRecord], *, source_label: str) -> None:
    for idx, rec in enumerate(records):
        _verify_entry_integrity(rec, source_label=source_label)
        expected_prev = "" if idx == 0 else records[idx - 1].entry_hash
        if rec.prev_hash != expected_prev:
            prev_note = (
                f" (after {records[idx - 1].entry_id!r})"
                if idx > 0
                else " (genesis entry must have empty prev_hash)"
            )
            raise ParityLedgerChainBrokenError(
                f"Parity ledger ({source_label}) chain broken at entry {rec.entry_id!r}{prev_note}: "
                f"prev_hash={rec.prev_hash!r} != expected {expected_prev!r}",
                entry_id=rec.entry_id,
            )


def _verify_derived_against_authoritative(
    derived: Sequence[ParityLedgerRecord],
    authoritative: Sequence[ParityLedgerRecord],
    *,
    derived_label: str,
    auth_label: str,
) -> None:
    if not derived:
        return
    if not authoritative:
        _verify_records_chain(derived, source_label=derived_label)
        return
    auth_by_id = {r.entry_id: r for r in authoritative}
    for d_rec in derived:
        _verify_entry_integrity(d_rec, source_label=derived_label)
        a_rec = auth_by_id.get(d_rec.entry_id)
        if a_rec is None:
            raise ParityLedgerChainBrokenError(
                f"Parity ledger entry {d_rec.entry_id!r} exists in {derived_label} "
                f"but is missing from {auth_label}",
                entry_id=d_rec.entry_id,
            )
        if a_rec != d_rec:
            raise ParityLedgerChainBrokenError(
                f"Parity ledger entry {d_rec.entry_id!r} differs between {derived_label} and {auth_label}",
                entry_id=d_rec.entry_id,
            )


def verify_parity_ledger_chain(catalog_dir: Path | str) -> list[ParityLedgerRecord]:
    """Verify the parity ledger hash chain chronologically; raise naming any tampered entry."""
    from bathos.runlog.mode import is_log_mode

    cat = Path(catalog_dir)
    if is_log_mode(cat):
        ev_recs = _read_log_mode_event_records(cat)
        if ev_recs:
            _verify_records_chain(ev_recs, source_label="runlog")
        idx_recs = _read_index_db_records(cat)
        _verify_derived_against_authoritative(
            idx_recs, ev_recs, derived_label="index_db", auth_label="runlog"
        )
        merged = _read_all_records(cat)
        _verify_records_chain(merged, source_label="active")
        return merged

    frags = _sort_chronologically(_LEDGER.read_fragments(cat))
    if frags:
        _verify_records_chain(frags, source_label="cool_fragments")
    warm_recs = _read_warm_db_records(cat)
    _verify_derived_against_authoritative(
        warm_recs, frags, derived_label="warm_db", auth_label="cool_fragments"
    )
    merged = _read_all_records(cat)
    _verify_records_chain(merged, source_label="active")
    return merged


def update_parity_entry(
    catalog_dir: Path | str,
    entry_id: str,
    **_updates: Any,
) -> NoReturn:
    """Refuse in-place updates: the parity ledger is strictly append-only."""
    _ = catalog_dir
    raise ParityLedgerImmutableError(
        f"Cannot update parity ledger entry {entry_id!r} in place: parity ledger is append-only; "
        "use supersede_parity_entry() instead."
    )


def delete_parity_entry(
    catalog_dir: Path | str,
    entry_id: str,
) -> NoReturn:
    """Refuse in-place deletions: the parity ledger is strictly append-only."""
    _ = catalog_dir
    raise ParityLedgerImmutableError(
        f"Cannot delete parity ledger entry {entry_id!r}: parity ledger is append-only."
    )


def refuse_in_place_mutation(operation: str, entry_id: str | None = None) -> NoReturn:
    """Explicitly refuse any in-place mutation of parity ledger entries."""
    target = f" on entry {entry_id!r}" if entry_id else ""
    raise ParityLedgerImmutableError(
        f"Refused in-place parity ledger {operation}{target}: ledger is append-only."
    )


__all__ = [
    "ParityLedgerRecord",
    "VALID_ACTIONS",
    "_LEDGER",
    "_LEDGER_COLUMNS",
    "_LEDGER_TABLE_SCHEMA",
    "append_parity_entry",
    "compute_parity_entry_hash",
    "delete_parity_entry",
    "fold_latest_parity_entries",
    "read_ledger_fragments",
    "read_parity_ledger",
    "refuse_in_place_mutation",
    "supersede_parity_entry",
    "update_parity_entry",
    "verify_parity_ledger_chain",
    "write_ledger_fragment",
]
