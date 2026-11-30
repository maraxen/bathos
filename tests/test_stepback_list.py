"""Tests for #3100: catalog-wide `bth stepback list` CLI and FastMCP `stepback_list`."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import create_campaign
from bathos.cli_cyclopts import app
from bathos.mcp import stepback_list
from bathos.stepback.catalog import save_escalation_cool, save_review_cool
from bathos.stepback.schema import EscalationRecord, StepBackReview
from tests._cyclopts_runner import CyclopticRunner


@pytest.fixture
def multi_campaign_stepback_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir(parents=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))

    db_path = cat_dir / "bathos.db"
    con = duckdb.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY,
            project_slug TEXT,
            name TEXT,
            mode TEXT,
            question TEXT,
            hypothesis TEXT,
            status TEXT,
            started_at TEXT,
            concluded_at TEXT,
            conclusion TEXT,
            outcome_label TEXT,
            parent_campaign_id TEXT,
            stopping_threshold REAL,
            negative_check TEXT,
            claim_path TEXT,
            claim_sha256 TEXT,
            claim_mode TEXT
        );
        CREATE TABLE campaign_runs (campaign_id TEXT, run_id TEXT);
        CREATE TABLE runs (id TEXT PRIMARY KEY);
        """
    )
    camp_active = create_campaign(
        con, "camp-active", project_slug="praxia", mode="confirmation", catalog_dir=cat_dir
    )
    camp_resolved = create_campaign(
        con, "camp-resolved", project_slug="praxia", mode="exploration", catalog_dir=cat_dir
    )
    con.commit()
    con.close()

    # Campaign 1: active Level 2 escalation + HOLD review
    save_review_cool(
        StepBackReview(
            review_id="rev_active_0001",
            campaign_id=camp_active.id,
            project_slug="praxia",
            created_at="2026-11-29T10:00:00Z",
            reviewer_id="advisor_1",
            reviewer_kind="human",
            is_independent=True,
            path_kind="rubric",
            input_snapshot_sha256="a" * 64,
            input_snapshot="{}",
            recommendation="HOLD",
            escalation_level=2,
        ),
        cat_dir,
    )
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_active_0001",
            campaign_id=camp_active.id,
            project_slug="praxia",
            level=2,
            status="active",
            opened_at="2026-11-29T10:05:00Z",
            opened_by_kind="review",
            opened_by_review_id="rev_active_0001",
            trigger_reason="Hold issued",
        ),
        cat_dir,
    )

    # Campaign 2: resolved escalation + CONTINUE review
    save_review_cool(
        StepBackReview(
            review_id="rev_resolved_0001",
            campaign_id=camp_resolved.id,
            project_slug="praxia",
            created_at="2026-11-28T09:00:00Z",
            reviewer_id="advisor_2",
            reviewer_kind="human",
            is_independent=True,
            path_kind="rubric",
            input_snapshot_sha256="b" * 64,
            input_snapshot="{}",
            recommendation="CONTINUE",
            escalation_level=0,
        ),
        cat_dir,
    )
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_resolved_0001",
            campaign_id=camp_resolved.id,
            project_slug="praxia",
            level=0,
            status="resolved",
            opened_at="2026-11-28T09:05:00Z",
            opened_by_kind="human",
            trigger_reason="Cleared",
            resolved_at="2026-11-28T09:05:00Z",
            resolved_by="human",
            deescalated_to=0,
        ),
        cat_dir,
    )
    return cat_dir, camp_active, camp_resolved


def test_cli_stepback_list_catalog_wide_and_filters(multi_campaign_stepback_env) -> None:
    cat_dir, camp_active, camp_resolved = multi_campaign_stepback_env
    cli = CyclopticRunner()

    # 1. Catalog-wide JSON (--json)
    res_all = cli.invoke(
        app, ["stepback", "list", "--catalog-dir", str(cat_dir), "--json"]
    )
    assert res_all.exit_code == 0, res_all.output
    data_all = json.loads(res_all.output)
    assert data_all["ok"] is True
    assert data_all["review_count"] == 2
    assert data_all["escalation_count"] == 2
    assert data_all["active_escalation_count"] == 1

    # 2. Human-readable output across campaigns
    res_human = cli.invoke(app, ["stepback", "list", "--catalog-dir", str(cat_dir)])
    assert res_human.exit_code == 0, res_human.output
    assert "esc_active_0001" in res_human.output
    assert "rev_active_0001" in res_human.output

    # 3. --status active / open
    res_active = cli.invoke(
        app, ["stepback", "list", "--status", "active", "--catalog-dir", str(cat_dir), "--json"]
    )
    assert res_active.exit_code == 0, res_active.output
    data_active = json.loads(res_active.output)
    assert [e["escalation_id"] for e in data_active["escalations"]] == ["esc_active_0001"]
    assert [r["review_id"] for r in data_active["reviews"]] == ["rev_active_0001"]

    # 4. --status resolved
    res_resolved = cli.invoke(
        app, ["stepback", "list", "--status", "resolved", "--catalog-dir", str(cat_dir), "--json"]
    )
    assert res_resolved.exit_code == 0, res_resolved.output
    data_resolved = json.loads(res_resolved.output)
    assert [e["escalation_id"] for e in data_resolved["escalations"]] == ["esc_resolved_0001"]
    assert [r["review_id"] for r in data_resolved["reviews"]] == ["rev_resolved_0001"]

    # 5. --campaign-id prefix filter
    res_camp = cli.invoke(
        app,
        [
            "stepback",
            "list",
            "--campaign-id",
            camp_resolved.id[:8],
            "--catalog-dir",
            str(cat_dir),
            "--json",
        ],
    )
    assert res_camp.exit_code == 0, res_camp.output
    data_camp = json.loads(res_camp.output)
    assert data_camp["campaign_id"] == camp_resolved.id
    assert [e["escalation_id"] for e in data_camp["escalations"]] == ["esc_resolved_0001"]


@pytest.mark.anyio
async def test_mcp_stepback_list_and_negative_controls(
    multi_campaign_stepback_env, tmp_path: Path
) -> None:
    cat_dir, camp_active, _camp_resolved = multi_campaign_stepback_env

    # Positive: read-only MCP call with no token succeeds across all campaigns
    res = await stepback_list(catalog_dir=str(cat_dir))
    assert res["ok"] is True
    assert res["review_count"] == 2
    assert res["escalation_count"] == 2
    assert res["active_escalation_count"] == 1

    # Positive: status="open" alias works identically to "active"
    res_open = await stepback_list(status="open", catalog_dir=str(cat_dir))
    assert res_open["ok"] is True
    assert [e["escalation_id"] for e in res_open["escalations"]] == ["esc_active_0001"]

    # Positive: campaign_id filter
    res_cid = await stepback_list(campaign_id=camp_active.id, catalog_dir=str(cat_dir))
    assert res_cid["ok"] is True
    assert [r["review_id"] for r in res_cid["reviews"]] == ["rev_active_0001"]

    # Negative control 1: empty catalog returns empty lists cleanly
    empty_cat = tmp_path / "empty_cat"
    empty_cat.mkdir()
    res_empty = await stepback_list(catalog_dir=str(empty_cat))
    assert res_empty["ok"] is True
    assert res_empty["reviews"] == []
    assert res_empty["escalations"] == []

    # Negative control 2: invalid status filter returns structured error
    res_bad = await stepback_list(status="nonsense", catalog_dir=str(cat_dir))
    assert res_bad["ok"] is False
    assert res_bad["error_code"] == "stepback_invalid_schema"
