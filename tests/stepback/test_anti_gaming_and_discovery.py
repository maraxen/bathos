"""Anti-gaming enforcement and symptom-indexed discovery for step-back (FR-14, Bathos half).

Layout, as in ``test_parity_and_state.py``:

* ``*_real`` tests mock nothing. They drive the MCP tools / CLI against a real catalog and read
  the stored records back. The ``path_a_citations`` and ``server_dispatched_at`` ones depend on the
  ``bathos-core`` engine (citation floor, rationales, dispatch tickets) and are written to pass
  unmodified once it is merged.
* The ``signal16_rot``, ``signal17_cool``, ``signal18_unminted`` and ``session_start_cap`` tests
  exercise this slice's own code (``sprint_audit.py``, ``session_start.py``, the hook) and need no
  engine changes; they build their fixtures from the catalog's own record writers.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

import bathos.mcp as bmcp
from bathos.cli_cyclopts import app
from bathos.hooks import session_start_hook
from bathos.session_start import generate_session_start_cache
from bathos.sprint_audit import (
    signal_stepback_ignored_escalations,
    signal_stepback_low_evidence_rate,
    signal_stepback_turnaround_anomalies,
)
from bathos.stepback.catalog import (
    get_review,
    save_escalation_cool,
    save_review_cool,
)
from bathos.stepback.schema import EscalationRecord, StepBackReview
from tests._cyclopts_runner import CyclopticRunner
from tests.stepback._surfaces_env import (
    SurfaceEnv,
    build_surface_env,
    rubric_rationales,
    rubric_scores,
)

runner = CyclopticRunner()

PATH_B_NARRATIVE = {
    "failure_narrative": "Thermal fluctuations cause thermostat drift.",
    "overlooked_red_flags": "Initial standard deviation was near threshold.",
    "present_day_symptoms": "Marginal outcomes on step 50.",
    "preventative_mitigations": "Switch to Langevin dynamics with gamma=1.0.",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SurfaceEnv:
    return build_surface_env(tmp_path, monkeypatch)


def _two_runs(env: SurfaceEnv) -> list[str]:
    return [f"run:{env.run_ids[0]}", f"run:{env.run_ids[1]}"]


async def _record_a(env: SurfaceEnv, **over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "campaign_id": env.campaign_id,
        "scores": rubric_scores(4),
        "rationales": rubric_rationales(),
        "evidence": _two_runs(env),
        "reviewer_id": "independent_reviewer",
        "workspace_root": env.ws,
        "catalog_dir": env.cat,
    }
    kwargs.update(over)
    return await bmcp.stepback_record(**kwargs)


# ---------------------------------------------------------------------------
# Path A / B / hybrid evidence floor and per-dimension rationales (REAL-ENGINE)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_path_a_citations_accepts_two_resolvable_citations_with_rationales_real(env: SurfaceEnv) -> None:
    res = await _record_a(env)
    assert res["ok"] is True, res
    shown = await bmcp.stepback_show(
        campaign_id=env.campaign_id, review_id=res["review_id"], workspace_root=env.ws, catalog_dir=env.cat
    )
    blob = json.dumps(shown, default=str)
    for text in rubric_rationales().values():
        assert text in blob, "per-dimension rationales must be stored with the review"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "evidence",
    [
        [],
        ["run:run_srf_1"],
        ["run:run_srf_1", "run:run_srf_1"],  # one citation repeated is still one citation
        ["run:run_srf_1", "run:not_a_member_run"],
        ["run:not_a_member", "run:also_not_a_member"],
        ["notes: it looked fine", "gut feeling"],
    ],
    ids=["none", "one", "duplicated", "one-unresolvable", "both-unresolvable", "free-text"],
)
async def test_path_a_citations_refuses_insufficient_evidence_real(env: SurfaceEnv, evidence: list[str]) -> None:
    res = await _record_a(env, evidence=evidence)
    assert res["ok"] is False
    assert res["error_code"] in {"stepback_insufficient_evidence", "stepback_citation_invalid"}


@pytest.mark.anyio
async def test_path_a_citations_requires_rationale_for_every_dimension_real(env: SurfaceEnv) -> None:
    res = await _record_a(env, rationales=None)
    assert res["ok"] is False
    assert "rationale" in res["error"].lower()

    partial = rubric_rationales()
    partial["empirical_progress"] = "   "
    res = await _record_a(env, rationales=partial)
    assert res["ok"] is False
    assert "empirical_progress" in res["error"]

    unknown = {**rubric_rationales(), "vibes": "felt right"}
    res = await _record_a(env, rationales=unknown)
    assert res["ok"] is False


@pytest.mark.anyio
async def test_path_a_citations_floor_applies_to_open_analysis_and_hybrid_real(env: SurfaceEnv) -> None:
    one = [f"run:{env.run_ids[0]}"]
    res = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        path_kind="open_analysis",
        mode="pre_mortem",
        narrative=PATH_B_NARRATIVE,
        evidence=one,
        recommendation="HOLD",
        reviewer_id="independent_advisor",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is False
    assert res["error_code"] == "stepback_insufficient_evidence"

    res = await _record_a(env, path_kind="hybrid", evidence=one)
    assert res["ok"] is False

    res = await _record_a(env, path_kind="hybrid", evidence=[])
    assert res["ok"] is False, "hybrid with no citations at all must not slip through"

    res = await _record_a(env, path_kind="hybrid", evidence=_two_runs(env))
    assert res["ok"] is True, res


@pytest.mark.anyio
async def test_path_a_citations_zero_run_campaign_has_nothing_to_cite_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor binds when a campaign has >= 1 member run; an empty campaign has nothing to cite."""
    empty = build_surface_env(tmp_path, monkeypatch, n_runs=0)
    res = await bmcp.stepback_record(
        campaign_id=empty.campaign_id,
        scores=rubric_scores(4),
        reviewer_id="independent_reviewer",
        workspace_root=empty.ws,
        catalog_dir=empty.cat,
    )
    assert res["ok"] is True, res


@pytest.mark.anyio
async def test_path_a_citations_strict_evidence_cannot_be_disabled_over_mcp_real(env: SurfaceEnv) -> None:
    """``strict_evidence`` is engine-internal: the MCP tool refuses it and the floor stays on."""
    res = await bmcp.stepback_record(  # type: ignore[call-arg]
        campaign_id=env.campaign_id,
        scores=rubric_scores(4),
        evidence=[],
        reviewer_id="independent_reviewer",
        strict_evidence=False,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is False
    assert get_review("rev_", catalog_dir=env.catalog_dir) is None


def test_path_a_citations_cli_real(env: SurfaceEnv) -> None:
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws, "--reviewer-id", "independent_reviewer"]
    base = ["stepback", "record", env.campaign_id, "--scores", json.dumps(rubric_scores(4)), "--json-output"]

    no_rationales = runner.invoke(app, [*base, "--evidence", ",".join(_two_runs(env)), *scope])
    assert no_rationales.exit_code == 1
    assert "rationale" in no_rationales.output.lower()

    one_citation = runner.invoke(
        app, [*base, "--rationales", json.dumps(rubric_rationales()), "--evidence", _two_runs(env)[0], *scope]
    )
    assert one_citation.exit_code == 1

    ok = runner.invoke(
        app,
        [*base, "--rationales", json.dumps(rubric_rationales()), "--evidence", ",".join(_two_runs(env)), *scope],
    )
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.stdout)["review_id"].startswith("rev_")


# ---------------------------------------------------------------------------
# Server-minted dispatch tickets bind dispatched_at and reviewer attribution (REAL-ENGINE)
# ---------------------------------------------------------------------------

FORGED = "2000-01-01T00:00:00+00:00"


def _tickets(env: SurfaceEnv) -> list[Any]:
    # Imported lazily: dispatch tickets only exist on engines that implement FR-14 dispatch.
    from bathos.stepback.catalog import list_dispatch_tickets

    return list_dispatch_tickets(campaign_id=env.campaign_id, catalog_dir=env.catalog_dir)


def _utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


@pytest.mark.anyio
async def test_server_dispatched_at_run_mints_ticket_real(env: SurfaceEnv) -> None:
    before = datetime.now(UTC) - timedelta(seconds=60)
    res = await bmcp.stepback_run(
        campaign_id=env.campaign_id, reviewer_id="independent_reviewer", workspace_root=env.ws, catalog_dir=env.cat
    )
    assert res["ok"] is True, res
    # The trigger result is preserved for existing callers ...
    assert "fired" in res
    assert isinstance(res["active_triggers"], list)
    # ... and the ticket is minted by the server clock.
    assert res["dispatch_ticket_id"]
    assert before <= _utc(res["dispatched_at"]) <= datetime.now(UTC) + timedelta(seconds=60)
    assert res["reviewer_mode"]
    assert [t.ticket_id for t in _tickets(env)] == [res["dispatch_ticket_id"]]


@pytest.mark.anyio
async def test_server_dispatched_at_dry_run_mints_nothing_real(env: SurfaceEnv) -> None:
    res = await bmcp.stepback_run(
        campaign_id=env.campaign_id, dry_run=True, workspace_root=env.ws, catalog_dir=env.cat
    )
    assert res["ok"] is True
    assert res["dispatch_ticket_id"] is None
    assert _tickets(env) == []


@pytest.mark.anyio
async def test_server_dispatched_at_binds_review_to_ticket_not_to_client_claim_real(env: SurfaceEnv) -> None:
    run = await bmcp.stepback_run(
        campaign_id=env.campaign_id, reviewer_id="independent_reviewer", workspace_root=env.ws, catalog_dir=env.cat
    )
    res = await _record_a(env, dispatch_ticket_id=run["dispatch_ticket_id"], dispatched_at=FORGED)
    assert res["ok"] is True, res
    review = get_review(res["review_id"], catalog_dir=env.catalog_dir)
    assert review is not None
    assert review.dispatched_at is not None
    assert _utc(review.dispatched_at) == _utc(run["dispatched_at"])
    assert _utc(review.dispatched_at) != _utc(FORGED)
    assert review.reviewer_id == "independent_reviewer"


@pytest.mark.anyio
async def test_server_dispatched_at_unticketed_review_has_no_dispatch_time_real(env: SurfaceEnv) -> None:
    res = await _record_a(env, dispatched_at=FORGED)
    assert res["ok"] is True, res
    review = get_review(res["review_id"], catalog_dir=env.catalog_dir)
    assert review is not None
    assert review.dispatched_at is None, "a client-asserted dispatched_at must not be trusted"


@pytest.mark.anyio
async def test_server_dispatched_at_ticket_is_single_use_and_attributed_real(env: SurfaceEnv) -> None:
    run = await bmcp.stepback_run(
        campaign_id=env.campaign_id, reviewer_id="rev_a", workspace_root=env.ws, catalog_dir=env.cat
    )
    ticket = run["dispatch_ticket_id"]

    wrong_reviewer = await _record_a(env, dispatch_ticket_id=ticket, reviewer_id="rev_b")
    assert wrong_reviewer["ok"] is False, "a ticket minted for rev_a cannot be used to attribute a review to rev_b"

    forged_ticket = await _record_a(env, dispatch_ticket_id="disp_does_not_exist", reviewer_id="rev_a")
    assert forged_ticket["ok"] is False

    first = await _record_a(env, dispatch_ticket_id=ticket, reviewer_id=None)
    assert first["ok"] is True, first
    assert get_review(first["review_id"], catalog_dir=env.catalog_dir).reviewer_id == "rev_a"

    replay = await _record_a(env, dispatch_ticket_id=ticket, reviewer_id="rev_a")
    assert replay["ok"] is False, "a spent ticket cannot back a second review"


def test_server_dispatched_at_cli_run_mints_ticket_real(env: SurfaceEnv) -> None:
    res = runner.invoke(
        app,
        ["stepback", "run", env.campaign_id, "--catalog-dir", env.cat, "--workspace-root", env.ws, "--json-output"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["dispatch_ticket_id"]
    assert payload["dispatched_at"]
    assert "fired" in payload


@pytest.mark.anyio
async def test_server_dispatched_at_signal18_flags_unticketed_agent_review_real(env: SurfaceEnv) -> None:
    res = await _record_a(env)
    assert res["ok"] is True, res
    sig = signal_stepback_turnaround_anomalies("testproj", env.catalog_dir / "bathos.db", catalog_dir=env.catalog_dir)
    assert sig.level == "WARNING"
    assert "dispatched_at" in sig.message


# ---------------------------------------------------------------------------
# Signal 18: unminted tickets are flagged, not skipped (own code; no engine needed)
# ---------------------------------------------------------------------------


def _review(review_id: str, campaign_id: str, **over: Any) -> StepBackReview:
    base: dict[str, Any] = {
        "review_id": review_id,
        "campaign_id": campaign_id,
        "project_slug": "testproj",
        "created_at": "2026-10-27T12:30:00Z",
        "reviewer_id": f"rev_{review_id}",
        "reviewer_kind": "agent",
        "is_independent": True,
        "path_kind": "rubric",
        "input_snapshot_sha256": "sha",
        "input_snapshot": "{}",
        "recommendation": "CONTINUE",
        "escalation_level": 0,
    }
    base.update(over)
    return StepBackReview(**base)


def test_server_dispatched_at_signal18_unminted_flagged_not_skipped(tmp_path: Path) -> None:
    cat = tmp_path / "catalog"
    cat.mkdir()
    db = cat / "bathos.db"

    save_review_cool(_review("slow_ok", "c1", dispatched_at="2026-10-27T12:00:00Z"), cat)
    assert signal_stepback_turnaround_anomalies("testproj", db, catalog_dir=cat).level == "OK"

    save_review_cool(_review("unminted", "c1", dispatched_at=None), cat)
    sig = signal_stepback_turnaround_anomalies("testproj", db, catalog_dir=cat)
    assert sig.level == "WARNING"
    assert sig.value == 1.0
    assert "no server-minted dispatched_at" in sig.message

    # Human reviews never carry tickets and are not charged.
    cat2 = tmp_path / "catalog2"
    cat2.mkdir()
    save_review_cool(_review("human", "c1", reviewer_kind="human", dispatched_at=None), cat2)
    assert signal_stepback_turnaround_anomalies("testproj", cat2 / "bathos.db", catalog_dir=cat2).level == "OK"


# ---------------------------------------------------------------------------
# Signal 16: live citation resolution / rot (own code; real catalog, no mocks)
# ---------------------------------------------------------------------------


def _save_cited_reviews(env: SurfaceEnv, cited: list[list[str]]) -> None:
    for i, ev in enumerate(cited):
        save_review_cool(
            _review(f"cited_{i}", env.campaign_id, reviewer_kind="human", cited_evidence=ev, created_at=f"2026-10-27T10:0{i}:00Z"),
            env.catalog_dir,
        )


def _db(env: SurfaceEnv) -> Path:
    return env.catalog_dir / "bathos.db"


def test_signal16_rot_resolving_citations_are_ok(env: SurfaceEnv) -> None:
    good = ["run:run_srf_1", "run:run_srf_2"]
    _save_cited_reviews(env, [good, good, good])
    sig = signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert sig.level == "OK", sig.message
    assert sig.value == 0.0


def test_signal16_rot_flags_citations_that_stop_resolving(env: SurfaceEnv) -> None:
    good = ["run:run_srf_1", "run:run_srf_2"]
    _save_cited_reviews(env, [good, good, good])
    assert signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir).level == "OK"

    # run_srf_1 and run_srf_2 leave the campaign (e.g. re-assigned / hidden): the syntax is still
    # perfectly valid, the records no longer resolve.
    con = duckdb.connect(str(_db(env)))
    con.execute("DELETE FROM campaign_runs WHERE run_id IN ('run_srf_1', 'run_srf_2')")
    con.commit()
    con.close()

    sig = signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert sig.level == "WARNING"
    assert sig.value == 1.0
    assert "citation rot" in sig.message
    assert "3/3" in sig.message


def test_signal16_rot_reported_even_below_the_rate_threshold(env: SurfaceEnv) -> None:
    good = ["run:run_srf_1", "run:run_srf_3"]
    rotted = ["run:run_srf_1", "run:run_srf_3", "run:run_deleted_long_ago"]
    _save_cited_reviews(env, [good] * 9 + [rotted])
    sig = signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert sig.level == "WARNING"
    assert sig.value == 0.0, "the review still has 2 resolving citations, so it is not low-evidence"
    assert "citation rot" in sig.message
    assert "1/10" in sig.message


def test_signal16_rot_counts_unresolved_citations_as_low_evidence(env: SurfaceEnv) -> None:
    foreign = ["run:some_other_campaign_run_a", "run:some_other_campaign_run_b"]
    _save_cited_reviews(env, [foreign, foreign, foreign, ["run:run_srf_1", "run:run_srf_2"]])
    sig = signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert sig.level == "WARNING"
    assert sig.value == 0.75
    assert "3/4 reviews lack >= 2 valid citations" in sig.message


def test_signal16_rot_unresolvable_campaign_falls_back_to_syntax(env: SurfaceEnv) -> None:
    """A campaign that cannot be resolved is judged on syntax alone (never charged as rot)."""
    for i in range(3):
        save_review_cool(
            _review(f"orphan_{i}", "campaign_that_never_existed", reviewer_kind="human",
                    cited_evidence=["run:x1", "run:x2"], created_at=f"2026-10-27T10:0{i}:00Z"),
            env.catalog_dir,
        )  # fmt: skip
    sig = signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert sig.level == "OK", sig.message


def test_signal16_rot_shared_campaign_is_resolved_once_per_audit(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    import bathos.campaigns as campaigns

    calls: list[str] = []
    real = campaigns.get_campaign

    def counting(*a: Any, **k: Any) -> Any:
        calls.append(a[1])
        return real(*a, **k)

    monkeypatch.setattr(campaigns, "get_campaign", counting)
    good = ["run:run_srf_1", "run:run_srf_2"]
    _save_cited_reviews(env, [good] * 5)
    signal_stepback_low_evidence_rate("testproj", _db(env), catalog_dir=env.catalog_dir)
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Signal 17: uncompacted cool-tier runs count as runs launched past a hold
# ---------------------------------------------------------------------------


def test_signal17_cool_tier_runs_count_toward_ignored_escalation(env: SurfaceEnv) -> None:
    from bathos.catalog import init_catalog, write_run
    from bathos.schema import Run

    # A fresh L2 hold, well inside the 7-day window: only "3 runs since" can mark it ignored.
    opened = datetime.now(UTC) - timedelta(hours=2)
    save_escalation_cool(
        EscalationRecord(
            escalation_id="esc_cool_hold",
            campaign_id=env.campaign_id,
            project_slug="testproj",
            level=2,
            status="active",
            opened_at=opened.isoformat(),
            opened_by_kind="trigger",
            trigger_name="repeated_marginal",
            trigger_reason="streak=3",
        ),
        env.catalog_dir,
    )
    db = _db(env)
    assert signal_stepback_ignored_escalations("testproj", db, catalog_dir=env.catalog_dir).level == "OK"

    # Three runs land in the cool tier only (not yet compacted into bathos.db) after the hold.
    init_catalog(env.catalog_dir)
    for i in range(3):
        write_run(
            Run(
                project_slug="testproj",
                command="python s.py",
                argv=["python", "s.py"],
                git_hash="abc",
                git_branch="main",
                git_dirty=False,
                status="completed",
                exit_code=0,
                outcome="pass",
                campaign_id=env.campaign_id,
                timestamp=datetime.now(UTC) - timedelta(minutes=10 - i),
            ),
            env.catalog_dir,
        )
    sig = signal_stepback_ignored_escalations("testproj", db, catalog_dir=env.catalog_dir)
    assert sig.level == "WARNING", sig.message
    assert sig.value == 1.0


# ---------------------------------------------------------------------------
# Session start: active holds within the byte budget
# ---------------------------------------------------------------------------


def _hold(
    env_cat: Path,
    campaign: str,
    level: int,
    *,
    status: str = "active",
    trigger: str = "repeated_marginal",
    opened_at: str = "2026-10-27T12:00:00+00:00",
) -> None:
    save_escalation_cool(
        EscalationRecord(
            escalation_id=f"esc_{campaign}_{level}_{status}",
            campaign_id=campaign,
            project_slug="testproj",
            level=level,
            status=status,
            opened_at=opened_at,
            opened_by_kind="trigger",
            trigger_name=trigger,
            trigger_reason="streak=3",
        ),
        env_cat,
    )


def _session(env: SurfaceEnv, **kw: Any) -> dict[str, Any]:
    return generate_session_start_cache(
        catalog_dir=env.catalog_dir,
        workspace_root=env.workspace_root,
        include_branches=False,
        include_avenues=False,
        **kw,
    )


def test_session_start_cap_surfaces_active_holds_highest_level_first(env: SurfaceEnv) -> None:
    _hold(env.catalog_dir, "aaaaaaaa11111111", 1, trigger="near_bound")
    _hold(env.catalog_dir, "bbbbbbbb22222222", 3)
    _hold(env.catalog_dir, "cccccccc33333333", 2, trigger="metric_plateau")
    # A hold that was later resolved (the engine writes a level-0 "resolved" record) is not live.
    _hold(env.catalog_dir, "dddddddd44444444", 2)
    _hold(env.catalog_dir, "dddddddd44444444", 0, status="resolved", opened_at="2026-10-27T13:00:00+00:00")

    res = _session(env)
    lines = res["message"].splitlines()
    assert lines[0].startswith("! STEPBACK L3 HUMAN CHAIR: campaign bbbbbbbb")
    assert lines[1].startswith("! STEPBACK L2 HOLD: campaign cccccccc")
    assert "metric_plateau" in lines[1]
    assert lines[2].startswith("! STEPBACK L1 advisory: campaign aaaaaaaa")
    assert "dddddddd" not in res["message"]
    assert res["stepback_summary"] == {"active_holds": 3, "max_level": 3, "by_level": {"3": 1, "2": 1, "1": 1}}
    assert res["byte_count"] <= 2048


def test_session_start_cap_many_holds_stay_inside_default_budget(env: SurfaceEnv) -> None:
    for i in range(40):
        _hold(env.catalog_dir, f"{i:08x}deadbeef", 2 if i % 5 else 3)
    res = _session(env)
    assert res["byte_count"] <= 2048
    assert res["stepback_summary"]["active_holds"] == 40
    lines = res["message"].splitlines()
    assert lines[0].startswith("! STEPBACK L3 HUMAN CHAIR")
    assert len([ln for ln in lines if ln.startswith("! STEPBACK")]) == 4  # 3 holds + overflow line
    assert "+37 more" in lines[3]


def test_session_start_cap_is_enforced_below_the_default_budget(env: SurfaceEnv) -> None:
    for i in range(6):
        _hold(env.catalog_dir, f"{i:08x}deadbeef", 3 if i == 0 else 2)
    res = _session(env, byte_cap=150)
    assert res["byte_count"] <= 150
    assert res["message"].startswith("! STEPBACK L3 HUMAN CHAIR"), "the highest-priority hold survives a tight cap"


def test_session_start_cap_no_holds_adds_nothing(env: SurfaceEnv) -> None:
    res = _session(env)
    assert "STEPBACK" not in res["message"]
    assert res["stepback_summary"]["active_holds"] == 0


def test_session_start_cap_snoozed_escalation_is_not_a_hold(env: SurfaceEnv) -> None:
    _hold(env.catalog_dir, "eeeeeeee55555555", 0, status="snoozed")
    assert "STEPBACK" not in _session(env)["message"]


def test_session_start_cap_hook_emits_holds_and_clamps_oversized_cache(env: SurfaceEnv) -> None:
    _hold(env.catalog_dir, "bbbbbbbb22222222", 3)
    _session(env)

    def run_hook() -> dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, session_start_hook.__file__],
            input=json.dumps({"cwd": env.ws}),
            capture_output=True,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "BTH_WORKSPACE_ROOT": env.ws,
                "BTH_CATALOG_DIR": str(env.catalog_dir),
            },
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    out = run_hook()["hookSpecificOutput"]["additionalContext"]
    assert out.startswith("! STEPBACK L3 HUMAN CHAIR: campaign bbbbbbbb")

    # A stale/hand-edited cache over the budget is clamped on a line boundary, holds first.
    cache = env.workspace_root / ".bth" / "cache" / "session_start.json"
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["hookSpecificOutput"]["additionalContext"] = "\n".join(
        ["! STEPBACK L3 HUMAN CHAIR: campaign bbbbbbbb"] + [f"o OPEN: 'question-{i:04d}' [open, 3d ago]" for i in range(200)]
    )
    cache.write_text(json.dumps(payload), encoding="utf-8")
    clamped = run_hook()["hookSpecificOutput"]["additionalContext"]
    assert len(clamped.encode("utf-8")) <= 2048
    assert clamped.startswith("! STEPBACK L3 HUMAN CHAIR")
    assert all(ln.startswith(("! STEPBACK", "o OPEN")) for ln in clamped.splitlines()), "no half-cut lines"


def test_session_start_cap_hook_cap_helper_is_a_no_op_under_budget() -> None:
    assert session_start_hook._cap_context("short") == "short"
    assert session_start_hook._cap_context(None) is None
    long = "\n".join("x" * 100 for _ in range(50))
    capped = session_start_hook._cap_context(long)
    assert isinstance(capped, str) and len(capped.encode()) <= 2048
    assert capped.count("\n") == capped.count("x" * 100) - 1
