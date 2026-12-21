"""Core Step-Back Review and Escalation Orchestration Engine (spec 261027).

Provides unified operational logic for both FastMCP tools and Cyclopts CLI commands:
- stepback_status
- stepback_run / stepback_trigger
- stepback_record / stepback_review
- stepback_escalate
- stepback_show
- stepback_list
- stepback_resolve
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import cisternal

from bathos.breakdown_gate import fetch_member_runs
from bathos.campaigns import (
    CampaignError,
    connect_catalog_db,
    get_campaign,
    union_campaign_member_ids,
)
from bathos.config import default_catalog_dir
from bathos.errors import (
    StepBackAgentOverrideRefusedError,
    StepBackInsufficientEvidenceError,
    StepBackInvalidSchemaError,
    StepBackNotFoundError,
    StepBackUnauthorizedChairError,
)
from bathos.runlog.mode import is_log_mode
from bathos.stepback.analysis import (
    check_reviewer_independence,
    validate_campaign_evidence,
    validate_open_analysis,
)
from bathos.stepback.catalog import (
    get_dispatch_ticket,
    get_escalation,
    get_escalation_state,
    get_review,
    ingest_stepback_fragments,
    list_escalations,
    list_reviews,
    save_dispatch_ticket,
    save_escalation_cool,
    save_review_cool,
    supersede_active_escalations,
)
from bathos.stepback.escalation import (
    get_execution_advisory,
    is_agent_environment,
    transition_escalation,
    validate_level,
    verify_chair_token,
)
from bathos.stepback.rubrics import (
    evaluate_rubric,
    load_rubric,
)
from bathos.stepback.schema import (
    DispatchTicket,
    DissentRecord,
    EscalationRecord,
    OpenAnalysis,
    OpenAnalysisMode,
    Recommendation,
    ReviewRubricScore,
    StepBackReview,
)
from bathos.stepback.triggers import evaluate_all_triggers

logger = logging.getLogger(__name__)


def resolve_catalog_and_db(
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    read_only: bool = True,
) -> tuple[Path, Any, bool]:
    """Resolve catalog directory and open DuckDB connection if not provided."""
    if catalog_dir is None:
        cat_dir = Path(os.environ.get("BTH_CATALOG_DIR") or default_catalog_dir())
    else:
        cat_dir = Path(catalog_dir)

    owns_db = False
    if db is None:
        db = connect_catalog_db(cat_dir, read_only=read_only)
        owns_db = True

    return cat_dir, db, owns_db


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_log = logging.getLogger(__name__)

# Level implied by a recommendation (spec 8.2 / Path B mapping).
_REC_LEVEL = {
    Recommendation.CONTINUE.value: 0,
    Recommendation.PIVOT.value: 1,
    Recommendation.HOLD.value: 2,
    Recommendation.ESCALATE.value: 2,
    Recommendation.CONCLUDE_ABANDON.value: 2,
}


def _attr(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def _run_id(run: Any) -> str | None:
    rid = _attr(run, "id") or _attr(run, "run_id") or _attr(run, "uuid")
    return str(rid) if rid else None


def _as_utc(ts: Any) -> datetime | None:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    if isinstance(ts, str) and ts.strip():
        try:
            parsed = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _run_timestamps(con: Any, run_ids: list[str], catalog_dir: Path) -> dict[str, datetime]:
    """Recorded run timestamps: warm table first, cool fragments for the rest."""
    stamps: dict[str, datetime] = {}
    if con is not None and run_ids:
        marks = ", ".join("?" for _ in run_ids)
        # The warm table records the run time as `timestamp`; older indexes use `started_at`.
        for column in ("timestamp", "started_at"):
            try:
                rows = con.execute(
                    f"SELECT id, {column} FROM runs WHERE id IN ({marks})",  # noqa: S608
                    run_ids,
                ).fetchall()
            except Exception:
                continue
            for rid, ts in rows:
                parsed = _as_utc(ts)
                if parsed is not None:
                    stamps[str(rid)] = parsed
            break
        else:
            _log.warning("warm-tier timestamp lookup failed; falling back to cool fragments")
    missing = {rid for rid in run_ids if rid not in stamps}
    if missing:
        from bathos.catalog import read_runs

        for run in read_runs(catalog_dir):
            if run.id in missing:
                parsed = _as_utc(getattr(run, "timestamp", None))
                if parsed is not None:
                    stamps[run.id] = parsed
    return stamps


HOLD_DISCHARGE_POLICIES = ("agentic", "human_only")


def _hold_discharge_policy(cwd: Path | str | None = None) -> str:
    """Whether an agent-filed independent review may lift a Level 2 hold.

    Read from [stepback] agent_hold_discharge in the workspace .bth.toml. Default "agentic"
    (per user decision); "human_only" keeps holds liftable only by a human at a TTY or with a
    chair token. An unknown value is refused, not guessed.
    """
    import tomllib

    from bathos.config import find_project_config

    search_root = Path(cwd) if cwd is not None else Path(os.environ.get("BTH_WORKSPACE_ROOT", Path.cwd()))
    # Walk up to the nearest workspace config. With no config at all, fail closed: agents
    # cannot lift holds until a workspace declares otherwise.
    bth_toml = find_project_config(search_root)
    if bth_toml is None:
        return "human_only"
    policy = "agentic"
    if bth_toml.is_file():
        try:
            data = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StepBackInvalidSchemaError(f"{bth_toml} is not valid TOML: {exc}") from exc
        sb_cfg = data.get("stepback", {})
        if not isinstance(sb_cfg, dict):
            raise StepBackInvalidSchemaError(f"[stepback] in {bth_toml} must be a table")
        if "agent_hold_discharge" in sb_cfg:
            policy = str(sb_cfg["agent_hold_discharge"]).strip()
    if policy not in HOLD_DISCHARGE_POLICIES:
        raise StepBackInvalidSchemaError(
            f"[stepback] agent_hold_discharge must be one of {HOLD_DISCHARGE_POLICIES}, got '{policy}'"
        )
    return policy


def member_sidecar(
    member_runs: list[Any],
    workspace_root: Path | str | None = None,
    db: Any | None = None,
    log_mode: bool = False,
) -> dict[str, Any] | None:
    """Pre-registration of the latest member run, in the shape triggers read.

    Each member's sidecar is recovered the way the breakdown gate does it (the frozen log-mode
    declaration, the live file if its sha matches, or the pinned git ref). Fails loud: a member
    whose sidecar cannot be recovered is named rather than judged on guessed data.
    """
    from bathos.breakdown_gate import Unresolvable, resolve_run_sidecar
    from bathos.stepback.analysis import _workspace_root

    root = Path(workspace_root) if workspace_root else _workspace_root()
    # Only the latest member's pre-registration decides the metric, so only it must be
    # recoverable. An unrecoverable older member is logged and does not block the campaign.
    latest_sidecar = None
    for index, run in enumerate(member_runs):
        sidecar = resolve_run_sidecar(run, root, db=db, log_mode=log_mode)
        if sidecar is None or isinstance(sidecar, Unresolvable):
            reason = "no sidecar was recorded" if sidecar is None else sidecar.reason
            if index < len(member_runs) - 1:
                _log.warning("older member run %s has no recoverable sidecar (%s); skipped", _run_id(run), reason)
                continue
            # A sidecar that is still on disk but no longer matches its recorded sha is used
            # as it stands, and the mismatch is logged so the status is visibly unverified.
            live = Path(_attr(run, "sidecar_path") or "")
            if isinstance(sidecar, Unresolvable) and live.is_file():
                from bathos.sidecar import parse_sidecar

                _log.warning("latest run %s: sidecar changed since the run (%s); using the live file, unverified", _run_id(run), reason)
                latest_sidecar = parse_sidecar(live)
                continue
            raise StepBackInvalidSchemaError(
                f"latest run {_run_id(run)} has no recoverable sidecar ({reason}); "
                "triggers and reviews need the current pre-registration"
            )
        if index == len(member_runs) - 1:
            latest_sidecar = sidecar
    if latest_sidecar is None:
        return None
    benchmark: dict[str, Any] = {}
    if latest_sidecar.metric:
        benchmark["metric"] = latest_sidecar.metric
    if latest_sidecar.regression_threshold:
        benchmark["regression_threshold"] = latest_sidecar.regression_threshold
    return {
        "result_schema": dict(latest_sidecar.result_schema),
        "benchmark": benchmark,
        "stepback": dict(latest_sidecar.stepback),
    }


def member_runs_chronological(con: Any, members: list[str], cat_dir: Path) -> list[Any]:
    """Fetch campaign member runs ordered by recorded time (ties broken by id).

    Trigger logic reads the last element as the latest run, so the order must be
    chronological, not the UUID order the membership lookup returns.
    """
    if not members:
        return []
    raw_runs = fetch_member_runs(con, members, cat_dir, log_mode=is_log_mode(cat_dir))
    if isinstance(raw_runs, dict):
        absent = [rid for rid, r in raw_runs.items() if r is None]
        if absent:
            raise StepBackInvalidSchemaError(
                f"campaign member run(s) {', '.join(absent)} are not in the catalog; cannot review or trigger on a partial campaign"
            )
    runs = list(raw_runs.values()) if isinstance(raw_runs, dict) else list(raw_runs)
    runs = [r for r in runs if r is not None]
    ids = [rid for rid in (_run_id(r) for r in runs) if rid]
    # A run that already carries its recorded time keeps it; the database fills the rest.
    stamps: dict[str, datetime] = {}
    for r in runs:
        parsed = _as_utc(_attr(r, "timestamp") or _attr(r, "started_at"))
        rid = _run_id(r)
        if parsed is not None and rid:
            stamps[rid] = parsed
    stamps.update(_run_timestamps(con, [rid for rid in ids if rid not in stamps], cat_dir))
    unstamped = [rid for rid in ids if rid not in stamps]
    if unstamped:
        raise StepBackInvalidSchemaError(
            f"run(s) {', '.join(unstamped)} have no recorded timestamp; cannot order the campaign's runs"
        )
    return sorted(runs, key=lambda r: (stamps.get(_run_id(r) or "", _EPOCH), _run_id(r) or ""))


def _check_canonical_rubric(rubric_id: str | None) -> None:
    """Accept only the bundled canonical rubric.

    A rubric_id is an identifier, never a filesystem path: a caller-supplied file
    could carry its own dimension weights and so set its own verdict.
    """
    if rubric_id is None or not str(rubric_id).strip():
        return
    canonical_id = load_rubric()[0].get("id", "stepback_v1")
    if str(rubric_id).strip() != canonical_id:
        raise StepBackInvalidSchemaError(
            f"Unknown rubric '{rubric_id}': only the canonical rubric '{canonical_id}' is accepted"
        )


def compute_input_snapshot(
    campaign: Any,
    member_runs: list[Any],
    workspace_root: Path | None = None,
) -> tuple[str, str]:
    """Compute cryptographic input snapshot JSON and SHA-256 hash."""
    run_ids: list[str] = []
    latest_run_sha = ""
    sidecar_shas: dict[str, str] = {}
    git_head = ""

    for r in member_runs:
        rid = None
        git_sha = None
        if isinstance(r, dict):
            rid = r.get("id") or r.get("run_id") or r.get("uuid")
            git_sha = r.get("git_commit") or r.get("git_sha")
        else:
            rid = getattr(r, "id", None) or getattr(r, "run_id", None) or getattr(r, "uuid", None)
            git_sha = getattr(r, "git_commit", None) or getattr(r, "git_sha", None)
        if rid:
            run_ids.append(str(rid))
        if git_sha:
            git_head = str(git_sha)
        # Bind sidecar content so editing a member sidecar changes the snapshot (spec 7.1).
        sc_sha = _attr(r, "sidecar_sha256")
        if rid and sc_sha:
            sidecar_shas[str(rid)] = str(sc_sha)

    if run_ids:
        latest_run_sha = hashlib.sha256(run_ids[-1].encode()).hexdigest()

    if not git_head and workspace_root is not None:
        try:
            ws_git = Path(workspace_root) / ".git"
            git_dir = ws_git
            if ws_git.is_file():
                txt = ws_git.read_text().strip()
                if txt.startswith("gitdir:"):
                    git_dir = Path(txt.split(":", 1)[1].strip())
                    if not git_dir.is_absolute():
                        git_dir = (Path(workspace_root) / git_dir).resolve()

            head_file = git_dir / "HEAD"
            if head_file.is_file():
                content = head_file.read_text().strip()
                if content.startswith("ref: "):
                    ref_rel = content[5:].strip()
                    ref_path = git_dir / ref_rel
                    if not ref_path.is_file() and (git_dir / "commondir").is_file():
                        common_rel = (git_dir / "commondir").read_text().strip()
                        common_dir = (git_dir / common_rel).resolve()
                        ref_path = common_dir / ref_rel
                    if ref_path.is_file():
                        git_head = ref_path.read_text().strip()
                else:
                    git_head = content
        except Exception as exc:
            logger.debug("Could not resolve git HEAD from %s: %s", git_dir, exc)

    snapshot_data = {
        "campaign_id": getattr(campaign, "id", getattr(campaign, "campaign_id", str(campaign))),
        "evaluated_run_ids": sorted(run_ids),
        "latest_run_sha": latest_run_sha,
        "sidecar_shas": sidecar_shas,
        "git_head_commit": git_head,
    }
    canonical_json = json.dumps(snapshot_data, sort_keys=True)
    snapshot_sha = hashlib.sha256(canonical_json.encode()).hexdigest()
    return canonical_json, snapshot_sha


def get_stepback_status(
    campaign_id: str,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    verbose: bool = False,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Query current step-back review and escalation status for a campaign."""
    from bathos.direction import build_direction_context_for_campaign
    from bathos.stepback.rubrics import evaluate_direction_rubric_checks

    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    ws_root = (
        Path(workspace_root).expanduser().resolve()
        if workspace_root is not None and str(workspace_root).strip()
        else None
    )
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
        if camp is None:
            raise CampaignError(f"Campaign not found: {campaign_id}")

        full_id = camp.id
        state = get_escalation_state(full_id, catalog_dir=cat_dir, db=con)
        reviews = [
            r
            for r in list_reviews(catalog_dir=cat_dir, workspace_root=ws_root)
            if r.campaign_id == full_id
        ]

        members = union_campaign_member_ids(con, full_id, cat_dir)
        member_runs = member_runs_chronological(con, members, cat_dir)

        escalations = list_escalations(campaign_id=full_id, catalog_dir=cat_dir, db=con)
        snoozed_map: dict[str, dict[str, Any]] = {}
        for esc in escalations:
            if esc.status == "snoozed" and esc.trigger_name:
                snoozed_map[esc.trigger_name] = dict(esc.metadata)
        setattr(state, "snoozed_triggers", snoozed_map)

        # Status must stay inspectable even when a sidecar cannot be verified: report the hold
        # and mark the metric-dependent triggers unavailable, instead of failing the campaign.
        unverifiable_reason: str | None = None
        try:
            sidecar = member_sidecar(
                member_runs, workspace_root=ws_root, db=con, log_mode=is_log_mode(cat_dir)
            )
        except StepBackInvalidSchemaError as exc:
            sidecar, unverifiable_reason = None, str(exc)
        direction_ctx = build_direction_context_for_campaign(
            camp, member_runs, catalog_dir=cat_dir, workspace_root=ws_root, db=con
        )
        triggers_res = evaluate_all_triggers(
            camp,
            member_runs,
            state=state,
            sidecar=sidecar,
            snoozed_triggers=snoozed_map,
            direction_context=direction_ctx,
        )

        latest_rec = reviews[-1].recommendation if reviews else None
        res: dict[str, Any] = {
            "ok": True,
            "campaign_id": full_id,
            "escalation_level": state.current_level,
            "hold_active": state.current_level >= 2,
            "active_triggers": triggers_res.get("active_triggers", []),
            "snoozed_triggers": triggers_res.get("snoozed_triggers", []),
            "review_count": len(reviews),
            "latest_recommendation": latest_rec,
            "epoch": state.review_epoch,
            "sidecar_verified": unverifiable_reason is None,
            "unverifiable_reason": unverifiable_reason,
            # Triggers that read the declared metric cannot run without a verified sidecar.
            "triggers_unavailable": ["near_bound", "metric_plateau"] if unverifiable_reason else [],
            "direction": direction_ctx,
            "direction_rubric": evaluate_direction_rubric_checks(direction_ctx),
        }
        if verbose:
            res["state"] = dataclasses.asdict(state)
            res["triggers_evaluated"] = triggers_res.get("triggers_evaluated", {})
        return res
    finally:
        if owns_db and con is not None:
            con.close()


def _resolve_ws(workspace_root: Path | str | None) -> Path | None:
    """Normalise an optional workspace root (blank counts as unset)."""
    if workspace_root is None or not str(workspace_root).strip():
        return None
    return Path(workspace_root).expanduser().resolve()


def _persist_escalation(
    esc_rec: EscalationRecord,
    cat_dir: Path,
    db: Any | None = None,
) -> None:
    """Save a new escalation record, then mark the campaign's earlier active ones superseded.

    The replacing record is written first, so an interrupted run never leaves a campaign
    without an active record.
    """
    save_escalation_cool(esc_rec, cat_dir)
    try:
        supersede_active_escalations(esc_rec.campaign_id, esc_rec.escalation_id, cat_dir, db=db)
    except Exception as exc:  # the transition itself is already persisted
        logger.warning(
            "Could not mark superseded escalations for %s: %s", esc_rec.campaign_id, exc
        )


def _latest_run_id(member_runs: list[Any]) -> str | None:
    return _run_id(member_runs[-1]) if member_runs else None


def _hold_condition(eval_res: dict[str, Any], active: list[str]) -> str | None:
    """Why a Level 1 warning has earned a Level 2 hold, if it has (spec 9.1 / D1).

    A hold needs a multi-trigger warning or a repeated-marginal streak of three or more.
    """
    if len(active) >= 2:
        return f"multiple triggers active ({', '.join(active)})"
    marginal = (eval_res.get("triggers_evaluated") or {}).get("repeated_marginal") or {}
    if marginal.get("fired") and int(marginal.get("streak") or 0) >= 3:
        return f"repeated_marginal streak of {int(marginal['streak'])}"
    return None


def run_stepback_triggers(
    campaign_id: str,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    window: int = 5,
    dry_run: bool = False,
    workspace_root: Path | str | None = None,
    *,
    proposed_tasks: int | list[Any] | str | None = None,
    require_sidecar: bool = True,
) -> dict[str, Any]:
    """Evaluate event triggers for a campaign, report them, and escalate (Decision D1).

    Escalation is advisory and non-blocking: when triggers fire at Level 0 the campaign moves
    to Level 1; a Level 1 campaign whose triggers persist into a *new* run, with multiple
    triggers active or a repeated-marginal streak of three, moves to Level 2. Re-evaluating
    without a new run is idempotent. Levels 2 and 3 are never changed here. `dry_run` evaluates
    only. `proposed_tasks` is the array/batch size being launched (feeds the scale-up trigger).
    `require_sidecar=False` evaluates the triggers that need no declared metric when the latest
    run's pre-registration cannot be recovered, instead of failing.
    """
    from bathos.direction import build_direction_context_for_campaign

    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    ws_root = _resolve_ws(workspace_root)
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
        if camp is None:
            raise CampaignError(f"Campaign not found: {campaign_id}")

        full_id = camp.id
        state = get_escalation_state(full_id, catalog_dir=cat_dir, db=con)
        members = union_campaign_member_ids(con, full_id, cat_dir)
        member_runs = member_runs_chronological(con, members, cat_dir)

        escalations = list_escalations(campaign_id=full_id, catalog_dir=cat_dir, db=con)
        snoozed_map: dict[str, dict[str, Any]] = {}
        for esc in escalations:
            if esc.status == "snoozed" and esc.trigger_name:
                snoozed_map[esc.trigger_name] = dict(esc.metadata)
        setattr(state, "snoozed_triggers", snoozed_map)

        direction_ctx = build_direction_context_for_campaign(
            camp, member_runs, catalog_dir=cat_dir, workspace_root=ws_root, db=con
        )
        sidecar: dict[str, Any] | None
        try:
            sidecar = member_sidecar(
                member_runs, workspace_root=ws_root, db=con, log_mode=is_log_mode(cat_dir)
            )
        except StepBackInvalidSchemaError as exc:
            if require_sidecar:
                raise
            sidecar = None
            _log.info("step-back triggers for %s run without a verified sidecar: %s", full_id, exc)
        eval_res = evaluate_all_triggers(
            camp,
            member_runs,
            state=state,
            sidecar=sidecar,
            window_size=window,
            proposed_tasks=proposed_tasks,
            snoozed_triggers=snoozed_map,
            direction_context=direction_ctx,
        )
        active = list(eval_res.get("active_triggers", []))
        fired = len(active) > 0
        latest_run_id = _latest_run_id(member_runs)
        previous_level = state.current_level
        new_escalation_id: str | None = None

        codepath = getattr(cisternal, "codepath", None)
        if callable(codepath):
            codepath(
                "stepback.trigger.evaluated",
                regime="fired" if fired else "quiet",
                guard_class="none",
            )

        if fired and not dry_run and previous_level in (0, 1):
            active_rec = next(
                (e for e in escalations if e.escalation_id == state.active_escalation_id), None
            )
            target_level = 0
            reason = ""
            if previous_level == 0:
                target_level = 1
                reason = f"Event triggers fired: {', '.join(active)}"
                codepath = getattr(cisternal, "codepath", None)
                if callable(codepath):
                    codepath(
                        "stepback.trigger.escalate_l0_to_l1",
                        regime="advisory_warning",
                        guard_class="none",
                    )
            else:
                hold_reason = _hold_condition(eval_res, active)
                seen_run = (active_rec.metadata or {}).get("latest_run_id") if active_rec else None
                if hold_reason and latest_run_id and latest_run_id != seen_run:
                    target_level = 2
                    reason = f"Event triggers persisted into a new run: {hold_reason}"
                    codepath = getattr(cisternal, "codepath", None)
                    if callable(codepath):
                        codepath(
                            "stepback.trigger.escalate_l1_to_l2",
                            regime="streak_or_multi_trigger",
                            guard_class="none",
                        )
            if target_level:
                _, esc_rec = transition_escalation(
                    state,
                    target_level=target_level,
                    reason=reason,
                    opened_by_kind="system",
                    metadata={
                        "active_triggers": list(active),
                        "latest_run_id": latest_run_id,
                        "run_count": len(member_runs),
                        "source": "run_stepback_triggers",
                    },
                )
                esc_rec.project_slug = camp.project_slug or ""
                if len(active) == 1:
                    esc_rec.trigger_name = active[0]
                _persist_escalation(esc_rec, cat_dir, db=con)
                new_escalation_id = esc_rec.escalation_id

        return {
            "ok": True,
            "campaign_id": full_id,
            "triggers_evaluated": eval_res.get("triggers_evaluated", {}),
            "active_triggers": active,
            "snoozed_triggers": eval_res.get("snoozed_triggers", []),
            "fired": fired,
            "dry_run": bool(dry_run),
            "previous_level": previous_level,
            "escalation_level": state.current_level,
            "escalated": state.current_level != previous_level,
            "escalation_id": new_escalation_id,
            "latest_run_id": latest_run_id,
            "sidecar_verified": sidecar is not None,
            "advisory": get_execution_advisory(full_id, state),
        }
    finally:
        if owns_db and con is not None:
            con.close()


# Blind-reviewer mode chosen per fired trigger (spec 261027 section 7.2 cognitive modes).
_TRIGGER_REVIEW_MODE = {
    "repeated_marginal": "so_what",
    "metric_plateau": "so_what",
    "no_decision_change": "so_what",
    "near_bound": "steelman",
    "entropy_collapse": "outsider",
    "threshold_edit": "pre_mortem",
    "scale_up": "pre_mortem",
    "campaign_staleness": "advisor_convo",
    "grind_no_hypothesis": "advisor_convo",
}
_DISPATCH_PATHS = frozenset({"auto", "rubric", "open_analysis", "hybrid"})


def select_reviewer_mode(mode: str, active_triggers: list[str], level: int) -> tuple[str, str]:
    """Pick the blind reviewer mode for a dispatch: returns (reviewer_mode, review_path).

    `auto`: nothing fired -> the scored rubric (Path A); a hold or several triggers -> hybrid
    (rubric plus open analysis); one trigger -> the cognitive mode that probes it (Path B).
    An explicit mode is honoured: a path name selects that path, a cognitive mode selects Path B.
    """
    wanted = (mode or "auto").strip().lower()
    if wanted not in _DISPATCH_PATHS:
        try:
            return OpenAnalysisMode.normalize(wanted).value, "open_analysis"
        except ValueError:
            raise StepBackInvalidSchemaError(
                f"Unknown reviewer mode '{mode}'; expected one of "
                f"{sorted(_DISPATCH_PATHS | {m.value for m in OpenAnalysisMode})}"
            ) from None
    if wanted != "auto":
        return wanted, wanted
    if not active_triggers and level < 2:
        return "rubric", "rubric"
    if level >= 2 or len(active_triggers) >= 2:
        return "hybrid", "hybrid"
    return _TRIGGER_REVIEW_MODE.get(active_triggers[0], "advisor_convo"), "open_analysis"


def dispatch_stepback_run(
    campaign_id: str,
    *,
    mode: str = "auto",
    reviewer_id: str | None = None,
    window: int = 5,
    dry_run: bool = False,
    workspace_root: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    json_format: bool = False,
    db: Any | None = None,
    proposed_tasks: int | list[Any] | str | None = None,
) -> dict[str, Any]:
    """Orchestrate a step-back run: evaluate triggers, pick a blind reviewer, mint a ticket.

    Unlike `run_stepback_triggers` (pure evaluation plus escalation), this selects the blind
    reviewer mode and mints a server-side dispatch ticket (`dispatch_ticket_id`, server-UTC
    `dispatched_at`, `reviewer_mode`, `reviewer_id`) persisted in the stepback cool tier. A
    review recorded against the ticket inherits the server's `dispatched_at` and reviewer
    attribution, so the client cannot back-date or re-attribute it. The trigger keys
    (`fired`, `active_triggers`, ...) are preserved for existing callers. `dry_run` evaluates and
    selects a mode but mints nothing.
    """
    if reviewer_id is not None and not str(reviewer_id).strip():
        raise StepBackInvalidSchemaError("Reviewer identity cannot be empty or whitespace")
    cat_dir = Path(catalog_dir) if catalog_dir is not None else None
    res = run_stepback_triggers(
        campaign_id,
        catalog_dir=catalog_dir,
        db=db,
        window=window,
        dry_run=dry_run,
        workspace_root=workspace_root,
        proposed_tasks=proposed_tasks,
        # A dispatch must not be blocked by an unrecoverable sidecar: the metric-dependent
        # triggers are skipped and `sidecar_verified` says so.
        require_sidecar=False,
    )
    if cat_dir is None:
        cat_dir = Path(os.environ.get("BTH_CATALOG_DIR") or default_catalog_dir())
    reviewer_mode, review_path = select_reviewer_mode(
        mode, list(res["active_triggers"]), int(res["escalation_level"])
    )
    res["reviewer_mode"] = reviewer_mode
    res["review_path"] = review_path
    res["dispatch_ticket_id"] = None
    res["dispatched_at"] = None
    res["reviewer_id"] = reviewer_id.strip() if reviewer_id else None
    res["blind"] = {
        "primary_records_only": True,
        "citable_run_ids": _citable_run_ids(res["campaign_id"], cat_dir, db),
        "note": "Cite run:<id> records; the doing agent's summaries are withheld (spec 261027 8.1).",
    }
    if not dry_run:
        camp_slug = _campaign_slug(res["campaign_id"], cat_dir, db)
        ticket = DispatchTicket(
            ticket_id=f"disp_{os.urandom(6).hex()}",
            campaign_id=res["campaign_id"],
            project_slug=camp_slug,
            dispatched_at=datetime.now(UTC).isoformat(),
            reviewer_mode=reviewer_mode,
            reviewer_id=res["reviewer_id"],
            review_path=review_path,
            active_triggers=list(res["active_triggers"]),
            metadata={"escalation_level": res["escalation_level"], "window": window},
        )
        save_dispatch_ticket(ticket, cat_dir)
        res["dispatch_ticket_id"] = ticket.ticket_id
        res["dispatched_at"] = ticket.dispatched_at
        codepath = getattr(cisternal, "codepath", None)
        if callable(codepath):
            codepath(
                "stepback.dispatch.ticket_minted",
                regime=review_path,
                guard_class="none",
            )
    if json_format:
        res["json"] = json.dumps(res, sort_keys=True, default=str)
    return res


def _campaign_slug(campaign_id: str, cat_dir: Path, db: Any | None) -> str:
    cat, con, owns_db = resolve_catalog_and_db(cat_dir, db, read_only=True)
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat)
        return (getattr(camp, "project_slug", "") or "") if camp is not None else ""
    finally:
        if owns_db and con is not None:
            con.close()


def _citable_run_ids(campaign_id: str, cat_dir: Path, db: Any | None) -> list[str]:
    cat, con, owns_db = resolve_catalog_and_db(cat_dir, db, read_only=True)
    try:
        return list(union_campaign_member_ids(con, campaign_id, cat))
    except Exception as exc:
        _log.debug("could not list citable runs for %s: %s", campaign_id, exc)
        return []
    finally:
        if owns_db and con is not None:
            con.close()


def _resolve_snooze_caps(
    camp_mode: str = "exploration",
    cwd: Path | str | None = None,
) -> tuple[int, float]:
    """Resolve per-project [stepback] snooze caps from .bth.toml if present.

    Defaults:
    - Exploratory campaigns: max_snooze_runs = 10, max_snooze_hours = 72.0
    - Confirmatory / sequential campaigns: confirmatory_max_snooze_runs = 3, max_snooze_hours = 72.0
    """
    max_runs = 3 if str(camp_mode).lower() in ("confirmation", "sequential") else 10
    max_hours = 72.0

    search_root = Path(cwd) if cwd is not None else Path(os.environ.get("BTH_WORKSPACE_ROOT", Path.cwd()))
    bth_toml = search_root / ".bth.toml"
    if bth_toml.is_file():
        try:
            import tomllib

            data = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
            sb_cfg = data.get("stepback", {})
            if isinstance(sb_cfg, dict):
                if str(camp_mode).lower() in ("confirmation", "sequential"):
                    if "confirmatory_max_snooze_runs" in sb_cfg:
                        max_runs = int(sb_cfg["confirmatory_max_snooze_runs"])
                    elif "max_snooze_runs" in sb_cfg:
                        max_runs = int(sb_cfg["max_snooze_runs"])
                elif "max_snooze_runs" in sb_cfg:
                    max_runs = int(sb_cfg["max_snooze_runs"])
                if "max_snooze_hours" in sb_cfg:
                    max_hours = float(sb_cfg["max_snooze_hours"])
        except Exception as exc:
            logger.debug("Could not read [stepback] snooze caps from %s: %s", bth_toml, exc)

    return max(1, min(max_runs, 10)), max(0.1, min(max_hours, 72.0))


def snooze_stepback_trigger(
    campaign_id: str,
    trigger_name: str,
    runs_window: int = 5,
    epoch_hours: int | float = 24.0,
    rationale: str = "",
    reviewer_id: str | None = None,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    cwd: Path | str | None = None,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Snooze/acknowledge a step-back trigger for a bounded run and epoch window.

    Strict Refusal:
    - Attempting to snooze Level 3 or a Human Chair escalation raises StepBackAgentOverrideRefusedError.
    - Rationale is required and must be non-empty.
    - Window is clamped by mode and per-project .bth.toml [stepback] caps (default max 3 runs on
      confirmation/sequential campaigns, max 10 runs on exploratory campaigns, <= 72 hours).

    The cool-tier record is authoritative. The warm database row is written only outside log
    mode, through a writable connection (log mode folds the cool record in with
    `ingest_stepback_fragments` on its own schedule, and the log-mode handle is read-only).
    `workspace_root` locates the `.bth.toml` caps; `cwd` is its legacy spelling.
    """
    if not rationale or not rationale.strip():
        raise StepBackInvalidSchemaError("Rationale is required to snooze a step-back trigger")

    clean_trigger = trigger_name.strip().lower()
    if clean_trigger in ("level_3", "l3", "chair", "human_chair"):
        codepath = getattr(cisternal, "codepath", None)
        if callable(codepath):
            codepath(
                "stepback.snooze.l3_trigger_refused",
                regime="l3_snooze_refused",
                guard_class="invariant",
            )
        raise StepBackAgentOverrideRefusedError("Cannot snooze Level 3 Human Chair escalations")

    cap_root = workspace_root if workspace_root is not None and str(workspace_root).strip() else cwd
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
        if camp is None:
            raise CampaignError(f"Campaign not found: {campaign_id}")
        full_id = camp.id

        max_runs_cap, max_hours_cap = _resolve_snooze_caps(getattr(camp, "mode", "exploration"), cwd=cap_root)
        runs_window = max(1, min(int(runs_window), max_runs_cap))
        epoch_hours = max(0.1, min(float(epoch_hours), max_hours_cap))

        state = get_escalation_state(full_id, catalog_dir=cat_dir, db=con)
        if state.current_level == 3:
            codepath = getattr(cisternal, "codepath", None)
            if callable(codepath):
                codepath(
                    "stepback.snooze.l3_level_refused",
                    regime="l3_snooze_refused",
                    guard_class="invariant",
                )
            raise StepBackAgentOverrideRefusedError("Cannot snooze Level 3 Human Chair escalations")

        cool_escs = list_escalations(campaign_id=full_id, catalog_dir=cat_dir)
        if any(e.level == 3 and e.status == "active" for e in cool_escs):
            codepath = getattr(cisternal, "codepath", None)
            if callable(codepath):
                codepath(
                    "stepback.snooze.l3_active_refused",
                    regime="l3_snooze_refused",
                    guard_class="invariant",
                )
            raise StepBackAgentOverrideRefusedError("Cannot snooze Level 3 Human Chair escalations")

        members = union_campaign_member_ids(con, full_id, cat_dir)
        current_run_count = len(members)

        now = datetime.now(UTC)
        now_iso = now.isoformat()
        target_runs = current_run_count + runs_window
        target_epoch = (now + timedelta(hours=epoch_hours)).isoformat()

        esc_id = f"esc_{os.urandom(6).hex()}"
        esc_rec = EscalationRecord(
            escalation_id=esc_id,
            campaign_id=full_id,
            project_slug=camp.project_slug,
            level=0,
            status="snoozed",
            opened_at=now_iso,
            opened_by_kind="reviewer",
            trigger_name=trigger_name.strip(),
            trigger_reason=f"Snoozed trigger '{trigger_name.strip()}' for {runs_window} runs / {epoch_hours}h: {rationale.strip()}",
            resolution_note=rationale.strip(),
            review_epoch=state.review_epoch,
            pivot_anchor_run_id=state.pivot_anchor_run_id,
            metadata={
                "snooze_trigger_name": trigger_name.strip(),
                "snooze_runs_window": runs_window,
                "snooze_epoch_hours": epoch_hours,
                "snooze_start_runs": current_run_count,
                "snooze_until_runs": target_runs,
                "snooze_until_epoch": target_epoch,
                "snoozed_by": reviewer_id or "reviewer",
                "rationale": rationale.strip(),
            },
        )
        save_escalation_cool(esc_rec, cat_dir)

        log_mode = is_log_mode(cat_dir)
        codepath = getattr(cisternal, "codepath", None)
        if callable(codepath):
            codepath(
                "stepback.snooze.persist",
                regime="log_mode_cool_only" if log_mode else "writable_warm_ingest",
                guard_class="none",
            )
    finally:
        # The read handle must be released before a writer can open the same database file.
        if owns_db and con is not None:
            con.close()

    if not log_mode:
        _ingest_snooze_to_warm(cat_dir, full_id, db if not owns_db else None)

    # Emit telemetry event
    try:
        from bathos.telemetry import event

        event(
            "stepback.trigger_snoozed",
            campaign_id=full_id,
            trigger_name=trigger_name.strip(),
            runs_window=runs_window,
            epoch_hours=epoch_hours,
            rationale=rationale.strip(),
            reviewer_id=reviewer_id,
        )
    except Exception:  # noqa: S110  # fail-open telemetry emission; logging may recurse via root handler
        pass

    return {
        "ok": True,
        "campaign_id": full_id,
        "escalation_id": esc_id,
        "status": "snoozed",
        "trigger_name": trigger_name.strip(),
        "runs_window": runs_window,
        "epoch_hours": epoch_hours,
        "snooze_until_runs": target_runs,
        "snooze_until_epoch": target_epoch,
        "rationale": rationale.strip(),
    }


def _ingest_snooze_to_warm(cat_dir: Path, campaign_id: str, caller_db: Any | None) -> None:
    """Fold the freshly written cool snooze record into the warm database (legacy mode only).

    Uses the caller's connection when one was handed in, otherwise a writable catalog
    connection (`read_only=False`); a missing warm database is normal (cool tier only). A
    failed warm write is logged, never hidden: the cool record is already authoritative.
    """
    wcon = caller_db
    owns_writer = False
    try:
        if wcon is None:
            wcon = connect_catalog_db(cat_dir, read_only=False)
            owns_writer = wcon is not None
        if wcon is None:
            return
        ingest_stepback_fragments(wcon, cat_dir)
    except Exception as exc:
        logger.warning(
            "Snooze for %s is recorded in the cool tier but the warm table write failed: %s",
            campaign_id,
            exc,
        )
    finally:
        if owns_writer and wcon is not None:
            wcon.close()


def _citation_floor_applies(member_runs: list[Any], strict_evidence: bool) -> bool:
    """Evidence and rationale checks bind whenever the campaign has runs to cite."""
    return bool(strict_evidence) and len(member_runs) >= 1


def _clean_rationales(
    rationales: dict[str, str] | None,
    scores: dict[str, int] | None,
) -> dict[str, str]:
    """Normalise per-dimension rationales; they may only name dimensions that were scored."""
    if rationales is None:
        return {}
    if not isinstance(rationales, dict):
        raise StepBackInvalidSchemaError("rationales must map each rubric dimension to its rationale text")
    cleaned = {str(k).strip(): str(v).strip() for k, v in rationales.items() if v is not None}
    unknown = sorted(k for k in cleaned if scores is not None and k not in scores)
    if unknown:
        raise StepBackInvalidSchemaError(
            f"rationales name dimension(s) that were not scored: {', '.join(unknown)}"
        )
    return cleaned


def _require_path_a_rationales(scores: dict[str, int], rationales: dict[str, str]) -> None:
    """Path A must justify every scored dimension in the reviewer's own words (spec 2.2)."""
    missing = sorted(dim for dim in scores if not rationales.get(str(dim), "").strip())
    if missing:
        raise StepBackInsufficientEvidenceError(
            "Path A rubric review requires a non-empty rationale for every scored dimension; "
            f"missing: {', '.join(missing)}"
        )


def _bind_dispatch_ticket(
    dispatch_ticket_id: str | None,
    full_id: str,
    cat_dir: Path,
    reviewer_id: str | None,
) -> DispatchTicket | None:
    """Resolve the server-minted ticket a review claims, refusing a foreign or spent one."""
    if not dispatch_ticket_id or not str(dispatch_ticket_id).strip():
        return None
    ticket = get_dispatch_ticket(str(dispatch_ticket_id), catalog_dir=cat_dir)
    if ticket is None:
        raise StepBackInvalidSchemaError(f"Unknown dispatch ticket: {dispatch_ticket_id}")
    if ticket.campaign_id != full_id:
        raise StepBackInvalidSchemaError(
            f"Dispatch ticket {ticket.ticket_id} was minted for campaign {ticket.campaign_id}, not {full_id}"
        )
    if ticket.status != "open":
        raise StepBackInvalidSchemaError(
            f"Dispatch ticket {ticket.ticket_id} was already used by review {ticket.consumed_by_review_id}"
        )
    if ticket.reviewer_id and reviewer_id and ticket.reviewer_id != reviewer_id:
        raise StepBackInvalidSchemaError(
            f"Dispatch ticket {ticket.ticket_id} was minted for reviewer '{ticket.reviewer_id}', "
            f"not '{reviewer_id}'"
        )
    return ticket


def record_stepback_review(
    campaign_id: str,
    path_kind: str = "rubric",
    rubric_id: str | None = None,
    scores: dict[str, int] | None = None,
    mode: str | None = None,
    narrative: dict[str, str] | None = None,
    evidence: list[str] | None = None,
    reviewer_id: str | None = None,
    reviewer_kind: str = "agent",
    recommendation: str | None = None,
    dissents: list[dict[str, Any]] | None = None,
    input_snapshot_sha256: str | None = None,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    dispatched_at: str | None = None,
    force_agent: bool = False,
    rationales: dict[str, str] | None = None,
    dispatch_ticket_id: str | None = None,
    strict_evidence: bool = True,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Execute and record a full step-back review.

    `force_agent` marks the call as coming from an agent surface (the FastMCP tools) regardless
    of environment variables, so the caller cannot claim a human reviewer or lift a hold.

    Anti-gaming (spec 261027 section 2.2): whenever the campaign has at least one member run,
    every path (rubric, open_analysis, hybrid) must cite >= 2 valid campaign records, and Path A
    must give a non-empty rationale for each scored dimension (`rationales`, stored in
    `ReviewRubricScore.rationale` form under `metadata["rubric_dimension_scores"]`).
    `strict_evidence=False` is an internal override for zero-run synthetic fixtures; it is never
    exposed on MCP. `dispatched_at` is accepted for compatibility but never trusted: the
    timestamp and the reviewer attribution come from the server-minted `dispatch_ticket_id`
    (no ticket means `dispatched_at` stays unset). On `PIVOT` the review anchors the campaign at
    its latest member run (`pivot_anchor_run_id`) and bumps the review epoch.
    """
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    ws_root = _resolve_ws(workspace_root)
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
        if camp is None:
            raise CampaignError(f"Campaign not found: {campaign_id}")

        full_id = camp.id
        project_slug = camp.project_slug or "default"
        state = get_escalation_state(full_id, catalog_dir=cat_dir, db=con)

        members = union_campaign_member_ids(con, full_id, cat_dir)
        member_runs = member_runs_chronological(con, members, cat_dir)

        if reviewer_id is not None and not str(reviewer_id).strip():
            raise StepBackInvalidSchemaError("Reviewer identity cannot be empty or whitespace")
        ticket = _bind_dispatch_ticket(
            dispatch_ticket_id, full_id, cat_dir, reviewer_id.strip() if reviewer_id else None
        )
        if ticket is not None and ticket.reviewer_id:
            # The server's attribution wins over whatever the client says.
            reviewer_id = ticket.reviewer_id
        # An agent session cannot file its review as human, whatever the caller claims.
        agent_mode = force_agent or is_agent_environment()
        if agent_mode:
            reviewer_kind = "agent"

        eff_reviewer = reviewer_id or os.environ.get("AGENT_NAME") or os.environ.get("USER") or "reviewer"
        is_indep = check_reviewer_independence(
            eff_reviewer, camp, member_runs, raise_on_conflict=True
        )

        enforce_evidence = _citation_floor_applies(member_runs, strict_evidence)
        final_composite: float | None = None
        final_rec: str = ""
        esc_level: int = 0
        rubric_meta_id: str | None = None
        rubric_version: str | None = None
        rubric_sha: str | None = None
        rubric_scores_dict: dict[str, float | int] = {}
        rubric_scores_int: dict[str, int] = {}
        rubric_details: list[ReviewRubricScore] = []
        open_analysis_obj: OpenAnalysis | None = None

        norm_path_kind = str(path_kind).lower().strip()
        if norm_path_kind in ("rubric", "path_a", "hybrid"):
            if not scores:
                raise StepBackInvalidSchemaError(
                    f"Scores dictionary is required for {'hybrid' if norm_path_kind == 'hybrid' else 'Path A rubric'} evaluation"
                )
            _check_canonical_rubric(rubric_id)
            rubric_scores_int = {}
            for k, v in scores.items():
                if isinstance(v, bool) or not isinstance(v, int):
                    raise StepBackInvalidSchemaError(
                        f"Dimension '{k}' score must be integer, got: {v}"
                    )
                rubric_scores_int[str(k)] = v
            rubric_scores_dict = dict(rubric_scores_int)
            clean_rationales = _clean_rationales(rationales, rubric_scores_int)
            composite, calc_rec, calc_lvl, r_sha = evaluate_rubric(rubric_scores_dict)
            final_composite = composite
            rubric_dict, _ = load_rubric()
            rubric_meta_id = rubric_dict.get("id", "stepback_v1")
            rubric_version = rubric_dict.get("version", "1.0.0")
            rubric_sha = r_sha
            rubric_details = [
                ReviewRubricScore(
                    dimension_id=dim,
                    score=int(val),
                    rationale=clean_rationales.get(dim, ""),
                )
                for dim, val in rubric_scores_dict.items()
            ]
        elif rationales:
            raise StepBackInvalidSchemaError("rationales apply to rubric scores; Path B has no scored dimensions")

        if norm_path_kind in ("rubric", "path_a"):
            if enforce_evidence:
                codepath = getattr(cisternal, "codepath", None)
                if callable(codepath):
                    codepath(
                        "stepback.record.path_a_evidence_required",
                        regime="member_runs_present",
                        guard_class="invariant",
                    )
                _require_path_a_rationales(rubric_scores_int, clean_rationales)
                validate_campaign_evidence(
                    evidence or [], camp, member_runs, min_citations=2, raise_on_invalid=True
                )
            final_rec = calc_rec
            esc_level = calc_lvl

        elif norm_path_kind in ("open_analysis", "path_b", "analysis"):
            if not recommendation:
                raise StepBackInvalidSchemaError(
                    "Recommendation parameter is strictly required for Path B open analysis"
                )
            analysis_dict = {"mode": mode, "sections": narrative or {}}
            open_analysis_obj = validate_open_analysis(analysis_dict, recommendation=recommendation)
            final_rec = str(recommendation).upper().strip()
            esc_level = _REC_LEVEL.get(final_rec, 2)

            # Validate cited evidence
            ev_list = evidence or []
            validate_campaign_evidence(
                ev_list, camp, member_runs, min_citations=2, raise_on_invalid=True
            )

        elif norm_path_kind == "hybrid":
            # The rubric and the stated recommendation both bind: the more severe level wins.
            final_rec = recommendation.upper().strip() if recommendation else calc_rec
            if final_rec not in _REC_LEVEL:
                raise StepBackInvalidSchemaError(
                    f"Unknown recommendation '{recommendation}'; must be one of {sorted(_REC_LEVEL)}"
                )
            esc_level = max(calc_lvl, _REC_LEVEL[final_rec])
            if mode or narrative:
                analysis_dict = {"mode": mode, "sections": narrative or {}}
                open_analysis_obj = validate_open_analysis(analysis_dict, recommendation=final_rec)
            # A hybrid review cannot dodge the citation floor by leaving the analysis empty.
            if enforce_evidence or mode or narrative or evidence:
                validate_campaign_evidence(
                    evidence or [], camp, member_runs, min_citations=2, raise_on_invalid=True
                )
        else:
            raise StepBackInvalidSchemaError(
                f"Unknown path_kind '{path_kind}'. Must be 'rubric', 'open_analysis', or 'hybrid'"
            )

        # Snapshot computation: a caller-supplied snapshot must match the current inputs.
        snap_json, snap_sha = compute_input_snapshot(camp, member_runs)
        if input_snapshot_sha256 and input_snapshot_sha256 != snap_sha:
            raise StepBackInvalidSchemaError(
                "input_snapshot_sha256 does not match the current campaign inputs; re-read the campaign before reviewing"
            )

        # Process dissents
        dissent_objs: list[DissentRecord] = []
        has_dissent_hold = False
        if dissents:
            for d in dissents:
                d_obj = DissentRecord(
                    dissenting_reviewer_id=d.get("dissenting_reviewer_id", "dissenter"),
                    minority_recommendation=d.get("minority_recommendation", ""),
                    minority_composite_score=d.get("minority_composite_score"),
                    dissent_summary=d.get("dissent_summary", ""),
                    cited_counter_evidence=d.get("cited_counter_evidence", []),
                    majority_rebuttal=d.get("majority_rebuttal", ""),
                )
                dissent_objs.append(d_obj)

            # Spec 8.2: a minority HOLD, ESCALATE or CONCLUDE_ABANDON forces a Level 2 Hold.
            has_dissent_hold = any(
                str(d.minority_recommendation).upper().strip() in ("HOLD", "ESCALATE", "CONCLUDE_ABANDON")
                for d in dissent_objs
            )
            if has_dissent_hold:
                esc_level = max(esc_level, 2)

        now_iso = datetime.now(UTC).isoformat()
        rev_id = f"rev_{os.urandom(6).hex()}"

        # Validate the level transition before anything is persisted: a refused
        # transition must not leave a review behind as the latest recommendation.
        # Only the human chair lowers Level 3 (spec 9.2). A review at Level 3 is recorded as
        # advice and leaves the level where it is.
        esc_rec = None
        lowers_chair_level = state.current_level == 3 and esc_level < 3
        pivot_anchor = (
            _latest_run_id(member_runs)
            if final_rec == Recommendation.PIVOT.value and not lowers_chair_level
            else None
        )
        if esc_level != state.current_level and not lowers_chair_level:
            reason = f"Step-back review recommendation {final_rec}"
            if has_dissent_hold and final_rec == "CONTINUE" and esc_level == 2:
                reason = "Minority dissent forced Level 2 Hold"
            # A review discharges a hold only when it is independent AND not filed by an
            # agent surface: the reviewer identity is caller-asserted, so under an agent
            # session only a human (TTY or chair token) can lift a Level 2 hold.
            _, esc_rec = transition_escalation(
                state,
                target_level=esc_level,
                reason=reason,
                opened_by_kind="reviewer",
                reviewer_id=eff_reviewer,
                independent_review=is_indep
                and (
                    not agent_mode
                    or (
                        state.current_level == 2
                        and esc_level < 2
                        and _hold_discharge_policy(cwd=ws_root) == "agentic"
                    )
                ),
                agent_mode=agent_mode,
                pivot_anchor_run_id=pivot_anchor,
            )
            esc_rec.project_slug = project_slug
        elif pivot_anchor:
            # A pivot at an unchanged level still re-anchors the campaign.
            _, esc_rec = transition_escalation(
                state,
                target_level=state.current_level,
                reason=f"Step-back review recommendation {final_rec} (pivot anchor)",
                opened_by_kind="reviewer",
                reviewer_id=eff_reviewer,
                agent_mode=agent_mode,
                pivot_anchor_run_id=pivot_anchor,
            )
            esc_rec.project_slug = project_slug
        if esc_rec is not None:
            esc_rec.opened_by_review_id = rev_id
        if pivot_anchor:
            codepath = getattr(cisternal, "codepath", None)
            if callable(codepath):
                codepath(
                    "stepback.record.pivot_anchor",
                    regime="review_pivot",
                    guard_class="none",
                )

        review_meta: dict[str, Any] = {}
        if rubric_details:
            review_meta["rubric_dimension_scores"] = [d.to_dict() for d in rubric_details]
            review_meta["rubric_rationales"] = {
                d.dimension_id: d.rationale for d in rubric_details if d.rationale
            }
        if pivot_anchor:
            review_meta["pivot_anchor_run_id"] = pivot_anchor
        if ticket is not None:
            review_meta["dispatch_ticket_id"] = ticket.ticket_id
            review_meta["reviewer_mode"] = ticket.reviewer_mode
        if dispatched_at and (ticket is None or str(dispatched_at) != ticket.dispatched_at):
            review_meta["client_dispatched_at_ignored"] = str(dispatched_at)
        review = StepBackReview(
            review_id=rev_id,
            campaign_id=full_id,
            project_slug=project_slug,
            created_at=now_iso,
            reviewer_id=eff_reviewer,
            reviewer_kind=reviewer_kind,
            is_independent=is_indep,
            path_kind=norm_path_kind,
            input_snapshot_sha256=snap_sha,
            input_snapshot=snap_json,
            recommendation=final_rec,
            escalation_level=esc_level,
            cited_evidence=list(evidence or []),
            rubric_id=rubric_meta_id,
            rubric_version=rubric_version,
            rubric_sha256=rubric_sha,
            rubric_scores=rubric_scores_dict,
            composite_score=final_composite,
            open_analysis=open_analysis_obj,
            dissents=dissent_objs,
            dispatched_at=ticket.dispatched_at if ticket is not None else None,
            metadata=review_meta,
        )

        save_review_cool(review, cat_dir)

        # The transition was validated above; persist it alongside the review.
        if esc_rec is not None:
            _persist_escalation(esc_rec, cat_dir, db=con)

        if ticket is not None:
            ticket.status = "consumed"
            ticket.consumed_by_review_id = rev_id
            ticket.consumed_at = now_iso
            save_dispatch_ticket(ticket, cat_dir)

        return {
            "ok": True,
            "review_id": rev_id,
            "composite_score": final_composite,
            "recommendation": final_rec,
            "escalation_level": esc_level,
            # At Level 3 a review is advice: the campaign stays where it is (spec 9.2).
            "campaign_level": state.current_level,
            "advisory_only": lowers_chair_level,
            "dispatched_at": review.dispatched_at,
            "dispatch_ticket_id": ticket.ticket_id if ticket is not None else None,
            "pivot_anchor_run_id": pivot_anchor,
        }
    finally:
        if owns_db and con is not None:
            con.close()


def escalate_stepback(
    campaign_id: str,
    target_level: int,
    reason: str,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    opened_by_kind: str = "agent",
    workspace_root: Path | str | None = None,  # noqa: ARG001 -- surface parity; escalation reads no workspace config
) -> dict[str, Any]:
    """Escalate a campaign to a target level."""
    target_level = validate_level(target_level)
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    try:
        camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
        if camp is None:
            raise CampaignError(f"Campaign not found: {campaign_id}")

        full_id = camp.id
        state = get_escalation_state(full_id, catalog_dir=cat_dir, db=con)
        prev_level = state.current_level

        # This tool only raises a level. Lowering one goes through resolve_stepback
        # (human chair or Level 2 discharge) or an independent review, never here.
        if target_level < prev_level:
            if prev_level == 3:
                raise StepBackAgentOverrideRefusedError(
                    "Level 3 can only be lowered by the human chair; escalate cannot de-escalate"
                )
            raise StepBackUnauthorizedChairError(
                "escalate cannot lower a campaign's level; use stepback resolve or an independent review"
            )

        new_state, esc_rec = transition_escalation(
            state,
            target_level=target_level,
            reason=reason,
            opened_by_kind=opened_by_kind,
        )
        esc_rec.project_slug = camp.project_slug or ""
        _persist_escalation(esc_rec, cat_dir, db=con)

        return {
            "ok": True,
            "escalation_id": esc_rec.escalation_id,
            "previous_level": prev_level,
            "current_level": target_level,
        }
    finally:
        if owns_db and con is not None:
            con.close()


def show_stepback(
    campaign_id: str | None = None,
    review_id: str | None = None,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    workspace_root: Path | str | None = None,
) -> dict[str, Any]:
    """Retrieve details for a review or all reviews in a campaign."""
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    ws_root = _resolve_ws(workspace_root)
    try:
        if review_id:
            rev = get_review(review_id, catalog_dir=cat_dir, workspace_root=ws_root, db=con)
            if rev is None:
                raise StepBackNotFoundError(f"Review not found: {review_id}")
            return {"ok": True, "review": dataclasses.asdict(rev)}

        if campaign_id:
            camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
            if camp is None:
                raise CampaignError(f"Campaign not found: {campaign_id}")
            full_id = camp.id
            reviews = [
                r
                for r in list_reviews(catalog_dir=cat_dir, workspace_root=ws_root)
                if r.campaign_id == full_id
            ]
            return {"ok": True, "reviews": [dataclasses.asdict(r) for r in reviews]}

        raise StepBackInvalidSchemaError("Either campaign_id or review_id must be provided")
    finally:
        if owns_db and con is not None:
            con.close()


_VALID_STEPBACK_LIST_STATUSES = frozenset(
    {"", "all", "active", "open", "resolved", "snoozed", "superseded"}
)


def list_stepback(
    campaign_id: str | None = None,
    *,
    status: str | None = None,
    catalog_dir: Path | str | None = None,
    workspace_root: Path | str | None = None,
    db: Any | None = None,
) -> dict[str, Any]:
    """List step-back reviews and escalations across the catalog (or one campaign).

    Optional ``status`` filters to ``active``/``open``, ``resolved``, ``snoozed``,
    ``superseded``, or ``all`` (default ``""`` returns all records).
    """
    status_norm = (status or "").strip().lower()
    if status_norm not in _VALID_STEPBACK_LIST_STATUSES:
        raise StepBackInvalidSchemaError(
            f"Invalid stepback status filter {status!r}; expected one of: "
            "all, active, open, resolved, snoozed, superseded"
        )

    ws_root = _resolve_ws(workspace_root)
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    try:
        filter_cid = campaign_id.strip() if campaign_id else None
        if filter_cid:
            camp = get_campaign(con, filter_cid, catalog_dir=cat_dir)
            if camp is not None:
                filter_cid = camp.id

        all_reviews = list_reviews(
            campaign_id=filter_cid,
            catalog_dir=cat_dir,
            workspace_root=ws_root,
            db=con,
        )
        all_escalations = list_escalations(
            campaign_id=filter_cid,
            catalog_dir=cat_dir,
            db=con,
        )

        # Compute per-campaign state for all referenced campaigns so status filtering
        # and summary reporting stay consistent with get_escalation_state().
        referenced_cids = sorted(
            {r.campaign_id for r in all_reviews} | {e.campaign_id for e in all_escalations}
        )
        states = {
            cid: get_escalation_state(cid, catalog_dir=cat_dir, db=con)
            for cid in referenced_cids
        }

        if status_norm in ("active", "open"):
            filtered_escalations = [e for e in all_escalations if e.status == "active"]
            active_cids = {e.campaign_id for e in filtered_escalations} | {
                cid for cid, st in states.items() if st.current_level > 0
            }
            filtered_reviews = [
                r
                for r in all_reviews
                if r.campaign_id in active_cids and r.escalation_level > 0
            ]
        elif status_norm == "resolved":
            filtered_escalations = [e for e in all_escalations if e.status == "resolved"]
            resolved_cids = {e.campaign_id for e in filtered_escalations}
            filtered_reviews = [
                r
                for r in all_reviews
                if r.campaign_id in resolved_cids and states[r.campaign_id].current_level == 0
            ]
        elif status_norm in ("snoozed", "superseded"):
            filtered_escalations = [e for e in all_escalations if e.status == status_norm]
            matched_cids = {e.campaign_id for e in filtered_escalations}
            filtered_reviews = [r for r in all_reviews if r.campaign_id in matched_cids]
        else:
            filtered_escalations = all_escalations
            filtered_reviews = all_reviews

        summary_cids = sorted(
            {r.campaign_id for r in filtered_reviews}
            | {e.campaign_id for e in filtered_escalations}
        )
        campaign_summaries = [
            {
                "campaign_id": cid,
                "escalation_level": states[cid].current_level,
                "status": states[cid].status,
                "active_escalation_id": states[cid].active_escalation_id,
                "active_triggers": list(states[cid].active_triggers),
                "latest_review_id": states[cid].latest_review_id,
                "latest_recommendation": states[cid].latest_recommendation,
            }
            for cid in summary_cids
        ]

        return {
            "ok": True,
            "campaign_id": filter_cid,
            "status_filter": status_norm or "all",
            "reviews": [dataclasses.asdict(r) for r in filtered_reviews],
            "escalations": [dataclasses.asdict(e) for e in filtered_escalations],
            "review_count": len(filtered_reviews),
            "escalation_count": len(filtered_escalations),
            "active_escalation_count": sum(
                1 for e in filtered_escalations if e.status == "active"
            ),
            "campaigns": campaign_summaries,
        }
    finally:
        if owns_db and con is not None:
            con.close()


def resolve_stepback(
    campaign_id: str | None = None,
    escalation_id: str | None = None,
    deescalate_to: int = 0,
    note: str = "",
    as_human_chair: bool = False,
    chair_token: str | None = None,
    interactive_tty: bool | None = None,
    catalog_dir: Path | str | None = None,
    db: Any | None = None,
    strict_agent_refusal: bool = False,
    pivot: bool = False,
    workspace_root: Path | str | None = None,  # noqa: ARG001 -- surface parity; resolution reads no workspace config
) -> dict[str, Any]:
    """Resolve or de-escalate an active campaign escalation.

    Enforces Human Chair Invariance:
    If caller is an autonomous agent or strict_agent_refusal is True,
    any attempt to resolve Level 3 fails with StepBackAgentOverrideRefusedError.

    `pivot=True` marks the resolution as a pivot: the new record anchors the campaign at its
    latest member run (`pivot_anchor_run_id`) and bumps the review epoch, so trigger windows
    restart after the pivot (spec 9.3). Escalations replaced by the resolution record are
    marked `superseded`.
    """
    deescalate_to = validate_level(deescalate_to)
    cat_dir, con, owns_db = resolve_catalog_and_db(catalog_dir, db, read_only=True)
    try:
        camp_full_id: str | None = None
        target_esc: EscalationRecord | None = None
        camp: Any | None = None

        if escalation_id:
            target_esc = get_escalation(escalation_id, catalog_dir=cat_dir, db=con)
            if target_esc is None:
                raise StepBackNotFoundError(f"Escalation not found: {escalation_id}")
            camp_full_id = target_esc.campaign_id
        elif campaign_id:
            camp = get_campaign(con, campaign_id, catalog_dir=cat_dir)
            if camp is None:
                raise CampaignError(f"Campaign not found: {campaign_id}")
            camp_full_id = camp.id
        else:
            raise StepBackInvalidSchemaError("Either escalation_id or campaign_id must be provided")

        state = get_escalation_state(camp_full_id, catalog_dir=cat_dir, db=con)

        # The guard keys on the campaign's actual level. A named escalation record at a
        # lower level must not lower the bar for a campaign that is at Level 3.
        current_lvl = max(state.current_level, target_esc.level if target_esc else 0)
        agent_mode = bool(strict_agent_refusal) or is_agent_environment()

        # STRICT AGENT INVARIANCE CHECK
        if current_lvl == 3:
            if agent_mode:
                codepath = getattr(cisternal, "codepath", None)
                if callable(codepath):
                    codepath(
                        "stepback.resolve.l3_agent_refused",
                        regime="l3_agent_refused",
                        guard_class="invariant",
                    )
                raise StepBackAgentOverrideRefusedError(
                    "Autonomous agents are strictly forbidden from overriding or resolving Level 3 Human Chair escalations"
                )
            if not as_human_chair and not verify_chair_token(chair_token) and not interactive_tty:
                raise StepBackUnauthorizedChairError(
                    "Resolving Level 3 Human Chair escalation requires interactive TTY or chair token"
                )

        pivot_anchor: str | None = None
        if pivot:
            members = union_campaign_member_ids(con, camp_full_id, cat_dir)
            pivot_anchor = _latest_run_id(member_runs_chronological(con, members, cat_dir))
            if pivot_anchor is None:
                raise StepBackInvalidSchemaError(
                    "Cannot record a pivot on a campaign with no member runs to anchor it to"
                )

        new_state, esc_rec = transition_escalation(
            state,
            target_level=deescalate_to,
            reason=note or "Resolved",
            as_human_chair=as_human_chair,
            chair_token=chair_token,
            interactive_tty=interactive_tty,
            agent_mode=agent_mode,
            pivot_anchor_run_id=pivot_anchor,
        )
        project_slug = camp.project_slug if camp else (target_esc.project_slug if target_esc else "")
        if project_slug:
            esc_rec.project_slug = project_slug
        _persist_escalation(esc_rec, cat_dir, db=con)

        return {
            "ok": True,
            "escalation_id": target_esc.escalation_id if target_esc else esc_rec.escalation_id,
            "status": "resolved" if deescalate_to == 0 else "deescalated",
            "deescalated_to": deescalate_to,
            "pivot_anchor_run_id": pivot_anchor,
        }
    finally:
        if owns_db and con is not None:
            con.close()
