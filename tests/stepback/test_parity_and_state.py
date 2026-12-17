"""MCP/CLI wrapper parity and escalation-state behaviour for the step-back surfaces (FR-13).

Two kinds of test live here; the docstrings say which is which.

FORWARDING-ONLY tests monkeypatch the ``bathos.stepback`` engine entry points and assert the exact
keyword arguments the MCP tool / ``bth stepback`` subcommand hands over. They prove the wrappers
are wired to the engine contract and nothing more, so they pass whether or not the engine honours
the kwargs yet.

REAL-ENGINE tests (``*_real``) mock nothing: they drive the MCP tool or CLI against a real catalog
and read the resulting records back. They need the engine behaviour from the ``bathos-core`` slice
(``workspace_root`` threading, ``pivot`` anchoring, writable snooze) and are written to pass
unmodified once it is merged.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any

import duckdb
import pytest

import bathos.mcp as bmcp
from bathos.cli_cyclopts import (
    app,
    stepback_brief_cmd,
    stepback_escalate_cmd,
    stepback_list_cmd,
    stepback_record_cmd,
    stepback_resolve_cmd,
    stepback_review_cmd,
    stepback_run_cmd,
    stepback_show_cmd,
    stepback_snooze_cmd,
    stepback_status_cmd,
    stepback_trigger_cmd,
)
from bathos.stepback.catalog import (
    get_escalation_state,
    list_escalations,
    save_escalation_cool,
)
from bathos.stepback.schema import EscalationRecord
from tests._cyclopts_runner import CyclopticRunner
from tests.stepback._surfaces_env import (
    DEFAULT_BTH_TOML,
    SurfaceEnv,
    build_surface_env,
    rubric_rationales,
    rubric_scores,
)

runner = CyclopticRunner()

ENGINE = "bathos.stepback.engine"
BRIEF = "bathos.stepback.brief"

PATH_B_NARRATIVE = {
    "failure_narrative": "Thermal fluctuations cause thermostat drift.",
    "overlooked_red_flags": "Initial standard deviation was near threshold.",
    "present_day_symptoms": "Marginal outcomes on step 50.",
    "preventative_mitigations": "Switch to Langevin dynamics with gamma=1.0.",
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SurfaceEnv:
    return build_surface_env(tmp_path, monkeypatch)


class _Recorder:
    """Stand-in for an engine function: records every call, returns a canned payload."""

    def __init__(self, payload: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.payload = payload if payload is not None else {"ok": True, "fired": False, "active_triggers": []}

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        return dict(self.payload)

    @property
    def kwargs(self) -> dict[str, Any]:
        assert len(self.calls) == 1, f"expected exactly one engine call, got {len(self.calls)}"
        return self.calls[0][1]


def _patch(monkeypatch: pytest.MonkeyPatch, module: str, name: str, payload: dict[str, Any] | None = None) -> _Recorder:
    rec = _Recorder(payload)
    # raising=False: `dispatch_stepback_run` does not exist on engines that predate FR-14.
    monkeypatch.setattr(f"{module}.{name}", rec, raising=False)
    return rec


def _assert_scope(rec: _Recorder, env: SurfaceEnv) -> None:
    kw = rec.kwargs
    assert Path(kw["workspace_root"]) == Path(env.ws).resolve()
    assert Path(kw["catalog_dir"]) == Path(env.cat)


# ---------------------------------------------------------------------------
# FORWARDING-ONLY: every MCP tool hands workspace_root + catalog_dir to the engine
# ---------------------------------------------------------------------------

_MCP_CASES: list[tuple[str, dict[str, Any], str, str]] = [
    ("stepback_status", {}, ENGINE, "get_stepback_status"),
    ("stepback_trigger", {}, ENGINE, "run_stepback_triggers"),
    ("stepback_run", {}, ENGINE, "dispatch_stepback_run"),
    ("stepback_record", {"scores": rubric_scores()}, ENGINE, "record_stepback_review"),
    ("stepback_review", {"scores": rubric_scores()}, ENGINE, "record_stepback_review"),
    ("stepback_escalate", {"target_level": 2, "reason": "r"}, ENGINE, "escalate_stepback"),
    ("stepback_show", {}, ENGINE, "show_stepback"),
    ("stepback_show", {"format": "brief"}, BRIEF, "render_advisor_brief"),
    ("stepback_list", {}, ENGINE, "list_stepback"),
    ("stepback_resolve", {"escalation_id": "esc_x"}, ENGINE, "resolve_stepback"),
    ("stepback_brief", {}, BRIEF, "render_advisor_brief"),
    ("stepback_snooze", {"trigger_name": "repeated_marginal", "rationale": "sweep"}, ENGINE, "snooze_stepback_trigger"),
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "extra", "module", "target"),
    _MCP_CASES,
    ids=[f"{c[0]}->{c[3]}" for c in _MCP_CASES],
)
async def test_workspace_root_parity_forwarding_mcp(
    env: SurfaceEnv,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    extra: dict[str, Any],
    module: str,
    target: str,
) -> None:
    """FORWARDING-ONLY. All 11 MCP tools forward workspace_root and catalog_dir."""
    if module == BRIEF:
        # The brief renderers return Markdown, not a dict.
        rec = _Recorder()
        monkeypatch.setattr(f"{BRIEF}.render_advisor_brief", lambda *a, **k: (rec(*a, **k), "# brief")[1])
        monkeypatch.setattr(f"{BRIEF}.format_project_status_entry", lambda *_a, **_k: "entry")
    else:
        rec = _patch(monkeypatch, module, target, payload={"ok": True})

    fn = getattr(bmcp, tool)
    await fn(
        campaign_id=env.campaign_id,
        workspace_root=env.ws,
        catalog_dir=env.cat,
        **extra,
    )
    _assert_scope(rec, env)


@pytest.mark.anyio
async def test_workspace_root_parity_forwarding_mcp_project_root_alias(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FORWARDING-ONLY. ``project_root`` (the pre-existing spelling) still resolves the scope."""
    rec = _patch(monkeypatch, ENGINE, "escalate_stepback", payload={"ok": True})
    await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=1, reason="r", project_root=env.ws, catalog_dir=env.cat
    )
    _assert_scope(rec, env)


@pytest.mark.anyio
async def test_workspace_root_parity_forwarding_mcp_run_vs_trigger(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FORWARDING-ONLY. stepback_run dispatches (ticket); stepback_trigger only evaluates."""
    dispatch = _patch(monkeypatch, ENGINE, "dispatch_stepback_run", payload={"ok": True})
    trigger = _patch(monkeypatch, ENGINE, "run_stepback_triggers", payload={"ok": True})

    await bmcp.stepback_run(
        campaign_id=env.campaign_id,
        reviewer_id="rev_x",
        mode="pre_mortem",
        json_format=True,
        window=7,
        dry_run=True,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    kw = dispatch.kwargs
    assert dispatch.calls[0][0] == (env.campaign_id,)
    assert (kw["reviewer_id"], kw["mode"], kw["json_format"]) == ("rev_x", "pre_mortem", True)
    assert (kw["window"], kw["dry_run"]) == (7, True)
    assert trigger.calls == []

    await bmcp.stepback_trigger(campaign_id=env.campaign_id, workspace_root=env.ws, catalog_dir=env.cat)
    assert len(trigger.calls) == 1
    assert len(dispatch.calls) == 1


@pytest.mark.anyio
async def test_workspace_root_parity_forwarding_mcp_record_contract(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FORWARDING-ONLY. reviewer_id, rationales, ticket forwarded; strict_evidence never passed."""
    rec = _patch(monkeypatch, ENGINE, "record_stepback_review", payload={"ok": True})
    for tool in (bmcp.stepback_record, bmcp.stepback_review):
        rec.calls.clear()
        await tool(
            campaign_id=env.campaign_id,
            scores=rubric_scores(4),
            rationales=rubric_rationales(),
            evidence=["run:run_srf_1", "run:run_srf_2"],
            reviewer_id="independent_reviewer",
            dispatch_ticket_id="disp_abc",
            workspace_root=env.ws,
            catalog_dir=env.cat,
        )
        kw = rec.kwargs
        assert kw["reviewer_id"] == "independent_reviewer"
        assert kw["rationales"] == rubric_rationales()
        assert kw["dispatch_ticket_id"] == "disp_abc"
        assert kw["force_agent"] is True
        assert "strict_evidence" not in kw


@pytest.mark.anyio
async def test_workspace_root_parity_forwarding_mcp_resolve_contract(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FORWARDING-ONLY. pivot forwarded; strict_agent_refusal always True; no chair kwargs."""
    rec = _patch(monkeypatch, ENGINE, "resolve_stepback", payload={"ok": True})
    await bmcp.stepback_resolve(
        campaign_id=env.campaign_id, deescalate_to=0, pivot=True, workspace_root=env.ws, catalog_dir=env.cat
    )
    kw = rec.kwargs
    assert kw["pivot"] is True
    assert kw["strict_agent_refusal"] is True
    assert "as_human_chair" not in kw
    assert "chair_token" not in kw

    rec.calls.clear()
    await bmcp.stepback_resolve(campaign_id=env.campaign_id, workspace_root=env.ws, catalog_dir=env.cat)
    assert rec.kwargs["pivot"] is False
    assert rec.kwargs["strict_agent_refusal"] is True


_MCP_TOOLS = (
    "stepback_status",
    "stepback_trigger",
    "stepback_run",
    "stepback_record",
    "stepback_review",
    "stepback_escalate",
    "stepback_show",
    "stepback_list",
    "stepback_resolve",
    "stepback_brief",
    "stepback_snooze",
)


@pytest.mark.parametrize("tool", _MCP_TOOLS)
def test_workspace_root_parity_mcp_signature(tool: str) -> None:
    """All eleven MCP tools accept workspace_root and catalog_dir; none exposes strict_evidence."""
    params = inspect.signature(getattr(bmcp, tool)).parameters
    assert "workspace_root" in params
    assert "catalog_dir" in params
    assert "strict_evidence" not in params


_CLI_CMDS = {
    "status": stepback_status_cmd,
    "run": stepback_run_cmd,
    "trigger": stepback_trigger_cmd,
    "record": stepback_record_cmd,
    "review": stepback_review_cmd,
    "escalate": stepback_escalate_cmd,
    "show": stepback_show_cmd,
    "list": stepback_list_cmd,
    "brief": stepback_brief_cmd,
    "snooze": stepback_snooze_cmd,
    "resolve": stepback_resolve_cmd,
}


@pytest.mark.parametrize("sub", sorted(_CLI_CMDS))
def test_workspace_root_parity_cli_signature(sub: str) -> None:
    """Every ``bth stepback`` subcommand takes --workspace-root and --catalog-dir."""
    params = inspect.signature(_CLI_CMDS[sub]).parameters
    assert "workspace_root" in params
    assert "catalog_dir" in params
    assert "strict_evidence" not in params


def test_workspace_root_parity_mcp_cli_option_names_match() -> None:
    """Options that exist on both surfaces carry the same name (parity, not just presence)."""
    for shared in ("pivot", "rationales", "dispatch_ticket_id", "reviewer_id"):
        mcp_has = {t for t in _MCP_TOOLS if shared in inspect.signature(getattr(bmcp, t)).parameters}
        cli_has = {s for s, fn in _CLI_CMDS.items() if shared in inspect.signature(fn).parameters}
        assert mcp_has, shared
        assert cli_has, shared
    assert "pivot" in inspect.signature(bmcp.stepback_resolve).parameters
    assert "pivot" in inspect.signature(stepback_resolve_cmd).parameters
    for tool in ("stepback_record", "stepback_review"):
        assert "rationales" in inspect.signature(getattr(bmcp, tool)).parameters
    for sub in ("record", "review"):
        assert "rationales" in inspect.signature(_CLI_CMDS[sub]).parameters


# ---------------------------------------------------------------------------
# FORWARDING-ONLY: the CLI hands the same scope + new options to the engine
# ---------------------------------------------------------------------------


def _cli(*argv: str) -> Any:
    return runner.invoke(app, ["stepback", *argv])


def _cli_cases(env: SurfaceEnv) -> list[tuple[str, list[str], str, str]]:
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws]
    cid = env.campaign_id
    scores = json.dumps(rubric_scores())
    return [
        ("status", ["status", cid, "--json-output", *scope], ENGINE, "get_stepback_status"),
        ("run", ["run", cid, "--json-output", *scope], ENGINE, "dispatch_stepback_run"),
        ("trigger", ["trigger", cid, "--json-output", *scope], ENGINE, "run_stepback_triggers"),
        ("record", ["record", cid, "--scores", scores, "--json-output", *scope], ENGINE, "record_stepback_review"),
        ("review", ["review", cid, "--scores", scores, "--json-output", *scope], ENGINE, "record_stepback_review"),
        ("escalate", ["escalate", cid, "2", "--reason", "r", "--json-output", *scope], ENGINE, "escalate_stepback"),
        ("show", ["show", "--campaign", cid, *scope], ENGINE, "show_stepback"),
        ("list", ["list", "--json", *scope], ENGINE, "list_stepback"),
        ("resolve", ["resolve", cid, "--json-output", *scope], ENGINE, "resolve_stepback"),
        (
            "snooze",
            ["snooze", cid, "--trigger", "repeated_marginal", "--rationale", "sweep", "--json-output", *scope],
            ENGINE,
            "snooze_stepback_trigger",
        ),
    ]


@pytest.mark.parametrize("sub", ["status", "run", "trigger", "record", "review", "escalate", "show", "list", "resolve", "snooze"])
def test_workspace_root_parity_forwarding_cli(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch, sub: str) -> None:
    """FORWARDING-ONLY. Each CLI subcommand forwards --workspace-root / --catalog-dir."""
    case = next(c for c in _cli_cases(env) if c[0] == sub)
    _, argv, module, target = case
    rec = _patch(monkeypatch, module, target, payload={"ok": True, "fired": False, "active_triggers": []})
    res = _cli(*argv)
    assert res.exit_code == 0, res.output
    kw = rec.kwargs
    assert Path(kw["catalog_dir"]) == Path(env.cat)
    assert Path(kw["workspace_root"]) == Path(env.ws)


def test_workspace_root_parity_forwarding_cli_brief(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """FORWARDING-ONLY. ``brief`` and ``show --format brief`` forward the scope to the renderer."""
    rec = _Recorder()
    monkeypatch.setattr(f"{BRIEF}.render_advisor_brief", lambda *a, **k: (rec(*a, **k), "# brief")[1])
    monkeypatch.setattr(f"{BRIEF}.format_project_status_entry", lambda *_a, **_k: "entry")
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws]

    assert _cli("brief", env.campaign_id, *scope).exit_code == 0
    assert Path(rec.kwargs["workspace_root"]) == Path(env.ws)
    rec.calls.clear()
    assert _cli("show", "--campaign", env.campaign_id, "--format", "brief", *scope).exit_code == 0
    assert Path(rec.kwargs["workspace_root"]) == Path(env.ws)
    assert Path(rec.kwargs["catalog_dir"]) == Path(env.cat)


def test_workspace_root_parity_forwarding_cli_new_options(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """FORWARDING-ONLY. run -> dispatch (reviewer_id/json_format), record rationales+ticket, resolve --pivot."""
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws]
    dispatch = _patch(monkeypatch, ENGINE, "dispatch_stepback_run")
    trigger = _patch(monkeypatch, ENGINE, "run_stepback_triggers")
    assert _cli("run", env.campaign_id, "--reviewer-id", "rev_x", "--json-output", *scope).exit_code == 0
    assert dispatch.kwargs["reviewer_id"] == "rev_x"
    assert dispatch.kwargs["json_format"] is True
    assert trigger.calls == []

    record = _patch(monkeypatch, ENGINE, "record_stepback_review")
    rationales = rubric_rationales()
    argv = [
        "record", env.campaign_id, "--scores", json.dumps(rubric_scores()),
        "--rationales", json.dumps(rationales), "--dispatch-ticket-id", "disp_abc",
        "--reviewer-id", "independent_reviewer", "--json-output", *scope,
    ]  # fmt: skip
    assert _cli(*argv).exit_code == 0
    assert record.kwargs["rationales"] == rationales
    assert record.kwargs["dispatch_ticket_id"] == "disp_abc"
    assert "strict_evidence" not in record.kwargs

    resolve = _patch(monkeypatch, ENGINE, "resolve_stepback")
    assert _cli("resolve", env.campaign_id, "--pivot", "--json-output", *scope).exit_code == 0
    assert resolve.kwargs["pivot"] is True


# ---------------------------------------------------------------------------
# L3 Iron Law on the MCP surface
# ---------------------------------------------------------------------------


def test_l3_mcp_refused_signature_has_no_chair_override() -> None:
    """MCP ``stepback_resolve`` exposes no way to claim human-chair authority."""
    params = inspect.signature(bmcp.stepback_resolve).parameters
    assert "as_human_chair" not in params
    assert "chair_token" not in params
    assert "strict_agent_refusal" not in params
    assert "pivot" in params


@pytest.mark.anyio
async def test_l3_mcp_refused_chair_kwargs_are_rejected_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. Chair-claiming kwargs are not accepted by the tool, so L3 stays put."""
    esc_id = _save_l3(env)
    for claim in ({"chair_token": "secret"}, {"as_human_chair": True}):
        res = await bmcp.stepback_resolve(  # type: ignore[call-arg]
            campaign_id=env.campaign_id,
            escalation_id=esc_id,
            deescalate_to=0,
            workspace_root=env.ws,
            catalog_dir=env.cat,
            **claim,
        )
        assert res["ok"] is False
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 3


def _save_l3(env: SurfaceEnv) -> str:
    esc = EscalationRecord(
        escalation_id="esc_level3_chair",
        campaign_id=env.campaign_id,
        project_slug="testproj",
        level=3,
        status="active",
        opened_at="2026-10-27T12:00:00Z",
        opened_by_kind="system",
        trigger_reason="Severe confound requiring Human Chair intervention",
    )
    save_escalation_cool(esc, env.catalog_dir)
    return esc.escalation_id


class _FakeTTY:
    def isatty(self) -> bool:
        return True

    def read(self, *_: Any) -> str:
        return ""


@pytest.mark.anyio
async def test_l3_mcp_refused_real(env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """REAL-ENGINE. MCP always refuses Level 3, with pivot=True and even from a TTY."""
    esc_id = _save_l3(env)
    for tty in (False, True):
        if tty:
            monkeypatch.setattr(sys, "stdin", _FakeTTY())
        res = await bmcp.stepback_resolve(
            campaign_id=env.campaign_id,
            escalation_id=esc_id,
            deescalate_to=0,
            note="agent trying to resolve Level 3",
            pivot=True,
            workspace_root=env.ws,
            catalog_dir=env.cat,
        )
        assert res["ok"] is False
        assert res["error_code"] == "stepback_agent_override_refused"

    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.current_level == 3
    assert state.pivot_anchor_run_id is None, "a refused L3 resolve must not move the pivot anchor"


@pytest.mark.anyio
async def test_l3_mcp_refused_snooze_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. Level 3 cannot be snoozed through the MCP surface either."""
    _save_l3(env)
    res = await bmcp.stepback_snooze(
        campaign_id=env.campaign_id,
        trigger_name="repeated_marginal",
        rationale="agent trying to snooze Level 3",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is False
    assert res["error_code"] == "stepback_agent_override_refused"
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 3


# ---------------------------------------------------------------------------
# REAL-ENGINE: workspace_root parity (the cwd/env drift the wrappers used to cause)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_workspace_root_parity_snooze_cap_from_workspace_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REAL-ENGINE. The snooze cap comes from the *workspace's* .bth.toml, not the process cwd."""
    toml = DEFAULT_BTH_TOML + "confirmatory_max_snooze_runs = 1\n"
    env = build_surface_env(tmp_path, monkeypatch, bth_toml=toml)
    assert os.getcwd() == str(env.elsewhere.resolve()), "cwd must not be the workspace"
    res = await bmcp.stepback_snooze(
        campaign_id=env.campaign_id,
        trigger_name="repeated_marginal",
        runs_window=5,
        rationale="sweeping a grid",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True
    assert res["runs_window"] == 1


@pytest.mark.anyio
async def test_workspace_root_parity_hold_discharge_follows_workspace_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REAL-ENGINE. Whether an agent review may lift an L2 hold is read from the workspace config.

    The process cwd has no .bth.toml (the policy would fail closed to ``human_only`` there), so a
    discharge that succeeds proves the policy came from ``workspace_root``.
    """
    env = build_surface_env(tmp_path, monkeypatch)  # workspace policy: agentic
    esc = await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=2, reason="held", workspace_root=env.ws, catalog_dir=env.cat
    )
    assert esc["ok"] is True
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 2

    res = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        scores=rubric_scores(5),
        rationales=rubric_rationales(),
        evidence=["run:run_srf_1", "run:run_srf_2"],
        reviewer_id="independent_reviewer",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True, res
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 0


@pytest.mark.anyio
async def test_workspace_root_parity_human_only_workspace_keeps_hold_real(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REAL-ENGINE. A ``human_only`` workspace keeps its hold against an agent review."""
    env = build_surface_env(
        tmp_path, monkeypatch, bth_toml='[project]\nslug = "testproj"\n\n[stepback]\nagent_hold_discharge = "human_only"\n'
    )
    await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=2, reason="held", workspace_root=env.ws, catalog_dir=env.cat
    )
    res = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        scores=rubric_scores(5),
        rationales=rubric_rationales(),
        evidence=["run:run_srf_1", "run:run_srf_2"],
        reviewer_id="independent_reviewer",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is False
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 2


# ---------------------------------------------------------------------------
# REAL-ENGINE: writable snooze
# ---------------------------------------------------------------------------


def _warm_snooze_rows(env: SurfaceEnv) -> list[tuple[str, str]]:
    con = duckdb.connect(str(env.catalog_dir / "bathos.db"), read_only=True)
    try:
        return con.execute("SELECT id, status FROM stepback_escalations WHERE status = 'snoozed'").fetchall()
    finally:
        con.close()


@pytest.mark.anyio
async def test_writable_snooze_persists_cool_and_warm_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. A snooze on a writable legacy catalog lands in both tiers, level untouched."""
    await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=2, reason="held", workspace_root=env.ws, catalog_dir=env.cat
    )
    res = await bmcp.stepback_snooze(
        campaign_id=env.campaign_id,
        trigger_name="repeated_marginal",
        runs_window=2,
        rationale="sweeping a grid",
        reviewer_id="rev_x",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True
    assert res["status"] == "snoozed"
    esc_id = res["escalation_id"]

    cool = [e for e in list_escalations(campaign_id=env.campaign_id, catalog_dir=env.catalog_dir) if e.escalation_id == esc_id]
    assert cool and cool[0].status == "snoozed"
    assert (esc_id, "snoozed") in _warm_snooze_rows(env)
    # Snoozing pauses the trigger; it never lifts a hold.
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).current_level == 2


@pytest.mark.anyio
async def test_writable_snooze_survives_unwritable_warm_db_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. An unwritable warm DB never loses the snooze: the cool record is authoritative."""
    if os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    db_file = env.catalog_dir / "bathos.db"
    db_file.chmod(0o444)
    try:
        res = await bmcp.stepback_snooze(
            campaign_id=env.campaign_id,
            trigger_name="repeated_marginal",
            rationale="sweeping a grid",
            workspace_root=env.ws,
            catalog_dir=env.cat,
        )
    finally:
        db_file.chmod(0o644)
    assert res["ok"] is True
    cool = list_escalations(campaign_id=env.campaign_id, catalog_dir=env.catalog_dir)
    assert any(e.escalation_id == res["escalation_id"] and e.status == "snoozed" for e in cool)


def test_writable_snooze_cli_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. ``bth stepback snooze --workspace-root`` writes both tiers."""
    res = _cli(
        "snooze", env.campaign_id, "--trigger", "repeated_marginal", "--rationale", "sweep",
        "--runs", "2", "--catalog-dir", env.cat, "--workspace-root", env.ws, "--json-output",
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert (payload["escalation_id"], "snoozed") in _warm_snooze_rows(env)


# ---------------------------------------------------------------------------
# REAL-ENGINE: pivot anchoring
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_pivot_anchor_set_by_pivot_recommendation_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. A PIVOT review anchors the campaign at its latest member run."""
    res = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        path_kind="open_analysis",
        mode="pre_mortem",
        narrative=PATH_B_NARRATIVE,
        evidence=["run:run_srf_1", "run:run_srf_3"],
        recommendation="PIVOT",
        reviewer_id="independent_advisor",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True, res
    assert res["recommendation"] == "PIVOT"
    assert res["pivot_anchor_run_id"] == "run_srf_3"
    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.pivot_anchor_run_id == "run_srf_3"


@pytest.mark.anyio
async def test_pivot_anchor_not_set_by_continue_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. Only PIVOT (or resolve --pivot) anchors; a CONTINUE review does not."""
    res = await bmcp.stepback_record(
        campaign_id=env.campaign_id,
        scores=rubric_scores(5),
        rationales=rubric_rationales(),
        evidence=["run:run_srf_1", "run:run_srf_2"],
        reviewer_id="independent_reviewer",
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True, res
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).pivot_anchor_run_id is None


@pytest.mark.anyio
async def test_pivot_anchor_set_by_resolve_pivot_mcp_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. ``stepback_resolve(pivot=True)`` anchors at the latest member run."""
    await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=1, reason="warn", workspace_root=env.ws, catalog_dir=env.cat
    )
    res = await bmcp.stepback_resolve(
        campaign_id=env.campaign_id,
        deescalate_to=0,
        note="approved pivot to Langevin",
        pivot=True,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res["ok"] is True, res
    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.current_level == 0
    assert state.pivot_anchor_run_id == "run_srf_3"
    assert state.review_epoch >= 1


def test_pivot_anchor_set_by_resolve_pivot_cli_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. ``bth stepback resolve --pivot`` anchors the same way."""
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws]
    assert _cli("escalate", env.campaign_id, "1", "--reason", "warn", *scope).exit_code == 0
    res = _cli("resolve", env.campaign_id, "--pivot", "--note", "approved pivot", "--json-output", *scope)
    assert res.exit_code == 0, res.output
    state = get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir)
    assert state.pivot_anchor_run_id == "run_srf_3"


@pytest.mark.anyio
async def test_pivot_anchor_resolve_without_pivot_leaves_anchor_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. Resolving without ``pivot`` is not a pivot."""
    await bmcp.stepback_escalate(
        campaign_id=env.campaign_id, target_level=1, reason="warn", workspace_root=env.ws, catalog_dir=env.cat
    )
    res = await bmcp.stepback_resolve(
        campaign_id=env.campaign_id, deescalate_to=0, note="false alarm", workspace_root=env.ws, catalog_dir=env.cat
    )
    assert res["ok"] is True, res
    assert get_escalation_state(env.campaign_id, catalog_dir=env.catalog_dir).pivot_anchor_run_id is None


# ---------------------------------------------------------------------------
# Wave 3 polish regressions: brief workspace_root forwarding & show json flags
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_stepback_brief_forwards_workspace_root_to_status_entry_mcp(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stepback_brief forwards workspace_root to both format_project_status_entry calls."""
    brief_rec = _Recorder()
    status_rec = _Recorder()
    monkeypatch.setattr(f"{BRIEF}.render_advisor_brief", lambda *a, **k: (brief_rec(*a, **k), "# brief")[1])
    monkeypatch.setattr(
        f"{BRIEF}.format_project_status_entry", lambda *a, **k: (status_rec(*a, **k), "entry")[1]
    )

    res = await bmcp.stepback_brief(
        campaign_id=env.campaign_id, workspace_root=env.ws, catalog_dir=env.cat
    )
    assert res["ok"] is True
    assert len(status_rec.calls) == 2
    for _args, kw in status_rec.calls:
        assert Path(kw["workspace_root"]) == Path(env.ws).resolve()
    assert [kw["include_nominal"] for _args, kw in status_rec.calls] == [True, False]


def test_stepback_brief_forwards_workspace_root_to_status_entry_cli(
    env: SurfaceEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bth stepback brief --json-output forwards workspace_root to format_project_status_entry."""
    status_rec = _Recorder()
    monkeypatch.setattr(f"{BRIEF}.render_advisor_brief", lambda *_a, **_k: "# brief")
    monkeypatch.setattr(
        f"{BRIEF}.format_project_status_entry", lambda *a, **k: (status_rec(*a, **k), "entry")[1]
    )

    res = _cli(
        "brief", env.campaign_id, "--json-output", "--catalog-dir", env.cat, "--workspace-root", env.ws
    )
    assert res.exit_code == 0, res.output
    assert len(status_rec.calls) == 2
    for _args, kw in status_rec.calls:
        assert Path(kw["workspace_root"]) == Path(env.ws)


@pytest.mark.anyio
async def test_stepback_show_json_format_mcp_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. stepback_show honours json_format while preserving existing keys."""
    res_json = await bmcp.stepback_show(
        campaign_id=env.campaign_id,
        json_format=True,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res_json["ok"] is True
    assert "reviews" in res_json
    parsed = json.loads(res_json["json"])
    assert parsed["ok"] is True
    assert parsed["reviews"] == res_json["reviews"]

    res_brief = await bmcp.stepback_show(
        campaign_id=env.campaign_id,
        format="brief",
        json_format=True,
        workspace_root=env.ws,
        catalog_dir=env.cat,
    )
    assert res_brief["ok"] is True
    assert res_brief["format"] == "brief"
    assert "# Advisor Brief:" in res_brief["brief_markdown"]
    parsed_brief = json.loads(res_brief["json"])
    assert parsed_brief["format"] == "brief"
    assert parsed_brief["campaign_id"] == env.campaign_id


def test_stepback_show_json_output_cli_real(env: SurfaceEnv) -> None:
    """REAL-ENGINE. bth stepback show --format brief --json-output emits JSON rather than raw markdown."""
    scope = ["--catalog-dir", env.cat, "--workspace-root", env.ws]
    res_json = _cli("show", "--campaign", env.campaign_id, "--format", "brief", "--json-output", *scope)
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is True
    assert payload["format"] == "brief"
    assert "# Advisor Brief:" in payload["brief_markdown"]

    res_md = _cli("show", "--campaign", env.campaign_id, "--format", "brief", *scope)
    assert res_md.exit_code == 0, res_md.output
    assert res_md.stdout.lstrip().startswith("# Advisor Brief:")
