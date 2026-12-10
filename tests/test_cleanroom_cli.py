"""``bth cleanroom session open/seal`` and the ``declare`` session report (spec 261209, CR-1; AC-1.1 to AC-1.5).

Everything runs against a store and git repositories under ``tmp_path``; nothing reads the real ``~/.bth``.
"""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from bathos.parity.cleanroom_cli import cleanroom_app
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_session import key_status, session_entries, session_key
from bathos.parity.declare import declare_parity_record
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_judgements import render_test_declaration
from tests.test_cleanroom_session import FIX, RECORD, S_A, S_FIX, Env, env  # noqa: F401
from tests.test_parity_wp22_provenance import _SHA_A, _cleanroom_decl_toml

runner = CyclopticRunner()


def _open_args(env: Env, session_id: str, *extra: str) -> list[str]:
    return [
        "session", "open",
        "--record", RECORD, "--role", "implementer", "--session-id", session_id,
        "--worktree", str(env.repo), "--prompt-author", "Test Owner",
        "--opened-by-person", "Test Owner", "--parity-store", str(env.store.root), *extra,
    ]  # fmt: skip


def _seal_args(env: Env, key: str, *extra: str) -> list[str]:
    return [
        "session", "seal", key,
        "--record", RECORD, "--role", "implementer", "--segment", "0",
        "--transcript", str(FIX / "transcript_top_level.jsonl"),
        "--dispatch-records", str(FIX / "dispatches.jsonl"),
        "--parity-store", str(env.store.root), *extra,
    ]  # fmt: skip


def test_open_then_seal_prints_key_and_leaves_two_entries(env: Env) -> None:
    opened = runner.invoke(cleanroom_app, _open_args(env, S_FIX))
    assert opened.exit_code == 0, opened.output
    key = opened.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    sealed = runner.invoke(cleanroom_app, _seal_args(env, key))
    assert sealed.exit_code == 0, sealed.output
    entries = session_entries(env.store, RECORD)
    assert [json.loads(e.payload)["event"] for e in entries] == ["open", "seal"]
    assert key_status(env.store, RECORD, key).bound


def test_json_output_carries_session_key(env: Env) -> None:
    res = runner.invoke(cleanroom_app, _open_args(env, S_A, "--json"))
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["ok"] is True and re.fullmatch(r"[0-9a-f]{64}", data["session_key"])


def test_open_prompt_file_is_hashed_by_the_command(env: Env, tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("do the thing\n")
    res = runner.invoke(cleanroom_app, _open_args(env, S_A, "--prompt-file", str(prompt)))
    assert res.exit_code == 0, res.output
    payload = json.loads(session_entries(env.store, RECORD)[0].payload)
    assert payload["prompt_sha256"] == hashlib.sha256(prompt.read_bytes()).hexdigest()


def test_open_without_person_uses_env_session_and_refuses_with_neither(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _open_args(env, S_A)
    at = args.index("--opened-by-person")
    del args[at : at + 2]
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    refused = runner.invoke(cleanroom_app, args)
    assert refused.exit_code != 0 and "invalid_input" in refused.output
    assert session_entries(env.store, RECORD) == []

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    ok = runner.invoke(cleanroom_app, args)
    assert ok.exit_code == 0, ok.output
    opened_by = json.loads(session_entries(env.store, RECORD)[0].payload)["opened_by"]
    assert opened_by["kind"] == "session"
    assert opened_by["session_id"] == "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def test_refusal_exits_nonzero_with_code_and_writes_nothing(env: Env) -> None:
    before = env.snapshot()
    args = _open_args(env, S_A)
    args[args.index("--record") + 1] = "no-such-record"
    res = runner.invoke(cleanroom_app, args)
    assert res.exit_code != 0
    assert "record_not_found" in res.output
    assert env.snapshot() == before


def test_self_registration_refusal_names_its_code(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", S_A)
    res = runner.invoke(cleanroom_app, _open_args(env, S_A))
    assert res.exit_code != 0 and "CLEANROOM_SELF_REGISTRATION" in res.output
    assert session_entries(env.store, RECORD) == []


def test_repeat_seal_writes_nothing_exits_zero_and_says_so(env: Env) -> None:
    key = runner.invoke(cleanroom_app, _open_args(env, S_FIX)).stdout.strip()
    assert runner.invoke(cleanroom_app, _seal_args(env, key)).exit_code == 0
    before = env.snapshot()
    again = runner.invoke(cleanroom_app, _seal_args(env, key))
    assert again.exit_code == 0, again.output
    assert "nothing written" in again.output
    assert env.snapshot() == before
    as_json = json.loads(runner.invoke(cleanroom_app, _seal_args(env, key, "--json")).stdout)
    assert as_json["written"] is False and as_json["session_key"] == key


def test_seal_unknown_key_refused(env: Env) -> None:
    res = runner.invoke(cleanroom_app, _seal_args(env, "0" * 64))
    assert res.exit_code != 0 and res.output.strip()


# --------------------------------------------------------------------------- declare report (AC-1.4)

CR_RECORD = "cr-demo-v1"  # the record id inside the wp22 clean-room declaration fixture


def _cr_declare(env: Env, sessions: list[str], supersedes: str = ""):
    text = _cleanroom_decl_toml(
        spec_shas=[_SHA_A],
        impl_sessions=sessions,
        verifier_only_toml_path=None,
        supersedes=supersedes,
    ).replace(
        'licence = "MIT"\n\n[[reference]]',
        'licence = "MIT"\npaths = ["src/impl"]\n\n[[reference]]',
        1,
    )
    path = env.tmp / "cr.parity.bth.toml"
    path.write_text(text, encoding="utf-8")
    return declare_parity_record(path, parity_store=env.store.root, repo_root=env.repo)


def _cr_open_args(env: Env) -> list[str]:
    args = _open_args(env, S_FIX)
    args[args.index("--record") + 1] = CR_RECORD
    return args


def _cr_seal_args(env: Env, key: str) -> list[str]:
    args = _seal_args(env, key)
    args[args.index("--record") + 1] = CR_RECORD
    return args


def _sup(res) -> str:
    return f"{CR_RECORD}@{res.declaration_sha256[:12]}"


def test_declare_reports_legacy_registered_and_bound_sessions(env: Env) -> None:
    key = session_key("claude_code", SessionPair(S_FIX, ""))

    legacy = _cr_declare(env, ["impl-session-1"])
    assert (legacy.sessions_registered, legacy.sessions_bound) == (False, False)

    # The key is listed before anything is opened: listed but not registered.
    unregistered = _cr_declare(env, [key], supersedes=_sup(legacy))
    assert (unregistered.sessions_registered, unregistered.sessions_bound) == (False, False)

    opened = runner.invoke(cleanroom_app, _cr_open_args(env))
    assert opened.exit_code == 0, opened.output
    assert opened.stdout.strip() == key
    registered = _cr_declare(env, [key, "impl-session-2"], supersedes=_sup(unregistered))
    assert (registered.sessions_registered, registered.sessions_bound) == (
        False,
        False,
    )  # one legacy string

    registered = _cr_declare(env, [key], supersedes=_sup(registered))
    assert (registered.sessions_registered, registered.sessions_bound) == (True, False)

    sealed = runner.invoke(cleanroom_app, _cr_seal_args(env, key))
    assert sealed.exit_code == 0, sealed.output
    bound = _cr_declare(env, [key], supersedes=_sup(registered))
    assert (bound.sessions_registered, bound.sessions_bound) == (True, True)


def test_declare_without_listed_sessions_reports_false_false(env: Env) -> None:
    path = env.tmp / "plain.parity.bth.toml"
    path.write_text(render_test_declaration("rec-plain"), encoding="utf-8")  # no [provenance] table
    res = declare_parity_record(path, parity_store=env.store.root, repo_root=env.repo)
    assert (res.sessions_registered, res.sessions_bound) == (False, False)
