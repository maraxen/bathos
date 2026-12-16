"""Session-start current beliefs cache generator.

Spec: 261106 §1.2 Invariant I4, §1.4.C.6, §4.5, AC-P2-07, AC-P2-08, AC-P2-09.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.version_resolver import load_instrument_registries
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)


def _relative_time_str(iso_timestamp: str | None) -> str:
    """Format an ISO timestamp into a relative time string, e.g. '14d ago'."""
    if not iso_timestamp:
        return "recently"
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
        now = datetime.now(UTC)
        diff = now - dt
        if diff.days > 0:
            return f"{diff.days}d ago"
        hours = diff.seconds // 3600
        if hours > 0:
            return f"{hours}h ago"
        minutes = diff.seconds // 60
        return f"{max(1, minutes)}m ago"
    except Exception:
        return "recently"


def _format_defect_alerts(registries: dict[str, Any]) -> list[str]:
    """Generate Active Defect Alert lines (! ALERT: ...)."""
    lines: list[str] = []
    for pkg, reg in sorted(registries.items()):
        for entry in getattr(reg, "entries", []):
            if getattr(entry, "kind", "defect") != "defect":
                continue
            severity = getattr(entry, "severity", "void")
            range_parts = []
            for r in getattr(entry, "ranges", []):
                if getattr(r, "fixed", None):
                    range_parts.append(f"<= {r.fixed}")
                elif getattr(r, "introduced", None):
                    range_parts.append(f">= {r.introduced}")
            range_str = " ".join(range_parts) if range_parts else "range"
            pred_str = ""
            predicate = getattr(entry, "predicate", None)
            if predicate and getattr(predicate, "condition", None):
                pred_str = f" ({predicate.condition})"
            lines.append(f"! ALERT: {pkg} {range_str} {severity} range active{pred_str}")
    return lines


def _format_findings(
    catalog_dir: Path | str | None, main_root: Path | None
) -> tuple[list[str], list[str], list[str]]:
    """Format findings into (needs_recheck, settled, open) line buckets."""
    needs_recheck: list[str] = []
    settled: list[str] = []
    open_items: list[str] = []

    try:
        from bathos.findings import list_findings

        findings = list_findings(
            catalog_dir=catalog_dir, workspace_root=main_root, include_superseded=False
        )
    except (ImportError, Exception) as exc:
        logger.debug("Findings list unavailable: %s", exc)
        return needs_recheck, settled, open_items

    for f in findings:
        status = getattr(f, "active_status", "") or getattr(f, "status", "")
        tier = getattr(f, "evidence_tier", "")
        # Exclude void, superseded, and spike items (AC-P2-09)
        if status in ("void", "superseded") or tier == "spike":
            continue

        slug = getattr(f, "question_slug", "")
        answer = getattr(f, "answer", "")
        ts = getattr(f, "declared_at", None) or getattr(f, "last_reviewed", None)
        age_str = _relative_time_str(ts)

        if status == "needs-recheck":
            reason = getattr(f, "recheck_reason", None) or "all supporting runs hidden"
            needs_recheck.append(f"? NEEDS RECHECK: '{slug}' ({reason})")
        elif status == "settled":
            settled.append(f"* SETTLED: '{slug}' -> {answer} [{tier}, {age_str}]")
        elif status in ("open", "tentative"):
            open_items.append(f"o OPEN: '{slug}' [{status}, {age_str}]")

    return needs_recheck, settled, open_items


def _truncate_text(text: str, max_len: int = 80) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


def _format_avenues(
    catalog_dir: Path | str | None,
    main_root: Path,
) -> tuple[list[str], dict[str, Any]]:
    """Format up to 3 compact closure-register highlight lines (never starting with '! ')."""
    summary: dict[str, Any] = {
        "total": 0,
        "needs_recheck_count": 0,
        "counts_by_status": {},
    }
    try:
        from bathos.closures import list_avenues

        avenues = list_avenues(
            catalog_dir=catalog_dir,
            workspace_root=main_root,
            check_validity=True,
            include_untested=True,
        )
    except Exception as exc:
        logger.debug("Avenues list unavailable: %s", exc)
        return [], summary

    counts: dict[str, int] = {}
    recheck_count = 0
    weak_count = 0
    for av in avenues:
        counts[av.status] = counts.get(av.status, 0) + 1
        if av.effective_validity == "needs_recheck":
            recheck_count += 1
        if getattr(av, "weak_closure", False):
            weak_count += 1
    summary = {
        "total": len(avenues),
        "needs_recheck_count": recheck_count,
        "weak_closure_count": weak_count,
        "counts_by_status": counts,
    }

    priority_order = {
        "CLOSED-MECHANISM": 1,
        "VOID": 2,
        "CLOSED-SCOPED": 3,
        "COMPARATOR-ONLY": 4,
        "POSITIVE": 5,
        "PARKED": 6,
    }
    candidates = [av for av in avenues if av.status != "UNTESTED"]
    candidates.sort(
        key=lambda av: (
            0 if av.effective_validity == "needs_recheck" else priority_order.get(av.status, 99),
            av.id,
        )
    )

    lines: list[str] = []
    for av in candidates[:3]:
        weak_suffix = ""
        if getattr(av, "weak_closure", False):
            fcs = getattr(av, "failure_classes", []) or []
            wreasons = getattr(av, "weak_closure_reasons", []) or []
            if "undetermined" in fcs or any("undetermined" in r for r in wreasons):
                weak_suffix = " (weak/undetermined)"
            else:
                weak_suffix = " (weak)"
        if av.effective_validity == "needs_recheck":
            lines.append(f"? AVENUE RECHECK: '{av.id}' (supporting evidence invalid/hidden){weak_suffix}")
        elif av.status == "CLOSED-MECHANISM":
            mech = _truncate_text(av.limiting_mechanism, 60)
            lines.append(f"x CLOSED-MECHANISM: '{av.id}' ({mech}){weak_suffix}")
        elif av.status == "VOID":
            mech = _truncate_text(av.limiting_mechanism, 60)
            lines.append(f"x VOID: '{av.id}' ({mech}){weak_suffix}")
        elif av.status == "CLOSED-SCOPED":
            parts: list[str] = []
            if av.scope.n is not None:
                parts.append(f"n={av.scope.n}")
            if av.scope.model:
                parts.append(f"model={_truncate_text(av.scope.model, 24)}")
            if av.scope.regime:
                parts.append(f"regime={_truncate_text(av.scope.regime, 24)}")
            scope_str = ", ".join(parts) if parts else "scoped"
            lines.append(f"~ CLOSED-SCOPED: '{av.id}' [{scope_str}]{weak_suffix}")
        elif av.status == "COMPARATOR-ONLY":
            mech = _truncate_text(av.limiting_mechanism, 60)
            lines.append(f"~ COMPARATOR-ONLY: '{av.id}' ({mech}){weak_suffix}")
        elif av.status == "POSITIVE":
            title_short = _truncate_text(av.title, 60)
            lines.append(f"+ POSITIVE: '{av.id}' ({title_short}){weak_suffix}")
        elif av.status == "PARKED":
            rc_short = _truncate_text(av.reopen_condition, 60)
            lines.append(f"~ PARKED: '{av.id}' ({rc_short}){weak_suffix}")

    return lines, summary


def _format_branch_warnings(
    catalog_dir: Path | str | None,
    main_root: Path,
) -> tuple[list[str], list[str]]:
    """Format up to 2 compact branch-awareness lines and return full branch_warnings."""
    try:
        from bathos.branch_records import scan_branch_records

        report = scan_branch_records(main_root, catalog_dir)
    except Exception as exc:
        logger.debug("Branch records scan unavailable: %s", exc)
        return [], []

    lines: list[str] = []
    n_files = len(report.off_head_files) + len(report.closure_divergences)
    if n_files > 0:
        branches: list[str] = []
        samples: list[str] = []
        for art in report.off_head_files:
            for b in art.branches:
                if b not in branches:
                    branches.append(b)
            if art.path not in samples and len(samples) < 2:
                samples.append(art.path)
        for div in report.closure_divergences:
            for b in div.branches:
                if b not in branches:
                    branches.append(b)
            if ".bth/closures.toml" not in samples and len(samples) < 2:
                samples.append(".bth/closures.toml")
        br_str = ", ".join(branches[:3]) if branches else "other branch"
        if len(branches) > 3:
            br_str += ", ..."
        sample_str = ", ".join(samples)
        lines.append(
            f"~ BRANCH FILES: {n_files} off-HEAD record(s) on {br_str} (e.g. {sample_str}) — run 'bth check'"
        )

    n_runs = len(report.non_ancestor_runs)
    n_campaigns = len(report.non_ancestor_campaigns)
    n_cites = len(report.off_head_citations)
    if n_runs > 0 or n_campaigns > 0 or n_cites > 0:
        lines.append(
            f"~ BRANCH RUNS: {n_runs} run(s), {n_campaigns} campaign(s), {n_cites} citation(s) "
            "off-HEAD ancestor — run 'bth check'"
        )

    return lines[:2], report.branch_warnings


def _pack_within_budget(
    alerts: list[str],
    needs_recheck: list[str],
    settled: list[str],
    open_items: list[str],
    byte_cap: int = 2048,
    *,
    tail_groups: tuple[list[str], ...] = (),
) -> str:
    """Pack items into lines preserving priority order within byte_cap budget."""
    chosen_lines: list[str] = []
    current_bytes = 0

    for group in (alerts, needs_recheck, settled, open_items):
        for line in group:
            encoded_len = len(line.encode("utf-8"))
            extra = 1 if chosen_lines else 0
            if current_bytes + extra + encoded_len > byte_cap:
                return "\n".join(chosen_lines)
            chosen_lines.append(line)
            current_bytes += extra + encoded_len

    for group in tail_groups:
        for line in group:
            encoded_len = len(line.encode("utf-8"))
            extra = 1 if chosen_lines else 0
            if current_bytes + extra + encoded_len > byte_cap:
                continue
            chosen_lines.append(line)
            current_bytes += extra + encoded_len

    return "\n".join(chosen_lines)


def _format_epistemic_blockers(
    catalog_dir: Path | str | None, main_root: Path
) -> tuple[list[str], list[str], dict[str, Any]]:
    """Return (escalation_alerts, undecidable_rechecks, summary) for session_start."""
    alerts: list[str] = []
    rechecks: list[str] = []
    summary: dict[str, Any] = {"open_escalations": 0, "unresolved_undecidable": 0}
    try:
        from bathos.epistemic import discover_active_epistemic_blockers

        cat_path = Path(catalog_dir) if catalog_dir is not None else None
        blockers = discover_active_epistemic_blockers(main_root, catalog_dir=cat_path)
    except Exception as exc:
        logger.debug("Epistemic blocker scan unavailable: %s", exc)
        return alerts, rechecks, summary

    open_pkts = blockers.get("open_escalation_packets", [])
    unlinked_esc = blockers.get("unlinked_escalated_runs", [])
    undec_runs = blockers.get("unresolved_undecidable_runs", [])

    for pkt in open_pkts:
        q = _truncate_text(str(pkt.get("decision_question") or "human decision required"), 70)
        alerts.append(f"! ESCALATION OPEN: '{pkt['id']}' — {q}")
    for esc in unlinked_esc:
        rid = esc["run"]["id"][:8]
        alerts.append(f"! ESCALATION OPEN: run {rid} awaiting escalation packet resolution")

    for undec in undec_runs:
        ur = undec["run"]
        ep = (ur.get("metadata") or {}).get("epistemic_outcome") or {}
        chk = _truncate_text(str(ep.get("deciding_check") or "deciding check required"), 70)
        rechecks.append(f"? UNDECIDABLE: run {ur['id'][:8]} — {chk}")

    summary["open_escalations"] = len(open_pkts) + len(unlinked_esc)
    summary["unresolved_undecidable"] = len(undec_runs)
    return alerts, rechecks, summary


_STEPBACK_LEVEL_NAMES = {1: "L1 advisory", 2: "L2 HOLD", 3: "L3 HUMAN CHAIR"}
_STEPBACK_HOLD_LINE_CAP = 3


def _format_stepback_holds(
    catalog_dir: Path | str | None, main_root: Path
) -> tuple[list[str], dict[str, Any]]:
    """Return (alert_lines, summary) for active step-back L1-L3 holds.

    Highest level first, at most ``_STEPBACK_HOLD_LINE_CAP`` lines (plus one overflow line), each
    kept short so the holds fit the session-start byte budget alongside defect/escalation alerts.
    The level comes from ``get_escalation_state`` -- the same reconstruction ``bth stepback status``
    uses -- so a snoozed, resolved or superseded escalation does not surface as a live hold.
    """
    summary: dict[str, Any] = {"active_holds": 0, "max_level": 0, "by_level": {}}
    try:
        from bathos.config import default_catalog_dir, find_project_config, load_project_config
        from bathos.stepback.catalog import get_escalation_state, list_escalations, list_reviews

        if catalog_dir is not None:
            cat_dir = Path(catalog_dir)
        else:
            cfg_path = find_project_config(main_root)
            cat_dir = load_project_config(cfg_path).catalog_dir if cfg_path else default_catalog_dir()

        campaign_ids = {e.campaign_id for e in list_escalations(catalog_dir=cat_dir)}
        campaign_ids |= {r.campaign_id for r in list_reviews(catalog_dir=cat_dir, workspace_root=main_root)}
        held: list[tuple[int, str, list[str]]] = []
        for cid in sorted(campaign_ids):
            state = get_escalation_state(cid, catalog_dir=cat_dir)
            level = int(getattr(state, "current_level", 0) or 0)
            if level < 1:
                continue
            held.append((level, cid, list(getattr(state, "active_triggers", []) or [])))
    except Exception as exc:
        logger.debug("Step-back hold scan unavailable: %s", exc)
        return [], summary

    held.sort(key=lambda h: (-h[0], h[1]))
    by_level: dict[str, int] = {}
    for level, _cid, _trig in held:
        by_level[str(level)] = by_level.get(str(level), 0) + 1
    summary = {
        "active_holds": len(held),
        "max_level": held[0][0] if held else 0,
        "by_level": by_level,
    }

    lines: list[str] = []
    for level, cid, triggers in held[:_STEPBACK_HOLD_LINE_CAP]:
        trig = _truncate_text(", ".join(triggers), 40) if triggers else "review-derived"
        lines.append(
            f"! STEPBACK {_STEPBACK_LEVEL_NAMES.get(level, f'L{level}')}: campaign {cid[:8]} ({trig})"
            f" — bth stepback status {cid[:8]}"
        )
    extra = len(held) - len(lines)
    if extra > 0:
        lines.append(f"! STEPBACK +{extra} more active hold(s) — bth stepback list")
    return lines, summary


def generate_session_start_cache(
    catalog_dir: Path | str | None = None,
    workspace_root: Path | None = None,
    byte_cap: int = 2048,
    include_branches: bool = True,
    include_avenues: bool = True,
) -> dict[str, Any]:
    """Generate and write <main_root>/.bth/cache/session_start.json within byte_cap budget."""
    if workspace_root is None:
        ws = resolve_workspace()
        workspace_root = ws.fs_root

    main_root = workspace_root.resolve()
    registries = load_instrument_registries(main_root)
    alerts = _format_defect_alerts(registries)
    rechecks, settled, open_items = _format_findings(catalog_dir, main_root)
    ep_alerts, ep_rechecks, ep_summary = _format_epistemic_blockers(catalog_dir, main_root)
    sb_alerts, sb_summary = _format_stepback_holds(catalog_dir, main_root)
    # Escalations first, then step-back holds, then defect-range alerts; the byte cap trims
    # from the tail of the priority order, so a hold is never displaced by lower-priority lines.
    alerts = ep_alerts + sb_alerts + alerts
    rechecks = ep_rechecks + rechecks

    avenue_lines: list[str] = []
    avenue_summary: dict[str, Any] = {
        "total": 0,
        "needs_recheck_count": 0,
        "counts_by_status": {},
    }
    if include_avenues:
        avenue_lines, avenue_summary = _format_avenues(catalog_dir, main_root)

    branch_lines: list[str] = []
    branch_warnings: list[str] = []
    if include_branches:
        branch_lines, branch_warnings = _format_branch_warnings(catalog_dir, main_root)

    summary = _pack_within_budget(
        alerts,
        rechecks,
        settled,
        open_items,
        byte_cap=byte_cap,
        tail_groups=(avenue_lines, branch_lines),
    )

    cache_dir = main_root / ".bth" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "session_start.json"

    payload = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": summary,
        }
    }

    tmp_file = cache_dir / f"session_start.json.tmp.{os.getpid()}"
    tmp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_file.replace(cache_file)

    return {
        "message": summary,
        "hookSpecificOutput": payload["hookSpecificOutput"],
        "path": str(cache_file),
        "byte_count": len(summary.encode("utf-8")),
        "branch_warnings": branch_warnings,
        "branch_warning_count": len(branch_warnings),
        "avenue_summary": avenue_summary,
        "epistemic_summary": ep_summary,
        "stepback_summary": sb_summary,
    }
