"""CLI & MCP read-only status tests for `bth campaign approve`, `bth approve`, and `approval-status` (#3633)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
from pathlib import Path

import pytest

from bathos.approval import (
    APPROVAL_AGENT_ENV_VARS,
    build_approval_request,
    verify_campaign_approval,
)
from bathos.cli_cyclopts import app
from bathos.mcp import mcp_campaign_approval_status_tool
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()

OWNER_NAME = "Marielle Researcher"
OWNER_EMAIL = "marielle@example.com"
OWNER_RAW = f"{OWNER_NAME} <{OWNER_EMAIL}>"


@pytest.fixture(autouse=True)
def _clean_approval_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in APPROVAL_AGENT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("XTRAX_FRESHNESS_SKIP_TTL", raising=False)
    monkeypatch.delenv("XTRAX_FRESHNESS_SKIP_PROBE", raising=False)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_cli_repo(
    tmp_path: Path,
    *,
    with_owner: bool = True,
    with_premises: bool = False,
) -> Path:
    repo = tmp_path / "cli_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", OWNER_NAME)
    _git(repo, "config", "user.email", OWNER_EMAIL)

    (repo / "scripts" / "experiments").mkdir(parents=True)
    (repo / "campaigns").mkdir(parents=True)

    (repo / "scripts" / "experiments" / "run_cli.py").write_text(
        "print('ok')\n", encoding="utf-8"
    )
    premises_block = ""
    if with_premises:
        premises_block = (
            '\n[[premises]]\n'
            'id = "p_agent_def"\n'
            'scope_restriction = "Exclude sequences > 512 aa"\n'
            'reason = "GPU memory bound"\n'
            'consequence = "Results do not generalize beyond 512 aa"\n'
            'decided_by = "agent_default"\n'
            'sensitivity_check = "not run"\n'
        )
    (repo / "scripts" / "experiments" / "run_cli.bth.toml").write_text(
        '[experiment]\n'
        'hypothesis = "cli approval works"\n'
        'script_path = "scripts/experiments/run_cli.py"\n'
        '\n'
        '[outcomes.pass]\n'
        'condition = "score > 0.9"\n'
        'decision = "ship"\n'
        '\n'
        '[result_schema]\n'
        'score = "float"\n'
        + premises_block,
        encoding="utf-8",
    )
    (repo / "campaigns" / "camp_cli.toml").write_text(
        'campaign_id = "camp_cli"\n'
        'approval_batch = "cli_batch"\n'
        'campaign_mode = "confirmation"\n'
        'confirmatory = true\n'
        'sidecars = ["scripts/experiments/run_cli.bth.toml"]\n'
        'n_members = 2\n'
        'node_profile = "cpu"\n'
        'expected_wall_time = "00:30:00"\n',
        encoding="utf-8",
    )

    if with_owner:
        owner_file = repo / "campaigns" / "approvals" / "gates" / "OWNER"
        owner_file.parent.mkdir(parents=True, exist_ok=True)
        owner_file.write_text(f"{OWNER_RAW}\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial cli repo")
    return repo


_OrigStringIO = io.StringIO


class _TtyStringIO(_OrigStringIO):
    def isatty(self) -> bool:
        return True


def _fake_tty(monkeypatch: pytest.MonkeyPatch, response: str) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(io, "StringIO", _TtyStringIO)
    monkeypatch.setattr("builtins.input", lambda _prompt="": response)


def test_cli_approve_happy_and_alias_and_premises_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_cli_repo(tmp_path, with_premises=True)
    req_path = build_approval_request([repo / "campaigns" / "camp_cli.toml"], repo_root=repo)
    _fake_tty(monkeypatch, "approve cli_batch")

    res = runner.invoke(
        app,
        ["approve", str(req_path), "--project-root", str(repo)],
    )
    assert res.exit_code == 0, res.output
    assert "Scope Premises & Warnings:" in res.output
    assert "p_agent_def" in res.output
    assert "sensitivity_unrun" in res.output
    assert "Approved batch 'cli_batch'" in res.output
    assert _git(repo, "status", "--porcelain") == ""
    assert verify_campaign_approval("camp_cli", repo_root=repo).batch == "cli_batch"


def test_cli_renew_creates_r2_and_force_tag_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_cli_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_cli.toml"], repo_root=repo)
    _fake_tty(monkeypatch, "approve cli_batch")

    r1 = runner.invoke(app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)])
    assert r1.exit_code == 0, r1.output
    orig_tag_sha = _git(repo, "rev-parse", "ae-approved/cli_batch")

    # Renew without --force-tag -> creates ae-approved/cli_batch-r2, leaving original immutable
    r2 = runner.invoke(
        app,
        ["campaign", "approve", "cli_batch", "--project-root", str(repo), "--renew"],
    )
    assert r2.exit_code == 0, r2.output
    assert "tag=ae-approved/cli_batch-r2" in r2.output
    assert _git(repo, "rev-parse", "ae-approved/cli_batch") == orig_tag_sha

    # Renew with --force-tag updates ae-approved/cli_batch
    r3 = runner.invoke(
        app,
        [
            "campaign",
            "approve",
            "cli_batch",
            "--project-root",
            str(repo),
            "--renew",
            "--force-tag",
        ],
    )
    assert r3.exit_code == 0, r3.output
    assert "tag=ae-approved/cli_batch " in r3.output
    assert _git(repo, "rev-parse", "ae-approved/cli_batch") != orig_tag_sha


def test_cli_bootstrap_owner_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_cli_repo(tmp_path, with_owner=False)
    build_approval_request([repo / "campaigns" / "camp_cli.toml"], repo_root=repo)
    _fake_tty(monkeypatch, "approve cli_batch")

    # Without --bootstrap-owner -> refused
    no_boot = runner.invoke(
        app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)]
    )
    assert no_boot.exit_code != 0
    assert "bootstrap-owner" in no_boot.output

    # --bootstrap-owner --dry-run -> exits 0, writes nothing to disk/git
    dry = runner.invoke(
        app,
        [
            "campaign",
            "approve",
            "cli_batch",
            "--project-root",
            str(repo),
            "--bootstrap-owner",
            "--dry-run",
        ],
    )
    assert dry.exit_code == 0, dry.output
    assert "Dry-run OK" in dry.output
    assert not (repo / "campaigns" / "approvals" / "gates" / "OWNER").exists()
    assert not (repo / "campaigns" / "approvals" / "gates" / "cli_batch.gates.toml").exists()

    # --bootstrap-owner real run -> commits OWNER + gates + request cleanly
    real = runner.invoke(
        app,
        [
            "campaign",
            "approve",
            "cli_batch",
            "--project-root",
            str(repo),
            "--bootstrap-owner",
        ],
    )
    assert real.exit_code == 0, real.output
    assert (repo / "campaigns" / "approvals" / "gates" / "OWNER").is_file()
    assert _git(repo, "status", "--porcelain") == ""
    assert verify_campaign_approval("camp_cli", repo_root=repo).owner.raw == OWNER_RAW


def test_cli_non_tty_agent_env_wrong_confirm_and_no_bypass_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_cli_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_cli.toml"], repo_root=repo)

    # Non-TTY refused
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    res_nontty = runner.invoke(
        app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)]
    )
    assert res_nontty.exit_code != 0
    assert "TTY" in res_nontty.output

    # Agent env refused even with TTY
    _fake_tty(monkeypatch, "approve cli_batch")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-123")
    res_agent = runner.invoke(
        app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)]
    )
    assert res_agent.exit_code != 0
    assert "CLAUDE_CODE_SESSION_ID" in res_agent.output
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")

    # Wrong/empty confirmation ("", "y", "wrong") aborts without mutation
    for bad_resp in ("", "y", "wrong"):
        _fake_tty(monkeypatch, bad_resp)
        res_bad = runner.invoke(
            app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)]
        )
        assert res_bad.exit_code != 0
        assert not (repo / "campaigns" / "approvals" / "gates" / "cli_batch.gates.toml").exists()

    # Forbidden bypass flags (--yes, --force, --non-interactive, --chair-token) are unknown options
    for bad_flag in ("--yes", "--force", "--non-interactive", "--chair-token"):
        res_flag = runner.invoke(
            app, ["campaign", "approve", "cli_batch", "--project-root", str(repo), bad_flag]
        )
        assert res_flag.exit_code != 0


def test_cli_and_mcp_approval_status_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_cli_repo(tmp_path, with_premises=True)
    build_approval_request([repo / "campaigns" / "camp_cli.toml"], repo_root=repo)

    # CLI JSON readout (pending)
    r_pending = runner.invoke(
        app,
        ["campaign", "approval-status", "--project-root", str(repo), "--json"],
    )
    assert r_pending.exit_code == 0, r_pending.output
    payload = json.loads(r_pending.output)
    assert payload["counts"]["pending"] == 1
    assert payload["items"][0]["awaiting"] == OWNER_RAW
    assert payload["items"][0]["unrun_sensitivity_count"] == 1

    # Approve via CLI
    _fake_tty(monkeypatch, "approve cli_batch")
    r_app = runner.invoke(app, ["campaign", "approve", "cli_batch", "--project-root", str(repo)])
    assert r_app.exit_code == 0, r_app.output

    # MCP read-only status mirror
    mcp_res = asyncio.run(
        mcp_campaign_approval_status_tool(project_root=str(repo), batch="cli_batch", json_output=True)
    )
    assert mcp_res["ok"] is True
    assert mcp_res["counts"]["active"] == 1
    assert mcp_res["items"][0]["tag_present"] is True
