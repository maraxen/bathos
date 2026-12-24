"""`bth cleanroom audit` must not give a level that the evidence does not support (D1-D5)."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.cleanroom_audit import audit_cleanroom_record, load_cleanroom_audit
from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_policy import (
    build_l2_evidence_bundle,
    evaluate_cleanroom_hook,
)
from bathos.parity.cleanroom_session import open_session
from bathos.parity.judgement import JudgementActor
from bathos.parity.ledger import KIND_DECLARATION, append_entry
from bathos.parity.store import ParityStore
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests.test_cleanroom_audit import (
    _git_commit_file,
    _seal_fixture_session,
    _setup_wp25_workspace,
)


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


def _hook(fx: dict[str, Any], tool: str, tool_input: dict[str, Any], *, agent_id: str = "") -> Any:
    return evaluate_cleanroom_hook(
        {
            **({"agent_id": agent_id} if agent_id else {}),
            "session_id": fx["session_id"],
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(fx["repo"]),
        },
        store=fx["store"],
    )


def _record_call(
    fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict, *, hooked: bool = True
) -> None:
    _append_tool_use(fx, tool_id, tool, tool_input)
    if hooked:
        _hook(fx, tool, tool_input)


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


def test_c1_declared_spec_not_supplied_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    res = _audit(fx, spec_path=None)
    assert res["l3"] is False
    assert "SPEC_NOT_SUPPLIED" in _codes(res)


def test_c1_record_without_a_declared_spec_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, declared_spec=False)
    res = _audit(fx)
    assert res["l3"] is False
    assert "NO_DECLARED_SPEC" in _codes(res)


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
    assert "level: L1; transcript search incomplete" in out.stdout
    assert "needs a `session seal` for segment 0" in out.stdout
    assert "the deny log holds no PreToolUse hook decision" in out.stdout
    assert "SPEC_NOT_SUPPLIED" in out.stdout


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


# --- the command line with no override: the positive control, and C1 with --require-l3


def _cli_audit(fx: dict[str, Any], *extra: str) -> Any:
    return CyclopticRunner().invoke(
        cleanroom_app,
        [
            "audit",
            fx["record_id"],
            "--parity-store",
            str(fx["store_dir"]),
            "--upstream-checkout",
            str(fx["upstream"]),
            "--require-l3",
            *extra,
        ],
    )


def test_require_l3_passes_on_full_evidence_without_overrides(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    out = _cli_audit(fx, "--spec", str(fx["spec_file"]))
    assert out.exit_code == 0, out.output
    assert (
        "level: L2-hook; transcript search clean (arguments of 1 of 1 tool calls searched)"
        in out.stdout
    )
    assert "1 hook decisions for 1 tool calls" in out.stdout
    assert f"base_commit={fx['base_sha']}" in out.stdout
    assert "impl_paths=src/clean_impl.py" in out.stdout
    assert "Roles never registered: spec_author, verifier" in out.stdout


@pytest.mark.parametrize("declared_spec", [True, False])
def test_c1_require_l3_fails_without_a_spec_to_compare(tmp_path: Path, declared_spec: bool) -> None:
    fx = _setup_wp25_workspace(tmp_path, declared_spec=declared_spec)
    extra = () if declared_spec else ("--spec", str(fx["spec_file"]))
    out = _cli_audit(fx, *extra)
    assert out.exit_code == 1, out.output
    assert "transcript search incomplete" in out.stdout


# --- C2: an override cannot replace what the ledger and declaration record


def _untrailered_commit(fx: dict[str, Any]) -> str:
    return _git_commit_file(
        fx["repo"], "src/clean_impl.py", "def dot_product(xs, ys):\n    return 1.0\n", "by hand"
    )


def test_c2_later_base_commit_does_not_hide_a_commit(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    by_hand = _untrailered_commit(fx)
    _git_commit_file(
        fx["repo"],
        "src/clean_impl.py",
        "def dot_product(xs, ys):\n    return 2.0\n",
        f"agent\n\nBathos-Session: {fx['session_id']}\n",
    )
    _seal_fixture_session(fx)
    res = _audit(fx, base_commit=by_hand)
    assert res["l3"] is False
    assert {"UNMAPPED_COMMIT", "OVERRIDE_DIFFERS"} <= _codes(res)
    assert res["inputs"]["base_commit"] == fx["base_sha"]
    assert any(o["argument"] == "base_commit" for o in res["inputs"]["overrides"])


def test_c2_other_impl_path_does_not_hide_a_commit(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _untrailered_commit(fx)
    _git_commit_file(
        fx["repo"], "other/x.py", "x = 1\n", f"agent\n\nBathos-Session: {fx['session_id']}\n"
    )
    _seal_fixture_session(fx)
    res = _audit(fx, impl_paths=["other"])
    assert res["l3"] is False
    assert {"UNMAPPED_COMMIT", "OVERRIDE_DIFFERS"} <= _codes(res)
    assert res["inputs"]["impl_paths"] == ["src/clean_impl.py"]


def test_c2_edited_policy_does_not_hide_an_upstream_read(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _record_call(fx, "toolu_up", "Read", {"file_path": str(fx["up_file"])})
    _seal_fixture_session(fx)
    edited = tmp_path / "edited_policy.toml"
    text = fx["policy_path"].read_text(encoding="utf-8")
    edited.write_text(text.replace(str(fx["upstream"]), str(tmp_path / "nowhere")))
    res = _audit(fx, policy_path=edited)
    assert res["l3"] is False
    assert {"UPSTREAM_ACCESS_IN_TRANSCRIPT", "OVERRIDE_DIFFERS"} <= _codes(res)
    assert res["inputs"]["policy_sha256_by_session"][fx["session_id"]] == fx["policy_sha"]


def test_c2_matching_overrides_are_accepted(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    res = _audit(fx, base_commit=fx["base_sha"][:12], impl_paths=["./src/clean_impl.py"])
    assert res["l3"] is True, res["findings"]
    assert res["inputs"]["overrides"] == []


# --- C3: only hook decisions between open and seal, one for each tool call


def test_c3_decision_after_the_seal_does_not_give_l2(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, hook_call=False)
    set_ledger_clock(LEDGER_CLOCK + timedelta(hours=1))
    assert _hook(fx, "Read", {"file_path": str(fx["spec_file"])}).allowed
    res = _audit(fx)
    assert res["level_achieved"] == "L1"
    assert res["hook_coverage"]["decisions"] == 0
    assert res["hook_coverage"]["tool_calls"] == 1


def test_c3_call_without_a_decision_does_not_give_l2(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _record_call(fx, "toolu_2", "Bash", {"command": "ls"}, hooked=False)
    _seal_fixture_session(fx)
    res = _audit(fx)
    assert res["level_achieved"] == "L1"
    assert res["hook_coverage"] == {"decisions": 1, "tool_calls": 2, "matched": 1}
    assert any("1 of 2 tool calls" in n for n in res["notices"])


# --- W1, W2: `policy evidence` and its sentence


def test_w1_latch_alone_is_l1(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, hook_call=False)
    bundle = build_l2_evidence_bundle(fx["store"], session_id=fx["session_id"])
    assert bundle["level_achieved"] == "L1"
    assert bundle["enforced"] is False


def test_w2_proves_sentence_counts_the_denies(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, with_l2_os=False)
    assert not _hook(fx, "Read", {"file_path": str(fx["up_file"])}).allowed
    bundle = build_l2_evidence_bundle(fx["store"], session_id=fx["session_id"])
    text = " ".join(bundle["proves"])
    assert bundle["level_achieved"] == "L2-hook"
    assert "No tool-call argument" not in text
    assert "2 tool-call decision(s)" in text
    assert "1 of them denied" in text


# --- W3: missing evidence


def test_w3_without_upstream_names_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    res = _audit(fx, upstream_checkout=None)
    assert res["l3"] is False
    assert "UPSTREAM_NOT_SCANNED" in _codes(res)


def test_w3_transcript_without_tool_calls_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False, hook_call=False)
    lines = fx["transcript_file"].read_text(encoding="utf-8").splitlines()
    fx["transcript_file"].write_text(lines[0] + "\n", encoding="utf-8")
    _seal_fixture_session(fx)
    res = _audit(fx)
    assert res["l3"] is False
    assert "NO_TOOL_CALLS" in _codes(res)


def test_w3_agent_call_needs_the_subagent_transcript(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _record_call(fx, "toolu_agent", "Agent", {"prompt": "add a docstring"})
    # the subagent's own call is decided before the seal, as it would be in a real session
    _hook(fx, "Bash", {"command": "ls"}, agent_id="a1")
    _seal_fixture_session(fx)
    res = _audit(fx)
    assert res["l3"] is False
    assert "SUBAGENT_TRANSCRIPT_NOT_COLLECTED" in _codes(res)

    sub = tmp_path / "archive" / "agent-a1.jsonl"
    record = {
        "type": "assistant",
        "sessionId": fx["session_id"],
        "agentId": "a1",
        "cwd": str(fx["repo"]),
        "uuid": "s-1",
        "timestamp": "2026-12-08T10:03:00Z",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t-s", "name": "Bash", "input": {"command": "ls"}}
            ],
        },
    }
    sub.write_text(json.dumps(record) + "\n", encoding="utf-8")
    res = _audit(fx, transcript_paths=[fx["transcript_file"], sub])
    assert res["l3"] is True, res["findings"]
    assert res["level_achieved"] == "L2-hook"
    assert res["hook_coverage"] == {"decisions": 3, "tool_calls": 3, "matched": 3}


# --- W5, S1, older records


def test_w5_unknown_record_has_no_level(tmp_path: Path) -> None:
    store = ParityStore(tmp_path / "store")
    res = audit_cleanroom_record("nothing-here", store=store)
    assert res["level_achieved"] is None
    assert res["display_level"].startswith("none (no readable declaration")
    assert res["l3"] is False
    assert "NO_DECLARATION" in _codes(res)
    stored = load_cleanroom_audit(store, "nothing-here")
    assert stored is not None and stored["level_achieved"] is None


def test_s1_trailer_naming_an_unopened_session_is_stated(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _git_commit_file(
        fx["repo"], "src/clean_impl.py", "x = 1\n", "other\n\nBathos-Session: sess-ghost\n"
    )
    _seal_fixture_session(fx)
    res = _audit(fx)
    assert any(
        f["code"] == "SESSION_NOT_OPENED" and f["session_id"] == "sess-ghost"
        for f in res["findings"]
    )


def test_policy_other_than_the_declared_one_does_not_give_l2(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, declared_policy="ab12" * 16)
    res = _audit(fx)
    assert res["level_achieved"] == "L1"
    assert res["l3"] is False
    assert "DECLARED_POLICY_MISMATCH" in _codes(res)


def test_nothing_recorded_cannot_vouch_for_policy_or_base(tmp_path: Path) -> None:
    """A declaration with no session, latch or declared policy: only a marker names the policy."""
    fx = _setup_wp25_workspace(tmp_path / "full", seal=False)
    bare = ParityStore(tmp_path / "bare")
    decl = (
        '[parity]\nrecord_id = "bare"\n[implementation]\npaths = ["src/clean_impl.py"]\n'
        f'[provenance]\nimplementer_sessions = ["{fx["session_id"]}"]\n'
    )
    append_entry(
        bare,
        kind=KIND_DECLARATION,
        record_id="bare",
        declaration_sha256=bare.put_bytes(decl.encode("utf-8")),
        pair_key="bare",
        payload={"record_id": "bare"},
    )
    res = audit_cleanroom_record(
        "bare",
        store=bare,
        worktree=fx["repo"],
        base_commit=fx["base_sha"],
        transcript_paths=[fx["transcript_file"]],
    )
    assert res["l3"] is False
    assert {"POLICY_NOT_RECORDED", "OVERRIDE_UNVERIFIABLE"} <= _codes(res)


def test_w3_an_unrelated_upstream_directory_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path)
    other = tmp_path / "unrelated"
    other.mkdir()
    (other / "mod.py").write_text("def something_else():\n    return 1\n", encoding="utf-8")
    res = _audit(fx, upstream_checkout=other)
    assert res["l3"] is False
    assert "UPSTREAM_NOT_DENIED" in _codes(res)


def test_history_rewritten_after_the_seal_withholds_l3(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, seal=False)
    _untrailered_commit(fx)
    _seal_fixture_session(fx)
    message = f"by hand\n\nBathos-Session: {fx['session_id']}\n"
    subprocess.run(
        ["git", "commit", "--amend", "--no-verify", "-q", "-m", message],
        cwd=fx["repo"],
        check=True,
    )
    res = _audit(fx)
    assert res["l3"] is False
    assert "SEALED_TIP_NOT_IN_HISTORY" in _codes(res)
