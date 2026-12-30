"""FastAPI local visualization server for `bth view`.

Besides the catalog dashboard at ``GET /``, the server exposes read-only parity explorer
pages (spec #4253, Phase 2). Every parity read goes through :mod:`bathos.viz.parity_data`; a
request value is never turned into a filesystem path here, and no route serves the bytes of a
store member.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from markupsafe import Markup

from bathos.campaigns import Campaign
from bathos.parity.report import render_report_html
from bathos.schema import Run
from bathos.viz import parity_data as pd
from bathos.viz.data import project_run
from bathos.viz.html import _load_static_asset, render_html_report
from bathos.viz.parity_data import store_source_label

_PARITY_ENV = Environment(
    loader=PackageLoader("bathos.viz", "templates"),
    autoescape=select_autoescape(["html", "xml"]),
)
_VERSION_RE = re.compile(r"[1-9][0-9]{0,8}")
_PAIR_SEP = ".."
_NO_STORE_HINT = (
    "Set a parity store with bth view --parity-store DIR, the BTH_PARITY_STORE environment "
    "variable, [tool.bathos.parity] store in the nearest pyproject.toml, or [parity] store in "
    "~/.config/bathos/config.toml. Then reload this page."
)


def create_app(
    runs: list[Run],
    campaigns: list[Campaign] | None = None,
    total_run_count: int | None = None,
    workspace_root: Path | None = None,
    parity_store: str | None = None,
    parity_link: bool = False,
) -> FastAPI:
    """Create a FastAPI app that serves a pre-rendered HTML report.

    Args:
        runs: List of Run objects to display
        campaigns: Optional list of Campaign objects to display
        total_run_count: Optional total run count (defaults to len(runs))
        workspace_root: Optional workspace root for verdict/banner resolution and the
            project root used to resolve the parity store
        parity_store: Optional explicit parity store directory for the ``/parity`` pages.
            When omitted, the store is resolved from the environment and config files.
        parity_link: Show a link to ``/parity`` on the main page. Off by default so that
            ``GET /`` is unchanged for callers that pass no new arguments.

    Returns:
        FastAPI app with a GET / endpoint returning the HTML report, and read-only
        ``/parity`` and ``/runs/<run_id>`` pages
    """
    # Pre-render the HTML report
    html_content = render_html_report(
        runs,
        campaigns=campaigns or [],
        total_run_count=total_run_count,
        workspace_root=workspace_root,
        parity_link=parity_link,
    )

    # Create FastAPI app
    app = FastAPI(title="bathos dashboard")

    @app.get("/", response_class=HTMLResponse)
    def get_report() -> str:
        """Return the pre-rendered HTML report."""
        return html_content

    _register_parity_routes(app, runs, workspace_root, parity_store)
    return app


def _page(template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
    """Render one parity page with the bundled Pico stylesheet (no external requests)."""
    ctx.setdefault("hint", _NO_STORE_HINT)
    ctx.setdefault("row_state", pd.row_state)
    ctx.setdefault("row_note", pd.row_note)
    store = ctx.get("store")
    ctx["store_label"] = (
        store_source_label(str(store.get("source", "")))
        if isinstance(store, dict) and store.get("configured")
        else ""
    )
    html = _PARITY_ENV.get_template(template).render(
        pico_css=Markup(_load_static_asset("pico.min.css")), **ctx
    )
    return HTMLResponse(html, status_code=status)


def _version_arg(raw: str | None) -> tuple[int | None, bool]:
    """Parse an optional positive version query value. Returns ``(value, ok)``."""
    if raw is None or raw == "":
        return None, True
    if _VERSION_RE.fullmatch(raw) is None:
        return None, False
    return int(raw), True


def _status_code(status: str) -> int:
    """Map a data-layer status to HTTP. Store and reader states are shown with 200."""
    if status == "invalid_id":
        return 400
    if status == "not_found":
        return 404
    return 200


def _render_body(report: dict[str, Any]) -> tuple[str | None, str]:
    """Render the report body with ``render_report_html``. Returns ``(html, "")`` or ``(None, why)``.

    The renderer verifies T0-T2 first and raises on anything it cannot check, so any failure
    here becomes a fallback page rather than a server error. The reason names only the type.
    """
    try:
        return render_report_html(report), ""
    except Exception as exc:
        return None, f"renderer raised {type(exc).__name__}"


def _evidence_run_needs_check(item: dict[str, Any]) -> bool:
    """True unless every field of the report's evidence-run entry is known to be good.

    An outcome that is empty (no sidecar outcome was recorded) or ``pass`` counts as good.
    """
    git_hash = item.get("git_hash")
    source = item.get("git_provenance_source")
    return (
        item.get("status") != "completed"
        or item.get("outcome") not in (None, "", "pass")
        or item.get("validity_state") != "current"
        or item.get("is_hidden") is not False
        or item.get("git_dirty") is not False
        or not (isinstance(git_hash, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", git_hash))
        or not isinstance(source, str)
        or source in ("", "none")
        or item.get("git_group_status") not in (None, "ok")
    )


def _run_banners(
    workspace_root: Path | None, run: Run
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Supersession banners and verdict metadata, as the main page computes them."""
    banners: list[dict[str, Any]] = []
    verdicts: list[dict[str, Any]] = []
    if workspace_root is None:
        return banners, verdicts
    with contextlib.suppress(Exception):
        from bathos.verdicts import (
            _id_or_path_matches,
            discover_verdicts,
            resolve_supersession_banners,
        )

        banners = resolve_supersession_banners(
            workspace_root,
            run_ids=[run.id],
            campaign_ids=[run.campaign_id] if run.campaign_id else (),
            postmortem_path=run.postmortem_path or "",
        )
        all_verdicts = discover_verdicts(
            workspace_root, include_findings=True, include_docs=True, attach_banners=True
        )
        verdicts = [
            v.to_dict()
            for v in all_verdicts
            if any(_id_or_path_matches(run.id, vr) for vr in v.run_ids)
            or (
                run.campaign_id
                and any(_id_or_path_matches(run.campaign_id, vc) for vc in v.campaign_ids)
            )
        ]
    return banners, verdicts


def _report_groups(record_id: str, rows: list[pd.ParityRecordRow]) -> list[dict[str, Any]]:
    """Report versions of one record, grouped by record_sha256, with verdicts and diff links."""
    qid = quote(record_id)
    by_sha: dict[str, list[pd.ParityRecordRow]] = {}
    for row in rows:
        if row["status"] in ("ok", "superseded") and row["record_sha256"]:
            by_sha.setdefault(row["record_sha256"], []).append(row)
    groups: list[dict[str, Any]] = []
    for sha in sorted(by_sha):
        versions = sorted(by_sha[sha], key=lambda r: r["version"])
        groups.append(
            {
                "sha": sha,
                "versions": [
                    {
                        "version": v["version"],
                        "state": pd.row_state(v),
                        "note": pd.row_note(v),
                        "verdicts": v["verdicts"],
                        "overall": v["overall"],
                        "not_established": v["not_established"],
                        "file": v["file"],
                        "graded_by": v["graded_by"],
                        "run_by": v["run_by"],
                        "not_checked": v["not_checked"],
                        "href": f"/parity/records/{qid}?"
                        + urlencode({"record_sha256": sha, "report_version": v["version"]}),
                    }
                    for v in versions
                ],
                "diffs": [
                    {
                        "a": a["version"],
                        "b": b["version"],
                        "href": f"/parity/records/{qid}/diff/{sha}{_PAIR_SEP}{sha}?"
                        + urlencode({"version_a": a["version"], "version_b": b["version"]}),
                    }
                    for a, b in zip(versions, versions[1:], strict=False)
                ],
            }
        )
    return groups


def _register_parity_routes(
    app: FastAPI,
    runs: list[Run],
    workspace_root: Path | None,
    parity_store: str | None,
) -> None:
    root = workspace_root

    def _listing() -> pd.ParityRecordListing:
        return pd.list_parity_records(project_root=root, parity_store=parity_store)

    @app.get("/parity", response_class=HTMLResponse)
    def parity_list() -> HTMLResponse:
        listing = _listing()
        return _page(
            "parity_list.html",
            title="Parity records",
            listing=listing,
            store=listing["store"],
            store_status=listing["status"],
            store_reason=listing["reason"],
            max_listed=pd.MAX_LISTED_RECORDS,
        )

    @app.get("/parity/records/{record_id}")
    def parity_record(record_id: str, request: Request) -> Response:
        with pd.shared_index():
            return _parity_record(record_id, request)

    def _parity_record(record_id: str, request: Request) -> Response:
        qp = request.query_params
        sha = qp.get("record_sha256") or None
        version, version_ok = _version_arg(qp.get("report_version"))
        if not version_ok:
            return _page(
                "parity_message.html",
                400,
                title="Bad request",
                heading="Bad report_version",
                message="report_version must be a positive integer.",
                store=None,
                store_status="",
                store_reason="",
                hint="",
            )
        view = pd.load_parity_record_report(
            record_id,
            record_sha256=sha,
            report_version=version,
            project_root=root,
            parity_store=parity_store,
        )
        if qp.get("body") == "1":
            if view["status"] != "ok" or view["report"] is None:
                return HTMLResponse(
                    f"<p>No report body: {view['status']}</p>",
                    status_code=_status_code(view["status"]),
                )
            body_html, why = _render_body(view["report"])
            if body_html is None:
                return HTMLResponse(f"<p>Report body not rendered: {why}</p>", status_code=200)
            return HTMLResponse(body_html, headers={"X-Content-Type-Options": "nosniff"})

        rows_view = pd.list_parity_record_rows(
            record_id, project_root=root, parity_store=parity_store
        )
        rows = rows_view["rows"]
        unattributed = rows_view["unattributed"]
        if view["status"] == "not_configured":
            return _page(
                "parity_record.html",
                200,
                title=f"Record {record_id}",
                record_id=record_id,
                view=view,
                rows=[],
                store=view["store"],
                store_status="not_configured",
                store_reason="",
                hint=_NO_STORE_HINT,
            )
        if view["status"] == "not_found" and not rows and not unattributed:
            return _page(
                "parity_message.html",
                404,
                title="Unknown record",
                heading=f"No record {record_id}",
                message=view["reason"] or "No report for this record id.",
                store=view["store"],
                store_status="ok",
                store_reason="",
                hint="",
            )
        if view["status"] != "ok":
            # 404 when a requested sha or version is missing, or when no file names this id. The
            # page still lists unreadable files, since one of them may hold the record.
            asked = sha is not None or version is not None
            if view["status"] == "not_found":
                code = 404 if asked or not rows else 200
            else:
                code = _status_code(view["status"])
            return _page(
                "parity_record.html",
                code,
                title=f"Record {record_id}",
                record_id=record_id,
                view=view,
                rows=[r for r in rows if r["status"] not in ("error", "conflict")],
                error_rows=[r for r in rows if r["status"] in ("error", "conflict")],
                imported_rows=[],
                unattributed=unattributed,
                store=view["store"],
                store_status="error" if view["status"] == "error" else "ok",
                store_reason=view["reason"] if view["status"] == "error" else "",
                hint="",
            )
        return _record_ok_page(record_id, view, rows, root, parity_store, unattributed)

    def _record_ok_page(
        record_id: str,
        view: pd.ParityReportView,
        rows: list[pd.ParityRecordRow],
        project_root: Path | None,
        store_arg: str | None,
        unattributed: list[pd.ParityRecordRow],
    ) -> HTMLResponse:
        sha = view["record_sha256"]
        versions = sorted(
            (r for r in rows if r["record_sha256"] == sha and r["status"] in ("ok", "superseded")),
            key=lambda r: r["version"],
        )
        ok_rows = [r for r in versions if r["status"] == "ok"]
        latest_row = ok_rows[-1] if ok_rows else None
        latest = latest_row["version"] if latest_row else view["version"]
        latest_reason = latest_row["reason"] if latest_row else ""
        members = pd.summarise_parity_bundle_members(
            record_id,
            record_sha256=sha,
            report_version=view["version"],
            project_root=project_root,
            parity_store=store_arg,
        )
        body_html, render_reason = _render_body(view["report"] or {})
        frame_src = (
            "/parity/records/"
            + quote(record_id)
            + "?"
            + urlencode({"body": 1, "record_sha256": sha, "report_version": view["version"]})
        )
        diff_pairs = [
            {
                "a": a["version"],
                "b": b["version"],
                "href": f"/parity/records/{quote(record_id)}/diff/{sha}{_PAIR_SEP}{sha}"
                + "?"
                + urlencode({"version_a": a["version"], "version_b": b["version"]}),
            }
            for a, b in zip(versions, versions[1:], strict=False)
        ]
        cells = view["report"].get("cells", []) if view["report"] else []
        env = (view["report"] or {}).get("environment")
        raw_runs = env.get("evidence_runs") if isinstance(env, dict) else None
        loaded_ids = {r.id for r in runs}
        evidence = [
            {
                "run_id": str(item.get("run_id", "")),
                "status": str(item.get("status", "")),
                "outcome": str(item.get("outcome") or ""),
                "validity_state": str(item.get("validity_state") or ""),
                "git_dirty": item.get("git_dirty") is True,
                "check": _evidence_run_needs_check(item),
                "loaded": str(item.get("run_id", "")) in loaded_ids,
            }
            for item in (raw_runs if isinstance(raw_runs, list) else [])
            if isinstance(item, dict)
        ]
        return _page(
            "parity_record.html",
            200,
            title=f"Record {record_id}",
            record_id=record_id,
            view=view,
            rows=rows,
            versions=versions,
            chosen=next((r for r in versions if r["version"] == view["version"]), None),
            latest=latest,
            superseded=view["version"] != latest,
            latest_reason=latest_reason,
            error_rows=[r for r in rows if r["status"] in ("error", "conflict")],
            imported_rows=[r for r in rows if r["status"] == "imported"],
            unattributed=unattributed,
            tier=view["tier_chain"],
            members=members,
            has_body=body_html is not None,
            render_reason=render_reason,
            frame_src=frame_src,
            fallback_cells=[
                {"cell_id": str(c.get("cell_id", "")), "verdict": str(c.get("verdict", ""))}
                for c in cells
                if isinstance(c, dict)
            ],
            diff_pairs=diff_pairs,
            evidence=evidence,
            store=view["store"],
            store_status="ok",
            store_reason="",
            hint="",
        )

    @app.get("/parity/records/{record_id}/history", response_class=HTMLResponse)
    def parity_history(record_id: str) -> HTMLResponse:
        history = pd.list_parity_record_history(
            record_id, project_root=root, parity_store=parity_store
        )
        rows_view = pd.list_parity_record_rows(
            record_id, project_root=root, parity_store=parity_store
        )
        rows = rows_view["rows"]
        groups = _report_groups(record_id, rows) if rows_view["status"] == "ok" else []
        return _page(
            "parity_history.html",
            _status_code(history["status"]),
            title=f"History {record_id}",
            record_id=record_id,
            history=history,
            report_groups=groups,
            error_rows=[r for r in rows if r["status"] in ("error", "conflict")],
            imported_rows=[r for r in rows if r["status"] == "imported"],
            unattributed=rows_view["unattributed"],
            store=history["store"],
            store_status="not_configured" if history["status"] == "not_configured" else "ok",
            store_reason="",
            hint=_NO_STORE_HINT if history["status"] == "not_configured" else "",
        )

    @app.get("/parity/records/{record_id}/diff/{pair}", response_class=HTMLResponse)
    def parity_diff(record_id: str, pair: str, request: Request) -> HTMLResponse:
        qp = request.query_params
        version_a, ok_a = _version_arg(qp.get("version_a"))
        version_b, ok_b = _version_arg(qp.get("version_b"))
        if _PAIR_SEP not in pair or not (ok_a and ok_b):
            return _page(
                "parity_message.html",
                400,
                title="Bad request",
                heading="Bad diff request",
                message="Use /diff/<record_sha256>..<record_sha256>, with optional integer "
                "version_a and version_b.",
                store=None,
                store_status="",
                store_reason="",
                hint="",
            )
        sha_a, sha_b = pair.split(_PAIR_SEP, 1)
        diff = pd.diff_parity_record_reports(
            record_id,
            sha_a,
            sha_b,
            version_a=version_a,
            version_b=version_b,
            project_root=root,
            parity_store=parity_store,
        )
        diff_json = (
            json.dumps(diff["diff"], indent=2, sort_keys=True, default=str)
            if diff["status"] == "ok" and diff["diff"] is not None
            else ""
        )
        return _page(
            "parity_diff.html",
            _status_code(diff["status"]),
            title=f"Diff {record_id}",
            record_id=record_id,
            diff=diff,
            diff_json=diff_json,
            store=diff["store"],
            store_status=diff["status"] if diff["status"] in ("error", "not_configured") else "ok",
            store_reason=diff["reason"] if diff["status"] == "error" else "",
            hint=_NO_STORE_HINT if diff["status"] == "not_configured" else "",
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def run_page(run_id: str) -> HTMLResponse:
        run = next((r for r in runs if r.id == run_id), None)
        if run is None:
            return _page(
                "parity_message.html",
                404,
                title="Run not loaded",
                heading=f"No loaded run {run_id}",
                message="Only the runs that bth view loaded are searched: up to 1000, "
                "filtered by project.",
                store=None,
                store_status="",
                store_reason="",
                hint="",
            )
        banners, verdicts = _run_banners(root, run)
        display = project_run(run, supersession_banners=banners, verdict_metadata=verdicts)
        return _page(
            "run_page.html",
            title=f"Run {run_id}",
            run=display,
            store=None,
            store_status="",
            store_reason="",
            hint="",
        )


def run_server(
    runs: list[Run],
    campaigns: list[Campaign] | None = None,
    total_run_count: int | None = None,
    host: str = "127.0.0.1",
    port: int = 8080,
    open_browser: bool = True,
    workspace_root: Path | None = None,
    parity_store: str | None = None,
    parity_link: bool = False,
) -> None:
    """Run the visualization server with optional browser auto-open.

    Args:
        runs: List of Run objects to display
        campaigns: Optional list of Campaign objects to display
        total_run_count: Optional total run count (defaults to len(runs))
        host: Host to bind to (default: 127.0.0.1)
        port: Port to bind to (default: 8080)
        open_browser: Whether to automatically open the browser (default: True)
        workspace_root: Optional workspace root for verdict/banner resolution
        parity_store: Optional explicit parity store directory for the ``/parity`` pages
        parity_link: Show a link to ``/parity`` on the main page

    Raises:
        OSError: If the port is already in use
    """
    # Create the app
    app = create_app(
        runs,
        campaigns=campaigns,
        total_run_count=total_run_count,
        workspace_root=workspace_root,
        parity_store=parity_store,
        parity_link=parity_link,
    )

    # Start browser in daemon thread if requested
    if open_browser:

        def open_browser_later() -> None:
            """Sleep then open the browser."""
            import time

            time.sleep(1)
            webbrowser.open(f"http://{host}:{port}")

        thread = threading.Thread(target=open_browser_later, daemon=True)
        thread.start()

    # Start uvicorn server
    try:
        import uvicorn

        uvicorn.run(app, host=host, port=port, log_level="info")
    except OSError as e:
        if "Address already in use" in str(e):
            raise OSError(f"Port {port} is already in use. Try: bth view --port {port + 1}") from e
        raise
