"""The ``cleanroom_session_open`` / ``cleanroom_session_seal`` MCP tool bodies (spec 261209, CR-1)."""
# ruff: noqa: F811

from __future__ import annotations

import json
import re

import pytest

from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_mcp import cleanroom_session_open, cleanroom_session_seal
from bathos.parity.cleanroom_session import key_status, session_entries
from tests._cyclopts_runner import CyclopticRunner
from tests.test_cleanroom_session import FIX, RECORD, S_A, S_FIX, Env, env  # noqa: F401

runner = CyclopticRunner()


def _open_kwargs(env: Env, session_id: str, **over: object) -> dict[str, object]:
    kw: dict[str, object] = {
        "record": RECORD,
        "role": "implementer",
        "session_id": session_id,
        "worktree": str(env.repo),
        "prompt_author": "Test Owner",
        "opened_by_person": "Test Owner",
        "parity_store": str(env.store.root),
    }
    kw.update(over)
    return kw


def _seal_kwargs(env: Env, key: str, **over: object) -> dict[str, object]:
    kw: dict[str, object] = {
        "key": key,
        "record": RECORD,
        "role": "implementer",
        "segment": 0,
        "transcript": str(FIX / "transcript_top_level.jsonl"),
        "dispatch_records": str(FIX / "dispatches.jsonl"),
        "parity_store": str(env.store.root),
    }
    kw.update(over)
    return kw


def test_open_returns_the_same_payload_as_the_command(env: Env) -> None:
    out = cleanroom_session_open(**_open_kwargs(env, S_A))
    assert out["ok"] is True and re.fullmatch(r"[0-9a-f]{64}", out["session_key"])
    cli = runner.invoke(
        cleanroom_app,
        [
            "session", "open", "--record", RECORD, "--role", "implementer", "--session-id", S_A,
            "--worktree", str(env.repo), "--prompt-author", "Test Owner",
            "--opened-by-person", "Test Owner", "--parity-store", str(env.store.root), "--json",
        ],
    )  # fmt: skip
    assert json.loads(cli.stdout) == out  # idempotent open: same key, same payload
    assert len(session_entries(env.store, RECORD)) == 1


def test_seal_returns_the_same_payload_as_the_command(env: Env) -> None:
    key = cleanroom_session_open(**_open_kwargs(env, S_FIX))["session_key"]
    out = cleanroom_session_seal(**_seal_kwargs(env, key))
    assert out["ok"] is True and out["written"] is True and out["session_key"] == key
    assert key_status(env.store, RECORD, key).bound
    repeat = cleanroom_session_seal(**_seal_kwargs(env, key))
    assert repeat["written"] is False
    cli = runner.invoke(
        cleanroom_app,
        [
            "session", "seal", key, "--record", RECORD, "--role", "implementer", "--segment", "0",
            "--transcript", str(FIX / "transcript_top_level.jsonl"),
            "--dispatch-records", str(FIX / "dispatches.jsonl"),
            "--parity-store", str(env.store.root), "--json",
        ],
    )  # fmt: skip
    assert json.loads(cli.stdout) == repeat


def test_open_refusal_returns_error_envelope_and_writes_nothing(env: Env) -> None:
    before = env.snapshot()
    out = cleanroom_session_open(**_open_kwargs(env, S_A, record="no-such-record"))
    assert out["error_code"] == "invalid_param"
    assert "record_not_found" in out["error"]
    assert "ok" not in out
    assert env.snapshot() == before


def test_open_with_neither_person_nor_session_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    out = cleanroom_session_open(**_open_kwargs(env, S_A, opened_by_person=""))
    assert "invalid_input" in out["error"] and "error_code" in out
    assert session_entries(env.store, RECORD) == []


def test_seal_unknown_key_returns_error_envelope(env: Env) -> None:
    out = cleanroom_session_seal(**_seal_kwargs(env, "0" * 64))
    assert "error" in out and "error_code" in out


def test_session_refusal_envelope_keeps_registry_code_and_adds_refusal_code(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", S_A)
    out = cleanroom_session_open(**_open_kwargs(env, S_A, opened_by_person=""))
    assert out["error_code"] == "invalid_param"
    assert out["refusal_code"] == "CLEANROOM_SELF_REGISTRATION"
    ok = cleanroom_session_open(**_open_kwargs(env, S_FIX))
    assert ok["ok"] is True and "refusal_code" not in ok


def test_open_accepts_session_prompt_author_and_refuses_both_forms(env: Env) -> None:
    both = cleanroom_session_open(**_open_kwargs(env, S_A, prompt_author_session=S_FIX))
    assert both["refusal_code"] == "invalid_input"
    assert session_entries(env.store, RECORD) == []
    out = cleanroom_session_open(
        **_open_kwargs(env, S_A, prompt_author="", prompt_author_session=S_FIX)
    )
    assert out["ok"] is True
    author = json.loads(session_entries(env.store, RECORD)[0].payload)["prompt_author"]
    assert author == {"kind": "session", "session_id": S_FIX, "dispatch_id": ""}
