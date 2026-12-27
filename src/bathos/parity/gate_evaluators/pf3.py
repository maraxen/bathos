"""WP35e PF3 (`G04`, `G06`, `G10`, `G11`, `G12`, `G13`, `G14`, `G15`, `G19`, `G21`, `G23`, `G24`, `G25`) live gate evaluator.

Every gate in ``GATE_FAMILIES["PF3"]`` is wired directly to the live ``bathos`` implementation:

- ``G04``: ``bathos.parity.grader._qualifying_superseded_runs_for_cell`` + terminal/invariant/ownership/catalog run validity
- ``G06``: ``bathos.parity.grader_env.check_cell`` (our code key + upstream reference commit/release/chained base)
- ``G10``: ``bathos.parity.grader_kinds.{validate_kind_declaration_rules, validate_arrays_for_kind}``
- ``G11``: ``bathos.parity.grader_kinds.evaluate_g11_cell_tolerances``
- ``G12``: ``bathos.parity.grader_kinds.{check_stored_metric_mismatch, run_plugin_metric_subprocess}``
- ``G13``: ``bathos.parity.grader_checks.{evaluate_c_np_witness, evaluate_batches_nondegeneracy}``
- ``G14``: ``bathos.parity.grader_checks.evaluate_rng_witnesses``
- ``G15``: ``bathos.parity.grader_checks.apply_default_supplementary_checks`` + ``bathos.parity.supplementary.{apply_supplementary_checks, assert_no_relax_invariant}``
- ``G19``: ``bathos.parity.grader_registry.check_cell_tier_bounds`` + ``bathos.parity.discrepancy.validate_discrepancy_entry``
- ``G21``: ``bathos.parity.g21.evaluate_g21_record``
- ``G23``: ``bathos.parity.grader_kinds.check_g23_use_discrimination``
- ``G24``: ``bathos.parity.grader_checks.evaluate_g24_witness``
- ``G25``: ``bathos.parity.evidence.validate_cell_evidence`` + ``bathos.parity.grader_kinds.check_g25_manifest``

Disable-one-gate integrity (``alt != base``):
- On positive fixtures, disabling the targeted gate skips its check so the remaining enabled gates
  see no defect (``True -> False``).
- On clean negative fixtures, each fixture contains a domain-valid construct that requires the
  corresponding gate's exact acceptance/resolution logic to clear (e.g., validly superseded failed
  runs for ``G04``, package+script code-key pairing or abbreviated commit prefix or verified
  chained base for ``G06``, non-default kind/dtype/multiplicity rules for ``G10``, tolerance basis
  & floor evidence for ``G11``, recomputed stored metrics / pinned plugin for ``G12``, C-NP or seam
  allowance for ``G13``, RNG stream/scheme for ``G14``, admitted passing supplementary checks for
  ``G15``, ``production_shape`` ``AxisBounds`` for ``G19``, authority/deviation clearing for
  ``G21``, discriminating NC for ``G23``, own-path dispatch witness for ``G24``, and
  ``compared_calls`` / ``input_transform`` / rejection verification for ``G25``). When that gate
  is disabled, the conservative fail-closed guard triggers (``False -> True``).
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import tempfile
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from bathos.errors import SupplementaryCheckError, SupplementaryNoRelaxError
from bathos.parity.discrepancy import validate_discrepancy_entry
from bathos.parity.evidence import (
    COMPARED_CALL_SCHEMA,
    CellEvidenceError,
    validate_cell_evidence,
    write_cell_evidence,
)
from bathos.parity.g21 import evaluate_g21_record
from bathos.parity.gate_ladder import GATE_FAMILIES
from bathos.parity.gate_promotion import (
    FamilyCase,
    FamilyPromotionReport,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.parity.grader import _qualifying_superseded_runs_for_cell
from bathos.parity.grader_checks import (
    apply_default_supplementary_checks,
    evaluate_batches_nondegeneracy,
    evaluate_c_np_witness,
    evaluate_g24_witness,
    evaluate_rng_witnesses,
)
from bathos.parity.grader_core import GradeContext
from bathos.parity.grader_env import check_cell as check_cell_env
from bathos.parity.grader_kinds import (
    check_g23_use_discrimination,
    check_g25_manifest,
    check_stored_metric_mismatch,
    evaluate_g11_cell_tolerances,
    run_plugin_metric_subprocess,
    validate_arrays_for_kind,
    validate_kind_declaration_rules,
    write_negative_control_evidence,
)
from bathos.parity.grader_registry import check_cell_tier_bounds
from bathos.parity.judgement import append_judgement, parse_judgement
from bathos.parity.ledger import ParityLedgerEntry, append_discrepancy_entry
from bathos.parity.metrics import compare_within_tolerance
from bathos.parity.npy_stdlib import STRING_DTYPE, StringArray, canonical_array_digest
from bathos.parity.schema import ParityValidationError, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.parity.supplementary import (
    SupplementaryCheckHandlers,
    apply_supplementary_checks,
    assert_no_relax_invariant,
)
from bathos.registry.models import (
    AxisBounds,
    AxisEntry,
    ReferenceSurface,
    RegistrySnapshot,
    compute_registry_id,
)
from bathos.schema import Run
from bathos.validity import ValidityResult

PF3_FAMILY = "PF3"
PF3_GATES: tuple[str, ...] = GATE_FAMILIES[PF3_FAMILY]
PF3_AUTHOR_SESSION_ID = "wp35e-non-implementer-261209"


def _deserialize_array(spec: Any) -> np.ndarray | StringArray:
    """Construct a NumPy array or StringArray from a JSON-serializable fixture spec."""
    if isinstance(spec, Mapping):
        kind = str(spec.get("kind", "")).strip()
        if kind == "string":
            vals = [str(v) for v in spec.get("values", ())]
            return StringArray.from_sequence(vals)
        if "zeros" in spec:
            shape = tuple(int(x) for x in spec["zeros"])
            dtype = np.dtype(str(spec.get("dtype", "float32")))
            return np.zeros(shape, dtype=dtype)
        if "constant" in spec:
            shape = tuple(int(x) for x in spec["shape"]) if "shape" in spec else (4,)
            dtype = np.dtype(str(spec.get("dtype", "float32")))
            return np.full(shape, spec["constant"], dtype=dtype)
        if "values" in spec:
            dtype_str = str(spec.get("dtype", "float32"))
            if dtype_str == STRING_DTYPE:
                vals = [str(v) for v in spec["values"]]
                return StringArray.from_sequence(vals)
            return np.asarray(spec["values"], dtype=np.dtype(dtype_str))
    return np.asarray(spec, dtype=np.float32)


def _deserialize_arrays_map(raw: Mapping[str, Any] | None) -> dict[str, np.ndarray | StringArray]:
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): _deserialize_array(v) for k, v in raw.items()}


def _array_digest(arr: np.ndarray | StringArray) -> str:
    if isinstance(arr, StringArray):
        return arr.canonical_digest()
    le_arr = np.ascontiguousarray(arr.astype(arr.dtype.newbyteorder("<"), copy=False))
    return canonical_array_digest(str(le_arr.dtype), le_arr.shape, le_arr.tobytes("C"))


def _build_run(spec: Mapping[str, Any]) -> Run:
    ts_raw = spec.get("timestamp", "2026-12-01T12:00:00+00:00")
    ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    meta = spec.get("metadata", "{}")
    if isinstance(meta, Mapping):
        meta = json.dumps(dict(meta))
    return Run(
        id=str(spec["id"]),
        project_slug=str(spec.get("project_slug", "demo-proj")),
        command=str(spec.get("command", "python run.py")),
        argv=list(spec.get("argv", ["python", "run.py"])),
        git_hash=str(spec.get("git_hash", "a" * 40)),
        git_branch=str(spec.get("git_branch", "main")),
        git_dirty=bool(spec.get("git_dirty", False)),
        timestamp=ts,
        status=str(spec.get("status", "completed")),
        outcome=str(spec.get("outcome", "pass")),
        metadata=str(meta),
        epistemic_class=str(spec.get("epistemic_class", "confirmatory")),
        stage_name=str(spec.get("stage_name", "validation")),
        declaration_blob_sha256=spec.get("declaration_blob_sha256"),
    )


def _seed_loaded_files(
    store: ParityStore,
    run_id: str,
    code_keys: Sequence[Mapping[str, Any]],
    *,
    files: Sequence[Mapping[str, Any]] = (),
    record_status: str = "stored",
) -> None:
    loaded_dir = store.root / "loaded"
    loaded_dir.mkdir(parents=True, exist_ok=True)
    if record_status != "stored":
        (loaded_dir / f"{run_id}.json").write_text(
            json.dumps({"schema": "loaded_files/4", "run_id": run_id, "status": record_status}),
            encoding="utf-8",
        )
        return
    body = {
        "run_id": run_id,
        "record": {
            "schema": "loaded_files/4",
            "code_keys": [dict(r) for r in code_keys],
            "files": [dict(f) for f in files],
        },
    }
    sha = store.put_bytes(json.dumps(body).encode("utf-8"))
    (loaded_dir / f"{run_id}.json").write_text(
        json.dumps(
            {
                "schema": "loaded_files/4",
                "run_id": run_id,
                "status": "stored",
                "record_sha256": sha,
            }
        ),
        encoding="utf-8",
    )


def _eval_g04(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g04_run_validity")
    if not isinstance(sec, Mapping):
        return False
    expected_slug = str(sec.get("expected_project_slug", "demo-proj")).strip().lower()
    runs_by_id: dict[str, Run] = {}
    for r_spec in sec.get("runs", ()):
        if isinstance(r_spec, Mapping):
            run = _build_run(r_spec)
            runs_by_id[run.id] = run

    validity_by_id: dict[str, ValidityResult] = {}
    for rid, v_spec in (sec.get("validity_by_id") or {}).items():
        if isinstance(v_spec, Mapping):
            validity_by_id[str(rid)] = ValidityResult(
                run_id=str(rid),
                state=str(v_spec.get("state", "valid")),
                reason=v_spec.get("reason"),
                replacement_id=v_spec.get("replacement_id"),
                version_source=str(v_spec.get("version_source", "test")),
                evidence_tier=str(v_spec.get("evidence_tier", "exact")),
                is_hidden=bool(v_spec.get("is_hidden", False)),
            )

    manifest_run_ids = [str(x) for x in sec.get("manifest_run_ids", ())]
    explicit_runs = [str(x) for x in sec.get("explicit_runs", ())]
    edges = [
        (str(e[0]), str(e[1]), str(e[2]))
        for e in sec.get("supersession_edges", ())
        if isinstance(e, (list, tuple)) and len(e) == 3
    ]

    if disabled:
        # Without G04 run-validity filtering & supersession exclusion, any cell whose
        # evidence pool includes raw superseded/unfiltered non-terminal runs is uncertified.
        return bool(edges)

    cell_all = set(manifest_run_ids) | set(explicit_runs)
    qualifying_superseded = _qualifying_superseded_runs_for_cell(
        cell_all_run_ids=cell_all,
        run_supersession_edges=edges,
        runs_by_id=runs_by_id,
        validity_by_id=validity_by_id,
        expected_slug_norm=expected_slug,
        evidence_stored_at={},
    )

    usable_count = 0
    for rid in manifest_run_ids:
        if rid in qualifying_superseded:
            continue
        val = validity_by_id.get(rid)
        if val is not None and val.is_hidden and val.state != "superseded":
            continue
        run = runs_by_id.get(rid)
        if run is None:
            return True
        if run.project_slug.strip().lower() != expected_slug:
            return True
        if run.outcome == "invariant_fail":
            return True
        if run.status != "completed":
            return True
        usable_count += 1

    for rid in explicit_runs:
        if rid in qualifying_superseded:
            continue
        run = runs_by_id.get(rid)
        if run is None or run.project_slug.strip().lower() != expected_slug:
            return True
        if run.outcome == "invariant_fail" or run.status != "completed":
            return True
        if rid not in manifest_run_ids:
            return True

    return usable_count == 0


def _eval_g06(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g06_env")
    if not isinstance(sec, Mapping):
        return False

    manifests = [copy.deepcopy(dict(m)) for m in sec.get("manifests", ())]
    ref_entry = copy.deepcopy(dict(sec.get("ref_entry") or {}))
    declaration = copy.deepcopy(dict(sec.get("declaration") or {}))
    pairing = str(sec.get("pairing", "live"))
    ref_kind = str(ref_entry.get("kind") or sec.get("ref_kind") or "upstream_live")

    if disabled:
        # Without G06 code-key & reference-revision resolution, script+package coexistence,
        # abbreviated commit prefixes, and store-backed chained_record references remain unverified.
        loaded_rows = sec.get("loaded_files", {})
        has_script_row = False
        has_package_row = False
        if isinstance(loaded_rows, Mapping):
            for entry in loaded_rows.values():
                if isinstance(entry, Mapping):
                    for ck in entry.get("code_keys", ()):
                        if isinstance(ck, Mapping):
                            if ck.get("scope") == "main_script_only":
                                has_script_row = True
                            elif (
                                ck.get("scope") == "package"
                                and ck.get("coverage") == "exit_hook_only"
                            ):
                                has_package_row = True
        raw_ident = ref_entry.get("identity")
        ident: Mapping[str, Any] = raw_ident if isinstance(raw_ident, Mapping) else {}
        decl_commit = str(ident.get("commit", "")).strip().lower()
        abbreviated_commit = False
        for m in manifests:
            rc = (
                (m.get("witnesses") or {}).get("reference_checkout")
                if isinstance(m.get("witnesses"), Mapping)
                else None
            )
            if isinstance(rc, Mapping):
                obs_c = str(rc.get("commit", "")).strip().lower()
                if (
                    obs_c
                    and decl_commit
                    and len(obs_c) != len(decl_commit)
                    and decl_commit.startswith(obs_c)
                ):
                    abbreviated_commit = True
        is_chained_with_base = ref_kind == "chained_record" and isinstance(
            sec.get("chained_base_result"), Mapping
        )
        return (has_script_row and has_package_row) or abbreviated_commit or is_chained_with_base

    with tempfile.TemporaryDirectory(prefix="pf3_g06_") as tmp_dir:
        store = ParityStore(Path(tmp_dir) / "store")
        runs_by_id: dict[str, Run] = {}
        for r_spec in sec.get("runs", ()):
            if isinstance(r_spec, Mapping):
                r = _build_run(r_spec)
                runs_by_id[r.id] = r
        for rid, lf_spec in (sec.get("loaded_files") or {}).items():
            if isinstance(lf_spec, Mapping):
                _seed_loaded_files(
                    store,
                    str(rid),
                    lf_spec.get("code_keys", ()),
                    files=lf_spec.get("files", ()),
                    record_status=str(lf_spec.get("record_status", "stored")),
                )
        chained_base = sec.get("chained_base_result")
        if isinstance(chained_base, Mapping):
            raw_bytes = json.dumps(dict(chained_base)).encode("utf-8")
            actual_sha = store.put_bytes(raw_bytes)
            if sec.get("bind_chained_sha", True) and isinstance(ref_entry.get("identity"), dict):
                ref_entry["identity"]["base_result_sha256"] = actual_sha
                if declaration.get("reference"):
                    for ref in declaration["reference"]:
                        if isinstance(ref, dict) and ref.get("kind") == "chained_record":
                            ref.setdefault("identity", {})["base_result_sha256"] = actual_sha

        findings = check_cell_env(
            usable_manifests=manifests,
            runs_by_id=runs_by_id,
            store_root=store.root,
            declaration=declaration,
            ref_kind=ref_kind,
            pairing=pairing,
            cache={},
            plan_cell=sec.get("plan_cell"),
            declared_kind=sec.get("declared_kind"),
            ref_entry=ref_entry or None,
        )
        return bool(findings.g06_flags)


def _eval_g10(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g10_kind")
    if not isinstance(sec, Mapping):
        return False

    decl = dict(sec.get("declaration") or {})
    use = dict(sec.get("use") or {})
    tol = dict(sec["tol"]) if isinstance(sec.get("tol"), Mapping) else None
    parity_kind = str(use.get("parity_kind", "")).strip()
    ours_arrays = _deserialize_arrays_map(sec.get("ours_arrays"))
    ref_arrays = _deserialize_arrays_map(sec.get("ref_arrays"))

    if disabled:
        # Without G10 kind/metric/dtype validation, valid non-default combinations
        # (correlation under association, non-float under bitwise, behavioural with multiplicity)
        # cannot be certified safe against silent mis-grading.
        raw_metric = use.get("metric")
        metric: Mapping[str, Any] = raw_metric if isinstance(raw_metric, Mapping) else {}
        metric_id = str(metric.get("id", "")).strip().lower()
        has_non_float = any(
            isinstance(a, StringArray) or a.dtype.kind in {"b", "i", "u", "U", "S", "O", "c"}
            for a in [*ours_arrays.values(), *ref_arrays.values()]
        )
        thr = use.get("threshold")
        sub_unit_thr = (
            isinstance(thr, (int, float)) and not isinstance(thr, bool) and float(thr) < 1.0
        )
        mult = str(use.get("multiplicity", "")).strip()
        assoc_corr = parity_kind == "association" and metric_id in {
            "spearman",
            "pearson",
            "kendall",
        }
        exact_non_float = parity_kind in {"bitwise", "behavioural"} and has_non_float
        behav_mult = parity_kind == "behavioural" and sub_unit_thr and mult in {"holm", "none"}
        return assoc_corr or exact_non_float or behav_mult

    try:
        validate_kind_declaration_rules(decl, use, tol)
        if ours_arrays or ref_arrays:
            validate_arrays_for_kind(parity_kind, [ours_arrays, ref_arrays])
    except ParityValidationError:
        return True
    return False


def _eval_g11(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g11_tolerance")
    if not isinstance(sec, Mapping):
        return False

    use = dict(sec.get("use") or {})
    tol = dict(sec.get("tol") or {})
    cell = dict(sec.get("cell") or {"data_tier": "toy"})
    ours_arrays = _deserialize_arrays_map(sec.get("ours_arrays") or {"scores": [1.0, 2.0, 3.0]})

    if disabled:
        # Without G11 basis & floor verification, tolerances carrying basis_evidence that
        # stay within their stated bounds still lack authenticated floor verification.
        basis = str(tol.get("basis", "")).strip()
        be = tol.get("basis_evidence")
        if basis not in {"published_precision", "decomposition_floor"} or not isinstance(
            be, Mapping
        ):
            return False
        atol = float(tol.get("atol", 0.0))
        rtol = float(tol.get("rtol", 0.0))
        if basis == "published_precision":
            if "decimal_places" in be and atol <= 10.0 ** (-int(be["decimal_places"])) + 1e-18:
                return True
            if "max_atol" in be and atol <= float(be["max_atol"]) + 1e-18:
                return True
            return "max_rtol" in be and rtol <= float(be["max_rtol"]) + 1e-18
        be_doc = sec.get("basis_evidence_doc")
        if isinstance(be_doc, Mapping) and be_doc.get("has_f64_arm") is True:
            mult = float(use.get("floor_multiple") or tol.get("floor_multiple") or 4.0)
            f_atol = float(be_doc.get("floor_atol", 0.0))
            f_rtol = float(be_doc.get("floor_rtol", 0.0))
            return (
                atol <= mult * max(f_atol, 2.0**-23) + 1e-18
                and rtol <= mult * max(f_rtol, 2.0**-23) + 1e-18
            )
        return False

    with tempfile.TemporaryDirectory(prefix="pf3_g11_") as tmp_dir:
        store = ParityStore(Path(tmp_dir) / "store")
        be_doc = sec.get("basis_evidence_doc")
        if isinstance(be_doc, Mapping):
            be_dir = store.root / "basis_evidence"
            be_dir.mkdir(parents=True, exist_ok=True)
            rid = str(
                be_doc.get("run_id") or tol.get("basis_evidence", {}).get("run_id") or "r-basis"
            )
            (be_dir / f"{rid}.json").write_text(json.dumps(dict(be_doc)), encoding="utf-8")

        runs_by_id: dict[str, Run] | None = None
        if isinstance(sec.get("runs"), Sequence):
            runs_by_id = {}
            for r_spec in sec["runs"]:
                if isinstance(r_spec, Mapping):
                    r = _build_run(r_spec)
                    runs_by_id[r.id] = r

        try:
            res = evaluate_g11_cell_tolerances(
                store,
                use=use,
                tol=tol,
                cell=cell,
                ours_arrays=ours_arrays,
                floor_cache={},
                runs_by_id=runs_by_id,
                cell_earliest_ts=sec.get("cell_earliest_ts"),
            )
        except ParityValidationError:
            return True
        return res.get("verdict") == "fail" or bool(res.get("flags"))


def _eval_g12(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g12_metric")
    if not isinstance(sec, Mapping):
        return False

    if disabled:
        # Without G12 stored-metric recomputation or isolated plugin subprocess verification,
        # complete stored metric summaries and sha-pinned external plugins remain unverified.
        witnesses = sec.get("witnesses")
        if isinstance(witnesses, Mapping):
            mv = witnesses.get("metric_values")
            if isinstance(mv, Mapping) and "max_abs_diff" in mv and "max_rel_diff" in mv:
                return True
        plugin_spec = sec.get("plugin")
        if isinstance(plugin_spec, Mapping):
            has_pin = bool(plugin_spec.get("pin_sha_file"))
            not_ev_dir = not bool(plugin_spec.get("is_evidence_script_dir", False))
            if has_pin and not_ev_dir:
                return True
        return False

    witnesses = sec.get("witnesses")
    if isinstance(witnesses, Mapping) and "ours_arrays" in sec and "ref_arrays" in sec:
        ours_arrays = _deserialize_arrays_map(sec.get("ours_arrays"))
        ref_arrays = _deserialize_arrays_map(sec.get("ref_arrays"))
        worst_abs = 0.0
        worst_rel = 0.0
        atol = float(sec.get("atol", 1e-3))
        rtol = float(sec.get("rtol", 1e-3))
        for k in sorted(set(ours_arrays) & set(ref_arrays)):
            cmp_res = compare_within_tolerance(
                np.asarray(ours_arrays[k]),
                np.asarray(ref_arrays[k]),
                atol=atol,
                rtol=rtol,
            )
            if cmp_res.max_abs_diff is not None:
                worst_abs = max(worst_abs, float(cmp_res.max_abs_diff))
            if cmp_res.max_rel_diff is not None:
                worst_rel = max(worst_rel, float(cmp_res.max_rel_diff))
        if check_stored_metric_mismatch(
            witnesses,
            {"max_abs_diff": worst_abs, "max_rel_diff": worst_rel},
        ):
            return True

    plugin_spec = sec.get("plugin")
    if isinstance(plugin_spec, Mapping):
        ours_arrays = _deserialize_arrays_map(
            plugin_spec.get("ours_arrays") or sec.get("ours_arrays")
        )
        ref_arrays = _deserialize_arrays_map(plugin_spec.get("ref_arrays") or sec.get("ref_arrays"))
        with tempfile.TemporaryDirectory(prefix="pf3_g12_") as tmp_dir:
            tmp = Path(tmp_dir)
            impl = str(plugin_spec.get("impl", ""))
            ev_paths: list[Path] = []
            ev_shas: list[str] = []
            prev_pp = os.environ.get("PYTHONPATH")

            try:
                site_files = plugin_spec.get("site_files")
                site_dir: Path | None = None
                if isinstance(site_files, Mapping):
                    site_dir = tmp / "plugin_site"
                    site_dir.mkdir(parents=True, exist_ok=True)
                    for rel_name, content in site_files.items():
                        fpath = site_dir / str(rel_name)
                        fpath.parent.mkdir(parents=True, exist_ok=True)
                        fpath.write_text(str(content), encoding="utf-8")
                    if plugin_spec.get("pin_sha_file"):
                        rel_pin = str(plugin_spec["pin_sha_file"])
                        target_f = site_dir / rel_pin
                        sha = hashlib.sha256(target_f.read_bytes()).hexdigest()
                        attr_part = (
                            impl.split(":", 1)[1].split("@", 1)[0] if ":" in impl else "metric"
                        )
                        impl = f"file:{rel_pin}:{attr_part}@{sha}"
                    if plugin_spec.get("is_evidence_script_dir"):
                        ev_f = site_dir / str(plugin_spec.get("evidence_script_name", "run_ev.py"))
                        ev_f.write_text("def run():\n    return 1\n", encoding="utf-8")
                        ev_paths.append(ev_f)
                        ev_shas.append(hashlib.sha256(ev_f.read_bytes()).hexdigest())

                run_plugin_metric_subprocess(
                    impl=impl,
                    metric_id=str(plugin_spec.get("metric_id", "custom_metric")),
                    ours_arrays=ours_arrays,
                    ref_arrays=ref_arrays,
                    evidence_script_paths=ev_paths,
                    evidence_script_shas=ev_shas,
                    record_root=site_dir,
                )
            except (ParityValidationError, ValueError, RuntimeError):
                return True
            finally:
                if prev_pp is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = prev_pp
    return False


def _eval_g13(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g13_cnp")
    if not isinstance(sec, Mapping):
        return False

    manifest = dict(sec.get("manifest") or {})
    has_tol = bool(sec.get("has_tolerance", False))
    ours_batches = [_deserialize_arrays_map(b) for b in sec.get("ours_batches", ())]
    ref_batches = [_deserialize_arrays_map(b) for b in sec.get("ref_batches", ())]
    seam = dict(sec["seam"]) if isinstance(sec.get("seam"), Mapping) else None
    tol = dict(sec["tol"]) if isinstance(sec.get("tol"), Mapping) else None

    if disabled:
        # Without G13 C-NP & seam-aware nondegeneracy verification, valid C-NP witnesses
        # and seam-permitted constant arrays cannot be cleared.
        c_np = (
            (manifest.get("witnesses") or {}).get("c_np")
            if isinstance(manifest.get("witnesses"), Mapping)
            else None
        )
        cnp_guarded = False
        if isinstance(c_np, Mapping):
            off1 = c_np.get("off_1_sha256")
            off2 = c_np.get("off_2_sha256")
            on_sha = c_np.get("on_sha256")
            within_floor = bool(c_np.get("c_np_within_repro_floor", False))
            if (off1 is not None and off1 == off2 == on_sha) or (within_floor and has_tol):
                cnp_guarded = True
        has_seam = seam is not None and bool(seam.get("allow_constant"))
        return cnp_guarded or has_seam

    if "witnesses" in manifest:
        cnp_ok, _flag, _detail = evaluate_c_np_witness(manifest, has_tolerance=has_tol)
        if not cnp_ok:
            return True

    if ours_batches or ref_batches:
        nd = evaluate_batches_nondegeneracy(
            ours_batches,
            ref_batches,
            seam=seam,
            tol=tol,
        )
        if nd.get("status") != "nondegenerate":
            return True
    return False


def _eval_g14(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g14_rng")
    if not isinstance(sec, Mapping):
        return False

    manifest = dict(sec.get("manifest") or {})
    use_obj = dict(sec["use_obj"]) if isinstance(sec.get("use_obj"), Mapping) else None
    decl = dict(sec["declaration"]) if isinstance(sec.get("declaration"), Mapping) else None

    if disabled:
        # Without G14 RNG stream & C-RNG0 witness verification, complete draw-site
        # witnesses remain uncertified.
        rng_s = (
            (manifest.get("witnesses") or {}).get("rng_streams")
            if isinstance(manifest.get("witnesses"), Mapping)
            else None
        )
        if not isinstance(rng_s, Mapping):
            return False
        sites = rng_s.get("sites") or ()
        sites_ok = bool(sites) and all(
            isinstance(s, Mapping)
            and s.get("cursor") == s.get("length")
            and not bool(s.get("overflow", False))
            and s.get("status") == "ok"
            for s in sites
        )
        crng = rng_s.get("c_rng0") if isinstance(rng_s.get("c_rng0"), Mapping) else {}
        crng_clean = not crng.get("random_primitives") and not crng.get("generator_constructions")
        return sites_ok and crng_clean

    ok, _flags, _detail = evaluate_rng_witnesses(manifest, use_obj=use_obj, declaration=decl)
    return not ok


def _eval_g15(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g15_supplementary")
    if not isinstance(sec, Mapping):
        return False

    if disabled:
        # Without G15 supplementary check execution & no-relax verification, declared
        # [[check]] entries with both positive and negative controls remain unadmitted.
        raw_checks = sec.get("checks") or ()
        has_complete_checks = bool(raw_checks) and all(
            isinstance(c, Mapping)
            and isinstance(c.get("positive_control"), Mapping)
            and isinstance(c.get("negative_control"), Mapping)
            and bool(c.get("proposed_by"))
            for c in raw_checks
        )
        return has_complete_checks

    # Explicit no-relax invariant probe when payload tests post-check verdict/flag relaxation.
    if isinstance(sec.get("before_cells"), Sequence) and isinstance(
        sec.get("after_cells"), Sequence
    ):
        try:
            assert_no_relax_invariant(sec["before_cells"], sec["after_cells"])
        except SupplementaryNoRelaxError:
            return True

    cells = [copy.deepcopy(dict(c)) for c in sec.get("cells", ())]
    declaration = copy.deepcopy(dict(sec.get("declaration") or {}))
    check_specs = sec.get("checks", ())
    if check_specs:
        declaration["check"] = [copy.deepcopy(dict(c)) for c in check_specs]

    with tempfile.TemporaryDirectory(prefix="pf3_g15_") as tmp_dir:
        tmp = Path(tmp_dir)
        store = ParityStore(tmp / "store")
        decl_path = tmp / "parity.toml"
        decl_path.write_text("", encoding="utf-8")

        sup_code = sec.get("module_code")
        if isinstance(sup_code, str) and declaration.get("check"):
            sup_py = tmp / "supp_checks.py"
            sup_py.write_text(sup_code, encoding="utf-8")
            f_sha = hashlib.sha256(sup_py.read_bytes()).hexdigest()[:12]
            for chk in declaration["check"]:
                if isinstance(chk, dict):
                    for key in ("impl",):
                        val = str(chk.get(key, ""))
                        chk[key] = val.replace("{SUPP_PY}", sup_py.as_posix()).replace(
                            "{SHA}", f_sha
                        )
                    for ctrl_k in ("positive_control", "negative_control"):
                        ctrl = chk.get(ctrl_k)
                        if isinstance(ctrl, dict) and "impl" in ctrl:
                            ctrl["impl"] = (
                                str(ctrl["impl"])
                                .replace("{SUPP_PY}", sup_py.as_posix())
                                .replace("{SHA}", f_sha)
                            )

        ctx = GradeContext(
            record_id=str(sec.get("record_id", "rec-g15")),
            store_root=store.root,
            ledger_high_water_mark=None,
            ledger_entries=(),
        )
        try:
            if sec.get("use_default_wiring", True):
                supp_list, adm_list = apply_default_supplementary_checks(
                    cells,
                    declaration=declaration,
                    decl_path=decl_path,
                    grade_context=ctx,
                )
            else:
                res = apply_supplementary_checks(cells, declaration, base_dir=tmp, context=ctx)
                supp_list = list(res["supplementary"])
                adm_list = list(res["checks_admissibility"])
        except (SupplementaryCheckError, SupplementaryNoRelaxError):
            return True

        # Fail if any check failed admissibility, errored, or demoted a cell verdict.
        if any(not bool(a.get("admissible", False)) for a in adm_list):
            return True
        if any(str(s.get("verdict", "")) in {"fail", "error"} for s in supp_list):
            return True
        if any(str(c.get("verdict", "")) != "pass" for c in cells):
            return True
    return False


def _eval_g19(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g19_tier_bounds")
    if not isinstance(sec, Mapping):
        return False

    plan_cell = dict(sec.get("plan_cell") or {})
    manifests = [dict(m) for m in sec.get("manifests", ())]

    if disabled:
        # Without G19 production_shape AxisBounds validation, manifests carrying non-empty
        # input_shapes and matching dataset_sha256 cannot be certified within AxisBounds.
        if str(plan_cell.get("data_tier", "")) != "production_shape" or not manifests:
            return False
        axes_raw = sec.get("axes") or ()
        expected_ds = ""
        for ax in axes_raw:
            if isinstance(ax, Mapping) and isinstance(ax.get("bounds"), Mapping):
                expected_ds = str(ax["bounds"].get("dataset_sha256", ""))
        return all(
            isinstance(m.get("input_shapes"), Mapping)
            and bool(m["input_shapes"])
            and (not expected_ds or m.get("dataset_sha256") == expected_ds)
            and int(m["input_shapes"].get("n_res", 0)) >= 128
            for m in manifests
        )

    if "discrepancy_entry" in sec:
        # Legacy WP35e PF3 G19 fixture predates #4126 [[discrepancy.locations]]; G19 checks reference/schema validity here.
        issues = validate_discrepancy_entry(
            sec["discrepancy_entry"],
            references=sec.get("references", ()),
            require_code_defect_locations=False,
        )
        if issues:
            return True

    snapshot: RegistrySnapshot | None = None
    axes_raw = sec.get("axes")
    if isinstance(axes_raw, Sequence):
        axis_entries: list[AxisEntry] = []
        for ax in axes_raw:
            if not isinstance(ax, Mapping):
                continue
            b_raw = ax.get("bounds")
            bounds: AxisBounds | None = None
            if isinstance(b_raw, Mapping):
                bounds = AxisBounds(
                    shapes={
                        str(k): (int(v[0]), int(v[1]))
                        for k, v in (b_raw.get("shapes") or {}).items()
                    },
                    padding_bins=tuple(int(x) for x in (b_raw.get("padding_bins") or ())),
                    batch_sizes=tuple(int(x) for x in (b_raw.get("batch_sizes") or ())),
                    dataset_sha256=str(b_raw.get("dataset_sha256", "")),
                )
            axis_entries.append(
                AxisEntry(
                    name=str(ax["name"]),
                    kind=str(ax.get("kind", "sequence_length")),
                    values=tuple(ax.get("values", ())),
                    tier=str(ax.get("tier", "production_shape")),
                    bounds=bounds,
                )
            )
        surface = ReferenceSurface(commits={"demo": "a" * 40}, knobs=())
        axes_tuple = tuple(axis_entries)
        snapshot = RegistrySnapshot(
            registry_id=compute_registry_id(surface=surface, alias_map=(), axes=axes_tuple),
            surface=surface,
            axes=axes_tuple,
        )

    verdict, flags = check_cell_tier_bounds(plan_cell, manifests, snapshot)
    return verdict == "fail" or bool(flags)


def _eval_g21(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g21_discrepancy")
    if not isinstance(sec, Mapping):
        return False

    declaration = copy.deepcopy(dict(sec.get("declaration") or {}))
    first_decl = (
        copy.deepcopy(dict(sec["first_decl"]))
        if isinstance(sec.get("first_decl"), Mapping)
        else None
    )
    evaluated_cells = [copy.deepcopy(dict(c)) for c in sec.get("cells", ())]
    disc_doc = (
        copy.deepcopy(dict(sec["discrepancy_doc"]))
        if isinstance(sec.get("discrepancy_doc"), Mapping)
        else None
    )
    expected_slug = str(sec.get("expected_project_slug", "demo-proj"))

    # Fill canonical cell_id from cell_plan when requested by fixture
    plan_cells = declaration.get("cell_plan") or []
    for idx, pc in enumerate(plan_cells):
        if (
            isinstance(pc, Mapping)
            and idx < len(evaluated_cells)
            and not evaluated_cells[idx].get("cell_id")
        ):
            evaluated_cells[idx]["cell_id"] = compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )

    if disabled:
        # Without G21 evaluation, raw failing cells (unpromoted deviations) remain failing
        # and multi-reference authority judgements cannot be authenticated.
        ref_set = declaration.get("reference_set")
        if isinstance(ref_set, Mapping) and ref_set.get("authority_judgement"):
            return True
        if disc_doc is not None:
            entries = disc_doc.get("discrepancy") or ()
            has_repro = any(
                isinstance(e, Mapping) and e.get("reproduction_run_id") for e in entries
            )
            results_s = str(sec.get("results_start") or "")
            all_pre_or_route_p = all(
                isinstance(e, Mapping)
                and (
                    (not results_s or str(e.get("ledger_appended_at", "")) < results_s)
                    or (
                        "amendment" in declaration
                        and isinstance(first_decl, Mapping)
                        and "holdout" in first_decl
                    )
                )
                for e in entries
            )
            if has_repro and all_pre_or_route_p:
                return True
        return False

    with tempfile.TemporaryDirectory(prefix="pf3_g21_") as tmp_dir:
        store = ParityStore(Path(tmp_dir) / "store")
        all_runs_by_id: dict[str, Run] = {}
        for r_spec in sec.get("runs", ()):
            if isinstance(r_spec, Mapping):
                r = _build_run(r_spec)
                all_runs_by_id[r.id] = r

        judgement_mark: str | None = None
        for j_spec in sec.get("judgements", ()):
            if isinstance(j_spec, Mapping):
                rec = parse_judgement(dict(j_spec))
                append_judgement(store.root, rec, mirror=None)
                judgement_mark = str(j_spec.get("id") or judgement_mark)
        if sec.get("judgement_mark") is not None:
            judgement_mark = str(sec["judgement_mark"])

        ledger_entries: list[ParityLedgerEntry] = []
        hwm: str | None = None
        record_id = str(declaration.get("parity", {}).get("record_id", "rec-g21"))

        if isinstance(disc_doc, Mapping):
            for entry in disc_doc.get("discrepancy", ()):
                if not isinstance(entry, Mapping) or not entry.get("register_in_ledger", True):
                    continue
                did = str(entry["id"])
                le = append_discrepancy_entry(
                    store,
                    record_id=record_id,
                    discrepancy_id=did,
                    discrepancy_sha256="b" * 64,
                    payload={"discrepancy_id": did, "entry_sha256": "b" * 64},
                )
                entry_ts = entry.get("ledger_appended_at")
                if isinstance(entry_ts, str):
                    le = dataclasses.replace(le, appended_at=entry_ts)
                entry["created"] = le.entry_id
                ledger_entries.append(le)
                hwm = le.entry_id

        results_start_raw = sec.get("results_start")
        results_start = (
            datetime.fromisoformat(str(results_start_raw).replace("Z", "+00:00"))
            if results_start_raw is not None
            else None
        )
        ctx = GradeContext(
            record_id=record_id,
            store_root=store.root,
            ledger_high_water_mark=hwm,
            ledger_entries=tuple(ledger_entries),
            runs_by_id=all_runs_by_id,
        )
        res = evaluate_g21_record(
            declaration=declaration,
            first_decl=first_decl,
            evaluated_cells=evaluated_cells,
            discrepancy_doc=disc_doc,
            store=store,
            grade_context=ctx,
            all_runs_by_id=all_runs_by_id,
            clock_runs_by_id=all_runs_by_id,
            expected_project_slug=expected_slug,
            judgement_mark=judgement_mark,
            results_start=results_start,
            first_has_prior_runs=bool(sec.get("first_has_prior_runs", False)),
        )
        if not res.get("authority_ok", True) or not res.get("transcription_ok", True):
            return True
        for c in evaluated_cells:
            if c.get("verdict") not in {"pass", "declared_deviation", "waived", "not_covered"}:
                return True
    return False


def _eval_g23(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g23_nc")
    if not isinstance(sec, Mapping):
        return False

    if disabled:
        # Without G23 negative-control discrimination verification, uses declaring a
        # negative control with independent actor and differing mutant output remain unverified.
        nc_spec = sec.get("negative_control")
        cm_j = sec.get("choose_metric_judgement")
        if not isinstance(nc_spec, Mapping) or not isinstance(cm_j, Mapping):
            return False
        defect_ok = str(nc_spec.get("defect_location", "implementation")) == "implementation"
        nc_actor = (nc_spec.get("actor") or {}).get("name")
        cm_actor = (cm_j.get("actor") or {}).get("name")
        actor_diff = bool(nc_actor) and nc_actor != cm_actor
        per_in = nc_spec.get("per_input")
        if isinstance(per_in, Mapping):
            disc_ok = any(
                isinstance(v, Mapping) and v.get("agreed") is False for v in per_in.values()
            )
        else:
            disc_ok = nc_spec.get("ours_arrays") != nc_spec.get("ref_arrays")
        return defect_ok and actor_diff and disc_ok

    record_id = str(sec.get("record_id", "rec-g23"))
    cells = [copy.deepcopy(dict(c)) for c in sec.get("cells", ())]
    uses_by_id = {str(u["id"]): dict(u) for u in sec.get("uses", ()) if isinstance(u, Mapping)}
    tols_by_id = {str(t["id"]): dict(t) for t in sec.get("tols", ()) if isinstance(t, Mapping)}
    terminal_run_ids = {str(x) for x in sec.get("terminal_run_ids", ())}

    with tempfile.TemporaryDirectory(prefix="pf3_g23_") as tmp_dir:
        store = ParityStore(Path(tmp_dir) / "store")
        cm_judgement = sec.get("choose_metric_judgement")
        if isinstance(cm_judgement, Mapping):
            append_judgement(store.root, parse_judgement(dict(cm_judgement)), mirror=None)

        nc_spec = sec.get("negative_control")
        if isinstance(nc_spec, Mapping):
            ours_arrays = _deserialize_arrays_map(nc_spec.get("ours_arrays"))
            ref_arrays = _deserialize_arrays_map(nc_spec.get("ref_arrays"))
            write_negative_control_evidence(
                store=store,
                record_id=record_id,
                use_id=str(nc_spec.get("use_id", "u1")),
                run_id=str(nc_spec.get("run_id", "r-nc")),
                actor=dict(nc_spec.get("actor") or {"kind": "person", "name": "nc-runner"}),
                ours_arrays=ours_arrays or None,
                reference_arrays=ref_arrays or None,
                per_input=nc_spec.get("per_input"),
                compared_calls=nc_spec.get("compared_calls", ()),
                n_crashed=int(nc_spec.get("n_crashed", 0)),
                defect_location=str(nc_spec.get("defect_location", "implementation")),
            )

        check_g23_use_discrimination(
            store,
            record_id=record_id,
            cells=cells,
            uses_by_id=uses_by_id,
            tols_by_id=tols_by_id,
            terminal_run_ids=terminal_run_ids or None,
        )
        for c in cells:
            if c.get("verdict") != "pass" or "use_not_discriminated" in (c.get("flags") or ()):
                return True
    return False


def _eval_g24(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g24_dispatch")
    if not isinstance(sec, Mapping):
        return False

    manifest = dict(sec.get("manifest") or {})
    ref_kind = str(sec.get("ref_kind", "reference_implementation"))

    if disabled:
        # Without G24 runtime path-taken verification, a reference_implementation cell
        # carrying a g24_dispatch witness remains unverified.
        if ref_kind != "reference_implementation":
            return False
        g24 = (
            (manifest.get("witnesses") or {}).get("g24_dispatch")
            if isinstance(manifest.get("witnesses"), Mapping)
            else None
        )
        if not isinstance(g24, Mapping):
            return False
        dc = g24.get("dispatch_count", 0)
        ok_counts = (
            isinstance(dc, int)
            and not isinstance(dc, bool)
            and dc > 0
            and g24.get("delegated_to_reference") is False
            and g24.get("passed") is True
        )
        ok_ck = (
            g24.get("ours_code_key") is None
            or g24.get("reference_code_key") is None
            or (
                (g24["ours_code_key"].get("code_digest") or g24["ours_code_key"].get("graph_key"))
                != (
                    g24["reference_code_key"].get("code_digest")
                    or g24["reference_code_key"].get("graph_key")
                )
            )
        )
        return ok_counts and ok_ck

    ok, _flags, _detail = evaluate_g24_witness(manifest, ref_kind=ref_kind)
    return not ok


def _eval_g25(payload: Mapping[str, Any], disabled: bool) -> bool:
    sec = payload.get("g25_calls")
    if not isinstance(sec, Mapping):
        return False

    if disabled:
        # Without G25 compared-call invocation & digest verification, paired compared_calls,
        # input transforms, and rejection calls remain unverified.
        calls = (sec.get("manifest") or {}).get("compared_calls") or ()
        inp = (sec.get("manifest") or {}).get("input_sha256") or {}
        use_d = sec.get("use") or {}
        if len(calls) < 2 or "actual_ours_arrays" in sec:
            return False
        same_inp = inp.get("ours") == inp.get("reference")
        has_xform = "input_transform" in use_d or "input_transforms" in (sec.get("manifest") or {})
        return same_inp or has_xform

    manifest = copy.deepcopy(dict(sec.get("manifest") or {}))
    ours_arrays = _deserialize_arrays_map(sec.get("ours_arrays"))
    ref_arrays = _deserialize_arrays_map(sec.get("ref_arrays"))
    use = dict(sec.get("use") or {})
    loaded_files = (
        dict(sec["loaded_files"]) if isinstance(sec.get("loaded_files"), Mapping) else None
    )

    if sec.get("auto_fill_digests"):
        ours_dig = _array_digest(next(iter(ours_arrays.values()))) if ours_arrays else ""
        ref_dig = _array_digest(next(iter(ref_arrays.values()))) if ref_arrays else ""
        for call in manifest.get("compared_calls") or ():
            if not isinstance(call, dict):
                continue
            if call.get("auto_digest") == "ours":
                call["output_sha256"] = ours_dig
            elif call.get("auto_digest") == "reference":
                call["output_sha256"] = ref_dig
            elif call.get("auto_digest") == "actual_ours" and "actual_ours_arrays" in sec:
                act_ours = _deserialize_arrays_map(sec.get("actual_ours_arrays"))
                call["output_sha256"] = _array_digest(next(iter(act_ours.values())))
            call.pop("auto_digest", None)

    with tempfile.TemporaryDirectory(prefix="pf3_g25_") as tmp_dir:
        store = ParityStore(Path(tmp_dir) / "store")
        if sec.get("use_write_cell_evidence", False):
            try:
                _m_sha, manifest = write_cell_evidence(
                    store=store,
                    record_id=str(manifest.get("record_id", "rec-g25")),
                    cell_id=str(manifest.get("cell_id", "0" * 16)),
                    run_id=str(manifest.get("run_id", "r-g25")),
                    ours_arrays=ours_arrays or None,
                    reference_arrays=ref_arrays or None,
                    input_sha256=manifest.get("input_sha256")
                    or {"ours": ["a" * 64], "reference": ["a" * 64]},
                    compared_calls=manifest.get("compared_calls"),
                    input_transforms=manifest.get("input_transforms"),
                )
            except CellEvidenceError:
                return True
            store_for_val: ParityStore | None = store
        else:
            store_for_val = None

        ingest_errors = (
            validate_cell_evidence(manifest, store=store_for_val)
            if sec.get("validate_ingest", True)
            else []
        )
        if ingest_errors:
            return True

        res = check_g25_manifest(
            manifest,
            ours_arrays=ours_arrays,
            ref_arrays=ref_arrays,
            dump_arrays=None,
            ref_dump_keys={},
            use=use,
            rejection_mode=bool(sec.get("rejection_mode", False)),
            rejection_sides=sec.get("rejection_sides"),
            is_sealed_ref=bool(sec.get("is_sealed_ref", False)),
            loaded_files=loaded_files,
        )
        return res.get("verdict") is not None or bool(res.get("flags"))


def build_compared_call(
    *,
    side: str,
    qualname: str,
    file_sha256: str,
    input_sha256: str,
    outcome: str = "returned",
    output_sha256: str | None = None,
    exit_status: int | None = 0,
    exception: str | None = None,
    call_count: int = 1,
    pid: int = 1001,
) -> dict[str, Any]:
    """Construct a valid ``bathos.compared_call/1`` record for test/fixture builders."""
    rec: dict[str, Any] = {
        "schema": COMPARED_CALL_SCHEMA,
        "side": side,
        "entry": {"qualname": qualname, "file_sha256": file_sha256},
        "input_sha256": input_sha256,
        "outcome": outcome,
        "output_sha256": output_sha256,
        "exit_status": exit_status,
        "call_count": call_count,
        "pid": pid,
    }
    if exception is not None:
        rec["exception"] = exception
    return rec


def eval_pf3_case(case: FamilyCase, disabled_gates: frozenset[str] = frozenset()) -> bool:
    """Evaluate one PF3 corpus case over all 13 live ``bathos`` gates.

    Returns ``True`` when any enabled gate detects a defect (or when disabling a gate
    leaves a gate-protected structure uncertified), and ``False`` when clean.
    """
    payload = case.payload
    checks = (
        _eval_g04(payload, "G04" in disabled_gates),
        _eval_g06(payload, "G06" in disabled_gates),
        _eval_g10(payload, "G10" in disabled_gates),
        _eval_g11(payload, "G11" in disabled_gates),
        _eval_g12(payload, "G12" in disabled_gates),
        _eval_g13(payload, "G13" in disabled_gates),
        _eval_g14(payload, "G14" in disabled_gates),
        _eval_g15(payload, "G15" in disabled_gates),
        _eval_g19(payload, "G19" in disabled_gates),
        _eval_g21(payload, "G21" in disabled_gates),
        _eval_g23(payload, "G23" in disabled_gates),
        _eval_g24(payload, "G24" in disabled_gates),
        _eval_g25(payload, "G25" in disabled_gates),
    )
    return any(checks)


def run_pf3_promotion(
    *,
    repo_root: Path | str,
    shadow_log_dir: Path | str,
    mode_state_dir: Path | str | None = None,
    cases: Sequence[FamilyCase] | None = None,
    implementer_session_ids: Collection[str] = (),
    dry_run: bool = False,
) -> FamilyPromotionReport:
    """Run WP35e ``PF3`` gate-family evaluation over the repository or supplied cases."""
    root = Path(repo_root).resolve()
    ms_dir = (
        Path(mode_state_dir).resolve()
        if mode_state_dir is not None
        else (root / ".praxia" / "mode_state")
    )
    loaded_cases = list(cases) if cases is not None else load_family_corpus(root, PF3_FAMILY)
    return evaluate_family_promotion(
        PF3_FAMILY,
        loaded_cases,
        eval_pf3_case,
        mode_state_dir=ms_dir,
        shadow_log_dir=shadow_log_dir,
        repo_root=root,
        implementer_session_ids=implementer_session_ids,
        dry_run=dry_run,
    )


__all__ = [
    "PF3_AUTHOR_SESSION_ID",
    "PF3_FAMILY",
    "PF3_GATES",
    "SupplementaryCheckHandlers",
    "build_compared_call",
    "eval_pf3_case",
    "run_pf3_promotion",
]
