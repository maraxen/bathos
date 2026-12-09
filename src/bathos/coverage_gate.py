"""Catalog-backed coverage-vs-power validation & campaign measure/estimand gate (#2677, idea-004, #3096).

Rejects hollow `bth gate stamp` self-attestation as sufficient proof for B3/P5.
Verifies real catalog runs carrying `coverage_run_type` (`"coverage_validation"` or
`"power_validation"`), non-error/non-hidden status, fresh `guarded_paths`, and verified
emitted JSON metrics (`nominal_coverage`, `empirical_coverage`, `n_replicates >= 20`,
or `empirical_power`). Also implements `check_campaign_measure_and_estimand_gates`
for `register_claim`, `run_union_gate`, `conclude_campaign`, and `review_campaign`.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.calibration_probe import (
    evaluate_calibration_gate,
    summarize_calibration_probe,
)
from bathos.errors import (
    BathosErrorCode,
    CalibrationGateUnmetError,
    CoverageValidationUnmetError,
    EstimandContractInvalidError,
    MeasureProvenanceMismatchError,
)
from bathos.sidecar import Sidecar, SidecarKind

logger = logging.getLogger(__name__)


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _strict_int_val(val: Any) -> int | None:
    if val is None or isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _strip_run_prefix(run_ref: str) -> str:
    ref = run_ref.strip()
    if ref.startswith("run:"):
        parts = ref.split(":")
        return parts[1] if len(parts) >= 2 else ref
    return ref


@dataclass(frozen=True)
class CoverageVerificationResult:
    """Outcome of verifying a catalog-backed coverage or power validation run."""

    ok: bool
    run_id: str
    run_type: str
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _load_run_and_sidecar(
    run_ref: str,
    catalog_dir: Path | None,
    *,
    workspace_root: Path | None = None,
    db: Any = None,
) -> tuple[Any | None, Sidecar | None, str | None]:
    from bathos.calibration_probe import _resolve_run_and_sidecar

    return _resolve_run_and_sidecar(run_ref, catalog_dir, workspace_root=workspace_root, db=db)


def _common_validation_run_checks(
    run_obj: Any,
    sidecar: Sidecar | None,
    catalog_dir: Path | None,
    *,
    expected_run_type: str,
    workspace_root: Path | None = None,
    db: Any = None,
) -> tuple[list[str], dict[str, Any]]:
    from bathos.validate import read_run_result_metadata

    errors: list[str] = []
    actual_type = getattr(run_obj, "coverage_run_type", None)
    if actual_type != expected_run_type:
        errors.append(
            f"run {run_obj.id[:8]} has coverage_run_type={actual_type!r}, "
            f"expected {expected_run_type!r}"
        )

    exit_code = getattr(run_obj, "exit_code", -1)
    outcome = getattr(run_obj, "outcome", "") or ""
    if exit_code != 0 or outcome in ("error", "invalid_measurement", "invariant_fail"):
        errors.append(
            f"run {run_obj.id[:8]} is not a clean passing run "
            f"(exit_code={exit_code}, outcome={outcome!r})"
        )

    try:
        from bathos.validity import resolve_validity

        vres = resolve_validity(
            [run_obj.id], catalog_dir=catalog_dir, con=db, workspace_root=workspace_root
        ).get(run_obj.id)
        if vres is not None and vres.is_hidden:
            errors.append(
                f"run {run_obj.id[:8]} has hidden validity state={vres.state!r}"
            )
    except Exception as exc:
        logger.debug("Could not resolve validity for run %s: %s", run_obj.id, exc)

    if (
        sidecar is not None
        and sidecar.calibrate is not None
        and sidecar.calibrate.guarded_paths
    ):
        from bathos.git import paths_changed_since

        ws = workspace_root or Path.cwd()
        if paths_changed_since(
            getattr(run_obj, "git_hash", ""),
            list(sidecar.calibrate.guarded_paths),
            cwd=ws,
        ):
            errors.append(
                f"validation run {run_obj.id[:8]} guarded_paths drifted since "
                f"{getattr(run_obj, 'git_hash', '')[:8]}"
            )

    result_dict = read_run_result_metadata(run_obj, catalog_dir, db=db)
    return errors, result_dict


def verify_coverage_validation_run(
    run_ref: str,
    catalog_dir: Path | None,
    *,
    tolerance: float = 0.05,
    workspace_root: Path | None = None,
    db: Any = None,
) -> CoverageVerificationResult:
    """Verify a catalog-backed coverage validation run (B3 / Principle P5)."""
    run_obj, sidecar, lookup_err = _load_run_and_sidecar(
        run_ref, catalog_dir, workspace_root=workspace_root, db=db
    )
    if run_obj is None:
        return CoverageVerificationResult(
            ok=False,
            run_id=_strip_run_prefix(run_ref),
            run_type="coverage_validation",
            errors=(lookup_err or "coverage validation run not found",),
        )

    errors, result_dict = _common_validation_run_checks(
        run_obj,
        sidecar,
        catalog_dir,
        expected_run_type="coverage_validation",
        workspace_root=workspace_root,
        db=db,
    )

    nominal = _finite_float(result_dict.get("nominal_coverage"))
    empirical = _finite_float(result_dict.get("empirical_coverage"))
    n_reps = _strict_int_val(result_dict.get("n_replicates"))

    if nominal is None or not (0.0 < nominal < 1.0):
        errors.append(
            f"coverage run {run_obj.id[:8]} missing valid nominal_coverage in (0, 1) "
            f"(got {result_dict.get('nominal_coverage')!r})"
        )
    if empirical is None or not (0.0 <= empirical <= 1.0):
        errors.append(
            f"coverage run {run_obj.id[:8]} missing valid empirical_coverage in [0, 1] "
            f"(got {result_dict.get('empirical_coverage')!r})"
        )
    if n_reps is None or n_reps < 20:
        errors.append(
            f"coverage run {run_obj.id[:8]} requires n_replicates >= 20 "
            f"(got {result_dict.get('n_replicates')!r})"
        )
    if nominal is not None and empirical is not None:
        diff = abs(empirical - nominal)
        if diff > tolerance:
            errors.append(
                f"coverage run {run_obj.id[:8]} failed calibration tolerance: "
                f"|empirical={empirical:.4f} - nominal={nominal:.4f}| = {diff:.4f} > {tolerance:.4f}"
            )

    diagnostics: dict[str, Any] = {
        "nominal_coverage": nominal,
        "empirical_coverage": empirical,
        "n_replicates": n_reps,
        "tolerance": tolerance,
    }
    for diag_key in ("bias", "rank_recovery", "alphabet_k", "sample_n", "tau_int"):
        if diag_key in result_dict:
            diagnostics[diag_key] = result_dict[diag_key]

    return CoverageVerificationResult(
        ok=len(errors) == 0,
        run_id=run_obj.id,
        run_type="coverage_validation",
        errors=tuple(errors),
        diagnostics=diagnostics,
    )


def verify_power_validation_run(
    run_ref: str,
    catalog_dir: Path | None,
    *,
    power_target: float | None = None,
    workspace_root: Path | None = None,
    db: Any = None,
) -> CoverageVerificationResult:
    """Verify a catalog-backed power validation run (Principle P5)."""
    run_obj, sidecar, lookup_err = _load_run_and_sidecar(
        run_ref, catalog_dir, workspace_root=workspace_root, db=db
    )
    if run_obj is None:
        return CoverageVerificationResult(
            ok=False,
            run_id=_strip_run_prefix(run_ref),
            run_type="power_validation",
            errors=(lookup_err or "power validation run not found",),
        )

    errors, result_dict = _common_validation_run_checks(
        run_obj,
        sidecar,
        catalog_dir,
        expected_run_type="power_validation",
        workspace_root=workspace_root,
        db=db,
    )

    empirical_power = _finite_float(result_dict.get("empirical_power"))
    n_reps = _strict_int_val(result_dict.get("n_replicates"))
    eff_target = power_target
    if eff_target is None:
        eff_target = _finite_float(result_dict.get("power_target"))
    if eff_target is None:
        eff_target = 0.80

    if empirical_power is None or not (0.0 <= empirical_power <= 1.0):
        errors.append(
            f"power run {run_obj.id[:8]} missing valid empirical_power in [0, 1] "
            f"(got {result_dict.get('empirical_power')!r})"
        )
    if n_reps is None or n_reps < 20:
        errors.append(
            f"power run {run_obj.id[:8]} requires n_replicates >= 20 "
            f"(got {result_dict.get('n_replicates')!r})"
        )
    if empirical_power is not None and empirical_power < eff_target:
        errors.append(
            f"power run {run_obj.id[:8]} empirical_power={empirical_power:.4f} "
            f"< power_target={eff_target:.4f}"
        )

    diagnostics: dict[str, Any] = {
        "empirical_power": empirical_power,
        "power_target": eff_target,
        "n_replicates": n_reps,
    }
    for diag_key in ("bias", "rank_recovery", "alphabet_k", "sample_n", "tau_int"):
        if diag_key in result_dict:
            diagnostics[diag_key] = result_dict[diag_key]

    return CoverageVerificationResult(
        ok=len(errors) == 0,
        run_id=run_obj.id,
        run_type="power_validation",
        errors=tuple(errors),
        diagnostics=diagnostics,
    )


@dataclass
class GateAuditResult:
    """Campaign-wide audit result across calibration, measure provenance, estimand, nulls, and assumptions."""

    ok: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    disqualified_run_ids: set[str] = field(default_factory=set)
    primary_error_code: BathosErrorCode | None = None
    calibration_probes: list[dict[str, Any]] = field(default_factory=list)
    assumption_waivers: list[dict[str, Any]] = field(default_factory=list)
    unverified_assumptions: list[dict[str, Any]] = field(default_factory=list)

    def raise_for_failure(self) -> None:
        if self.ok:
            return
        msg = "; ".join(self.errors) if self.errors else "measure/estimand/calibration gate failed"
        if self.primary_error_code == BathosErrorCode.CALIBRATION_GATE_UNMET:
            raise CalibrationGateUnmetError(msg)
        if self.primary_error_code == BathosErrorCode.COVERAGE_VALIDATION_UNMET:
            raise CoverageValidationUnmetError(msg)
        if self.primary_error_code == BathosErrorCode.MEASURE_PROVENANCE_MISMATCH:
            raise MeasureProvenanceMismatchError(msg)
        raise EstimandContractInvalidError(msg)


def _infer_catalog_dir(
    db: Any,
    catalog_dir: Path | None,
    workspace_root: Path | None,
) -> Path | None:
    if catalog_dir is not None:
        return Path(catalog_dir)
    if db is not None:
        try:
            for _seq, _name, db_file in db.execute("PRAGMA database_list").fetchall():
                if db_file and db_file != ":memory:":
                    return Path(db_file).parent
        except Exception as exc:
            logger.debug("Could not infer catalog_dir from PRAGMA database_list: %s", exc)
    import os

    env_cat = os.environ.get("BTH_CATALOG_DIR")
    if env_cat:
        return Path(env_cat)
    if workspace_root is not None:
        from bathos.config import find_project_config, load_project_config

        cfg = find_project_config(Path(workspace_root))
        if cfg is not None:
            try:
                return load_project_config(cfg).catalog_dir
            except Exception as exc:
                logger.debug("Could not load project config %s: %s", cfg, exc)
    return None


def _error_code_priority(code: BathosErrorCode) -> int:
    return {
        BathosErrorCode.CALIBRATION_GATE_UNMET: 1,
        BathosErrorCode.COVERAGE_VALIDATION_UNMET: 2,
        BathosErrorCode.MEASURE_PROVENANCE_MISMATCH: 3,
        BathosErrorCode.ESTIMAND_CONTRACT_INVALID: 4,
    }.get(code, 99)


def check_campaign_measure_and_estimand_gates(
    db: Any,
    campaign_id: str,
    claim: Any = None,
    *,
    catalog_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> GateAuditResult:
    """Audit all non-hidden campaign member runs using SHA-verified frozen sidecars."""
    from bathos.breakdown_gate import Unresolvable, resolve_run_sidecar
    from bathos.campaigns import union_campaign_member_ids
    from bathos.runlog.mode import is_log_mode
    from bathos.validate import (
        check_calibration_source_ref,
        validate_assumptions_block,
        validate_estimand_and_nulls,
        validate_measure_provenance_alignment,
        validate_result_schema_meta,
    )

    cat_dir = _infer_catalog_dir(db, catalog_dir, workspace_root)
    ws = workspace_root or Path.cwd()
    member_ids = union_campaign_member_ids(db, campaign_id, cat_dir)
    if not member_ids:
        return GateAuditResult(ok=True)

    active_ids = list(member_ids)
    if cat_dir is not None or db is not None:
        try:
            from bathos.validity import resolve_validity

            v_map = resolve_validity(
                member_ids,
                cat_dir or ws,
                db=db,
                workspace_root=ws,
            )
            active_ids = [
                mid for mid in member_ids if not (v_map.get(mid) and v_map[mid].is_hidden)
            ]
        except Exception as exc:
            logger.debug("Could not filter campaign member runs by validity: %s", exc)

    log_mode = is_log_mode(cat_dir) if cat_dir is not None else False
    audit = GateAuditResult(ok=True)
    seen_probe_run_ids: set[str] = set()

    def _record_error(run_id: str, msg: str, code: BathosErrorCode) -> None:
        audit.ok = False
        audit.errors.append(msg)
        audit.disqualified_run_ids.add(run_id)
        if audit.primary_error_code is None or _error_code_priority(code) < _error_code_priority(
            audit.primary_error_code
        ):
            audit.primary_error_code = code

    # Claim-level assumptions map for one-way sidecar -> claim propagation check
    claim_assumptions_by_id: dict[str, dict[str, Any]] = {}
    if claim is not None and getattr(claim, "assumptions", None):
        for ca in claim.assumptions:
            if isinstance(ca, dict) and ca.get("id"):
                claim_assumptions_by_id[str(ca["id"])] = ca

    for mid in active_ids:
        from bathos.calibration_probe import lookup_run_with_db

        run_obj, _ = lookup_run_with_db(mid, cat_dir, db=db)
        if run_obj is None:
            continue

        resolved = resolve_run_sidecar(run_obj, ws, db=db, log_mode=log_mode)
        if isinstance(resolved, Unresolvable):
            if getattr(run_obj, "sidecar_sha256", ""):
                _record_error(
                    mid,
                    f"run {mid[:8]} frozen sidecar is unresolvable: {resolved.reason}",
                    BathosErrorCode.ESTIMAND_CONTRACT_INVALID,
                )
            continue
        if resolved is None:
            continue
        sidecar = resolved

        # Collect calibration probes for calibrating member runs or referenced probe runs
        if getattr(run_obj, "epistemic_class", None) == "calibrating" and run_obj.id not in seen_probe_run_ids:
            seen_probe_run_ids.add(run_obj.id)
            audit.calibration_probes.append(
                summarize_calibration_probe(
                    run_obj, cat_dir, sidecar=sidecar, workspace_root=ws, db=db
                ).to_dict()
            )
        if sidecar.calibration_gate is not None:
            refs = []
            if sidecar.calibration_gate.probe_run:
                refs.append(sidecar.calibration_gate.probe_run)
            refs.extend(sidecar.calibration_gate.probe_runs)
            for ref in refs:
                if cat_dir is not None or db is not None:
                    p_summ = summarize_calibration_probe(ref, cat_dir, workspace_root=ws, db=db)
                    if p_summ.run_id and p_summ.run_id not in seen_probe_run_ids:
                        seen_probe_run_ids.add(p_summ.run_id)
                        audit.calibration_probes.append(p_summ.to_dict())

        # Collect waivers and unverified assumptions for review_campaign / CampaignReport
        for idx, assump in enumerate(sidecar.assumptions):
            aid = assump.id or f"A_{idx}"
            if assump.waiver:
                audit.assumption_waivers.append(
                    {
                        "run_id": mid,
                        "id": aid,
                        "claim": assump.claim,
                        "source": assump.source,
                        "status": assump.status,
                        "waiver": assump.waiver,
                        "applies_to": assump.applies_to,
                    }
                )
            if assump.status == "unverified":
                audit.unverified_assumptions.append(
                    {
                        "run_id": mid,
                        "id": aid,
                        "claim": assump.claim,
                        "source": assump.source,
                        "waiver": assump.waiver,
                        "applies_to": assump.applies_to,
                    }
                )
                # One-way sidecar -> claim propagation guard
                ca = claim_assumptions_by_id.get(aid)
                if ca is not None and str(ca.get("status", "")).strip() == "tested":
                    _record_error(
                        mid,
                        f"run {mid[:8]} assumption {aid!r} is status='unverified' in sidecar "
                        "without a probe and cannot be marked 'tested' in claim.assumptions",
                        BathosErrorCode.ESTIMAND_CONTRACT_INVALID,
                    )

        # (a) Sidecar [[assumptions]] gate
        a_errs, a_warns = validate_assumptions_block(
            sidecar,
            epistemic_class=getattr(run_obj, "epistemic_class", None),
            gate_ready=True,
            catalog_dir=cat_dir,
            db=db,
        )
        audit.warnings.extend(f"run {mid[:8]}: {w}" for w in a_warns)
        for err in a_errs:
            _record_error(
                mid,
                f"run {mid[:8]} {err.field}: {err.message}",
                BathosErrorCode.ESTIMAND_CONTRACT_INVALID,
            )

        # (b) Calibration gate & run:<id>:<field> sources
        cal_errs, cal_warns = evaluate_calibration_gate(
            sidecar,
            epistemic_class=getattr(run_obj, "epistemic_class", None),
            catalog_dir=cat_dir,
            workspace_root=ws,
            gate_ready=True,
            db=db,
        )
        audit.warnings.extend(f"run {mid[:8]}: {w}" for w in cal_warns)
        for field_name, msg in cal_errs:
            _record_error(
                mid,
                f"run {mid[:8]} {field_name}: {msg}",
                BathosErrorCode.CALIBRATION_GATE_UNMET,
            )
        if (cat_dir is not None or db is not None) and sidecar.kind == SidecarKind.EXPERIMENT:
            for lbl, spec in sidecar.outcomes.items():
                if not spec.source or "${" in spec.source:
                    continue
                issue_code, issue_msg, _ro, _res = check_calibration_source_ref(
                    spec.source, cat_dir, db=db
                )
                if issue_code is not None and issue_msg:
                    _record_error(
                        mid,
                        f"run {mid[:8]} outcomes.{lbl}.source: {issue_msg}",
                        BathosErrorCode.CALIBRATION_GATE_UNMET,
                    )

        # (c) Measure provenance & threshold convention alignment (#3096)
        rsm_errs, rsm_warns = validate_result_schema_meta(sidecar)
        audit.warnings.extend(f"run {mid[:8]}: {w}" for w in rsm_warns)
        for err in rsm_errs:
            _record_error(
                mid,
                f"run {mid[:8]} {err.field}: {err.message}",
                BathosErrorCode.MEASURE_PROVENANCE_MISMATCH,
            )
        mp_errs, mp_warns = validate_measure_provenance_alignment(
            sidecar, gate_ready=True, strict_measures=True
        )
        audit.warnings.extend(f"run {mid[:8]}: {w}" for w in mp_warns)
        for err in mp_errs:
            _record_error(
                mid,
                f"run {mid[:8]} {err.field}: {err.message}",
                BathosErrorCode.MEASURE_PROVENANCE_MISMATCH,
            )

        # (d) Estimand, null-role, coverage & power validation (#2677)
        en_errs, en_warns = validate_estimand_and_nulls(
            sidecar,
            epistemic_class=getattr(run_obj, "epistemic_class", None),
            gate_ready=True,
            catalog_dir=cat_dir,
            workspace_root=ws,
            db=db,
        )
        audit.warnings.extend(f"run {mid[:8]}: {w}" for w in en_warns)
        for err in en_errs:
            err_code = (
                BathosErrorCode.COVERAGE_VALIDATION_UNMET
                if (
                    "coverage" in err.field
                    or "power" in err.field
                    or "coverage" in err.message.lower()
                    or "power" in err.message.lower()
                )
                else BathosErrorCode.ESTIMAND_CONTRACT_INVALID
            )
            _record_error(mid, f"run {mid[:8]} {err.field}: {err.message}", err_code)

    return audit
