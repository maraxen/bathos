"""Ingest validation of compared-call records in cell_evidence.v1 (WP12c; spec 261123 §3.11.1, G25)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.evidence import CellEvidenceError, validate_cell_evidence, write_cell_evidence
from tests._parity_compared_calls import both_sides, matching_both_sides


def _write(tmp_path: Path, **overrides: Any) -> tuple[str, dict[str, Any]]:
    default_arr = np.arange(4.0)
    ours_a = overrides.get("ours_arrays", {"scores": default_arr})
    ref_a = overrides.get("reference_arrays", {"scores": default_arr})
    kwargs: dict[str, Any] = {
        "store": tmp_path / "store",
        "record_id": "rec-v1",
        "cell_id": "0123456789abcdef",
        "run_id": "run-1",
        "ours_arrays": ours_a,
        "reference_arrays": ref_a,
        "input_sha256": {"ours": ["a" * 64], "reference": ["b" * 64]},
        "compared_calls": matching_both_sides(ours_a, ref_a),
    }
    kwargs.update(overrides)
    return write_cell_evidence(**kwargs)


def test_manifest_without_compared_calls_is_an_ingest_error(tmp_path: Path) -> None:
    with pytest.raises(CellEvidenceError, match="compared_calls is required"):
        _write(tmp_path, compared_calls=None)


def test_side_that_runs_without_a_record_is_refused(tmp_path: Path) -> None:
    ours_only = [r for r in matching_both_sides({"scores": np.arange(4.0)}) if r["side"] == "ours"]
    with pytest.raises(CellEvidenceError, match="no returned or rejected record for side 'reference'"):
        _write(tmp_path, compared_calls=ours_only)


def test_sealed_dump_reference_needs_no_record(tmp_path: Path) -> None:
    ours_only = [r for r in matching_both_sides({"scores": np.arange(4.0)}) if r["side"] == "ours"]
    _sha, manifest = _write(
        tmp_path,
        reference_arrays=None,
        reference_dump_sha256="c" * 64,
        compared_calls=ours_only,
    )
    assert manifest["compared_calls"] == ours_only


@pytest.mark.parametrize("bad", ["", "abc", "a" * 63, "A" * 64, "g" * 64, None])
def test_entry_file_sha256_must_be_hex_or_failed_at_ingest(tmp_path: Path, bad: Any) -> None:
    records = matching_both_sides({"scores": np.arange(4.0)}, {"scores": np.arange(4.0)})
    records[0]["entry"]["file_sha256"] = bad
    pattern = r"compared_calls\[0\]\.entry\.file_sha256 must be 64 lowercase hex or failed:<reason>"
    with pytest.raises(CellEvidenceError, match=pattern):
        _write(tmp_path, compared_calls=records)


@pytest.mark.parametrize("good", ["a" * 64, "0123456789abcdef" * 4, "failed:file_too_large"])
def test_entry_file_sha256_accepts_hex_or_failed(tmp_path: Path, good: str) -> None:
    records = matching_both_sides({"scores": np.arange(4.0)}, {"scores": np.arange(4.0)})
    records[0]["entry"]["file_sha256"] = good
    _sha, manifest = _write(tmp_path, compared_calls=records)
    assert manifest["compared_calls"][0]["entry"]["file_sha256"] == good


def test_malformed_record_is_refused(tmp_path: Path) -> None:
    records = matching_both_sides({"scores": np.arange(4.0)}, {"scores": np.arange(4.0)})
    records[0]["schema"] = "something/else"
    with pytest.raises(CellEvidenceError, match=r"compared_calls\[0\].schema"):
        _write(tmp_path, compared_calls=records)


def test_ingest_refuses_output_digest_mismatch_at_runtime(tmp_path: Path) -> None:
    """Run-time G25 check (#4123) refuses mismatched compared_call output digests before storing."""
    records = matching_both_sides({"scores": np.arange(4.0)}, {"scores": np.arange(4.0)})
    for rec in records:
        rec["output_sha256"] = "f" * 64
    with pytest.raises(CellEvidenceError, match="digest mismatch"):
        _write(tmp_path, compared_calls=records)
    assert not (tmp_path / "store" / "evidence").exists()


def test_rejection_record_counts_as_an_invocation(tmp_path: Path) -> None:
    records = matching_both_sides({"scores": np.arange(4.0)}, {"scores": np.arange(4.0)})
    for rec in records:
        if rec["side"] == "reference":
            rec["outcome"] = "raised"
            rec["exception"] = "ValueError"
            rec["output_sha256"] = None
            rec.pop("output_shape", None)
    _sha, manifest = _write(tmp_path, compared_calls=records)
    assert manifest["compared_calls"][-1]["outcome"] == "raised"


def test_stripped_records_fail_validation_on_a_stored_manifest(tmp_path: Path) -> None:
    _sha, manifest = _write(tmp_path)
    broken = copy.deepcopy(manifest)
    del broken["compared_calls"]
    errors = validate_cell_evidence(broken)
    assert any("predates compared-call records" in e for e in errors)


def test_uppercase_or_short_digest_is_malformed() -> None:
    from bathos.parity.evidence import compared_call_findings

    records = both_sides()
    records[0]["input_sha256"] = "A" * 64  # uppercase is not canonical
    records[1]["output_sha256"] = "abc"
    findings = compared_call_findings({"compared_calls": records})
    assert len(findings["malformed"]) == 2, findings


def test_returned_record_needs_an_output_digest() -> None:
    from bathos.parity.evidence import compared_call_findings

    manifest = {"compared_calls": both_sides(), "ours_arrays": {"x": {}}}
    manifest["compared_calls"][0]["output_sha256"] = None
    assert any("output_sha256" in m for m in compared_call_findings(manifest)["malformed"])


def test_raised_and_deferred_records_need_no_output_digest() -> None:
    from bathos.parity.evidence import compared_call_findings

    records = both_sides()
    for rec in records:
        rec["outcome"] = "raised" if rec["side"] == "ours" else "deferred"
        rec["output_sha256"] = None
    findings = compared_call_findings({"compared_calls": records})
    assert findings == {"predates": False, "malformed": [], "not_invoked": []}


def test_a_side_with_only_failed_records_is_not_invoked() -> None:
    from bathos.parity.evidence import compared_call_findings

    records = both_sides()
    for rec in records:
        if rec["side"] == "reference":
            rec["outcome"] = "failed:RuntimeError"
            rec["output_sha256"] = None
    findings = compared_call_findings({"compared_calls": records, "reference_arrays": {"x": {}}})
    assert findings["not_invoked"] == ["reference"]


def test_missing_key_is_predates_not_malformed() -> None:
    from bathos.parity.evidence import compared_call_findings

    findings = compared_call_findings({"ours_arrays": {}})
    assert findings["predates"] is True
