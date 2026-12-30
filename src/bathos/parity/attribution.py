"""Isolated ablation evidence storage, arm anti-cheat gates, and counterfactual partition algebra (#4126)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np

from bathos.parity.evidence import CellEvidenceError, validate_cell_evidence, write_cell_evidence
from bathos.parity.grader_checks import evaluate_g17_components, evaluate_g24_witness
from bathos.parity.grader_kinds import DecisionFunctionResolutionError, _arrays_fail_use_rule
from bathos.parity.npy_stdlib import RawArray, decode_npz
from bathos.parity.own_path import judge_own_path
from bathos.parity.schema import compute_cell_id, is_sha256_hex, resolve_authoritative_reference
from bathos.parity.sealed_dump import declared_dump
from bathos.parity.selectors import (
    SelectorEmptyMatchError,
    SelectorSchemaError,
    resolve_cell_selector,
)
from bathos.parity.store import ParityStore, validate_safe_store_segment
from bathos.schema import Run


class AttributionError(ValueError):
    """Raised when ablation evidence or attribution specification is malformed."""


def _safe_ablation_dir(store: ParityStore, record_id: str) -> Path:
    rec_seg = validate_safe_store_segment(record_id, "record_id")
    ab_root = (store.root / "ablations").resolve()
    rec_dir = (ab_root / rec_seg).resolve()
    if ab_root not in rec_dir.parents:
        raise AttributionError(f"record_id escapes ablations directory: {record_id!r}")
    return rec_dir


def safe_ablation_index_path(
    store: ParityStore,
    record_id: str,
    arm_id: str,
    cell_id: str,
    run_id: str,
) -> Path:
    """Return validated ``ablations/<record_id>/<arm_id>/<cell_id>/<run_id>.json`` path."""
    rec_dir = _safe_ablation_dir(store, record_id)
    arm_seg = validate_safe_store_segment(arm_id, "arm_id")
    cell_seg = validate_safe_store_segment(cell_id, "cell_id")
    run_seg = validate_safe_store_segment(run_id, "run_id")
    target = (rec_dir / arm_seg / cell_seg / f"{run_seg}.json").resolve()
    if rec_dir not in target.parents:
        raise AttributionError(
            f"Ablation index path escapes record directory: {record_id!r}/{arm_id!r}/{cell_id!r}/{run_id!r}"
        )
    return target


def write_ablation_evidence(
    *,
    store: ParityStore | Path | str,
    record_id: str,
    arm_id: str,
    cell_id: str,
    run_id: str,
    input_sha256: Mapping[str, Sequence[str]],
    compared_calls: list[dict[str, Any]],
    ours_arrays: Mapping[str, Any] | None = None,
    reference_arrays: Mapping[str, Any] | None = None,
    reference_dump_sha256: str | None = None,
    reference_dump_keys: Mapping[str, str] | None = None,
    adapter: Mapping[str, str] | None = None,
    witnesses: dict[str, Any] | None = None,
    ref_env_blob_sha256: str | None = None,
    input_transforms: list[dict[str, Any]] | None = None,
    evidence_level: str | None = None,
    per_input: Mapping[str, Mapping[str, Any]] | None = None,
    corpus_sha256: str | None = None,
    input_shapes: Mapping[str, int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Write counterfactual arm cell arrays + manifest under ``ablations/`` (isolated from ``evidence/``)."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    target = safe_ablation_index_path(parity_store, record_id, arm_id, cell_id, run_id)
    return write_cell_evidence(
        store=parity_store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays=ours_arrays,
        input_sha256=input_sha256,
        reference_arrays=reference_arrays,
        reference_dump_sha256=reference_dump_sha256,
        reference_dump_keys=reference_dump_keys,
        adapter=adapter,
        compared_calls=compared_calls,
        witnesses=witnesses,
        ref_env_blob_sha256=ref_env_blob_sha256,
        input_transforms=input_transforms,
        evidence_level=evidence_level,
        per_input=per_input,
        corpus_sha256=corpus_sha256,
        input_shapes=input_shapes,
        _index_target_override=target,
    )


def iter_ablation_index_paths(store: ParityStore, record_id: str) -> list[Path]:
    """Return sorted verified index JSON paths under ``ablations/<record_id>/``."""
    rec_dir = _safe_ablation_dir(store, record_id)
    if not rec_dir.is_dir():
        return []
    paths: list[Path] = []
    for json_file in sorted(rec_dir.glob("*/*/*.json")):
        if json_file.name.startswith("."):
            continue
        resolved = json_file.resolve()
        if rec_dir not in resolved.parents:
            raise AttributionError(f"Ablation index file escapes record directory: {json_file}")
        paths.append(json_file)
    return paths


def load_ablation_evidence_for_record(
    store: ParityStore,
    record_id: str,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Load and verify all ``ablations/<record_id>/<arm_id>/<cell_id>/<run_id>.json`` manifests."""
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for json_file in iter_ablation_index_paths(store, safe_rid):
        try:
            idx_obj = json.loads(json_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AttributionError(f"Malformed ablation index JSON {json_file}: {exc}") from exc
        if not isinstance(idx_obj, dict):
            raise AttributionError(f"Ablation index {json_file} must be a JSON object")
        m_sha = idx_obj.get("manifest_sha256")
        if not isinstance(m_sha, str) or not is_sha256_hex(m_sha):
            raise AttributionError(f"Ablation index {json_file} missing valid manifest_sha256")
        try:
            blob_obj = json.loads(store.get_bytes(m_sha).decode("utf-8"))
        except Exception as exc:
            raise AttributionError(
                f"Ablation manifest blob {m_sha} for {json_file} missing or corrupt: {exc}"
            ) from exc
        idx_body = {k: v for k, v in idx_obj.items() if k != "manifest_sha256"}
        if blob_obj != idx_body:
            raise AttributionError(
                f"Ablation index {json_file} does not match content-addressed manifest {m_sha}"
            )
        arm_id = json_file.parent.parent.name
        cell_id = json_file.parent.name
        run_id = json_file.stem
        if idx_obj.get("record_id") != safe_rid:
            raise AttributionError(
                f"Ablation index {json_file} record_id {idx_obj.get('record_id')!r} != {safe_rid!r}"
            )
        if idx_obj.get("cell_id") != cell_id or idx_obj.get("run_id") != run_id:
            raise AttributionError(
                f"Ablation index {json_file} cell_id/run_id mismatch against path ({cell_id!r}, {run_id!r})"
            )
        out[(arm_id, cell_id, run_id)] = idx_obj
    return out


def _parse_meta(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except (ValueError, TypeError):
            return {}
    return {}


def _extract_compared_code_keys(manifest: Mapping[str, Any], side: str) -> set[str]:
    keys: set[str] = set()
    for rec in manifest.get("compared_calls") or ():
        if not isinstance(rec, Mapping) or rec.get("side") != side:
            continue
        ck = rec.get("code_key")
        if isinstance(ck, str) and ck.strip():
            keys.add(ck.strip())
    return keys


def _verify_arm_manifest_anti_cheat(
    *,
    arm_id: str,
    run_id: str,
    cell_id: str,
    manifest: Mapping[str, Any] | None,
    baseline_manifest: Mapping[str, Any] | None,
    run_obj: Run | None,
    store: ParityStore,
    expected_slug_norm: str,
    ref_kind: str,
    declaration: Mapping[str, Any],
    reference: Mapping[str, Any],
) -> list[str]:
    reasons: list[str] = []
    if run_obj is None:
        return [f"arm {arm_id!r} run {run_id!r} missing from catalog"]
    if getattr(run_obj, "status", None) != "completed":
        reasons.append(f"arm {arm_id!r} run {run_id!r} status={getattr(run_obj, 'status', None)!r}")
    if str(getattr(run_obj, "project_slug", "")).strip().lower() != expected_slug_norm:
        reasons.append(f"arm {arm_id!r} run {run_id!r} project_slug mismatch")
    if bool(getattr(run_obj, "git_dirty", False)):
        reasons.append(f"arm {arm_id!r} run {run_id!r} G06 dirty worktree")

    meta = _parse_meta(getattr(run_obj, "metadata", None))
    env_sha = (
        str(getattr(run_obj, "env_blob_sha256", None) or meta.get("env_blob_sha256") or "")
        .strip()
        .lower()
    )
    if not is_sha256_hex(env_sha) or not store.has(env_sha):
        reasons.append(f"arm {arm_id!r} run {run_id!r} G07 missing env_blob_sha256")

    if manifest is None:
        reasons.append(
            f"arm {arm_id!r} missing ablation manifest for cell {cell_id!r} run {run_id!r}"
        )
        return reasons

    # G25 digest + manifest validation
    try:
        ev_errors = validate_cell_evidence(
            manifest, store=store, corpus_sha256=manifest.get("corpus_sha256")
        )
    except CellEvidenceError as exc:
        ev_errors = [str(exc)]
    if ev_errors:
        reasons.append(f"arm {arm_id!r} cell {cell_id!r} G25 failed: {'; '.join(ev_errors)}")

    # G24 own-path check (never delegate fix_all to reference!)
    own_path = judge_own_path(
        manifest,
        declaration=declaration,
        reference=reference,
        dump=declared_dump(store, reference),
        run_commit=str(getattr(run_obj, "git_hash", None) or ""),
    )  # only its status is read, so the values for its lines are not loaded
    g24_ok, g24_flags, _ = evaluate_g24_witness(manifest, ref_kind=ref_kind, own_path=own_path)
    if not g24_ok:
        reasons.append(f"arm {arm_id!r} cell {cell_id!r} G24 failed: {g24_flags}")
    ours_ck = _extract_compared_code_keys(manifest, "ours")
    ref_ck = _extract_compared_code_keys(manifest, "reference")
    if ours_ck and ref_ck and (ours_ck & ref_ck):
        reasons.append(f"arm {arm_id!r} cell {cell_id!r} G24 code_keys equal reference")

    # Baseline input / corpus / reference parity
    if isinstance(baseline_manifest, Mapping):
        if manifest.get("input_sha256") != baseline_manifest.get("input_sha256"):
            reasons.append(f"arm {arm_id!r} cell {cell_id!r} input_sha256 differs from baseline")
        base_corpus = baseline_manifest.get("corpus_sha256")
        if base_corpus is not None and manifest.get("corpus_sha256") != base_corpus:
            reasons.append(f"arm {arm_id!r} cell {cell_id!r} corpus_sha256 differs from baseline")
        base_ref_dump = baseline_manifest.get("reference_dump_sha256")
        if base_ref_dump is not None and manifest.get("reference_dump_sha256") != base_ref_dump:
            reasons.append(
                f"arm {arm_id!r} cell {cell_id!r} reference_dump_sha256 differs from baseline"
            )
        base_wit = baseline_manifest.get("witnesses")
        arm_wit = manifest.get("witnesses")
        if isinstance(base_wit, Mapping) and isinstance(
            base_wit.get("reference_checkout"), Mapping
        ):
            base_commit = base_wit["reference_checkout"].get("commit")
            arm_commit = (
                arm_wit.get("reference_checkout", {}).get("commit")
                if isinstance(arm_wit, Mapping)
                and isinstance(arm_wit.get("reference_checkout"), Mapping)
                else None
            )
            if base_commit and arm_commit != base_commit:
                reasons.append(
                    f"arm {arm_id!r} cell {cell_id!r} reference_checkout commit differs from baseline"
                )
    return reasons


def _decode_npz_arrays(raw: bytes) -> dict[str, Any]:
    decoded = decode_npz(raw)
    return {
        k: (
            np.frombuffer(v.data, dtype=np.dtype(v.dtype).newbyteorder("<")).reshape(v.shape)
            if isinstance(v, RawArray)
            else v
        )
        for k, v in decoded.items()
    }


def _decode_manifest_side(
    store: ParityStore, manifest: Mapping[str, Any], side: str
) -> dict[str, Any]:
    bundle_field = "ours_bundle_sha256" if side == "ours" else "reference_bundle_sha256"
    sha = manifest.get(bundle_field)
    if not isinstance(sha, str) or not is_sha256_hex(sha):
        return {}
    try:
        return _decode_npz_arrays(store.get_bytes(sha))
    except Exception:
        return {}


def _arm_cell_failed(
    *,
    manifest: Mapping[str, Any],
    use_obj: Mapping[str, Any],
    tol_obj: Mapping[str, Any] | None,
    store: ParityStore,
    record_id: str,
    parity_mode: str,
) -> bool:
    ours_arrs = _decode_manifest_side(store, manifest, "ours")
    ref_arrs = _decode_manifest_side(store, manifest, "reference")
    if ours_arrs and ref_arrs:
        try:
            return _arrays_fail_use_rule(
                ours_arrs,
                ref_arrs,
                use=use_obj,
                tol=tol_obj,
                store=store,
                record_id=record_id,
                parity_mode=parity_mode,
                prefer_cas_metrics=True,
            )
        except DecisionFunctionResolutionError:
            return True
    raw_pi = manifest.get("per_input")
    if isinstance(raw_pi, Mapping) and raw_pi:
        for pi_entry in raw_pi.values():
            if not isinstance(pi_entry, Mapping):
                continue
            o_side = pi_entry.get("ours")
            r_side = pi_entry.get("reference")
            if not isinstance(o_side, Mapping) or not isinstance(r_side, Mapping):
                continue
            if o_side.get("status") == "crashed" or r_side.get("status") == "crashed":
                return True
            o_sha = o_side.get("arrays_sha256")
            r_sha = r_side.get("arrays_sha256")
            if (
                isinstance(o_sha, str)
                and isinstance(r_sha, str)
                and is_sha256_hex(o_sha)
                and is_sha256_hex(r_sha)
            ):
                o_dec = _decode_npz_arrays(store.get_bytes(o_sha))
                r_dec = _decode_npz_arrays(store.get_bytes(r_sha))
                try:
                    arm_failed = _arrays_fail_use_rule(
                        o_dec,
                        r_dec,
                        use=use_obj,
                        tol=tol_obj,
                        store=store,
                        record_id=record_id,
                        parity_mode=parity_mode,
                        prefer_cas_metrics=True,
                    )
                except DecisionFunctionResolutionError:
                    return True
                if arm_failed:
                    return True
        return False
    return True


def compute_counterfactual_partition(
    *,
    suite_id: str,
    mode: str,
    causes: Sequence[str],
    scope_cell_ids: Sequence[str],
    baseline_failing_cell_ids: Sequence[str],
    arms: Sequence[Mapping[str, Any]],
    arm_failing_by_id: Mapping[str, set[str]],
) -> dict[str, Any]:
    """Evaluate exact counterfactual partition algebra for ``k == 1``, ``k == 2``, and ``k >= 3`` (§5.3)."""
    cause_list = [str(c) for c in causes]
    all_causes = frozenset(cause_list)
    scope_set = set(str(c) for c in scope_cell_ids)
    f_base_all = set(str(c) for c in baseline_failing_cell_ids)
    f_base = f_base_all & scope_set
    out_of_scope_fails = sorted(f_base_all - scope_set)

    # Map frozen fixed-cause set -> arm dict(s)
    arm_by_fixed: dict[frozenset[str], Mapping[str, Any]] = {}
    for arm in arms:
        aid = str(arm.get("id") or "").strip()
        if aid == "baseline":
            continue
        active = frozenset(str(x) for x in (arm.get("active_causes") or ()))
        fixed = all_causes - active
        arm_by_fixed[fixed] = arm

    clean_arm = arm_by_fixed.get(all_causes)
    f_clean = (
        set(arm_failing_by_id.get(str(clean_arm.get("id", "")), set()))
        if clean_arm
        else set(f_base)
    )

    cell_labels: dict[str, str] = {}
    part_counts: dict[str, int] = {}
    isolated_causes_by_cell: dict[str, list[str]] = {}
    cause_attributed_cells: dict[str, set[str]] = {c: set() for c in cause_list}

    def _record_label(cid: str, label: str, attr_causes: Sequence[str]) -> None:
        cell_labels[cid] = label
        part_counts[label] = part_counts.get(label, 0) + 1
        isolated_causes_by_cell[cid] = sorted(set(attr_causes))
        for ac in attr_causes:
            cause_attributed_cells.setdefault(ac, set()).add(cid)

    for oos_cid in out_of_scope_fails:
        _record_label(oos_cid, "ablation_unexplained", ())

    k = len(cause_list)
    missing_k2_arm = False
    if mode == "single_cause" or k == 1:
        single_c = cause_list[0] if cause_list else ""
        for cid in sorted(f_base):
            if cid in f_clean or clean_arm is None:
                _record_label(cid, "ablation_unexplained", ())
            else:
                _record_label(
                    cid,
                    f"{single_c}_alone" if single_c else "single_cause",
                    [single_c] if single_c else [],
                )
    elif k == 2:
        c_a, c_b = cause_list[0], cause_list[1]
        arm_wo_a = arm_by_fixed.get(frozenset({c_a}))
        arm_wo_b = arm_by_fixed.get(frozenset({c_b}))
        missing_k2_arm = arm_wo_a is None or arm_wo_b is None
        f_wo_a = arm_failing_by_id.get(str(arm_wo_a.get("id", "")), set()) if arm_wo_a else None
        f_wo_b = arm_failing_by_id.get(str(arm_wo_b.get("id", "")), set()) if arm_wo_b else None
        for cid in sorted(f_base):
            if clean_arm is None:
                _record_label(cid, "ablation_unexplained", ())
                continue
            in_clean = cid in f_clean
            if in_clean:
                exposed: list[str] = []
                if f_wo_a is not None and cid not in f_wo_a:
                    exposed.append(c_a)
                if f_wo_b is not None and cid not in f_wo_b:
                    exposed.append(c_b)
                if exposed:
                    _record_label(cid, "masking_conflict_in_fix_all", exposed)
                else:
                    _record_label(cid, "ablation_unexplained", ())
            elif missing_k2_arm:
                assert f_wo_a is None or f_wo_b is None
                _record_label(
                    cid,
                    f"joint_undifferentiated({','.join(sorted((c_a, c_b)))})",
                    [c_a, c_b],
                )
            else:
                assert f_wo_a is not None and f_wo_b is not None
                in_a = cid in f_wo_a
                in_b = cid in f_wo_b
                if not in_a and in_b:
                    _record_label(cid, f"{c_a}_alone", [c_a])
                elif in_a and not in_b:
                    _record_label(cid, f"{c_b}_alone", [c_b])
                elif not in_a and not in_b:
                    _record_label(cid, "either_alone", [c_a, c_b])
                else:
                    _record_label(cid, f"only_jointly({','.join(sorted((c_a, c_b)))})", [c_a, c_b])
    else:
        # k >= 3 exact subset-gated partition algebra (§5.3)
        single_fail_sets: dict[str, set[str]] = {}
        for c_i in cause_list:
            arm_i = arm_by_fixed.get(frozenset({c_i}))
            if arm_i is not None:
                single_fail_sets[c_i] = set(arm_failing_by_id.get(str(arm_i.get("id", "")), set()))

        for cid in sorted(f_base):
            if clean_arm is None:
                _record_label(cid, "ablation_unexplained", ())
                continue
            if cid in f_clean:
                fixed_one = [c_i for c_i, fset in single_fail_sets.items() if cid not in fset]
                if fixed_one:
                    _record_label(cid, "masking_conflict_in_fix_all", fixed_one)
                else:
                    _record_label(cid, "ablation_unexplained", ())
                continue

            if len(single_fail_sets) < k:
                _record_label(
                    cid, f"joint_undifferentiated({','.join(sorted(cause_list))})", cause_list
                )
                continue

            fixed_single = [c_i for c_i in cause_list if cid not in single_fail_sets[c_i]]
            if len(fixed_single) == 1:
                _record_label(cid, f"{fixed_single[0]}_alone", fixed_single)
                continue
            if len(fixed_single) >= 2:
                _record_label(cid, "either_alone", fixed_single)
                continue

            # All single-cause removals failed -> require explicit without_S AND all immediate without_T!
            matched_subset: tuple[str, ...] | None = None
            for r_size in range(2, k):
                for sub in combinations(sorted(cause_list), r_size):
                    sub_fs = frozenset(sub)
                    arm_s = arm_by_fixed.get(sub_fs)
                    if arm_s is None:
                        continue
                    f_s = arm_failing_by_id.get(str(arm_s.get("id", "")), set())
                    if cid in f_s:
                        continue
                    # Check EVERY immediate subset T (|T| == r_size - 1) exists and still fails!
                    sub_ok = True
                    for t_sub in combinations(sub, r_size - 1):
                        t_fs = frozenset(t_sub)
                        arm_t = arm_by_fixed.get(t_fs)
                        if arm_t is None:
                            sub_ok = False
                            break
                        f_t = arm_failing_by_id.get(str(arm_t.get("id", "")), set())
                        if cid not in f_t:
                            sub_ok = False
                            break
                    if sub_ok:
                        matched_subset = tuple(sub)
                        break
                if matched_subset is not None:
                    break

            if matched_subset is not None:
                _record_label(
                    cid, f"only_jointly({','.join(matched_subset)})", list(matched_subset)
                )
            else:
                _record_label(
                    cid, f"joint_undifferentiated({','.join(sorted(cause_list))})", cause_list
                )

    newly_broken_by: dict[str, list[str]] = {}
    for arm in arms:
        aid = str(arm.get("id") or "").strip()
        if not aid or aid == "baseline":
            continue
        f_arm = arm_failing_by_id.get(aid, set()) & scope_set
        newly_broken_by[aid] = sorted(f_arm - f_base)

    ablation_unexplained_count = len(f_base & f_clean) + len(out_of_scope_fails)
    explained_count = len(f_base_all) - ablation_unexplained_count
    return {
        "suite_id": suite_id,
        "mode": mode,
        "causes": cause_list,
        "scope_cell_ids": sorted(scope_set),
        "baseline_failing_cell_ids": sorted(f_base_all),
        "clean_failing_cell_ids": sorted(f_clean & scope_set),
        "explained_count": max(0, explained_count),
        "total_baseline_failing": len(f_base_all),
        "ablation_unexplained_count": ablation_unexplained_count,
        "incomplete_arms": bool(clean_arm is None or missing_k2_arm),
        "cell_labels": cell_labels,
        "part_counts": dict(sorted(part_counts.items())),
        "newly_broken_by": newly_broken_by,
        "isolated_causes_by_cell": isolated_causes_by_cell,
        "cause_attributed_cells": {c: sorted(v) for c, v in sorted(cause_attributed_cells.items())},
    }


def evaluate_attribution_suites(
    *,
    declaration: Mapping[str, Any],
    discrepancy_doc: Mapping[str, Any] | None,
    evaluated_cells: Sequence[Mapping[str, Any]],
    store: ParityStore,
    all_runs_by_id: Mapping[str, Run],
    clock_runs_by_id: Mapping[str, Run],
    baseline_manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    tols_by_id: Mapping[str, Mapping[str, Any]],
    expected_project_slug: str,
    record_id: str,
    parity_mode: str,
) -> dict[str, Any]:
    """Verify and evaluate all ``[[attribution]]`` suites in *discrepancy_doc* (#4126)."""
    if not isinstance(discrepancy_doc, Mapping):
        return {"present": False, "suites": [], "verified": True}
    raw_suites = discrepancy_doc.get("attribution")
    if (
        not isinstance(raw_suites, Sequence)
        or isinstance(raw_suites, (str, bytes))
        or not raw_suites
    ):
        return {"present": False, "suites": [], "verified": True}

    all_plan_cells = [
        dict(pc) for pc in (declaration.get("cell_plan") or ()) if isinstance(pc, Mapping)
    ]
    plan_by_cid: dict[str, Mapping[str, Any]] = {}
    for pc in all_plan_cells:
        cid = compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        plan_by_cid[cid] = pc

    try:
        reference = resolve_authoritative_reference(declaration)
    except Exception:
        reference = {}
    ref_kind = str(reference.get("kind") or "")

    expected_slug_norm = expected_project_slug.strip().lower()
    ablation_manifests = load_ablation_evidence_for_record(store, record_id)

    suite_results: list[dict[str, Any]] = []
    all_errors: list[str] = []
    isolated_causes_by_cell: dict[str, list[str]] = {}
    cause_attributed_cells: dict[str, set[str]] = {}
    ablation_unexplained_total = 0
    baseline_failing_union: set[str] = set()
    explained_union: set[str] = set()
    suite_cell_scopes: dict[str, set[str]] = {}

    for raw_suite in raw_suites:
        if not isinstance(raw_suite, Mapping):
            all_errors.append("[[attribution]] entry must be a table")
            continue
        sid = str(raw_suite.get("id") or "").strip()
        mode = str(raw_suite.get("mode") or "counterfactual").strip()
        causes = [str(c).strip() for c in (raw_suite.get("causes") or ()) if str(c).strip()]
        arms = [dict(a) for a in (raw_suite.get("arms") or ()) if isinstance(a, Mapping)]
        suite_errors: list[str] = []

        if not sid:
            suite_errors.append("[[attribution]] entry missing non-empty 'id'")
        if mode not in ("single_cause", "counterfactual"):
            suite_errors.append(f"[[attribution]] {sid!r} invalid mode {mode!r}")
        if not causes:
            suite_errors.append(f"[[attribution]] {sid!r} requires non-empty causes")

        raw_scope = raw_suite.get("scope")
        scope_cids: list[str] = []
        if raw_scope is None:
            suite_errors.append(f"[[attribution]] {sid!r} requires non-empty scope selector")
        else:
            try:
                scope_cids = resolve_cell_selector(
                    raw_scope, all_plan_cells, allow_domain_scope=False
                )
            except (SelectorSchemaError, SelectorEmptyMatchError) as exc:
                suite_errors.append(f"[[attribution]] {sid!r} invalid scope: {exc}")

        scope_set = set(scope_cids)
        # Baseline failing cells among non-waived cells in scope + attributed outside scope
        base_failing = {
            str(c["cell_id"])
            for c in evaluated_cells
            if c.get("verdict") not in ("waived", "not_covered", "pass")
            and (
                str(c["cell_id"]) in scope_set
                or any(cause in (c.get("discrepancy_ids") or ()) for cause in causes)
                or c.get("reproduces_defect") in set(causes)
            )
        }
        baseline_failing_union.update(base_failing)

        arm_failing_by_id: dict[str, set[str]] = {}
        first_div_by_arm: dict[str, str | None] = {}
        for arm in arms:
            aid = str(arm.get("id") or "").strip()
            if not aid:
                suite_errors.append(f"[[attribution]] {sid!r} has arm missing 'id'")
                continue
            if aid == "baseline":
                arm_failing_by_id[aid] = set(base_failing & set(scope_cids))
                continue

            rid = str(arm.get("run_id") or "").strip()
            if not rid:
                suite_errors.append(f"[[attribution]] {sid!r} arm {aid!r} missing pinned run_id")
                continue

            r_obj = clock_runs_by_id.get(rid) or all_runs_by_id.get(rid)
            arm_fails: set[str] = set()
            for _plan_idx, cid in enumerate(scope_cids):
                manifest = ablation_manifests.get((aid, cid, rid))
                base_list = baseline_manifests_by_cell.get(cid) or ()
                base_m = base_list[0] if base_list else None
                ac_errs = _verify_arm_manifest_anti_cheat(
                    arm_id=aid,
                    run_id=rid,
                    cell_id=cid,
                    manifest=manifest,
                    baseline_manifest=base_m,
                    run_obj=r_obj,
                    store=store,
                    expected_slug_norm=expected_slug_norm,
                    ref_kind=ref_kind,
                    declaration=declaration,
                    reference=reference,
                )
                suite_errors.extend(ac_errs)
                if manifest is None or ac_errs:
                    continue
                pc = plan_by_cid.get(cid, {})
                uid = str(pc.get("use_id") or "")
                use_obj = effective_uses_by_cell_id.get(cid) or uses_by_id.get(uid) or {}
                tol_id = str(pc.get("tolerance_id") or "")
                tol_obj = tols_by_id.get(tol_id) if tol_id else None
                if _arm_cell_failed(
                    manifest=manifest,
                    use_obj=use_obj,
                    tol_obj=tol_obj,
                    store=store,
                    record_id=record_id,
                    parity_mode=parity_mode,
                ):
                    arm_fails.add(cid)
            arm_failing_by_id[aid] = arm_fails
            arm_eval_cells = [
                {
                    **dict(c),
                    "verdict": (
                        "fail"
                        if str(c.get("cell_id", "")) in arm_fails
                        else (
                            "pass" if str(c.get("cell_id", "")) in scope_set else c.get("verdict")
                        )
                    ),
                }
                for c in evaluated_cells
            ]
            _, _, arm_g17_div = evaluate_g17_components(
                declaration=declaration,
                evaluated_cells=arm_eval_cells,
            )
            g17_cid = arm_g17_div.get("component_id")
            if isinstance(g17_cid, str) and g17_cid.strip():
                first_div_by_arm[aid] = g17_cid.strip()
            else:
                first_div_by_arm[aid] = next(
                    (
                        str(plan_by_cid[cid].get("component_id") or "")
                        for cid in scope_cids
                        if cid in arm_fails and plan_by_cid.get(cid, {}).get("component_id")
                    ),
                    None,
                )

        if mode == "counterfactual" and causes:
            all_c_set = frozenset(causes)
            fixed_sets = {
                all_c_set - frozenset(str(x) for x in (arm.get("active_causes") or ()))
                for arm in arms
                if str(arm.get("id") or "").strip() not in ("", "baseline")
            }
            if all_c_set not in fixed_sets:
                suite_errors.append(
                    f"[[attribution]] {sid!r} counterfactual suite missing clean fix_all arm"
                )
            if len(causes) == 2:
                missing_single = [c for c in causes if frozenset({c}) not in fixed_sets]
                if missing_single:
                    suite_errors.append(
                        f"[[attribution]] {sid!r} counterfactual k=2 suite missing single-cause removal arm(s): {missing_single}"
                    )

        if suite_errors:
            all_errors.extend(suite_errors)
            suite_results.append(
                {
                    "suite_id": sid,
                    "mode": mode,
                    "causes": causes,
                    "verified": False,
                    "errors": suite_errors,
                }
            )
            continue

        part = compute_counterfactual_partition(
            suite_id=sid,
            mode=mode,
            causes=causes,
            scope_cell_ids=scope_cids,
            baseline_failing_cell_ids=sorted(base_failing),
            arms=arms,
            arm_failing_by_id=arm_failing_by_id,
        )
        part["verified"] = True
        part["first_diverging_stage_by_arm"] = first_div_by_arm
        suite_results.append(part)
        suite_cell_scopes[sid] = set(scope_cids)

        ablation_unexplained_total += int(part["ablation_unexplained_count"])
        for cid, c_list in part["isolated_causes_by_cell"].items():
            isolated_causes_by_cell.setdefault(cid, [])
            for c_item in c_list:
                if c_item not in isolated_causes_by_cell[cid]:
                    isolated_causes_by_cell[cid].append(c_item)
            if c_list and part["cell_labels"].get(cid) != "ablation_unexplained":
                explained_union.add(cid)
        for cause_k, cid_list in part["cause_attributed_cells"].items():
            cause_attributed_cells.setdefault(cause_k, set()).update(cid_list)

    # Any non-waived failing cell in record not covered by any verified suite counts as unexplained
    all_scoped = set().union(*suite_cell_scopes.values()) if suite_cell_scopes else set()
    record_failing_cids = {
        str(c["cell_id"])
        for c in evaluated_cells
        if c.get("verdict") == "fail" and str(c["cell_id"]) not in all_scoped
    }
    ablation_unexplained_total += len(record_failing_cids)

    return {
        "present": True,
        "verified": len(all_errors) == 0,
        "errors": all_errors,
        "suites": suite_results,
        "isolated_causes_by_cell": isolated_causes_by_cell,
        "cause_attributed_cells": {k: sorted(v) for k, v in cause_attributed_cells.items()},
        "ablation_unexplained_count": ablation_unexplained_total,
        "explained_count": len(explained_union),
        "total_baseline_failing": len(baseline_failing_union | record_failing_cids),
    }
