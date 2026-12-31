"""One-command parity regrade workflow (`bth parity regrade`, #4120).

Grades a parity record to a new versioned result path, builds a matching versioned report,
compares it with the previous report, or with the registered result when that report is not
the registered one's, stops/refuses on any
verdict, flag, or kind change unless ``--accept-changes`` is passed with a non-empty
reason, then runs ``audit_parity_record`` and returns a concise structured summary.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.errors import ParityRegradeError
from bathos.parity.badge import display_badge
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.graded_by import graded_line
from bathos.parity.grader import (
    find_stale_declaration_pooled_runs,
    grade_parity_record,
    repository_state,
)
from bathos.parity.headline import control_suffix, record_headline
from bathos.parity.history import _synthesize_report_from_result, brought_by_import
from bathos.parity.ledger import KIND_REGISTRATION, LEDGER_DIRNAME, read_entries
from bathos.parity.not_established import not_established_note
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.record_config import (
    ResolvedRecordOptions,
    discover_record_reports,
    next_versioned_paths,
    resolve_record_options,
)
from bathos.parity.registered import register_command
from bathos.parity.report import build_parity_report, build_t3_bundle_manifest
from bathos.parity.report_diff import diff_parity_report_files, diff_parity_reports
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
)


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
    #: What the person regrading is told beside the summary: gate folder and missing inputs.
    notes: tuple[str, ...] = ()
    #: The report file or registered result the new result was compared with; empty for none.
    compared_with: str = ""
    #: Why a registered result could not be compared with.
    not_compared: str = ""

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
            "compared_with": self.compared_with or None,
            **({"not_compared": self.not_compared} if self.not_compared else {}),
            "resolved": self.resolved_options.to_dict(),
            "headline": record_headline(self.report)
            + control_suffix(self.report.get("parity_metadata")),
            "graded_by": graded_line(self.report),
            **({"not_established": note} if (note := self._not_established()) else {}),
            "badge": dict(
                zip(("t0", "t1"), display_badge(self.report), strict=True),
                t1_sha256=(self.report.get("badge") or {}).get("t1_sha256"),
                t2_sha256=(self.report.get("badge") or {}).get("t2_sha256"),
            ),
            "diff_summary": diff_summary,
            "blocking_changes": self.blocking_changes,
            "changes_accepted": self.changes_accepted,
            "accept_reason": self.accept_reason,
            "stale_declaration_pooled_runs": self.stale_declaration_pooled_runs,
            **({"notes": list(self.notes)} if self.notes else {}),
            "audit": {
                "ok": bool(self.audit.get("ok")),
                "audit_sha256": self.audit.get("audit_sha256"),
                "breaks_count": len(self.audit.get("breaks") or ()),
                "downgrades_count": len(self.audit.get("downgrades") or ()),
                "superseded_runs_count": len(self.audit.get("superseded_runs") or ()),
            },
        }

    def _not_established(self) -> str:
        return not_established_note(self.report, report_path=self.report_path)

    def format_summary(self) -> str:
        t0 = display_badge(self.report)[0]
        audit_sha = str(self.audit.get("audit_sha256") or "")[:12]
        if self.not_compared:
            diff_txt = f"not compared: {self.not_compared}"
        elif not self.compared_with:
            diff_txt = "no previous report or registered result"
        elif any(self.blocking_changes.values()):
            parts = [
                f"{k}={len(v)}"
                for k, v in self.blocking_changes.items()
                if isinstance(v, list) and v
            ]
            diff_txt = f"accepted ({', '.join(parts)}; reason={self.accept_reason!r})"
        else:
            diff_txt = "no blocking changes"
        if self.compared_with:
            diff_txt += f" against {self.compared_with}"
        return (
            f"regraded {self.record_id}: result={self.result_path}, report={self.report_path}, "
            f"diff={diff_txt}, audit=ok (sha256={audit_sha}) | {t0}"
            f"\n{graded_line(self.report)}"
            + (f"\n{note}" if (note := self._not_established()) else "")
        )


_BADGE_TRAILER_RE = re.compile(r" · T[12] [0-9a-f]+$")
_BLOCKING_CHANGE_KEYS: tuple[str, ...] = (
    "verdict_changes",
    "flag_changes",
    "kind_changes",
    "added_cells",
    "removed_cells",
    "overlay_changes",
    "clause_axis_changes",
    "badge_changes",
    "dual_display_changes",
    "gate_changes",
)


@dataclass(frozen=True)
class RegisteredBaseline:
    """The registered result of a record, as a report that can be compared."""

    result_sha256: str
    report: dict[str, Any]

    @property
    def label(self) -> str:
        return f"the registered result (sha256 {self.result_sha256[:12]})"


def registered_baseline(
    store: ParityStore, record_id: str
) -> tuple[RegisteredBaseline | None, str]:
    """``(baseline, why there is none)`` from the store's newest own registration of *record_id*.

    Under any declaration: an amendment does not undo what was registered before it. The reason
    is empty when nothing was registered here.
    """
    brought = brought_by_import(store.root)
    sha, decl_sha = "", ""
    for entry in read_entries(store.root):
        if (
            entry.kind == KIND_REGISTRATION
            and entry.record_id == record_id
            and not brought(store.root / LEDGER_DIRNAME / f"entry_{entry.entry_id}.parquet")
        ):
            payload = json.loads(entry.payload)
            sha, decl_sha = str(payload.get("result_sha256") or ""), entry.declaration_sha256
    meta = store.root / "registrations" / f"{record_id}.json"
    if not sha and meta.is_file() and not brought(meta):  # registered without a ledger entry
        with contextlib.suppress(OSError, ValueError, AttributeError):
            found = json.loads(meta.read_bytes())
            sha = str(found.get("result_sha256") or "")
            decl_sha = str(found.get("declaration_sha256") or "")
    if not sha:
        return None, ""
    named = f"the registered result (sha256 {sha[:12]})"
    try:
        if not (store.has(sha) and store.has(decl_sha)):
            return None, f"the parity store does not hold {named} or its declaration"
        result = json.loads(store.get_bytes(sha))
        report = _as_report(result, tomllib.loads(store.get_bytes(decl_sha).decode("utf-8")), sha)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return None, f"{named} cannot be read ({exc})"
    return RegisteredBaseline(sha, report), ""


def _reports(path: Path, result_sha256: str) -> bool:
    with contextlib.suppress(OSError, ValueError, AttributeError):
        return json.loads(path.read_bytes()).get("result_sha256") == result_sha256
    return False


def _as_report(
    result: Mapping[str, Any], declaration: Mapping[str, Any], sha256: str
) -> dict[str, Any]:
    return _synthesize_report_from_result(
        result_obj=result, declaration=declaration, result_sha256=sha256
    )


def _strip_badge_trailer(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return _BADGE_TRAILER_RE.sub("", text)


def _diff_gates(prev_gates: Any, new_gates: Any) -> list[dict[str, Any]]:
    if prev_gates == new_gates:
        return []
    if isinstance(prev_gates, Mapping) and isinstance(new_gates, Mapping):
        changes: list[dict[str, Any]] = []
        for gcode in sorted(set(prev_gates) | set(new_gates)):
            if prev_gates.get(gcode) != new_gates.get(gcode):
                changes.append(
                    {
                        "gate": str(gcode),
                        "from": prev_gates.get(gcode),
                        "to": new_gates.get(gcode),
                    }
                )
        return changes or [{"from": prev_gates, "to": new_gates}]
    return [{"from": prev_gates, "to": new_gates}]


def _extract_blocking_changes(
    diff: dict[str, Any] | None,
    *,
    prev_report: Mapping[str, Any] | None = None,
    new_report: Mapping[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    blocking: dict[str, list[dict[str, Any]]] = {k: [] for k in _BLOCKING_CHANGE_KEYS}
    if diff:
        for key in (
            "verdict_changes",
            "flag_changes",
            "kind_changes",
            "added_cells",
            "removed_cells",
            "overlay_changes",
            "clause_axis_changes",
        ):
            blocking[key] = list(diff.get(key) or ())
    if prev_report is not None and new_report is not None:
        shown = zip(("t0", "t1"), display_badge(prev_report), display_badge(new_report), strict=True)
        for field, va, vb in shown:
            if _strip_badge_trailer(va) != _strip_badge_trailer(vb):
                blocking["badge_changes"].append({"field": field, "from": va, "to": vb})
        prev_dual = prev_report.get("dual_display_result")
        new_dual = new_report.get("dual_display_result")
        if prev_dual != new_dual:
            blocking["dual_display_changes"].append({"from": prev_dual, "to": new_dual})
        blocking["gate_changes"] = _diff_gates(prev_report.get("gates"), new_report.get("gates"))
    return blocking


def _format_change_details(blocking: dict[str, list[dict[str, Any]]]) -> str:
    parts: list[str] = []
    for key in _BLOCKING_CHANGE_KEYS:
        items = blocking.get(key) or []
        if not items:
            continue
        labels: list[str] = []
        for it in items[:5]:
            lbl = it.get("cell_id") or it.get("clause_id") or it.get("gate") or it.get("field")
            if lbl:
                labels.append(str(lbl))
        sample = ", ".join(labels)
        suffix = "..." if len(items) > 5 else ""
        if sample:
            parts.append(f"{key}={len(items)} [{sample}{suffix}]")
        else:
            parts.append(f"{key}={len(items)}")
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
    baseline: RegisteredBaseline | None = None
    not_compared = ""
    if previous_report is not None and str(previous_report).strip():
        prev_cand = Path(previous_report).expanduser().resolve()
        if not prev_cand.is_file():
            raise ParityRegradeError(f"Previous report file not found: {prev_cand}")
        prev_report_path = prev_cand
    else:
        prior_reports = discover_record_reports(dpath, eff_record_id)
        if prior_reports:
            prev_report_path = prior_reports[-1][1]
        reg_store, _ = require_parity_store(
            explicit=resolved.store, start_dir=resolve_start_dir(dpath)
        )
        baseline, not_compared = registered_baseline(reg_store, eff_record_id)
        # A newer report that was never registered must not stand in for the registered result.
        if baseline is not None:
            if prev_report_path and _reports(prev_report_path, baseline.result_sha256):
                baseline = None
            else:
                prev_report_path = None
        elif not_compared:
            prev_report_path = None

    new_result_path, new_report_path = next_versioned_paths(dpath, eff_record_id)

    eff_store = resolved.store
    eff_cat = resolved.catalog
    with tempfile.TemporaryDirectory(
        dir=dpath.parent, prefix=f".{eff_record_id}.regrade."
    ) as stage_dir_str:
        stage_dir = Path(stage_dir_str)
        git_state = repository_state(dpath.parent)  # before anything is written
        staged_result_path = stage_dir / new_result_path.name
        staged_report_path = stage_dir / new_report_path.name
        try:
            grade_res = grade_parity_record(
                dpath,
                parity_store=eff_store,
                catalog_dir=eff_cat,
                mode_state_dir=mode_state_dir,
                as_of=as_of,
                output_path=staged_result_path,
                verify=False,
                reexecute=False,
                track_run=track_run,
            )
        except OSError as exc:
            if not staged_result_path.is_file():
                raise
            # Graded, but its run was not recorded. The staged file is removed with its folder.
            raise ParityRegradeError(
                f"{exc.__cause__ or exc}. No new version was written. Make the log writable (the "
                "reason is named above), then run the same command again"
            ) from exc

        staged_built_path, report = build_parity_report(
            grade_res.result_path,
            decl_path=dpath,
            parity_store=eff_store,
            catalog_dir=eff_cat,
            mode_state_dir=mode_state_dir,
            output_path=staged_report_path,
            write=True,
            write_bundle=False,
        )

        diff: dict[str, Any] | None = None
        prev_report_obj: Mapping[str, Any] | None = None
        if prev_report_path is not None:
            diff = diff_parity_report_files(prev_report_path, staged_built_path)
            prev_loaded = json.loads(prev_report_path.read_text(encoding="utf-8"))
            if isinstance(prev_loaded, Mapping):
                prev_report_obj = prev_loaded
        elif baseline is not None:
            # Both sides are built from their results, so only the results can differ.
            prev_report_obj = baseline.report
            new_as_report = _as_report(grade_res.result, decl_data, report["result_sha256"])
            diff = diff_parity_reports(prev_report_obj, new_as_report)
        blocking = _extract_blocking_changes(
            diff,
            prev_report=prev_report_obj,
            new_report=report if baseline is None else new_as_report,
        )
        has_blocking = any(blocking.values())
        if has_blocking and not accept_changes:
            detail = _format_change_details(blocking)
            raise ParityRegradeError(
                f"Refusing regrade of {eff_record_id}: the diff against "
                f"{baseline.label if baseline else prev_report_path} detected "
                f"changes ({detail}). Pass --accept-changes --reason '<why>' to accept "
                f"and run audit (no new versioned artifacts were written)."
            )

        # Accepted: only now does the store get the report's bundle manifest.
        store, _ = require_parity_store(explicit=eff_store, start_dir=resolve_start_dir(dpath))
        bundle_sha, _manifest = build_t3_bundle_manifest(
            result=grade_res.result,
            declaration=decl_data,
            store=store,
            store_meta=report["parity_store"],
            write=False,
        )
        if bundle_sha != report["bundle_sha256"]:
            raise ParityRegradeError(
                f"Refusing regrade of {eff_record_id}: the store changed while it ran (bundle "
                "manifest differs). Run it again."
            )
        bundle_index = store.root / "bundles" / f"{eff_record_id}.parity.bundle.json"
        previous_index = bundle_index.read_bytes() if bundle_index.is_file() else None
        build_t3_bundle_manifest(
            result=grade_res.result,
            declaration=decl_data,
            store=store,
            store_meta=report["parity_store"],
        )
        os.replace(grade_res.result_path, new_result_path)
        os.replace(staged_built_path, new_report_path)

    audit_start_dir = (
        Path(resolved.project_root).resolve() if resolved.project_root else dpath.parent
    )
    try:
        audit_res = audit_parity_record(
            eff_record_id,
            result_path=new_result_path,
            decl_path=dpath,
            report_path=new_report_path,
            parity_store=eff_store,
            catalog_dir=eff_cat,
            start_dir=audit_start_dir,
            track_run=track_run,
            git_state=git_state,
        )
        if not audit_res.get("ok"):
            breaks = (
                "; ".join(str(b.get("message", "")) for b in (audit_res.get("breaks") or ()))
                or "audit failed"
            )
            raise ParityRegradeError(
                f"Regrade audit failed for {eff_record_id} ({new_report_path}): {breaks}"
            )
    except Exception:
        new_result_path.unlink(missing_ok=True)
        new_report_path.unlink(missing_ok=True)
        # The index must not name the discarded report's bundle. The failed audit stays.
        if previous_index is None:
            bundle_index.unlink(missing_ok=True)
        else:
            atomic_write_bytes(bundle_index, previous_index)
        raise

    stale_pooled = find_stale_declaration_pooled_runs(grade_res.result)
    return RegradeResult(
        record_id=eff_record_id,
        decl_path=dpath,
        result_path=new_result_path,
        report_path=new_report_path,
        previous_report_path=prev_report_path,
        compared_with=baseline.label if baseline else str(prev_report_path or ""),
        not_compared=not_compared,
        resolved_options=resolved,
        grade_result=grade_res.result,
        report=report,
        diff=diff,
        blocking_changes=blocking,
        changes_accepted=bool(accept_changes and has_blocking),
        accept_reason=clean_reason if (accept_changes and clean_reason) else None,
        audit=audit_res,
        stale_declaration_pooled_runs=stale_pooled,
        notes=(
            *(
                [f"GATE STAGES: read from {grade_res.gate_stage_folder}, not the shipped defaults"]
                if grade_res.gate_stage_folder
                else []
            ),
            *(f"INPUTS: {n}" for n in grade_res.input_notes),
            "NOT REGISTERED yet, and a claim needs a registered result. Register it with "
            + register_command(dpath, new_result_path, store.root, eff_cat),
        ),
    )
