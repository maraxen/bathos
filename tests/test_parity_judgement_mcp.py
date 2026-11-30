"""The judgement_record MCP tool body (spec 261123 §10.2, WP14)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bathos.parity.judgement import SCAFFOLD_RATIONALE, load_judgement
from bathos.parity.judgement_mcp import record_judgement


def _judgement(**over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "jdg_0123456789abcdef",
        "step": "choose_metric",
        "subject": "record:rec-1/use:use-1",
        "choice": "spearman_rho >= 0.98",
        "rationale": "Rank agreement is what the selection depends on.",
        "alternatives": [{"option": "max_abs_diff <= 1e-4", "why_set_aside": "too strict for float32"}],
        "wrong_if": "top-10 overlap drops below 0.9 while rho stays above 0.98",
        "actor": {"kind": "agent", "name": "specification-specialist", "dispatch_id": "dsp_0000000000000001"},
        "created_at": "2026-11-30T10:00:00+00:00",
    }
    data.update(over)
    return data


def _store(tmp_path: Path) -> str:
    root = tmp_path / "store"
    root.mkdir()
    return str(root)


def test_valid_judgement_is_recorded_and_returns_its_id(tmp_path: Path) -> None:
    store = _store(tmp_path)
    out = record_judgement(_judgement(), parity_store=store)
    assert out == {"id": "jdg_0123456789abcdef", "step": "choose_metric", "recorded": True}
    assert load_judgement(Path(store), "jdg_0123456789abcdef").step == "choose_metric"


def test_scaffold_rationale_returns_document_invalid(tmp_path: Path) -> None:
    out = record_judgement(_judgement(rationale=SCAFFOLD_RATIONALE), parity_store=_store(tmp_path))
    assert out["error_code"] == "document_invalid"
    assert "recorded" not in out


def test_secret_in_free_text_returns_document_invalid_and_no_value(tmp_path: Path) -> None:
    token = "ghp_" + "C" * 36
    out = record_judgement(_judgement(choice=f"use {token}"), parity_store=_store(tmp_path))
    assert out["error_code"] == "document_invalid"
    assert token not in out["error"]


def test_missing_transcript_returns_invalid_param_and_records_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    out = record_judgement(
        _judgement(), transcript_path=str(tmp_path / "absent.jsonl"), parity_store=store
    )
    assert out["error_code"] == "invalid_param"
    assert not (Path(store) / "judgements").exists()


def test_store_off_returns_an_error_envelope() -> None:
    out = record_judgement(_judgement(), parity_store="none")
    assert "error" in out and "error_code" in out
