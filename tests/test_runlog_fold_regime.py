"""Tests for preserving parity_regime in runlog folding."""

from __future__ import annotations

import json

from bathos.runlog.fold_runs import fold_run


def test_fold_run_preserves_parity_regime_across_started_and_finished() -> None:
    events = [
        {
            "v": 1,
            "eid": "e1",
            "kind": "run.started",
            "entity": ["run_001"],
            "ts": "2026-12-03T10:00:00Z",
            "data": {
                "project_slug": "proj",
                "metadata": json.dumps(
                    {"parity_regime": {"multichain": False, "scored_scope": "all"}}
                ),
            },
        },
        {
            "v": 1,
            "eid": "e2",
            "kind": "run.finished",
            "entity": ["run_001"],
            "ts": "2026-12-03T10:05:00Z",
            "data": {
                "status": "completed",
                "exit_code": 0,
                "metadata": json.dumps(
                    {"parity_regime": {"multichain": True, "scored_scope": "designable_only"}}
                ),
            },
        },
    ]

    row = fold_run(events)
    assert row["metadata"] == {
        "parity_regime": {"multichain": True, "scored_scope": "designable_only"},
    }


def test_fold_run_keeps_parity_regime_from_started_when_finished_omits_it() -> None:
    events = [
        {
            "v": 1,
            "eid": "e1",
            "kind": "run.started",
            "entity": ["run_002"],
            "ts": "2026-12-03T10:00:00Z",
            "data": {
                "project_slug": "proj",
                "metadata": json.dumps({"parity_regime": {"device": "gpu"}}),
            },
        },
        {
            "v": 1,
            "eid": "e2",
            "kind": "run.finished",
            "entity": ["run_002"],
            "ts": "2026-12-03T10:05:00Z",
            "data": {
                "status": "completed",
                "exit_code": 0,
                "metadata": json.dumps({"x": 1.0}),
            },
        },
    ]

    row = fold_run(events)
    assert row["metadata"] == {"parity_regime": {"device": "gpu"}}


def test_fold_run_without_parity_regime_keeps_empty_metadata() -> None:
    events = [
        {
            "v": 1,
            "eid": "e1",
            "kind": "run.started",
            "entity": ["run_003"],
            "ts": "2026-12-03T10:00:00Z",
            "data": {
                "project_slug": "proj",
                "metadata": json.dumps({"ordinary": 1}),
            },
        },
        {
            "v": 1,
            "eid": "e2",
            "kind": "run.finished",
            "entity": ["run_003"],
            "ts": "2026-12-03T10:05:00Z",
            "data": {
                "status": "completed",
                "exit_code": 0,
                "metadata": json.dumps({"ordinary": 2}),
            },
        },
    ]

    row = fold_run(events)
    assert row["metadata"] == {}
