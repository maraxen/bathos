"""WP05b grader integration checks: G13, G14, G15, G17, G18, G24, and --reexecute.

Implements Spec 261123 §3.5, §3.6, §3.8, §3.9, §3.11.1, §5, and §12.2 WP05b:
- G13: C-NP digest comparison and nondegeneracy checks (`components.py`).
- G14: RNG stream consumption and C-RNG0 witness evaluation (`rng_streams.py` / `rng.py`).
- G15: Default supplementary check evaluation and no-relax invariant (`supplementary.py`).
- G17: Component tree, consistency flags, and first-divergence diagnostics (informational).
- G18: Metric-ledger precedent lookup (informational; declare-time enforcement in `declare.py`).
- G24: Runtime own-code-path dispatch/io_callback counter verification.
- `--verify --reexecute`: Clean subprocess re-execution of stored cell evidence runs.

CRITICAL: This module NEVER imports ``torch``, ``jax``, or ``xtrax``.
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.catalog import init_catalog
from bathos.errors import ParityReexecuteError
from bathos.parity.axes import compute_axes_and_clauses
from bathos.parity.components import (
    check_cell_nondegeneracy,
    detect_consistency_flags,
    locate_first_divergence,
    validate_component_tree,
)
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.grader_core import GradeContext
from bathos.parity.headline import headline_counts
from bathos.parity.metric_ledger import lookup_g18_precedent_data
from bathos.parity.npy_stdlib import StringArray
from bathos.parity.output_form import (
    SHAPE_MISMATCH_FLAG,
    compare_output_form,
    has_undeclared_shape,
)
from bathos.parity.own_path import (
    CONTROL,
    MIXED_READ,
    MIXED_READ_FLAG,
    OTHER_WEIGHTS,
    OTHER_WEIGHTS_FLAG,
    REFERENCE,
    SHOWN,
    OwnPath,
    g24_witness,
    judge_own_path,
    not_shown_blocks,
)
from bathos.parity.rng import resolve_rng_for_use
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore
from bathos.parity.supplementary import (
    apply_supplementary_checks,
    assert_no_relax_invariant,
    record_supplementary_results,
)
from bathos.schema import Run
from bathos.workspace import resolve_workspace


def _normalize_code_key_value(val: Any) -> Any:
    if isinstance(val, Mapping):
        status = val.get("status")
        if status == "absent":
            return None
        if status == "ok":
            return (
                val.get("graph_key")
                or val.get("code_digest")
                or val.get("key")
                or val.get("implementation_sha256")
                or dict(val)
            )
        return dict(val)
    return val


# ---------------------------------------------------------------------------
# G13: C-NP & Nondegeneracy
# ---------------------------------------------------------------------------


def evaluate_c_np_witness(
    manifest: Mapping[str, Any],
    *,
    has_tolerance: bool,
) -> tuple[bool, str | None, dict[str, Any]]:
    """Evaluate ``witnesses['c_np']`` per Spec §3.5.3 and WP05b G13.

    Supports both WP07 (``torch_adapter.py``) and WP08 (``xtrax.bathos_adapters``)
    witness field layouts and verifies the emitted digests directly.
    """
    witnesses = manifest.get("witnesses")
    if not isinstance(witnesses, Mapping) or witnesses.get("c_np") is None:
        return True, None, {"present": False, "status": "absent"}

    c_np = witnesses["c_np"]
    if not isinstance(c_np, Mapping):
        return (
            False,
            "c_np_failed",
            {"present": True, "status": "failed", "reason": "malformed_c_np"},
        )

    status = str(c_np.get("status", "")).strip()
    passed = c_np.get("passed")
    reason = c_np.get("reason")
    repro_status = c_np.get("repro_floor_status")
    within_floor_flag = bool(c_np.get("c_np_within_repro_floor", False)) or (
        status == "c_np_within_repro_floor" or repro_status == "c_np_within_repro_floor"
    )

    off1 = c_np.get("off_1_sha256") or c_np.get("capture_off_1_sha256")
    off2 = c_np.get("off_2_sha256") or c_np.get("capture_off_2_sha256")
    on_sha = c_np.get("on_sha256") or c_np.get("capture_on_sha256")

    # Direct digest comparison by the grader (§3.5.3):
    # - If capture-off runs were bitwise equal, capture-on must match capture-off.
    # - If capture-off runs differed, only c_np_within_repro_floor with a declared tolerance clears.
    digests_ok = True
    if isinstance(off1, str) and isinstance(off2, str):
        if off1 == off2:
            if not (isinstance(on_sha, str) and bool(on_sha) and on_sha == off1):
                digests_ok = False
        else:
            if not (
                within_floor_flag
                and has_tolerance
                and passed is True
                and repro_status != "no_repro_floor"
            ):
                digests_ok = False

    if (
        not digests_ok
        or passed is not True
        or status in ("failed", "inconclusive")
        or reason == "c_np_failed"
        or repro_status == "no_repro_floor"
        or (within_floor_flag and not has_tolerance)
    ):
        return (
            False,
            "c_np_failed",
            {
                "present": True,
                "status": status or "failed",
                "repro_floor_status": repro_status,
                "reason": reason or "c_np_failed",
            },
        )

    return (
        True,
        None,
        {
            "present": True,
            "status": status or "passed",
            "repro_floor_status": repro_status,
            "reason": None,
        },
    )


def _split_numeric_and_string_batches(
    ours_batches: Sequence[Mapping[str, Any]],
    ref_batches: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Separate numeric arrays (for components.check_cell_nondegeneracy) from StringArrays."""
    num_ours: list[dict[str, Any]] = []
    num_ref: list[dict[str, Any]] = []
    str_reasons: list[str] = []

    for b_idx, (o_map, r_map) in enumerate(zip(ours_batches, ref_batches, strict=True)):
        if sorted(o_map) != sorted(r_map):
            str_reasons.append(f"array_keys_mismatch_at_{b_idx}")
            continue
        no: dict[str, Any] = {}
        nr: dict[str, Any] = {}
        for k in sorted(o_map):
            ov = o_map[k]
            rv = r_map[k]
            if isinstance(ov, StringArray) or isinstance(rv, StringArray):
                if not isinstance(ov, StringArray) or not isinstance(rv, StringArray):
                    str_reasons.append(f"{k}:dtype_mismatch:string_vs_numeric")
                    continue
                if ov.shape != rv.shape:
                    str_reasons.append(f"{k}:shape_mismatch:ours={ov.shape},ref={rv.shape}")
                if not ov.values or not rv.values:
                    str_reasons.append(f"{k}:empty_string_array")
            else:
                no[k] = ov
                nr[k] = rv
        if no or nr:
            num_ours.append(no)
            num_ref.append(nr)
    return num_ours, num_ref, str_reasons


def evaluate_batches_nondegeneracy(
    ours_batches: Sequence[Mapping[str, Any]],
    ref_batches: Sequence[Mapping[str, Any]],
    *,
    input_keys: Sequence[Any] | None = None,
    seam: Mapping[str, Any] | None = None,
    tol: Mapping[str, Any] | None = None,
    allow_all_nonfinite_matching_masks: bool = False,
) -> dict[str, Any]:
    """Run WP06 nondegeneracy checks across one or more paired output batches."""
    if not ours_batches or len(ours_batches) != len(ref_batches):
        return {"status": "degenerate", "reasons": ["empty_or_mismatched_batches"]}

    num_ours, num_ref, reasons = _split_numeric_and_string_batches(ours_batches, ref_batches)
    if num_ours:
        atol = float(tol.get("atol", 0.0)) if isinstance(tol, Mapping) else 0.0
        rtol = float(tol.get("rtol", 0.0)) if isinstance(tol, Mapping) else 0.0
        if allow_all_nonfinite_matching_masks:
            # Check individual tensor pairs with bug-compatible nonfinite mask tolerance
            allow_const = (
                bool(seam.get("allow_constant", False)) if isinstance(seam, Mapping) else False
            )
            exp_val = seam.get("expected_value") if isinstance(seam, Mapping) else None
            from bathos.parity.components import check_tensor_nondegeneracy

            for o_map, r_map in zip(num_ours, num_ref, strict=True):
                for k in sorted(o_map):
                    t_res = check_tensor_nondegeneracy(
                        o_map[k],
                        r_map[k],
                        allow_constant=allow_const,
                        expected_value=exp_val,
                        atol=atol,
                        rtol=rtol,
                        allow_all_nonfinite_matching_masks=True,
                    )
                    if t_res.status != "nondegenerate":
                        reasons.extend(f"{k}:{r}" for r in t_res.reasons)
        else:
            res = check_cell_nondegeneracy(
                ours_batches=num_ours,
                ref_batches=num_ref,
                input_keys=input_keys if len(num_ours) == len(ours_batches) else None,
                seam=seam,
                atol=atol,
                rtol=rtol,
            )
            if res.status != "nondegenerate":
                reasons.extend(res.reasons)

    deduped = list(dict.fromkeys(reasons))
    return {
        "status": "degenerate" if deduped else "nondegenerate",
        "reasons": deduped,
    }


def evaluate_manifest_nondegeneracy(
    ours_arrays: Mapping[str, Any],
    ref_arrays: Mapping[str, Any],
    *,
    seam: Mapping[str, Any] | None = None,
    tol: Mapping[str, Any] | None = None,
    allow_all_nonfinite_matching_masks: bool = False,
) -> dict[str, Any]:
    """Run WP06 nondegeneracy checks on a single manifest's paired arrays."""
    return evaluate_batches_nondegeneracy(
        [ours_arrays],
        [ref_arrays],
        seam=seam,
        tol=tol,
        allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
    )


def find_component_seam(
    declaration: Mapping[str, Any], component_id: str
) -> Mapping[str, Any] | None:
    """Return the declared ``seam`` table for *component_id* if present."""
    for comp in declaration.get("component", ()) or ():
        if isinstance(comp, Mapping) and str(comp.get("id", "")) == component_id:
            seam = comp.get("seam")
            if isinstance(seam, Mapping):
                return seam
    return None


# ---------------------------------------------------------------------------
# G14: RNG Witnesses
# ---------------------------------------------------------------------------


def evaluate_rng_witnesses(
    manifest: Mapping[str, Any],
    *,
    use_obj: Mapping[str, Any] | None = None,
    declaration: Mapping[str, Any] | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Evaluate G14 RNG stream consumption and C-RNG0 witnesses on *manifest*."""
    witnesses = manifest.get("witnesses")
    rng_cfg = None
    strategy = "deterministic"
    if isinstance(declaration, Mapping) and isinstance(use_obj, Mapping) and use_obj.get("id"):
        try:
            rng_cfg = resolve_rng_for_use(declaration, str(use_obj["id"]))
            strategy = rng_cfg.strategy
        except Exception:
            return (
                False,
                ["rng_check_failed"],
                {
                    "present": False,
                    "reasons": ["rng_config_unresolvable"],
                },
            )

    failed_reasons: list[str] = []
    present = False
    requires_streams = strategy == "injected_stream"

    if not isinstance(witnesses, Mapping):
        if requires_streams:
            return (
                False,
                ["rng_check_failed"],
                {
                    "present": False,
                    "reasons": ["missing_rng_witnesses"],
                },
            )
        return True, [], {"present": False}

    rng_s = witnesses.get("rng_streams")
    if isinstance(rng_s, Mapping) and rng_s:
        present = True
        if rng_s.get("passed") is False:
            failed_reasons.append(str(rng_s.get("reason") or "rng_streams_failed"))
        if rng_s.get("status") == "fail":
            failed_reasons.append("rng_streams_status_fail")
        sites = rng_s.get("sites") or ()
        seen_sites: set[str] = set()
        for site in sites:
            if not isinstance(site, Mapping):
                failed_reasons.append("malformed_site")
                continue
            sid = str(site.get("site_id", "<unknown>"))
            seen_sites.add(sid)
            cur = site.get("cursor")
            length = site.get("length")
            overflow = bool(site.get("overflow", False))
            st = site.get("status")
            if (
                isinstance(cur, int)
                and not isinstance(cur, bool)
                and isinstance(length, int)
                and not isinstance(length, bool)
            ):
                if cur < length:
                    failed_reasons.append(f"site:{sid}:stream_unused")
                elif cur > length:
                    failed_reasons.append(f"site:{sid}:stream_exhausted")
            if overflow:
                failed_reasons.append(f"site:{sid}:overflow")
            if st in ("unused", "exhausted"):
                failed_reasons.append(f"site:{sid}:{st}")
        if requires_streams and rng_cfg is not None:
            required_sites = {s.id for s in rng_cfg.draw_sites}
            missing_sites = sorted(required_sites - seen_sites)
            if not sites:
                failed_reasons.append("rng_streams_empty")
            for sid in missing_sites:
                failed_reasons.append(f"site:{sid}:missing")
            declared_bundle = rng_cfg.stream_bundle_sha256
            if declared_bundle:
                witness_bundle = rng_s.get("stream_bundle_sha256")
                if not isinstance(witness_bundle, str) or not witness_bundle.strip():
                    failed_reasons.append("stream_bundle_sha256_missing")
                elif witness_bundle.strip().lower() != declared_bundle.strip().lower():
                    failed_reasons.append("stream_bundle_sha256_mismatch")
        crng = rng_s.get("c_rng0")
        if isinstance(crng, Mapping):
            if crng.get("passed") is False:
                failed_reasons.append(str(crng.get("reason") or "c_rng0_failed"))
            if strategy == "deterministic":
                if crng.get("random_primitives"):
                    failed_reasons.append("c_rng0_random_primitives")
                if crng.get("generator_constructions"):
                    failed_reasons.append("c_rng0_generator_constructions")
    elif requires_streams:
        failed_reasons.append("missing_rng_streams")

    legacy_rng = witnesses.get("rng")
    if isinstance(legacy_rng, Mapping):
        present = True
        if (
            legacy_rng.get("passed") is False
            or legacy_rng.get("c_rng0_passed") is False
            or legacy_rng.get("status") == "fail"
            or bool(legacy_rng.get("violations"))
        ):
            failed_reasons.append("legacy_rng_failed")
        site_counts = legacy_rng.get("site_counts")
        if isinstance(site_counts, Mapping):
            for sid, sc in site_counts.items():
                if isinstance(sc, Mapping) and sc.get("recorded") != sc.get("consumed"):
                    failed_reasons.append(f"site:{sid}:recorded_consumed_mismatch")

    legacy_crng0 = witnesses.get("c_rng0")
    if isinstance(legacy_crng0, Mapping):
        present = True
        if legacy_crng0.get("passed") is False or legacy_crng0.get("status") == "fail":
            failed_reasons.append("legacy_c_rng0_failed")

    if failed_reasons:
        return (
            False,
            ["rng_check_failed"],
            {"present": present, "reasons": list(dict.fromkeys(failed_reasons))},
        )
    return True, [], {"present": present, "reasons": []}


# ---------------------------------------------------------------------------
# G24: Runtime Path-Taken Counter
# ---------------------------------------------------------------------------


def evaluate_g24_witness(
    manifest: Mapping[str, Any],
    *,
    ref_kind: str,
    own_path: OwnPath | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    """Evaluate the G24 own-path evidence: the recorded calls and ``witnesses['g24_dispatch']``.

    Recorded calls that name the reference fail whatever the witness says.
    """
    own = own_path or judge_own_path(manifest, declaration={}, reference={"kind": ref_kind})
    g24 = g24_witness(manifest)
    if own.status == REFERENCE:
        return (
            False,
            ["own_path_not_shown"],
            {"present": g24 is not None, "reason": "ours_is_reference"},
        )
    if own.status == MIXED_READ:
        return False, [MIXED_READ_FLAG], {"present": g24 is not None, "reason": "mixed_dump_file_read"}
    if own.status == OTHER_WEIGHTS:
        return (
            False,
            [OTHER_WEIGHTS_FLAG],
            {"present": g24 is not None, "reason": "other_weights"},
        )

    if g24 is None:
        if own.status not in (SHOWN, CONTROL) and not_shown_blocks(ref_kind, manifest):
            return (
                False,
                ["own_path_not_shown"],
                {"present": False, "reason": "missing_g24_dispatch"},
            )
        return True, [], {"present": False}

    if not isinstance(g24, Mapping):
        return False, ["own_path_not_shown"], {"present": True, "reason": "malformed_g24_dispatch"}

    reasons: list[str] = []
    dispatch_count = g24.get("dispatch_count")
    if (
        isinstance(dispatch_count, bool)
        or not isinstance(dispatch_count, int)
        or dispatch_count <= 0
    ):
        reasons.append("dispatch_count_zero")
    if g24.get("delegated_to_reference") is True:
        reasons.append("delegated_to_reference")
    ref_calls = g24.get("reference_calls_during_ours", 0)
    if isinstance(ref_calls, int) and not isinstance(ref_calls, bool) and ref_calls > 0:
        reasons.append("reference_calls_during_ours")
    if g24.get("passed") is not True:
        reasons.append("g24_passed_false")

    ck_differ = g24.get("code_keys_differ")
    if ck_differ is False:
        reasons.append("code_keys_equal")
    if g24.get("ours_code_key") is not None and g24.get("reference_code_key") is not None:
        nk_o = _normalize_code_key_value(g24.get("ours_code_key"))
        nk_r = _normalize_code_key_value(g24.get("reference_code_key"))
        if (
            nk_o is not None
            and nk_r is not None
            and nk_o == nk_r
            and "code_keys_equal" not in reasons
        ):
            reasons.append("code_keys_equal")

    if reasons:
        return False, ["own_path_not_shown"], {"present": True, "reasons": reasons}
    return True, [], {"present": True, "reasons": []}


# ---------------------------------------------------------------------------
# Combined Manifest & Cell-Level G13/G14/G24 Integration
# ---------------------------------------------------------------------------


def evaluate_manifest_checks(
    *,
    manifest: Mapping[str, Any],
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    use_obj: Mapping[str, Any],
    ref_kind: str,
    ours_batches: Sequence[Mapping[str, Any]] = (),
    ref_batches: Sequence[Mapping[str, Any]] = (),
    input_keys: Sequence[Any] | None = None,
    tol: Mapping[str, Any] | None = None,
    allow_all_nonfinite_matching_masks: bool = False,
    own_path: OwnPath | None = None,
    ours_dtypes: Sequence[Mapping[str, str]] = (),
    ref_dtypes: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    """Evaluate G13 (C-NP + nondegeneracy), G14 (RNG), and G24 (own code path) for a manifest."""
    has_tol = tol is not None or bool(plan_cell.get("tolerance_id"))
    cnp_ok, cnp_flag, cnp_detail = evaluate_c_np_witness(manifest, has_tolerance=has_tol)
    rng_ok, rng_flags, rng_detail = evaluate_rng_witnesses(
        manifest, use_obj=use_obj, declaration=declaration
    )
    g24_ok, g24_flags, g24_detail = evaluate_g24_witness(manifest, ref_kind=ref_kind, own_path=own_path)

    seam = find_component_seam(declaration, str(plan_cell.get("component_id", "")))
    if ours_batches and ref_batches:
        nondeg = evaluate_batches_nondegeneracy(
            ours_batches,
            ref_batches,
            input_keys=input_keys,
            seam=seam,
            tol=tol,
            allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
        )
    else:
        nondeg = {"status": "not_checked", "reasons": []}

    return {
        "c_np_ok": cnp_ok,
        "c_np_flag": cnp_flag,
        "c_np_detail": cnp_detail,
        "rng_ok": rng_ok,
        "rng_flags": rng_flags,
        "rng_detail": rng_detail,
        "g24_ok": g24_ok,
        "g24_flags": g24_flags,
        "g24_detail": g24_detail,
        "nondegeneracy": nondeg,
        "output_form": compare_output_form(
            str(use_obj.get("parity_kind") or ""),
            use_obj,
            ours_batches,
            ref_batches,
            ours_dtypes=ours_dtypes,
            ref_dtypes=ref_dtypes,
        ),
    }


def is_kind_mismatch_only_reason(reason: str) -> bool:
    return (
        ":dtype_mismatch:" in reason
        or ":shape_mismatch:" in reason
        or reason.startswith(("dtype_mismatch:", "shape_mismatch:"))
    )


def apply_manifest_checks_to_eval(
    eval_out: dict[str, Any],
    checks_res: Mapping[str, Any],
) -> dict[str, Any]:
    """Fold G13 (C-NP + nondegeneracy), G14 (RNG), and G24 (dispatch) onto a single manifest eval dict."""
    flags: list[str] = [str(f) for f in (eval_out.get("flags") or ())]
    verdict = str(eval_out.get("verdict", "inconclusive"))
    achieved: list[str] = [str(k) for k in (eval_out.get("achieved_kinds") or ())]

    nondeg = checks_res.get("nondegeneracy")
    if isinstance(nondeg, Mapping) and nondeg.get("status") != "not_checked":
        cur_nd = eval_out.get("nondegeneracy")
        if nondeg.get("status") == "degenerate":
            merged_reasons = list(
                dict.fromkeys(
                    [
                        *(cur_nd.get("reasons") or () if isinstance(cur_nd, Mapping) else ()),
                        *(nondeg.get("reasons") or ()),
                    ]
                )
            )
            eval_out["nondegeneracy"] = {"status": "degenerate", "reasons": merged_reasons}
            # Shapes and dtypes are judged by `output_form`; only flag `degenerate_capture` when an
            # actual nondegeneracy violation (all-zero, constant, all-nonfinite, empty, etc.) occurs.
            has_true_degeneracy = any(
                not is_kind_mismatch_only_reason(str(r)) for r in merged_reasons
            )
            if has_true_degeneracy:
                if "degenerate_capture" not in flags:
                    flags.append("degenerate_capture")
                if verdict == "pass":
                    verdict = "inconclusive"
                    achieved = []
        elif isinstance(cur_nd, Mapping) and cur_nd.get("status") == "degenerate":
            # Preserve existing degenerate status (e.g., all-nonfinite)
            pass
        else:
            eval_out["nondegeneracy"] = dict(nondeg)

    if not checks_res.get("c_np_ok", True):
        cnp_flag = str(checks_res.get("c_np_flag") or "c_np_failed")
        if cnp_flag not in flags:
            flags.append(cnp_flag)
        if verdict == "pass":
            verdict = "inconclusive"
            achieved = []

    if not checks_res.get("rng_ok", True):
        for fl in checks_res.get("rng_flags") or ("rng_check_failed",):
            if fl not in flags:
                flags.append(fl)
        verdict = "fail"
        achieved = []

    if not checks_res.get("g24_ok", True):
        g24_flags = checks_res.get("g24_flags") or ("own_path_not_shown",)
        for fl in g24_flags:
            if fl not in flags:
                flags.append(fl)
        if list(g24_flags) != [MIXED_READ_FLAG]:
            verdict = "fail"
            achieved = []
        elif verdict == "pass":  # what differs from the reference still fails
            verdict = "inconclusive"
            achieved = []

    if form := checks_res.get("output_form"):
        eval_out["_output_form"] = form
        if has_undeclared_shape(form):
            if SHAPE_MISMATCH_FLAG not in flags:
                flags.append(SHAPE_MISMATCH_FLAG)
            verdict = "fail"
            achieved = []

    eval_out["verdict"] = verdict
    eval_out["flags"] = flags
    eval_out["achieved_kinds"] = achieved
    return eval_out


def apply_record_c_np_propagation(
    evaluated_cells: Sequence[dict[str, Any]],
    *,
    manifests: Sequence[Mapping[str, Any]],
    declaration: Mapping[str, Any],
) -> None:
    """Propagate C-NP failure across every component cell of an instrumented record (§3.5.3)."""
    if str(declaration.get("parity", {}).get("instrumentation", "instrumented")) != "instrumented":
        return
    if not declaration.get("component"):
        return

    tol_ids = {
        str(t.get("id", ""))
        for t in (declaration.get("tolerance") or ())
        if isinstance(t, Mapping) and t.get("id")
    }
    has_any_tol = bool(tol_ids)
    any_cnp_failed = False
    for m in manifests:
        ok, _, _ = evaluate_c_np_witness(m, has_tolerance=has_any_tol)
        if not ok:
            any_cnp_failed = True
            break
    if not any_cnp_failed:
        return

    for cell in evaluated_cells:
        if cell.get("verdict") in ("waived", "not_covered", "not_run"):
            continue
        if cell.get("verdict") == "pass":
            cell["verdict"] = "inconclusive"
            cell["achieved_kinds"] = []
        flags = cell.setdefault("flags", [])
        if isinstance(flags, list) and "c_np_failed" not in flags:
            flags.append("c_np_failed")


# ---------------------------------------------------------------------------
# G15: Supplementary Checks & No-Relax Invariant
# ---------------------------------------------------------------------------


def apply_default_supplementary_checks(
    evaluated_cells: list[dict[str, Any]],
    *,
    declaration: Mapping[str, Any],
    decl_path: Path,
    grade_context: GradeContext,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run WP16 supplementary checks by default when ``[[check]]`` is present and hooks didn't already run."""
    sup_meta = getattr(grade_context, "supplementary_results", {}) or {}
    raw_sup = (
        sup_meta.get("supplementary")
        if isinstance(sup_meta, Mapping) and sup_meta.get("supplementary") is not None
        else getattr(grade_context, "supplementary", None)
    )
    raw_cadm = (
        sup_meta.get("checks_admissibility")
        if isinstance(sup_meta, Mapping) and sup_meta.get("checks_admissibility") is not None
        else getattr(grade_context, "checks_admissibility", None)
    )
    already_ran = bool(
        (
            isinstance(raw_sup, Sequence)
            and not isinstance(raw_sup, (str, bytes))
            and len(raw_sup) > 0
        )
        or (
            isinstance(raw_cadm, Sequence)
            and not isinstance(raw_cadm, (str, bytes))
            and len(raw_cadm) > 0
        )
        or any(
            isinstance(c.get("_supplementary"), list)
            or isinstance(c.get("_checks_admissibility"), list)
            for c in evaluated_cells
        )
    )

    if not already_ran and declaration.get("check"):
        before_cells = copy.deepcopy(evaluated_cells)
        res = apply_supplementary_checks(
            evaluated_cells,
            declaration,
            base_dir=decl_path.parent,
            context=grade_context,
        )
        assert_no_relax_invariant(before_cells, evaluated_cells)
        record_supplementary_results(
            grade_context,
            checks_admissibility=res["checks_admissibility"],
            supplementary=res["supplementary"],
        )
        return list(res["supplementary"]), list(res["checks_admissibility"])

    payload_supplementary = (
        list(raw_sup)
        if isinstance(raw_sup, Sequence) and not isinstance(raw_sup, (str, bytes))
        else []
    )
    payload_checks_admissibility = (
        list(raw_cadm)
        if isinstance(raw_cadm, Sequence) and not isinstance(raw_cadm, (str, bytes))
        else []
    )
    for c in evaluated_cells:
        if isinstance(c.get("_supplementary"), list):
            payload_supplementary.extend(c.pop("_supplementary"))
        if isinstance(c.get("_checks_admissibility"), list):
            payload_checks_admissibility.extend(c.pop("_checks_admissibility"))
    return payload_supplementary, payload_checks_admissibility


# ---------------------------------------------------------------------------
# G17: Component Tree, Consistency Flags, First Divergence (Informational)
# ---------------------------------------------------------------------------


def _extract_localisation_control(
    declaration: Mapping[str, Any],
    manifests: Sequence[Mapping[str, Any]],
) -> Any:
    for key in ("localisation_control", "localization_control", "control"):
        if key in declaration and declaration[key] is not None:
            return declaration[key]
    for m in manifests:
        w = m.get("witnesses")
        if isinstance(w, Mapping):
            for key in ("localisation_control", "localization_control"):
                if key in w and w[key] is not None:
                    return w[key]
    return None


def evaluate_g17_components(
    *,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    manifests: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Compute G17 informational component tree, consistency flags, and first divergence."""
    raw_comps = declaration.get("component")
    if (
        isinstance(raw_comps, Sequence)
        and not isinstance(raw_comps, (str, bytes))
        and len(raw_comps) > 0
    ):
        tree = validate_component_tree(raw_comps)
        comp_records = tree.to_records()
        c_flags = [f.to_dict() for f in detect_consistency_flags(tree, evaluated_cells)]
        loc_ctrl = _extract_localisation_control(declaration, manifests)
        first_div = locate_first_divergence(
            tree,
            evaluated_cells,
            localisation_control=loc_ctrl,
        ).to_dict()
        return comp_records, c_flags, first_div

    # Minimal fallback component listing from cell_plan when no [[component]] is declared
    seen_cids: list[str] = []
    for pc in declaration.get("cell_plan", ()) or ():
        if isinstance(pc, Mapping) and pc.get("component_id"):
            cid = str(pc["component_id"])
            if cid not in seen_cids:
                seen_cids.append(cid)
    comp_records = [
        {
            "id": cid,
            "parent": "",
            "kind": "model",
            "order": idx,
            "role": "leaf",
            "children": [],
        }
        for idx, cid in enumerate(seen_cids)
    ]
    return (
        comp_records,
        [],
        {
            "status": "not_defined",
            "component_id": None,
            "reason": "no_component_tree",
            "use_id": None,
            "knob_setting": None,
            "axis_value": None,
            "cell_id": None,
            "order_index": None,
            "localisation_control_passed": False,
        },
    )


# ---------------------------------------------------------------------------
# G18: Metric-Ledger Precedent Lookup (Informational at Grade)
# ---------------------------------------------------------------------------


def evaluate_g18_precedents(
    *,
    store: ParityStore,
    declaration: Mapping[str, Any],
) -> dict[str, Any]:
    """Run G18 ``lookup_g18_precedent_data`` per ``[[use]]`` (informational)."""
    uses_out: dict[str, dict[str, Any]] = {}
    all_valid = True
    for use in declaration.get("use", ()) or ():
        if not isinstance(use, Mapping) or not use.get("id"):
            continue
        uid = str(use["id"])
        info = lookup_g18_precedent_data(store, use=use)
        uses_out[uid] = info
        if not info.get("valid"):
            all_valid = False
    return {"all_valid": all_valid, "uses": uses_out}


# ---------------------------------------------------------------------------
# --verify --reexecute: Subprocess Re-Execution
# ---------------------------------------------------------------------------


def _resolve_reexec_argv(run: Run) -> list[str]:
    if run.argv:
        argv = [str(x) for x in run.argv if str(x)]
    elif run.command and run.command.strip():
        argv = shlex.split(run.command)
    else:
        return []
    if not argv:
        return []

    exe_name = Path(argv[0]).name
    if exe_name == "bth" and len(argv) >= 3 and argv[1] == "run":
        rest = argv[2:]
        # Skip bth run options to locate the target script when possible
        idx = 0
        while idx < len(rest) and rest[idx].startswith("-"):
            opt = rest[idx]
            idx += 1
            if "=" not in opt and opt in (
                "--stage",
                "--stage-name",
                "--sidecar",
                "--derived-from",
                "--tag",
                "--campaign",
            ):
                idx += 1
        if idx < len(rest) and rest[idx].endswith(".py"):
            return [sys.executable, *rest[idx:]]
    if exe_name in ("python", "python3"):
        argv[0] = sys.executable
    return argv


def _rewrite_store_args(argv: list[str], tmp_store: Path, tmp_cat: Path) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--parity-store" and i + 1 < len(argv):
            out.extend(["--parity-store", str(tmp_store)])
            i += 2
            continue
        if arg.startswith("--parity-store="):
            out.append(f"--parity-store={tmp_store}")
            i += 1
            continue
        if arg == "--catalog-dir" and i + 1 < len(argv):
            out.extend(["--catalog-dir", str(tmp_cat)])
            i += 2
            continue
        if arg.startswith("--catalog-dir="):
            out.append(f"--catalog-dir={tmp_cat}")
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _resolve_run_cwd(run: Run, decl_path: Path) -> Path:
    try:
        meta = json.loads(run.metadata) if run.metadata else {}
    except (ValueError, TypeError):
        meta = {}
    if isinstance(meta, Mapping):
        for key in ("cwd", "worktree_root"):
            cand = meta.get(key)
            if isinstance(cand, str) and cand.strip() and Path(cand).is_dir():
                return Path(cand)
    ws = resolve_workspace(decl_path.parent)
    if ws.fs_root.is_dir():
        return ws.fs_root
    return decl_path.parent


def _extract_call_outcomes(manifest: Mapping[str, Any]) -> dict[str, list[tuple[Any, ...]]]:
    """Extract ordered call signatures (returned digests or rejection outcomes) per side."""
    out: dict[str, list[tuple[Any, ...]]] = {}
    for rec in manifest.get("compared_calls") or ():
        if not isinstance(rec, Mapping):
            continue
        side = str(rec.get("side", ""))
        if not side:
            continue
        outcome = rec.get("outcome")
        if outcome == "returned":
            osha = rec.get("output_sha256")
            if isinstance(osha, str) and osha and not osha.startswith("failed:"):
                out.setdefault(side, []).append(("returned", osha))
            else:
                out.setdefault(side, []).append(("invalid_returned", osha))
        elif outcome == "raised":
            exc = rec.get("exception") or rec.get("exception_type")
            exc_norm = str(exc).strip() if isinstance(exc, str) and exc.strip() else None
            es = rec.get("exit_status")
            es_norm = es if isinstance(es, int) and not isinstance(es, bool) else None
            out.setdefault(side, []).append(("raised", exc_norm, es_norm))
        elif outcome is not None:
            out.setdefault(side, []).append((str(outcome),))
    return out


def _extract_returned_digests(manifest: Mapping[str, Any]) -> dict[str, list[str]]:
    """Extract ordered ``output_sha256`` digests per running side from ``compared_calls``."""
    out: dict[str, list[str]] = {}
    for rec in manifest.get("compared_calls") or ():
        if not isinstance(rec, Mapping):
            continue
        if rec.get("outcome") != "returned":
            continue
        side = str(rec.get("side", ""))
        osha = rec.get("output_sha256")
        if side and isinstance(osha, str) and osha:
            out.setdefault(side, []).append(osha)
    return out


def _manifest_digests_match(
    stored_manifest: Mapping[str, Any],
    reexec_manifest: Mapping[str, Any] | None,
) -> bool:
    if reexec_manifest is None:
        return False
    stored_outcomes = _extract_call_outcomes(stored_manifest)
    reexec_outcomes = _extract_call_outcomes(reexec_manifest)
    if not stored_outcomes:
        return False
    for side, expected_sigs in stored_outcomes.items():
        if not expected_sigs:
            return False
        has_concrete = any(sig[0] in ("returned", "raised") for sig in expected_sigs)
        has_invalid = any(sig[0] == "invalid_returned" for sig in expected_sigs)
        if not has_concrete or has_invalid:
            return False
        if reexec_outcomes.get(side) != expected_sigs:
            return False
    return True


def _active_cell_manifests(
    cell: Mapping[str, Any],
    manifests: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Return non-superseded active manifests for *cell*, respecting ``evidence_run_ids``."""
    superseded = {str(r) for r in (cell.get("superseded_run_ids") or ()) if str(r)}
    ev_raw = cell.get("evidence_run_ids")
    ev_set = (
        {str(r) for r in ev_raw if str(r)}
        if isinstance(ev_raw, Sequence) and not isinstance(ev_raw, (str, bytes))
        else None
    )
    active: list[Mapping[str, Any]] = []
    for m in manifests:
        rid = str(m.get("run_id", ""))
        if not rid or rid in superseded:
            continue
        if ev_set is not None and rid not in ev_set:
            continue
        active.append(m)
    return active


def _run_subprocess_for_evidence(
    *,
    run: Run,
    run_id: str,
    record_id: str,
    decl_path: Path,
    tmp_store: Path,
    tmp_cat: Path,
) -> list[dict[str, Any]]:
    raw_argv = _resolve_reexec_argv(run)
    if not raw_argv:
        raise ParityReexecuteError(
            f"Cannot re-execute run {run_id!r}: no executable argv or command recorded"
        )
    cmd_argv = _rewrite_store_args(raw_argv, tmp_store, tmp_cat)
    cwd = _resolve_run_cwd(run, decl_path)

    env = dict(os.environ)
    env["BTH_PARITY_STORE"] = str(tmp_store)
    env["BTH_CATALOG_DIR"] = str(tmp_cat)
    env["BTH_PARITY_REEXECUTE"] = "1"
    env["BTH_PARITY_RECORD_ID"] = record_id
    env["BTH_PARITY_RUN_ID"] = run_id

    src_dir = Path(__file__).resolve().parents[2]
    existing_pp = env.get("PYTHONPATH", "")
    if str(src_dir) not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else str(src_dir)

    try:
        proc = subprocess.run(
            cmd_argv,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except OSError as exc:
        raise ParityReexecuteError(
            f"Failed to launch re-execution for run {run_id!r} ({cmd_argv!r}): {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ParityReexecuteError(f"Re-execution of run {run_id!r} timed out after 300s") from exc

    if proc.returncode != 0:
        raise ParityReexecuteError(
            f"Re-execution of run {run_id!r} exited with code {proc.returncode}: {proc.stderr.strip()}"
        )

    re_store = ParityStore(tmp_store)
    re_manifests = load_cell_evidence_for_record(re_store, record_id)
    if not re_manifests and proc.stdout.strip():
        # Optional stdout JSON fallback if script emits compared_calls directly
        try:
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, Mapping) and "compared_calls" in parsed:
                re_manifests = [dict(parsed)]
        except ValueError:
            pass
    return re_manifests


def run_reexecution(
    *,
    declaration: Mapping[str, Any],
    decl_path: Path,
    replayed_payload: Mapping[str, Any],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    runs_by_id: Mapping[str, Run],
    active_g_codes: Iterable[str],
    gate_stages: Mapping[str, str],
    baseline_sha: str | None,
    decl_sha: str,
    has_registered_declaration: bool,
    knobs_uncovered: int | None,
    knobs_non_excluded: int | None,
    knobs_covered: int | None,
    knobs_excluded: int | None,
    knobs_extension: int | None,
    refused_waivers: Sequence[Mapping[str, Any]],
    force_amended: bool,
    accounted_differences: bool = False,
    unaccounted_cell_ids: Iterable[str] | None = None,
    registered_exploratory_cell_ids: Iterable[str] | None = None,
    chained_base: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Re-run stored cell evidence runs in fresh processes and compare ``compared_calls`` digests."""
    record_id = str(declaration["parity"]["record_id"])
    updated_payload = copy.deepcopy(dict(replayed_payload))
    cells: list[dict[str, Any]] = list(updated_payload.get("cells") or [])

    # Execute each unique active (non-superseded) evidence run once in its own clean temporary ParityStore
    reexec_by_run_id: dict[str, list[dict[str, Any]]] = {}
    active_manifests_by_cell: dict[str, list[Mapping[str, Any]]] = {}
    runs_to_execute: list[str] = []
    for cell in sorted(cells, key=lambda c: str(c.get("cell_id", ""))):
        if cell.get("verdict") in ("waived", "not_covered", "not_run"):
            continue
        cid = str(cell["cell_id"])
        active_ms = _active_cell_manifests(cell, manifests_by_cell.get(cid, ()))
        if active_ms:
            active_manifests_by_cell[cid] = active_ms
            for m in active_ms:
                rid = str(m.get("run_id", ""))
                if rid and rid not in runs_to_execute:
                    runs_to_execute.append(rid)

    tmp_root = Path(tempfile.mkdtemp(prefix="bth_reexec_"))
    try:
        for rid in runs_to_execute:
            run = runs_by_id.get(rid)
            if run is None:
                raise ParityReexecuteError(
                    f"Cannot re-execute run {rid!r}: run record not found in catalog"
                )
            run_tmp = tmp_root / rid
            tmp_store = run_tmp / "store"
            tmp_cat = run_tmp / "catalog"
            tmp_store.mkdir(parents=True, exist_ok=True)
            tmp_cat.mkdir(parents=True, exist_ok=True)
            init_catalog(tmp_cat)
            reexec_by_run_id[rid] = _run_subprocess_for_evidence(
                run=run,
                run_id=rid,
                record_id=record_id,
                decl_path=decl_path,
                tmp_store=tmp_store,
                tmp_cat=tmp_cat,
            )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    all_matched = True
    for cell in cells:
        cid = str(cell["cell_id"])
        if cell.get("verdict") in ("waived", "not_covered", "not_run"):
            continue
        cell_manifests = active_manifests_by_cell.get(cid, [])
        if not cell_manifests:
            continue

        cell_matched = True
        for m in cell_manifests:
            rid = str(m.get("run_id", ""))
            candidates = reexec_by_run_id.get(rid, ())
            re_m = next(
                (
                    rm
                    for rm in candidates
                    if str(rm.get("cell_id", "")) == cid and str(rm.get("run_id", "")) == rid
                ),
                None,
            )
            if re_m is None:
                re_m = next((rm for rm in candidates if str(rm.get("cell_id", "")) == cid), None)
            if re_m is None and len(candidates) == 1 and "cell_id" not in candidates[0]:
                re_m = candidates[0]
            if not _manifest_digests_match(m, re_m):
                cell_matched = False
                break

        if cell_matched:
            cell["evidence_level"] = "reexecuted"
        else:
            all_matched = False
            if cell.get("verdict") != "fail":
                cell["verdict"] = "inconclusive"
            cell["achieved_kinds"] = []
            flags = cell.setdefault("flags", [])
            if isinstance(flags, list) and "side_not_invoked" not in flags:
                flags.append("side_not_invoked")
            cell["evidence_level"] = "self_reported"

    clauses, gates, cell_counts = compute_axes_and_clauses(
        declaration=declaration,
        cells=cells,
        active_g_codes=active_g_codes,
        gate_stages=gate_stages,
        baseline_sha=baseline_sha,
        graded_sha=decl_sha,
        has_registered_declaration=has_registered_declaration,
        knobs_uncovered=knobs_uncovered,
        knobs_non_excluded=knobs_non_excluded,
        knobs_covered=knobs_covered,
        knobs_excluded=knobs_excluded,
        knobs_extension=knobs_extension,
        refused_waivers=refused_waivers,
        force_amended=force_amended,
        accounted_differences=accounted_differences,
        unaccounted_cell_ids=unaccounted_cell_ids,
        registered_exploratory_cell_ids=registered_exploratory_cell_ids,
        chained_base=chained_base,
    )
    dirty_cnt = int(updated_payload.get("cell_counts", {}).get("dirty_runs", 0))
    sup_cnt = updated_payload.get("cell_counts", {}).get("superseded_runs")
    unprobed_cnt = updated_payload.get("cell_counts", {}).get("unprobed_assumptions")
    merged_counts = {**cell_counts, "dirty_runs": dirty_cnt}
    if sup_cnt is not None:
        merged_counts["superseded_runs"] = sup_cnt
    if unprobed_cnt is not None:
        merged_counts["unprobed_assumptions"] = unprobed_cnt

    updated_payload["cells"] = cells
    if "headline_counts" in updated_payload:  # a changed verdict changes what is counted
        weak = updated_payload["headline_counts"].get("relaxed_gates")
        updated_payload["headline_counts"] = {
            **headline_counts(cells),
            **({"relaxed_gates": weak} if weak else {}),
        }
    updated_payload["clauses"] = clauses
    updated_payload["gates"] = gates
    updated_payload["cell_counts"] = merged_counts
    return updated_payload, all_matched


def collect_plan_cell_ids(declaration: Mapping[str, Any]) -> list[str]:
    """Return canonical cell ids in ``[[cell_plan]]`` order."""
    return [
        compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        for pc in declaration.get("cell_plan", ()) or ()
    ]
