"""SessionStart hook: stdlib fast path, clean-room auto-latch, and diagnostics."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from bathos.hooks import session_start_hook as hook


def _run_main(monkeypatch, capsys, payload: dict | str, cwd: Path) -> tuple[str, str, int]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.chdir(cwd)
    code = 0
    try:
        hook.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    out = capsys.readouterr()
    return out.out, out.err, code


def test_malformed_stdin_emits_diagnostic_and_exits_zero(tmp_path, monkeypatch, capsys):
    out, err, code = _run_main(monkeypatch, capsys, "{not json", tmp_path)
    assert code == 0
    assert out == ""
    assert "bth-session-start-hook" in err
    assert err.strip()


def test_cleanroom_marker_triggers_policy_latch(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".bathos-cleanroom.toml").write_text(
        'record_id = "rec"\ndeny_policy_sha256 = "' + ("a" * 64) + '"\nmode = "enforce"\n',
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def _fake_run(args, **_kw):
        calls.append(list(args))

        class _P:
            returncode = 0
            stdout = ""
            stderr = ""

        return _P()

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook.shutil, "which", lambda _name: "/fake/bin/bth")
    out, err, code = _run_main(
        monkeypatch,
        capsys,
        {"cwd": str(repo), "session_id": "sess-ss02"},
        repo,
    )
    assert code == 0
    assert any("cleanroom" in " ".join(c) and "latch" in " ".join(c) for c in calls), calls


def test_marked_worktree_missing_session_id_emits_stderr_and_skips_latch(
    tmp_path, monkeypatch, capsys
):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".bathos-cleanroom.toml").write_text(
        'record_id = "rec"\ndeny_policy_sha256 = "' + ("a" * 64) + '"\nmode = "enforce"\n',
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def _fake_run(args, **_kw):
        calls.append(list(args))
        raise AssertionError("latch must not run without a session_id")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook.shutil, "which", lambda _name: "/fake/bin/bth")
    out, err, code = _run_main(
        monkeypatch,
        capsys,
        {"cwd": str(repo)},
        repo,
    )
    assert code == 0
    assert calls == []
    assert "bth-session-start-hook" in err
    assert "session_id" in err.lower() or "session id" in err.lower()


def test_marked_worktree_latch_command_failure_emits_stderr(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".bathos-cleanroom.toml").write_text(
        'record_id = "rec"\ndeny_policy_sha256 = "' + ("a" * 64) + '"\nmode = "enforce"\n',
        encoding="utf-8",
    )

    def _fake_run(_args, **_kw):
        class _P:
            returncode = 2
            stdout = ""
            stderr = "latch refused"

        return _P()

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    monkeypatch.setattr(hook.shutil, "which", lambda _name: "/fake/bin/bth")
    out, err, code = _run_main(
        monkeypatch,
        capsys,
        {"cwd": str(repo), "session_id": "sess-latch-fail"},
        repo,
    )
    assert code == 0
    assert "bth-session-start-hook" in err
    assert "latch" in err.lower()
    assert "2" in err or "refused" in err.lower() or "fail" in err.lower()


def test_unmarked_directory_does_not_invoke_cleanroom_latch(tmp_path, monkeypatch, capsys):
    calls: list[list[str]] = []

    def _fake_run(args, **_kw):
        calls.append(list(args))
        raise AssertionError("latch must not run without a marker")

    monkeypatch.setattr(hook.subprocess, "run", _fake_run)
    out, err, code = _run_main(
        monkeypatch,
        capsys,
        {"cwd": str(tmp_path), "session_id": "sess-plain"},
        tmp_path,
    )
    assert code == 0
    assert calls == []


def test_session_start_hook_emits_mcp_pin_skew_warning(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    gemini = home / ".gemini" / "config" / "plugins" / "bathos"
    gemini.mkdir(parents=True)
    (gemini / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bathos": {
                        "command": "uvx",
                        "args": ["--from", "bathos==0.0.1", "bth-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    out, err, code = _run_main(
        monkeypatch,
        capsys,
        {"cwd": str(tmp_path), "session_id": "sess-mcp-skew"},
        tmp_path,
    )
    assert code == 0
    assert "MCP version skew" in err
    assert "bathos==0.0.1" in err
