"""Engine / state unit tests for the step-back remediation (FR-12..FR-14, engine half).

Covers: server-minted dispatch tickets, Path A / hybrid evidence + rationale enforcement,
pivot anchoring, superseded escalations, writable vs log-mode snooze persistence, snooze expiry
in the replayed state, the Level 3 Iron Law, and `workspace_root` reaching the hold-discharge
policy.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bathos.errors import (
    StepBackAgentOverrideRefusedError,
    StepBackInsufficientEvidenceError,
    StepBackInvalidSchemaError,
    StepBackUnauthorizedChairError,
)
from bathos.stepback.catalog import (
    get_dispatch_ticket,
    get_escalation_state,
    get_review,
    list_escalations,
    save_escalation_cool,
)
from bathos.stepback.engine import (
    dispatch_stepback_run,
    escalate_stepback,
    get_stepback_status,
    list_stepback,
    record_stepback_review,
    resolve_stepback,
    run_stepback_triggers,
    select_reviewer_mode,
    snooze_stepback_trigger,
)
from bathos.stepback.escalation import AGENT_ENV_VARS
from bathos.stepback.schema import EscalationRecord

from ._helpers import campaign_with_runs, open_db

DIMS = (
    "question_validity",
    "empirical_progress",
    "theoretical_grounding",
    "resource_efficiency",
    "risk_confound_surface",
)
GOOD = {d: 4 for d in DIMS}  # composite 4.0 -> PIVOT (level 1)
RATIONALES = {d: f"{d}: justified from the recorded runs" for d in DIMS}


@pytest.fixture(autouse=True)
def _human_environment(monkeypatch):
    for var in AGENT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def camp(tmp_catalog: Path):
    campaign_id, run_ids = campaign_with_runs(tmp_catalog, ["pass", "pass", "pass"])
    return {"id": campaign_id, "runs": run_ids, "cat": tmp_catalog}


def _cites(run_ids: list[str]) -> list[str]:
    return [f"run:{rid}" for rid in run_ids[:2]]


def _record(camp, **kw):
    kw.setdefault("reviewer_id", "independent_reviewer")
    return record_stepback_review(camp["id"], catalog_dir=camp["cat"], **kw)


# --------------------------------------------------------------------------------------
# FR-14: Path A / hybrid anti-gaming
# --------------------------------------------------------------------------------------


def test_path_a_citations_and_rationales_required_when_campaign_has_runs(camp):
    with pytest.raises(StepBackInsufficientEvidenceError, match="rationale"):
        _record(camp, scores=GOOD, evidence=_cites(camp["runs"]))
    with pytest.raises(StepBackInsufficientEvidenceError, match="rationale"):
        _record(
            camp,
            scores=GOOD,
            evidence=_cites(camp["runs"]),
            rationales={**RATIONALES, "resource_efficiency": "   "},
        )
    with pytest.raises(StepBackInsufficientEvidenceError, match="at least 2 valid"):
        _record(camp, scores=GOOD, rationales=RATIONALES, evidence=_cites(camp["runs"])[:1])
    # Repeating one citation is still one citation.
    with pytest.raises(StepBackInsufficientEvidenceError):
        _record(camp, scores=GOOD, rationales=RATIONALES, evidence=[f"run:{camp['runs'][0]}"] * 2)
    assert list_stepback(camp["id"], catalog_dir=camp["cat"])["reviews"] == []

    res = _record(camp, scores=GOOD, rationales=RATIONALES, evidence=_cites(camp["runs"]))
    review = get_review(res["review_id"], catalog_dir=camp["cat"])
    assert review.metadata["rubric_rationales"] == RATIONALES
    details = {d["dimension_id"]: d for d in review.metadata["rubric_dimension_scores"]}
    assert details["empirical_progress"]["rationale"] == RATIONALES["empirical_progress"]
    assert details["empirical_progress"]["score"] == 4


def test_path_a_rationales_must_name_scored_dimensions(camp):
    with pytest.raises(StepBackInvalidSchemaError, match="not scored"):
        _record(
            camp,
            scores=GOOD,
            rationales={**RATIONALES, "vibes": "feels fine"},
            evidence=_cites(camp["runs"]),
        )


def test_path_a_strict_evidence_override_is_for_zero_run_fixtures(camp, tmp_path_factory):
    # A campaign with runs: the internal override relaxes the floor (synthetic fixtures only).
    res = _record(camp, scores=GOOD, strict_evidence=False)
    assert res["ok"] is True
    # A zero-run campaign has nothing to cite, so no floor applies even when strict.
    empty_cat = tmp_path_factory.mktemp("empty") / "cat"
    empty_cat.mkdir()
    cid, _ = campaign_with_runs(empty_cat, [])
    out = record_stepback_review(
        cid, scores=GOOD, reviewer_id="independent_reviewer", catalog_dir=empty_cat
    )
    assert out["ok"] is True


def test_hybrid_empty_analysis_cannot_dodge_the_citation_floor(camp):
    with pytest.raises(StepBackInsufficientEvidenceError):
        _record(camp, path_kind="hybrid", scores=GOOD)
    with pytest.raises(StepBackInsufficientEvidenceError):
        _record(camp, path_kind="hybrid", scores=GOOD, evidence=_cites(camp["runs"])[:1])
    res = _record(camp, path_kind="hybrid", scores=GOOD, evidence=_cites(camp["runs"]))
    assert res["ok"] is True


def test_rationales_rejected_on_path_b(camp):
    with pytest.raises(StepBackInvalidSchemaError, match="Path B"):
        _record(
            camp,
            path_kind="open_analysis",
            mode="pre_mortem",
            recommendation="CONTINUE",
            narrative={
                "failure_narrative": "x",
                "overlooked_red_flags": "x",
                "present_day_symptoms": "x",
                "preventative_mitigations": "x",
            },
            evidence=_cites(camp["runs"]),
            rationales={"question_validity": "n/a"},
        )


# --------------------------------------------------------------------------------------
# FR-14: server-minted dispatch tickets
# --------------------------------------------------------------------------------------


def test_server_dispatched_at_bound_from_ticket_not_client(camp):
    before = datetime.now(UTC)
    disp = dispatch_stepback_run(camp["id"], catalog_dir=camp["cat"], reviewer_id="independent_reviewer")
    after = datetime.now(UTC)
    # Existing callers still read these keys.
    assert disp["ok"] is True
    assert "fired" in disp and "active_triggers" in disp
    assert disp["dispatch_ticket_id"].startswith("disp_")
    assert before <= datetime.fromisoformat(disp["dispatched_at"]) <= after
    assert disp["reviewer_mode"] == "rubric"
    assert disp["reviewer_id"] == "independent_reviewer"
    assert get_dispatch_ticket(disp["dispatch_ticket_id"], camp["cat"]).status == "open"

    res = _record(
        camp,
        scores=GOOD,
        rationales=RATIONALES,
        evidence=_cites(camp["runs"]),
        dispatch_ticket_id=disp["dispatch_ticket_id"],
        dispatched_at="2000-01-01T00:00:00+00:00",  # a back-dated client claim
    )
    review = get_review(res["review_id"], catalog_dir=camp["cat"])
    assert review.dispatched_at == disp["dispatched_at"]
    assert review.metadata["dispatch_ticket_id"] == disp["dispatch_ticket_id"]
    assert review.metadata["client_dispatched_at_ignored"] == "2000-01-01T00:00:00+00:00"
    ticket = get_dispatch_ticket(disp["dispatch_ticket_id"], camp["cat"])
    assert ticket.status == "consumed" and ticket.consumed_by_review_id == res["review_id"]


def test_server_dispatched_at_unticketed_review_has_no_dispatch_time(camp):
    res = _record(
        camp,
        scores=GOOD,
        rationales=RATIONALES,
        evidence=_cites(camp["runs"]),
        dispatched_at="2000-01-01T00:00:00+00:00",
    )
    assert get_review(res["review_id"], catalog_dir=camp["cat"]).dispatched_at is None


def test_server_dispatched_at_ticket_is_single_use_and_campaign_bound(camp, tmp_path_factory):
    disp = dispatch_stepback_run(camp["id"], catalog_dir=camp["cat"])
    kw = {"scores": GOOD, "rationales": RATIONALES, "evidence": _cites(camp["runs"])}
    _record(camp, dispatch_ticket_id=disp["dispatch_ticket_id"], **kw)
    with pytest.raises(StepBackInvalidSchemaError, match="already used"):
        _record(camp, dispatch_ticket_id=disp["dispatch_ticket_id"], **kw)
    with pytest.raises(StepBackInvalidSchemaError, match="Unknown dispatch ticket"):
        _record(camp, dispatch_ticket_id="disp_does_not_exist", **kw)

    other_cat = tmp_path_factory.mktemp("other") / "cat"
    other_cat.mkdir()
    other_id, _ = campaign_with_runs(other_cat, ["pass", "pass"])
    foreign = dispatch_stepback_run(other_id, catalog_dir=other_cat)
    # Same ticket file copied next to this campaign's catalog: still refused (wrong campaign).
    import shutil

    shutil.copytree(other_cat / "stepback" / "dispatches", camp["cat"] / "stepback" / "dispatches", dirs_exist_ok=True)
    with pytest.raises(StepBackInvalidSchemaError, match="minted for campaign"):
        _record(camp, dispatch_ticket_id=foreign["dispatch_ticket_id"], **kw)


def test_server_dispatched_at_reviewer_attribution_comes_from_ticket(camp):
    disp = dispatch_stepback_run(camp["id"], catalog_dir=camp["cat"], reviewer_id="independent_reviewer")
    kw = {"scores": GOOD, "rationales": RATIONALES, "evidence": _cites(camp["runs"])}
    with pytest.raises(StepBackInvalidSchemaError, match="minted for reviewer"):
        record_stepback_review(
            camp["id"],
            catalog_dir=camp["cat"],
            reviewer_id="someone_else",
            dispatch_ticket_id=disp["dispatch_ticket_id"],
            **kw,
        )
    res = record_stepback_review(
        camp["id"],
        catalog_dir=camp["cat"],
        dispatch_ticket_id=disp["dispatch_ticket_id"],
        **kw,
    )
    assert get_review(res["review_id"], catalog_dir=camp["cat"]).reviewer_id == "independent_reviewer"


def test_dispatch_dry_run_mints_nothing_and_modes_are_selected(camp):
    disp = dispatch_stepback_run(camp["id"], catalog_dir=camp["cat"], dry_run=True)
    assert disp["dispatch_ticket_id"] is None and disp["dispatched_at"] is None
    assert not (camp["cat"] / "stepback" / "dispatches").exists()
    assert disp["blind"]["primary_records_only"] is True
    assert set(disp["blind"]["citable_run_ids"]) == set(camp["runs"])

    assert select_reviewer_mode("auto", [], 0) == ("rubric", "rubric")
    assert select_reviewer_mode("auto", ["near_bound"], 1) == ("steelman", "open_analysis")
    assert select_reviewer_mode("auto", ["near_bound", "scale_up"], 1) == ("hybrid", "hybrid")
    assert select_reviewer_mode("auto", [], 2) == ("hybrid", "hybrid")
    assert select_reviewer_mode("pre_mortem", [], 0) == ("pre_mortem", "open_analysis")
    assert select_reviewer_mode("Hybrid", [], 0) == ("hybrid", "hybrid")
    with pytest.raises(StepBackInvalidSchemaError):
        select_reviewer_mode("vibes", [], 0)


def test_dispatch_json_format_adds_canonical_json(camp):
    import json

    disp = dispatch_stepback_run(camp["id"], catalog_dir=camp["cat"], json_format=True, dry_run=True)
    assert json.loads(disp["json"])["campaign_id"] == camp["id"]


# --------------------------------------------------------------------------------------
# FR-13: pivot anchor, superseded escalations
# --------------------------------------------------------------------------------------


def test_pivot_anchor_set_to_latest_member_run_on_pivot_review(camp):
    res = _record(camp, scores=GOOD, rationales=RATIONALES, evidence=_cites(camp["runs"]))
    assert res["recommendation"] == "PIVOT"
    assert res["pivot_anchor_run_id"] == camp["runs"][-1]
    state = get_escalation_state(camp["id"], catalog_dir=camp["cat"])
    assert state.pivot_anchor_run_id == camp["runs"][-1]
    assert state.review_epoch == 1
    assert get_review(res["review_id"], catalog_dir=camp["cat"]).metadata["pivot_anchor_run_id"] == camp["runs"][-1]


def test_pivot_anchor_reanchors_a_pivot_review_at_an_unchanged_level(camp):
    escalate_stepback(camp["id"], 1, "already warned", catalog_dir=camp["cat"])
    res = _record(camp, scores=GOOD, rationales=RATIONALES, evidence=_cites(camp["runs"]))
    assert res["pivot_anchor_run_id"] == camp["runs"][-1]
    assert get_escalation_state(camp["id"], catalog_dir=camp["cat"]).pivot_anchor_run_id == camp["runs"][-1]


def test_pivot_anchor_not_set_for_non_pivot_reviews(camp):
    good = {d: 5 for d in DIMS}
    res = _record(camp, scores=good, rationales=RATIONALES, evidence=_cites(camp["runs"]))
    assert res["recommendation"] == "CONTINUE"
    assert res["pivot_anchor_run_id"] is None
    assert get_escalation_state(camp["id"], catalog_dir=camp["cat"]).pivot_anchor_run_id is None


def test_pivot_anchor_via_resolve_pivot_flag(camp):
    escalate_stepback(camp["id"], 1, "warn", catalog_dir=camp["cat"])
    res = resolve_stepback(camp["id"], deescalate_to=0, note="pivoting", pivot=True, catalog_dir=camp["cat"])
    assert res["pivot_anchor_run_id"] == camp["runs"][-1]
    state = get_escalation_state(camp["id"], catalog_dir=camp["cat"])
    assert state.current_level == 0
    assert state.pivot_anchor_run_id == camp["runs"][-1]
    # Without the flag no anchor is written.
    escalate_stepback(camp["id"], 1, "warn again", catalog_dir=camp["cat"])
    plain = resolve_stepback(camp["id"], deescalate_to=0, note="fine", catalog_dir=camp["cat"])
    assert plain["pivot_anchor_run_id"] is None


def test_superseded_escalation_status_written_on_transition(camp):
    first = escalate_stepback(camp["id"], 1, "warn", catalog_dir=camp["cat"])
    second = escalate_stepback(camp["id"], 2, "hold", catalog_dir=camp["cat"])
    by_id = {e.escalation_id: e for e in list_escalations(camp["id"], camp["cat"])}
    assert by_id[first["escalation_id"]].status == "superseded"
    assert by_id[first["escalation_id"]].metadata["superseded_by"] == second["escalation_id"]
    assert by_id[second["escalation_id"]].status == "active"
    state = get_escalation_state(camp["id"], catalog_dir=camp["cat"])
    assert (state.current_level, state.active_escalation_id) == (2, second["escalation_id"])
    assert [e["escalation_id"] for e in list_stepback(camp["id"], status="superseded", catalog_dir=camp["cat"])["escalations"]] == [first["escalation_id"]]
    assert list_stepback(camp["id"], status="active", catalog_dir=camp["cat"])["active_escalation_count"] == 1


# --------------------------------------------------------------------------------------
# FR-13: Level 3 Iron Law stays refused for agents
# --------------------------------------------------------------------------------------


def test_l3_agent_refused_by_strict_flag_and_environment(camp, monkeypatch):
    esc = escalate_stepback(camp["id"], 3, "catastrophic confound", catalog_dir=camp["cat"])
    with pytest.raises(StepBackAgentOverrideRefusedError):
        resolve_stepback(camp["id"], deescalate_to=0, strict_agent_refusal=True, catalog_dir=camp["cat"])
    with pytest.raises(StepBackAgentOverrideRefusedError):
        resolve_stepback(
            escalation_id=esc["escalation_id"],
            deescalate_to=0,
            as_human_chair=True,
            chair_token="forged",
            strict_agent_refusal=True,
            pivot=True,
            catalog_dir=camp["cat"],
        )
    monkeypatch.setenv("BTH_AGENT_MODE", "1")
    with pytest.raises(StepBackAgentOverrideRefusedError):
        resolve_stepback(camp["id"], deescalate_to=0, as_human_chair=True, catalog_dir=camp["cat"])
    assert get_escalation_state(camp["id"], catalog_dir=camp["cat"]).current_level == 3


# --------------------------------------------------------------------------------------
# FR-13: snooze persistence and expiry
# --------------------------------------------------------------------------------------


def _warm_snoozed_rows(cat: Path, campaign_id: str) -> int:
    con = open_db(cat)
    try:
        return con.execute(
            "SELECT count(*) FROM stepback_escalations WHERE campaign_id = ? AND status = 'snoozed'",
            [campaign_id],
        ).fetchone()[0]
    finally:
        con.close()


def test_writable_snooze_lands_in_warm_table_outside_log_mode(camp):
    res = snooze_stepback_trigger(
        camp["id"], "near_bound", rationale="known plateau", catalog_dir=camp["cat"]
    )
    assert res["status"] == "snoozed"
    assert _warm_snoozed_rows(camp["cat"], camp["id"]) == 1
    # Cool tier stays authoritative and in step.
    assert [e.status for e in list_escalations(camp["id"], camp["cat"])] == ["snoozed"]


def test_writable_snooze_log_mode_writes_cool_only(camp, monkeypatch):
    import bathos.stepback.engine as engine

    monkeypatch.setattr(engine, "is_log_mode", lambda _cat: True)
    opened: list[dict] = []
    real = engine.connect_catalog_db
    monkeypatch.setattr(
        engine,
        "connect_catalog_db",
        lambda cat, **kw: (opened.append(kw), real(cat, **kw))[1],
    )
    snooze_stepback_trigger(camp["id"], "near_bound", rationale="log mode", catalog_dir=camp["cat"])
    assert [e.status for e in list_escalations(camp["id"], camp["cat"])] == ["snoozed"]
    assert _warm_snoozed_rows(camp["cat"], camp["id"]) == 0  # nothing wrote the read-only index
    assert all(kw.get("read_only", True) for kw in opened)


def test_writable_snooze_failed_warm_write_is_logged_not_hidden(camp, monkeypatch, caplog):
    import bathos.stepback.engine as engine

    def refuse(*_a, **_k):
        raise RuntimeError("database is read-only")

    monkeypatch.setattr(engine, "ingest_stepback_fragments", refuse)
    with caplog.at_level("WARNING"):
        res = snooze_stepback_trigger(camp["id"], "near_bound", rationale="x", catalog_dir=camp["cat"])
    assert res["ok"] is True
    assert "warm table write failed" in caplog.text


def _active_l1_with_trigger(camp, trigger: str) -> None:
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_active_l1",
            campaign_id=camp["id"],
            project_slug="proj",
            level=1,
            status="active",
            opened_at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
            opened_by_kind="system",
            trigger_name=trigger,
            trigger_reason="fixture",
        ),
        camp["cat"],
    )


def _snooze_record(camp, trigger: str, **meta) -> None:
    save_escalation_cool(
        EscalationRecord(
            escalation_id=f"esc_snooze_{len(meta)}",
            campaign_id=camp["id"],
            project_slug="proj",
            level=0,
            status="snoozed",
            opened_at=datetime.now(UTC).isoformat(),
            opened_by_kind="reviewer",
            trigger_name=trigger,
            trigger_reason="snoozed",
            metadata={"snooze_trigger_name": trigger, **meta},
        ),
        camp["cat"],
    )


def test_snooze_expiry_honoured_by_escalation_state_epoch(camp):
    _active_l1_with_trigger(camp, "near_bound")
    future = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    _snooze_record(camp, "near_bound", snooze_until_epoch=future)
    live = get_escalation_state(camp["id"], catalog_dir=camp["cat"])
    assert live.current_level == 1 and "near_bound" not in live.active_triggers

    # Same snooze, but its epoch is in the past: the trigger is visible again.
    for p in (camp["cat"] / "stepback" / "escalations").glob("*esc_snooze_*"):
        p.unlink()
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    _snooze_record(camp, "near_bound", snooze_until_epoch=past)
    expired = get_escalation_state(camp["id"], catalog_dir=camp["cat"])
    assert "near_bound" in expired.active_triggers


def test_snooze_expiry_honoured_by_escalation_state_run_window(camp):
    _active_l1_with_trigger(camp, "near_bound")
    n = len(camp["runs"])
    db = open_db(camp["cat"])  # run membership lives in the warm campaign_runs table

    def triggers() -> list[str]:
        return get_escalation_state(camp["id"], catalog_dir=camp["cat"], db=db).active_triggers

    try:
        _snooze_record(camp, "near_bound", snooze_until_runs=n + 3)
        assert "near_bound" not in triggers()
        for p in (camp["cat"] / "stepback" / "escalations").glob("*esc_snooze_*"):
            p.unlink()
        _snooze_record(camp, "near_bound", snooze_until_runs=n - 1)  # more runs than allowed
        assert "near_bound" in triggers()
    finally:
        db.close()


# --------------------------------------------------------------------------------------
# FR-13: workspace_root reaches the hold-discharge policy / status / list
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("policy", "expect_discharge"), [("agentic", True), ("human_only", False)])
def test_workspace_root_parity_hold_discharge_policy(camp, tmp_path, policy, expect_discharge):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".bth.toml").write_text(f'[stepback]\nagent_hold_discharge = "{policy}"\n')
    escalate_stepback(camp["id"], 2, "hold", catalog_dir=camp["cat"])
    good = {d: 5 for d in DIMS}
    kw = {
        "scores": good,
        "rationales": RATIONALES,
        "evidence": _cites(camp["runs"]),
        "force_agent": True,
        "workspace_root": ws,
        "catalog_dir": camp["cat"],
    }
    if expect_discharge:
        res = record_stepback_review(camp["id"], reviewer_id="independent_reviewer", **kw)
        assert res["escalation_level"] == 0
        assert get_escalation_state(camp["id"], catalog_dir=camp["cat"]).current_level == 0
    else:
        with pytest.raises(StepBackUnauthorizedChairError):
            record_stepback_review(camp["id"], reviewer_id="independent_reviewer", **kw)
        assert get_escalation_state(camp["id"], catalog_dir=camp["cat"]).current_level == 2


def test_workspace_root_parity_status_and_trigger_accept_both_roots(camp, tmp_path):
    ws = tmp_path / "ws2"
    ws.mkdir()
    status = get_stepback_status(camp["id"], catalog_dir=camp["cat"], workspace_root=ws)
    assert status["ok"] is True
    res = run_stepback_triggers(
        camp["id"], catalog_dir=camp["cat"], workspace_root=ws, dry_run=True, require_sidecar=False
    )
    assert res["ok"] is True and res["dry_run"] is True and res["advisory"] is None


def test_list_stepback_normalizes_string_workspace_root(camp, tmp_path):
    ws = tmp_path / "ws_str"
    ws.mkdir()
    _record(camp, scores=GOOD, rationales=RATIONALES, evidence=_cites(camp["runs"]))

    res_str = list_stepback(camp["id"], catalog_dir=camp["cat"], workspace_root=str(ws))
    assert res_str["ok"] is True
    assert res_str["review_count"] == 1

    res_blank = list_stepback(camp["id"], catalog_dir=camp["cat"], workspace_root="   ")
    assert res_blank["ok"] is True
    assert res_blank["review_count"] == 1


def test_trigger_escalation_requires_new_run_for_hold(camp):
    """A Level 1 warning does not become a hold just because it is evaluated again."""
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_l1_seen",
            campaign_id=camp["id"],
            project_slug="proj",
            level=1,
            status="active",
            opened_at=datetime.now(UTC).isoformat(),
            opened_by_kind="system",
            trigger_reason="fixture",
            metadata={"latest_run_id": camp["runs"][-1], "active_triggers": ["scale_up"]},
        ),
        camp["cat"],
    )
    res = run_stepback_triggers(
        camp["id"], catalog_dir=camp["cat"], proposed_tasks=[1] * 40, require_sidecar=False
    )
    # scale_up is the only trigger and no new run arrived: stays at Level 1.
    assert res["active_triggers"] == ["scale_up"]
    assert res["escalation_level"] == 1 and res["escalated"] is False
