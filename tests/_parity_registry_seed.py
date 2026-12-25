"""Shared helper to seed real content-addressed RegistrySnapshot + DriftRecord in tests (WP05e)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bathos.parity.store import ParityStore
from bathos.registry.models import (
    AliasEntry,
    AxisEntry,
    DriftRecord,
    KnobEntry,
    ReferenceSurface,
    RegistrySnapshot,
    compute_registry_id,
)
from bathos.registry.store import save_drift_record, save_registry

DEFAULT_TEST_COMMITS: dict[str, str] = {"test": "0" * 40}
DEFAULT_TEST_REGISTRY_ID: str = compute_registry_id(
    ReferenceSurface(commits=DEFAULT_TEST_COMMITS, knobs=()),
    (),
    (),
)
_DEFAULT_SEED_TIMESTAMP = "2026-11-24T00:00:00+00:00"


def seed_verified_registry(
    store: ParityStore | Path | str,
    *,
    knobs: Sequence[KnobEntry] = (),
    alias_map: Sequence[AliasEntry] = (),
    axes: Sequence[AxisEntry] = (),
    family: str = "test",
    commits: Mapping[str, str] | None = None,
    drift_status: str = "pass",
    drift_timestamp: str | None = None,
    drift_run_id: str | None = None,
    created_at: str = _DEFAULT_SEED_TIMESTAMP,
) -> tuple[RegistrySnapshot, DriftRecord]:
    """Save a real content-addressed :class:`RegistrySnapshot` and :class:`DriftRecord` to *store*."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    surface = ReferenceSurface(
        commits=dict(commits) if commits is not None else dict(DEFAULT_TEST_COMMITS),
        knobs=tuple(knobs),
    )
    snapshot = RegistrySnapshot.build(
        surface=surface,
        alias_map=tuple(alias_map),
        axes=tuple(axes),
        family=family,
        created_at=created_at,
    )
    manifest_path = parity_store.root / "registries" / snapshot.registry_id / "manifest.json"
    if not manifest_path.is_file():
        save_registry(parity_store, snapshot)

    ts = drift_timestamp or _DEFAULT_SEED_TIMESTAMP
    rid = drift_run_id or f"drift_seed_{snapshot.registry_id[:12]}"
    drift = DriftRecord(
        drift_run_id=rid,
        registry_id=snapshot.registry_id,
        status=drift_status,
        status_detail=drift_status,
        pinned_commits=dict(surface.commits),
        checked_commits=dict(surface.commits),
        timestamp=ts,
    )
    drift_path = parity_store.root / "drifts" / f"{rid}.json"
    if not drift_path.is_file():
        save_drift_record(parity_store, drift)
    return snapshot, drift


def seed_default_test_registry(store: ParityStore | Path | str) -> tuple[RegistrySnapshot, DriftRecord]:
    """Idempotently seed ``DEFAULT_TEST_REGISTRY_ID`` with valid drift for Ring 0/1 fixtures."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    snap, drift = seed_verified_registry(
        parity_store,
        drift_timestamp=_DEFAULT_SEED_TIMESTAMP,
        drift_run_id=f"drift_seed_{DEFAULT_TEST_REGISTRY_ID[:12]}",
    )
    # Also seed a current-time drift record so tests omitting `as_of` remain within 30d
    # regardless of wall-clock date, while tests using 2026-11-24..30 ignore this future run.
    now_id = f"drift_seed_now_{DEFAULT_TEST_REGISTRY_ID[:12]}"
    now_path = parity_store.root / "drifts" / f"{now_id}.json"
    if not now_path.is_file():
        save_drift_record(
            parity_store,
            DriftRecord(
                drift_run_id=now_id,
                registry_id=DEFAULT_TEST_REGISTRY_ID,
                status="pass",
                status_detail="pass",
                pinned_commits=dict(DEFAULT_TEST_COMMITS),
                checked_commits=dict(DEFAULT_TEST_COMMITS),
                # A little in the past: a check stamped during a wall clock step must not lie "after" a grade.
                timestamp=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
            ),
        )
    return snap, drift
