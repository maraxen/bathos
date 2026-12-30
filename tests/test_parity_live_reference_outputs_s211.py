"""A live reference: its stored output is tied to its recorded calls, one input at a time (G25)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import CellEvidenceError, write_cell_evidence
from bathos.parity.grader_kinds import check_g25_manifest
from bathos.parity.ingest import ParityIngestError, _tie_outputs

X, Z = np.array([0.25, 1.5]), np.array([4.0, 7.5])


def score(x: Any) -> Any:
    return x + 1.0


def score2(x: Any) -> Any:
    return x * 3.0


def _record(side: str, fn: Any, x: Any) -> dict[str, Any]:
    with compared_call(side=side, frameworks=["none"]) as cc:
        cc.call(fn, x)
    return cc.records[0]


def _write(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    return write_cell_evidence(
        store=tmp_path / "store",
        record_id="rec-v1",
        cell_id="0123456789abcdef",
        run_id="run-1",
        **kwargs,
    )[1]


def test_records_of_another_function_are_refused(tmp_path: Path) -> None:
    calls = [_record("ours", score2, X), _record("reference", score, X)]
    with pytest.raises(CellEvidenceError, match="output digest mismatch"):
        _write(
            tmp_path,
            ours_arrays={"y": X * 3.0},
            reference_arrays={"y": X * 3.0},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=calls,
        )


def test_every_input_needs_its_own_call(tmp_path: Path) -> None:
    """The write accepts a missing call for one input. The grade does not judge that input."""
    ours = [_record("ours", score2, v) for v in (X, Z)]
    first = _record("reference", score2, X)
    keys = [c["input_sha256"] for c in ours]
    per_input = {
        key: {
            side: {"status": "accepted", "arrays": {"y": v * 3.0}} for side in ("ours", "reference")
        }
        for key, v in zip(keys, (X, Z), strict=True)
    }
    manifest = _write(
        tmp_path,
        per_input=per_input,
        input_sha256={"ours": keys, "reference": keys},
        compared_calls=[*ours, first],
    )
    found = [
        check_g25_manifest(
            manifest,
            ours_arrays={"y": v * 3.0},
            ref_arrays={"y": v * 3.0},
            dump_arrays=None,
            ref_dump_keys={},
            use={},
            input_sha=key,
        )
        for key, v in zip(keys, (X, Z), strict=True)
    ]
    assert found[0]["verdict"] is None
    assert found[1] == {"verdict": "inconclusive", "flags": ["side_not_invoked"]}


def test_a_program_whose_digest_is_not_of_the_arrays_keeps_no_measured_code() -> None:
    measured = {"status": "measured", "sources": []}
    call = {
        "side": "reference",
        "outcome": "returned",
        "output_sha256": "a" * 64,
        "code_run": measured,
    }
    calls = [dict(call), dict(call, side="ours"), dict(call, outcome="raised")]
    _tie_outputs(calls, "reference", {"y": X, "m": X > 1.0}, cell_id="c")
    assert calls[0]["output_sha256"] != "a" * 64
    assert [c["code_run"]["status"] for c in calls] == ["not_measured", "measured", "measured"]
    with pytest.raises(ParityIngestError, match="does not match container digest"):
        _tie_outputs([dict(call)], "reference", {"y": X}, cell_id="c")
