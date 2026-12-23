"""`bth cleanroom audit` must not give a level that the evidence does not support (D1-D5)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.cleanroom_audit import audit_cleanroom_record
from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_policy import (
    build_l2_evidence_bundle,
    evaluate_cleanroom_hook,
)
from bathos.parity.cleanroom_session import open_session
from bathos.parity.judgement import JudgementActor
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests.test_cleanroom_audit import _git_commit_file, _setup_wp25_workspace


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _audit(fx: dict[str, Any], **over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "store": fx["store"],
        "worktree": fx["repo"],
        "impl_paths": ["src/clean_impl.py"],
        "policy_path": fx["policy_path"],
        "upstream_checkout": fx["upstream"],
        "spec_path": fx["spec_file"],
        "dispatch_records": [fx["dispatch_file"]],
        "transcript_paths": [fx["transcript_file"]],
        "base_commit": fx["base_sha"],
    }
    kwargs.update(over)
    return audit_cleanroom_record(fx["record_id"], **kwargs)


def _codes(res: dict[str, Any]) -> set[str]:
    return {f["code"] for f in res["findings"]}


def _hook(fx: dict[str, Any], tool: str, tool_input: dict[str, Any]) -> Any:
    return evaluate_cleanroom_hook(
        {
            "session_id": fx["session_id"],
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(fx["repo"]),
        },
        store=fx["store"],
    )


def _append_tool_use(fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict) -> None:
    record = {
        "type": "assistant",
        "sessionId": fx["session_id"],
        "cwd": str(fx["repo"]),
        "uuid": tool_id,
        "timestamp": "2026-12-08T10:02:00Z",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_id, "name": tool, "input": tool_input}],
        },
    }
    with fx["transcript_file"].open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


# --- D1


def test_d1_unsealed_implementer_session_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    res = _audit(fx)
    assert res["l3"] is False
    assert "SEGMENT_UNSEALED" in _codes(res)


def test_d1_session_without_transcript_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    res = _audit(fx, transcript_paths=[])
    assert res["l3"] is False
    assert "TRANSCRIPT_NOT_COLLECTED" in _codes(res)


# --- D2


def test_d2_audit_does_not_award_l2_without_a_hook_call(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, hook_call=False)
    bundle = build_l2_evidence_bundle(fx["store"], session_id=fx["session_id"])
    assert "no_hook_decision" in bundle["reasons"]

    res = _audit(fx)
    assert res["level_achieved"] == "L1"
    assert res["l2_evidence_by_session"][fx["session_id"]]["level_achieved"] == "L1"
    assert res["l3"] is True  # L3 is reported beside the enforced level
    assert any("hook decision" in n for n in res["notices"])
    evidence = res["l2_evidence_by_session"][fx["session_id"]]
    assert "denied probe read" not in " ".join(evidence["proves"])
    assert "That the implementer did not read upstream" in evidence["does_not_prove"]


# --- D3


def test_d3_commit_after_seal_with_forged_trailer_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    _git_commit_file(
        fx["repo"],
        "src/clean_impl.py",
        "def dot_product(xs, ys, factor=1.0):\n    return 0.0\n",
        f"Hand edit\n\nBathos-Session: {fx['session_id']}\n",
    )
    res = _audit(fx)
    assert res["l3"] is False
    assert "POST_SEAL_ACTIVITY" in _codes(res)


def test_d3_code_present_at_first_open_is_stated(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, preexisting=True)
    res = _audit(fx)
    assert any("before the first implementer open" in n for n in res["notices"])


# --- D4


def test_d4_deny_absent_from_transcript_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    assert not _hook(fx, "Read", {"file_path": str(fx["up_file"])}).allowed
    res = _audit(fx)
    assert res["l3"] is False
    assert "DENY_NOT_IN_TRANSCRIPT" in _codes(res)
    assert res["deny_count"] == 1
    assert res["deny_log"][0]["in_transcript"] is False


def test_d4_deny_present_in_transcript_is_counted_and_matched(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    tool_input = {"file_path": str(fx["up_file"])}
    _append_tool_use(fx, "toolu_deny", "Read", tool_input)
    _hook(fx, "Read", tool_input)
    res = _audit(fx)
    assert res["deny_count"] == 1
    assert res["deny_log"][0]["in_transcript"] is True
    assert "DENY_NOT_IN_TRANSCRIPT" not in _codes(res)


def test_d4_one_transcript_call_does_not_cover_two_denies(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    tool_input = {"file_path": str(fx["up_file"])}
    _append_tool_use(fx, "toolu_deny", "Read", tool_input)
    _hook(fx, "Read", tool_input)
    _hook(fx, "Read", tool_input)
    # the same transcript given twice is still one call
    res = _audit(fx, transcript_paths=[fx["transcript_file"], fx["transcript_file"]])
    assert [d["in_transcript"] for d in res["deny_log"]] == [True, False]
    assert res["l3"] is False


# --- D5


def test_d5_spec_that_differs_from_declared_sha_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    fx["spec_file"].write_text("# Functional Specification\n\nAdd two numbers.\n")
    res = _audit(fx)
    assert res["l3"] is False
    assert "SPEC_SHA256_MISMATCH" in _codes(res)


def test_d5_declared_spec_not_supplied_is_stated(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    res = _audit(fx, spec_path=None)
    assert any("not compared" in n for n in res["notices"])


# --- an old record, the CLI text, overlapping segments


def test_old_record_without_seal_or_hook_decision_audits_and_says_why(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False, hook_call=False)
    out = CyclopticRunner().invoke(
        cleanroom_app,
        [
            "audit",
            fx["record_id"],
            "--parity-store",
            str(fx["store_dir"]),
            "--worktree",
            str(fx["repo"]),
            "--policy",
            str(fx["policy_path"]),
            "--transcript",
            str(fx["transcript_file"]),
            "--dispatch-record",
            str(fx["dispatch_file"]),
        ],
    )
    assert out.exit_code == 0, out.output
    assert "display_level=L1 l3=False" in out.stdout
    assert "L3 needs a `session seal` for segment 0" in out.stdout
    assert "the deny log holds no PreToolUse hook decision" in out.stdout
    assert "The declared spec was not compared" in out.stdout


def test_overlapping_implementer_segments_withhold_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    person = JudgementActor(kind="person", name="Marielle Rossi")
    open_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        surface="claude_code",
        pair=SessionPair("sess-impl-02", "dsp_0000111122223333"),
        opened_by=person,
        prompt_author=person,
        worktree=fx["repo"],
    )
    assert "OVERLAPPING_SEGMENTS" in _codes(_audit(fx))
