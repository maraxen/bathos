"""WP50 case-study readiness evaluator and tracking-table writer (Spec 261123 §11.1, WP43, WP50).

Evaluates C1-C11 at the ``preprint`` and ``submission`` bars, enforces the §11.1
evidence-location check under C2, supports retrospective / existing-work rules under C11,
and writes + regenerate-and-diffs the WP43 Markdown tracking table under C9.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from bathos.env_capture import pool_complete
from bathos.errors import ParityReadinessError, ParityVerifyError
from bathos.parity.amendments_g26 import STANDARD_DRIFT_MAX_AGE_DAYS, STANDARD_FLOOR_MULTIPLE
from bathos.parity.axes import ACTIVE_G_CODES
from bathos.parity.badge import display_badge
from bathos.parity.base_gaps import with_base_gaps
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.gate_ladder import (
    CORE_INTEGRITY_GATES,
    load_parity_gate_stages,
    min_readiness_stage,
)
from bathos.parity.grader import _load_runs_by_id
from bathos.parity.grader_core import unprobed_assumption_ids
from bathos.parity.grader_env import (
    FLAG_DIRTY_NO_PIN_COPY,
    FLAG_ENV_INCOMPLETE,
    FLAG_GIT_SHA_NOT_UNANIMOUS,
    FLAG_GIT_STATE_UNUSABLE,
    FLAG_REF_ENV_INCOMPLETE,
    FLAG_REF_ENV_IS_OURS,
    FLAG_RUNTIME_NOT_UNANIMOUS,
    FLAG_RUNTIME_PARTIAL,
    FLAG_STATIC_ENV_NOT_UNANIMOUS,
    PIN_FLAG_PREFIX,
)
from bathos.parity.grader_kinds import (
    _nc_failed_gating_metric,
    _nc_path,
    stored_control_problem,
)
from bathos.parity.grader_registry import VERIFIED_DRIFT_STATUSES, evaluate_registry_drift
from bathos.parity.headline import is_partial, partial_reason, record_headline
from bathos.parity.ledger import KIND_DECLARATION, not_writable_text, read_entries
from bathos.parity.nc_checks import load_sealed_reference
from bathos.parity.pins import assess_record_staleness
from bathos.parity.record_audit import (
    AuditUsageError,
    _find_reg_meta,
    _is_report_payload,
    audit_parity_record,
)
from bathos.parity.report import (
    ParityReportVerifyError,
    render_report_markdown,
    validate_report_structure,
    verify_report_tier_chain_in_memory,
)
from bathos.parity.schema import (
    APPLICABLE_G_CODES,
    DATA_TIER_RANK,
    STANDARD_POOL_CRITICAL_1_0_0,
    implementation_revision_block,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)

ReadinessBar = Literal["preprint", "submission"]

VALID_BARS: frozenset[str] = frozenset({"preprint", "submission"})
_STAGE_RANK: dict[str, int] = {
    "not_active": -1,
    "shadow": 0,
    "advisory": 1,
    "enforce": 2,
}
_BAR_MIN_STAGE: dict[str, str] = {
    "preprint": "shadow",
    "submission": "advisory",
}

_ENV_BAD_FLAGS: frozenset[str] = frozenset(
    {
        FLAG_ENV_INCOMPLETE,
        FLAG_REF_ENV_INCOMPLETE,
        FLAG_RUNTIME_PARTIAL,
        FLAG_RUNTIME_NOT_UNANIMOUS,
        FLAG_STATIC_ENV_NOT_UNANIMOUS,
        FLAG_GIT_SHA_NOT_UNANIMOUS,
        FLAG_REF_ENV_IS_OURS,
        FLAG_GIT_STATE_UNUSABLE,
        FLAG_DIRTY_NO_PIN_COPY,
    }
)
_DEVIATION_BAD_FLAGS: frozenset[str] = frozenset(
    {
        "deviation_unevidenced",
        "deviation_declared_after_results",
        "undeclared_paper_code_gap",
    }
)
_CI_GREEN_VALUES: frozenset[str] = frozenset({"green", "pass", "passed", "passing", "success"})

TABLE_COLUMNS: tuple[str, ...] = (
    "record_id",
    "repo",
    "prong",
    "badge",
    "bar",
    "readiness_status",
    "date_checked",
)
_ESCAPED_PIPE_SPLIT_RE = re.compile(r"(?<!\\)\|")


#: Why a stored Markdown report can read as stale, and the way out.
_STALE_HINT = (
    ". A clean-room report rendered by an older bathos differs in its level sentence: render it "
    "again with `bth parity report render <report.json> --out <report.md>`"
)


def _criterion(
    cid: str,
    name: str,
    *,
    met: bool,
    summary: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "name": name,
        "met": met,
        "summary": summary,
        "details": details or {},
    }


def _load_json_dict(path: Path, *, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityReadinessError(f"Failed to read {label} JSON at {path}: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise ParityReadinessError(f"{label} JSON at {path} must be an object")
    return dict(parsed)


def _discover_companion_file(
    directory: Path | None,
    suffix: str,
    *,
    record_id: str,
    key: str,
) -> Path | None:
    if directory is None or not directory.is_dir():
        return None
    matches: list[Path] = []
    for cand in sorted(directory.glob(f"*{suffix}")):
        try:
            if suffix.endswith(".toml"):
                obj = tomllib.loads(cand.read_text(encoding="utf-8"))
                rid = str((obj.get("parity") or {}).get(key, "")).strip()
            else:
                obj = json.loads(cand.read_text(encoding="utf-8"))
                rid = str(obj.get(key, "")).strip() if isinstance(obj, Mapping) else ""
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError):
            continue
        if rid == record_id:
            matches.append(cand.resolve())
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_readiness_inputs(
    target: str | Path,
    *,
    parity_store: Path | str | None,
    decl_path: Path | str | None,
    result_path: Path | str | None,
    report_path: Path | str | None,
    start_dir: Path | None,
) -> tuple[
    ParityStore,
    str,
    dict[str, Any],
    Path | None,
    dict[str, Any],
    Path | None,
    dict[str, Any] | None,
    Path | None,
]:
    raw_target = str(target).strip()
    if not raw_target:
        raise ValueError("record is required")

    cand = Path(raw_target)
    res_p: Path | None = None
    if result_path is not None:
        raw_rp = str(result_path).strip()
        if not raw_rp:
            raise AuditUsageError("Result path must not be empty (--result-path)")
        res_p = Path(raw_rp).resolve()
        if not res_p.is_file():
            raise AuditUsageError(f"Result path not found or not a file: {res_p}")
    d_p: Path | None = None
    if decl_path is not None:
        raw_dp = str(decl_path).strip()
        if not raw_dp:
            raise AuditUsageError("Declaration path must not be empty (--decl-path)")
        d_p = Path(raw_dp).resolve()
        if not d_p.is_file():
            raise AuditUsageError(f"Declaration path not found or not a file: {d_p}")
    rep_p: Path | None = None
    if report_path is not None:
        raw_rep = str(report_path).strip()
        if not raw_rep:
            raise AuditUsageError("Report path must not be empty (--report-path)")
        rep_p = Path(raw_rep).resolve()
        if not rep_p.is_file():
            raise AuditUsageError(f"Report path not found or not a file: {rep_p}")
    res_obj: dict[str, Any] | None = None
    rep_obj: dict[str, Any] | None = None
    decl_obj: dict[str, Any] | None = None

    looks_like_path = (
        cand.exists()
        or cand.is_symlink()
        or raw_target.endswith((".json", ".toml"))
        or "/" in raw_target
        or "\\" in raw_target
    )
    if cand.is_file():
        resolved = cand.resolve()
        if resolved.suffix == ".toml":
            d_p = resolved
            _raw_bytes, decl_obj = load_parsed_declaration(resolved)
            record_id = str((decl_obj.get("parity") or {}).get("record_id", "")).strip()
            if not record_id:
                raise ParityReadinessError(f"Declaration {resolved} missing parity.record_id")
        else:
            parsed = _load_json_dict(resolved, label="target")
            if _is_report_payload(parsed):
                rep_obj = parsed
                rep_p = resolved
                record_id = str(parsed.get("record_id", "")).strip()
            else:
                res_obj = parsed
                res_p = resolved
                record_id = str(parsed.get("record_id", "")).strip()
            if not record_id:
                raise ParityReadinessError(f"Target JSON {resolved} missing record_id")
    elif looks_like_path:
        raise ParityReadinessError(f"Readiness target file not found: {cand}")
    else:
        record_id = validate_safe_store_segment(raw_target, "record_id")

    anchor_dir = resolve_start_dir(d_p or res_p or rep_p or start_dir)
    if parity_store is not None and not str(parity_store).strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    explicit_store = (
        parity_store is not None
        and bool(str(parity_store).strip())
        and str(parity_store).strip().lower() != "none"
    )
    store, _store_res = require_parity_store(explicit=parity_store, start_dir=anchor_dir)
    if explicit_store and not store.root.is_dir():
        raise AuditUsageError(f"Parity store directory not found: {store.root}")
    reg_meta = _find_reg_meta(store, record_id)

    if res_p is None:
        res_candidates: list[Path] = []
        if reg_meta and isinstance(reg_meta.get("result_path"), str):
            res_candidates.append(Path(reg_meta["result_path"]))
        res_candidates.append(store.root / "results" / f"{record_id}.result.json")
        res_candidates.append(store.root / "results" / f"{record_id}.parity.result.json")
        for base in (d_p, rep_p):
            if base is not None:
                stem = base.name
                for suf in (".parity.bth.toml", ".parity.report.json", ".report.json"):
                    if stem.endswith(suf):
                        stem = stem[: -len(suf)]
                        break
                else:
                    stem = base.stem
                res_candidates.append(base.parent / f"{stem}.parity.result.json")
                res_candidates.append(base.parent / f"{record_id}.parity.result.json")
        for rp in res_candidates:
            if rp.is_file():
                res_p = rp.resolve()
                break
        if res_p is None:
            res_p = _discover_companion_file(
                anchor_dir, ".parity.result.json", record_id=record_id, key="record_id"
            )

    if res_obj is None and res_p is not None and res_p.is_file():
        res_obj = _load_json_dict(res_p, label="result")

    if d_p is None:
        decl_candidates: list[Path] = []
        if reg_meta and isinstance(reg_meta.get("decl_path"), str):
            decl_candidates.append(Path(reg_meta["decl_path"]))
        for base in (res_p, rep_p):
            if base is not None:
                stem = base.name
                for suf in (".parity.result.json", ".parity.report.json", ".report.json"):
                    if stem.endswith(suf):
                        stem = stem[: -len(suf)]
                        break
                else:
                    stem = base.stem
                decl_candidates.append(base.parent / f"{stem}.parity.bth.toml")
                decl_candidates.append(base.parent / f"{record_id}.parity.bth.toml")
        for dp in decl_candidates:
            if dp.is_file():
                d_p = dp.resolve()
                break
        if d_p is None:
            d_p = _discover_companion_file(
                anchor_dir, ".parity.bth.toml", record_id=record_id, key="record_id"
            )

    if decl_obj is None and d_p is not None and d_p.is_file():
        _raw_bytes, decl_obj = load_parsed_declaration(d_p)
    if decl_obj is None and res_obj is not None:
        rec_sha = str(res_obj.get("record_sha256", "")).strip().lower()
        if rec_sha and store.has(rec_sha):
            decl_obj = tomllib.loads(store.get_bytes(rec_sha).decode("utf-8"))
    if decl_obj is None:
        decl_entries = [
            e
            for e in read_entries(store.root)
            if e.kind == KIND_DECLARATION and e.record_id == record_id
        ]
        if decl_entries:
            latest_sha = decl_entries[-1].declaration_sha256
            if store.has(latest_sha):
                decl_obj = tomllib.loads(store.get_bytes(latest_sha).decode("utf-8"))

    if rep_p is None:
        rep_candidates: list[Path] = []
        for base in (res_p, d_p):
            if base is not None:
                stem = base.name
                for suf in (".parity.result.json", ".parity.bth.toml"):
                    if stem.endswith(suf):
                        stem = stem[: -len(suf)]
                        break
                else:
                    stem = base.stem
                rep_candidates.append(base.parent / f"{record_id}.parity.report.json")
                rep_candidates.append(base.parent / f"{stem}.parity.report.json")
        rep_candidates.append(store.root / "reports" / f"{record_id}.parity.report.json")
        rep_candidates.append(store.root / "reports" / f"{record_id}.report.json")
        for rp in rep_candidates:
            if rp.is_file():
                rep_p = rp.resolve()
                break
        if rep_p is None:
            rep_p = _discover_companion_file(
                anchor_dir, ".parity.report.json", record_id=record_id, key="record_id"
            )

    if rep_obj is None and rep_p is not None and rep_p.is_file():
        rep_obj = _load_json_dict(rep_p, label="report")

    if res_obj is None:
        raise ParityReadinessError(
            f"No parity result found for record {record_id!r}; pass --result-path or grade the record first"
        )
    if decl_obj is None:
        raise ParityReadinessError(
            f"No parity declaration found for record {record_id!r}; pass --decl-path or declare the record first"
        )

    return store, record_id, res_obj, res_p, decl_obj, d_p, rep_obj, rep_p


def _resolve_gate_stages(
    *,
    mode_state_dir: Path | str | None,
    start_dir: Path | None,
    result_obj: Mapping[str, Any],
) -> dict[str, str]:
    discovered = load_parity_gate_stages(
        mode_state_dir=mode_state_dir,
        start_dir=start_dir,
    )

    result_stages: dict[str, str] = {}
    for g in result_obj.get("gates", ()) or ():
        if isinstance(g, Mapping) and g.get("code"):
            result_stages[str(g["code"]).upper()] = str(g.get("stage", "not_active"))
    gi_stages = (result_obj.get("grade_inputs") or {}).get("gate_stages")
    if isinstance(gi_stages, Mapping):
        for k, v in gi_stages.items():
            result_stages.setdefault(str(k).upper(), str(v))

    resolved: dict[str, str] = {}
    for code in sorted(APPLICABLE_G_CODES):
        resolved[code] = discovered.get(code) or result_stages.get(code) or "not_active"
    return resolved


def _extract_evidence_paths(
    result_obj: Mapping[str, Any],
    manifests: Sequence[Mapping[str, Any]],
) -> list[str]:
    paths: list[str] = []
    path_list_keys = ("evidence_paths",)
    path_str_keys = (
        "evidence_path",
        "manifest_path",
        "bundle_path",
        "dump_path",
        "sealed_dump_path",
        "evidence_file",
    )

    def _collect_from(mapping: Mapping[str, Any]) -> None:
        for lk in path_list_keys:
            raw_list = mapping.get(lk)
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
                for item in raw_list:
                    if isinstance(item, str) and item.strip():
                        paths.append(item.strip())
            elif isinstance(raw_list, str) and raw_list.strip():
                paths.append(raw_list.strip())
        for sk in path_str_keys:
            raw_val = mapping.get(sk)
            if isinstance(raw_val, str) and raw_val.strip():
                paths.append(raw_val.strip())

    _collect_from(result_obj)
    gi = result_obj.get("grade_inputs")
    if isinstance(gi, Mapping):
        _collect_from(gi)
    for cell in result_obj.get("cells", ()) or ():
        if isinstance(cell, Mapping):
            _collect_from(cell)
            ev_sub = cell.get("evidence")
            if isinstance(ev_sub, Mapping):
                _collect_from(ev_sub)
    for er in result_obj.get("evidence_runs", ()) or ():
        if isinstance(er, Mapping):
            _collect_from(er)
    for manifest in manifests:
        _collect_from(manifest)
    return paths


def _check_evidence_locations(
    *,
    store: ParityStore,
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
    manifests: Sequence[Mapping[str, Any]],
) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    configured_root = store.root.resolve()
    raw_store = result_obj.get("parity_store") or (result_obj.get("grade_inputs") or {}).get(
        "parity_store"
    )
    if not isinstance(raw_store, Mapping):
        errors.append(
            f"Result is missing recorded parity_store metadata (configured store: {configured_root})"
        )
        return errors, {"configured_store": str(configured_root), "recorded_store": None}

    rec_path_raw = raw_store.get("path")
    rec_layer = str(raw_store.get("layer") or "").strip()
    if (
        not isinstance(rec_path_raw, str)
        or not rec_path_raw.strip()
        or not rec_layer
        or rec_layer in ("off", "disabled")
    ):
        errors.append(
            f"Recorded parity_store {dict(raw_store)!r} is missing or disabled (configured store: {configured_root})"
        )
        return errors, {"configured_store": str(configured_root), "recorded_store": dict(raw_store)}

    recorded_root = Path(rec_path_raw).expanduser().resolve()
    if recorded_root != configured_root:
        errors.append(
            f"Recorded parity store {rec_path_raw!r} (layer={rec_layer}) disagrees with configured store {configured_root}"
        )

    if isinstance(report_obj, Mapping) and isinstance(report_obj.get("parity_store"), Mapping):
        rep_ps = report_obj["parity_store"]
        rep_path_raw = rep_ps.get("path")
        if (
            isinstance(rep_path_raw, str)
            and rep_path_raw.strip()
            and Path(rep_path_raw).expanduser().resolve() != configured_root
        ):
            errors.append(
                f"Report parity_store {rep_path_raw!r} disagrees with configured store {configured_root}"
            )

    ev_paths = _extract_evidence_paths(result_obj, manifests)
    for raw_ev in ev_paths:
        cand = Path(raw_ev).expanduser()
        resolved_ev = cand.resolve() if cand.is_absolute() else (recorded_root / cand).resolve()
        if not resolved_ev.is_relative_to(recorded_root) or not resolved_ev.is_relative_to(
            configured_root
        ):
            errors.append(
                f"Evidence path {raw_ev!r} lies outside recorded parity store {rec_path_raw!r} (layer={rec_layer})"
            )

    return errors, {
        "configured_store": str(configured_root),
        "recorded_store": {"path": rec_path_raw, "layer": rec_layer},
        "evidence_paths_checked": len(ev_paths),
    }


def _evaluate_c1(
    *,
    bar: ReadinessBar,
    gate_stages: Mapping[str, str],
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
) -> dict[str, Any]:
    required_by_gate: dict[str, str] = {
        code: min_readiness_stage(code, bar) for code in sorted(APPLICABLE_G_CODES)
    }
    # Floor that every applicable gate must meet (shadow at preprint, advisory at submission).
    floor_stage = min(
        required_by_gate.values(),
        key=lambda stage: _STAGE_RANK.get(stage, -1),
        default=_BAR_MIN_STAGE[bar],
    )
    # Strictest required stage at this bar (enforce at submission because of core gates).
    min_stage = max(
        required_by_gate.values(),
        key=lambda stage: _STAGE_RANK.get(stage, -1),
        default=_BAR_MIN_STAGE[bar],
    )
    floor_rank = _STAGE_RANK[floor_stage]
    clauses = [c for c in (result_obj.get("clauses") or ()) if isinstance(c, Mapping)]
    issues: list[str] = []

    if not clauses:
        issues.append("result has no graded clauses (PROVISIONAL)")

    for cl in clauses:
        assur = (cl.get("axes") or {}).get("assurance") or {}
        if assur.get("value") == "PROVISIONAL" or int(assur.get("pending_count") or 0) > 0:
            pend = assur.get("axis_basis_pending") or []
            issues.append(
                f"assurance is PROVISIONAL (pending={pend or assur.get('pending_count')})"
            )
            break
        low = str(assur.get("lowest_stage") or "shadow")
        if _STAGE_RANK.get(low, -1) < floor_rank:
            issues.append(
                f"effective clause lowest gate stage {low!r} < {floor_stage!r} required for {bar}"
            )
            break

    chained_base = result_obj.get("chained_base") or (result_obj.get("grade_inputs") or {}).get(
        "chained_base"
    )
    if isinstance(chained_base, Mapping):
        b_assur = chained_base.get("assurance")
        if isinstance(b_assur, Mapping) and b_assur.get("value") == "PROVISIONAL":
            issues.append("chained base record assurance is PROVISIONAL")

    if isinstance(report_obj, Mapping):
        badge = report_obj.get("badge") or {}
        for tier_k in ("t0", "t1"):
            btxt = str(badge.get(tier_k, ""))
            if "PROVISIONAL" in btxt:
                issues.append(f"{tier_k} badge carries PROVISIONAL")
                break
        t1_txt = str(badge.get("t1", ""))
        if t1_txt and "gates:" not in t1_txt:
            issues.append("T1 badge missing 'gates:' level summary")

    for code in sorted(APPLICABLE_G_CODES):
        required = required_by_gate[code]
        required_rank = _STAGE_RANK.get(required, -1)
        if code not in ACTIVE_G_CODES:
            issues.append(f"applicable gate {code} is not built in ACTIVE_G_CODES")
            continue
        st = gate_stages.get(code, "not_active")
        if st == "not_active":
            issues.append(f"gate {code} is not_active")
        elif _STAGE_RANK.get(st, -1) < required_rank:
            if bar == "submission" and code in CORE_INTEGRITY_GATES:
                issues.append(
                    f"core integrity gate {code} stage is {st!r} (< {required!r} for {bar})"
                )
            else:
                issues.append(f"gate {code} stage is {st!r} (< {required!r} for {bar})")

    met = len(issues) == 0
    if met:
        if bar == "submission":
            core = ", ".join(CORE_INTEGRITY_GATES)
            summary = (
                f"all {len(APPLICABLE_G_CODES)} applicable gates >= {floor_stage}, "
                f"core integrity gates ({core}) at enforce, not PROVISIONAL"
            )
        else:
            summary = (
                f"all {len(APPLICABLE_G_CODES)} applicable gates >= {floor_stage}, not PROVISIONAL"
            )
    else:
        summary = "; ".join(issues)
    return _criterion(
        "C1",
        "Assurance & gate stages",
        met=met,
        summary=summary,
        details={
            "min_stage": min_stage,
            "floor_stage": floor_stage,
            "required_by_gate": required_by_gate,
            "core_integrity_gates": list(CORE_INTEGRITY_GATES),
            "gate_stages": dict(gate_stages),
            "issues": issues,
        },
    )


def _replay_problem(
    *,
    store: ParityStore,
    cat_dir: Path | None,
    decl_path: Path | None,
    result_path: Path | None,
) -> str:
    """Why ``parity grade --verify`` does not pass on this result, or that it is not the
    registered one, or ``""``.

    The audit follows links and hashes; only the replay notices, for example, edited weights.
    It uses the gate stages the result recorded; C1 judges those of the folder given here.
    """
    if decl_path is None or result_path is None:
        return "result not replayed: the declaration or result file was not found"
    from bathos.parity.grader import ParityGradeError, grade_parity_record

    try:
        replay = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat_dir,
            output_path=result_path,
            verify=True,
            track_run=False,
        )
    except (ParityVerifyError, ParityGradeError) as exc:
        return f"result does not verify: {exc}"
    except Exception as exc:  # noqa: BLE001 - a replay that cannot run has shown nothing
        return f"result could not be replayed: {exc or type(exc).__name__}"
    return replay.registration_note or ""


def _evaluate_c2(
    *,
    store: ParityStore,
    record_id: str,
    cat_dir: Path | None,
    decl_path: Path | None,
    result_path: Path | None,
    report_path: Path | None,
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
    manifests: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    issues: list[str] = []
    loc_errors, loc_details = _check_evidence_locations(
        store=store,
        result_obj=result_obj,
        report_obj=report_obj,
        manifests=manifests,
    )
    issues.extend(loc_errors)

    audit_payload: dict[str, Any] | None = None
    audit_target: str | Path = result_path if result_path is not None else record_id
    try:
        audit_payload = audit_parity_record(
            audit_target,
            decl_path=decl_path,
            result_path=result_path,
            report_path=report_path,
            parity_store=store.root,
            catalog_dir=cat_dir,
            track_run=False,
        )
    except (AuditUsageError, OSError, ValueError) as exc:
        why = not_writable_text(exc, "The parity audit") if isinstance(exc, OSError) else ""
        issues.append(f"parity audit error: {why or exc}")

    replay_note = _replay_problem(
        store=store,
        cat_dir=cat_dir,
        decl_path=decl_path,
        result_path=result_path,
    )
    if replay_note:
        issues.append(replay_note)

    transcript_unavailable = 0
    bundle_absent = 0
    other_downgrades: list[dict[str, Any]] = []
    if audit_payload is not None:
        for brk in audit_payload.get("breaks", []):
            issues.append(f"{brk.get('code', 'BREAK')}: {brk.get('message', '')}")
        for dg in audit_payload.get("downgrades", []):
            code = str(dg.get("code", ""))
            if code == "TRANSCRIPT_UNAVAILABLE":
                transcript_unavailable += 1
            elif code == "BUNDLE_MEMBER_ABSENT":
                bundle_absent += int(dg.get("absent_count") or 1)
            else:
                other_downgrades.append(dict(dg))
        if other_downgrades:
            issues.append(
                f"unexpected audit downgrades: {[d.get('code') for d in other_downgrades]}"
            )

    met = len(issues) == 0
    if met:
        dg_parts: list[str] = []
        if transcript_unavailable:
            dg_parts.append(f"TRANSCRIPT_UNAVAILABLE={transcript_unavailable}")
        if bundle_absent:
            dg_parts.append(f"BUNDLE_MEMBER_ABSENT={bundle_absent}")
        dg_note = f" ({', '.join(dg_parts)})" if dg_parts else ""
        summary = f"0 broken links, evidence paths inside store{dg_note}"
    else:
        summary = "; ".join(issues)
    not_checked = list((audit_payload or {}).get("not_checked") or ())
    if not_checked:
        summary += f" (not checked: {'; '.join(not_checked)})"

    return (
        _criterion(
            "C2",
            "Audit & evidence store location",
            met=met,
            summary=summary,
            details={
                **loc_details,
                "breaks_count": len(audit_payload.get("breaks", [])) if audit_payload else None,
                "transcript_unavailable_count": transcript_unavailable,
                "bundle_member_absent_count": bundle_absent,
                **({"not_checked": not_checked} if not_checked else {}),
                "issues": issues,
            },
        ),
        audit_payload,
    )


def _evaluate_c3(
    *,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
    audit_payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    issues: list[str] = []
    decl_mode = str((declaration.get("parity") or {}).get("mode", "")).strip()
    res_mode = str((result_obj.get("parity_metadata") or {}).get("mode") or decl_mode).strip()
    if decl_mode != "confirmatory":
        issues.append(f"declaration parity.mode is {decl_mode!r}, expected 'confirmatory'")
    if res_mode != "confirmatory":
        issues.append(f"result mode is {res_mode!r}, expected 'confirmatory'")
    if isinstance(report_obj, Mapping):
        rep_mode = str((report_obj.get("parity_metadata") or {}).get("mode", "")).strip()
        if rep_mode and rep_mode != "confirmatory":
            issues.append(f"report mode is {rep_mode!r}, expected 'confirmatory'")
        badge = report_obj.get("badge") or {}
        if "EXPLORATORY" in str(badge.get("t0", "")) or "EXPLORATORY" in str(badge.get("t1", "")):
            issues.append("badge carries EXPLORATORY")

    if audit_payload is not None:
        for brk in audit_payload.get("breaks", []):
            if brk.get("code") in ("ORDER_VIOLATION", "ORDER_UNKNOWN", "DECLARATION_UNANCHORED"):
                issues.append(f"G03 {brk.get('code')}: {brk.get('message', '')}")

    # The grade's own list: a cell cleared by a later run keeps no entry here.
    issues.extend(f"G03 {reason}" for reason in result_obj.get("order_unknown") or ())

    for cell in result_obj.get("cells", ()) or ():
        if isinstance(cell, Mapping):
            flags = {str(f) for f in (cell.get("flags") or ())}
            bad_ord = flags & {
                "ordering_violation",
                "order_violation",
                "g03_violation",
                "unregistered_run",
            }
            if bad_ord:
                issues.append(f"cell {cell.get('cell_id')} ordering flag(s): {sorted(bad_ord)}")

    met = len(issues) == 0
    return _criterion(
        "C3",
        "Confirmatory mode & G03 ordering",
        met=met,
        summary="mode=confirmatory and G03 declaration-before-runs clean"
        if met
        else "; ".join(issues),
        details={"mode": decl_mode, "issues": issues},
    )


def _evaluate_c4(
    *,
    bar: ReadinessBar,
    store: ParityStore,
    record_id: str,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
    gate_nc_status: str | None = None,
) -> dict[str, Any]:
    issues: list[str] = []

    counted_uses: set[str] = set()
    for cell in result_obj.get("cells", ()) or ():
        if not isinstance(cell, Mapping):
            continue
        verdict = str(cell.get("verdict", ""))
        if verdict in ("waived", "not_covered"):
            continue
        flags = {str(f) for f in (cell.get("flags") or ())}
        if "use_not_discriminated" in flags:
            issues.append(f"cell {cell.get('cell_id')} flagged use_not_discriminated")
        uid = str(cell.get("use_id", "")).strip()
        if uid:
            counted_uses.add(uid)

    if not counted_uses:
        for u in declaration.get("use", ()) or ():
            if isinstance(u, Mapping) and u.get("id"):
                counted_uses.add(str(u["id"]).strip())

    uses_by_id: dict[str, Mapping[str, Any]] = {
        str(u["id"]).strip(): u
        for u in (declaration.get("use", ()) or ())
        if isinstance(u, Mapping) and u.get("id")
    }
    tols_by_id: dict[str, Mapping[str, Any]] = {
        str(t["id"]).strip(): t
        for t in (declaration.get("tolerance", ()) or ())
        if isinstance(t, Mapping) and t.get("id")
    }
    tol_by_use: dict[str, Mapping[str, Any] | None] = {}
    for cell in result_obj.get("cells", ()) or ():
        if not isinstance(cell, Mapping):
            continue
        uid = str(cell.get("use_id", "")).strip()
        tid = cell.get("tolerance_ref") or cell.get("tolerance_id")
        if uid and tid and str(tid).strip() in tols_by_id:
            tol_by_use.setdefault(uid, tols_by_id[str(tid).strip()])

    sealed_refs = load_sealed_reference(store, declaration) or {}
    for uid in sorted(counted_uses):
        use_entry = uses_by_id.get(uid) or {}
        neg_list = use_entry.get("negative_controls")
        if isinstance(neg_list, Sequence) and not isinstance(neg_list, (str, bytes)) and neg_list:
            nc_ids: list[str | None] = [
                str(item["id"]).strip()
                for item in neg_list
                if isinstance(item, Mapping)
                and isinstance(item.get("id"), str)
                and item["id"].strip()
            ]
        else:
            nc_ids = [None]
        for nc_id in nc_ids:
            nc_json, nc_npz = _nc_path(store, record_id, uid, nc_id=nc_id)
            nc_label = f"{uid} ({nc_id})" if nc_id is not None else uid
            if not nc_json.is_file():
                issues.append(
                    f"missing negative-control evidence for use {nc_label!r} at {nc_json}"
                )
                continue
            try:
                nc_data = json.loads(nc_json.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                issues.append(f"corrupt negative-control evidence for use {nc_label!r}: {exc}")
                continue
            if not isinstance(nc_data, Mapping) or not str(nc_data.get("run_id") or "").strip():
                issues.append(f"negative-control evidence for use {nc_label!r} missing run_id")
                continue
            if int(nc_data.get("n_crashed") or 0) != 0:
                issues.append(
                    f"negative-control run for use {nc_label!r} crashed (n_crashed={nc_data.get('n_crashed')})"
                )
                continue
            if "n_failed" in nc_data and int(nc_data.get("n_failed") or 0) == 0:
                issues.append(
                    f"negative-control run for use {nc_label!r} did not fail (n_failed=0)"
                )
                continue
            if nc_data.get("passed") is False:
                issues.append(
                    f"negative-control run for use {nc_label!r} failed discrimination check (passed=False)"
                )
                continue
            if nc_data.get("discriminated") is False:
                issues.append(f"negative-control run for use {nc_label!r} has discriminated=False")
                continue
            if nc_data.get("verdict") == "pass":
                issues.append(
                    f"negative-control run for use {nc_label!r} passed gating metric instead of failing"
                )
                continue
            has_raw_evidence = nc_npz.is_file() or isinstance(nc_data.get("per_input"), Mapping)
            if uid in uses_by_id and has_raw_evidence:
                call_problem = stored_control_problem(
                    nc_data,
                    nc_npz,
                    use=uses_by_id[uid],
                    use_cells=[
                        c
                        for c in (result_obj.get("cells", ()) or ())
                        if isinstance(c, Mapping) and str(c.get("use_id", "")).strip() == uid
                    ],
                    sealed=sealed_refs.get(uid),
                )
                if call_problem:
                    issues.append(f"negative-control for use {nc_label!r}: {call_problem['detail']}")
                elif not _nc_failed_gating_metric(
                    nc_data,
                    nc_npz,
                    use=uses_by_id[uid],
                    sealed_reference=sealed_refs.get(uid),
                    calls_checked=True,
                    tol=tol_by_use.get(uid),
                    store=store,
                    record_id=record_id,
                ):
                    issues.append(
                        f"negative-control run for use {nc_label!r} did not fail gating metric as expected"
                    )
            elif not (
                (isinstance(nc_data.get("n_failed"), int) and nc_data["n_failed"] > 0)
                or nc_data.get("discriminated") is True
                or nc_data.get("verdict") == "fail"
            ):
                issues.append(
                    f"negative-control run for use {nc_label!r} lacks array/per_input failure evidence"
                )

    for supp in result_obj.get("supplementary", ()) or ():
        if (
            isinstance(supp, Mapping)
            and supp.get("ran") is True
            and supp.get("negative_control_failed") is not True
        ):
            issues.append(
                f"supplementary check {supp.get('id')!r} negative control did not fail as expected"
            )

    if gate_nc_status is not None:
        norm_nc = gate_nc_status.strip().lower()
        if norm_nc not in _CI_GREEN_VALUES:
            issues.append(f"G-check CI negative-control status is {gate_nc_status!r}")

    met = len(issues) == 0
    return _criterion(
        "C4",
        "Negative controls",
        met=met,
        summary=(
            f"all {len(counted_uses)} use negative control(s) discriminated as expected ({bar})"
            if met
            else "; ".join(issues)
        ),
        details={"uses_checked": sorted(counted_uses), "issues": issues},
    )


def _evaluate_c5(
    *,
    store: ParityStore,
    cat_dir: Path | None,
    result_obj: Mapping[str, Any],
    manifests: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    issues: list[str] = []
    ev_runs = [
        r
        for r in (result_obj.get("evidence_runs") or ())
        if isinstance(r, Mapping)
        and r.get("validity_state") != "superseded"
        and not r.get("is_hidden")
    ]
    if not ev_runs:
        issues.append("no active evidence runs recorded")

    run_ids = [str(er["run_id"]) for er in ev_runs if er.get("run_id")]
    runs_by_id = _load_runs_by_id(cat_dir, run_ids) if (cat_dir is not None and run_ids) else {}

    for er in ev_runs:
        rid = str(er.get("run_id", "?"))
        comp = er.get("env_completeness")
        if comp is None and rid in runs_by_id:
            comp = getattr(runs_by_id[rid], "env_completeness", None)
        if comp is not None and not pool_complete(comp):
            issues.append(f"evidence run {rid!r} env_completeness={comp!r} (expected 'complete')")
        elif comp is None:
            # Check env_blob in store if Run row wasn't loaded
            eb_sha = er.get("env_blob_sha256")
            if not (
                isinstance(eb_sha, str) and eb_sha.strip() and store.has(eb_sha.strip().lower())
            ):
                issues.append(f"evidence run {rid!r} missing env_completeness and env_blob")
        eb_sha = er.get("env_blob_sha256")
        if isinstance(eb_sha, str) and eb_sha.strip() and store.has(eb_sha.strip().lower()):
            try:
                blob = json.loads(store.get_bytes(eb_sha.strip().lower()).decode("utf-8"))
                if (
                    isinstance(blob, Mapping)
                    and "env_completeness" in blob
                    and not pool_complete(blob.get("env_completeness"))
                ):
                    issues.append(
                        f"evidence run {rid!r} env_blob env_completeness={blob.get('env_completeness')!r}"
                    )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                issues.append(f"evidence run {rid!r} env_blob unreadable: {exc}")

    for m in manifests:
        ref_sha = m.get("ref_env_blob_sha256")
        if isinstance(ref_sha, str) and ref_sha.strip() and store.has(ref_sha.strip().lower()):
            try:
                rblob = json.loads(store.get_bytes(ref_sha.strip().lower()).decode("utf-8"))
                if (
                    isinstance(rblob, Mapping)
                    and "env_completeness" in rblob
                    and not pool_complete(rblob.get("env_completeness"))
                ):
                    issues.append(
                        f"cell {m.get('cell_id')} reference env_completeness={rblob.get('env_completeness')!r}"
                    )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                issues.append(f"cell {m.get('cell_id')} reference env_blob unreadable: {exc}")

    for cell in result_obj.get("cells", ()) or ():
        if not isinstance(cell, Mapping):
            continue
        flags = [str(f) for f in (cell.get("flags") or ())]
        bad = [f for f in flags if f in _ENV_BAD_FLAGS or f.startswith(PIN_FLAG_PREFIX)]
        if bad:
            issues.append(f"cell {cell.get('cell_id')} env/unanimity flag(s): {sorted(bad)}")

    met = len(issues) == 0
    return _criterion(
        "C5",
        "Environment completeness & pool-critical unanimity",
        met=met,
        summary=f"env completeness=complete on {len(ev_runs)} run(s), pool-critical unanimous"
        if met
        else "; ".join(issues),
        details={"runs_checked": len(ev_runs), "issues": issues},
    )


def _evaluate_c6(
    *,
    store: ParityStore,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
) -> dict[str, Any]:
    issues: list[str] = []
    gi = result_obj.get("grade_inputs") or {}
    as_of = str(gi.get("as_of") or datetime.now(UTC).isoformat())
    drift_rid = gi.get("drift_run_id") if isinstance(gi.get("drift_run_id"), str) else None
    drift_sha = (
        gi.get("drift_result_sha256") if isinstance(gi.get("drift_result_sha256"), str) else None
    )

    reg_check = evaluate_registry_drift(
        store,
        declaration,
        as_of=as_of,
        replay=bool(drift_rid),
        recorded_drift_run_id=drift_rid,
        recorded_drift_sha256=drift_sha,
    )
    if not reg_check.verified:
        issues.append(f"registry drift check failed ({reg_check.reason}): {reg_check.detail}")
    elif (
        reg_check.drift_record is None
        or reg_check.drift_record.status not in VERIFIED_DRIFT_STATUSES
    ):
        st = reg_check.drift_record.status if reg_check.drift_record else "missing"
        issues.append(f"registry drift status is {st!r}")

    if (result_obj.get("parity_metadata") or {}).get("registry_unverified") or gi.get(
        "registry_unverified"
    ):
        issues.append("result marked registry_unverified")
    for cell in result_obj.get("cells", ()) or ():
        if isinstance(cell, Mapping) and "registry_unverified" in (cell.get("flags") or ()):
            issues.append(f"cell {cell.get('cell_id')} flagged registry_unverified")

    met = len(issues) == 0
    drift_st = reg_check.drift_record.status if reg_check.drift_record else "missing"
    return _criterion(
        "C6",
        "Registry drift",
        met=met,
        summary=f"registry drift {drift_st} within max_age_days" if met else "; ".join(issues),
        details={"drift_status": drift_st, "reason": reg_check.reason, "issues": issues},
    )


def _evaluate_c7(
    *,
    report_obj: Mapping[str, Any] | None,
    report_path: Path | None,
    result_path: Path | None,
    rendered_report_path: Path | str | None = None,
) -> dict[str, Any]:
    issues: list[str] = []
    if report_obj is None:
        issues.append("parity report JSON not found (run `bth parity report build`)")
        return _criterion(
            "C7",
            "Report schema & rendering",
            met=False,
            summary="; ".join(issues),
            details={"issues": issues},
        )

    struct_issues = validate_report_structure(report_obj)
    if struct_issues:
        issues.extend(str(i) for i in struct_issues)

    try:
        verify_report_tier_chain_in_memory(report_obj)
    except ParityReportVerifyError as exc:
        issues.append(str(exc))

    if result_path is not None and result_path.is_file():
        actual_res_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
        if report_obj.get("result_sha256") != actual_res_sha:
            issues.append(
                f"report result_sha256 {report_obj.get('result_sha256')!r} != {actual_res_sha!r}"
            )

    rendered_md_sha: str | None = None
    if not issues:
        try:
            rendered_md = render_report_markdown(report_obj)
            rendered_md_sha = hashlib.sha256(rendered_md.encode("utf-8")).hexdigest()
        except Exception as exc:  # noqa: BLE001 - report lint/verify errors surfaced in C7
            issues.append(f"report rendering failed: {exc}")
            rendered_md = ""

        if rendered_report_path is not None:
            rp = Path(rendered_report_path).resolve()
            if not rp.is_file():
                issues.append(f"rendered report missing at {rp}")
            elif rendered_md and rp.read_text(encoding="utf-8") != rendered_md:
                issues.append(
                    f"rendered report at {rp} is stale relative to report JSON{_STALE_HINT}"
                )
        elif report_path is not None:
            cand_md = report_path.with_suffix(".md")
            if (
                cand_md.is_file()
                and rendered_md
                and cand_md.read_text(encoding="utf-8") != rendered_md
            ):
                issues.append(
                    f"rendered markdown at {cand_md} is stale relative to report JSON{_STALE_HINT}"
                )

    met = len(issues) == 0
    return _criterion(
        "C7",
        "Report schema & rendering",
        met=met,
        summary="report schema-valid, tier links valid, rendering generated"
        if met
        else "; ".join(issues),
        details={"rendered_markdown_sha256": rendered_md_sha, "issues": issues},
    )


def _evaluate_c8(
    *,
    store: ParityStore,
    record_id: str,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
    ci_status: str | None = None,
    ci_revision: str | None = None,
    ci_probe: Callable[[str, str], Mapping[str, Any] | bool | str] | None = None,
) -> dict[str, Any]:
    repo = str((declaration.get("implementation") or {}).get("repo", "")).strip()
    impl_rev = str(
        ((result_obj.get("grade_inputs") or {}).get("target_revisions") or {}).get("implementation")
        or ((report_obj or {}).get("tool") or {}).get("revision")
        or ""
    ).strip()
    # The measured commit is the one CI must be green on. With none determined, the lookup keeps the
    # declared commit (the pass rule is unchanged) and the summary says which commit that is.
    declared_note = ""
    impl_rev_block = implementation_revision_block(result_obj)
    if impl_rev_block is not None:
        if impl_rev_block.get("commit"):
            impl_rev = str(impl_rev_block["commit"])
            if impl_rev_block.get("status") == "dirty":
                declared_note = " (evidence tree had uncommitted changes)"
        else:
            declared_note = (
                f" (declared commit, not the measured code: {impl_rev_block.get('status')})"
            )

    status_source = "unrecorded_fixture"
    observed_status: str | None = None
    observed_rev: str | None = ci_revision.strip() if ci_revision else None

    if ci_status is not None and ci_status.strip():
        observed_status = ci_status.strip().lower()
        status_source = "explicit"
    elif ci_probe is not None:
        probe_res = ci_probe(repo, impl_rev)
        status_source = "probe"
        if isinstance(probe_res, bool):
            observed_status = "green" if probe_res else "failing"
        elif isinstance(probe_res, str):
            observed_status = probe_res.strip().lower()
        elif isinstance(probe_res, Mapping):
            observed_status = str(probe_res.get("status", "")).strip().lower()
            if probe_res.get("revision"):
                observed_rev = str(probe_res["revision"]).strip()
    else:
        safe_rid = validate_safe_store_segment(record_id, "record_id")
        ci_candidates = [store.root / "ci" / f"{safe_rid}.json"]
        if impl_rev and re.fullmatch(r"[0-9a-fA-F]{7,64}", impl_rev):
            ci_candidates.append(store.root / "ci" / f"{impl_rev}.json")
        for cp in ci_candidates:
            if cp.is_file():
                data = _load_json_dict(cp, label="ci_status")
                observed_status = str(data.get("status", "")).strip().lower()
                if data.get("revision"):
                    observed_rev = str(data["revision"]).strip()
                status_source = f"store:{cp.name}"
                break
        if observed_status is None:
            gi_ci = (result_obj.get("grade_inputs") or {}).get("ci_status") or result_obj.get(
                "ci_status"
            )
            if isinstance(gi_ci, str) and gi_ci.strip():
                observed_status = gi_ci.strip().lower()
                status_source = "result"
            elif isinstance(gi_ci, Mapping):
                observed_status = str(gi_ci.get("status", "")).strip().lower()
                if gi_ci.get("revision"):
                    observed_rev = str(gi_ci["revision"]).strip()
                status_source = "result"

    issues: list[str] = []
    reason = "verified"
    if observed_status is None:
        reason = "ci_status_unverified"
        issues.append(
            f"C8 ci_status_unverified: main CI status not recorded at revision {impl_rev[:12] or 'unknown'}; "
            f"supply --ci-status green, record <store>/ci/{record_id}.json, or pass ci_probe"
        )
    else:
        if observed_status not in _CI_GREEN_VALUES:
            reason = "ci_failed"
            issues.append(
                f"main CI status is {observed_status!r} at revision {impl_rev[:12]!r} ({status_source})"
            )
        if (
            observed_rev
            and impl_rev
            and not (impl_rev.startswith(observed_rev) or observed_rev.startswith(impl_rev))
        ):
            reason = "ci_revision_mismatch"
            issues.append(
                f"CI status revision {observed_rev!r} != implementation revision {impl_rev!r}"
            )

    if (
        impl_rev_block is not None
        and not impl_rev_block.get("commit")
        and (declaration.get("parity") or {}).get("instrumentation") != "black_box"
    ):
        reason = "implementation_revision_unknown"
        issues.append(
            f"the evidence names no single implementation commit ({impl_rev_block.get('status')}), "
            "so CI cannot be checked for it"
        )

    met = len(issues) == 0
    return _criterion(
        "C8",
        "Main CI green at implementation revision",
        met=met,
        summary=(
            (
                f"CI green ({status_source}) at {impl_rev[:12] or 'unknown'}"
                if met
                else "; ".join(issues)
            )
            + declared_note
        ),
        details={
            "repo": repo,
            "implementation_revision": impl_rev,
            **(
                {"implementation_revision_status": str(impl_rev_block.get("status"))}
                if impl_rev_block is not None
                else {}
            ),
            "status_source": status_source,
            "observed_status": observed_status,
            "reason": reason,
            "issues": issues,
        },
    )


def _evaluate_c10(
    *,
    bar: ReadinessBar,
    store: ParityStore,
    cat_dir: Path | None,
    decl_path: Path | None,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
    against_rev: str | None = None,
    reference_heads: Sequence[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    issues: list[str] = []
    labels: list[str] = []

    parity_sec = declaration.get("parity") or {}
    decl_bmt = str(parity_sec.get("badge_min_tier", "")).strip()
    res_bmt = str(
        (result_obj.get("parity_metadata") or {}).get("badge_min_tier") or decl_bmt
    ).strip()
    if decl_bmt != "production_shape":
        issues.append(f"badge_min_tier is {decl_bmt!r}, expected 'production_shape'")
    elif res_bmt != "production_shape":
        issues.append(f"result badge_min_tier is {res_bmt!r}, expected 'production_shape'")

    unprobed = unprobed_assumption_ids(declaration)
    if unprobed:
        issues.append(f"load-bearing assumption(s) unprobed: {unprobed}")
    if int((result_obj.get("cell_counts") or {}).get("unprobed_assumptions") or 0) > 0:
        issues.append("result records unprobed_assumptions > 0")
    for cell in result_obj.get("cells", ()) or ():
        if not isinstance(cell, Mapping):
            continue
        for ov in cell.get("overlays") or ():
            if str(ov).startswith("rests_on_unprobed:"):
                issues.append(f"cell {cell.get('cell_id')} carries {ov}")

    clauses = [c for c in (result_obj.get("clauses") or ()) if isinstance(c, Mapping)]
    for cl in clauses:
        fresh = (cl.get("axes") or {}).get("freshness") or {}
        if fresh.get("value") != "current":
            issues.append(f"clause freshness is {fresh.get('value')!r} (expected 'current')")
            break

    headline_obj = with_base_gaps(result_obj, store.root)
    if is_partial(headline_obj):
        issues.append(f"the record {partial_reason(headline_obj)}: {record_headline(headline_obj)}")

    chained_base = result_obj.get("chained_base") or (result_obj.get("grade_inputs") or {}).get(
        "chained_base"
    )
    if isinstance(chained_base, Mapping):
        if chained_base.get("status") == "unresolved":
            issues.append("chained base record is unresolved")
        if chained_base.get("freshness") == "stale":
            issues.append("chained base record is stale")

    badge_min_rank = DATA_TIER_RANK.get(decl_bmt, 2)
    for cell in result_obj.get("cells", ()) or ():
        if not isinstance(cell, Mapping):
            continue
        cell_rank = DATA_TIER_RANK.get(str(cell.get("data_tier", "toy")), 0)
        overlays = [str(o) for o in (cell.get("overlays") or ())]
        is_decl_dev = cell.get("verdict") == "declared_deviation"
        if (cell_rank >= badge_min_rank or is_decl_dev) and any(
            ov.startswith("stale") for ov in overlays
        ):
            issues.append(
                f"cell {cell.get('cell_id')} ({cell.get('verdict')}) is stale: {overlays}"
            )
        if is_decl_dev:
            flags = {str(f) for f in (cell.get("flags") or ())}
            bad_dev = flags & _DEVIATION_BAD_FLAGS
            if bad_dev:
                issues.append(
                    f"declared_deviation cell {cell.get('cell_id')} failed §3.17.6/evidence: {sorted(bad_dev)}"
                )
            dids = cell.get("discrepancy_ids")
            if not isinstance(dids, Sequence) or isinstance(dids, (str, bytes)) or len(dids) != 1:
                issues.append(
                    f"declared_deviation cell {cell.get('cell_id')} missing single discrepancy_id"
                )

    from bathos.parity.not_run import required_not_run

    n_missing, _src = required_not_run(
        result_obj,
        badge_min_tier=str((declaration.get("parity") or {}).get("badge_min_tier") or "production_shape"),
    )
    if n_missing != 0:
        issues.append(
            f"{'an unknown number of' if n_missing is None else n_missing} required cell(s) never ran"
        )

    if (against_rev or reference_heads) and decl_path is not None:
        stale_res = assess_record_staleness(
            str(result_obj.get("record_id", "")),
            decl_path=decl_path,
            parity_store=store.root,
            catalog_dir=cat_dir,
            against_rev=against_rev,
            reference_heads=list(reference_heads) if reference_heads else None,
        )
        if stale_res.get("freshness_token") != "current":
            issues.append(
                f"staleness check against cited revisions returned {stale_res.get('freshness_token')!r}"
            )

    refs_list = [r for r in (declaration.get("reference") or ()) if isinstance(r, Mapping)]
    in_house_only = bool(refs_list) and all(r.get("in_house") is True for r in refs_list)
    if isinstance(report_obj, Mapping) and "in_house_only" in (
        report_obj.get("parity_metadata") or {}
    ):
        in_house_only = bool(report_obj["parity_metadata"]["in_house_only"])
    if in_house_only:
        if bar == "submission":
            issues.append("in-house-only reference is disallowed at submission bar")
        else:
            badge = (report_obj or {}).get("badge") or {}
            t0 = str(badge.get("t0", ""))
            t1 = str(badge.get("t1", ""))
            if "in-house reference" not in t0 or "in-house reference" not in t1:
                issues.append(
                    "in-house-only record missing 'in-house reference' label in T0/T1 badges"
                )
            else:
                labels.append("in-house reference")

    met = len(issues) == 0
    return (
        _criterion(
            "C10",
            "Tier, assumptions, freshness, deviations & reference independence",
            met=met,
            summary="production_shape, no unprobed assumptions, current, deviations clean"
            if met
            else "; ".join(issues),
            details={"badge_min_tier": decl_bmt, "in_house_only": in_house_only, "issues": issues},
        ),
        labels,
    )


def _has_owner_stated_threshold(
    declaration: Mapping[str, Any],
    amendments: Sequence[Mapping[str, Any]],
) -> list[str]:
    cleared_thr_uses = {
        str((e.get("evidence") or {}).get("use_id") or "")
        for e in amendments
        if e.get("kind") == "threshold" and e.get("status") == "cleared" and e.get("route") == "V"
    }
    found: list[str] = []
    for e in amendments:
        if e.get("kind") == "threshold" and e.get("status") != "cleared":
            found.append(str(e.get("entry_id") or e.get("detail") or "threshold"))
    for u in declaration.get("use", ()) or ():
        if not isinstance(u, Mapping):
            continue
        uid = str(u.get("id") or "?")
        if uid in cleared_thr_uses:
            continue
        t_basis = str(u.get("threshold_basis") or u.get("basis") or "").strip().lower()
        if t_basis == "owner_stated":
            found.append(f"use:{uid} (threshold_basis=owner_stated)")
            continue
        if (
            str(u.get("parity_kind", "")) == "behavioural"
            and isinstance(u.get("threshold"), (int, float))
            and not isinstance(u.get("threshold"), bool)
            and float(u["threshold"]) < 1.0 - 1e-12
            and not isinstance(u.get("reference_repro_floor"), Mapping)
        ):
            found.append(
                f"use:{uid} (behavioural threshold={u['threshold']} without reference_repro_floor)"
            )
    return found


def _evaluate_c11(
    *,
    bar: ReadinessBar,
    declaration: Mapping[str, Any],
    result_obj: Mapping[str, Any],
    report_obj: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]], str]:
    issues: list[str] = []
    labels: list[str] = []
    waivers: list[dict[str, Any]] = []

    clauses = [c for c in (result_obj.get("clauses") or ()) if isinstance(c, Mapping)]
    reg_values = {
        str((cl.get("axes") or {}).get("registration", {}).get("value", "prospective"))
        for cl in clauses
    }
    has_reg_flags = {
        bool((cl.get("axes") or {}).get("registration", {}).get("has_registered_declaration"))
        for cl in clauses
    }

    if "amended" in reg_values:
        issues.append("effective registration is AMENDED")
    chained_base = result_obj.get("chained_base") or (result_obj.get("grade_inputs") or {}).get(
        "chained_base"
    )
    if isinstance(chained_base, Mapping) and chained_base.get("registration") == "amended":
        issues.append("chained base record registration is AMENDED")

    prior_runs = list((declaration.get("parity") or {}).get("prior_runs") or ())
    is_retrospective = (
        ("retrospective" in reg_values) or bool(prior_runs) or (has_reg_flags == {False})
    )
    reg_state = (
        "amended"
        if "amended" in reg_values
        else ("retrospective" if is_retrospective else "prospective")
    )

    raw_amendments = [a for a in (result_obj.get("amendments") or ()) if isinstance(a, Mapping)]
    uncleared = [
        a for a in raw_amendments if a.get("status") != "cleared" and a.get("cleared") is not True
    ]

    for a in uncleared:
        if a.get("from_baseline_diff") is True:
            issues.append(
                f"uncleared post-results amendment: {a.get('entry_id')} ({a.get('detail', '')})"
            )

    tols = [t for t in (declaration.get("tolerance") or ()) if isinstance(t, Mapping)]
    has_owner_tol = any(t.get("basis") == "owner_stated" for t in tols)
    owner_thr_hits = _has_owner_stated_threshold(declaration, raw_amendments)
    if owner_thr_hits:
        issues.append(
            f"owner-stated threshold disallowed at {bar} bar: {', '.join(owner_thr_hits)}"
        )

    if not is_retrospective:
        # Prospective (registered declaration): M must be empty; no owner-stated tolerance
        non_diff_uncleared = [a for a in uncleared if not a.get("from_baseline_diff")]
        if non_diff_uncleared:
            issues.append(
                f"prospective record has non-empty M: {[a.get('entry_id') for a in non_diff_uncleared]}"
            )
        if has_owner_tol:
            issues.append("owner-stated tolerance is allowed only on RETROSPECTIVE records")
    else:
        # Retrospective / existing work rules (§11.1)
        reg_sec = declaration.get("registry") or {}
        max_age = reg_sec.get("drift_status_max_age_days")
        if (
            isinstance(max_age, (int, float))
            and not isinstance(max_age, bool)
            and float(max_age) > STANDARD_DRIFT_MAX_AGE_DAYS
        ):
            issues.append(
                f"retrospective record drift_status_max_age_days={max_age} > standard {STANDARD_DRIFT_MAX_AGE_DAYS}"
            )
        env_pc = {
            str(x) for x in ((declaration.get("environment") or {}).get("pool_critical") or ())
        }
        missing_pc = sorted(set(STANDARD_POOL_CRITICAL_1_0_0) - env_pc)
        if missing_pc:
            issues.append(
                f"retrospective record pool_critical missing standard fields: {missing_pc}"
            )
        for tol in tols:
            fm = tol.get("floor_multiple")
            if (
                isinstance(fm, (int, float))
                and not isinstance(fm, bool)
                and float(fm) > STANDARD_FLOOR_MULTIPLE + 1e-12
            ):
                issues.append(
                    f"retrospective tolerance {tol.get('id')!r} floor_multiple={fm} > standard {STANDARD_FLOOR_MULTIPLE}"
                )

        for a in uncleared:
            if a.get("from_baseline_diff") is True:
                continue
            kind = str(a.get("kind", ""))
            eid = str(a.get("entry_id", ""))
            if kind == "waiver":
                waivers.append(
                    {
                        "entry_id": eid,
                        "detail": str(a.get("detail", "")),
                    }
                )
            elif kind == "tolerance":
                if bar == "submission":
                    issues.append(
                        f"owner-stated tolerance ({eid}) disallowed at submission bar; clear via Route V decomposition_floor"
                    )
                else:
                    badge = (report_obj or {}).get("badge") or {}
                    t0 = str(badge.get("t0", ""))
                    t1 = str(badge.get("t1", ""))
                    if "owner-stated tolerance" not in t0 or "owner-stated tolerance" not in t1:
                        issues.append(
                            "owner-stated tolerance missing 'owner-stated tolerance' label in T0/T1 badges"
                        )
                    elif "owner-stated tolerance" not in labels:
                        labels.append("owner-stated tolerance")
            elif kind == "threshold":
                # already captured in owner_thr_hits, ensure reported even if declaration lacked it
                if not owner_thr_hits:
                    issues.append(f"owner-stated threshold ({eid}) disallowed at {bar} bar")
            else:
                issues.append(
                    f"disallowed first-declaration M entry {eid!r} ({kind}): {a.get('detail', '')}"
                )

        if has_owner_tol and not any(a.get("kind") == "tolerance" for a in uncleared):
            if bar == "submission":
                issues.append("owner-stated tolerance disallowed at submission bar")
            else:
                badge = (report_obj or {}).get("badge") or {}
                if "owner-stated tolerance" not in str(
                    badge.get("t0", "")
                ) or "owner-stated tolerance" not in str(badge.get("t1", "")):
                    issues.append("owner-stated tolerance missing label in T0/T1 badges")
                elif "owner-stated tolerance" not in labels:
                    labels.append("owner-stated tolerance")

        if waivers and isinstance(report_obj, Mapping):
            t1_txt = str((report_obj.get("badge") or {}).get("t1", ""))
            if "waived (" not in t1_txt and not report_obj.get("waivers"):
                issues.append(
                    "retrospective waivers present in M but badge/report does not list waivers"
                )

    met = len(issues) == 0
    if met:
        note = f"registration={reg_state}"
        if waivers:
            note += f", waivers={len(waivers)}"
        if labels:
            note += f", labels={labels}"
        summary = note
    else:
        summary = "; ".join(issues)

    return (
        _criterion(
            "C11",
            "Registration, M scope & tolerances/thresholds",
            met=met,
            summary=summary,
            details={"registration": reg_state, "waivers": waivers, "issues": issues},
        ),
        labels,
        waivers,
        reg_state,
    )


def _escape_md_cell(val: str) -> str:
    return str(val).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _unescape_md_cell(val: str) -> str:
    return val.replace("\\|", "|").strip()


def render_readiness_table(rows: Sequence[Mapping[str, Any]]) -> str:
    """Render deterministic Markdown tracking table (WP43 / C9)."""
    header = "| " + " | ".join(TABLE_COLUMNS) + " |"
    sep = "|" + "|".join(["---"] * len(TABLE_COLUMNS)) + "|"
    lines = [header, sep]
    ordered = sorted(rows, key=lambda r: (str(r.get("record_id", "")), str(r.get("bar", ""))))
    for row in ordered:
        cells = [_escape_md_cell(str(row.get(col, ""))) for col in TABLE_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def parse_readiness_table(text: str) -> list[dict[str, str]]:
    """Parse a Markdown tracking table generated by :func:`render_readiness_table`."""
    raw_lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(raw_lines) < 2:
        raise ValueError("Tracking table missing header and separator lines")
    expected_header = "| " + " | ".join(TABLE_COLUMNS) + " |"
    expected_sep = "|" + "|".join(["---"] * len(TABLE_COLUMNS)) + "|"
    if raw_lines[0] != expected_header or raw_lines[1] != expected_sep:
        raise ValueError(f"Tracking table header/separator mismatch (expected {expected_header!r})")
    rows: list[dict[str, str]] = []
    for idx, ln in enumerate(raw_lines[2:], start=3):
        if not (ln.startswith("| ") and ln.endswith(" |")):
            raise ValueError(f"Malformed table row at line {idx}: {ln!r}")
        inner = ln[2:-2]
        parts = _ESCAPED_PIPE_SPLIT_RE.split(inner)
        if len(parts) != len(TABLE_COLUMNS):
            raise ValueError(
                f"Expected {len(TABLE_COLUMNS)} columns at line {idx}, got {len(parts)}"
            )
        row = {col: _unescape_md_cell(part) for col, part in zip(TABLE_COLUMNS, parts, strict=True)}
        rows.append(row)
    return rows


def row_from_readiness_result(readiness: Mapping[str, Any]) -> dict[str, str]:
    """Build one tracking-table row from a readiness JSON payload (WP43)."""
    ready = bool(readiness.get("ready"))
    unmet = [str(c) for c in (readiness.get("unmet_criteria") or ())]
    status = "ready" if ready else f"not_ready ({', '.join(unmet)})"
    badge = str(readiness.get("badge_t0") or readiness.get("badge_t1") or "")
    return {
        "record_id": str(readiness.get("record_id", "")),
        "repo": str(readiness.get("repo", "")),
        "prong": str(readiness.get("prong", "")),
        "badge": badge,
        "bar": str(readiness.get("bar", "")),
        "readiness_status": status,
        "date_checked": str(readiness.get("date_checked", "")),
    }


def _apply_c9_table(
    *,
    readiness_payload: Mapping[str, Any],
    write_table: Path | str | None,
) -> tuple[dict[str, Any], bool]:
    if write_table is None or not str(write_table).strip():
        return (
            _criterion(
                "C9",
                "Tracking table regenerate-and-diff",
                met=True,
                summary="table check not requested (no --write-table path)",
                details={"table_path": None, "table_written": False},
            ),
            False,
        )

    table_p = Path(write_table).resolve()
    expected_row = row_from_readiness_result(readiness_payload)
    key = (expected_row["record_id"], expected_row["bar"])

    if table_p.is_file():
        existing_text = table_p.read_text(encoding="utf-8")
        try:
            existing_rows = parse_readiness_table(existing_text)
        except ValueError as exc:
            return (
                _criterion(
                    "C9",
                    "Tracking table regenerate-and-diff",
                    met=False,
                    summary=f"tracking table {table_p} failed regenerate-and-diff: {exc}",
                    details={"table_path": str(table_p), "diff": "parse_error"},
                ),
                False,
            )
        canonical_existing = render_readiness_table(existing_rows)
        if existing_text != canonical_existing:
            return (
                _criterion(
                    "C9",
                    "Tracking table regenerate-and-diff",
                    met=False,
                    summary=f"tracking table {table_p} was hand-edited (non-canonical formatting/diff)",
                    details={"table_path": str(table_p), "diff": "canonical_mismatch"},
                ),
                False,
            )
        by_key = {(r["record_id"], r["bar"]): r for r in existing_rows}
        if key in by_key:
            if by_key[key] != expected_row:
                return (
                    _criterion(
                        "C9",
                        "Tracking table regenerate-and-diff",
                        met=False,
                        summary=(
                            f"tracking table {table_p} row for {key} differs from regenerated readiness row "
                            f"(hand-edited or drifted)"
                        ),
                        details={
                            "table_path": str(table_p),
                            "existing_row": by_key[key],
                            "expected_row": expected_row,
                        },
                    ),
                    False,
                )
            return (
                _criterion(
                    "C9",
                    "Tracking table regenerate-and-diff",
                    met=True,
                    summary=f"tracking table {table_p} regenerated with 0 diff",
                    details={"table_path": str(table_p), "table_written": False},
                ),
                False,
            )
        updated_rows = [*existing_rows, expected_row]
    else:
        updated_rows = [expected_row]

    rendered = render_readiness_table(updated_rows)
    atomic_write_bytes(table_p, rendered.encode("utf-8"))
    readback_text = table_p.read_text(encoding="utf-8")
    regenerated = render_readiness_table(parse_readiness_table(readback_text))
    if readback_text != regenerated:
        return (
            _criterion(
                "C9",
                "Tracking table regenerate-and-diff",
                met=False,
                summary=f"tracking table {table_p} failed post-write regenerate-and-diff",
                details={"table_path": str(table_p)},
            ),
            False,
        )
    return (
        _criterion(
            "C9",
            "Tracking table regenerate-and-diff",
            met=True,
            summary=f"wrote row for {key} to {table_p} with 0 regenerate diff",
            details={"table_path": str(table_p), "table_written": True},
        ),
        True,
    )


def evaluate_readiness(
    record: str | Path,
    *,
    bar: ReadinessBar,
    write_table: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    decl_path: Path | str | None = None,
    result_path: Path | str | None = None,
    report_path: Path | str | None = None,
    rendered_report_path: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    ci_status: str | None = None,
    ci_revision: str | None = None,
    ci_probe: Callable[[str, str], Mapping[str, Any] | bool | str] | None = None,
    gate_nc_status: str | None = None,
    against_rev: str | None = None,
    reference_heads: Sequence[str] | None = None,
    date_checked: str | None = None,
    start_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate C1-C11 readiness of a parity record at ``bar`` (``preprint`` or ``submission``)."""
    if not isinstance(bar, str) or bar not in VALID_BARS:
        raise ValueError(f"--bar is required and must be one of {sorted(VALID_BARS)}, got {bar!r}")

    store, record_id, res_obj, res_p, decl_obj, d_p, rep_obj, rep_p = _resolve_readiness_inputs(
        record,
        parity_store=parity_store,
        decl_path=decl_path,
        result_path=result_path,
        report_path=report_path,
        start_dir=start_dir,
    )

    cat_p: Path | None = None
    if catalog_dir is not None:
        raw_cat = str(catalog_dir).strip()
        if not raw_cat:
            raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
        cat_p = Path(raw_cat).resolve()
        if not cat_p.is_dir():
            raise AuditUsageError(f"Catalog directory not found: {cat_p}")
    else:
        env_cat = os.environ.get("BTH_CATALOG_DIR", "").strip()
        if env_cat:
            cat_p = Path(env_cat).resolve()

    anchor_for_stages = (
        d_p.parent if d_p is not None else (res_p.parent if res_p is not None else start_dir)
    )
    gate_stages = _resolve_gate_stages(
        mode_state_dir=mode_state_dir,
        start_dir=anchor_for_stages,
        result_obj=res_obj,
    )

    try:
        manifests = load_cell_evidence_for_record(store, record_id)
    except (OSError, ValueError):
        manifests = []

    c1 = _evaluate_c1(bar=bar, gate_stages=gate_stages, result_obj=res_obj, report_obj=rep_obj)
    c2, audit_payload = _evaluate_c2(
        store=store,
        record_id=record_id,
        cat_dir=cat_p,
        decl_path=d_p,
        result_path=res_p,
        report_path=rep_p,
        result_obj=res_obj,
        report_obj=rep_obj,
        manifests=manifests,
    )
    c3 = _evaluate_c3(
        declaration=decl_obj, result_obj=res_obj, report_obj=rep_obj, audit_payload=audit_payload
    )
    c4 = _evaluate_c4(
        bar=bar,
        store=store,
        record_id=record_id,
        declaration=decl_obj,
        result_obj=res_obj,
        gate_nc_status=gate_nc_status,
    )
    c5 = _evaluate_c5(store=store, cat_dir=cat_p, result_obj=res_obj, manifests=manifests)
    c6 = _evaluate_c6(store=store, declaration=decl_obj, result_obj=res_obj)
    c7 = _evaluate_c7(
        report_obj=rep_obj,
        report_path=rep_p,
        result_path=res_p,
        rendered_report_path=rendered_report_path,
    )
    c8 = _evaluate_c8(
        store=store,
        record_id=record_id,
        declaration=decl_obj,
        result_obj=res_obj,
        report_obj=rep_obj,
        ci_status=ci_status,
        ci_revision=ci_revision,
        ci_probe=ci_probe,
    )
    c10, c10_labels = _evaluate_c10(
        bar=bar,
        store=store,
        cat_dir=cat_p,
        decl_path=d_p,
        declaration=decl_obj,
        result_obj=res_obj,
        report_obj=rep_obj,
        against_rev=against_rev,
        reference_heads=reference_heads,
    )
    c11, c11_labels, waivers, reg_state = _evaluate_c11(
        bar=bar,
        declaration=decl_obj,
        result_obj=res_obj,
        report_obj=rep_obj,
    )

    now = datetime.now(UTC)
    checked_date = date_checked or now.date().isoformat()
    badge_obj = (rep_obj or {}).get("badge") or {}
    impl_sec = decl_obj.get("implementation") or {}
    parity_sec = decl_obj.get("parity") or {}

    pre_criteria = {
        "C1": c1,
        "C2": c2,
        "C3": c3,
        "C4": c4,
        "C5": c5,
        "C6": c6,
        "C7": c7,
        "C8": c8,
        "C10": c10,
        "C11": c11,
    }
    pre_unmet = [
        cid
        for cid in ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C10", "C11")
        if not pre_criteria[cid]["met"]
    ]
    labels = sorted(set(c10_labels + c11_labels))

    payload: dict[str, Any] = {
        "schema_version": "parity_readiness.v1",
        "ready": len(pre_unmet) == 0,
        "bar": bar,
        "record_id": record_id,
        "record_sha256": res_obj.get("record_sha256"),
        "result_sha256": hashlib.sha256(res_p.read_bytes()).hexdigest()
        if res_p and res_p.is_file()
        else None,
        "report_t2_sha256": badge_obj.get("t2_sha256"),
        "repo": str(impl_sec.get("repo", "")),
        "prong": str(parity_sec.get("prong", "")),
        "badge_t0": display_badge(rep_obj)[0] if rep_obj else "",
        "badge_t1": display_badge(rep_obj)[1] if rep_obj else "",
        "registration": reg_state,
        "labels": labels,
        "waivers": waivers,
        "gate_stages": gate_stages,
        "date_checked": checked_date,
        "checked_at": now.isoformat(),
        "unmet_criteria": pre_unmet,
        "criteria": pre_criteria,
        "table_path": str(Path(write_table).resolve()) if write_table else None,
        "table_written": False,
    }

    c9, table_written = _apply_c9_table(readiness_payload=payload, write_table=write_table)
    criteria_ordered = {f"C{i}": (c9 if i == 9 else pre_criteria[f"C{i}"]) for i in range(1, 12)}
    unmet = [f"C{i}" for i in range(1, 12) if not criteria_ordered[f"C{i}"]["met"]]
    payload["criteria"] = criteria_ordered
    payload["unmet_criteria"] = unmet
    payload["ready"] = len(unmet) == 0
    payload["table_written"] = table_written
    return payload


__all__ = [
    "TABLE_COLUMNS",
    "VALID_BARS",
    "evaluate_readiness",
    "parse_readiness_table",
    "render_readiness_table",
    "row_from_readiness_result",
]
