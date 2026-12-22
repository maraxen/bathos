"""Read-only data for the parity explorer in ``bathos[viz]`` (spec #4253, Phase 2).

The explorer reads a parity store and returns plain typed dicts. Nothing here writes,
and nothing here imports ``bathos.catalog`` or ``bathos.compact``. Request values are never
turned into paths: each id is validated and then looked up in an index built from the
store's own registration and report files. Parsing, upgrades, history, diffs and bundle
summaries come from the existing ``bathos.parity`` modules.

Withheld (WP58) bundle members expose only their ``status`` and ``reason``. Their bytes
are never read.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from bathos.errors import ParityStoreError
from bathos.parity.history import (
    _parse_json_obj,
    _upgrade_if_needed,
    query_parity_history,
)
from bathos.parity.record_config import discover_record_reports
from bathos.parity.report import (
    REPORT_SCHEMA_VERSION,
    _default_report_path,
    _load_withheld_reasons_from_portable,
    _summarize_t3_members,
    verify_report_tier_chain_in_memory,
)
from bathos.parity.report_diff import diff_parity_report_files
from bathos.parity.schema import STANDARD_VERSION
from bathos.parity.store import (
    ParityStore,
    resolve_parity_store,
    validate_safe_store_segment,
)

MAX_LISTED_RECORDS = 1000
"""Maximum rows returned by :func:`list_parity_records`; the total is reported separately."""

_REPORTS_DIR = "reports"
_REGISTRATIONS_DIR = "registrations"
_DECLARATIONS_DIR = "declarations"
_PORTABLE_MANIFEST = "portable_manifest.json"
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_READ_ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, ParityStoreError)


class ParityStoreInfo(TypedDict):
    configured: bool
    source: str
    path: str
    trace: list[str]


class ParityRecordRow(TypedDict):
    status: str  # "ok" | "error" | "no_report"
    record_id: str
    record_sha256: str
    file: str
    schema_status: str
    tool: str
    reason: str


class ParityRecordListing(TypedDict):
    status: str  # "ok" | "not_configured" | "error"
    store: ParityStoreInfo
    records: list[ParityRecordRow]
    total: int
    shown: int
    truncated: bool
    reason: str


class TierChainState(TypedDict):
    verified: bool
    reason: str


class ParityReportView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256: str
    file: str
    report: dict[str, Any] | None
    tier_chain: TierChainState | None
    reason: str


class ParityHistoryView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found"
    store: ParityStoreInfo
    record_id: str
    count: int
    records: list[dict[str, Any]]
    reason: str


class ParityDiffView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256_a: str
    record_sha256_b: str
    diff: dict[str, Any] | None
    reason: str


class ParityBundleMember(TypedDict):
    section: str
    status: str
    id: NotRequired[str]
    full_id: NotRequired[str]
    reason: NotRequired[str]


class ParityBundleView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256: str
    bundle_sha256: str
    withheld_overlay: bool
    counts: dict[str, int]
    members: list[ParityBundleMember]
    reason: str


def _info(configured: bool, source: str, path: str, trace: list[str]) -> ParityStoreInfo:
    return ParityStoreInfo(configured=configured, source=source, path=path, trace=trace)


def _open_store(
    project_root: Path | str | None, parity_store: Path | str | None
) -> tuple[ParityStore | None, ParityStoreInfo, str, str]:
    """Return ``(store, info, status, reason)``. ``store`` is None unless status is ``ok``."""
    start = Path(project_root).resolve() if project_root is not None else Path.cwd().resolve()
    explicit = str(parity_store).strip() if parity_store is not None else ""
    try:
        res = resolve_parity_store(explicit=explicit or None, start_dir=start)
    except _READ_ERRORS as exc:
        return None, _info(False, "error", "", []), "error", str(exc)
    trace = [f"{layer.name}: {layer.status} ({layer.detail})" for layer in res.trace]
    if res.path is None:
        return (
            None,
            _info(False, res.source, "", trace),
            "not_configured",
            "no parity store configured",
        )
    return ParityStore(res.path), _info(True, res.source, str(res.path), trace), "ok", ""


def _check_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ValueError(f"Invalid {field}: expected 64 lowercase hex characters")
    return value


def _is_sha(value: str) -> bool:
    return bool(_SHA_RE.fullmatch(value))


def _row(
    status: str,
    *,
    file: str,
    record_id: str = "",
    record_sha256: str = "",
    schema_status: str = "",
    tool: str = "",
    reason: str = "",
) -> ParityRecordRow:
    return ParityRecordRow(
        status=status,
        record_id=record_id,
        record_sha256=record_sha256,
        file=file,
        schema_status=schema_status,
        tool=tool,
        reason=reason,
    )


def _read_report_row(path: Path) -> tuple[ParityRecordRow, tuple[str, str] | None]:
    """Parse one candidate report. Returns the listing row and its ``(id, sha)`` key if usable."""
    try:
        obj = _parse_json_obj(path.read_bytes(), source=path.name)
        view, meta = _upgrade_if_needed(obj, own_version=STANDARD_VERSION)
        if view.get("schema_version") != REPORT_SCHEMA_VERSION:
            raise ValueError("not a parity_report.v1 document")
        rid = validate_safe_store_segment(str(view.get("record_id") or ""), "record_id")
        rsha = _check_sha(view.get("record_sha256"), "record_sha256")
    except _READ_ERRORS as exc:
        return _row("error", file=path.name, reason=str(exc)), None
    tool_obj = view.get("tool")
    tool_name = str(tool_obj.get("name") or "") if isinstance(tool_obj, dict) else ""
    row = _row(
        "ok",
        file=path.name,
        record_id=rid,
        record_sha256=rsha,
        schema_status=str(meta.get("status") or ""),
        tool=tool_name,
    )
    return row, (rid, rsha)


def _build_index(
    store: ParityStore,
) -> tuple[list[ParityRecordRow], dict[tuple[str, str], Path]]:
    """Index the store's report files: one row per usable report, one error row per bad file.

    Candidates come from ``declarations/<rid>/*.json`` (the declaration's ``source_path`` and
    its report versions), ``registrations/*.json`` (the declaration's report versions and the
    report beside each registered result), and ``reports/*.json``. A declared or registered
    record with no report on disk yields a ``no_report`` row.
    """
    rows: list[ParityRecordRow] = []
    candidates: dict[str, Path] = {}
    known: dict[str, str] = {}

    decl_root = store.root / _DECLARATIONS_DIR
    if decl_root.is_dir():
        for rec_dir in sorted(decl_root.iterdir()):
            if not rec_dir.is_dir():
                continue
            try:
                rid = validate_safe_store_segment(rec_dir.name, "record_id")
            except ValueError as exc:
                rows.append(_row("error", file=rec_dir.name, reason=str(exc)))
                continue
            for meta_file in sorted(rec_dir.glob("*.json")):
                if meta_file.name == "first.json":
                    continue
                try:
                    meta = _parse_json_obj(meta_file.read_bytes(), source=meta_file.name)
                    dsha = str(meta.get("declaration_sha256") or meta_file.stem).lower()
                    src = meta.get("source_path")
                    if src and Path(str(src)).is_file():
                        for _version, found in discover_record_reports(Path(str(src)), rid):
                            candidates.setdefault(str(found.resolve()), found.resolve())
                except _READ_ERRORS as exc:
                    rows.append(
                        _row("error", file=meta_file.name, reason=f"unreadable declaration: {exc}")
                    )
                    continue
                known.setdefault(rid, dsha)

    reg_root = store.root / _REGISTRATIONS_DIR
    if reg_root.is_dir():
        for reg_file in sorted(reg_root.glob("*.json")):
            try:
                meta = _parse_json_obj(reg_file.read_bytes(), source=reg_file.name)
                rid = validate_safe_store_segment(
                    str(meta.get("record_id") or reg_file.stem), "record_id"
                )
                known[rid] = str(meta.get("declaration_sha256") or known.get(rid, "")).lower()
                decl = meta.get("decl_path")
                if decl and Path(str(decl)).is_file():
                    for _version, found in discover_record_reports(Path(str(decl)), rid):
                        candidates.setdefault(str(found.resolve()), found.resolve())
                res = meta.get("result_path")
                if res:
                    beside = _default_report_path(Path(str(res)), rid)
                    candidates.setdefault(str(beside), beside)
            except _READ_ERRORS as exc:
                rows.append(
                    _row("error", file=reg_file.name, reason=f"unreadable registration: {exc}")
                )

    reports_dir = store.root / _REPORTS_DIR
    if reports_dir.is_dir():
        for path in sorted(reports_dir.glob("*.json")):
            if path.name == _PORTABLE_MANIFEST:
                continue
            candidates.setdefault(str(path.resolve()), path.resolve())

    reports: dict[tuple[str, str], Path] = {}
    for key_str in sorted(candidates):
        path = candidates[key_str]
        if not path.is_file():
            continue
        row, key = _read_report_row(path)
        if key is not None and key in reports:
            row = _row(
                "error",
                file=path.name,
                record_id=key[0],
                record_sha256=key[1],
                reason="duplicate report for this record and declaration",
            )
            key = None
        if key is not None:
            reports[key] = path
        rows.append(row)

    have = {rid for rid, _sha in reports}
    for rid, dsha in sorted(known.items()):
        if rid not in have:
            rows.append(
                _row(
                    "no_report",
                    file="",
                    record_id=rid,
                    record_sha256=dsha if _is_sha(dsha) else "",
                    reason="declared or registered, but no report file was found",
                )
            )

    rows.sort(key=lambda r: (r["record_id"], r["record_sha256"], r["file"], r["status"]))
    return rows, reports


def _select(
    reports: dict[tuple[str, str], Path], record_id: str, record_sha256: str | None
) -> tuple[str, Path | None, str]:
    """Pick one report. Returns ``(status, path, reason)``."""
    if record_sha256 is None:
        keys = sorted(k for k in reports if k[0] == record_id)
        if not keys:
            return "not_found", None, f"no report for record {record_id!r}"
        if len(keys) > 1:
            shas = ", ".join(k[1] for k in keys)
            return (
                "ambiguous",
                None,
                f"record has several report versions; pass record_sha256 ({shas})",
            )
        return "ok", reports[keys[0]], ""
    key = (record_id, record_sha256)
    if key not in reports:
        return "not_found", None, f"no report for record {record_id!r} with that record_sha256"
    return "ok", reports[key], ""


def list_parity_records(
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityRecordListing:
    """List up to :data:`MAX_LISTED_RECORDS` report rows, with the total count for a banner."""
    store, info, status, reason = _open_store(project_root, parity_store)
    if store is None:
        return ParityRecordListing(
            status=status, store=info, records=[], total=0, shown=0, truncated=False, reason=reason
        )
    rows, _reports = _build_index(store)
    shown = rows[:MAX_LISTED_RECORDS]
    return ParityRecordListing(
        status="ok",
        store=info,
        records=shown,
        total=len(rows),
        shown=len(shown),
        truncated=len(rows) > len(shown),
        reason="",
    )


def load_parity_record_report(
    record_id: str,
    *,
    record_sha256: str | None = None,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityReportView:
    """Load one record's report JSON. ``tier_chain`` states whether T0-T2 verified in memory.

    T3 and the store are never checked here: spec 2.2 forbids implying that they were.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        want = _check_sha(record_sha256, "record_sha256") if record_sha256 is not None else None
    except ValueError as exc:
        return ParityReportView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256=str(record_sha256 or ""),
            file="",
            report=None,
            tier_chain=None,
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    empty = ParityReportView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256=want or "",
        file="",
        report=None,
        tier_chain=None,
        reason=reason,
    )
    if store is None:
        return empty
    _rows, reports = _build_index(store)
    sel_status, path, sel_reason = _select(reports, rid, want)
    if path is None:
        empty["status"] = sel_status
        empty["reason"] = sel_reason
        return empty
    try:
        report = _parse_json_obj(path.read_bytes(), source=path.name)
    except _READ_ERRORS as exc:
        empty["status"] = "error"
        empty["reason"] = str(exc)
        return empty
    try:
        verify_report_tier_chain_in_memory(report)
        tier = TierChainState(verified=True, reason="")
    except _READ_ERRORS as exc:
        tier = TierChainState(verified=False, reason=str(exc))
    empty["status"] = "ok"
    empty["record_sha256"] = str(report.get("record_sha256") or "")
    empty["file"] = path.name
    empty["report"] = report
    empty["tier_chain"] = tier
    return empty


def list_parity_record_history(
    record_id: str,
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityHistoryView:
    """Return the chronological versions of one record (``query_parity_history``)."""
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
    except ValueError as exc:
        return ParityHistoryView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            count=0,
            records=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    if store is None:
        return ParityHistoryView(
            status=status, store=info, record_id=rid, count=0, records=[], reason=reason
        )
    try:
        history = query_parity_history(record_id=rid, parity_store=str(store.root))
    except _READ_ERRORS as exc:
        return ParityHistoryView(
            status="error", store=info, record_id=rid, count=0, records=[], reason=str(exc)
        )
    records = list(history.get("records") or [])
    return ParityHistoryView(
        status="ok" if records else "not_found",
        store=info,
        record_id=rid,
        count=len(records),
        records=records,
        reason="" if records else f"no history for record {rid!r}",
    )


def diff_parity_record_reports(
    record_id: str,
    record_sha256_a: str,
    record_sha256_b: str,
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityDiffView:
    """Diff two report versions of one record with ``diff_parity_report_files``."""
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        sha_a = _check_sha(record_sha256_a, "record_sha256_a")
        sha_b = _check_sha(record_sha256_b, "record_sha256_b")
    except ValueError as exc:
        return ParityDiffView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256_a=str(record_sha256_a),
            record_sha256_b=str(record_sha256_b),
            diff=None,
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    base = ParityDiffView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256_a=sha_a,
        record_sha256_b=sha_b,
        diff=None,
        reason=reason,
    )
    if store is None:
        return base
    _rows, reports = _build_index(store)
    st_a, path_a, why_a = _select(reports, rid, sha_a)
    st_b, path_b, why_b = _select(reports, rid, sha_b)
    if path_a is None or path_b is None:
        base["status"] = st_a if path_a is None else st_b
        base["reason"] = why_a if path_a is None else why_b
        return base
    try:
        diff = diff_parity_report_files(path_a, path_b)
    except _READ_ERRORS as exc:
        base["status"] = "error"
        base["reason"] = str(exc)
        return base
    base["status"] = "ok"
    base["diff"] = diff
    return base


def summarise_parity_bundle_members(
    record_id: str,
    *,
    record_sha256: str | None = None,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityBundleView:
    """Summarise the T3 bundle members of one report, overlaying WP58 withheld reasons.

    Withheld members carry only ``section``, ``status`` and ``reason``. A portable manifest
    beside the report supplies the withheld list. If it is present but unreadable, the
    view is an error rather than a list that shows withheld members as present.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        want = _check_sha(record_sha256, "record_sha256") if record_sha256 is not None else None
    except ValueError as exc:
        return ParityBundleView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256=str(record_sha256 or ""),
            bundle_sha256="",
            withheld_overlay=False,
            counts={},
            members=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    view = ParityBundleView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256=want or "",
        bundle_sha256="",
        withheld_overlay=False,
        counts={},
        members=[],
        reason=reason,
    )
    if store is None:
        return view
    _rows, reports = _build_index(store)
    sel_status, path, sel_reason = _select(reports, rid, want)
    if path is None:
        view["status"] = sel_status
        view["reason"] = sel_reason
        return view
    overlay_path = path.with_name(_PORTABLE_MANIFEST)
    try:
        report = _parse_json_obj(path.read_bytes(), source=path.name)
        bundle_sha = _check_sha(report.get("bundle_sha256"), "bundle_sha256")
        manifest = _parse_json_obj(store.get_bytes(bundle_sha), source=f"bundle {bundle_sha[:12]}")
        overlay: dict[str, str] = {}
        if overlay_path.is_file():
            overlay = _load_withheld_reasons_from_portable(overlay_path)
        summary = _summarize_t3_members(manifest, withheld_reasons=overlay)
    except _READ_ERRORS as exc:
        view["status"] = "error"
        view["reason"] = str(exc)
        return view

    members: list[ParityBundleMember] = []
    for raw in summary["members"]:
        if raw["status"] == "withheld":
            withheld: ParityBundleMember = {"section": str(raw["section"]), "status": "withheld"}
            if raw.get("reason"):
                withheld["reason"] = str(raw["reason"])
            members.append(withheld)
            continue
        member: ParityBundleMember = {
            "section": str(raw["section"]),
            "status": str(raw["status"]),
            "id": str(raw["id"]),
            "full_id": str(raw["full_id"]),
        }
        if raw.get("reason"):
            member["reason"] = str(raw["reason"])
        members.append(member)

    view["status"] = "ok"
    view["record_sha256"] = str(report.get("record_sha256") or "")
    view["bundle_sha256"] = bundle_sha
    view["withheld_overlay"] = overlay_path.is_file()
    view["counts"] = {
        k: int(summary[k]) for k in ("present", "absent", "withheld", "metadata_only")
    }
    view["members"] = members
    return view


__all__ = [
    "MAX_LISTED_RECORDS",
    "ParityBundleMember",
    "ParityBundleView",
    "ParityDiffView",
    "ParityHistoryView",
    "ParityRecordListing",
    "ParityRecordRow",
    "ParityReportView",
    "ParityStoreInfo",
    "diff_parity_record_reports",
    "list_parity_record_history",
    "list_parity_records",
    "load_parity_record_report",
    "summarise_parity_bundle_members",
]
