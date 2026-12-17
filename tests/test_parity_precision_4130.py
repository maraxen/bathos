"""Comprehensive tests for Debt #4130: bfloat16/complex wire support, tensor_dtypes,
component precision_partition/precision_qualification, mixed-precision G11, and G26 diffs.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity.amendments_g26 import classify_declaration_diff
from bathos.parity.badge import lint_rendered_text
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import validate_cell_evidence, write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import (
    evaluate_g11_cell_tolerances,
    validate_arrays_for_kind,
    validate_kind_declaration_rules,
    write_basis_evidence,
)
from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    RAW_VOID_BF16_DTYPE,
    RawArray,
    canonical_array_digest,
    coerce_to_raw_array,
    decode_npy,
    encode_npy,
    encode_npz,
    normalize_dtype_str,
)
from bathos.parity.report import build_parity_report, render_report_markdown
from bathos.parity.schema import ParityValidationError, compute_cell_id, validate_declaration
from bathos.parity.sealed_dump import (
    SealedDumpError,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
)
from bathos.parity.sealed_dump_writer import (
    sealed_dump_arm,
    verify_exact_bfloat16_widening,
    verify_exact_ieee754_widening,
    write_sealed_dump,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    install_declare_seed,
)

_REF_COMMIT = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
_IMPL_REV = "f6e5d4c3b2a1f6e5d4c3b2a1f6e5d4c3b2a1f6e5"


@pytest.fixture(autouse=True)
def _seed_parity_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTH_PROJECT_SLUG", "demo")
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, __import__(__name__, fromlist=["*"]))


def _bf16_raw(values: list[float]) -> RawArray:
    return RawArray.from_sequence(values, dtype="bfloat16")


def _bf16_raw_from_u16(u16_vals: list[int], shape: tuple[int, ...]) -> RawArray:
    data = b"".join(struct.pack("<H", v & 0xFFFF) for v in u16_vals)
    return RawArray(dtype=BF16_DTYPE, shape=shape, data=data)


def _record_run(
    catalog_dir: Path,
    run_id: str,
    *,
    ts: str | None = None,
    decl_path: Path | None = None,
    decl_sha: str | None = None,
    project_slug: str = "demo",
) -> Run:
    resolved_decl_sha = decl_sha
    if resolved_decl_sha is None and decl_path is not None:
        resolved_decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    run = Run(
        id=run_id,
        project_slug=project_slug,
        command="bth run parity.py",
        argv=["bth", "run", "parity.py"],
        git_hash=_IMPL_REV,
        git_branch="main",
        git_dirty=False,
        declaration_blob_sha256=resolved_decl_sha,
        epistemic_class="confirmatory",
        stage_name="validation",
        env_completeness="complete",
        exit_code=0,
        status="completed",
        outcome="pass",
        timestamp=(
            datetime.fromisoformat(ts)
            if ts is not None
            else datetime.now(UTC) + timedelta(minutes=5)
        ),
    )
    write_run(run, catalog_dir)
    return run


def _make_base_decl_dict(
    *,
    record_id: str = "prec-4130-demo",
    mode: str = "confirmatory",
    uses: list[dict[str, Any]] | None = None,
    components: list[dict[str, Any]] | None = None,
    tolerances: list[dict[str, Any]] | None = None,
    cell_plan: list[dict[str, Any]] | None = None,
    waivers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    decl: dict[str, Any] = {
        "parity": {
            "schema_version": "1.0.0",
            "record_id": record_id,
            "prong": "reimplementation",
            "layer_under_test": "module",
            "instrumentation": "instrumented",
            "mode": mode,
            "strictness": "inconclusive_blocks",
            "prior_runs": [],
            "badge_min_tier": "smoke",
        },
        "implementation": {
            "name": "demo",
            "repo": "https://github.com/org/demo",
            "licence": "MIT",
        },
        "reference": [
            {
                "id": "ref1",
                "role": "comparator",
                "kind": "upstream_live",
                "licence": "MIT",
                "identity": {
                    "repo": "https://github.com/org/upstream",
                    "commit": _REF_COMMIT,
                },
            }
        ],
        "registry": {
            "registry_id": TEST_REGISTRY_ID,
            "drift_status_max_age_days": 30,
        },
        "environment": {
            "pool_critical": [],
            "frameworks": {"ours": ["none"], "reference": ["none"]},
        },
        "component": components
        if components is not None
        else [
            {
                "id": "model",
                "kind": "model",
                "parent": "",
                "seam": {"adapter": "python_callable", "locator": "demo.pkg:run"},
            }
        ],
        "use": uses
        if uses is not None
        else [
            {
                "id": "u1",
                "purpose": "verify outputs",
                "output_type": "logits",
                "quantity": "logits",
                "parity_kind": "within_tolerance",
                "metric": {
                    "id": "within_tolerance",
                    "impl": "bathos.parity.metrics:compare_within_tolerance",
                },
                "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                "negative_control": {
                    "kind": "corrupted_weights",
                    "impl": "scripts/nc_corrupt.py",
                    "expect": "fail",
                },
            }
        ],
        "tolerance": tolerances
        if tolerances is not None
        else [
            {
                "id": "tol_f32",
                "dtype": "float32",
                "applies_to": ["model"],
                "atol": 1e-4,
                "rtol": 1e-4,
                "basis": "owner_stated",
                "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
            }
        ],
        "cell_plan": cell_plan
        if cell_plan is not None
        else [
            {
                "use_id": "u1",
                "component_id": "model",
                "knob_setting": {},
                "axis_value": "default",
                "data_tier": "smoke",
                "pairing": "fixture",
                "pooling_rule": "all_runs",
                "tolerance_id": "tol_f32",
            }
        ],
    }
    if waivers is not None:
        decl["waiver"] = waivers
    return decl


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    if isinstance(val, dict):
        items = ", ".join(f"{json.dumps(str(k))} = {_toml_val(v)}" for k, v in val.items())
        return "{ " + items + " }"
    raise TypeError(f"Unsupported TOML value: {val!r}")


def _decl_dict_to_toml(decl: dict[str, Any]) -> str:
    lines: list[str] = []

    for top_key in ("parity", "implementation", "registry"):
        if top_key in decl:
            lines.append(f"[{top_key}]")
            for k, v in decl[top_key].items():
                lines.append(f"{k} = {_toml_val(v)}")
            lines.append("")

    if "environment" in decl:
        lines.append("[environment]")
        for k, v in decl["environment"].items():
            lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    for ref in decl.get("reference", []):
        lines.append("[[reference]]")
        for k, v in ref.items():
            lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    for comp in decl.get("component", []):
        lines.append("[[component]]")
        sub_tables: dict[str, dict[str, Any]] = {}
        for k, v in comp.items():
            if k in ("precision_partition", "precision_qualification") and isinstance(v, dict):
                sub_tables[k] = v
            elif v is not None:
                lines.append(f"{k} = {_toml_val(v)}")
        for sk, sv in sub_tables.items():
            lines.append(f"[component.{sk}]")
            for ck, cv in sv.items():
                lines.append(f"{ck} = {_toml_val(cv)}")
        lines.append("")

    for u in decl.get("use", []):
        lines.append("[[use]]")
        for k, v in u.items():
            if v is not None:
                lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    for tol in decl.get("tolerance", []):
        lines.append("[[tolerance]]")
        for k, v in tol.items():
            if v is not None:
                lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    for cell in decl.get("cell_plan", []):
        lines.append("[[cell_plan]]")
        for k, v in cell.items():
            if v is not None:
                lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    for w in decl.get("waiver", []):
        lines.append("[[waiver]]")
        for k, v in w.items():
            if v is not None:
                lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    return "\n".join(lines)


def _setup_declared_record(
    tmp_path: Path,
    decl: dict[str, Any],
    *,
    run_ids_by_use: dict[str, list[str]] | None = None,
) -> tuple[Path, Path, ParityStore]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    decl_path = tmp_path / "parity.toml"
    decl_path.write_text(_decl_dict_to_toml(decl), encoding="utf-8")
    store = ParityStore(tmp_path / "store")
    cat = tmp_path / "catalog"
    cat.mkdir(parents=True, exist_ok=True)
    decl_res = declare_parity_record(
        decl_path,
        parity_store=store.root,
        repo_root=Path(__file__).resolve().parents[1],
    )
    record_id = decl["parity"]["record_id"]
    for u in decl["use"]:
        rids = (run_ids_by_use or {}).get(u["id"]) or [f"nc_{u['id']}"]
        seed_passing_nc(
            store,
            cat,
            record_id,
            u["id"],
            nc_run_id=rids[0],
            decl_sha=decl_res.declaration_sha256,
        )
    return decl_path, cat, store


class TestWireAndStdlibDtypes:
    def test_bfloat16_roundtrip_and_v2_refusal(self, tmp_path: Path) -> None:
        # Canonical existing digests remain byte-for-byte unchanged
        f32_arr = np.array([1.0, -2.5], dtype=np.float32)
        expected_f32_digest = hashlib.sha256(b"<f4\x00[2]\x00" + f32_arr.tobytes("C")).hexdigest()
        assert canonical_array_digest("<f4", (2,), f32_arr.tobytes("C")) == expected_f32_digest

        # Normalize aliases
        assert normalize_dtype_str("bf16") == BF16_DTYPE
        assert normalize_dtype_str("bfloat16") == BF16_DTYPE
        assert normalize_dtype_str("torch.bfloat16") == BF16_DTYPE
        assert normalize_dtype_str("jax.numpy.bfloat16") == BF16_DTYPE
        with pytest.raises(ValueError, match="Unsupported"):
            normalize_dtype_str("|V2")

        # Pure-stdlib RawArray + encode_npy emits |V2 header loadable by numpy without ml_dtypes
        bf_arr = _bf16_raw([1.0, -2.0, 0.5, 3.5])
        assert bf_arr.dtype == BF16_DTYPE
        npy_bytes = encode_npy(bf_arr)
        np_loaded = np.load(io.BytesIO(npy_bytes), allow_pickle=False)
        assert np_loaded.dtype == np.dtype(RAW_VOID_BF16_DTYPE)
        assert np_loaded.shape == (4,)

        decoded = decode_npy(npy_bytes)
        assert decoded.dtype == RAW_VOID_BF16_DTYPE
        assert decoded.data == bf_arr.data
        with pytest.raises(ValueError):
            canonical_array_digest(decoded.dtype, decoded.shape, decoded.data)

        # Duck-typed JAX/array bfloat16 object coercion
        class _DuckBF16:
            dtype = "jax.numpy.bfloat16"
            shape = (4,)

            def tobytes(self, order: str = "C") -> bytes:
                _ = order
                return bf_arr.data

        coerced = coerce_to_raw_array(_DuckBF16())
        assert coerced == bf_arr

        # bathos_parity_runner.npy_writer round-trip for bfloat16, <f2, <c8, <c16
        from bathos_parity_runner.npy_writer import (
            canonical_digest_for_value,
        )
        from bathos_parity_runner.npy_writer import (
            encode_npy as runner_encode_npy,
        )

        runner_bf_npy = runner_encode_npy([1.0, -2.0, 0.5, 3.5], dtype="bfloat16")
        assert runner_bf_npy == npy_bytes
        assert canonical_digest_for_value(
            [1.0, -2.0, 0.5, 3.5], dtype="bfloat16"
        ) == canonical_array_digest(BF16_DTYPE, (4,), bf_arr.data)

        runner_c8_npy = runner_encode_npy([1 + 2j, -3 + 0.5j], dtype="complex64")
        dec_c8 = decode_npy(runner_c8_npy)
        assert dec_c8.dtype == "<c8"
        np_c8 = np.load(io.BytesIO(runner_c8_npy), allow_pickle=False)
        np.testing.assert_allclose(np_c8, np.array([1 + 2j, -3 + 0.5j], dtype=np.complex64))

        runner_f2_npy = runner_encode_npy([1.5, -0.25], dtype="float16")
        assert decode_npy(runner_f2_npy).dtype == "<f2"

        # Unannotated |V2 inside evidence manifest is refused
        store = ParityStore(tmp_path / "store")
        inp_sha = hashlib.sha256(b"x").hexdigest()
        bad_npz = encode_npz(
            {"out": RawArray(dtype=RAW_VOID_BF16_DTYPE, shape=(2,), data=b"\x80\x3f\x00\xc0")}
        )
        bad_bsha = store.put_bytes(bad_npz)
        bad_manifest = {
            "schema_version": "cell_evidence.v1",
            "record_id": "rec-v2",
            "cell_id": "c1",
            "run_id": "r1",
            "input_sha256": {"ours": [inp_sha], "reference": [inp_sha]},
            "ours_bundle_sha256": bad_bsha,
            "ours_arrays": {
                "out": {
                    "member_name": "out.npy",
                    "dtype": "<u2",
                    "shape": [2],
                    "canonical_digest": canonical_array_digest("<u2", (2,), b"\x80\x3f\x00\xc0"),
                }
            },
            "adapter": {"name": "bathos.stdlib", "version": "1.0.0"},
            "created_at": "2026-12-17T00:00:00+00:00",
            "compared_calls": matching_both_sides({"out": np.array([1, 2], dtype="<u2")}),
        }
        errs = validate_cell_evidence(bad_manifest, store=store)
        assert any("|V2" in e or "dtype mismatch" in e for e in errs)

    def test_complex_big_endian_half_swap_and_sealed_dump_bf16(self, tmp_path: Path) -> None:
        # Big-endian >c8 and >c16 must swap each real/imag half independently
        c8_be = np.array([1.0 + 2.0j, -3.5 + 4.25j], dtype=">c8")
        c8_le = c8_be.astype("<c8")
        assert decode_npy(encode_npy(c8_be)).data == c8_le.tobytes("C")

        c16_be = np.array([1.25 - 2.5j], dtype=">c16")
        c16_le = c16_be.astype("<c16")
        assert decode_npy(encode_npy(c16_be)).data == c16_le.tobytes("C")

        # Sealed dump with bfloat16 and complex64 round-trips cleanly & decodes bf16 to float32
        store = ParityStore(tmp_path / "store")
        script_p = tmp_path / "prod.py"
        script_p.write_text("# prod\n", encoding="utf-8")
        bf_vals = _bf16_raw([1.0, -2.0, 4.0])
        c8_vals = np.array([1.0 + 2.0j, 3.0 - 4.0j], dtype=np.complex64)
        with sealed_dump_arm("f32", frameworks=["none"]) as arm32:
            pass
        sd = write_sealed_dump(
            store=store,
            upstream_repo="org/ref",
            upstream_commit=_REF_COMMIT,
            producer_script=script_p,
            producer_run_id="run-sd-bf16",
            arrays={"bf": bf_vals, "cplx": c8_vals},
            arm_runtimes={"f32": arm32},
            input_quantization="single_arm",
        )
        man = load_sealed_dump_manifest(store, sd.dump_sha256)
        assert man["members"]["bf"]["dtype"] == BF16_DTYPE
        assert man["members"]["cplx"]["dtype"] == "<c8"
        loaded = load_sealed_dump_arrays(store, sd.dump_sha256)
        assert loaded["bf"].dtype == np.dtype("<f4")
        np.testing.assert_allclose(loaded["bf"], np.array([1.0, -2.0, 4.0], dtype=np.float32))
        np.testing.assert_allclose(loaded["cplx"], c8_vals)

        # verify_exact_ieee754_widening still rejects bfloat16; verify_exact_bfloat16_widening verifies bit shift
        f32_exact = np.array([1.0, -2.0, 4.0], dtype=np.float32)
        with pytest.raises(SealedDumpError):
            verify_exact_ieee754_widening(bf_vals, f32_exact)
        verify_exact_bfloat16_widening(bf_vals, f32_exact)
        f32_dirty = np.array([1.0 + 1e-6, -2.0, 4.0], dtype=np.float32)
        with pytest.raises(SealedDumpError, match="bfloat16 widening mismatch"):
            verify_exact_bfloat16_widening(bf_vals, f32_dirty)

    def test_grader_bf16_nan_degeneracy_and_cross_side_aliasing(self, tmp_path: Path) -> None:
        decl = _make_base_decl_dict(
            record_id="bf16-aliasing-v1",
            tolerances=[
                {
                    "id": "tol_bf16",
                    "dtype": "bfloat16",
                    "applies_to": ["model"],
                    "atol": 1e-2,
                    "rtol": 1e-2,
                    "basis": "owner_stated",
                    "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
                },
                {
                    "id": "tol_f32",
                    "dtype": "float32",
                    "applies_to": ["model"],
                    "atol": 1e-4,
                    "rtol": 1e-4,
                    "basis": "owner_stated",
                    "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
                },
            ],
            cell_plan=[
                {
                    "use_id": "u1",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "default",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                }
            ],
        )
        decl_path, cat, store = _setup_declared_record(tmp_path, decl)
        inp_sha = hashlib.sha256(b"inp").hexdigest()

        # Case 1: all-NaN bfloat16 MUST trigger degenerate_capture (inconclusive), NOT pass!
        nan_bf = _bf16_raw_from_u16([0x7FC0, 0x7FC0], (2,))
        _record_run(cat, "run_nan", decl_path=decl_path)
        write_cell_evidence(
            store=store,
            record_id="bf16-aliasing-v1",
            cell_id=compute_cell_id("model", "u1", {}, "default", "smoke", "fixture"),
            run_id="run_nan",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": nan_bf},
            reference_arrays={"y": nan_bf},
            compared_calls=matching_both_sides({"y": nan_bf}, {"y": nan_bf}),
        )
        res_nan = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["run_nan"],
            track_run=False,
        )
        assert res_nan.result["cells"][0]["verdict"] == "inconclusive"
        assert "degenerate_capture" in res_nan.result["cells"][0]["flags"]

        # Case 2: ours=bfloat16 vs ref=float32 with identical values [1.0, 2.0] triggers dtype_mismatch
        ours_bf = _bf16_raw([1.0, 2.0])
        ref_f32 = np.array([1.0, 2.0], dtype=np.float32)
        _record_run(cat, "run_alias", decl_path=decl_path)
        write_cell_evidence(
            store=store,
            record_id="bf16-aliasing-v1",
            cell_id=compute_cell_id("model", "u1", {}, "default", "smoke", "fixture"),
            run_id="run_alias",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": ours_bf},
            reference_arrays={"y": ref_f32},
            compared_calls=matching_both_sides({"y": ours_bf}, {"y": ref_f32}),
        )
        res_alias = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["run_alias"],
            track_run=False,
        )
        c0 = res_alias.result["cells"][0]
        assert c0["verdict"] == "fail"
        assert "kind_shortfall" in c0["flags"]
        assert c0["metric_values"]["arrays"]["y"]["dtype_mismatch"] is True

    def test_complex_kind_rules(self) -> None:
        c_arr = np.array([1.0 + 2.0j, 3.0 - 4.0j], dtype=np.complex64)
        # within_tolerance and built-in approximate refuse complex
        with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
            validate_arrays_for_kind("within_tolerance", [{"z": c_arr}])
        with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
            validate_arrays_for_kind("approximate", [{"z": c_arr}], allow_complex=False)
        # bitwise, behavioural, and custom-metric approximate allow complex
        validate_arrays_for_kind("bitwise", [{"z": c_arr}])
        validate_arrays_for_kind("behavioural", [{"z": c_arr}])
        validate_arrays_for_kind("approximate", [{"z": c_arr}], allow_complex=True)

        custom_use = {
            "id": "u_cplx",
            "parity_kind": "approximate",
            "metric": {"id": "cplx_l2", "impl": "custom_mod:cplx_l2", "sha256": "a" * 64},
            "dtype": "complex64",
        }
        validate_kind_declaration_rules({}, custom_use, None)


class TestSchemaAndDtypeEnforcement:
    def test_schema_validation_for_tensor_dtypes_and_component_precision(self) -> None:
        # Valid declaration matching §3.2 example
        decl = _make_base_decl_dict(
            uses=[
                {
                    "id": "u_bf16",
                    "purpose": "reduced precision check",
                    "output_type": "logits",
                    "quantity": "activations",
                    "parity_kind": "approximate",
                    "metric": {
                        "id": "max_abs_diff",
                        "impl": "bathos.parity.metrics:compare_within_tolerance",
                    },
                    "quality_metric": "max_abs_diff",
                    "quality_budget": {"atol": 1e-2},
                    "gained_quantity": "speed",
                    "gained_measurement": "ms",
                    "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                    "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                    "tensor_dtypes": {
                        "residual": "float32",
                        "mlp_out": "bfloat16",
                        "attn_mask": "bool",
                    },
                    "allow_higher_precision_cast": False,
                    "strict_tensor_keys": True,
                },
                {
                    "id": "u_f32_base",
                    "purpose": "full precision baseline",
                    "output_type": "logits",
                    "quantity": "activations",
                    "parity_kind": "within_tolerance",
                    "metric": {
                        "id": "max_abs_diff",
                        "impl": "bathos.parity.metrics:compare_within_tolerance",
                    },
                    "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                    "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                    "tensor_dtypes": {
                        "residual": "float32",
                        "mlp_out": "float32",
                        "attn_mask": "bool",
                    },
                },
            ],
            components=[
                {
                    "id": "root_model",
                    "kind": "model",
                    "parent": "",
                    "seam": {"adapter": "torch_forward", "locator": "pkg:Model.forward"},
                },
                {
                    "id": "mlp_block",
                    "kind": "layer",
                    "parent": "root_model",
                    "seam": {"adapter": "torch_module", "locator": "pkg:Model.mlp"},
                    "precision_partition": {
                        "target_dtype": "bfloat16",
                        "preserve_dtypes": {"residual": "float32"},
                        "rationale": "MLP projections run in bfloat16 while residual stays float32.",
                    },
                    "precision_qualification": {
                        "baseline_use_id": "u_f32_base",
                        "max_output_degradation_rtol": 1e-2,
                        "qualification_status": "qualified",
                    },
                },
            ],
            cell_plan=[
                {
                    "use_id": "u_bf16",
                    "component_id": "mlp_block",
                    "knob_setting": {},
                    "axis_value": "default",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                    "tolerance_id": "tol_f32",
                },
                {
                    "use_id": "u_f32_base",
                    "component_id": "mlp_block",
                    "knob_setting": {},
                    "axis_value": "default",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                    "tolerance_id": "tol_f32",
                },
            ],
            tolerances=[
                {
                    "id": "tol_f32",
                    "dtype": "float32",
                    "applies_to": ["mlp_block"],
                    "atol": 1e-4,
                    "rtol": 1e-4,
                    "basis": "owner_stated",
                    "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
                }
            ],
        )
        assert validate_declaration(decl) == []

        # Invalid tensor_dtypes key (.offsets / slash / unknown dtype / |V2)
        bad_keys = _make_base_decl_dict()
        bad_keys["use"][0]["tensor_dtypes"] = {
            "bad/key": "float32",
            "foo.offsets": "int64",
            "x": "|V2",
        }
        issues_k = validate_declaration(bad_keys)
        assert len(issues_k) >= 3

        # Unknown baseline_use_id
        bad_base = _make_base_decl_dict()
        bad_base["component"][0]["precision_qualification"] = {
            "baseline_use_id": "nonexistent_use",
            "max_output_degradation_rtol": 0.01,
        }
        assert any(i.code == "G01_UNKNOWN_USE" for i in validate_declaration(bad_base))

        # baseline_use_id == evaluated cell use_id (no other cell on component)
        same_use = _make_base_decl_dict()
        same_use["component"][0]["precision_qualification"] = {
            "baseline_use_id": "u1",
            "max_output_degradation_rtol": 0.01,
        }
        assert any("baseline_use_id" in i.path for i in validate_declaration(same_use))

        # preserve_dtypes conflicts with stricter downgrading in tensor_dtypes
        conflict = _make_base_decl_dict()
        conflict["component"][0]["precision_partition"] = {
            "target_dtype": "bfloat16",
            "preserve_dtypes": {"residual": "float32"},
            "rationale": "preserve residual",
        }
        conflict["use"][0]["tensor_dtypes"] = {"residual": "bfloat16"}
        assert any(i.code == "G01_CONFLICTING_FIELDS" for i in validate_declaration(conflict))

    def test_tensor_dtypes_enforcement_and_holm_non_blocking(self, tmp_path: Path) -> None:
        # Test exact match, missing key, undeclared key, cross-family f16!=bf16, upcast fail vs upcast allow
        uses = [
            {
                "id": "u_strict",
                "purpose": "strict bf16 check",
                "output_type": "logits",
                "quantity": "logits",
                "parity_kind": "bitwise",
                "metric": {"id": "bitwise", "impl": "bathos.parity.metrics:compare_bitwise"},
                "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                "tensor_dtypes": {"logits": "bfloat16", "mask": "bool"},
                "allow_higher_precision_cast": False,
                "strict_tensor_keys": True,
            },
            {
                "id": "u_upcast_ok",
                "purpose": "allow upcast with holm",
                "output_type": "logits",
                "quantity": "logits",
                "parity_kind": "distributional",
                "metric": {"id": "ks_2samp", "impl": "bathos.parity.metrics:ks_2samp"},
                "delta": 0.25,
                "independent_unit": "sample",
                "procedure": "ci_within_margin",
                "alpha": 0.05,
                "multiplicity": "holm",
                "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                "tensor_dtypes": {"logits": "bfloat16"},
                "allow_higher_precision_cast": True,
            },
        ]
        decl = _make_base_decl_dict(
            record_id="tensor-dtypes-v1",
            uses=uses,
            cell_plan=[
                {
                    "use_id": "u_strict",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "c1",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                },
                {
                    "use_id": "u_upcast_ok",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "c2",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                },
                {
                    "use_id": "u_upcast_ok",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "c3",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                },
            ],
        )
        decl_path, cat, store = _setup_declared_record(tmp_path, decl)
        cid_strict = compute_cell_id("model", "u_strict", {}, "c1", "smoke", "fixture")
        cid_up2 = compute_cell_id("model", "u_upcast_ok", {}, "c2", "smoke", "fixture")
        cid_up3 = compute_cell_id("model", "u_upcast_ok", {}, "c3", "smoke", "fixture")
        inp_sha = hashlib.sha256(b"x").hexdigest()

        bf_logits = _bf16_raw([1.0, 2.0, 3.0, 4.0])
        mask_arr = np.array([True, False, True, False], dtype=np.bool_)

        def _write_ev(cid: str, rid: str, ours: dict[str, Any], ref: dict[str, Any]) -> None:
            _record_run(cat, rid, decl_path=decl_path)
            cc = [{**rec, "input_sha256": inp_sha} for rec in matching_both_sides(ours, ref)]
            write_cell_evidence(
                store=store,
                record_id="tensor-dtypes-v1",
                cell_id=cid,
                run_id=rid,
                input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
                ours_arrays=ours,
                reference_arrays=ref,
                compared_calls=cc,
            )

        # Upcast cells (c2 & c3): ours uses float32 when bfloat16 declared, allow_higher_precision_cast=True
        f32_dist = np.linspace(0.1, 2.0, 200, dtype=np.float32)
        _write_ev(cid_up2, "r_up2", {"logits": f32_dist}, {"logits": f32_dist})
        _write_ev(cid_up3, "r_up3", {"logits": f32_dist}, {"logits": f32_dist})

        # Sub-case A: Exact match on u_strict -> pass
        _write_ev(
            cid_strict,
            "r_ok",
            {"logits": bf_logits, "mask": mask_arr},
            {"logits": bf_logits, "mask": mask_arr},
        )
        g_ok = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_ok", "r_up2", "r_up3"],
            track_run=False,
        )
        by_cid = {c["cell_id"]: c for c in g_ok.result["cells"]}
        assert by_cid[cid_strict]["verdict"] == "pass"
        assert by_cid[cid_up2]["verdict"] == "pass"
        assert by_cid[cid_up2]["flags"] == []  # Holm not tripped!
        assert by_cid[cid_up2]["precision_evidence"]["upcast_keys"] == ["logits"]

        # Sub-case B: Missing key (no mask) -> tensor_dtype_missing_key
        _write_ev(cid_strict, "r_miss", {"logits": bf_logits}, {"logits": bf_logits})
        g_miss = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_miss", "r_up2", "r_up3"],
            track_run=False,
        )
        c_miss = next(c for c in g_miss.result["cells"] if c["cell_id"] == cid_strict)
        assert c_miss["verdict"] == "fail"
        assert "tensor_dtype_missing_key" in c_miss["flags"]

        # Sub-case C: Undeclared key -> tensor_dtype_undeclared_key
        _write_ev(
            cid_strict,
            "r_extra",
            {"logits": bf_logits, "mask": mask_arr, "secret": bf_logits},
            {"logits": bf_logits, "mask": mask_arr, "secret": bf_logits},
        )
        g_extra = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_extra", "r_up2", "r_up3"],
            track_run=False,
        )
        c_extra = next(c for c in g_extra.result["cells"] if c["cell_id"] == cid_strict)
        assert c_extra["verdict"] == "fail"
        assert "tensor_dtype_undeclared_key" in c_extra["flags"]

        # Sub-case D: Cross-family float16 vs bfloat16 -> tensor_dtype_mismatch (even if allow_higher_precision_cast=True)
        f16_logits = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float16)
        _write_ev(
            cid_strict,
            "r_f16",
            {"logits": f16_logits, "mask": mask_arr},
            {"logits": f16_logits, "mask": mask_arr},
        )
        g_f16 = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_f16", "r_up2", "r_up3"],
            track_run=False,
        )
        c_f16 = next(c for c in g_f16.result["cells"] if c["cell_id"] == cid_strict)
        assert c_f16["verdict"] == "fail"
        assert "tensor_dtype_mismatch" in c_f16["flags"]

        _write_ev(
            cid_up2,
            "r_up2_f16",
            {"logits": np.linspace(0.1, 2.0, 40, dtype=np.float16)},
            {"logits": np.linspace(0.1, 2.0, 40, dtype=np.float16)},
        )
        g_up_f16 = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_ok", "r_up2_f16", "r_up3"],
            track_run=False,
        )
        c_up_f16 = next(c for c in g_up_f16.result["cells"] if c["cell_id"] == cid_up2)
        assert c_up_f16["verdict"] == "fail"
        assert "tensor_dtype_mismatch" in c_up_f16["flags"]

        # Sub-case E: Hidden float32 upcast when allow_higher_precision_cast=False -> tensor_dtype_upcast_mismatch
        f32_logits = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32)
        _write_ev(
            cid_strict,
            "r_upfail",
            {"logits": f32_logits, "mask": mask_arr},
            {"logits": f32_logits, "mask": mask_arr},
        )
        g_upfail = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_upfail", "r_up2", "r_up3"],
            track_run=False,
        )
        c_upfail = next(c for c in g_upfail.result["cells"] if c["cell_id"] == cid_strict)
        assert c_upfail["verdict"] == "fail"
        assert "tensor_dtype_upcast_mismatch" in c_upfail["flags"]

    def test_per_input_tensor_dtypes_and_pooled_blocking(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        inp1 = hashlib.sha256(b"inp1").hexdigest()
        inp2 = hashlib.sha256(b"inp2").hexdigest()
        csha = store_corpus_list(store, sorted([inp1, inp2]))

        decl = _make_base_decl_dict(
            record_id="pi-dtypes-v1",
            uses=[
                {
                    "id": "u_pi",
                    "purpose": "per_input tensor dtype check",
                    "output_type": "logits",
                    "quantity": "logits",
                    "parity_kind": "within_tolerance",
                    "metric": {
                        "id": "max_abs_diff",
                        "impl": "bathos.parity.metrics:compare_within_tolerance",
                    },
                    "min_n": 2,
                    "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                    "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                    "tensor_dtypes": {"logits": "bfloat16"},
                    "allow_higher_precision_cast": False,
                }
            ],
            tolerances=[
                {
                    "id": "tol_bf16",
                    "dtype": "bfloat16",
                    "applies_to": ["model"],
                    "atol": 1e-2,
                    "rtol": 1e-2,
                    "basis": "owner_stated",
                    "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
                }
            ],
            cell_plan=[
                {
                    "use_id": "u_pi",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "default",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": "per_input",
                    "corpus_sha256": csha,
                    "tolerance_id": "tol_bf16",
                }
            ],
        )
        decl_path = tmp_path / "parity.toml"
        decl_path.write_text(_decl_dict_to_toml(decl), encoding="utf-8")
        cat = tmp_path / "catalog"
        cat.mkdir(parents=True, exist_ok=True)
        decl_res = declare_parity_record(
            decl_path,
            parity_store=store.root,
            repo_root=Path(__file__).resolve().parents[1],
        )
        seed_passing_nc(
            store,
            cat,
            "pi-dtypes-v1",
            "u_pi",
            nc_run_id="nc_pi",
            decl_sha=decl_res.declaration_sha256,
        )

        bf = _bf16_raw([1.0, 2.0])
        f32 = np.array([1.0, 2.0], dtype=np.float32)
        cid = compute_cell_id("model", "u_pi", {}, "default", "smoke", "fixture")
        _record_run(cat, "r_pi", decl_path=decl_path)
        cc = [
            *[
                {**r, "input_sha256": inp1}
                for r in matching_both_sides({"logits": bf}, {"logits": bf})
            ],
            *[
                {**r, "input_sha256": inp2}
                for r in matching_both_sides({"logits": f32}, {"logits": f32})
            ],
        ]
        write_cell_evidence(
            store=store,
            record_id="pi-dtypes-v1",
            cell_id=cid,
            run_id="r_pi",
            input_sha256={"ours": [inp1, inp2], "reference": [inp1, inp2]},
            per_input={
                inp1: {
                    "ours": {"status": "accepted", "arrays": {"logits": bf}},
                    "reference": {"status": "accepted", "arrays": {"logits": bf}},
                },
                inp2: {
                    "ours": {"status": "accepted", "arrays": {"logits": f32}},
                    "reference": {"status": "accepted", "arrays": {"logits": f32}},
                },
            },
            compared_calls=cc,
        )
        g = grade_parity_record(
            decl_path,
            parity_store=store.root,
            catalog_dir=cat,
            evidence_run_ids=["r_pi"],
            track_run=False,
        )
        cell = g.result["cells"][0]
        assert cell["verdict"] == "fail"
        assert "tensor_dtype_upcast_mismatch" in cell["flags"]

    def test_mixed_precision_g11_per_key_eps(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        write_basis_evidence(
            store,
            run_id="r-basis-mixed",
            data_tier="toy",
            shapes={"residual": [3], "mlp_out": [3]},
            dtypes={"residual": "float32", "mlp_out": "bfloat16"},
            floor_atol=0.0,
            floor_rtol=0.0,
            has_f64_arm=True,
        )
        res_f32 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        # Simulated decoded bf16 array in memory (<f4) with actual_dtypes={"mlp_out": "bfloat16"}
        mlp_f32_view = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        ours = {"residual": res_f32, "mlp_out": mlp_f32_view}
        actual_dt = {"residual": "<f4", "mlp_out": BF16_DTYPE}

        # Valid tight tolerance on float32 residual and bf16 tolerance on mlp_out both pass!
        ok_res = evaluate_g11_cell_tolerances(
            store,
            use={"id": "u1", "judgement_id": SCAFFOLD_USE_JUDGEMENT},
            tol={
                "id": "tol_f32",
                "dtype": "float32",
                "atol": 1e-7,
                "rtol": 1e-7,
                "basis": "decomposition_floor",
                "floor_multiple": 4.0,
                "basis_evidence": {
                    "run_id": "r-basis-mixed",
                    "data_tier": "toy",
                    "shapes": {"residual": [3], "mlp_out": [3]},
                    "dtypes": {"residual": "float32", "mlp_out": "bfloat16"},
                },
            },
            cell={"data_tier": "toy"},
            ours_arrays=ours,
            actual_dtypes=actual_dt,
            array_key="residual",
        )
        assert ok_res["verdict"] is None

        ok_bf = evaluate_g11_cell_tolerances(
            store,
            use={"id": "u1", "judgement_id": SCAFFOLD_USE_JUDGEMENT},
            tol={
                "id": "tol_bf16",
                "dtype": "bfloat16",
                "atol": 2.0**-7,
                "rtol": 2.0**-7,
                "basis": "decomposition_floor",
                "floor_multiple": 4.0,
                "basis_evidence": {
                    "run_id": "r-basis-mixed",
                    "data_tier": "toy",
                    "shapes": {"residual": [3], "mlp_out": [3]},
                    "dtypes": {"residual": "float32", "mlp_out": "bfloat16"},
                },
            },
            cell={"data_tier": "toy"},
            ours_arrays=ours,
            actual_dtypes=actual_dt,
            array_key="mlp_out",
        )
        assert ok_bf["verdict"] is None

        # Loose tolerance (0.01) on float32 residual MUST fail G11_TOLERANCE_EXCEEDS_FLOOR (bf16 eps never leaks to float32!)
        with pytest.raises(ParityValidationError, match="G11_TOLERANCE_EXCEEDS_FLOOR"):
            evaluate_g11_cell_tolerances(
                store,
                use={"id": "u1", "judgement_id": SCAFFOLD_USE_JUDGEMENT},
                tol={
                    "id": "tol_f32_loose",
                    "dtype": "float32",
                    "atol": 0.01,
                    "rtol": 0.01,
                    "basis": "decomposition_floor",
                    "floor_multiple": 4.0,
                    "basis_evidence": {
                        "run_id": "r-basis-mixed",
                        "data_tier": "toy",
                        "shapes": {"residual": [3], "mlp_out": [3]},
                        "dtypes": {"residual": "float32", "mlp_out": "bfloat16"},
                    },
                },
                cell={"data_tier": "toy"},
                ours_arrays=ours,
                actual_dtypes=actual_dt,
                array_key="residual",
            )


class TestPrecisionQualificationAndG26:
    def _qual_decl(
        self,
        *,
        mode: str = "confirmatory",
        qual_status: str = "qualified",
        include_baseline_cell: bool = True,
        pooling_rule: str = "all_runs",
        corpus_sha: str | None = None,
        max_rtol: float = 0.05,
    ) -> dict[str, Any]:
        uses = [
            {
                "id": "u_bf16",
                "purpose": "reduced precision block",
                "output_type": "logits",
                "quantity": "logits",
                "parity_kind": "within_tolerance",
                "metric": {
                    "id": "within_tolerance",
                    "impl": "bathos.parity.metrics:compare_within_tolerance",
                },
                **({"min_n": 2} if pooling_rule == "per_input" else {}),
                "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                "tensor_dtypes": {"y": "bfloat16"},
            },
            {
                "id": "u_f32_base",
                "purpose": "baseline",
                "output_type": "logits",
                "quantity": "logits",
                "parity_kind": "within_tolerance",
                "metric": {
                    "id": "within_tolerance",
                    "impl": "bathos.parity.metrics:compare_within_tolerance",
                },
                **({"min_n": 2} if pooling_rule == "per_input" else {}),
                "judgement_id": SCAFFOLD_USE_JUDGEMENT,
                "negative_control": {"kind": "corrupt", "impl": "nc.py", "expect": "fail"},
                "tensor_dtypes": {"y": "float32"},
            },
        ]
        comp = {
            "id": "model",
            "kind": "model",
            "parent": "",
            "seam": {"adapter": "python_callable", "locator": "demo.pkg:run"},
            "precision_partition": {
                "target_dtype": "bfloat16",
                "rationale": "bf16 MLP",
            },
            "precision_qualification": {
                "baseline_use_id": "u_f32_base",
                "max_output_degradation_rtol": max_rtol,
                "max_output_degradation_atol": 1e-4,
                "qualification_status": qual_status,
            },
        }
        cell_plan: list[dict[str, Any]] = [
            {
                "use_id": "u_bf16",
                "component_id": "model",
                "knob_setting": {},
                "axis_value": "default",
                "data_tier": "smoke",
                "pairing": "fixture",
                "pooling_rule": pooling_rule,
                "tolerance_id": "tol_bf16",
                **({"corpus_sha256": corpus_sha} if corpus_sha else {}),
            }
        ]
        if include_baseline_cell:
            cell_plan.append(
                {
                    "use_id": "u_f32_base",
                    "component_id": "model",
                    "knob_setting": {},
                    "axis_value": "default",
                    "data_tier": "smoke",
                    "pairing": "fixture",
                    "pooling_rule": pooling_rule,
                    "tolerance_id": "tol_f32",
                    **({"corpus_sha256": corpus_sha} if corpus_sha else {}),
                }
            )
        tols = [
            {
                "id": "tol_bf16",
                "dtype": "bfloat16",
                "applies_to": ["model"],
                "atol": 1e-2,
                "rtol": 1e-2,
                "basis": "owner_stated",
                "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
            },
            {
                "id": "tol_f32",
                "dtype": "float32",
                "applies_to": ["model"],
                "atol": 1e-4,
                "rtol": 1e-4,
                "basis": "owner_stated",
                "judgement_id": SCAFFOLD_TOLERANCE_JUDGEMENT,
            },
        ]
        return _make_base_decl_dict(
            record_id="qual-4130-v1",
            mode=mode,
            uses=uses,
            components=[comp],
            tolerances=tols,
            cell_plan=cell_plan,
        )

    def test_qualification_unqualified_missing_pass_and_multi_manifest_fail(
        self, tmp_path: Path
    ) -> None:
        inp_sha = hashlib.sha256(b"inp_q").hexdigest()
        cid_low = compute_cell_id("model", "u_bf16", {}, "default", "smoke", "fixture")
        cid_base = compute_cell_id("model", "u_f32_base", {}, "default", "smoke", "fixture")

        # 1. Confirmatory unqualified -> fail precision_partition_unqualified
        d_unq = self._qual_decl(mode="confirmatory", qual_status="unqualified")
        dp1, cat1, st1 = _setup_declared_record(tmp_path / "c_unq", d_unq)
        bf_ok = _bf16_raw([1.0, 2.0])
        f32_ok = np.array([1.0, 2.0], dtype=np.float32)
        _record_run(cat1, "r_low1", decl_path=dp1)
        _record_run(cat1, "r_base1", decl_path=dp1)
        write_cell_evidence(
            store=st1,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low1",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_ok},
            reference_arrays={"y": bf_ok},
            compared_calls=matching_both_sides({"y": bf_ok}, {"y": bf_ok}),
        )
        write_cell_evidence(
            store=st1,
            record_id="qual-4130-v1",
            cell_id=cid_base,
            run_id="r_base1",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": f32_ok},
            reference_arrays={"y": f32_ok},
            compared_calls=matching_both_sides({"y": f32_ok}, {"y": f32_ok}),
        )
        g_unq = grade_parity_record(
            dp1,
            parity_store=st1.root,
            catalog_dir=cat1,
            evidence_run_ids=["r_low1", "r_base1"],
            track_run=False,
        )
        c_unq = next(c for c in g_unq.result["cells"] if c["cell_id"] == cid_low)
        assert c_unq["verdict"] == "fail"
        assert "precision_partition_unqualified" in c_unq["flags"]
        # Report rendering complies with ReportLintError
        _, rep = build_parity_report(
            g_unq.result_path,
            decl_path=dp1,
            parity_store=st1.root,
            catalog_dir=cat1,
            evidence_run_ids=["r_low1", "r_base1"],
        )
        report_txt = render_report_markdown(rep)
        assert (
            lint_rendered_text(
                report_txt,
                checks_pending=bool(rep.get("checks_pending")),
            )
            == []
        )

        # 2. Exploratory unqualified -> passes & stores in precision_evidence (not flags)
        d_exp = self._qual_decl(mode="exploratory", qual_status="unqualified")
        dp2, cat2, st2 = _setup_declared_record(tmp_path / "c_exp", d_exp)
        _record_run(cat2, "r_low2", decl_path=dp2)
        _record_run(cat2, "r_base2", decl_path=dp2)
        write_cell_evidence(
            store=st2,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low2",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_ok},
            reference_arrays={"y": bf_ok},
            compared_calls=matching_both_sides({"y": bf_ok}, {"y": bf_ok}),
        )
        write_cell_evidence(
            store=st2,
            record_id="qual-4130-v1",
            cell_id=cid_base,
            run_id="r_base2",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": f32_ok},
            reference_arrays={"y": f32_ok},
            compared_calls=matching_both_sides({"y": f32_ok}, {"y": f32_ok}),
        )
        g_exp = grade_parity_record(
            dp2,
            parity_store=st2.root,
            catalog_dir=cat2,
            evidence_run_ids=["r_low2", "r_base2"],
            track_run=False,
        )
        c_exp = next(c for c in g_exp.result["cells"] if c["cell_id"] == cid_low)
        assert c_exp["verdict"] == "pass"
        assert c_exp["flags"] == []
        assert c_exp["precision_evidence"]["qualification_status"] == "unqualified"

        # 3. Missing baseline cell -> fail precision_qualification_missing
        d_miss = self._qual_decl(
            mode="confirmatory", qual_status="qualified", include_baseline_cell=False
        )
        dp3, cat3, st3 = _setup_declared_record(tmp_path / "c_miss", d_miss)
        _record_run(cat3, "r_low3", decl_path=dp3)
        write_cell_evidence(
            store=st3,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low3",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_ok},
            reference_arrays={"y": bf_ok},
            compared_calls=matching_both_sides({"y": bf_ok}, {"y": bf_ok}),
        )
        g_miss = grade_parity_record(
            dp3,
            parity_store=st3.root,
            catalog_dir=cat3,
            evidence_run_ids=["r_low3"],
            track_run=False,
        )
        c_miss = next(c for c in g_miss.result["cells"] if c["cell_id"] == cid_low)
        assert c_miss["verdict"] == "fail"
        assert "precision_qualification_missing" in c_miss["flags"]

        # 4. Multi-manifest qualification (Challenger Advisory): run 1 passes, run 2 degrades -> fails!
        d_multi = self._qual_decl(mode="confirmatory", qual_status="qualified", max_rtol=0.05)
        dp4, cat4, st4 = _setup_declared_record(tmp_path / "c_multi", d_multi)
        bf_degraded = _bf16_raw([1.0, 2.5])  # 25% diff from 2.0 > 0.05
        base_now = datetime.now(UTC)
        _record_run(
            cat4, "r_low4_a", ts=(base_now + timedelta(minutes=3)).isoformat(), decl_path=dp4
        )
        _record_run(
            cat4, "r_low4_b", ts=(base_now + timedelta(minutes=4)).isoformat(), decl_path=dp4
        )
        _record_run(
            cat4, "r_base4", ts=(base_now + timedelta(minutes=5)).isoformat(), decl_path=dp4
        )
        write_cell_evidence(
            store=st4,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low4_a",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_ok},
            reference_arrays={"y": bf_ok},
            compared_calls=matching_both_sides({"y": bf_ok}, {"y": bf_ok}),
        )
        write_cell_evidence(
            store=st4,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low4_b",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_degraded},
            reference_arrays={"y": bf_degraded},
            compared_calls=matching_both_sides({"y": bf_degraded}, {"y": bf_degraded}),
        )
        write_cell_evidence(
            store=st4,
            record_id="qual-4130-v1",
            cell_id=cid_base,
            run_id="r_base4",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": f32_ok},
            reference_arrays={"y": f32_ok},
            compared_calls=matching_both_sides({"y": f32_ok}, {"y": f32_ok}),
        )
        # Note: pass run_b first and run_a later in timestamp? Wait - run_a is earlier, run_b is later; also test reverse timestamp where run_b is earlier and run_a (latest!) passes!
        _record_run(
            cat4,
            "r_low4_late_pass",
            ts=(base_now + timedelta(minutes=6)).isoformat(),
            decl_path=dp4,
        )
        write_cell_evidence(
            store=st4,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_low4_late_pass",
            input_sha256={"ours": [inp_sha], "reference": [inp_sha]},
            ours_arrays={"y": bf_ok},
            reference_arrays={"y": bf_ok},
            compared_calls=matching_both_sides({"y": bf_ok}, {"y": bf_ok}),
        )
        g_multi = grade_parity_record(
            dp4,
            parity_store=st4.root,
            catalog_dir=cat4,
            evidence_run_ids=["r_low4_b", "r_low4_late_pass", "r_base4"],
            track_run=False,
        )
        c_multi = next(c for c in g_multi.result["cells"] if c["cell_id"] == cid_low)
        assert c_multi["verdict"] == "fail"
        assert "precision_qualification_failed" in c_multi["flags"]
        assert c_multi["precision_evidence"]["checked_manifests"] == 2

        # Clean pass when only r_low4_a + r_low4_late_pass are evaluated
        g_pass = grade_parity_record(
            dp4,
            parity_store=st4.root,
            catalog_dir=cat4,
            evidence_run_ids=["r_low4_a", "r_low4_late_pass", "r_base4"],
            track_run=False,
        )
        c_pass = next(c for c in g_pass.result["cells"] if c["cell_id"] == cid_low)
        assert c_pass["verdict"] == "pass"
        assert c_pass["precision_evidence"]["passed"] is True
        assert c_pass["precision_evidence"]["checked_manifests"] == 2

    def test_per_input_qualification_degraded_input_fails(self, tmp_path: Path) -> None:
        st = ParityStore(tmp_path / "store")
        inp1 = hashlib.sha256(b"pi1").hexdigest()
        inp2 = hashlib.sha256(b"pi2").hexdigest()
        csha = store_corpus_list(st, sorted([inp1, inp2]))
        decl = self._qual_decl(
            mode="confirmatory",
            qual_status="qualified",
            pooling_rule="per_input",
            corpus_sha=csha,
            max_rtol=0.05,
        )
        decl_path = tmp_path / "parity.toml"
        decl_path.write_text(_decl_dict_to_toml(decl), encoding="utf-8")
        cat = tmp_path / "catalog"
        cat.mkdir(parents=True, exist_ok=True)
        decl_res = declare_parity_record(
            decl_path,
            parity_store=st.root,
            repo_root=Path(__file__).resolve().parents[1],
        )
        for u in decl["use"]:
            seed_passing_nc(
                st,
                cat,
                "qual-4130-v1",
                u["id"],
                nc_run_id=f"nc_{u['id']}",
                decl_sha=decl_res.declaration_sha256,
            )

        cid_low = compute_cell_id("model", "u_bf16", {}, "default", "smoke", "fixture")
        cid_base = compute_cell_id("model", "u_f32_base", {}, "default", "smoke", "fixture")
        bf_ok = _bf16_raw([1.0, 2.0])
        bf_bad = _bf16_raw([1.0, 3.0])  # 50% off from 2.0
        f32_ok = np.array([1.0, 2.0], dtype=np.float32)

        _record_run(cat, "r_pi_low", decl_path=decl_path)
        _record_run(cat, "r_pi_base", decl_path=decl_path)
        write_cell_evidence(
            store=st,
            record_id="qual-4130-v1",
            cell_id=cid_low,
            run_id="r_pi_low",
            input_sha256={"ours": [inp1, inp2], "reference": [inp1, inp2]},
            per_input={
                inp1: {
                    "ours": {"status": "accepted", "arrays": {"y": bf_ok}},
                    "reference": {"status": "accepted", "arrays": {"y": bf_ok}},
                },
                inp2: {
                    "ours": {"status": "accepted", "arrays": {"y": bf_bad}},
                    "reference": {"status": "accepted", "arrays": {"y": bf_bad}},
                },
            },
            compared_calls=[
                *[
                    {**r, "input_sha256": inp1}
                    for r in matching_both_sides({"y": bf_ok}, {"y": bf_ok})
                ],
                *[
                    {**r, "input_sha256": inp2}
                    for r in matching_both_sides({"y": bf_bad}, {"y": bf_bad})
                ],
            ],
        )
        write_cell_evidence(
            store=st,
            record_id="qual-4130-v1",
            cell_id=cid_base,
            run_id="r_pi_base",
            input_sha256={"ours": [inp1, inp2], "reference": [inp1, inp2]},
            per_input={
                inp1: {
                    "ours": {"status": "accepted", "arrays": {"y": f32_ok}},
                    "reference": {"status": "accepted", "arrays": {"y": f32_ok}},
                },
                inp2: {
                    "ours": {"status": "accepted", "arrays": {"y": f32_ok}},
                    "reference": {"status": "accepted", "arrays": {"y": f32_ok}},
                },
            },
            compared_calls=[
                *[
                    {**r, "input_sha256": inp1}
                    for r in matching_both_sides({"y": f32_ok}, {"y": f32_ok})
                ],
                *[
                    {**r, "input_sha256": inp2}
                    for r in matching_both_sides({"y": f32_ok}, {"y": f32_ok})
                ],
            ],
        )
        g = grade_parity_record(
            decl_path,
            parity_store=st.root,
            catalog_dir=cat,
            evidence_run_ids=["r_pi_low", "r_pi_base"],
            track_run=False,
        )
        c_low = next(c for c in g.result["cells"] if c["cell_id"] == cid_low)
        assert c_low["verdict"] == "fail"
        assert "precision_qualification_failed" in c_low["flags"]

    def test_g26_amendments_for_tensor_dtypes_and_component_precision(self) -> None:
        base_decl = _make_base_decl_dict()
        base_decl["use"][0]["tensor_dtypes"] = {"y": "bfloat16"}
        base_decl["use"][0]["allow_higher_precision_cast"] = False
        base_decl["use"][0]["strict_tensor_keys"] = True
        base_decl["component"][0]["precision_partition"] = {
            "target_dtype": "bfloat16",
            "preserve_dtypes": {"res": "float32"},
            "rationale": "bf16",
        }
        base_decl["component"][0]["precision_qualification"] = {
            "baseline_use_id": "u_base",
            "max_output_degradation_rtol": 0.01,
            "qualification_status": "unqualified",
        }

        # No diff when identical (even with friendly alias)
        same_decl = json.loads(json.dumps(base_decl))
        same_decl["use"][0]["tensor_dtypes"] = {"y": "bf16"}
        assert classify_declaration_diff(base_decl, same_decl) == []

        # Mutate tensor_dtypes, allow_higher_precision_cast, strict_tensor_keys, precision_partition, precision_qualification
        edited = json.loads(json.dumps(base_decl))
        edited["use"][0]["tensor_dtypes"] = {"y": "float32"}
        edited["use"][0]["allow_higher_precision_cast"] = True
        edited["use"][0]["strict_tensor_keys"] = False
        edited["component"][0]["precision_partition"]["target_dtype"] = "float16"
        edited["component"][0]["precision_qualification"]["max_output_degradation_rtol"] = 0.05

        entries = classify_declaration_diff(base_decl, edited)
        by_id = {e.entry_id: e for e in entries}
        assert by_id["use:u1.tensor_dtypes"].route is None
        assert by_id["use:u1.allow_higher_precision_cast"].route is None
        assert by_id["use:u1.strict_tensor_keys"].route is None
        assert by_id["component:model.precision_partition"].route is None
        assert by_id["component:model.precision_qualification"].route is None
        cid = compute_cell_id("model", "u1", {}, "default", "smoke", "fixture")
        assert cid in by_id["component:model.precision_partition"].scope_cell_ids
