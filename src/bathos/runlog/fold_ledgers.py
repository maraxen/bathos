"""Append-only ledger folds: `blast_radius_ledger`, `trust_ledger`,
`archived_items`, and submit provenance (spec "Authoritative writes":
`blast_radius.recorded`, `trust_ledger.recorded`, `archived_item.recorded`,
`submit.recorded`).

Each entity is keyed by its own record id -- a fresh `uuid4` minted at write
time and never reused (`BlastRadiusRecord.id`, `TrustLedgerRecord.id`,
`ArchivedItemRecord.record_id`, the `submit_id` `catalog.write_submit_
provenance` mints when the caller doesn't supply one) -- so there is at most
one live event per entity in practice. Each fold is still "latest by
`(ts, eid)`", not "the only event", for the same defensive reason as
`fold_edges`/`fold_anchors`: a well-formed system never produces two events
for one of these entities, but the fold must still be a total, deterministic
function of whatever the events table actually contains.
"""

from __future__ import annotations

from typing import Any

from bathos.runlog.fold_merge import dedup_import_snapshots, latest_whole_event, latest_whole_row


def _latest_data(events: list[dict], live_kind: str, imported_kind: str) -> dict | None:
    """Two-stage (spec "Fold rules") pick for an append-only ledger entity:
    a live event of `live_kind` wins outright over any `imported_kind`
    import for this entity (see `latest_whole_row`); among several imports
    (e.g. a `warm` row and its own `fragment`), the highest source-class
    precedence wins, tie-broken by latest `(ts, eid)`. Superseded import
    snapshots (spec "Snapshots") are dropped first."""
    events = dedup_import_snapshots(events)
    live = [e for e in events if e.get("kind") == live_kind]
    imported = [e for e in events if e.get("kind") == imported_kind]
    return latest_whole_row(live, imported)


def fold_blast_radius(events: list[dict]) -> dict[str, Any] | None:
    data = _latest_data(events, "blast_radius.recorded", "blast_radius.imported")
    if data is None:
        return None
    return {
        "id": data.get("id"),
        "entity_type": data.get("entity_type"),
        "entity_id": data.get("entity_id"),
        "from_state": data.get("from_state"),
        "to_state": data.get("to_state"),
        "anchor_kind": data.get("anchor_kind"),
        "anchor_value": data.get("anchor_value"),
        "matched_files": data.get("matched_files"),
        "matched_clauses": data.get("matched_clauses"),
        "shadow_verdict": data.get("shadow_verdict"),
        "match_reason": data.get("match_reason"),
        "reason": data.get("reason"),
        "amended_at": data.get("amended_at"),
    }


def fold_trust_ledger(events: list[dict]) -> dict[str, Any] | None:
    data = _latest_data(events, "trust_ledger.recorded", "trust_ledger.imported")
    if data is None:
        return None
    return {
        "id": data.get("id"),
        "run_id": data.get("run_id"),
        "output_path": data.get("output_path"),
        "content_hash": data.get("content_hash"),
        "from_state": data.get("from_state"),
        "to_state": data.get("to_state"),
        "attestation_ref": data.get("attestation_ref"),
        "amended_at": data.get("amended_at"),
        "reason": data.get("reason"),
    }


def fold_parity_ledger(events: list[dict]) -> dict[str, Any] | None:
    data = _latest_data(events, "parity_ledger.recorded", "parity_ledger.imported")
    if data is None:
        return None
    return {
        "entry_id": data.get("entry_id"),
        "entity_type": data.get("entity_type"),
        "entity_id": data.get("entity_id"),
        "action": data.get("action"),
        "payload_json": data.get("payload_json"),
        "supersedes_entry_id": data.get("supersedes_entry_id"),
        "prev_hash": data.get("prev_hash"),
        "entry_hash": data.get("entry_hash"),
        "recorded_at": data.get("recorded_at"),
    }


def fold_archived_item(events: list[dict]) -> dict[str, Any] | None:
    data = _latest_data(events, "archived_item.recorded", "archived_item.imported")
    if data is None:
        return None
    return {
        "id": data.get("id"),
        "project_slug": data.get("project_slug"),
        "event": data.get("event"),
        "kind": data.get("kind"),
        # Kept as a Python list here; the legacy warm column is a
        # JSON-encoded TEXT string, so the ingest-side writer json.dumps()s
        # this before INSERT (matching `archived_items._insert_row`).
        "paths": data.get("paths"),
        "pre_archive_sha": data.get("pre_archive_sha"),
        "stub_commit_sha": data.get("stub_commit_sha"),
        "verdict": data.get("verdict"),
        "reason": data.get("reason"),
        "superseded_by": data.get("superseded_by"),
        "bundle_sha256": data.get("bundle_sha256"),
        "bundle_path": data.get("bundle_path"),
        "archived_by": data.get("archived_by"),
        "recorded_at": data.get("recorded_at"),
        "record_id": data.get("record_id"),
        "script_sha256": data.get("script_sha256"),
        "run_ids": data.get("run_ids"),
    }


def fold_acknowledgment(events: list[dict]) -> dict[str, Any] | None:
    """Fold `validity.acknowledged` and `validity.estimand_override_recorded` events.

    Each acknowledgment record is keyed by its unique id (uuid4).
    """
    valid_events = [
        e
        for e in events
        if e.get("kind") in ("validity.acknowledged", "validity.estimand_override_recorded")
    ]
    if not valid_events:
        return None
    ev = sorted(
        valid_events,
        key=lambda e: (e.get("ts") or "", e.get("eid") or ""),
    )[-1]
    data = ev.get("data") or {}
    entity = ev.get("entity") or [None]
    return {
        "id": data.get("id") or entity[0],
        "kind": data.get("kind"),
        "entity_type": data.get("entity_type"),
        "entity_id": data.get("entity_id"),
        "run_ids": data.get("run_ids"),
        "surface": data.get("surface"),
        "reason": data.get("reason"),
        "actor": data.get("actor") or ev.get("actor") or "",
        "recorded_at": data.get("recorded_at") or ev.get("ts"),
    }


def fold_submit(events: list[dict]) -> dict[str, Any] | None:
    """`submit.recorded`'s `data` carries every legacy Parquet field except
    `submitted_at` (spec: absent from the payload) -- the event's own `ts` IS
    the submission time, so this fold takes it from there rather than the
    payload. A `submit.imported` event carries `submitted_at` directly in
    its `data` (the Parquet fragment's own column, per the spec's "`ts` is
    the source record's own time"), so it is preferred there when present,
    falling back to the event's own `ts` (its `submitted_at`, by
    construction) otherwise.

    Two-stage: only one source class exists for submit provenance
    (`submit_parquet`), so among imports this is just "latest by
    `(ts, eid)`"; a live `submit.recorded` still wins outright over any
    import (`latest_whole_event`).
    """
    events = dedup_import_snapshots(events)
    live = [e for e in events if e.get("kind") == "submit.recorded"]
    imported = [e for e in events if e.get("kind") == "submit.imported"]
    ev = latest_whole_event(live, imported)
    if ev is None:
        return None
    data = ev.get("data") or {}
    entity = ev.get("entity") or [None]
    return {
        "id": entity[0],
        "project_slug": data.get("project_slug"),
        "command": data.get("command"),
        "sidecar_sha256": data.get("sidecar_sha256"),
        "bth_submit_version": data.get("bth_submit_version"),
        "submitted_at": data.get("submitted_at") or ev.get("ts"),
        "myxcel_job_id": data.get("myxcel_job_id"),
        "slurm_job_id": data.get("slurm_job_id"),
        "stage_name": data.get("stage_name"),
    }


__all__ = [
    "fold_acknowledgment",
    "fold_archived_item",
    "fold_blast_radius",
    "fold_parity_ledger",
    "fold_submit",
    "fold_trust_ledger",
]
