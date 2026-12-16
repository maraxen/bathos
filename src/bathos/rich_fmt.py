"""Rich console formatters for runs, campaigns, and reviews."""

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape as _escape_markup
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from bathos.campaigns import Campaign
from bathos.schema import Run

logger = logging.getLogger(__name__)


def render_runs_table(runs: list[Run], console: Console | None = None) -> None:
    """Render a table of runs with key columns.

    Args:
        runs: List of Run objects to display
        console: Rich Console instance. If None, creates a default Console.
    """
    if console is None:
        console = Console()

    if not runs:
        console.print("[dim]No runs to display.[/dim]")
        return

    table = Table(title="Runs")
    table.add_column("ID", style="cyan")
    table.add_column("Project", style="magenta")
    table.add_column("Status", style="yellow")
    table.add_column("Outcome", style="green", no_wrap=True)
    table.add_column("Duration", style="blue")
    table.add_column("Campaign", style="white")
    table.add_column("Branch", style="green")
    table.add_column("Timestamp", style="dim")

    for run in runs:
        # Format ID as first 8 chars
        run_id_short = run.id[:8]

        # Format status with color
        status_color = _get_status_color(run.status)
        status_text = Text(run.status, style=status_color)

        # Format outcome with color
        outcome_color = _get_outcome_color(run.outcome)
        override = (getattr(run, "postmortem_verdict_override", None) or "").strip()
        outcome_label = run.outcome or "—"
        if override and override.lower() != "none":
            outcome_label = f"{outcome_label} (override)"
        outcome_text = Text(outcome_label, style=outcome_color)

        # Format duration
        duration_str = _format_duration(run.duration_s)

        # Format campaign ID
        campaign_id_short = run.campaign_id[:8] if run.campaign_id else ""

        # Format timestamp
        timestamp_str = run.timestamp.isoformat()[:19]  # First 19 chars (date + time)

        table.add_row(
            run_id_short,
            run.project_slug,
            status_text,
            outcome_text,
            duration_str,
            campaign_id_short,
            run.git_branch,
            timestamp_str,
        )

    console.print(table)


def render_run_detail(
    run: Run,
    console: Console | None = None,
    *,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
    premises: list[Any] | None = None,
    supersession_banners: list[dict[str, Any]] | None = None,
) -> None:
    """Render detailed information about a single run.

    Args:
        run: Run object to display
        console: Rich Console instance. If None, creates a default Console.
        catalog_dir: Optional catalog directory for resolving effective scope premises.
        workspace_root: Optional workspace root for resolving effective scope premises.
        premises: Optional pre-computed effective premises list.
        supersession_banners: Optional list of active SupersessionBanner dicts.
    """
    if console is None:
        console = Console()

    banners = list(supersession_banners) if supersession_banners is not None else []
    if supersession_banners is None:
        try:
            from bathos.verdicts import resolve_supersession_banners

            banners = resolve_supersession_banners(
                workspace_root,
                run_ids=[run.id],
                campaign_ids=[run.campaign_id] if run.campaign_id else (),
                postmortem_path=run.postmortem_path or "",
            )
        except Exception:
            banners = []

    if banners:
        banner_lines = [
            _escape_markup(str(b.get("banner_text", "") or ""))
            for b in banners
            if b.get("banner_text")
        ]
        if banner_lines:
            console.print(
                Panel(
                    "\n".join(banner_lines),
                    title="SUPERSEDED CLAIM BANNER",
                    border_style="red",
                    expand=False,
                )
            )

    # Execution Panel
    execution_info = (
        f"[bold]Command:[/bold] {run.command}\n"
        f"[bold]Args:[/bold] {' '.join(run.argv)}\n"
        f"[bold]Hostname:[/bold] {run.hostname or '—'}\n"
        f"[bold]SLURM Job ID:[/bold] {run.slurm_job_id or '—'}\n"
        f"[bold]Duration:[/bold] {_format_duration(run.duration_s)}\n"
        f"[bold]Exit Code:[/bold] {run.exit_code}"
    )
    console.print(Panel(execution_info, title="Execution", expand=False))

    # Provenance Panel
    git_hash_short = run.git_hash[:8] if run.git_hash else "—"
    git_dirty_str = "[red]dirty[/red]" if run.git_dirty else "[green]clean[/green]"
    parent_id_short = run.parent_run_id[:8] if run.parent_run_id else "—"

    provenance_info = (
        f"[bold]Git Hash:[/bold] {git_hash_short} ({run.git_branch})\n"
        f"[bold]Git Status:[/bold] {git_dirty_str}\n"
        f"[bold]Script SHA256:[/bold] {run.script_sha256 or '—'}\n"
        f"[bold]Sidecar Path:[/bold] {run.sidecar_path or '—'}\n"
        f"[bold]Sidecar SHA256:[/bold] {run.sidecar_sha256 or '—'}\n"
        f"[bold]Sidecar Mode:[/bold] {run.sidecar_mode or '—'}\n"
        f"[bold]Agent Mode:[/bold] {run.agent_mode or '—'}\n"
        f"[bold]Parent Run ID:[/bold] {parent_id_short}"
    )
    imported_host = getattr(run, "imported_from_host", None)
    if imported_host:
        imp_method = getattr(run, "import_method", None) or "imported"
        bundle_sha = getattr(run, "bundle_sha256", None) or ""
        sha_disp = bundle_sha[:12] if bundle_sha else "—"
        provenance_info += (
            f"\n[bold]Imported from:[/bold] {imported_host} ({imp_method}, bundle {sha_disp})"
        )
        imported_at = getattr(run, "imported_at", None)
        if imported_at:
            provenance_info += f"\n[bold]Imported at:[/bold] {imported_at}"
    console.print(Panel(provenance_info, title="Provenance", expand=False))

    # Outcome Panel
    status_color = _get_status_color(run.status)
    outcome_color = _get_outcome_color(run.outcome)
    override = (getattr(run, "postmortem_verdict_override", None) or "").strip()
    has_override = bool(override) and override.lower() != "none"

    outcome_info = (
        f"[bold]Status:[/bold] {Text(run.status, style=status_color)}\n"
        f"[bold]Outcome:[/bold] {Text(run.outcome or '—', style=outcome_color)}\n"
    )
    if has_override:
        outcome_info += (
            f"[bold]Verdict Override:[/bold] [yellow]{override} "
            "(human postmortem override — not mechanically certified)[/yellow]\n"
        )
    outcome_info += (
        f"[bold]Residual:[/bold] {'yes' if run.outcome_is_residual else 'no'}\n"
        f"[bold]Tags:[/bold] {', '.join(run.tags) if run.tags else '—'}\n"
    )

    # Show output paths (up to 3)
    output_paths_display = ""
    if run.output_paths:
        shown = run.output_paths[:3]
        output_paths_display = "\n".join(shown)
        if len(run.output_paths) > 3:
            output_paths_display += f"\n... and {len(run.output_paths) - 3} more"
        outcome_info += f"[bold]Output Paths:[/bold] {output_paths_display}"
    else:
        outcome_info += "[bold]Output Paths:[/bold] —"

    console.print(Panel(outcome_info, title="Outcome", expand=False))

    # Postmortem Panel (if postmortem assigned or verdict override active)
    if run.postmortem_status != "unassigned" or has_override:
        postmortem_info = (
            f"[bold]Status:[/bold] {run.postmortem_status}\n"
            f"[bold]Hypothesis Status:[/bold] {run.postmortem_hypothesis_status}\n"
            f"[bold]Verdict Override:[/bold] {override or 'none'}\n"
            f"[bold]Author:[/bold] {run.postmortem_author or '—'}\n"
            f"[bold]Summary:[/bold] {run.postmortem_summary or '—'}\n"
            f"[bold]Path:[/bold] {run.postmortem_path or '—'}"
        )
        console.print(Panel(postmortem_info, title="Postmortem", expand=False))

    # Scope Premises (Effective) section (#3711)
    eff_premises = premises
    if eff_premises is None:
        try:
            import os

            from bathos.premises import effective_premises

            resolved_cat = catalog_dir
            if resolved_cat is None and os.environ.get("BTH_CATALOG_DIR"):
                resolved_cat = Path(os.environ["BTH_CATALOG_DIR"])
            eff_premises = effective_premises(
                run.id, catalog_dir=resolved_cat, workspace_root=workspace_root
            )
        except Exception:
            eff_premises = []

    if eff_premises:
        premise_lines: list[str] = []
        for p in eff_premises:
            if isinstance(p, dict):
                pid = str(p.get("id", ""))
                inherited = bool(p.get("inherited", False))
                origin_id = str(p.get("origin_run_id", ""))
                decided_by = str(p.get("effective_decided_by") or p.get("decided_by", ""))
                eff_status = str(p.get("effective_status", ""))
                assumes = p.get("assumes_premises") or []
                excl = str(p.get("exclusion", ""))
                scope_rest = str(p.get("scope_restriction", ""))
                consequence = str(p.get("consequence", ""))
                sens = p.get("sensitivity_check")
            else:
                pid = str(getattr(p, "id", ""))
                inherited = bool(getattr(p, "inherited", False))
                origin_id = str(getattr(p, "origin_run_id", ""))
                decided_by = str(
                    getattr(p, "effective_decided_by", "") or getattr(p, "decided_by", "")
                )
                eff_status = str(getattr(p, "effective_status", ""))
                assumes = getattr(p, "assumes_premises", ()) or ()
                excl = str(getattr(p, "exclusion", ""))
                scope_rest = str(getattr(p, "scope_restriction", ""))
                consequence = str(getattr(p, "consequence", ""))
                sens = getattr(p, "sensitivity_check", None)

            tag = f" [inherited from {origin_id[:8]}]" if inherited and origin_id else ""
            scope_text = " | ".join(part for part in (excl, scope_rest) if part) or "—"
            assumes_str = f" assumes={','.join(str(a) for a in assumes)}" if assumes else ""
            sens_str = sens if sens is not None else "none"
            premise_lines.append(
                f"[bold]{_escape_markup(pid)}[/bold]{_escape_markup(tag)}: "
                f"{_escape_markup(decided_by)}/{_escape_markup(eff_status)}{_escape_markup(assumes_str)} | "
                f"{_escape_markup(scope_text)} | consequence: {_escape_markup(consequence)} | "
                f"sensitivity_check: {_escape_markup(str(sens_str))}"
            )
        console.print(
            Panel("\n".join(premise_lines), title="Scope Premises (Effective)", expand=False)
        )

    if getattr(run, "epistemic_class", None) == "calibrating":
        try:
            import os

            from bathos.calibration_probe import summarize_calibration_probe

            resolved_cat = catalog_dir
            if resolved_cat is None and os.environ.get("BTH_CATALOG_DIR"):
                resolved_cat = Path(os.environ["BTH_CATALOG_DIR"])
            cal_sum = summarize_calibration_probe(
                run,
                catalog_dir=resolved_cat,
                workspace_root=workspace_root,
            )
            render_calibration_probe_summary(cal_sum, console=console)
        except Exception as exc:
            logger.debug("Could not render calibration probe summary for run %s: %s", run.id, exc)


def render_calibration_probe_summary(
    summary: Any,
    console: Console | None = None,
) -> None:
    """Render a `CalibrationProbeSummary` (or dict) as a Rich Panel + SNR curve Table (idea-004)."""
    if console is None:
        console = Console()
    data = summary.to_dict() if hasattr(summary, "to_dict") else dict(summary)
    established = bool(data.get("established", False))
    status_tag = "[green]ESTABLISHED[/green]" if established else "[yellow]UNCERTAIN[/yellow]"

    def _fmt_num(val: Any) -> str:
        return f"{val:.4g}" if isinstance(val, (int, float)) and not isinstance(val, bool) else "—"

    wmin = data.get("working_range_min")
    wmax = data.get("working_range_max")
    range_str = f"[{_fmt_num(wmin)}, {_fmt_num(wmax)}]" if (wmin is not None and wmax is not None) else "—"
    prov = data.get("provenance") or {}
    expires_at = prov.get("expires_at") or "—"
    if prov.get("expired"):
        expires_at = f"[red]{expires_at} (EXPIRED)[/red]"

    lines = [
        f"[bold]Run:[/bold] {str(data.get('run_id', ''))[:8] or '—'} | "
        f"[bold]Status:[/bold] {status_tag}",
        f"[bold]Quantity:[/bold] {_escape_markup(str(data.get('quantity', '') or '—'))}",
        f"[bold]Metric:[/bold] {_escape_markup(str(data.get('metric', '') or '—'))} "
        f"({data.get('polarity') or '—'})",
        f"[bold]Floor vs Ceiling:[/bold] {_fmt_num(data.get('baseline_floor'))} -> "
        f"{_fmt_num(data.get('positive_ceiling'))} (span={_fmt_num(data.get('dynamic_range_span'))}, "
        f"ratio={_fmt_num(data.get('dynamic_range_ratio'))})",
        f"[bold]Working Range:[/bold] {range_str} | "
        f"[bold]Saturation Onset:[/bold] {_fmt_num(data.get('saturation_onset'))} | "
        f"[bold]MDE:[/bold] {_fmt_num(data.get('mde'))}",
        f"[bold]Expires:[/bold] {expires_at}",
    ]
    reasons = data.get("uncertain_reasons") or []
    if reasons:
        lines.append(
            f"[bold]Uncertain Reasons:[/bold] [yellow]{_escape_markup(', '.join(str(r) for r in reasons))}[/yellow]"
        )
    console.print(Panel("\n".join(lines), title="Calibration Probe Summary", expand=False))

    rungs = data.get("snr_across_range") or []
    if rungs:
        curve = Table(title="SNR / Separation Curve Across Range")
        curve.add_column("Level", style="cyan")
        curve.add_column("Signal")
        curve.add_column("Noise")
        curve.add_column("SNR", style="green")
        curve.add_column("Separation")
        for r in rungs:
            curve.add_row(
                _fmt_num(r.get("level")),
                _fmt_num(r.get("signal")),
                _fmt_num(r.get("noise")),
                _fmt_num(r.get("snr")),
                _fmt_num(r.get("separation")),
            )
        console.print(curve)


def render_campaign_table(campaigns: list[Campaign], console: Console | None = None) -> None:
    """Render a table of campaigns.

    Args:
        campaigns: List of Campaign objects to display
        console: Rich Console instance. If None, creates a default Console.
    """
    if console is None:
        console = Console()

    if not campaigns:
        console.print("[dim]No campaigns to display.[/dim]")
        return

    table = Table(title="Campaigns")
    table.add_column("ID", style="cyan")
    table.add_column("Name", style="magenta")
    table.add_column("Mode", style="yellow")
    table.add_column("Status", style="green")
    table.add_column("Started", style="blue")

    for campaign in campaigns:
        # Format ID as first 8 chars
        campaign_id_short = campaign.id[:8]

        # Format started_at (first 19 chars)
        started_str = campaign.started_at[:19] if campaign.started_at else "—"

        table.add_row(
            campaign_id_short,
            campaign.name,
            campaign.mode,
            campaign.status,
            started_str,
        )

    console.print(table)


def render_campaign_review(
    campaign: Campaign, review: dict, console: Console | None = None
) -> None:
    """Render a campaign review with outcome distribution and anomalies.

    Args:
        campaign: Campaign object being reviewed
        review: Dictionary with keys 'outcome_distribution' and optionally 'anomalies'
        console: Rich Console instance. If None, creates a default Console.
    """
    if console is None:
        console = Console()

    # Supersession banners (top of panel when active addenda retract claims, #3352)
    banners = review.get("supersession_banners") or []
    if banners:
        banner_lines = [
            _escape_markup(str(b.get("banner_text", "") or ""))
            for b in banners
            if isinstance(b, dict) and b.get("banner_text")
        ]
        if banner_lines:
            console.print(
                Panel(
                    "\n".join(banner_lines),
                    title="SUPERSEDED CLAIM BANNER",
                    border_style="red",
                    expand=False,
                )
            )

    # Campaign header
    header = f"{campaign.name} ({campaign.mode})"
    console.print(Panel(header, title="Campaign Review", expand=False))

    # Outcome distribution table
    outcome_dist = review.get("outcome_distribution", {})
    if outcome_dist:
        dist_table = Table(title="Outcome Distribution")
        dist_table.add_column("Outcome", style="cyan")
        dist_table.add_column("Count", style="magenta")

        for outcome, count in outcome_dist.items():
            dist_table.add_row(outcome, str(count))

        console.print(dist_table)

    # Anomalies panel
    anomalies = review.get("anomalies", [])
    if anomalies:
        anomaly_text = "\n".join(anomalies)
        anomaly_panel = Panel(
            Text(anomaly_text, style="yellow"),
            title="Anomalies",
            expand=False,
        )
        console.print(anomaly_panel)

    # Postmortem amendments (spec 261026 D5): later evidence, never a change of outcome.
    amendments = review.get("amendments", [])
    if amendments:
        from bathos.postmortem import AMENDMENTS_BANNER

        amend_table = Table(title="Amendments", caption=AMENDMENTS_BANNER)
        for column in ("Run", "Analysis run", "Kind", "Effect", "Units", "Note"):
            amend_table.add_column(column)
        for a in amendments:
            amend_table.add_row(
                str(a.get("run_id", ""))[:8],
                str(a.get("analysis_run_id", "")),
                str(a.get("kind", "")),
                str(a.get("effect", "")),
                ", ".join(a.get("outlier_units", []) or []),
                str(a.get("note", "")),
            )
        console.print(amend_table)

    # Run-time `[breakdown] waive` of each member (spec 261026 D3 visibility).
    waivers = review.get("waivers", [])
    if waivers:
        waiver_table = Table(title="Breakdown waivers (declared before the run)")
        waiver_table.add_column("Run")
        waiver_table.add_column("Reason")
        for w in waivers:
            waiver_table.add_row(str(w.get("run_id", ""))[:8], str(w.get("reason", "")))
        console.print(waiver_table)

    # Scope Premises table (#3711)
    scope_premises = review.get("scope_premises") or {}
    premise_rows = scope_premises.get("premises", []) if isinstance(scope_premises, dict) else []
    if premise_rows:
        prem_table = Table(title="Scope Premises")
        prem_table.add_column("ID", style="cyan")
        prem_table.add_column("Status", style="yellow")
        prem_table.add_column("Scope / Exclusion")
        prem_table.add_column("Origin")
        prem_table.add_column("Sensitivity")
        prem_table.add_column("Affected Runs")
        prem_table.add_column("Consequence")
        for pr in premise_rows:
            scope_text = " | ".join(
                part for part in (pr.get("exclusion", ""), pr.get("scope_restriction", "")) if part
            ) or "—"
            origin_id = str(pr.get("origin_run_id", ""))[:8] or "—"
            if pr.get("inherited"):
                origin_id = f"inherited:{origin_id}"
            if pr.get("conflict"):
                origin_id += " [CONFLICT]"
            sens = pr.get("sensitivity_check")
            sens_str = str(sens) if sens is not None else "none"
            affected = ", ".join(str(r)[:8] for r in (pr.get("affected_run_ids") or [])) or "—"
            prem_table.add_row(
                Text(str(pr.get("id", ""))),
                Text(str(pr.get("effective_status", ""))),
                Text(scope_text),
                Text(origin_id),
                Text(sens_str),
                Text(affected),
                Text(str(pr.get("consequence", ""))),
            )
        console.print(prem_table)

    cal_probes = review.get("calibration_probes") or []
    if cal_probes:
        cal_table = Table(title="Calibration & Dynamic Range")
        cal_table.add_column("Run", style="cyan")
        cal_table.add_column("Metric")
        cal_table.add_column("Polarity")
        cal_table.add_column("Floor")
        cal_table.add_column("Ceiling")
        cal_table.add_column("Span")
        cal_table.add_column("Status")
        for cp in cal_probes:
            est = bool(cp.get("established", False))
            status_txt = "established" if est else f"uncertain ({', '.join(cp.get('uncertain_reasons') or [])})"
            cal_table.add_row(
                Text(str(cp.get("run_id", ""))[:8]),
                Text(str(cp.get("metric", "") or "—")),
                Text(str(cp.get("polarity", "") or "—")),
                Text(str(cp.get("baseline_floor") if cp.get("baseline_floor") is not None else "—")),
                Text(str(cp.get("positive_ceiling") if cp.get("positive_ceiling") is not None else "—")),
                Text(str(cp.get("dynamic_range_span") if cp.get("dynamic_range_span") is not None else "—")),
                Text(status_txt, style="green" if est else "yellow"),
            )
        console.print(cal_table)

    waiver_rows = review.get("assumption_waivers") or []
    unverified_rows = review.get("unverified_assumptions") or []
    if waiver_rows or unverified_rows:
        assump_table = Table(title="Assumption Waivers & Unverified Assumptions")
        assump_table.add_column("Run", style="cyan")
        assump_table.add_column("ID")
        assump_table.add_column("Status", style="yellow")
        assump_table.add_column("Claim")
        assump_table.add_column("Waiver / Note")
        seen_keys: set[tuple[str, str]] = set()
        for row in [*waiver_rows, *unverified_rows]:
            key = (str(row.get("run_id", "")), str(row.get("id", "")))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            assump_table.add_row(
                Text(str(row.get("run_id", ""))[:8]),
                Text(str(row.get("id", ""))),
                Text(str(row.get("status", "unverified"))),
                Text(str(row.get("claim", ""))),
                Text(str(row.get("waiver", "") or "—")),
            )
        console.print(assump_table)

    # AC-12 slice (Phase 2a, #4552): informational, non-gating blast-radius status.
    # campaigns.review_campaign() always populates these keys when catalog_dir was
    # passed; .get() with a "clean" default covers the case it wasn't (e.g. a caller
    # that never passes catalog_dir at all).
    blast_radius_status = review.get("blast_radius_status", "clean")
    claim_blast_radius_status = review.get("claim_blast_radius_status", "clean")
    if blast_radius_status != "clean" or claim_blast_radius_status != "clean":
        style = "bold red" if "affected" in (blast_radius_status, claim_blast_radius_status) else "yellow"
        console.print(
            Text(
                f"Blast radius: campaign={blast_radius_status}, "
                f"claim={claim_blast_radius_status}",
                style=style,
            )
        )
    else:
        console.print(Text("Blast radius: clean", style="dim"))

    # Direction & Avenue Health (#3353)
    direction = review.get("direction") or {}
    if isinstance(direction, dict) and direction:
        rec = direction.get("record") or {}
        headroom = direction.get("headroom_status") or {}
        unrun_arms = direction.get("unrun_arms") or []
        stale_siblings = direction.get("stale_open_siblings") or []
        rollup = direction.get("avenue_rollup") or {}
        has_dir_content = bool(
            rec.get("avenue_id")
            or headroom.get("metric_role")
            or headroom.get("target_metric")
            or unrun_arms
            or stale_siblings
            or rollup.get("circling_detected")
        )
        if has_dir_content:
            dir_table = Table(title="Direction & Avenue Health")
            dir_table.add_column("Check", style="cyan")
            dir_table.add_column("Status")
            if rec.get("avenue_id"):
                dir_table.add_row("Avenue", str(rec["avenue_id"]))
            if headroom.get("metric_role") or headroom.get("target_metric"):
                hr_detail = (
                    f"role={headroom.get('metric_role') or 'unset'}, "
                    f"target={headroom.get('target_metric') or '—'}, "
                    f"end={headroom.get('end_metric') or '—'}, "
                    f"headroom_run={headroom.get('headroom_run_id') or 'none'}"
                )
                if headroom.get("headroom_waiver"):
                    hr_detail += f" (waived by {headroom.get('headroom_waiver_owner') or '?'})"
                dir_table.add_row("Headroom", hr_detail)
            if unrun_arms:
                dir_table.add_row(
                    "Unrun Arms",
                    ", ".join(str(a.get("arm_id") or a.get("sidecar_path", "?")) for a in unrun_arms),
                )
            if stale_siblings:
                dir_table.add_row(
                    "Stale Open Siblings",
                    ", ".join(
                        f"{s.get('campaign_id', '')[:8]}({s.get('name', '?')})"
                        for s in stale_siblings
                    ),
                )
            if rollup:
                c_txt = (
                    f"CIRCLING DETECTED ({rollup.get('reopen_without_scope_change_count', 0)}/"
                    f"{rollup.get('circling_reopen_limit_k', 2)})"
                    if rollup.get("circling_detected")
                    else f"ok (reopens={rollup.get('reopen_without_scope_change_count', 0)})"
                )
                dir_table.add_row("Avenue Circling", c_txt)
            console.print(dir_table)

    # Margin-Burn & Headroom Ratchet (#4023)
    ratchet = review.get("ratchet") or {}
    if isinstance(ratchet, dict) and (ratchet.get("runs_evaluated") or 0) > 0:
        rb_table = Table(title="Margin-Burn & Headroom Ratchet")
        rb_table.add_column("Run", style="cyan")
        rb_table.add_column("Status")
        rb_table.add_column("Pareto Quadrant")
        rb_table.add_column("Objective Gain")
        rb_table.add_column("Max Margin Burn")
        rb_table.add_column("Max Utilization")
        rb_table.add_column("Burned Gates")
        for pr in ratchet.get("pareto_runs", []):
            rel_gain = pr.get("objective_rel_gain")
            gain_str = f"{rel_gain:+.1%}" if isinstance(rel_gain, (int, float)) else "—"
            burn = pr.get("max_margin_burn")
            burn_str = f"{burn:+.3f}" if isinstance(burn, (int, float)) else "—"
            util = pr.get("max_utilization")
            util_str = f"{util:.3f}" if isinstance(util, (int, float)) else "—"
            burned = pr.get("burned_gates") or []
            burned_str = (
                ", ".join(f"{bg.get('metric', '?')}({bg.get('gate_status', '?')})" for bg in burned)
                or "—"
            )
            rb_table.add_row(
                Text(str(pr.get("run_id", ""))[:8]),
                Text(str(pr.get("status", ""))),
                Text(str(pr.get("pareto_quadrant", ""))),
                Text(gain_str),
                Text(burn_str),
                Text(util_str),
                Text(burned_str),
            )
        console.print(rb_table)


def _get_status_color(status: str) -> str:
    """Return Rich color style for status."""
    return {"completed": "green", "failed": "red", "running": "yellow"}.get(status, "dim")


def _get_outcome_color(outcome: str) -> str:
    """Return Rich color style for outcome."""
    return {
        "pass": "green",
        "fail": "red",
        "error": "bold red",
        "marginal": "yellow",
        "invalid_measurement": "bold magenta",
    }.get(outcome, "dim")


def _format_duration(duration_s: float) -> str:
    """Format duration in seconds as human-readable string."""
    if duration_s < 60:
        return f"{duration_s:.1f}s"
    else:
        minutes = int(duration_s // 60)
        seconds = int(duration_s % 60)
        return f"{minutes}m {seconds}s"


def render_popper_summary(popper_data: dict | None, console: Console | None = None) -> None:
    """Render POPPER sequential test summary table.

    Prints nothing if popper_data is None (non-sequential campaign).

    Args:
        popper_data: Dictionary with keys 'mode', 'stopping_threshold', 'threshold_met', 'scripts'
        console: Rich Console instance. If None, creates a default Console.
    """
    if popper_data is None:
        return

    if console is None:
        console = Console()

    threshold = popper_data.get("stopping_threshold")
    scripts = popper_data.get("scripts", [])
    overall_met = popper_data.get("threshold_met", False)

    alpha_str = f"≈ {1.0 / threshold:.3f}" if threshold and threshold > 0 else "?"

    table = Table(title="POPPER Sequential Test", show_header=True, header_style="bold cyan")
    table.add_column("script_key", style="dim", no_wrap=True, max_width=20)
    table.add_column("n_eff", justify="right")
    table.add_column("n_excl", justify="right")
    table.add_column("E_n", justify="right")
    table.add_column("threshold_met", justify="center")

    for s in scripts:
        ep = s.get("evalue_product", 1.0)
        met = s.get("threshold_met", False)
        met_text = Text("YES", style="bold green") if met else Text("NO", style="bold red")
        key = str(s.get("script_key", ""))
        key_display = key[:18] + ".." if len(key) > 20 else key
        table.add_row(
            key_display,
            str(s.get("n_effective", 0)),
            str(s.get("n_excluded", 0)),
            f"{ep:.2f}" if ep is not None else "—",
            met_text,
        )

    console.print(table)

    if threshold is not None:
        console.print(f"  Stopping threshold : {threshold:.1f}  (alpha {alpha_str})")
        console.print(f"  Scripts in campaign: {len(scripts)}")

    if overall_met:
        console.print(
            Text(
                "  Campaign conclusion: THRESHOLD REACHED — eligible to conclude",
                style="bold green",
            )
        )
    elif scripts:
        below = sum(1 for s in scripts if not s.get("threshold_met", False))
        console.print(
            Text(
                f"  Campaign conclusion: NOT YET REACHED ({below} of {len(scripts)} script(s) below threshold)",
                style="yellow",
            )
        )
    elif popper_data.get("gap"):
        console.print(Text(f"  Campaign conclusion: {popper_data['gap']}", style="yellow"))
    else:
        console.print(Text("  Campaign conclusion: NO RUNS YET", style="dim"))


def render_output_list(run_id: str, files: list[dict], live: bool = False) -> None:
    """Render a list of output files for a run.

    Each file dict contains: path, status, size_bytes, mtime_unix, sha256.
    Status values: "present", "missing", "unreadable".
    If live=True, re-stat each file from filesystem (display only, not persistent).

    Args:
        run_id: Run ID for context
        files: List of file dicts from output_metadata
        live: If True, re-stat files from filesystem
    """
    console = Console()

    if not files:
        console.print(f"[dim]Run {run_id[:8]} has no registered output files.[/dim]")
        return

    # If live, re-stat files
    if live:
        for f in files:
            path_obj = Path(f.get("path", ""))
            try:
                if path_obj.exists():
                    stat = path_obj.stat()
                    f["status"] = "present"
                    f["size_bytes"] = stat.st_size
                    f["mtime_unix"] = stat.st_mtime
                else:
                    f["status"] = "missing"
                    f["size_bytes"] = 0
            except (PermissionError, OSError):
                f["status"] = "unreadable"
                f["size_bytes"] = 0

    # Build table
    table = Table(title=f"Output Files: {run_id[:8]}")
    table.add_column("Path", style="cyan")
    table.add_column("Status", style="yellow")
    table.add_column("Size", style="blue")
    table.add_column("Modified", style="dim")
    table.add_column("SHA256", style="white")

    for f in files:
        path = f.get("path", "")
        path_obj = Path(path)
        # Truncate path: show parent dir + basename
        if len(path) > 50:
            basename = path_obj.name
            parent = path_obj.parent.name
            path_display = f".../{parent}/{basename}"
        else:
            path_display = path

        status = f.get("status", "unknown")
        # Color code status
        if status == "present":
            status_text = Text(status, style="green")
        elif status == "missing":
            status_text = Text(status, style="red")
        elif status == "unreadable":
            status_text = Text(status, style="yellow")
        else:
            status_text = Text(status, style="dim")

        # Format size
        size_bytes = f.get("size_bytes", 0)
        if size_bytes < 1024:
            size_str = f"{size_bytes}B"
        elif size_bytes < 1024 * 1024:
            size_str = f"{size_bytes / 1024:.1f}KB"
        else:
            size_str = f"{size_bytes / (1024 * 1024):.1f}MB"

        # Format mtime
        mtime_unix = f.get("mtime_unix", 0)
        mtime_str = datetime.fromtimestamp(mtime_unix).isoformat()[:19] if mtime_unix > 0 else "—"

        # Format SHA256
        sha256 = f.get("sha256")
        sha256_display = str(sha256)[:8] if sha256 else "—"

        table.add_row(path_display, status_text, size_str, mtime_str, sha256_display)

    console.print(table)


def render_outputs_summary(rows: list[dict], since: str | None = None) -> None:
    """Render a summary of output files across runs.

    Each row: {project: str, run_count: int, file_count: int, total_bytes: int, missing_count: int}

    Args:
        rows: List of aggregated output rows
        since: Time filter description (e.g. "7d", "30d") for context
    """
    console = Console()

    if not rows:
        console.print("[yellow]No output data found.[/yellow]")
        console.print(
            "[dim]Hint: Run 'bth compact' to aggregate output metadata into the warm tier.[/dim]"
        )
        return

    # Build table
    since_str = f" (since {since})" if since else ""
    table = Table(title=f"Output Summary{since_str}")
    table.add_column("Project", style="cyan")
    table.add_column("Runs", style="magenta")
    table.add_column("Files", style="blue")
    table.add_column("Total Size", style="green")
    table.add_column("Missing", style="red")

    total_runs = 0
    total_files = 0
    total_bytes = 0
    total_missing = 0

    for row in rows:
        project = row.get("project", "?")
        run_count = row.get("run_count", 0)
        file_count = row.get("file_count", 0)
        total_b = row.get("total_bytes", 0)
        missing_count = row.get("missing_count", 0)

        total_runs += run_count
        total_files += file_count
        total_bytes += total_b
        total_missing += missing_count

        # Format size
        if total_b < 1024:
            size_str = f"{total_b}B"
        elif total_b < 1024 * 1024:
            size_str = f"{total_b / 1024:.1f}KB"
        elif total_b < 1024 * 1024 * 1024:
            size_str = f"{total_b / (1024 * 1024):.1f}MB"
        else:
            size_str = f"{total_b / (1024 * 1024 * 1024):.1f}GB"

        missing_text = Text(str(missing_count), style="red" if missing_count > 0 else "green")

        table.add_row(project, str(run_count), str(file_count), size_str, missing_text)

    # Add footer with totals
    if len(rows) > 1:
        if total_bytes < 1024:
            total_size_str = f"{total_bytes}B"
        elif total_bytes < 1024 * 1024:
            total_size_str = f"{total_bytes / 1024:.1f}KB"
        elif total_bytes < 1024 * 1024 * 1024:
            total_size_str = f"{total_bytes / (1024 * 1024):.1f}MB"
        else:
            total_size_str = f"{total_bytes / (1024 * 1024 * 1024):.1f}GB"

        total_missing_text = Text(str(total_missing), style="red" if total_missing > 0 else "green")
        table.add_row(
            "[bold]TOTAL[/bold]",
            str(total_runs),
            str(total_files),
            total_size_str,
            total_missing_text,
        )

    console.print(table)
