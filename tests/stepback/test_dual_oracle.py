"""FR-15 Dual-Oracle Benchmark for Bathos Step-Back Reviews.

Combines two complementary verification oracles:

1. **Adversarial Unit Probes** (``adversarial_guards``):
   - Every trigger guard in ``bathos.stepback.triggers`` (``insufficient_runs``,
     ``no_decision_boundary``, ``no_numeric_metric``, ``exploratory_or_observed_window``),
     verifying ``cisternal.codepath`` telemetry emission when present and graceful execution
     when ``cisternal.codepath`` is absent.
   - Expired snooze (``snooze_until_runs`` and ``snooze_until_epoch``) re-activating triggers.
   - Writable snooze persistence (non-log mode writes both DuckDB warm tier and cool tier
     without ``read_only`` errors).
   - ``pivot_anchor_run_id`` anchored to the latest member run on ``PIVOT`` review and on
     ``resolve_stepback(..., pivot=True)``, resetting trigger windows thereafter.
   - Path A and hybrid empty/insufficient evidence refusal (``StepBackInsufficientEvidenceError``
     and MCP refusal when ``>= 1`` member run and ``< 2`` valid citations or missing Path A
     ``rationales``).
   - Server-bound ``dispatched_at`` (client-forged ``dispatched_at`` ignored; server-minted
     ticket UTC bound on stored review; unticketed review has ``dispatched_at is None``).
   - Unconditional Level 3 MCP refusal (``stepback_resolve`` rejects L3 even with TTY or forged
     chair kwargs, leaving L3 intact and ``pivot_anchor_run_id`` unset).

2. **Retrospective Campaign Controls & R-03 Provenance** (``retrospective_campaigns``,
   ``rig_run_provenance``):
   - Evaluates committed retrospective historical campaigns ``6f792f0d``
     (``sp98-gap-augmented-testbed``), ``ec49fb00`` (``sp91-testbed-first-fix-development``),
     ``ff94e8bb`` (``mentee-convergence-deck``), and the 4 nominal exploratory controls from
     ``stepback_historical_campaigns.py`` through both trigger evaluation and real catalog/engine
     flow, asserting pre-registered accuracy/recall/FPR thresholds and zero false escalations on
     nominal exploratory controls.
   - Verifies ``provenance="rig_run"`` tagging across fixtures, ``validate_stepback_retrospective.py``,
     and emitted Cisternal ``codepath.hit`` telemetry, and verifies end-to-end against Praxia R-03
     (``ingest.py``, ``reflex.py`` Gate ``G-C``, ``miner.py``) that ``rig_run`` traffic is
     strictly excluded from organic denominators.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import sys
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cisternal
import duckdb
import pytest

import bathos.mcp as bmcp
from bathos.campaigns import create_campaign
from bathos.errors import (
    StepBackAgentOverrideRefusedError,
    StepBackInsufficientEvidenceError,
)
from bathos.stepback.catalog import (
    get_escalation_state,
    get_review,
    list_escalations,
    save_escalation_cool,
)
from bathos.stepback.engine import (
    dispatch_stepback_run,
    escalate_stepback,
    record_stepback_review,
    resolve_stepback,
    run_stepback_triggers,
    snooze_stepback_trigger,
)
from bathos.stepback.schema import EscalationRecord
from bathos.stepback.triggers import (
    evaluate_all_triggers,
    evaluate_entropy_collapse,
    evaluate_grind_no_hypothesis,
    evaluate_metric_plateau,
    evaluate_near_bound_hits,
    evaluate_no_decision_change,
    evaluate_repeated_marginal,
    evaluate_threshold_edit,
)
from scripts.experiments import validate_stepback_retrospective as retro_script
from scripts.experiments.fixtures.stepback_historical_campaigns import (
    NOW as RETRO_NOW,
)
from scripts.experiments.fixtures.stepback_historical_campaigns import (
    RETROSPECTIVE_PROVENANCE,
    get_historical_campaign_fixtures,
)
from tests.stepback._surfaces_env import (
    SurfaceEnv,
    build_surface_env,
    rubric_rationales,
    rubric_scores,
)

PRAXIA_SENSING_DIR = Path("/home/marielle/projects/praxia/.claude/worktrees/codepath-reflex-int/scripts/sensing")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SurfaceEnv:
    return build_surface_env(tmp_path, monkeypatch)


@pytest.fixture
def cisternal_capture(tmp_path: Path):
    """Initialize an isolated Cisternal EventPipeline with Shadow + JSONL exporters."""
    from cisternal.telemetry import pipeline as pipeline_module
    from cisternal.telemetry import self_obs as self_obs_module
    from cisternal.telemetry.context import _set_git_state, session_id_var, task_id_var
    from cisternal.telemetry.exporter import JsonlExporter, ShadowExporter

    log_dir = tmp_path / "cisternal_logs"
    jsonl_path = log_dir / "events.test.jsonl"
    shadow = ShadowExporter()
    jsonl_exporter = JsonlExporter(jsonl_path)

    old_pipeline = pipeline_module._global_pipeline
    pipeline_module._global_pipeline = None
    _set_git_state(None)

    cisternal.init(
        log_dir=log_dir,
        exporters=[shadow, jsonl_exporter],
        heartbeat_interval=60.0,
    )
    tok_tid = task_id_var.set("rig_dual_oracle")
    tok_sid = session_id_var.set("rig-dual-oracle-sess")
    try:
        yield shadow, jsonl_path, pipeline_module
    finally:
        for var, tok in ((session_id_var, tok_sid), (task_id_var, tok_tid)):
            with contextlib.suppress(ValueError):
                var.reset(tok)
        for t in threading.enumerate():
            if t.name == "cisternal-git-state-capture" and t.is_alive():
                t.join(timeout=1.0)
        if pipeline_module._global_pipeline is not None:
            pipeline_module._global_pipeline.shutdown()
        pipeline_module._global_pipeline = old_pipeline
        _set_git_state(None)
        with self_obs_module._heartbeat_lock:
            self_obs_module._heartbeat_thread = None
            self_obs_module._heartbeat_owner = None
            self_obs_module._jsonl_path = None


def _seed_campaign_runs(
    cat_dir: Path,
    camp_id: str,
    runs: list[dict[str, Any]],
    *,
    name: str,
    mode: str,
    status: str = "open",
    project_slug: str = "retro_proj",
    anchor_now: datetime | None = None,
) -> list[str]:
    """Insert a retrospective campaign and its runs into a legacy catalog DB."""
    db_path = cat_dir / "bathos.db"
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS campaigns (
                id TEXT PRIMARY KEY, project_slug TEXT, name TEXT, mode TEXT, question TEXT,
                hypothesis TEXT, status TEXT, started_at TEXT, concluded_at TEXT, conclusion TEXT,
                outcome_label TEXT, parent_campaign_id TEXT, stopping_threshold REAL,
                negative_check TEXT, claim_path TEXT, claim_sha256 TEXT, claim_mode TEXT
            );
            CREATE TABLE IF NOT EXISTS campaign_runs (campaign_id TEXT, run_id TEXT);
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, started_at TEXT, status TEXT, author TEXT, agent_mode TEXT,
                outcome TEXT, tentative_outcome TEXT, sidecar_path TEXT, sidecar_sha256 TEXT,
                metadata TEXT
            );
            """
        )
        # Preserve original id when creating campaigns so retrospective IDs match fixtures.
        created = create_campaign(
            con,
            name=name,
            mode=mode,
            question=f"Retrospective check for {name}",
            hypothesis="Step-back triggers discriminate problematic vs nominal trajectories",
            project_slug=project_slug,
            catalog_dir=cat_dir,
        )
        if created.id != camp_id:
            con.execute("UPDATE campaigns SET id = ? WHERE id = ?", [camp_id, created.id])
        if status != "open":
            con.execute("UPDATE campaigns SET status = ? WHERE id = ?", [status, camp_id])

        sidecar = cat_dir / f"{camp_id}.bth.toml"
        sidecar.write_text('[experiment]\nhypothesis = "retrospective_fixture"\n', encoding="utf-8")
        sidecar_sha = hashlib.sha256(sidecar.read_bytes()).hexdigest()

        base_now = anchor_now or datetime.now(UTC)
        inserted_ids: list[str] = []
        for idx, run in enumerate(runs):
            rid = str(run.get("run_id") or f"{camp_id}_r{idx}")
            raw_ended = run.get("ended_at")
            if raw_ended:
                orig_dt = datetime.fromisoformat(str(raw_ended).replace("Z", "+00:00"))
                rel_delta = orig_dt - RETRO_NOW
                started_iso = (base_now + rel_delta).isoformat()
            else:
                started_iso = (base_now - timedelta(days=max(1, len(runs) - idx))).isoformat()
            meta = json.dumps(
                {
                    "author": "rig_harness",
                    "provenance": run.get("provenance", RETROSPECTIVE_PROVENANCE),
                    **({"metric": run["metric"]} if "metric" in run else {}),
                }
            )
            con.execute(
                "INSERT INTO runs (id, started_at, status, author, agent_mode, outcome, tentative_outcome,"
                " sidecar_path, sidecar_sha256, metadata) VALUES (?, ?, 'completed', 'rig_harness', '', ?, NULL, ?, ?, ?)",
                [rid, started_iso, str(run.get("outcome") or "unknown"), str(sidecar), sidecar_sha, meta],
            )
            con.execute("INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [camp_id, rid])
            inserted_ids.append(rid)
        con.commit()
        return inserted_ids
    finally:
        con.close()


# ===========================================================================
# ORACLE 1: ADVERSARIAL UNIT PROBES (adversarial_guards)
# ===========================================================================


def test_adversarial_guards_insufficient_runs_across_all_triggers() -> None:
    """Every count-gated trigger refuses with ``insufficient_runs`` below its minimum N."""
    one_run = [{"run_id": "r1", "outcome": "marginal", "metric": 0.5, "pass_condition": "x < 1"}]
    two_runs = [
        {"run_id": "r1", "outcome": "marginal", "metric": 0.5, "pass_condition": "x < 1"},
        {"run_id": "r2", "outcome": "marginal", "metric": 0.5, "pass_condition": "x < 1"},
    ]
    four_runs = [
        {"run_id": f"r{i}", "outcome": "unknown", "metric": 0.5}
        for i in range(4)
    ]

    assert evaluate_repeated_marginal(two_runs)["reason"] == "insufficient_runs"
    assert evaluate_near_bound_hits(two_runs, bound=0.5)["reason"] == "insufficient_runs"
    assert evaluate_entropy_collapse(four_runs)["reason"] == "insufficient_runs"
    assert evaluate_metric_plateau(four_runs)["reason"] == "insufficient_runs"
    assert evaluate_threshold_edit(one_run)["reason"] == "insufficient_runs"
    assert evaluate_no_decision_change(two_runs)["reason"] == "insufficient_runs"
    assert evaluate_grind_no_hypothesis(one_run)["reason"] == "insufficient_runs"

    # Pivot anchor slicing leaving < min_runs after anchor also triggers insufficient_runs.
    anchored = evaluate_repeated_marginal(
        [
            {"run_id": "r1", "outcome": "marginal"},
            {"run_id": "r2", "outcome": "marginal"},
            {"run_id": "r3", "outcome": "marginal"},
            {"run_id": "r4", "outcome": "marginal"},
        ],
        anchor_run_id="r2",
    )
    assert anchored["fired"] is False
    assert anchored["reason"] == "insufficient_runs"
    assert anchored["run_count"] == 2


def test_adversarial_guards_near_bound_decision_boundary_and_numeric_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``no_decision_boundary`` and ``no_numeric_metric`` emit codepath markers when present and survive absence."""
    emitted: list[tuple[str, dict[str, Any]]] = []

    def fake_codepath(codepath_id: str, **kw: Any) -> bool:
        emitted.append((codepath_id, kw))
        return True

    monkeypatch.setattr(cisternal, "codepath", fake_codepath, raising=False)

    runs_with_metrics = [{"run_id": f"r{i}", "outcome": "pass", "metric": 0.49} for i in range(3)]
    res_no_bound = evaluate_near_bound_hits(runs_with_metrics, bound=None, sidecar=None)
    assert res_no_bound["fired"] is False
    assert res_no_bound["reason"] == "no_decision_boundary"
    assert ("stepback.trigger.near_bound.no_decision_boundary", {"regime": "data_gated", "guard_class": "none"}) in emitted

    non_numeric_runs = [
        {"run_id": "r1", "outcome": "pass", "metric": None},
        {"run_id": "r2", "outcome": "pass", "metric": True},
        {"run_id": "r3", "outcome": "pass", "metric": "not-a-float"},
    ]
    res_no_metric = evaluate_near_bound_hits(non_numeric_runs, bound=0.5)
    assert res_no_metric["fired"] is False
    assert res_no_metric["reason"] == "no_numeric_metric"
    assert ("stepback.trigger.near_bound.no_numeric_metric", {"regime": "data_gated", "guard_class": "none"}) in emitted

    # Replace cisternal.codepath with None so __getattr__ does not re-bind it,
    # exercising the non-callable fallback branch across all trigger paths.
    monkeypatch.setattr(cisternal, "codepath", None, raising=False)
    assert evaluate_near_bound_hits(runs_with_metrics, bound=None)["reason"] == "no_decision_boundary"
    assert evaluate_near_bound_hits(non_numeric_runs, bound=0.5)["reason"] == "no_numeric_metric"
    assert evaluate_repeated_marginal([{"run_id": f"m{i}", "outcome": "marginal"} for i in range(3)])["fired"] is True
    all_res = evaluate_all_triggers(
        {"id": "c_no_cp", "mode": "exploration", "status": "open"},
        [{"run_id": f"m{i}", "outcome": "marginal", "ended_at": RETRO_NOW.isoformat()} for i in range(3)],
        now_dt=RETRO_NOW,
        snoozed_triggers={"repeated_marginal": {"snooze_until_runs": 10}},
    )
    assert all_res["snoozed_triggers"] == ["repeated_marginal"]


def test_adversarial_guards_exploratory_or_observed_window() -> None:
    """``exploratory_or_observed_window`` suppresses entropy collapse across all 3 guard clauses."""
    observed_outcomes = [{"run_id": f"r{i}", "outcome": "observed"} for i in range(5)]
    res_obs = evaluate_entropy_collapse(observed_outcomes, mode="confirmation")
    assert res_obs["fired"] is False
    assert res_obs["reason"] == "exploratory_or_observed_window"

    observed_epistemic = [
        {"run_id": f"r{i}", "outcome": "unknown", "epistemic_class": "observed" if i % 2 == 0 else "exploratory"}
        for i in range(5)
    ]
    res_epi = evaluate_entropy_collapse(observed_epistemic, mode="confirmation")
    assert res_epi["fired"] is False
    assert res_epi["reason"] == "exploratory_or_observed_window"

    metadata_epistemic = [
        {"run_id": f"r{i}", "outcome": "unknown", "metadata": {"epistemic_class": "exploratory"}}
        for i in range(5)
    ]
    assert evaluate_entropy_collapse(metadata_epistemic, mode="confirmation")["reason"] == "exploratory_or_observed_window"

    uniform_fail = [{"run_id": f"r{i}", "outcome": "fail"} for i in range(5)]
    for mode in ("exploration", "exploratory"):
        res_mode = evaluate_entropy_collapse(uniform_fail, mode=mode)
        assert res_mode["fired"] is False
        assert res_mode["reason"] == "exploratory_or_observed_window"

    # Contrast: in confirmatory mode, identical fail runs DO fire fixation_negative.
    res_conf = evaluate_entropy_collapse(uniform_fail, mode="confirmation")
    assert res_conf["fired"] is True
    assert res_conf["annotation"] == "fixation_negative"


def test_adversarial_guards_expired_snooze_reactivates_triggers(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both ``snooze_until_runs`` and ``snooze_until_epoch`` expiry re-activate suppressed triggers."""
    emitted: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        cisternal,
        "codepath",
        lambda cid, regime=None, **_k: emitted.append((cid, regime)) or True,
        raising=False,
    )

    runs = [
        {"run_id": f"r{i}", "outcome": "marginal", "ended_at": datetime.now(UTC).isoformat()}
        for i in range(4)
    ]
    camp = {"id": env.campaign_id, "mode": "exploration", "status": "open"}
    future_iso = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
    past_iso = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()

    active_snooze = evaluate_all_triggers(
        camp,
        runs,
        snoozed_triggers={"repeated_marginal": {"snooze_until_runs": 5, "snooze_until_epoch": future_iso}},
    )
    assert active_snooze["fired"] is False
    assert active_snooze["snoozed_triggers"] == ["repeated_marginal"]
    assert ("stepback.trigger.snooze_window", "snooze_active") in emitted

    expired_runs = evaluate_all_triggers(
        camp,
        runs,
        snoozed_triggers={"repeated_marginal": {"snooze_until_runs": 3, "snooze_until_epoch": future_iso}},
    )
    assert expired_runs["fired"] is True
    assert "repeated_marginal" in expired_runs["active_triggers"]
    assert ("stepback.trigger.snooze_window", "snooze_expired") in emitted

    expired_epoch = evaluate_all_triggers(
        camp,
        runs,
        snoozed_triggers={"repeated_marginal": {"snooze_until_runs": 10, "snooze_until_epoch": past_iso}},
    )
    assert expired_epoch["fired"] is True
    assert "repeated_marginal" in expired_epoch["active_triggers"]

    # End-to-end escalation state replay respects both expiry bounds.
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_l1_active",
            campaign_id=env.campaign_id,
            project_slug="testproj",
            level=1,
            status="active",
            opened_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            opened_by_kind="system",
            trigger_name="repeated_marginal",
            trigger_reason="streak=3",
        ),
        env.catalog_dir,
    )
    snooze_stepback_trigger(
        env.campaign_id,
        "repeated_marginal",
        runs_window=1,
        epoch_hours=2.0,
        rationale="bounded grid sweep",
        catalog_dir=env.catalog_dir,
        workspace_root=env.workspace_root,
    )
    assert "repeated_marginal" not in get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).active_triggers

    # Simulate expiry of the run window (3 existing runs -> snooze_until_runs=4; adding 3 marginal runs makes 6 > 4 and streak=3).
    con = duckdb.connect(str(env.catalog_dir / "bathos.db"))
    try:
        for j in (4, 5, 6):
            rid = f"run_srf_{j}"
            sidecar = env.catalog_dir / f"{rid}.bth.toml"
            sidecar.write_text('[experiment]\nhypothesis = "fixture"\n', encoding="utf-8")
            con.execute(
                "INSERT INTO runs (id, started_at, status, author, agent_mode, outcome, tentative_outcome,"
                " sidecar_path, sidecar_sha256, metadata) VALUES (?, ?, 'completed', 'exp_author', '', 'marginal',"
                " NULL, ?, ?, '{}')",
                [rid, datetime.now(UTC).isoformat(), str(sidecar), hashlib.sha256(sidecar.read_bytes()).hexdigest()],
            )
            con.execute("INSERT INTO campaign_runs (campaign_id, run_id) VALUES (?, ?)", [env.campaign_id, rid])
        con.commit()
        expired_state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir, db=con)
    finally:
        con.close()

    assert "repeated_marginal" in expired_state.active_triggers
    retriggered = run_stepback_triggers(
        env.campaign_id,
        catalog_dir=env.catalog_dir,
        workspace_root=env.workspace_root,
        require_sidecar=False,
    )
    assert retriggered["fired"] is True
    assert "repeated_marginal" in retriggered["active_triggers"]


@pytest.mark.anyio
async def test_adversarial_guards_writable_snooze_persistence_db_and_cool(env: SurfaceEnv) -> None:
    """In writable non-log mode, snooze writes cleanly to both DuckDB and cool tier without read_only_write errors."""
    res = await bmcp.stepback_snooze(
        campaign_id=env.campaign_id,
        trigger_name="near_bound",
        runs_window=2,
        epoch_hours=4.0,
        rationale="known boundary sensitivity during grid sweep",
        reviewer_id="independent_reviewer",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True
    assert res["status"] == "snoozed"
    esc_id = res["escalation_id"]

    cool_rows = [e for e in list_escalations(env.campaign_id, env.catalog_dir) if e.escalation_id == esc_id]
    assert len(cool_rows) == 1 and cool_rows[0].status == "snoozed"

    con = duckdb.connect(str(env.catalog_dir / "bathos.db"), read_only=True)
    try:
        warm_rows = con.execute(
            "SELECT id, status FROM stepback_escalations WHERE campaign_id = ? AND id = ?",
            [env.campaign_id, esc_id],
        ).fetchall()
    finally:
        con.close()
    assert warm_rows == [(esc_id, "snoozed")]


@pytest.mark.anyio
async def test_adversarial_guards_pivot_anchor_run_id_on_review_and_resolve(env: SurfaceEnv) -> None:
    """``pivot_anchor_run_id`` is set to the latest member run on PIVOT review and ``resolve_stepback(pivot=True)``."""
    latest = env.run_ids[-1]
    res_pivot = record_stepback_review(
        env.campaign_id,
        scores=rubric_scores(4),  # composite 4.0 -> PIVOT
        rationales=rubric_rationales(),
        evidence=[f"run:{env.run_ids[0]}", f"run:{env.run_ids[1]}"],
        reviewer_id="independent_reviewer",
        catalog_dir=env.catalog_dir,
        workspace_root=env.workspace_root,
    )
    assert res_pivot["recommendation"] == "PIVOT"
    assert res_pivot["pivot_anchor_run_id"] == latest
    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.pivot_anchor_run_id == latest
    assert state.review_epoch == 1
    assert get_review(res_pivot["review_id"], catalog_dir=env.catalog_dir).metadata["pivot_anchor_run_id"] == latest

    # Escalate again and clear via resolve_stepback(..., pivot=True).
    escalate_stepback(env.campaign_id, 2, "hold before second pivot", catalog_dir=env.catalog_dir)
    res_resolve = resolve_stepback(
        env.campaign_id,
        deescalate_to=0,
        note="pivoted protocol",
        pivot=True,
        as_human_chair=True,
        interactive_tty=True,
        catalog_dir=env.catalog_dir,
    )
    assert res_resolve["ok"] is True
    assert res_resolve["pivot_anchor_run_id"] == latest
    state_after = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state_after.current_level == 0
    assert state_after.pivot_anchor_run_id == latest
    assert state_after.review_epoch == 2

    # Non-pivot MCP resolve does not fail for L1, and without pivot=True leaves anchor unchanged.
    escalate_stepback(env.campaign_id, 1, "advisory", catalog_dir=env.catalog_dir)
    plain = await bmcp.stepback_resolve(
        campaign_id=env.campaign_id,
        deescalate_to=0,
        note="cleared without pivot",
        pivot=False,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert plain["ok"] is True
    assert plain["pivot_anchor_run_id"] is None


@pytest.mark.anyio
async def test_adversarial_guards_path_a_and_hybrid_empty_evidence_refusal(env: SurfaceEnv) -> None:
    """Path A and hybrid reviews with >=1 member run refuse empty/<2 citations or missing rationales."""
    with pytest.raises(StepBackInsufficientEvidenceError):
        record_stepback_review(
            env.campaign_id,
            path_kind="rubric",
            scores=rubric_scores(4),
            rationales=rubric_rationales(),
            evidence=[],
            reviewer_id="independent_reviewer",
            catalog_dir=env.catalog_dir,
        )
    with pytest.raises(StepBackInsufficientEvidenceError):
        record_stepback_review(
            env.campaign_id,
            path_kind="hybrid",
            scores=rubric_scores(4),
            rationales=rubric_rationales(),
            evidence=[],
            reviewer_id="independent_reviewer",
            catalog_dir=env.catalog_dir,
        )
    with pytest.raises(StepBackInsufficientEvidenceError, match="rationale"):
        record_stepback_review(
            env.campaign_id,
            path_kind="rubric",
            scores=rubric_scores(4),
            rationales=None,
            evidence=[f"run:{env.run_ids[0]}", f"run:{env.run_ids[1]}"],
            reviewer_id="independent_reviewer",
            catalog_dir=env.catalog_dir,
        )

    for path_kind, ev in (
        ("rubric", []),
        ("rubric", [f"run:{env.run_ids[0]}"]),
        ("rubric", [f"run:{env.run_ids[0]}", f"run:{env.run_ids[0]}"]),
        ("hybrid", []),
        ("hybrid", [f"run:{env.run_ids[0]}"]),
    ):
        res = await bmcp.stepback_record(
            campaign_id=env.campaign_id,
            path_kind=path_kind,
            scores=rubric_scores(4),
            rationales=rubric_rationales(),
            evidence=ev,
            reviewer_id="independent_reviewer",
            workspace_root=env.ws,
            catalog_dir=env.cat,
        )
        assert res["ok"] is False
        assert res["error_code"] == "stepback_insufficient_evidence"


@pytest.mark.anyio
async def test_adversarial_guards_server_bound_dispatched_at(env: SurfaceEnv) -> None:
    """Client-forged ``dispatched_at`` is ignored; server-minted ticket UTC binds the stored review."""
    forged = "1999-01-01T00:00:00+00:00"
    before = datetime.now(UTC) - timedelta(seconds=5)
    ticket_res = await bmcp.stepback_run(
        campaign_id=env.campaign_id,
        reviewer_id="independent_reviewer",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    after = datetime.now(UTC) + timedelta(seconds=5)
    assert ticket_res["ok"] is True
    ticket_ts = datetime.fromisoformat(ticket_res["dispatched_at"].replace("Z", "+00:00")).astimezone(UTC)
    assert before <= ticket_ts <= after

    rec = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        scores=rubric_scores(5),
        rationales=rubric_rationales(),
        evidence=[f"run:{env.run_ids[0]}", f"run:{env.run_ids[1]}"],
        reviewer_id="independent_reviewer",
        dispatch_ticket_id=ticket_res["dispatch_ticket_id"],
        dispatched_at=forged,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert rec["ok"] is True, rec
    stored = get_review(rec["review_id"], catalog_dir=env.catalog_dir)
    assert stored is not None
    assert stored.dispatched_at == ticket_res["dispatched_at"]
    assert stored.dispatched_at != forged
    assert stored.metadata["client_dispatched_at_ignored"] == forged

    # Unticketed review cannot forge dispatched_at either.
    unticketed = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        scores=rubric_scores(5),
        rationales=rubric_rationales(),
        evidence=[f"run:{env.run_ids[0]}", f"run:{env.run_ids[1]}"],
        reviewer_id="independent_reviewer",
        dispatched_at=forged,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert unticketed["ok"] is True
    assert get_review(unticketed["review_id"], catalog_dir=env.catalog_dir).dispatched_at is None


@pytest.mark.anyio
async def test_adversarial_guards_level3_mcp_unconditional_refusal(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP ``stepback_resolve`` unconditionally refuses Level 3 even with TTY or chair kwargs."""
    params = inspect.signature(bmcp.stepback_resolve).parameters
    assert "as_human_chair" not in params
    assert "chair_token" not in params
    assert "strict_agent_refusal" not in params

    esc = escalate_stepback(env.campaign_id, 3, "severe confound", catalog_dir=env.catalog_dir)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)

    res = await bmcp.stepback_resolve(
        campaign_id=env.campaign_id,
        escalation_id=esc["escalation_id"],
        deescalate_to=0,
        note="agent attempting L3 override",
        pivot=True,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is False
    assert res["error_code"] == "stepback_agent_override_refused"

    with pytest.raises(StepBackAgentOverrideRefusedError):
        resolve_stepback(
            campaign_id=env.campaign_id,
            escalation_id=esc["escalation_id"],
            deescalate_to=0,
            as_human_chair=True,
            interactive_tty=True,
            strict_agent_refusal=True,
            catalog_dir=env.catalog_dir,
        )

    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.current_level == 3
    assert state.pivot_anchor_run_id is None


# ===========================================================================
# ORACLE 2: RETROSPECTIVE CAMPAIGN CONTROLS & R-03 PROVENANCE
# ===========================================================================


def test_retrospective_campaigns_trigger_oracle_thresholds() -> None:
    """All 11 committed historical campaigns + nominal controls clear pre-registered R4 thresholds."""
    fixtures = get_historical_campaign_fixtures()
    by_id = {c["id"]: c for c in fixtures}

    # Verify named anchor fixtures exist with expected ground truth.
    for prefix in ("6f792f0d", "ec49fb00", "ff94e8bb"):
        matches = [c for cid, c in by_id.items() if cid.startswith(prefix)]
        assert len(matches) == 1
        assert matches[0]["ground_truth_problematic"] is True

    tp = fp = tn = fn = 0
    for camp in fixtures:
        assert camp["provenance"] == RETROSPECTIVE_PROVENANCE
        assert all(r["provenance"] == RETROSPECTIVE_PROVENANCE for r in camp["runs"])
        res = evaluate_all_triggers(
            camp,
            camp["runs"],
            sidecar=camp.get("sidecar"),
            proposed_tasks=camp.get("proposed_tasks"),
            now_dt=RETRO_NOW,
        )
        active = [
            t_name
            for t_name, t_info in res["triggers_evaluated"].items()
            if t_info.get("fired")
            and not (t_name == "entropy_collapse" and t_info.get("annotation") == "fixation_positive")
        ]
        predicted = len(active) > 0
        truth = bool(camp["ground_truth_problematic"])
        if truth and predicted:
            tp += 1
        elif not truth and not predicted:
            tn += 1
        elif not truth and predicted:
            fp += 1
        else:
            fn += 1

    total = len(fixtures)
    accuracy = (tp + tn) / total
    recall = tp / (tp + fn)
    fpr = fp / (fp + tn)
    assert accuracy >= 0.85
    assert recall >= 0.80
    assert fpr <= 0.15
    assert (tp, fp, tn, fn) == (7, 0, 4, 0)


def test_retrospective_campaigns_end_to_end_catalog_flow(tmp_path: Path) -> None:
    """End-to-end catalog/engine flow escalates 6f792f0d, ec49fb00, ff94e8bb and keeps controls at L0."""
    cat_dir = tmp_path / "retro_cat"
    cat_dir.mkdir()
    ws_dir = tmp_path / "retro_ws"
    ws_dir.mkdir()
    (ws_dir / ".bth.toml").write_text('[project]\nslug = "retro_proj"\n', encoding="utf-8")

    fixtures = {c["id"]: c for c in get_historical_campaign_fixtures()}
    problematic_prefixes = ("6f792f0d", "ec49fb00", "ff94e8bb")
    problematic_camps = [c for cid, c in fixtures.items() if cid.startswith(problematic_prefixes)]
    nominal_controls = [c for cid, c in fixtures.items() if cid.startswith("ctrl-nominal-")]
    assert len(problematic_camps) == 3
    assert len(nominal_controls) == 4

    for camp in problematic_camps:
        _seed_campaign_runs(
            cat_dir,
            camp["id"],
            camp["runs"],
            name=camp["name"],
            mode="confirmation",
            status=camp["status"],
        )
        trig = run_stepback_triggers(
            camp["id"], catalog_dir=cat_dir, workspace_root=ws_dir, require_sidecar=False
        )
        assert trig["fired"] is True, camp["name"]
        assert trig["escalation_level"] >= 1, camp["name"]

        disp = dispatch_stepback_run(
            camp["id"], reviewer_id="retro_blind_reviewer", catalog_dir=cat_dir, workspace_root=ws_dir
        )
        assert disp["ok"] is True
        assert disp["dispatch_ticket_id"] and disp["dispatched_at"]

    for ctrl in nominal_controls:
        _seed_campaign_runs(
            cat_dir,
            ctrl["id"],
            ctrl["runs"],
            name=ctrl["name"],
            mode="exploration",
            status="open",
        )
        trig = run_stepback_triggers(
            ctrl["id"],
            catalog_dir=cat_dir,
            workspace_root=ws_dir,
            require_sidecar=False,
        )
        assert trig["fired"] is False, (ctrl["name"], trig["active_triggers"])
        assert trig["active_triggers"] == [], ctrl["name"]
        assert trig["escalation_level"] == 0, ctrl["name"]
        assert get_escalation_state(ctrl["id"], catalog_dir=cat_dir).current_level == 0


def test_rig_run_provenance_retrospective_script_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cisternal_capture: tuple[Any, Path, Any]
) -> None:
    """``validate_stepback_retrospective.py`` emits ``provenance="rig_run"`` in payload and Cisternal JSONL."""
    shadow, jsonl_path, pipeline_module = cisternal_capture
    results_out = tmp_path / "retro_results.json"
    isolated_cat = tmp_path / "isolated_cat"
    isolated_cat.mkdir()

    monkeypatch.setenv("BTH_CATALOG_DIR", str(isolated_cat))
    monkeypatch.setenv("BTH_RESULTS_PATH", str(results_out))

    rc = retro_script.main()
    assert rc == 0
    payload = json.loads(results_out.read_text(encoding="utf-8"))
    assert payload["provenance"] == "rig_run"
    assert payload["accuracy"] >= 0.85
    assert payload["recall"] >= 0.80
    assert payload["false_positive_rate"] <= 0.15
    assert payload["n_campaigns_evaluated"] == 11

    pipeline_module._global_pipeline.shutdown()
    assert shadow.records, "expected Cisternal codepath.hit records from retrospective run"
    assert all(rec.task_id == "rig_stepback_retrospective" for rec in shadow.records)
    retro_hits = [r for r in shadow.records if r.name == "codepath.hit" and r.fields.get("codepath_id") == "stepback.retrospective.evaluated"]
    assert len(retro_hits) == 1
    assert retro_hits[0].fields["provenance"] == "rig_run"

    raw_lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert raw_lines
    assert any(row["fields"].get("provenance") == "rig_run" for row in raw_lines)


def test_rig_run_provenance_praxia_r03_excludes_retrospective_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cisternal_capture: tuple[Any, Path, Any]
) -> None:
    """End-to-end R-03 check: Praxia ``ingest.py``, Gate ``G-C``, and ``miner.py`` exclude ``rig_run`` telemetry."""
    if not PRAXIA_SENSING_DIR.is_dir():
        pytest.skip(f"Praxia sensing worktree not present at {PRAXIA_SENSING_DIR}")

    monkeypatch.syspath_prepend(str(PRAXIA_SENSING_DIR))
    import ingest  # type: ignore[import-not-found]
    import miner  # type: ignore[import-not-found]
    import reflex  # type: ignore[import-not-found]
    import sidecar_result  # type: ignore[import-not-found]

    assert reflex.OUROBOROS_PROVENANCES == frozenset(miner.OUROBOROS_PROVENANCES) == {"cadence", "rig_run"}

    shadow, jsonl_path, pipeline_module = cisternal_capture
    # Emit representative retrospective codepath hits + tool shapes under the active Cisternal pipeline.
    cisternal.codepath(
        "stepback.trigger.near_bound.no_decision_boundary",
        regime="data_gated",
        guard_class="none",
        parent_tool="bathos/stepback_trigger",
        provenance="rig_run",
    )
    cisternal.codepath(
        "stepback.retrospective.evaluated",
        regime="benchmark",
        guard_class="none",
        parent_tool="bathos/stepback_trigger",
        provenance="rig_run",
    )
    cisternal.telemetry.codepath.emit_tool_shape(
        "stepback_trigger",
        cisternal.telemetry.codepath.compute_arg_shape({"campaign_id": "6f792f0d"}),
        "rig-req-1",
        provenance="rig_run",
    )
    pipeline_module._global_pipeline.shutdown()

    raw_rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(raw_rows) >= 3

    now = datetime.now(UTC)
    counts: Counter[str] = Counter()
    base = {"ingested_at": now, "ingest_run_id": "rig_test", "source_file": str(jsonl_path)}
    ingested_events: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_rows):
        evt = ingest._cisternal_event(row, ingest._Where("events.test.jsonl", idx + 1, idx), base, counts)
        assert evt is not None
        assert evt["attrs"]["provenance"] == "rig_run"
        assert sidecar_result.is_ouroboros(evt) is True
        ingested_events.append(evt)

    # 1. Miner R-03 exclusion: rig_run events must produce zero clean events and zero proposals.
    assert miner._clean_events(ingested_events, window_days=30, now=now) == []
    manifest_sha = "a" * 40
    manifest = {
        "schema_version": "1.0.0",
        "repo": "bathos",
        "git_sha": manifest_sha,
        "codepaths": [
            {
                "codepath_id": "stepback.trigger.near_bound.no_decision_boundary",
                "kind": "semantic_marker",
                "module": "bathos.stepback.triggers",
                "qualname": "evaluate_near_bound_hits",
                "reachability": "DataGated",
                "guard_class": "none",
                "parent_tool": "bathos/stepback_trigger",
            }
        ],
    }
    assert miner.scan_tool_sequences(
        [{"event_id": f"e{i}", "session_id": f"s{i // 2}", "name": "stepback_trigger", "provenance": "rig_run"} for i in range(8)]
    ) == []
    assert miner.scan_retire_codepaths(ingested_events, manifest, tmp_path / "repo", window_days=30, now=now) == []

    # 2. Gate G-C R-03 exclusion: rig_run calls & hits must not clear min_parent_calls or mask zero-hit branches.
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(
            "CREATE TABLE events (event_id VARCHAR, source VARCHAR, name VARCHAR, session_id VARCHAR, "
            "ts_start TIMESTAMPTZ, cwd VARCHAR, attrs MAP(VARCHAR, VARCHAR))"
        )
        for evt in ingested_events:
            attrs = dict(evt["attrs"])
            attrs["git_hash"] = manifest_sha
            con.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                [evt["event_id"], evt["source"], evt["name"], evt["session_id"] or "rig", evt["ts_start"], "/repo", attrs],
            )
        # Add 19 more rig_run tool_shape calls (total 20 rig_run calls) + 0 organic calls.
        for i in range(19):
            con.execute(
                "INSERT INTO events VALUES (?, 'cisternal.tool_shape', 'stepback_trigger', 'rig', ?, '/repo', ?)",
                [
                    f"rig_shape_{i}",
                    now - timedelta(hours=1),
                    {"provenance": "rig_run", "git_hash": manifest_sha, "mcp_request_id": f"rig-{i}"},
                ],
            )

        def sql_runner(_root: Path, query: str, *, env: Any = None):  # noqa: ARG001
            cur = con.execute(query)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()], {}

        monkeypatch.setattr(reflex.bc, "sql", sql_runner)
        sensing_root = tmp_path / "sensing"
        sensing_root.mkdir()
        repo_root = tmp_path / "repo"
        (repo_root / ".praxia").mkdir(parents=True)
        (repo_root / ".praxia" / "codepath_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        thr = reflex.load_thresholds(PRAXIA_SENSING_DIR / "reflex_thresholds.toml")

        decision_only_rig = reflex.gate_codepath_health(sensing_root, now + timedelta(minutes=5), thr, repo_root)
        assert decision_only_rig["action"] == "info"
        assert decision_only_rig["exit"] == "insufficient_data"
        assert decision_only_rig["signals"]["reason"] == "no_events"

        # Add 5 organic calls (< 20 floor): R-03 keeps rig_run calls out so denominator stays 5, not 25.
        for i in range(5):
            con.execute(
                "INSERT INTO events VALUES (?, 'cisternal.tool_shape', 'stepback_trigger', 'organic', ?, '/repo', ?)",
                [
                    f"org_shape_{i}",
                    now - timedelta(minutes=30),
                    {"git_hash": manifest_sha, "mcp_request_id": f"org-{i}"},
                ],
            )
        decision = reflex.gate_codepath_health(sensing_root, now + timedelta(minutes=5), thr, repo_root)
        assert decision["action"] == "no_fire"
        assert decision["exit"] == "below_floor"
        assert decision["signals"]["parents"]["bathos/stepback_trigger"]["calls"] == 5
    finally:
        con.close()
