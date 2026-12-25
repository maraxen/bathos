"""Transcript calls against the hook's deny log, and what a stored audit still shows.

All transcripts here are invented. The record shapes (``assistant``, ``user`` with
``tool_result``, ``api-request-blob``, ``attachment``) follow what Claude Code writes.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.cleanroom_audit import audit_cleanroom_record, cleanroom_audit_path
from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_mcp import policy_latch_payload
from bathos.parity.cleanroom_policy import (
    build_l2_evidence_bundle,
    deny_log_path,
    evaluate_cleanroom_hook,
    load_session_latch,
)
from bathos.parity.cleanroom_session import SessionPair, open_session, seal_session
from bathos.parity.judgement import JudgementActor, append_judgement
from bathos.parity.ledger import (
    KIND_DECLARATION,
    append_entry,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.record_audit import _check_cleanroom_links
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests.test_cleanroom_audit import (
    _git_commit_file,
    _seal_fixture_session,
    _setup_wp25_workspace,
)


@pytest.fixture(autouse=True)
def _pin_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _fx(tmp_path: Path, **kw: Any) -> dict[str, Any]:
    """A workspace whose implementer segment is still open."""
    return _setup_wp25_workspace(tmp_path, **{"seal": False, "with_l2_os": False, **kw})


def _audit(fx: dict[str, Any], **over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "store": fx["store"],
        "worktree": fx["repo"],
        "policy_path": fx["policy_path"],
        "upstream_checkout": fx["upstream"],
        "spec_path": fx["spec_file"],
        "dispatch_records": [fx["dispatch_file"]],
        "transcript_paths": [fx["transcript_file"]],
    }
    kwargs.update(over)
    return audit_cleanroom_record(fx["record_id"], **kwargs)


def _sealed_audit(fx: dict[str, Any], **over: Any) -> dict[str, Any]:
    _seal_fixture_session(fx)
    return _audit(fx, **over)


def _codes(res: dict[str, Any]) -> set[str]:
    return {f["code"] for f in res["findings"]}


def _write(fx: dict[str, Any], record: dict[str, Any], path: Path | None = None) -> None:
    base = {"sessionId": fx["session_id"], "cwd": str(fx["repo"])}
    with (path or fx["transcript_file"]).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**base, **record}) + "\n")


def _use(fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict, **extra: Any) -> None:
    _write(
        fx,
        {
            "type": "assistant",
            "uuid": f"u-{tool_id}",
            "timestamp": "2026-12-08T10:02:00Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": tool_id, "name": tool, "input": tool_input}],
            },
            **extra,
        },
    )


def _blob(fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict) -> None:
    """A request copy of an assistant message: same block id, no uuid."""
    _write(
        fx,
        {
            "type": "api-request-blob",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": tool_id, "name": tool, "input": tool_input}],
            },
        },
    )


def _result(fx: dict[str, Any], tool_id: str, text: str, *, error: bool = True) -> None:
    _write(
        fx,
        {
            "type": "user",
            "uuid": f"r-{tool_id}",
            "timestamp": "2026-12-08T10:02:01Z",
            "toolUseResult": text,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "is_error": error,
                        "content": text,
                    }
                ],
            },
        },
    )


def _hook(
    fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict, *, agent_id: str = ""
) -> Any:
    return evaluate_cleanroom_hook(
        {
            **({"agent_id": agent_id} if agent_id else {}),
            **({"tool_use_id": tool_id} if tool_id else {}),
            "session_id": fx["session_id"],
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(fx["repo"]),
        },
        store=fx["store"],
    )


def _call(fx: dict[str, Any], tool_id: str, tool: str, tool_input: dict) -> None:
    _use(fx, tool_id, tool, tool_input)
    _hook(fx, tool_id, tool, tool_input)


def _assert_clean(res: dict[str, Any]) -> None:
    assert res["l3"] is True, res["findings"]
    assert res["level_achieved"] == "L2-hook", res["notices"]


def _assert_no_l2(res: dict[str, Any]) -> None:
    assert res["level_achieved"] == "L1", res["notices"]


def _said(res: dict[str, Any], *words: str) -> bool:
    return any(all(w in n for w in words) for n in res["notices"])


# --- 1. matching by tool_use_id


def test_hook_logs_the_tool_use_id(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    last = json.loads(deny_log_path(fx["store"]).read_text().splitlines()[-1])
    assert last["tool_use_id"] == "toolu_a"


def test_request_copy_with_other_input_is_not_a_second_call(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    tool_input = {"file_path": "x.py", "old_string": "a", "new_string": "b", "replace_all": False}
    _call(fx, "toolu_a", "Edit", tool_input)
    _blob(fx, "toolu_a", "Edit", {"file_path": "x.py", "old_string": "a", "new_string": "b"})
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert res["hook_coverage"] == {"decisions": 2, "tool_calls": 2, "matched": 2}


def test_request_copy_is_still_scanned_for_upstream_access(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Read", {"file_path": "x.py"})
    _blob(fx, "toolu_a", "Read", {"file_path": str(fx["up_file"])})
    res = _sealed_audit(fx)
    assert res["l3"] is False
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(res)


def test_same_id_other_input_that_is_allowed_keeps_l2_and_says_so(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_a", "Bash", {"command": "ls -l"})
    _hook(fx, "toolu_a", "Bash", {"command": "ls"})
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert _said(res, "toolu_a", "differs")


def test_same_id_other_input_that_is_denied_withholds_l2(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_a", "Read", {"file_path": str(fx["up_file"])})
    _hook(fx, "toolu_a", "Read", {"file_path": "x.py"})
    res = _sealed_audit(fx)
    _assert_no_l2(res)
    assert _said(res, "toolu_a", "differs")


def test_log_without_ids_is_matched_by_digest_and_says_so(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_a", "Bash", {"command": "ls"})
    _hook(fx, "", "Bash", {"command": "ls"})
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert _said(res, "matched by argument digest")


def test_hook_wired_twice_is_one_decision(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _hook(fx, "toolu_a", "Bash", {"command": "ls"})
    _assert_clean(_sealed_audit(fx))


def test_calls_without_uuid_or_id_count_separately(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    row = {
        "type": "assistant",
        "timestamp": "2026-12-08T10:02:00Z",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}],
        },
    }
    _write(fx, row)
    _write(fx, row)
    _hook(fx, "", "Bash", {"command": "ls"})
    res = _sealed_audit(fx)
    _assert_no_l2(res)
    assert res["hook_coverage"]["tool_calls"] == 3


def test_unmatched_calls_are_named(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_unhooked", "Bash", {"command": "ls"})
    res = _sealed_audit(fx)
    _assert_no_l2(res)
    assert _said(res, "Bash", "toolu_unhooked")


# --- 2. a decision that no transcript holds


def test_allowed_decision_without_a_call_withholds_l3(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    assert _hook(fx, "toolu_ghost", "Bash", {"command": "cat notes"}).allowed
    res = _sealed_audit(fx)
    assert res["l3"] is False
    assert "DECISION_NOT_IN_TRANSCRIPT" in _codes(res)


# --- 4. calls that never ran


@pytest.mark.parametrize(
    "text",
    [
        "<tool_use_error>InputValidationError: Bash failed</tool_use_error>",
        "<tool_use_error>File has not been read yet. Read it first.</tool_use_error>",
        "<tool_use_error>String to replace not found in file.</tool_use_error>",
        "<tool_use_error>Found 3 matches of the string to replace</tool_use_error>",
        "The user doesn't want to proceed with this tool use. The tool use was rejected.",
    ],
)
def test_call_that_never_ran_needs_no_decision(tmp_path: Path, text: str) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_n", "Edit", {"file_path": "x.py"})
    _result(fx, "toolu_n", text)
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert [c["tool_use_id"] for c in res["calls_never_run"]] == ["toolu_n"]
    assert _said(res, "never ran", "toolu_n")


@pytest.mark.parametrize(
    ("tool", "text", "error"),
    [
        ("Bash", "Exit code 1\n<tool_use_error>InputValidationError: faked", True),
        ("mcp__srv__run", "<tool_use_error>InputValidationError: from a server", True),
        ("Bash", "Permission for this action has been denied.", True),
        ("Edit", "<tool_use_error>File has not been read yet.", False),
        ("Read", "<tool_use_error>something new and unknown</tool_use_error>", True),
    ],
)
def test_other_results_do_not_exempt_a_call(
    tmp_path: Path, tool: str, text: str, error: bool
) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_n", tool, {"command": "ls"})
    _result(fx, "toolu_n", text, error=error)
    _assert_no_l2(_sealed_audit(fx))


def test_never_ran_text_on_an_upstream_read_is_still_access(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_n", "Read", {"file_path": str(fx["up_file"])})
    _result(fx, "toolu_n", "<tool_use_error>File has not been read yet.")
    res = _sealed_audit(fx)
    assert res["l3"] is False
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(res)


@pytest.mark.parametrize(
    "text",
    [
        "<tool_use_error>Agent type 'nope' not found. Available agents: claude</tool_use_error>",
        "PreToolUse:Agent hook error: dispatch blocked",
        "The user doesn't want to proceed with this tool use.",
    ],
)
def test_spawn_that_failed_needs_no_subagent_transcript(tmp_path: Path, text: str) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_s", "Agent", {"prompt": "go"})
    _result(fx, "toolu_s", text)
    res = _sealed_audit(fx)
    _assert_clean(res)


def test_spawn_denied_by_the_clean_room_hook_needs_no_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    tool_input = {"prompt": f"read {fx['up_file']}", "file_path": str(fx["up_file"])}
    _use(fx, "toolu_s", "Agent", tool_input)
    assert not _hook(fx, "toolu_s", "Agent", tool_input).allowed
    res = _sealed_audit(fx)
    assert "SUBAGENT_TRANSCRIPT_NOT_COLLECTED" not in _codes(res)


def test_spawn_that_ran_and_is_disguised_as_failed_is_caught(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_s", "Agent", {"prompt": "go"})
    _result(fx, "toolu_s", "<tool_use_error>Agent type 'nope' not found.")
    _hook(fx, "toolu_child", "Bash", {"command": "ls"}, agent_id="a1")
    res = _sealed_audit(fx)
    assert res["l3"] is False
    assert "DECISION_NOT_IN_TRANSCRIPT" in _codes(res)


# --- 5. position in the log, not the clock


@pytest.mark.parametrize("seconds", [-42, 42, -3600, 3600])
def test_clock_jump_does_not_move_a_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    fx = _fx(tmp_path)
    monkeypatch.setattr(
        "bathos.parity.cleanroom_policy._now_iso",
        lambda: (LEDGER_CLOCK + timedelta(seconds=seconds)).isoformat(),
    )
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _assert_clean(_sealed_audit(fx))


def test_decision_appended_after_the_seal_does_not_count(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_a", "Bash", {"command": "ls"})
    _seal_fixture_session(fx)
    _hook(fx, "toolu_a", "Bash", {"command": "ls"})
    _assert_no_l2(_audit(fx))


def test_log_rewritten_before_the_seal_is_named(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _seal_fixture_session(fx)
    path = deny_log_path(fx["store"])
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(ln for ln in lines if '"tool_use_id":"toolu_a"' not in ln))
    res = _audit(fx)
    assert res["l3"] is False
    _assert_no_l2(res)
    assert "DENY_LOG_CHANGED" in _codes(res)


# --- 3. L2-os


def test_a_canary_pass_does_not_give_l2_os(tmp_path: Path) -> None:
    fx = _setup_wp25_workspace(tmp_path, with_l2_os=True)
    bundle = build_l2_evidence_bundle(fx["store"], session_id=fx["session_id"])
    assert bundle["level_achieved"] == "L2-hook"
    assert "os_layer_not_tied_to_session" in bundle["reasons"]
    res = _audit(fx)
    assert res["level_achieved"] == "L2-hook"
    assert _said(res, "L2-os", "canary")


# --- 6. attachments


@pytest.mark.parametrize("key", ["filename", "path"])
def test_attached_upstream_file_withholds_l3(tmp_path: Path, key: str) -> None:
    fx = _fx(tmp_path)
    _write(fx, {"type": "attachment", "attachment": {"type": "file", key: str(fx["up_file"])}})
    res = _sealed_audit(fx)
    assert res["l3"] is False
    assert "UPSTREAM_ATTACHED_IN_TRANSCRIPT" in _codes(res)


def test_hook_message_quoting_a_denied_path_is_not_an_attachment(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _write(
        fx,
        {
            "type": "attachment",
            "attachment": {"type": "hook_success", "content": f"denied {fx['up_file']}"},
        },
    )
    _write(fx, {"type": "attachment", "attachment": {"type": "file", "filename": "x.py"}})
    _assert_clean(_sealed_audit(fx))


# --- 7. stored audits


def _links(fx: dict[str, Any]) -> dict[str, Any]:
    breaks: list[dict[str, Any]] = []
    return _check_cleanroom_links(
        store=fx["store"],
        record_id=fx["record_id"],
        declaration={"provenance": {"clean_room": True}},
        result_obj={"clean_room": True},
        breaks=breaks,
    )


def test_stored_audit_is_current_until_head_moves(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    _audit(fx)
    links = _links(fx)
    assert links["level_achieved"] == "L2-hook"
    assert links["stale_reasons"] == []

    _git_commit_file(fx["repo"], "notes.txt", "n\n", "notes")
    links = _links(fx)
    assert links["level_achieved"] is None
    assert links["l3"] is None
    assert links["stale_level_achieved"] == "L2-hook"
    assert any("HEAD" in r for r in links["stale_reasons"])


def test_stored_audit_of_an_older_format_is_not_current(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    _audit(fx)
    path = cleanroom_audit_path(fx["store"], fx["record_id"])
    old = json.loads(path.read_text())
    body = {k: v for k, v in old.items() if k not in ("sha256", "inputs")}
    body["schema_version"] = "cleanroom_audit.v1"
    raw = (
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode()
    from bathos.parity.cleanroom_audit import _sha256_canonical

    sha = fx["store"].put_bytes(raw)
    assert sha == _sha256_canonical(body)
    path.write_text(json.dumps({**body, "sha256": sha}))
    links = _links(fx)
    assert links["level_achieved"] is None
    assert any("older" in r for r in links["stale_reasons"])


# --- 8. judgements


def test_audit_takes_no_judgement_arguments() -> None:
    params = inspect.signature(audit_cleanroom_record).parameters
    assert "commit_judgements" not in params
    assert "spec_adjudications" not in params


def test_judgement_of_another_step_does_not_cover_a_commit(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    sha = _git_commit_file(fx["repo"], "src/clean_impl.py", "x = 1\n", "untrailered")
    append_judgement(
        fx["store_dir"],
        {
            "id": "jdg_aaaabbbbcccc0007",
            "step": "declare_knob",
            "subject": f"commit:{sha}",
            "choice": fx["session_id"],
            "rationale": "a judgement about something else",
            "wrong_if": "differs",
            "actor": {"kind": "person", "name": "A Person"},
            "created_at": "2026-12-08T10:15:00Z",
        },
    )
    assert "UNMAPPED_COMMIT" in _codes(_audit(fx))


# --- 9. notices beside the level


def test_level_notices_say_no_call_could_have_written_the_code(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    res = _audit(fx)
    assert any("could have written" in n for n in res["level_notices"])
    out = CyclopticRunner().invoke(
        cleanroom_app,
        ["audit", fx["record_id"], "--parity-store", str(fx["store"].root)],
    )
    head = out.stdout.split("audited:")[0]
    assert "could have written" in head, out.stdout


def test_level_notices_list_the_commits_of_code_present_at_open(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True, preexisting=True)
    res = _audit(fx)
    stub = [n for n in res["level_notices"] if "before the first implementer open" in n]
    assert stub and "commit" in stub[0]

    sha = subprocess.run(
        ["git", "log", "--format=%H", "--grep=^stub$"],
        cwd=fx["repo"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0]
    assert sha[:12] in stub[0]


# --- real transcript shapes that must not fail an honest audit


def test_line_separator_inside_a_string_is_not_a_corrupt_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    row = {
        "type": "user",
        "sessionId": fx["session_id"],
        "message": {"role": "user", "content": "one\u2028two"},
    }
    with fx["transcript_file"].open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    _assert_clean(_sealed_audit(fx))


@pytest.mark.parametrize(
    "text",
    [
        "[Tool call skipped: the turn paused before this call ran.",
        "<tool_use_error>Cannot read '/dev/zero': this path names a device.",
        "<tool_use_error>No-op: there is no active EnterWorktree session.",
    ],
)
def test_other_harness_rejections_never_ran(tmp_path: Path, text: str) -> None:
    fx = _fx(tmp_path)
    _use(fx, "toolu_n", "Grep", {"pattern": "a"})
    _result(fx, "toolu_n", text)
    _assert_clean(_sealed_audit(fx))


def test_upstream_not_denied_says_which_paths_are_denied(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    other = tmp_path / "other_pkg"
    other.mkdir()
    (other / "mod.py").write_text("def unrelated_name(a, b):\n    return a + b\n")
    res = _audit(fx, upstream_checkout=other)
    message = next(f["message"] for f in res["findings"] if f["code"] == "UPSTREAM_NOT_DENIED")
    assert str(fx["upstream"].resolve()) in message
    assert "same path" in message


def test_checkout_of_the_sealed_commit_is_the_way_out_after_a_squash(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    repo, tip = fx["repo"], fx["impl_commit"]

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("reset", "--soft", fx["base_sha"])
    git("commit", "--no-verify", "-m", "squashed")
    res = _audit(fx)
    finding = next(f for f in res["findings"] if f["code"] == "SEALED_TIP_NOT_IN_HISTORY")
    assert "git worktree add" in finding["message"]

    sealed = tmp_path / "sealed_checkout"
    git("worktree", "add", str(sealed), tip)
    res = _audit(fx, worktree=sealed)
    assert res["l3"] is True, res["findings"]


def test_call_that_only_a_request_copy_holds_is_counted(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _blob(fx, "toolu_only_copy", "Bash", {"command": "ls"})
    res = _sealed_audit(fx)
    _assert_no_l2(res)
    assert _said(res, "toolu_only_copy")


@pytest.mark.parametrize("how", ["never_ran", "denied"])
def test_an_edit_that_did_nothing_does_not_hide_the_no_writer_notice(
    tmp_path: Path, how: str
) -> None:
    fx = _fx(tmp_path)
    if how == "never_ran":
        _use(fx, "toolu_e", "Edit", {"file_path": "x.py"})
        _result(fx, "toolu_e", "<tool_use_error>String to replace not found in file.")
    else:
        _call(fx, "toolu_e", "Edit", {"file_path": str(fx["up_file"])})
    res = _sealed_audit(fx)
    assert any("could have written" in n for n in res["level_notices"])


# --- what the text says


def _text(fx: dict[str, Any]) -> str:
    return (
        CyclopticRunner()
        .invoke(
            cleanroom_app,
            [
                "audit",
                fx["record_id"],
                "--parity-store",
                str(fx["store"].root),
                "--worktree",
                str(fx["repo"]),
                "--upstream-checkout",
                str(fx["upstream"]),
                "--spec",
                str(fx["spec_file"]),
                "--dispatch-record",
                str(fx["dispatch_file"]),
                "--transcript",
                str(fx["transcript_file"]),
            ],
        )
        .stdout
    )


def _no_rank(text: str) -> None:
    import re

    assert not re.search(r"\bL3\b", text), text


def test_clean_search_is_written_in_words(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    res = _audit(fx)
    assert res["l3"] is True
    assert (
        res["display_level"]
        == "L2-hook; transcript search clean (arguments of 1 of 1 tool calls searched)"
    )
    out = _text(fx)
    assert res["display_level"] in out
    assert "separate from the L levels" in out
    _no_rank(out)


def test_search_that_found_access_is_not_clean_and_says_why(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_u", "Read", {"file_path": str(fx["up_file"])})
    res = _sealed_audit(fx)
    assert "transcript search not clean" in res["display_level"]
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in res["display_level"]
    _no_rank(_text(fx))


def test_search_with_missing_evidence_is_incomplete(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    res = _audit(fx)
    assert "transcript search incomplete" in res["display_level"]
    assert "SEGMENT_UNSEALED" in res["display_level"]
    _no_rank(_text(fx))


def test_record_without_a_specification_gets_no_level(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True, declared_spec=False)
    res = _audit(fx)
    assert res["level_achieved"] is None
    assert res["display_level"].startswith("none (the record declares no specification")
    assert res["l3"] is False
    for bundle in res["l2_evidence_by_session"].values():
        assert bundle["level_achieved"] is None
    out = CyclopticRunner().invoke(
        cleanroom_app,
        [
            "policy",
            "evidence",
            "--session-id",
            fx["session_id"],
            "--parity-store",
            str(fx["store"].root),
        ],
    )
    assert "level_achieved=none" in out.stdout, out.output


def test_parity_audit_links_carry_the_words(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    res = _audit(fx)
    assert _links(fx)["display_level"] == res["display_level"]


def test_report_says_the_search_is_separate_from_the_levels() -> None:
    from bathos.parity.report import _level_achieved_text

    text = _level_achieved_text({"clean_room": True, "level_achieved": "not computed"})
    assert "separate from the L levels" in text
    _no_rank(text)


def test_no_shipped_skill_text_ranks_the_search_as_a_level() -> None:
    import re

    skills = Path(__file__).resolve().parents[1] / "agent_assets" / "skills"
    named = [
        *skills.glob("*/references/parity-cleanroom-and-ledger.md"),
        skills / "porting-with-parity" / "references" / "clean-room-order.md",
        skills / "parity-report" / "SKILL.md",
        skills / "using-bathos" / "SKILL.md",
    ]
    for path in named:
        text = path.read_text(encoding="utf-8").replace("--require-l3", "")
        assert not re.search(r"\bL3\b", text), path


# --- broken transcript lines


def _raw(fx: dict[str, Any], line: str) -> None:
    with fx["transcript_file"].open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _line(fx: dict[str, Any], tool_id: str, tool_input: dict[str, Any]) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "sessionId": fx["session_id"],
            "cwd": str(fx["repo"]),
            "uuid": f"u-{tool_id}",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": tool_id, "name": "Bash", "input": tool_input}
                ],
            },
        }
    )


def test_two_complete_records_on_one_line_are_both_read(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _raw(fx, _line(fx, "toolu_a", {"command": "ls"}) + _line(fx, "toolu_b", {"command": "pwd"}))
    _hook(fx, "toolu_a", "Bash", {"command": "ls"})
    _hook(fx, "toolu_b", "Bash", {"command": "pwd"})
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert res["hook_coverage"]["tool_calls"] == 3


def test_broken_line_withholds_and_says_where(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    broken = _line(fx, "toolu_lost", {"command": "cat x"})[:60]
    _raw(fx, broken + _line(fx, "toolu_a", {"command": "ls"}))
    _raw(fx, broken)
    _hook(fx, "toolu_a", "Bash", {"command": "ls"})
    res = _audit(fx)
    assert res["l3"] is False
    _assert_no_l2(res)
    finding = next(f for f in res["findings"] if f["code"] == "TRANSCRIPT_CORRUPT")
    last = len(fx["transcript_file"].read_text().splitlines())
    assert finding["lines"] == [last - 1, last]
    assert str(fx["transcript_file"]) in finding["message"]
    assert "2 broken line(s)" in finding["message"]
    assert "Do not edit" in finding["message"]
    # the complete record behind the broken part is read, not hidden
    assert res["hook_coverage"]["tool_calls"] == 2


def test_upstream_read_behind_a_broken_part_is_seen(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    record = json.loads(_line(fx, "toolu_u", {"command": "x"}))
    record["message"]["content"][0].update(name="Read", input={"file_path": str(fx["up_file"])})
    _raw(fx, '{"type":"assist' + json.dumps(record))
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(_audit(fx))


def test_seal_counts_the_broken_lines(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _raw(fx, '{"type":"assist')
    _raw(fx, '{"type":"us')
    with pytest.raises(Exception, match=r"2 broken line\(s\) at line\(s\) 3, 4"):
        _seal_fixture_session(fx)


def test_calls_covered_counts_what_the_search_examined_not_hook_decisions(tmp_path: Path) -> None:
    res = _audit(_fx(tmp_path, seal=True, hook_call=False))
    assert (
        res["display_level"]
        == "L1; transcript search clean (arguments of 1 of 1 tool calls searched)"
    )
    assert res["hook_coverage"]["matched"] == 0


def test_policy_evidence_without_a_declaration_gives_no_level(tmp_path: Path) -> None:
    out = CyclopticRunner().invoke(
        cleanroom_app,
        [
            "policy",
            "evidence",
            "--session-id",
            "never-latched",
            "--parity-store",
            str(tmp_path / "empty-store"),
        ],
    )
    assert "level_achieved=none" in out.stdout, out.output
    assert "specification" in out.stdout


def test_l1_means_one_thing_everywhere() -> None:
    from bathos.parity.cleanroom_policy import L1_PROVES

    skills = Path(__file__).resolve().parents[1] / "agent_assets" / "skills"
    for path in [
        *skills.glob("*/references/parity-cleanroom-and-ledger.md"),
        skills / "porting-with-parity" / "references" / "clean-room-order.md",
    ]:
        text = path.read_text(encoding="utf-8")
        row = next(ln for ln in text.splitlines() if ln.startswith(("| `L1`", "| **L1**")))
        assert L1_PROVES[0] in row, path
        assert "existed before" in row.split("|")[-2], path


# --- everything declared, opened or logged must be accounted for


def _redeclare(fx: dict[str, Any], change: Any) -> None:
    """Append the record's declaration again with *change* applied to its text."""
    store = fx["store"]
    last = [
        e
        for e in read_entries(store.root)
        if e.kind == KIND_DECLARATION and e.record_id == fx["record_id"]
    ][-1]
    text = change(store.get_bytes(last.declaration_sha256).decode("utf-8"))
    append_entry(
        store,
        kind=KIND_DECLARATION,
        record_id=fx["record_id"],
        declaration_sha256=store.put_bytes(text.encode("utf-8")),
        pair_key=pair_key_string(pair_identity_key(tomllib.loads(text))),
        payload={"record_id": fx["record_id"]},
    )


def _sessions_declared(fx: dict[str, Any], *names: str) -> None:
    listed = ", ".join(f'"{n}"' for n in names)
    _redeclare(
        fx,
        lambda text: text.replace(
            f'implementer_sessions = ["{fx["session_id"]}"]', f"implementer_sessions = [{listed}]"
        ),
    )


def _reopen(fx: dict[str, Any]) -> None:
    """Open segment 1; segment 0 must be sealed."""
    person = JudgementActor(kind="person", name="A Person")
    latch = load_session_latch(fx["store"], fx["session_id"])
    assert latch is not None
    spec_sha = hashlib.sha256(fx["spec_file"].read_bytes()).hexdigest()
    open_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        segment=1,
        surface="claude_code",
        pair=SessionPair(fx["session_id"], "dsp_aabbccddeeff0011"),
        opened_by=person,
        prompt_author=person,
        prompt_sha256=spec_sha,
        deny_policy_sha256=latch.deny_policy_sha256,
        worktree=fx["repo"],
        spec_sha256=spec_sha,
    )


def _seal_segment(fx: dict[str, Any], segment: int) -> None:
    seal_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        key=fx["session_key"],
        segment=segment,
        transcript=fx["transcript_file"],
        dispatch_records=fx["dispatch_file"],
    )


def _assert_incomplete(res: dict[str, Any], code: str) -> None:
    assert code in _codes(res), res["display_level"]
    assert res["l3"] is False
    _assert_no_l2(res)
    assert "transcript search incomplete" in res["display_level"]


def test_declared_session_that_was_never_opened_is_missing(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _sessions_declared(fx, fx["session_id"], "sess-impl-02")
    res = _sealed_audit(fx)
    _assert_incomplete(res, "SESSION_NOT_OPENED")
    assert "sess-impl-02" in str(res["findings"])


def test_declared_session_key_is_accounted_for_by_its_open(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _sessions_declared(fx, fx["session_key"])
    _assert_clean(_sealed_audit(fx))


def test_hooked_call_between_two_segments_must_be_in_a_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _seal_segment(fx, 0)
    _hook(fx, "toolu_gap", "Bash", {"command": "python run.py"})
    _reopen(fx)
    _call(fx, "toolu_next", "Bash", {"command": "ls"})
    _seal_segment(fx, 1)
    _assert_incomplete(_audit(fx), "DECISION_NOT_IN_TRANSCRIPT")


def test_hooked_call_after_the_last_seal_is_exempt(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _seal_segment(fx, 0)
    _hook(fx, "toolu_later", "Bash", {"command": "ls"})
    _assert_clean(_audit(fx))


def test_session_logged_under_the_record_but_never_opened_is_missing(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    policy_latch_payload(
        session_id="sess-side",
        worktree=str(fx["repo"]),
        parity_store=str(fx["store"].root),
        surface="claude_code",
    )
    evaluate_cleanroom_hook(
        {
            "session_id": "sess-side",
            "tool_use_id": "toolu_side",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
            "cwd": str(fx["repo"]),
        },
        store=fx["store"],
    )
    _assert_incomplete(_sealed_audit(fx), "DECISION_NOT_IN_TRANSCRIPT")


def test_tool_result_without_its_call_is_missing_evidence(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _result(fx, "toolu_cut", "done", error=False)
    _assert_incomplete(_sealed_audit(fx), "RESULT_WITHOUT_CALL")


def test_subagent_transcript_must_be_the_one_the_result_names(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_agent", "Agent", {"prompt": "look"})
    _write(
        fx,
        {
            "type": "user",
            "uuid": "r-agent",
            "toolUseResult": {"agentId": "aREAL"},
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_agent", "content": "ok"}],
            },
        },
    )
    other = fx["transcript_file"].with_name("agent-aOTHER.jsonl")
    _write(
        fx,
        {
            "type": "assistant",
            "uuid": "o-1",
            "agentId": "aOTHER",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_o",
                        "name": "Bash",
                        "input": {"command": "ls"},
                    }
                ],
            },
        },
        other,
    )
    _hook(fx, "toolu_o", "Bash", {"command": "ls"}, agent_id="aOTHER")
    res = _sealed_audit(fx, transcript_paths=[fx["transcript_file"], other])
    _assert_incomplete(res, "SUBAGENT_TRANSCRIPT_NOT_COLLECTED")


# --- the user's own `!` commands


def _bang(fx: dict[str, Any], command: str) -> None:
    _write(
        fx,
        {
            "type": "user",
            "uuid": f"b-{len(command)}",
            "message": {"role": "user", "content": f"<bash-input>{command}</bash-input>"},
        },
    )


def test_user_shell_command_that_reads_upstream_is_found(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _bang(fx, f"cat {fx['up_file']}")
    res = _sealed_audit(fx)
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(res), res["display_level"]
    assert "transcript search not clean" in res["display_level"]
    _assert_no_l2(res)


def test_user_shell_command_takes_l2_and_says_so(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _bang(fx, "ls")
    res = _sealed_audit(fx)
    assert res["l3"] is True, res["findings"]
    _assert_no_l2(res)
    assert _said(res, "`!`", "hook")
    assert any("`!`" in n for n in res["level_notices"])
    assert res["display_level"].endswith("(arguments of 1 of 1 tool calls searched)")


def test_user_shell_command_cannot_stand_for_a_hidden_call(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _hook(fx, "", "Bash", {"command": "ls"})
    _bang(fx, "ls")
    assert "DECISION_NOT_IN_TRANSCRIPT" in _codes(_sealed_audit(fx))


def test_quoted_shell_command_is_not_a_command(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _write(
        fx,
        {
            "type": "user",
            "uuid": "q-1",
            "message": {"role": "user", "content": "what does <bash-input>ls</bash-input> mean?"},
        },
    )
    _assert_clean(_sealed_audit(fx))


# --- request copies that compaction numbers again


def test_renumbered_request_copy_is_not_a_second_call(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _blob(fx, "earliercard_1", "Bash", {"command": "ls"})
    _assert_clean(_sealed_audit(fx))


@pytest.mark.parametrize(("copy_id", "command"), [("toolu_lost", "ls"), ("earliercard_1", "pwd")])
def test_other_copy_only_blocks_still_count(tmp_path: Path, copy_id: str, command: str) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _blob(fx, copy_id, "Bash", {"command": command})
    _assert_no_l2(_sealed_audit(fx))


# --- a stored audit after the evidence changed


def _new_segment(fx: dict[str, Any]) -> None:
    _reopen(fx)


def _new_denial(fx: dict[str, Any]) -> None:
    _hook(fx, "toolu_x", "Read", {"file_path": str(fx["up_file"])})


def _dirty_file(fx: dict[str, Any]) -> None:
    (fx["repo"] / "src" / "clean_impl.py").write_text("changed = 1\n", encoding="utf-8")


def _new_path(fx: dict[str, Any]) -> None:
    _redeclare(
        fx,
        lambda t: t.replace(
            'paths = ["src/clean_impl.py"]', 'paths = ["src/clean_impl.py", "src/more.py"]'
        ),
    )


@pytest.mark.parametrize("change", [_new_segment, _new_denial, _dirty_file, _new_path])
def test_stored_audit_is_not_current_after_the_evidence_changed(
    tmp_path: Path, change: Any
) -> None:
    fx = _fx(tmp_path, seal=True)
    _audit(fx)
    assert _links(fx)["level_achieved"] == "L2-hook"
    change(fx)
    links = _links(fx)
    assert links["level_achieved"] is None
    assert links["stale_reasons"]


def test_session_that_goes_on_after_its_seal_keeps_the_stored_audit(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    _audit(fx)
    _hook(fx, "toolu_later", "Bash", {"command": "ls"})
    assert _links(fx)["level_achieved"] == "L2-hook"


def test_a_cap_never_gives_a_level_to_a_record_without_a_specification(tmp_path: Path) -> None:
    fx = _fx(tmp_path, declared_spec=False)
    _bang(fx, "ls")
    res = _sealed_audit(fx)
    assert res["level_achieved"] is None
    assert [b["level_achieved"] for b in res["l2_evidence_by_session"].values()] == [None]


def test_hooked_call_before_the_first_open_must_be_in_a_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _seal_segment(fx, 0)

    def _decide(tool_id: str) -> None:
        evaluate_cleanroom_hook(
            {
                "session_id": "sess-late",
                "tool_use_id": tool_id,
                "tool_name": "Bash",
                "tool_input": {"command": "ls"},
                "cwd": str(fx["repo"]),
            },
            store=fx["store"],
        )

    policy_latch_payload(
        session_id="sess-late",
        worktree=str(fx["repo"]),
        parity_store=str(fx["store"].root),
        surface="claude_code",
    )
    _decide("toolu_before_open")
    person = JudgementActor(kind="person", name="A Person")
    spec_sha = hashlib.sha256(fx["spec_file"].read_bytes()).hexdigest()
    latch = load_session_latch(fx["store"], "sess-late")
    assert latch is not None
    open_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        segment=0,
        surface="claude_code",
        pair=SessionPair("sess-late", "dsp_5555666677778888"),
        opened_by=person,
        prompt_author=person,
        prompt_sha256=spec_sha,
        deny_policy_sha256=latch.deny_policy_sha256,
        worktree=fx["repo"],
        spec_sha256=spec_sha,
    )
    res = _audit(fx)
    assert any(
        f["code"] == "DECISION_NOT_IN_TRANSCRIPT" and "toolu_before_open" in f["message"]
        for f in res["findings"]
    ), res["findings"]


def test_implementer_open_known_only_by_dispatch_id_needs_its_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _seal_segment(fx, 0)
    person = JudgementActor(kind="person", name="A Person")
    spec_sha = hashlib.sha256(fx["spec_file"].read_bytes()).hexdigest()
    latch = load_session_latch(fx["store"], fx["session_id"])
    assert latch is not None
    open_session(
        fx["store"],
        record_id=fx["record_id"],
        role="implementer",
        surface="claude_code",
        pair=SessionPair("", "dsp_1111222233334444"),
        opened_by=person,
        prompt_author=person,
        prompt_sha256=spec_sha,
        deny_policy_sha256=latch.deny_policy_sha256,
        worktree=fx["repo"],
        spec_sha256=spec_sha,
    )
    res = _audit(fx)
    assert res["l3"] is False, res["display_level"]
    _assert_no_l2(res)


def test_sealed_segment_whose_stored_transcript_is_gone(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    sha = hashlib.sha256(fx["transcript_file"].read_bytes()).hexdigest()
    blob = fx["store"].blob_path(sha)
    blob.chmod(0o600)
    blob.unlink()
    res = _audit(fx)
    assert res["l3"] is False
    _assert_no_l2(res)


# --- the reader lists what it understands, and names the rest


def _side_session(fx: dict[str, Any]) -> Path:
    """A session that the hook logged in the implementer's checkout and nobody opened."""
    policy_latch_payload(
        session_id="sess-side",
        worktree=str(fx["repo"]),
        parity_store=str(fx["store"].root),
        surface="claude_code",
    )
    command = {"command": "sed -i s/a/b/ src/clean_impl.py"}
    evaluate_cleanroom_hook(
        {
            "session_id": "sess-side",
            "tool_use_id": "toolu_side",
            "tool_name": "Bash",
            "tool_input": command,
            "cwd": str(fx["repo"]),
        },
        store=fx["store"],
    )
    path = fx["transcript_file"].with_name("sess-side.jsonl")
    _write(
        fx,
        {
            "sessionId": "sess-side",
            "type": "assistant",
            "uuid": "s-1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_side", "name": "Bash", "input": command}
                ],
            },
        },
        path,
    )
    return path


def test_unopened_session_is_named_even_with_its_transcript(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    side = _side_session(fx)
    res = _sealed_audit(fx, transcript_paths=[fx["transcript_file"], side])
    _assert_incomplete(res, "SESSION_NOT_OPENED")


def _server(fx: dict[str, Any], name: str, tool_input: dict, kind: str = "server_tool_use") -> None:
    _write(
        fx,
        {
            "type": "assistant",
            "uuid": f"sv-{name}",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": kind, "id": f"srvtoolu_{name}", "name": name, "input": tool_input}
                ],
            },
        },
    )


def test_advisor_call_is_said_beside_the_level_and_takes_nothing(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _server(fx, "advisor", {})
    res = _sealed_audit(fx)
    _assert_clean(res)
    assert any("advisor" in n for n in res["level_notices"])


@pytest.mark.parametrize(
    ("name", "tool_input"),
    [("web_search", {"query": "harmless"}), ("code_execution", {"code": "print(1)"})],
)
def test_other_server_tool_takes_l2(tmp_path: Path, name: str, tool_input: dict) -> None:
    fx = _fx(tmp_path)
    _server(fx, name, tool_input)
    res = _sealed_audit(fx)
    _assert_no_l2(res)
    assert res["l3"] is True, res["findings"]
    assert any(name in n for n in res["level_notices"])


@pytest.mark.parametrize(("name", "tool_input"), [("web_search", {}), ("mystery", {"q": "x"})])
def test_server_tool_that_cannot_be_searched_is_not_clean(
    tmp_path: Path, name: str, tool_input: dict
) -> None:
    fx = _fx(tmp_path)
    _server(fx, name, tool_input)
    _assert_incomplete(_sealed_audit(fx), "SERVER_CALL_NOT_SEARCHABLE")


@pytest.mark.parametrize(
    ("name", "key", "kind"),
    [("web_fetch", "url", "server_tool_use"), ("read", "path", "mcp_tool_use")],
)
def test_server_tool_reading_upstream_is_found(
    tmp_path: Path, name: str, key: str, kind: str
) -> None:
    fx = _fx(tmp_path)
    target = f"file://{fx['up_file']}" if key == "url" else str(fx["up_file"])
    _server(fx, name, {key: target}, kind)
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(_sealed_audit(fx))


@pytest.mark.parametrize(
    ("kind", "key", "entry"),
    [
        ("instructions", "files", "path"),
        ("diagnostics", "files", "uri"),
        ("invoked_skills", "skills", "path"),
        ("invoked_skills", "reloadTexts", "path"),
    ],
)
def test_attached_paths_inside_lists_are_read(
    tmp_path: Path, kind: str, key: str, entry: str
) -> None:
    fx = _fx(tmp_path)
    value = f"file://{fx['up_file']}" if entry == "uri" else str(fx["up_file"])
    _write(fx, {"type": "attachment", "attachment": {"type": kind, key: [{entry: value}]}})
    res = _sealed_audit(fx)
    assert "UPSTREAM_ATTACHED_IN_TRANSCRIPT" in _codes(res), res["display_level"]


@pytest.mark.parametrize(
    ("record", "named"),
    [
        ({"type": "hologram"}, "hologram"),
        ({"type": "attachment", "attachment": {"type": "new_attachment"}}, "new_attachment"),
        (
            {"type": "assistant", "message": {"content": [{"type": "new_block"}]}},
            "new_block",
        ),
        (
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_a",
                            "content": [{"type": "new_part"}],
                        }
                    ]
                },
            },
            "new_part",
        ),
    ],
)
def test_type_the_reader_does_not_know_is_counted_and_named(
    tmp_path: Path, record: dict, named: str
) -> None:
    fx = _fx(tmp_path)
    _call(fx, "toolu_a", "Bash", {"command": "ls"})
    _write(fx, record)
    res = _sealed_audit(fx)
    _assert_incomplete(res, "UNKNOWN_TRANSCRIPT_TYPE")
    message = next(f for f in res["findings"] if f["code"] == "UNKNOWN_TRANSCRIPT_TYPE")["message"]
    assert "1 " in message and named in message and "not understood" in message


def test_started_call_that_no_record_holds_is_missing(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _write(fx, {"type": "call-started", "toolUseId": "toolu_gone", "name": "Bash", "input": {}})
    _assert_incomplete(_sealed_audit(fx), "RESULT_WITHOUT_CALL")


def test_queued_shell_command_is_searched(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _write(
        fx,
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "commandMode": "bash",
                "prompt": f"cat {fx['up_file']}",
            },
        },
    )
    assert "UPSTREAM_ACCESS_IN_TRANSCRIPT" in _codes(_sealed_audit(fx))


def test_text_says_what_cannot_be_seen(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=True)
    assert "neither the transcripts nor the hook log cannot be seen" in _text(fx)


def test_stale_markdown_message_says_why_and_what_to_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.parity import readiness

    monkeypatch.setattr(readiness, "validate_report_structure", lambda *_: [])
    monkeypatch.setattr(readiness, "verify_report_tier_chain_in_memory", lambda *_: None)
    monkeypatch.setattr(readiness, "render_report_markdown", lambda *_: "new sentence")
    stored = tmp_path / "r.md"
    stored.write_text("old sentence", encoding="utf-8")
    row = readiness._evaluate_c7(report_obj={}, report_path=tmp_path / "r.json", result_path=None)
    assert "bth parity report render" in row["summary"], row["summary"]
    change = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
    assert "bth parity report render" in change.read_text(encoding="utf-8")


def test_advisor_named_call_on_an_mcp_server_is_not_exempt(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    _server(fx, "advisor", {"q": "x"}, "mcp_tool_use")
    _assert_no_l2(_sealed_audit(fx))


@pytest.mark.parametrize(
    ("name", "tool_input"),
    [("text_editor_code_execution", {"command": "view"}), ("web_search", {"query": ""})],
)
def test_server_call_that_names_nothing_is_not_searchable(
    tmp_path: Path, name: str, tool_input: dict
) -> None:
    fx = _fx(tmp_path)
    _server(fx, name, tool_input)
    _assert_incomplete(_sealed_audit(fx), "SERVER_CALL_NOT_SEARCHABLE")


def test_harmless_attached_paths_keep_the_level(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    home = str(Path.home() / ".claude" / "CLAUDE.md")
    for kind, value in [
        ("instructions", {"files": [{"path": home}, {"path": str(fx["repo"] / "CLAUDE.md")}]}),
        ("diagnostics", {"files": [{"uri": str(fx["repo"] / "src" / "clean_impl.py")}]}),
        ("invoked_skills", {"skills": [{"path": "plugin:bathos:using-bathos"}]}),
    ]:
        _write(fx, {"type": "attachment", "attachment": {"type": kind, **value}})
    _assert_clean(_sealed_audit(fx))


def test_percent_encoded_file_address_is_decoded(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    address = f"file://{fx['up_file']}".replace("/", "/", 3).replace(".", "%2E")
    att = {"type": "diagnostics", "files": [{"uri": address}]}
    _write(fx, {"type": "attachment", "attachment": att})
    assert "UPSTREAM_ATTACHED_IN_TRANSCRIPT" in _codes(_sealed_audit(fx))


@pytest.mark.parametrize(
    ("record", "code"),
    [
        (
            {
                "type": "derived-from",
                "sessions": [{"id": "sess-gone", "type": "claude_code_session", "via": "resume"}],
            },
            "TRANSCRIPT_NOT_COLLECTED",
        ),
        (
            {"type": "fork-context-ref", "parentSessionId": "sess-gone", "agentId": "a1"},
            "TRANSCRIPT_NOT_COLLECTED",
        ),
        ({"type": "started", "agentId": "agent-gone"}, "SUBAGENT_TRANSCRIPT_NOT_COLLECTED"),
    ],
)
def test_context_named_by_a_record_must_be_collected(
    tmp_path: Path, record: dict, code: str
) -> None:
    fx = _fx(tmp_path)
    _write(fx, record)
    _assert_incomplete(_sealed_audit(fx), code)


def test_derived_from_its_own_session_keeps_the_level(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    own = json.loads(fx["transcript_file"].read_text().splitlines()[0])["sessionId"]
    _write(fx, {"type": "derived-from", "sessions": [{"id": own, "via": "compact"}]})
    _assert_clean(_sealed_audit(fx))


def test_unopened_session_is_named_once_and_also_at_l1(tmp_path: Path) -> None:
    fx = _fx(tmp_path, seal=False)
    side = _side_session(fx)
    res = _audit(fx, transcript_paths=[fx["transcript_file"], side])
    assert res["l3"] is not True
    named = [f.get("session_id") for f in res["findings"] if f["code"] == "SESSION_NOT_OPENED"]
    assert named.count("sess-side") == 1, named
    _sessions_declared(fx, fx["session_id"], "sess-side")
    res = _audit(fx, transcript_paths=[fx["transcript_file"], side])
    named = [f.get("session_id") for f in res["findings"] if f["code"] == "SESSION_NOT_OPENED"]
    assert named.count("sess-side") == 1, named


def test_fork_alone_does_not_stand_for_the_session_it_forked_from(tmp_path: Path) -> None:
    fx = _fx(tmp_path)
    fork = fx["transcript_file"].with_name("agent-a1.jsonl")
    ref = {"type": "fork-context-ref", "parentSessionId": "sess-parent", "agentId": "a1"}
    said = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "toolu_f", "name": "Bash", "input": {"command": "ls"}}
            ],
        },
    }
    for n, record in enumerate((ref, said)):
        _write(fx, {"sessionId": "sess-parent", "agentId": "a1", "uuid": f"f-{n}", **record}, fork)
    res = _sealed_audit(fx, transcript_paths=[fx["transcript_file"], fork])
    assert any(
        f["code"] == "TRANSCRIPT_NOT_COLLECTED" and "sess-parent" in f["message"]
        for f in res["findings"]
    ), res["display_level"]
