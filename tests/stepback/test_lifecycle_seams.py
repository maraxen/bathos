"""FR-12: step-back trigger wiring at the campaign / run lifecycle seams.

Covers `add_run_to_campaign` and run completion (`runner.run_script`) evaluating the step-back
triggers (non-blocking, Decision D1), and the previously orphaned `get_execution_advisory`,
`check_conclude_posture` and `evaluate_downstream_outcomes` helpers now having production call
sites in `campaigns.py`.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos import campaigns
from bathos.campaigns import (
    CampaignError,
    add_run_to_campaign,
    conclude_campaign,
    create_campaign,
    evaluate_campaign_stepback_outcomes,
)
from bathos.catalog import init_catalog, write_run
from bathos.compact import compact
from bathos.runner import run_script
from bathos.schema import Run
from bathos.stepback.catalog import get_escalation_state, list_escalations, save_review_cool
from bathos.stepback.schema import EscalationRecord, StepBackReview

BASE = datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC)


def _catalog_with_runs(tmp_catalog: Path, outcomes: list[str]) -> list[str]:
    """Write one cool run per outcome (hourly, oldest first) and compact them warm."""
    init_catalog(tmp_catalog)
    ids: list[str] = []
    for i, outcome in enumerate(outcomes):
        run = Run(
            project_slug="proj",
            command=f"python r{i}.py",
            argv=["python", f"r{i}.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=BASE + timedelta(hours=i),
            status="completed",
            exit_code=0,
            outcome=outcome,
        )
        write_run(run, tmp_catalog)
        ids.append(run.id)
    compact(tmp_catalog)
    return ids


def _db(tmp_catalog: Path):
    return duckdb.connect(str(tmp_catalog / "bathos.db"))


# --------------------------------------------------------------------------------------
# add_run_to_campaign -> run_stepback_triggers
# --------------------------------------------------------------------------------------


def test_add_run_triggers_escalate_0_to_1_then_streak_1_to_2(tmp_catalog: Path, capsys):
    ids = _catalog_with_runs(tmp_catalog, ["marginal"] * 4)
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        for rid in ids[:2]:
            add_run_to_campaign(db, camp.id, rid, catalog_dir=tmp_catalog)
        # Two marginal runs: not enough for the streak trigger yet.
        assert get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db).current_level == 0

        add_run_to_campaign(db, camp.id, ids[2], catalog_dir=tmp_catalog)
        state = get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db)
        assert state.current_level == 1
        assert "repeated_marginal" in state.active_triggers
        assert "advisory raised to Level 1" in capsys.readouterr().err

        # A fourth marginal run extends the streak into a new run: Level 1 -> 2 (D1 hold).
        add_run_to_campaign(db, camp.id, ids[3], catalog_dir=tmp_catalog)
        state = get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db)
        assert state.current_level == 2
        levels = [(e.level, e.status) for e in list_escalations(camp.id, tmp_catalog, db=db)]
        # The superseded Level 1 record is marked, only the hold stays active.
        assert (1, "superseded") in levels
        assert [lvl for lvl, status in levels if status == "active"] == [2]
    finally:
        db.close()


def test_add_run_triggers_never_block_or_fail_the_add(tmp_catalog: Path, monkeypatch):
    ids = _catalog_with_runs(tmp_catalog, ["marginal"])
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")

        def boom(*_a, **_k):
            raise RuntimeError("trigger engine exploded")

        monkeypatch.setattr("bathos.stepback.engine.run_stepback_triggers", boom)
        add_run_to_campaign(db, camp.id, ids[0], catalog_dir=tmp_catalog)  # must not raise
        rows = db.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [camp.id]
        ).fetchall()
        assert [r[0] for r in rows] == [ids[0]]
    finally:
        db.close()


def test_add_run_triggers_skipped_without_catalog_dir(tmp_catalog: Path, monkeypatch):
    """No catalog_dir means nowhere to persist an escalation: the hook must not guess one."""
    ids = _catalog_with_runs(tmp_catalog, ["marginal"])
    db = _db(tmp_catalog)
    calls: list[tuple] = []
    monkeypatch.setattr(
        "bathos.stepback.engine.run_stepback_triggers", lambda *a, **k: calls.append((a, k))
    )
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        add_run_to_campaign(db, camp.id, ids[0])
    finally:
        db.close()
    assert calls == []


def test_add_run_triggers_thread_proposed_tasks_into_scale_up(tmp_catalog: Path):
    ids = _catalog_with_runs(tmp_catalog, [""])
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        add_run_to_campaign(db, camp.id, ids[0], catalog_dir=tmp_catalog, proposed_tasks=50)
        state = get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db)
        assert state.current_level == 1
        assert "scale_up" in state.active_triggers
    finally:
        db.close()


def test_add_run_triggers_evaluation_is_idempotent_without_new_runs(tmp_catalog: Path):
    from bathos.stepback.engine import run_stepback_triggers

    ids = _catalog_with_runs(tmp_catalog, ["marginal"] * 3)
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        for rid in ids:
            add_run_to_campaign(db, camp.id, rid, catalog_dir=tmp_catalog)
        assert get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db).current_level == 1
        for _ in range(3):
            res = run_stepback_triggers(
                camp.id, catalog_dir=tmp_catalog, db=db, require_sidecar=False
            )
            assert res["escalation_level"] == 1
            assert res["escalated"] is False
    finally:
        db.close()


# --------------------------------------------------------------------------------------
# runner completion -> run_stepback_triggers
# --------------------------------------------------------------------------------------


def _campaign_catalog(tmp_catalog: Path):
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = _db(tmp_catalog)
    try:
        return create_campaign(db, name="c", project_slug="testproj", mode="exploration")
    finally:
        db.close()


def _run(tmp_catalog: Path, campaign_id: str | None) -> int:
    return run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        campaign_id=campaign_id,
    )


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_completion_evaluates_triggers_for_campaign_runs(tmp_catalog: Path, monkeypatch):
    camp = _campaign_catalog(tmp_catalog)
    seen: list[dict] = []
    real = campaigns.run_stepback_triggers_nonblocking

    def spy(campaign_id, catalog_dir, **kwargs):
        seen.append({"campaign_id": campaign_id, "catalog_dir": catalog_dir, **kwargs})
        return real(campaign_id, catalog_dir, **kwargs)

    monkeypatch.setattr(campaigns, "run_stepback_triggers_nonblocking", spy)
    assert _run(tmp_catalog, camp.id) == 0
    assert len(seen) == 1
    assert seen[0]["campaign_id"] == camp.id
    assert seen[0]["source"] == "runner_completion"
    assert seen[0]["proposed_tasks"] is None


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_completion_array_task_feeds_scale_up_and_escalates(tmp_catalog: Path, monkeypatch):
    camp = _campaign_catalog(tmp_catalog)
    monkeypatch.setenv("SLURM_ARRAY_TASK_COUNT", "40")
    assert _run(tmp_catalog, camp.id) == 0
    db = _db(tmp_catalog)
    try:
        state = get_escalation_state(camp.id, catalog_dir=tmp_catalog, db=db)
    finally:
        db.close()
    assert state.current_level == 1
    assert "scale_up" in state.active_triggers


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_completion_trigger_failure_never_changes_exit_code(tmp_catalog: Path, monkeypatch):
    camp = _campaign_catalog(tmp_catalog)

    def boom(*_a, **_k):
        raise RuntimeError("trigger engine exploded")

    monkeypatch.setattr("bathos.stepback.engine.run_stepback_triggers", boom)
    assert _run(tmp_catalog, camp.id) == 0
    from bathos.catalog import read_runs

    assert len(read_runs(tmp_catalog)) == 1  # the run was still persisted


def test_runner_completion_without_campaign_does_nothing(tmp_catalog: Path, monkeypatch):
    init_catalog(tmp_catalog)
    calls: list[tuple] = []
    monkeypatch.setattr(
        campaigns, "run_stepback_triggers_nonblocking", lambda *a, **k: calls.append((a, k))
    )
    assert _run(tmp_catalog, None) == 0
    assert calls == []


# --------------------------------------------------------------------------------------
# orphan consolidation: get_execution_advisory / check_conclude_posture /
# evaluate_downstream_outcomes now have production call sites in campaigns.py
# --------------------------------------------------------------------------------------


def _hold(camp_id: str, level: int) -> EscalationRecord:
    return EscalationRecord(
        escalation_id=f"esc_fixture_l{level}",
        campaign_id=camp_id,
        project_slug="proj",
        level=level,
        status="active",
        opened_at="2026-05-10T10:00:00+00:00",
        opened_by_kind="system",
        trigger_reason="fixture",
    )


def test_consolidate_orphans_execution_advisory_gates_add_run(
    tmp_catalog: Path, monkeypatch, capsys
):
    from bathos.stepback.catalog import save_escalation_cool

    ids = _catalog_with_runs(tmp_catalog, ["pass", "pass"])
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        save_escalation_cool(_hold(camp.id, 2), tmp_catalog)

        consulted: list[int] = []
        import bathos.stepback.escalation as escalation

        real = escalation.get_execution_advisory

        def spy(campaign_id, state):
            consulted.append(state.current_level)
            return real(campaign_id, state)

        monkeypatch.setattr(escalation, "get_execution_advisory", spy)

        # Decision D1: an active hold only warns by default...
        monkeypatch.delenv("BTH_STEP_BACK_ENFORCE", raising=False)
        add_run_to_campaign(db, camp.id, ids[0], catalog_dir=tmp_catalog)
        assert consulted and consulted[0] == 2
        assert "Active step-back Step-Back Hold (Level 2)" in capsys.readouterr().err

        # ...and blocks only when enforcement is opted into.
        monkeypatch.setenv("BTH_STEP_BACK_ENFORCE", "1")
        with pytest.raises(CampaignError, match="step-back enforcement enabled"):
            add_run_to_campaign(db, camp.id, ids[1], catalog_dir=tmp_catalog)
    finally:
        db.close()


def test_consolidate_orphans_conclude_uses_check_conclude_posture(
    tmp_catalog: Path, monkeypatch, capsys
):
    from bathos.stepback.catalog import save_escalation_cool

    _catalog_with_runs(tmp_catalog, [])
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="confirmation")
        save_escalation_cool(_hold(camp.id, 2), tmp_catalog)

        import bathos.stepback.escalation as escalation

        postures: list[tuple] = []
        real = escalation.check_conclude_posture

        def spy(campaign, state, force_verdict=False):
            out = real(campaign, state, force_verdict=force_verdict)
            postures.append((campaign["mode"], state.current_level, force_verdict, out))
            return out

        monkeypatch.setattr(escalation, "check_conclude_posture", spy)
        conclude_campaign(db, camp.id, "pass", "done", catalog_dir=tmp_catalog)
    finally:
        db.close()
    assert postures == [("confirmation", 2, False, (True, "confounded", "held"))]
    assert "verdict downgraded to 'confounded'" in capsys.readouterr().out


def test_consolidate_orphans_downstream_outcomes_evaluated_at_conclude(
    tmp_catalog: Path, monkeypatch
):
    ids = _catalog_with_runs(tmp_catalog, ["pass", "pass", "pass", "pass"])
    db = _db(tmp_catalog)
    try:
        camp = create_campaign(db, name="c", project_slug="proj", mode="exploration")
        for rid in ids:
            add_run_to_campaign(db, camp.id, rid, catalog_dir=tmp_catalog)
        # The review was filed after the first run; three runs followed it.
        review = StepBackReview(
            review_id="rev_fixture",
            campaign_id=camp.id,
            project_slug="proj",
            created_at=(BASE + timedelta(hours=0, minutes=30)).isoformat(),
            reviewer_id="independent_reviewer",
            reviewer_kind="agent",
            is_independent=True,
            path_kind="rubric",
            input_snapshot_sha256="0" * 64,
            input_snapshot="{}",
            recommendation="HOLD",
            escalation_level=2,
        )
        save_review_cool(review, tmp_catalog)

        outcomes = evaluate_campaign_stepback_outcomes(db, camp.id, tmp_catalog)
        assert len(outcomes) == 1
        assert outcomes[0]["review_id"] == "rev_fixture"
        assert outcomes[0]["subsequent_runs_count"] == 3
        assert outcomes[0]["excess_spend_avoided"] == 7.0
        assert outcomes[0]["predictive_validity"] is True

        seen: list[str] = []
        real = campaigns.evaluate_campaign_stepback_outcomes

        def spy(db_, campaign_id, catalog_dir):
            seen.append(campaign_id)
            return real(db_, campaign_id, catalog_dir)

        monkeypatch.setattr(campaigns, "evaluate_campaign_stepback_outcomes", spy)
        conclude_campaign(db, camp.id, "pass", "done", catalog_dir=tmp_catalog)
        assert seen == [camp.id]
    finally:
        db.close()


def test_consolidate_orphans_outcome_evaluation_never_raises(tmp_catalog: Path):
    db = _db(_catalog_dir_with_db(tmp_catalog))
    try:
        assert evaluate_campaign_stepback_outcomes(db, "no-such-campaign", tmp_catalog) == []
        assert evaluate_campaign_stepback_outcomes(None, "x", None) == []
    finally:
        db.close()


def _catalog_dir_with_db(tmp_catalog: Path) -> Path:
    _catalog_with_runs(tmp_catalog, [])
    return tmp_catalog
