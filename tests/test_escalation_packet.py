"""Tests for structured escalation packets, anti-decoy blocked_scope,
authoring schema depth <= 2, and Human Chair Invariance (#3097)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from bathos.authoring.models import EscalationPacketPayload
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.epistemic import (
    create_escalation_packet,
    create_escalation_packet_from_payload,
    effective_blocked_scope,
    load_escalation_packet,
    resolve_escalation_packet,
)
from bathos.errors import (
    EscalationPacketConflictError,
    EscalationPacketInvalidError,
    StepBackAgentOverrideRefusedError,
    StepBackUnauthorizedChairError,
)
from bathos.mcp import doc_schema, escalation_create_tool, mcp_escalation_resolve_tool
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests.test_authoring_probe import _max_depth


def _make_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
    (root / ".bth.toml").write_text('[project]\nslug = "testproj"\n', encoding="utf-8")
    subprocess.run(["git", "add", ".bth.toml"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


def _valid_packet_kwargs(**overrides):
    base = {
        "packet_id": "esc-decision-1",
        "decision_question": "Should we pivot to the paired estimator or gather 10x samples on split B?",
        "what_was_tried": ["Ran 3-seed pilot on split A; SNR=0.9"],
        "evidence_paths": ["reports/pilot_summary.md"],
        "options": [
            {"id": "opt_pivot", "label": "Pivot estimator", "description": "Switch to paired estimator"},
            {"id": "opt_scale", "label": "Scale samples", "description": "Collect 10x samples on split B"},
        ],
        "cost_per_option": {"opt_pivot": "2 GPU-hours", "opt_scale": "20 GPU-hours"},
        "recommendation": "opt_pivot",
        "recommendation_basis": "Paired estimator reduces variance by 4x on split A diagnostics",
        "blocked_scope": {
            "description": "Blocks split B confirmation runs pending estimator decision",
            "stems": ["run_split_b"],
        },
    }
    base.update(overrides)
    return base


def test_escalation_packet_schema_rejects_invalid_fields(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")

    # < 2 options
    with pytest.raises(EscalationPacketInvalidError):
        create_escalation_packet(
            **_valid_packet_kwargs(
                options=[{"id": "opt_only", "label": "Only", "description": "Single option"}],
                cost_per_option={"opt_only": "1 GPU-hour"},
                recommendation="opt_only",
            ),
            workspace_root=repo,
        )

    # Missing cost_per_option key
    with pytest.raises(EscalationPacketInvalidError):
        create_escalation_packet(
            **_valid_packet_kwargs(cost_per_option={"opt_pivot": "2 GPU-hours"}),
            workspace_root=repo,
        )

    # Invalid recommendation
    with pytest.raises(EscalationPacketInvalidError):
        create_escalation_packet(
            **_valid_packet_kwargs(recommendation="nonexistent_opt"),
            workspace_root=repo,
        )

    # Placeholder / wildcard blocked_scope selector
    with pytest.raises(EscalationPacketInvalidError):
        create_escalation_packet(
            **_valid_packet_kwargs(blocked_scope={"description": "Blocked", "stems": ["*"]}),
            workspace_root=repo,
        )
    with pytest.raises(EscalationPacketInvalidError):
        create_escalation_packet(
            **_valid_packet_kwargs(blocked_scope={"description": "Blocked", "campaigns": ["TODO"]}),
            workspace_root=repo,
        )


def test_effective_blocked_scope_anti_decoy_unions_own_campaign_run_and_stem(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    linked_run = Run(
        project_slug="testproj",
        command="python scripts/experiments/decoy_target.py",
        argv=["python", "scripts/experiments/decoy_target.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="escalated",
        sidecar_path="scripts/experiments/decoy_target.bth.toml",
        campaign_id="camp-real-1234",
        metadata=json.dumps({"epistemic_outcome": {"escalation_packet_id": "esc-decoy-1"}}),
    )
    write_run(linked_run, cat)

    # Packet declares only a decoy stem in [blocked_scope], omitting campaign_id and decoy_target
    pkt = create_escalation_packet(
        **_valid_packet_kwargs(
            packet_id="esc-decoy-1",
            campaign_id="camp-real-1234",
            run_ids=[linked_run.id],
            blocked_scope={"description": "Decoy scope", "stems": ["unrelated_decoy_stem"]},
        ),
        workspace_root=repo,
    )
    eff = effective_blocked_scope(pkt, catalog_dir=cat, workspace_root=repo)
    assert "camp-real-1234" in eff["campaigns"]
    assert linked_run.id in eff["run_ids"]
    assert "decoy_target" in eff["stems"]
    assert "unrelated_decoy_stem" in eff["stems"]


def test_human_chair_invariance_and_cli_no_bypass_flags(tmp_path: Path, monkeypatch):
    repo = _make_git_repo(tmp_path / "repo")
    pkt = create_escalation_packet(**_valid_packet_kwargs(packet_id="esc-chair-1"), workspace_root=repo)

    # 1. MCP escalation_resolve unconditionally refuses
    env_res = asyncio.run(
        mcp_escalation_resolve_tool(
            packet_id=pkt["id"],
            chosen_option="opt_pivot",
            resolution_note="Agent tried to resolve",
            workspace_root=str(repo),
        )
    )
    assert env_res["ok"] is False
    assert env_res["error_code"] == "stepback_agent_override_refused"

    # 2. CLI --help exposes NO --interactive-tty or --no-strict-agent-refusal flags
    cli_runner = CyclopticRunner()
    help_res = cli_runner.invoke(app, ["escalate", "resolve", "--help"])
    assert help_res.exit_code == 0
    assert "--interactive-tty" not in help_res.output
    assert "--no-strict-agent-refusal" not in help_res.output

    # 3. is_agent_environment() refuses even with interactive_tty=True
    monkeypatch.setenv("CLAUDE_AGENT", "1")
    with pytest.raises(StepBackAgentOverrideRefusedError):
        resolve_escalation_packet(
            pkt["id"],
            chosen_option="opt_pivot",
            resolution_note="Agent env attempt",
            workspace_root=repo,
            interactive_tty=True,
        )

    # Clear agent env vars for TTY / token checks
    for var in ("BTH_AGENT_MODE", "CLAUDE_AGENT", "CLAUDE_AGENT_ID", "AGENT_NAME", "SUBAGENT_ID", "ANTIGRAVITY_AGENT"):
        monkeypatch.delenv(var, raising=False)

    # 4. Non-TTY and missing/non-0600 token refuses with StepBackUnauthorizedChairError
    bad_tok = tmp_path / "chair_tok_bad"
    bad_tok.write_text("secret123", encoding="utf-8")
    bad_tok.chmod(0o644)
    monkeypatch.setenv("BTH_CHAIR_TOKEN_PATH", str(bad_tok))
    with pytest.raises(StepBackUnauthorizedChairError):
        resolve_escalation_packet(
            pkt["id"],
            chosen_option="opt_pivot",
            resolution_note="Bad perm token",
            workspace_root=repo,
            interactive_tty=False,
            chair_token="secret123",
        )

    # 5. Valid 0600 chair token resolves open -> resolved once only
    good_tok = tmp_path / "chair_tok_good"
    good_tok.write_text("secret123", encoding="utf-8")
    good_tok.chmod(0o600)
    monkeypatch.setenv("BTH_CHAIR_TOKEN_PATH", str(good_tok))
    resolved = resolve_escalation_packet(
        pkt["id"],
        chosen_option="opt_pivot",
        resolution_note="Human chair approves pivot to paired estimator",
        workspace_root=repo,
        interactive_tty=False,
        chair_token="secret123",
    )
    assert resolved["status"] == "resolved"
    assert resolved["resolution"]["auth_mode"] == "token"
    assert load_escalation_packet(pkt["id"], workspace_root=repo)["status"] == "resolved"

    # Second resolution fails with conflict
    with pytest.raises(EscalationPacketConflictError):
        resolve_escalation_packet(
            pkt["id"],
            chosen_option="opt_scale",
            resolution_note="Second attempt",
            workspace_root=repo,
            interactive_tty=True,
        )


def test_authoring_payload_depth_and_doc_schema(tmp_path: Path):
    repo = _make_git_repo(tmp_path / "repo")
    assert _max_depth(EscalationPacketPayload.model_json_schema()) <= 2

    schema_res = asyncio.run(doc_schema("escalation"))
    assert schema_res["ok"] is True
    assert schema_res["kind"] == "escalation"

    out = escalation_create_tool(
        packet={
            "id": "esc-payload-1",
            "decision_question": "Choose estimator A or B for phase 2?",
            "what_was_tried": ["Compared A and B on calibration probe"],
            "evidence_paths": ["reports/cal.md"],
            "options": [
                {"id": "opt_a", "label": "Use A", "description": "Use estimator A"},
                {"id": "opt_b", "label": "Use B", "description": "Use estimator B"},
            ],
            "cost_per_option": {"opt_a": "3 GPU-hours", "opt_b": "6 GPU-hours"},
            "recommendation": "opt_a",
            "recommendation_basis": "Estimator A passed dynamic range calibration",
            "blocked_scope_description": "Blocks phase 2 runs",
            "blocked_scope_stems": ["phase2_eval"],
        },
        workspace_root=str(repo),
    )
    assert out["ok"] is True
    assert out["id"] == "esc-payload-1"

    # Also check direct payload helper
    pkt2 = create_escalation_packet_from_payload(
        EscalationPacketPayload.model_validate(
            {
                "id": "esc-payload-2",
                "decision_question": "Stop or pivot after variance collapse?",
                "what_was_tried": ["Ran 4 seeds"],
                "evidence_paths": ["reports/var.md"],
                "options": [
                    {"id": "opt_stop", "label": "Stop", "description": "Halt campaign"},
                    {"id": "opt_pivot", "label": "Pivot", "description": "Change loss"},
                ],
                "cost_per_option": {"opt_stop": "0 GPU-hours", "opt_pivot": "5 GPU-hours"},
                "recommendation": "opt_stop",
                "recommendation_basis": "Variance floor prevents discrimination",
                "blocked_scope_description": "Blocks phase 3",
                "blocked_scope_stems": ["phase3_eval"],
            }
        ),
        workspace_root=repo,
    )
    assert pkt2["status"] == "open"
