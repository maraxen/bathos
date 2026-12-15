"""One-command parity regrade workflow (`bth parity regrade`, #4120).

Grades a parity record to a new versioned result path, builds a matching versioned report,
runs ``report diff`` against the previous report (when one exists), stops/refuses on any
verdict, flag, or kind change unless ``--accept-changes`` is passed with a non-empty
reason, then runs ``audit_parity_record`` and returns a concise structured summary.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.errors import ParityRegradeError
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.grader import find_stale_declaration_pooled_runs, grade_parity_record
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.record_config import (
    ResolvedRecordOptions,
    discover_record_reports,
    next_versioned_paths,
    resolve_record_options,
)
from bathos.parity.report import build_parity_report
from bathos.parity.report_diff import diff_parity_report_files


@dataclass(frozen=True)
class RegradeResult:
    """Structured outcome of ``regrade_parity_record``."""

    record_id: str
    decl_path: Path
    result_path: Path
    report_path: Path
    previous_report_path: Path | None
    resolved_options: ResolvedRecordOptions
    grade_result: dict[str, Any]
    report: dict[str, Any]
    diff: dict[str, Any] | None
    blocking_changes: dict[str, list[dict[str, Any]]]
    changes_accepted: bool
    accept_reason: str | None
    audit: dict[str, Any]
    stale_declaration_pooled_runs: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        diff_summary = self.diff.get("summary") if isinstance(self.diff, dict) else None
        return {
            "ok": True,
            "record_id": self.record_id,
            "decl_path": str(self.decl_path),
            "result_path": str(self.result_path),
            "report_path": str(self.report_path),
            "previous_report_path": (
                str(self.previous_report_path) if self.previous_report_path is not None else None
            ),
            "resolved": self.resolved_options.to_dict(),
            "badge": dict(self.report.get("badge") or {}),
            "diff_summary": diff_summary,
            "blocking_changes": self.blocking_changes,
            "changes_accepted": self.changes_accepted,
            "accept_reason": self.accept_reason,
            "stale_declaration_pooled_runs": self.stale_declaration_pooled_runs,
            "audit": {
                "ok": bool(self.audit.get("ok")),
                "audit_sha256": self.audit.get("audit_sha256"),
                "breaks_count": len(self.audit.get("breaks") or ()),
                "downgrades_count": len(self.audit.get("downgrades") or ()),
                "superseded_runs_count": len(self.audit.get("superseded_runs") or ()),
            },
        }

    def format_summary(self) -> str:
        t0 = str((self.report.get("badge") or {}).get("t0") or "")
        audit_sha = str(self.audit.get("audit_sha256") or "")[:12]
        if self.previous_report_path is None:
            diff_txt = "no previous report"
        elif any(self.blocking_changes.values()):
            counts = (
                f"verdicts={len(self.blocking_changes['verdict_changes'])}, "
                f"flags={len(self.blocking_changes['flag_changes'])}, "
                f"kinds={len(self.blocking_changes['kind_changes'])}"
            )
            diff_txt = f"accepted ({counts}; reason={self.accept_reason!r})"
        else:
            diff_txt = "no verdict/flag/kind changes"
        return (
            f"regraded {self.record_id}: result={self.result_path}, report={self.report_path}, "
            f"diff={diff_txt}, audit=ok (sha256={audit_sha}) | {t0}"
        )


def _extract_blocking_changes(diff: dict[str, Any] | None) -> dict[str, list[dict[str, Any]]]:
    if not diff:
        return {"verdict_changes": [], "flag_changes": [], "kind_changes": []}
    return {
        "verdict_changes": list(diff.get("verdict_changes") or ()),
        "flag_changes": list(diff.get("flag_changes") or ()),
        "kind_changes": list(diff.get("kind_changes") or ()),
    }


def _format_change_details(blocking: dict[str, list[dict[str, Any]]]) -> str:
    parts: list[str] = []
    for key in ("verdict_changes", "flag_changes", "kind_changes"):
        items = blocking.get(key) or []
        if items:
            sample = ", ".join(str(it.get("cell_id", "?")) for it in items[:5])
            suffix = "..." if len(items) > 5 else ""
            parts.append(f"{key}={len(items)} [{sample}{suffix}]")
    return "; ".join(parts)


def regrade_parity_record(
    record: str = "",
    *,
    decl_path: str | Path | None = None,
    parity_store: str | Path | None = None,
    catalog_dir: str | Path | None = None,
    mode_state_dir: str | Path | None = None,
    previous_report: str | Path | None = None,
    accept_changes: bool = False,
    reason: str = "",
    as_of: str | None = None,
    track_run: bool = True,
    project_root: str | Path | None = None,
) -> RegradeResult:
    """Grade to a new versioned result, build report, diff against prior report, and audit."""
    clean_reason = reason.strip()
    if accept_changes and not clean_reason:
        raise ParityRegradeError(
            "--accept-changes requires a non-empty --reason explaining why verdict/flag/kind changes are accepted"
        )

    rec_arg = record.strip() or None
    if rec_arg is None and not (decl_path and str(decl_path).strip()):
        raise ParityRegradeError(
            "regrade requires a record id (via positional <record> or --record <id>) or --decl-path"
        )

    resolved = resolve_record_options(
        rec_arg,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        decl_path=decl_path,
        project_root=project_root,
    )
    if not resolved.declaration:
        raise ParityRegradeError(
            f"Cannot locate declaration for record {rec_arg!r}: set [parity.records.{rec_arg}].declaration "
            "in .bth.toml or pass --decl-path"
        )

    dpath = Path(resolved.declaration).expanduser().resolve()
    if not dpath.is_file():
        raise ParityRegradeError(f"Declaration file not found: {dpath}")

    _raw, decl_data = load_parsed_declaration(dpath)
    decl_record_id = str(decl_data.get("parity", {}).get("record_id") or "").strip()
    if rec_arg is not None and decl_record_id and rec_arg != decl_record_id:
        raise ParityRegradeError(
            f"Record id {rec_arg!r} does not match declaration record_id {decl_record_id!r} in {dpath}"
        )
    eff_record_id = decl_record_id or (rec_arg or "")
    if not eff_record_id:
        raise ParityRegradeError(f"Declaration {dpath} is missing [parity].record_id")

    prev_report_path: Path | None = None
    if previous_report is not None and str(previous_report).strip():
        prev_cand = Path(previous_report).expanduser().resolve()
        if not prev_cand.is_file():
            raise ParityRegradeError(f"Previous report file not found: {prev_cand}")
        prev_report_path = prev_cand
    else:
        prior_reports = discover_record_reports(dpath, eff_record_id)
        if prior_reports:
            prev_report_path = prior_reports[-1][1]

    new_result_path, new_report_path = next_versioned_paths(dpath, eff_record_id)

    eff_store = resolved.store
    eff_cat = resolved.catalog
    grade_res = grade_parity_record(
        dpath,
        parity_store=eff_store,
        catalog_dir=eff_cat,
        mode_state_dir=mode_state_dir,
        as_of=as_of,
        output_path=new_result_path,
        verify=False,
        reexecute=False,
        track_run=track_run,
    )

    built_path, report = build_parity_report(
        grade_res.result_path,
        decl_path=dpath,
        parity_store=eff_store,
        catalog_dir=eff_cat,
        mode_state_dir=mode_state_dir,
        output_path=new_report_path,
        write=True,
    )

    diff: dict[str, Any] | None = None
    if prev_report_path is not None:
        diff = diff_parity_report_files(prev_report_path, built_path)
    blocking = _extract_blocking_changes(diff)
    has_blocking = any(blocking.values())
    if has_blocking and not accept_changes:
        detail = _format_change_details(blocking)
        raise ParityRegradeError(
            f"Refusing regrade of {eff_record_id}: report diff against {prev_report_path} detected "
            f"verdict/flag/kind changes ({detail}). Pass --accept-changes --reason '<why>' to accept "
            f"and run audit (new artifacts written to {grade_res.result_path} and {built_path})."
        )

    audit_start_dir = (
        Path(resolved.project_root).resolve() if resolved.project_root else dpath.parent
    )
    audit_res = audit_parity_record(
        eff_record_id,
        result_path=grade_res.result_path,
        decl_path=dpath,
        report_path=built_path,
        parity_store=eff_store,
        catalog_dir=eff_cat,
        start_dir=audit_start_dir,
        track_run=track_run,
    )
    if not audit_res.get("ok"):
        breaks = (
            "; ".join(str(b.get("message", "")) for b in (audit_res.get("breaks") or ()))
            or "audit failed"
        )
        raise ParityRegradeError(
            f"Regrade audit failed for {eff_record_id} ({built_path}): {breaks}"
        )

    stale_pooled = find_stale_declaration_pooled_runs(grade_res.result)
    return RegradeResult(
        record_id=eff_record_id,
        decl_path=dpath,
        result_path=grade_res.result_path,
        report_path=built_path,
        previous_report_path=prev_report_path,
        resolved_options=resolved,
        grade_result=grade_res.result,
        report=report,
        diff=diff,
        blocking_changes=blocking,
        changes_accepted=bool(accept_changes and has_blocking),
        accept_reason=clean_reason if (accept_changes and clean_reason) else None,
        audit=audit_res,
        stale_declaration_pooled_runs=stale_pooled,
    )
