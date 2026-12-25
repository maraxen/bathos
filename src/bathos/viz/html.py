"""Static HTML export for bathos catalog."""

from __future__ import annotations

import contextlib
import importlib.resources
import json
import logging
import sys
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape
from markupsafe import Markup

from bathos.campaigns import Campaign
from bathos.index import catalog_readable
from bathos.schema import Run, capped_evalue_sql
from bathos.viz.data import CampaignDisplay, RunDisplay, project_campaign, project_run

logger = logging.getLogger(__name__)


def _load_static_asset(filename: str) -> str:
    """Load a static asset from src/bathos/viz/static/.

    Args:
        filename: Name of the file to load (e.g., 'alpine.min.js')

    Returns:
        The file contents as a string

    Raises:
        RuntimeError: If the file cannot be loaded
    """
    try:
        files = importlib.resources.files("bathos.viz")
        static_file = files.joinpath("static", filename)
        return static_file.read_text(encoding="utf-8")
    except Exception as e:
        raise RuntimeError(f"Failed to load static asset {filename}: {e}") from e


def _project_campaigns(
    campaigns: list[Campaign],
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> list[CampaignDisplay]:
    """Project campaigns to CampaignDisplay TypedDicts with aggregates.

    For each campaign, queries DuckDB for outcome aggregates if catalog_dir
    is provided. If catalog_dir is None, uses zeroed aggregates.

    Args:
        campaigns: List of Campaign objects
        catalog_dir: Optional path to catalog directory with bathos.db

    Returns:
        List of CampaignDisplay TypedDicts with aggregates populated
    """
    results: list[CampaignDisplay] = []

    for campaign in campaigns:
        aggregates: dict = {
            "run_count": 0,
            "outcome_distribution": {},
            "residual_rate": 0.0,
            "bypass_rate": 0.0,
            "unknown_rate": 0.0,
            "anomalies": [],
            "stopping_threshold": campaign.stopping_threshold,
            "evalue_trajectory": [],
        }

        # Query DuckDB for aggregates if catalog_dir provided and readable.
        # (Review finding, post-4727b872: this site had no existence guard at
        # all -- it relied on connect_read's flag-off `missing="empty"`
        # fallback plus the broad `except Exception` below to degrade
        # gracefully. That happened to work, but every other migrated call
        # site guards explicitly with `catalog_readable`, and a bare
        # `.exists()` guard here would have gone stale after cut-over the
        # same way the others did -- so it gets the same explicit guard.)
        if catalog_dir is not None and catalog_readable(catalog_dir):
            try:
                from bathos.index import connect_read

                conn = connect_read(catalog_dir, read_only=True)
                try:
                    agg_sql = """
                        SELECT outcome, COUNT(*) AS n,
                          COUNT(*) FILTER (WHERE outcome_is_residual) AS n_residual,
                          COUNT(*) FILTER (WHERE sidecar_mode = 'bypassed') AS n_bypassed,
                          COUNT(*) FILTER (WHERE outcome IN ('unknown', '')) AS n_unknown
                        FROM runs WHERE campaign_id = ? GROUP BY outcome
                    """

                    rows = conn.execute(agg_sql, [campaign.id]).fetchall()
                    col_names = [d[0] for d in conn.description]
                    row_dicts = [dict(zip(col_names, row)) for row in rows]

                    stopping_threshold = campaign.stopping_threshold
                    evalue_trajectory: list[dict] = []
                    if campaign.mode == "sequential":
                        try:
                            if stopping_threshold is None:
                                thr_row = conn.execute(
                                    "SELECT stopping_threshold FROM campaigns WHERE id = ?",
                                    [campaign.id],
                                ).fetchone()
                                if thr_row and thr_row[0] is not None:
                                    stopping_threshold = float(thr_row[0])
                            seq_rows = conn.execute(
                                f"""
                                SELECT cr.seq_position, cr.run_id, r.outcome, {capped_evalue_sql()}
                                FROM campaign_runs cr
                                INNER JOIN runs r ON cr.run_id = r.id
                                WHERE cr.campaign_id = ? AND cr.evalue IS NOT NULL
                                ORDER BY cr.seq_position ASC NULLS LAST, r.timestamp ASC, cr.run_id ASC
                                """,
                                [campaign.id],
                            ).fetchall()
                            evalue_trajectory = [
                                {
                                    "seq_position": srow[0],
                                    "run_id": srow[1],
                                    "outcome": srow[2] or "",
                                    "evalue": float(srow[3]),
                                }
                                for srow in seq_rows
                            ]
                        except Exception:
                            evalue_trajectory = []
                finally:
                    conn.close()

                # Aggregate results
                run_count = sum(r["n"] for r in row_dicts)
                outcome_distribution = {r["outcome"]: r["n"] for r in row_dicts}
                n_residual = sum(r["n_residual"] for r in row_dicts)
                n_bypassed = sum(r["n_bypassed"] for r in row_dicts)
                n_unknown = sum(r["n_unknown"] for r in row_dicts)

                residual_rate = n_residual / run_count if run_count else 0.0
                bypass_rate = n_bypassed / run_count if run_count else 0.0
                unknown_rate = n_unknown / run_count if run_count else 0.0

                aggregates = {
                    "run_count": run_count,
                    "outcome_distribution": outcome_distribution,
                    "residual_rate": residual_rate,
                    "bypass_rate": bypass_rate,
                    "unknown_rate": unknown_rate,
                    "anomalies": [],
                    "stopping_threshold": stopping_threshold,
                    "evalue_trajectory": evalue_trajectory,
                }
            except Exception as exc:
                # If DuckDB query fails, use zeroed aggregates
                logger.debug("Could not query campaign aggregates for %s: %s", campaign.id, exc)

        c_banners: list[dict[str, Any]] = []
        c_verdicts: list[dict[str, Any]] = []
        if workspace_root is not None:
            with contextlib.suppress(Exception):
                from bathos.verdicts import (
                    _id_or_path_matches,
                    discover_verdicts,
                    resolve_supersession_banners,
                )

                c_banners = resolve_supersession_banners(
                    workspace_root, campaign_ids=[campaign.id]
                )
                c_verdicts = [
                    v.to_dict()
                    for v in discover_verdicts(
                        workspace_root,
                        include_findings=True,
                        include_docs=True,
                        attach_banners=True,
                    )
                    if any(_id_or_path_matches(campaign.id, cid) for cid in v.campaign_ids)
                ]
        results.append(
            project_campaign(
                campaign,
                aggregates,
                supersession_banners=c_banners,
                verdict_metadata=c_verdicts,
            )
        )

    return results


def _resolve_viz_workspace_root(workspace_root: Path | None) -> Path | None:
    if workspace_root is not None:
        return Path(workspace_root).resolve()
    with contextlib.suppress(Exception):
        from bathos.workspace import resolve_workspace

        return resolve_workspace().fs_root
    return None


def render_html_report(
    runs: list[Run],
    campaigns: list[Campaign] | None = None,
    catalog_state: str = "warm",
    catalog_dir: Path | None = None,
    total_run_count: int | None = None,
    workspace_root: Path | None = None,
    parity_link: bool = False,
) -> str:
    """Render runs and campaigns to a static HTML report.

    Loads Alpine.js and Pico CSS inline, projects runs and campaigns to
    display format, renders Jinja2 template, and injects a data blob as
    window.__BATHOS_DATA__ for client-side application state.

    Args:
        runs: List of Run objects to display
        campaigns: Optional list of Campaign objects to display
        catalog_state: State label for catalog ("warm" or "cool"), passed to template
        catalog_dir: Optional path to catalog directory for campaign aggregates
        total_run_count: Optional total run count to display (defaults to len(runs))
        parity_link: Show a link to the read-only ``/parity`` pages in the navigation

    Returns:
        HTML string ready for writing to file

    Raises:
        RuntimeError: If static assets cannot be loaded
        TemplateError: If Jinja2 template rendering fails
    """
    # Load static assets
    alpine_js = _load_static_asset("alpine.min.js")
    pico_css = _load_static_asset("pico.min.css")

    ws_root = _resolve_viz_workspace_root(workspace_root)
    all_verdicts = []
    if ws_root is not None:
        with contextlib.suppress(Exception):
            from bathos.verdicts import discover_verdicts

            all_verdicts = discover_verdicts(
                ws_root, include_findings=True, include_docs=True, attach_banners=True
            )

    # Project runs and campaigns
    run_displays: list[RunDisplay] = []
    for run in runs:
        r_banners: list[dict[str, Any]] = []
        r_verdicts: list[dict[str, Any]] = []
        if ws_root is not None:
            with contextlib.suppress(Exception):
                from bathos.verdicts import _id_or_path_matches, resolve_supersession_banners

                r_banners = resolve_supersession_banners(
                    ws_root,
                    run_ids=[run.id],
                    campaign_ids=[run.campaign_id] if run.campaign_id else (),
                    postmortem_path=run.postmortem_path or "",
                )
                r_verdicts = [
                    v.to_dict()
                    for v in all_verdicts
                    if any(_id_or_path_matches(run.id, vr) for vr in v.run_ids)
                    or (
                        run.campaign_id
                        and any(_id_or_path_matches(run.campaign_id, vc) for vc in v.campaign_ids)
                    )
                ]
        run_displays.append(
            project_run(run, supersession_banners=r_banners, verdict_metadata=r_verdicts)
        )

    campaign_displays: list[CampaignDisplay] = _project_campaigns(
        campaigns or [], catalog_dir, workspace_root=ws_root
    )
    if ws_root is not None and runs and campaign_displays:
        # Also propagate run-linked banners onto campaigns whose member runs appear in `runs`
        with contextlib.suppress(Exception):
            from bathos.verdicts import resolve_supersession_banners

            runs_by_campaign: dict[str, list[str]] = {}
            for run in runs:
                if run.campaign_id:
                    runs_by_campaign.setdefault(run.campaign_id, []).append(run.id)
            for cd in campaign_displays:
                c_run_ids = runs_by_campaign.get(cd["id"], [])
                if c_run_ids:
                    extra_banners = resolve_supersession_banners(
                        ws_root, campaign_ids=[cd["id"]], run_ids=c_run_ids
                    )
                    seen_bt = {b.get("banner_text") for b in cd["supersession_banners"]}
                    for eb in extra_banners:
                        if eb.get("banner_text") not in seen_bt:
                            cd["supersession_banners"].append(eb)
                            seen_bt.add(eb.get("banner_text"))

    # Build data blob for embedding
    data_blob = {
        "runs": run_displays,
        "campaigns": campaign_displays,
        "catalog_state": catalog_state,
    }

    # Serialize data blob safely for inline <script> embedding
    data_json = (
        json.dumps(data_blob)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    # Mark pre-validated inline SVG charts as safe Markup for Jinja2 autoescape
    for campaign_display in campaign_displays:
        if campaign_display["en_chart_svg"]:
            campaign_display["en_chart_svg"] = Markup(campaign_display["en_chart_svg"])

    # Render template with autoescaping enabled
    env = Environment(
        loader=PackageLoader("bathos.viz", "templates"),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template("index.html")
    html = template.render(
        alpine_js=Markup(alpine_js),
        pico_css=Markup(pico_css),
        data_json=Markup(data_json),
        catalog_state=catalog_state,
        runs=run_displays,
        campaigns=campaign_displays,
        total_run_count=total_run_count if total_run_count is not None else len(run_displays),
        parity_link=parity_link,
    )

    return html


def estimate_html_size(html: str) -> float:
    """Estimate HTML size in megabytes.

    Args:
        html: HTML string

    Returns:
        Size in MB
    """
    return len(html) / (1024 * 1024)


def export_html(
    runs: list[Run],
    campaigns: list[Campaign] | None = None,
    output_path: str | None = None,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> tuple[str, bool]:
    """Export runs and campaigns to a static HTML file.

    Args:
        runs: List of Run objects to export
        campaigns: Optional list of Campaign objects to export
        output_path: Path to write HTML to (defaults to "report.html")
        catalog_dir: Optional path to catalog directory for campaign aggregates
        workspace_root: Optional workspace root for verdict/banner resolution

    Returns:
        Tuple of (output_path, size_warning_issued)
            output_path: Path where HTML was written
            size_warning_issued: True if file size exceeded 5 MB (warning printed to stderr)
    """
    if output_path is None:
        output_path = "report.html"

    # Render report
    html = render_html_report(
        runs,
        campaigns=campaigns,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
    )

    # Check size and warn if too large
    size_mb = estimate_html_size(html)
    size_warning = False
    if size_mb > 5.0:
        print(
            f"Warning: HTML report is {size_mb:.1f} MB (> 5 MB). "
            "Consider filtering runs or compressing.",
            file=sys.stderr,
        )
        size_warning = True

    # Write to file
    Path(output_path).write_text(html, encoding="utf-8")

    return output_path, size_warning
