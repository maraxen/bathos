"""Tests for Wave 3 (#6924): stdlib sealed_dump_writer, duplicate ZIP refusal, floor, and G11."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import warnings
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.exit_shim import MERGED_SCHEMA, file_hash_code_keys, store_loaded_files
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_env import (
    FLAG_TORCH_DEFAULT_DTYPE_ABSENT,
    FLAG_TORCH_DEFAULT_DTYPE_MISMATCH,
    check_cell,
)
from bathos.parity.npy_stdlib import RawArray, decode_npz, encode_npy, encode_npz
from bathos.parity.sealed_dump import (
    SealedDumpError,
    build_dump_digest_manifest,
    compute_sealed_dump_floor,
    ingest_sealed_dump,
    ingest_sealed_dump_dir,
    load_sealed_dump_array,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
    verify_pinned_dump,
)
from bathos.parity.sealed_dump_writer import (
    SEALED_DUMP_SCHEMA,
    SINGLE_CASE_BUNDLE_FILENAME,
    sealed_dump_arm,
    verify_exact_ieee754_widening,
    write_sealed_dump,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_judgements import SCAFFOLD_USE_JUDGEMENT, TEST_REGISTRY_ID, install_declare_seed


def _torch_rt(*, default_dtype: str = "torch.float64", det: bool = True) -> dict[str, Any]:
    return {
        "jax": {"status": "not_applicable"},
        "torch": {
            "status": "captured",
            "fields": {
                "deterministic_algorithms": {"status": "captured", "value": det},
                "deterministic_algorithms_warn_only": {"status": "captured", "value": False},
                "tf32_matmul": {"status": "captured", "value": False},
                "tf32_cudnn": {"status": "captured", "value": False},
                "default_dtype": {"status": "captured", "value": default_dtype},
                "cuda_initialized": {"status": "captured", "value": False},
                "device_kind": {"status": "not_applicable", "reason": "cuda_not_initialised"},
            },
        },
        "numpy": {"status": "not_applicable"},
    }


def _make_duplicate_zip_npz(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, payload in entries:
                zf.writestr(name, payload)
    return buf.getvalue()


class TestStdlibIsolationAndWriter:
    def test_subprocess_stdlib_only_import_and_write(self, tmp_path: Path) -> None:
        """Import and execute sealed_dump_writer in python -I with non-stdlib modules blocked."""
        src_dir = Path(__file__).resolve().parent.parent / "src"
        store_dir = tmp_path / "writer_store"
        out_dir = tmp_path / "exported_dump"
        script_file = tmp_path / "producer_oracle.py"
        script_file.write_text("# dummy producer\n", encoding="utf-8")

        code = f"""
import json
import sys
from pathlib import Path

BLOCKED = ("numpy", "jax", "torch", "pyarrow", "pydantic", "duckdb", "cisternal")

class BlockThirdParty:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top in BLOCKED:
            raise ImportError(f"blocked {{fullname}} in stdlib isolation test")
        return None

sys.meta_path.insert(0, BlockThirdParty())
sys.path.insert(0, {str(src_dir)!r})

import bathos.parity.sealed_dump_writer as sdw
from bathos.parity.npy_stdlib import RawArray

for mod in BLOCKED:
    assert mod not in sys.modules, f"unexpected third-party module loaded: {{mod}}"

with sdw.sealed_dump_arm("f32", frameworks=["none"]) as arm_f32:
    x_f32 = RawArray.from_sequence([1.0, -2.5], dtype="<f4")
    y_f32 = RawArray.from_sequence([3.0, 4.0], dtype="<f4")

with sdw.sealed_dump_arm("f64", frameworks=["none"]) as arm_f64:
    x_f64 = RawArray.from_sequence([1.0, -2.5], dtype="<f8")
    y_f64 = RawArray.from_sequence([3.0, 4.000001], dtype="<f8")

res = sdw.write_sealed_dump(
    store=Path({str(store_dir)!r}),
    upstream_repo="org/prodit-oracle",
    upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
    producer_script=Path({str(script_file)!r}),
    producer_run_id="run-oracle-9c12",
    cases={{
        "case_01": {{
            "f32_x": x_f32,
            "f64_x": x_f64,
            "f32_out": y_f32,
            "f64_out": y_f64,
        }}
    }},
    arm_runtimes={{"f32": arm_f32, "f64": arm_f64}},
    input_pairs=[{{"case": "case_01", "lower_key": "f32_x", "higher_key": "f64_x"}}],
    out_dir=Path({str(out_dir)!r}),
)
for mod in BLOCKED:
    assert mod not in sys.modules, f"unexpected third-party module loaded after write: {{mod}}"
print(json.dumps({{"dump_sha256": res.dump_sha256, "producer_digest": res.manifest["producer"]["producer_digest"]}}))
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        dump_sha = info["dump_sha256"]

        # Ingest exported directory into a fresh store and verify end-to-end
        fresh_store = ParityStore(tmp_path / "fresh_store")
        ingested = ingest_sealed_dump_dir(out_dir, expected_sha256=dump_sha, store=fresh_store)
        assert ingested["schema_version"] == SEALED_DUMP_SCHEMA
        assert ingested["producer"]["producer_digest"] == info["producer_digest"]
        assert "producer_key" not in json.dumps(ingested)

        loaded = load_sealed_dump_arrays(fresh_store, dump_sha)
        assert set(loaded.keys()) == {"case_01/f32_x", "case_01/f64_x", "case_01/f32_out", "case_01/f64_out"}
        np.testing.assert_allclose(loaded["case_01/f64_out"], np.array([3.0, 4.000001], dtype=np.float64))

        floor = compute_sealed_dump_floor(fresh_store, dump_sha, case="case_01")
        assert floor["floor_atol"] == pytest.approx(1e-6, rel=1e-5)

        findings = check_cell(
            usable_manifests=[
                {
                    "run_id": "r1",
                    "ours_arrays": {"out": {"dtype": "<f8", "shape": [2]}},
                    "compared_calls": [
                        {
                            "side": "ours",
                            "runtime": {"numpy": {"status": "not_applicable"}},
                            "runtime_complete": True,
                        }
                    ],
                }
            ],
            runs_by_id={
                "r1": Run(
                    id="r1",
                    project_slug="proj",
                    command="bth run x.py",
                    argv=["bth", "run", "x.py"],
                    git_hash="a" * 40,
                    git_branch="main",
                    git_dirty=False,
                    git_provenance_source="git",
                    env_completeness="complete",
                )
            },
            store_root=fresh_store.root,
            declaration={
                "environment": {"frameworks": {"ours": [], "reference": []}},
                "tolerance": [
                    {"id": "t64", "dtype": "float64", "applies_to": ["model"], "atol": 1e-4, "rtol": 1e-4}
                ],
            },
            ref_kind="sealed_dump",
            pairing="fixture",
            plan_cell={
                "component_id": "model",
                "knob_setting": {},
                "tolerance_id": "t64",
                "reference_members": {"out": "case_01/f64_out"},
            },
            declared_kind="within_tolerance",
            dump_sha256=dump_sha,
        )
        assert findings.g07_flags == []


class TestDuplicateZipMemberRefusal:
    def test_decode_npz_and_sealed_dump_reject_duplicate_zip_members(self, tmp_path: Path) -> None:
        a1 = encode_npy(np.array([1.0], dtype=np.float32))
        a2 = encode_npy(np.array([2.0], dtype=np.float32))

        dup_exact = _make_duplicate_zip_npz([("scores.npy", a1), ("scores.npy", a2)])
        with pytest.raises(ValueError, match="Duplicate ZIP member"):
            decode_npz(dup_exact)

        dup_norm = _make_duplicate_zip_npz([("scores", a1), ("scores.npy", a2)])
        with pytest.raises(ValueError, match="Duplicate array member key"):
            decode_npz(dup_norm)

        for bad_bytes in (dup_exact, dup_norm):
            sha = hashlib.sha256(bad_bytes).hexdigest()
            with pytest.raises(SealedDumpError, match="Duplicate"):
                build_dump_digest_manifest(bad_bytes, expected_sha256=sha)

            store = ParityStore(tmp_path / f"store_{sha[:8]}")
            store.put_bytes(bad_bytes)
            with pytest.raises(SealedDumpError, match="Duplicate"):
                load_sealed_dump_arrays(store, sha)
            with pytest.raises(SealedDumpError, match="Duplicate"):
                load_sealed_dump_manifest(store, sha)

            dump_file = tmp_path / f"dup_{sha[:8]}.npz"
            dump_file.write_bytes(bad_bytes)
            pinned = tmp_path / f"pinned_{sha[:8]}.json"
            pinned.write_text(json.dumps({"oracle": sha}), encoding="utf-8")
            with pytest.raises(SealedDumpError, match="Duplicate"):
                verify_pinned_dump(dump_file, pinned, "oracle")
            with pytest.raises(SealedDumpError, match="Duplicate"):
                ingest_sealed_dump(dump_file, expected_sha256=sha, store=store, stem="oracle")


class TestIEEE754WideningAndWriterContracts:
    def test_verify_exact_ieee754_widening_valid_and_ncs(self) -> None:
        vals_f32 = np.array([0.0, -0.0, 1.5, float("nan"), float("inf"), float("-inf")], dtype=np.float32)
        vals_f64 = vals_f32.astype(np.float64)
        verify_exact_ieee754_widening(vals_f32, vals_f64, label="f32->f64")

        vals_f16 = np.array([0.0, -0.0, 2.25, float("nan")], dtype=np.float16)
        verify_exact_ieee754_widening(vals_f16, vals_f16.astype(np.float32), label="f16->f32")
        verify_exact_ieee754_widening(vals_f16, vals_f16.astype(np.float64), label="f16->f64")

        # -0.0 vs +0.0 mismatch
        bad_sign = vals_f64.copy()
        bad_sign[1] = 0.0
        with pytest.raises(SealedDumpError, match="index 1"):
            verify_exact_ieee754_widening(vals_f32, bad_sign, label="sign_check")

        # NaN vs finite mismatch
        bad_nan = vals_f64.copy()
        bad_nan[3] = 0.0
        with pytest.raises(SealedDumpError, match="index 3"):
            verify_exact_ieee754_widening(vals_f32, bad_nan, label="nan_check")

        # Unquantized 0.1 difference
        low_01 = np.array([0.1], dtype=np.float32)
        high_01 = np.array([0.1], dtype=np.float64)
        with pytest.raises(SealedDumpError, match="unquant_01"):
            verify_exact_ieee754_widening(low_01, high_01, label="unquant_01")

        # Shape mismatch, empty, invalid pair, unsupported bfloat16
        with pytest.raises(SealedDumpError, match="Shape mismatch"):
            verify_exact_ieee754_widening(np.array([1.0], dtype=np.float32), np.array([1.0, 2.0], dtype=np.float64))
        with pytest.raises(SealedDumpError, match="Empty array"):
            verify_exact_ieee754_widening(np.array([], dtype=np.float32), np.array([], dtype=np.float64))
        with pytest.raises(SealedDumpError, match="Invalid widening dtype pair"):
            verify_exact_ieee754_widening(np.array([1.0], dtype=np.float64), np.array([1.0], dtype=np.float32))
        with pytest.raises(SealedDumpError, match="Unsupported"):
            verify_exact_ieee754_widening(
                RawArray(dtype="<f4", shape=(1,), data=b"\x00\x00\x80\x3f"),
                ("bfloat16", (1,), b"\x80\x3f"),
            )

    def test_writer_validation_guards_and_write_time_6925(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script_p = tmp_path / "gen.py"
        script_p.write_text("print('ok')\n", encoding="utf-8")
        store = ParityStore(tmp_path / "store")
        x32 = np.array([0.5, -1.0], dtype=np.float32)
        x64 = x32.astype(np.float64)

        common = dict(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
        )

        # Exactly one of arrays/cases
        with pytest.raises(SealedDumpError):
            write_sealed_dump(**common)
        with pytest.raises(SealedDumpError):
            write_sealed_dump(**common, arrays={"a": x32}, cases={"c1": {"a": x32}})

        # Key safety & .npy collision
        for bad_key in ("../escape", "sub/dir", ".hidden", "has space", "a\\b", ""):
            with pytest.raises(SealedDumpError):
                write_sealed_dump(**common, arrays={bad_key: x32})
        with pytest.raises(SealedDumpError, match="Duplicate array key"):
            write_sealed_dump(**common, arrays={"a": x32, "a.npy": x32})

        # Placeholder commits, weights, run_ids
        with pytest.raises(SealedDumpError):
            write_sealed_dump(
                store=store,
                upstream_repo="org/prodit",
                upstream_commit="0" * 40,
                producer_script=script_p,
                arrays={"a": x32},
            )
        with pytest.raises(SealedDumpError):
            write_sealed_dump(**common, arrays={"a": x32}, weights_sha256="1234" * 16)
        for bad_rid in ("run_0000", "pending-1", "synthetic"):
            with pytest.raises(SealedDumpError):
                write_sealed_dump(**common, arrays={"a": x32}, producer_run_id=bad_rid)

        # BTH_CHILD_RUN_ID takes precedence over BTH_RUN_ID
        monkeypatch.setenv("BTH_RUN_ID", "parent_run_9c12")
        monkeypatch.setenv("BTH_CHILD_RUN_ID", "child_run_8b14")
        res_env = write_sealed_dump(**common, arrays={"a": x32})
        assert res_env.manifest["producer"]["producer_run_id"] == "child_run_8b14"
        assert res_env.manifest["cases"]["arrays"]["bundle_filename"] == SINGLE_CASE_BUNDLE_FILENAME

        # Write-time #6925 guard on float64 torch arm
        with pytest.raises(SealedDumpError, match="Write-time #6925 guard"):
            write_sealed_dump(
                **common,
                arrays={"f32_x": x32, "f64_x": x64},
                arm_runtimes={"fp64": _torch_rt(default_dtype="torch.float32")},
                input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
            )

        # Empty input_pairs cannot claim quantized_to_lower_arm; non-empty cannot claim single_arm
        with pytest.raises(SealedDumpError):
            write_sealed_dump(**common, arrays={"a": x32}, input_quantization="quantized_to_lower_arm")
        with pytest.raises(SealedDumpError):
            write_sealed_dump(
                **common,
                arrays={"f32_x": x32, "f64_x": x64},
                input_quantization="single_arm",
                input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
            )


class TestFloorAndEndToEndGrader:
    def test_compute_floor_refusals_and_exact_formulas(self, tmp_path: Path) -> None:
        script_p = tmp_path / "gen.py"
        script_p.write_text("print('ok')\n", encoding="utf-8")
        store = ParityStore(tmp_path / "store")

        # 1. Legacy raw .npz refused
        legacy_bytes = encode_npz({"f32_out": np.array([1.0], dtype=np.float32)})
        legacy_sha = store.put_bytes(legacy_bytes)
        with pytest.raises(SealedDumpError, match="legacy_npz_unverified_input_quantization"):
            compute_sealed_dump_floor(store, legacy_sha)

        # 2. unquantized_distinct & single_arm refused
        x32 = np.array([0.1, 1.0], dtype=np.float32)
        x64 = np.array([0.1, 1.0], dtype=np.float64)
        res_unq = write_sealed_dump(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={"f32_x": x32, "f64_x": x64, "f32_y": x32, "f64_y": x64},
            input_quantization="unquantized_distinct",
            input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
        )
        with pytest.raises(SealedDumpError, match="input_quantization_confounded"):
            compute_sealed_dump_floor(store, res_unq.dump_sha256)

        res_single = write_sealed_dump(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={"scores": x32},
        )
        with pytest.raises(SealedDumpError, match="input_quantization_confounded"):
            compute_sealed_dump_floor(store, res_single.dump_sha256)

        # 3. Exact floor formula with near-zero element masking (prevents floor_rtol blowup)
        qx32 = np.array([1.0, 2.0], dtype=np.float32)
        qx64 = qx32.astype(np.float64)
        out32 = np.array([1e-12, 10.0], dtype=np.float32)
        out64 = np.array([1e-13, 10.0 + 1e-5], dtype=np.float64)
        res_ok = write_sealed_dump(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={"f32_x": qx32, "f64_x": qx64, "f32_out": out32, "f64_out": out64},
            input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
        )
        floor = compute_sealed_dump_floor(store, res_ok.dump_sha256)
        expected_atol = float(np.max(np.abs(out32.astype(np.float64) - out64)))
        expected_rtol = float(abs(float(out32[1]) - float(out64[1])) / abs(float(out64[1])))
        assert floor["floor_atol"] == pytest.approx(expected_atol, rel=1e-12)
        assert floor["floor_rtol"] == pytest.approx(expected_rtol, rel=1e-12)
        assert floor["per_tensor"]["out"]["significant_elements"] == 1

        # 4. Unpaired output raises SealedDumpError
        res_unpaired = write_sealed_dump(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={"f32_x": qx32, "f64_x": qx64, "f32_only": out32},
            input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
        )
        with pytest.raises(SealedDumpError, match="Unpaired arm output"):
            compute_sealed_dump_floor(store, res_unpaired.dump_sha256)

        # 5. Non-finite output raises SealedDumpError
        res_nan = write_sealed_dump(
            store=store,
            upstream_repo="org/prodit",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={
                "f32_x": qx32,
                "f64_x": qx64,
                "f32_out": np.array([float("nan"), 1.0], dtype=np.float32),
                "f64_out": np.array([float("nan"), 1.0], dtype=np.float64),
            },
            input_pairs=[{"lower_key": "f32_x", "higher_key": "f64_x"}],
        )
        with pytest.raises(SealedDumpError, match="Non-finite"):
            compute_sealed_dump_floor(store, res_nan.dump_sha256)

    def test_end_to_end_multicase_prodit_and_g11_floor_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_declare_seed(monkeypatch, sys.modules[__name__])
        script_p = tmp_path / "dump_goldens.py"
        script_p.write_text("# prodit oracle\n", encoding="utf-8")

        producer_store = ParityStore(tmp_path / "producer_store")
        export_dir = tmp_path / "prodit_export"

        x_in_32 = np.array([0.25, -0.5, 1.25], dtype=np.float32)
        x_in_64 = x_in_32.astype(np.float64)
        out_32 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
        out_64 = np.array([1.0 + 1e-7, 2.0 - 2e-7, 3.0], dtype=np.float64)

        # Stub torch in sys.modules to test sealed_dump_arm outer-wrapper invariant
        class _TorchStub:
            def __init__(self) -> None:
                self._dt = "torch.float32"

            def get_default_dtype(self) -> str:
                return self._dt

            def set_default_dtype(self, dt: str) -> None:
                self._dt = dt

            def are_deterministic_algorithms_enabled(self) -> bool:
                return True

            def is_deterministic_algorithms_warn_only_enabled(self) -> bool:
                return False

            class backends:
                class cuda:
                    class matmul:
                        allow_tf32 = False

                class cudnn:
                    allow_tf32 = False

            class cuda:
                @staticmethod
                def is_initialized() -> bool:
                    return False

        torch_stub = _TorchStub()
        monkeypatch.setitem(sys.modules, "torch", torch_stub)

        with sealed_dump_arm("f32", frameworks=["torch"]) as arm_f32:
            pass
        torch_stub.set_default_dtype("torch.float64")
        try:
            with sealed_dump_arm("f64", frameworks=["torch"]) as arm_f64:
                pass
        finally:
            torch_stub.set_default_dtype("torch.float32")

        write_res = write_sealed_dump(
            store=producer_store,
            upstream_repo="bjing2016/ProDiT",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            producer_run_id="run-prodit-9c12",
            cases={
                "case_03_denoiser_1ubq": {
                    "f32_x": x_in_32,
                    "f64_x": x_in_64,
                    "f32_block_00_out": out_32,
                    "f64_block_00_out": out_64,
                },
                "case_04_head": {
                    "f32_x": x_in_32,
                    "f64_x": x_in_64,
                    "f32_block_00_out": out_32,
                    "f64_block_00_out": out_64,
                },
            },
            arm_runtimes={"f32": arm_f32, "f64": arm_f64},
            input_pairs=[
                {"case": "case_03_denoiser_1ubq", "lower_key": "f32_x", "higher_key": "f64_x"},
                {"case": "case_04_head", "lower_key": "f32_x", "higher_key": "f64_x"},
            ],
            out_dir=export_dir,
        )

        # Verify via verify_pinned_dump & ingest into fresh grading store
        pinned_path = tmp_path / "pinned_dumps.json"
        pinned_path.write_text(json.dumps({"prodit_321m": write_res.dump_sha256}), encoding="utf-8")
        verified = verify_pinned_dump(export_dir, pinned_path, "prodit_321m")
        assert verified.dump_sha256 == write_res.dump_sha256
        assert "case_03_denoiser_1ubq/f64_block_00_out" in verified.member_digests

        grade_store = ParityStore(tmp_path / "grade_store")
        ingest_rec = ingest_sealed_dump(
            export_dir / "sealed_dump.manifest.json",
            expected_sha256=write_res.dump_sha256,
            store=grade_store,
            stem="prodit_321m",
        )
        assert ingest_rec.dump_sha256 == write_res.dump_sha256
        loaded_arr = load_sealed_dump_array(grade_store, write_res.dump_sha256, "case_03_denoiser_1ubq/f64_block_00_out")
        np.testing.assert_array_equal(loaded_arr, out_64)

        # Grade end-to-end with G11 decomposition_floor citing this sealed_dump + G07 torch_default_dtype
        cat_dir = tmp_path / "catalog"
        cat_dir.mkdir()
        from bathos.catalog import write_run
        from bathos.parity.compared_call import compared_call
        from bathos.parity.schema import compute_cell_id

        with compared_call(side="ours", frameworks=[]) as cc:
            cc.call(lambda _x: out_64, 0)
        ours_calls = [dict(cc.records[0])]
        ours_calls[0]["code_key"] = {
            "status": "deferred",
            "provider": "file_hash",
            "source": "loaded_files",
            "package": "ours_pkg",
        }

        def _seed_key(rid: str) -> None:
            mod_file = repo_dir / "ours_mod.py"
            if not mod_file.exists():
                mod_file.write_text("x = 1\n", encoding="utf-8")
            rows = [{"module": "ours_pkg.core", "sha256": hashlib.sha256(mod_file.read_bytes()).hexdigest()}]
            code_keys = file_hash_code_keys(rows, ["ours_pkg"])
            status = store_loaded_files(
                run_id=rid,
                merged={"schema": MERGED_SCHEMA, "modules": rows, "code_keys": code_keys},
                cwd=grade_store.root,
                environ={"BTH_PARITY_STORE": str(grade_store.root)},
            )
            assert status == "stored"

        decl_obj: dict[str, Any] = {
            "parity": {
                "schema_version": "1.0.0",
                "record_id": "prodit-floor-test-v1",
                "prong": "reimplementation",
                "layer_under_test": "model",
                "instrumentation": "instrumented",
                "mode": "confirmatory",
                "badge_min_tier": "toy",
            },
            "implementation": {"name": "ours", "repo": "org/ours", "loads_trained_parameters": False},
            "reference": [
                {
                    "id": "prodit_dump",
                    "role": "comparator",
                    "kind": "sealed_dump",
                    "licence": "MIT",
                    "identity": {
                        "dump_sha256": write_res.dump_sha256,
                        "upstream_commit": "2de7036f1a2b3c4d5e6f",
                        "producer_run_id": "run-prodit-9c12",
                    },
                }
            ],
            "registry": {"registry_id": "9f8e7d6c5b4a3210", "drift_status_max_age_days": 30},
            "use": [
                {
                    "id": "u1",
                    "purpose": "Denoiser block parity check",
                    "output_type": "logits",
                    "quantity": "block output",
                    "parity_kind": "within_tolerance",
                    "metric": {"id": "m1", "impl": "bathos.parity.metrics:compare_within_tolerance"},
                    "negative_control": {"kind": "perturb", "impl": "tests.nc:scale_check", "expect": "fail"},
                    "judgement_id": "jdg_prodit_9c12",
                }
            ],
            "tolerance": [
                {
                    "id": "t_floor",
                    "dtype": "float64",
                    "applies_to": ["block_00"],
                    "atol": 5e-7,
                    "rtol": 3e-7,
                    "basis": "decomposition_floor",
                    "floor_multiple": 4.0,
                    "basis_evidence": {
                        "run_id": "run-prodit-9c12",
                        "data_tier": "toy",
                        "shapes": {"block_00_out": [3]},
                        "dtypes": {"block_00_out": "float64"},
                        "dump_sha256": write_res.dump_sha256,
                        "case": "case_03_denoiser_1ubq",
                    },
                }
            ],
            "cell_plan": [
                {
                    "use_id": "u1",
                    "component_id": "block_00",
                    "knob_setting": {"dtype": "float64"},
                    "axis_value": "1ubq",
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                    "tolerance_id": "t_floor",
                    "reference_members": {"block_00_out": "case_03_denoiser_1ubq/f64_block_00_out"},
                }
            ],
            "environment": {
                "pool_critical": ["torch_default_dtype"],
                "frameworks": {"ours": [], "reference": ["torch"]},
            },
        }

        def _render_decl_toml(*, record_id: str, basis_dump_sha: str) -> str:
            return (
                "[parity]\n"
                'schema_version = "1.0.0"\n'
                f'record_id = "{record_id}"\n'
                'prong = "reimplementation"\n'
                'layer_under_test = "model"\n'
                'instrumentation = "instrumented"\n'
                'mode = "confirmatory"\n'
                'strictness = "inconclusive_blocks"\n'
                "prior_runs = []\n"
                'badge_min_tier = "toy"\n\n'
                "[implementation]\n"
                'name = "ours"\n'
                'repo = "org/ours"\n'
                'licence = "MIT"\n'
                "loads_trained_parameters = false\n\n"
                "[[reference]]\n"
                'id = "prodit_dump"\n'
                'role = "comparator"\n'
                'kind = "sealed_dump"\n'
                'licence = "MIT"\n'
                "[reference.identity]\n"
                f'dump_sha256 = "{write_res.dump_sha256}"\n'
                'upstream_commit = "2de7036f1a2b3c4d5e6f"\n'
                'producer_run_id = "run-prodit-9c12"\n\n'
                "[registry]\n"
                f'registry_id = "{TEST_REGISTRY_ID}"\n'
                "drift_status_max_age_days = 30\n\n"
                "[[use]]\n"
                'id = "u1"\n'
                'purpose = "Denoiser block parity check"\n'
                'output_type = "logits"\n'
                'quantity = "block output"\n'
                'parity_kind = "within_tolerance"\n'
                f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
                "[use.metric]\n"
                'id = "m1"\n'
                'impl = "bathos.parity.metrics:compare_within_tolerance"\n'
                "[use.negative_control]\n"
                'kind = "perturb"\n'
                'impl = "tests.nc:scale_check"\n'
                'expect = "fail"\n\n'
                "[[tolerance]]\n"
                'id = "t_floor"\n'
                'dtype = "float64"\n'
                'applies_to = ["block_00"]\n'
                "atol = 5e-7\n"
                "rtol = 3e-7\n"
                'basis = "decomposition_floor"\n'
                "floor_multiple = 4.0\n"
                "[tolerance.basis_evidence]\n"
                'run_id = "run-prodit-9c12"\n'
                'data_tier = "toy"\n'
                "shapes = { block_00_out = [3] }\n"
                'dtypes = { block_00_out = "float64" }\n'
                f'dump_sha256 = "{basis_dump_sha}"\n'
                'case = "case_03_denoiser_1ubq"\n\n'
                "[[cell_plan]]\n"
                'use_id = "u1"\n'
                'component_id = "block_00"\n'
                'knob_setting = { dtype = "float64" }\n'
                'axis_value = "1ubq"\n'
                'data_tier = "toy"\n'
                'pairing = "fixture"\n'
                'pooling_rule = "all_runs"\n'
                'tolerance_id = "t_floor"\n'
                'reference_members = { block_00_out = "case_03_denoiser_1ubq/f64_block_00_out" }\n\n'
                "[environment]\n"
                'pool_critical = ["torch_default_dtype"]\n'
                'frameworks = { ours = [], reference = ["torch"] }\n'
            )

        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
        (repo_dir / ".bth.toml").write_text('[project]\nslug = "bathos"\n', encoding="utf-8")
        subprocess.run(["git", "add", ".bth.toml"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)

        decl_path = repo_dir / "prodit.parity.bth.toml"
        decl_path.write_text(
            _render_decl_toml(record_id="prodit-floor-test-v1", basis_dump_sha=write_res.dump_sha256),
            encoding="utf-8",
        )
        decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
        declare_parity_record(decl_path, parity_store=grade_store.root)

        run_id = "run-grade-e2e-9c12"
        cell_id = compute_cell_id("block_00", "u1", {"dtype": "float64"}, "1ubq", "toy", "fixture")
        write_run(
            Run(
                id=run_id,
                project_slug="bathos",
                command="bth run eval.py",
                argv=["bth", "run", "eval.py"],
                git_hash="a" * 40,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="git",
                env_completeness="complete",
                status="completed",
                outcome="pass",
                exit_code=0,
                epistemic_class="confirmatory",
                stage_name="validation",
                declaration_blob_sha256=decl_sha,
            ),
            cat_dir,
        )
        _seed_key(run_id)
        seed_passing_nc(
            grade_store.root,
            cat_dir,
            "prodit-floor-test-v1",
            "u1",
            project_slug="bathos",
            array_key="block_00_out",
            ref_arr=out_64,
        )
        write_cell_evidence(
            store=grade_store,
            record_id="prodit-floor-test-v1",
            cell_id=cell_id,
            run_id=run_id,
            ours_arrays={"block_00_out": out_64},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=write_res.dump_sha256,
            reference_dump_keys={"block_00_out": "case_03_denoiser_1ubq/f64_block_00_out"},
            compared_calls=ours_calls,
        )
        graded = grade_parity_record(
            decl_path,
            parity_store=grade_store.root,
            catalog_dir=cat_dir,
            track_run=False,
        )
        assert graded.result["cells"][0]["flags"] == []
        assert graded.result["cells"][0]["verdict"] == "pass"

        # Negative control: G11 decomposition_floor citing a legacy raw .npz fails closed
        legacy_sha = grade_store.put_bytes(encode_npz({"f64_out": out_64}))
        decl_bad_path = repo_dir / "prodit_bad.parity.bth.toml"
        decl_bad_path.write_text(
            _render_decl_toml(record_id="prodit-floor-bad-v1", basis_dump_sha=legacy_sha),
            encoding="utf-8",
        )
        bad_decl_sha = hashlib.sha256(decl_bad_path.read_bytes()).hexdigest()
        declare_parity_record(decl_bad_path, parity_store=grade_store.root)
        write_run(
            Run(
                id="run-grade-bad-9c12",
                project_slug="bathos",
                command="bth run eval.py",
                argv=["bth", "run", "eval.py"],
                git_hash="a" * 40,
                git_branch="main",
                git_dirty=False,
                git_provenance_source="git",
                env_completeness="complete",
                status="completed",
                outcome="pass",
                exit_code=0,
                epistemic_class="confirmatory",
                stage_name="validation",
                declaration_blob_sha256=bad_decl_sha,
            ),
            cat_dir,
        )
        _seed_key("run-grade-bad-9c12")
        seed_passing_nc(
            grade_store.root,
            cat_dir,
            "prodit-floor-bad-v1",
            "u1",
            project_slug="bathos",
            array_key="block_00_out",
            ref_arr=out_64,
        )
        write_cell_evidence(
            store=grade_store,
            record_id="prodit-floor-bad-v1",
            cell_id=cell_id,
            run_id="run-grade-bad-9c12",
            ours_arrays={"block_00_out": out_64},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=write_res.dump_sha256,
            reference_dump_keys={"block_00_out": "case_03_denoiser_1ubq/f64_block_00_out"},
            compared_calls=ours_calls,
        )
        graded_bad = grade_parity_record(
            decl_bad_path,
            parity_store=grade_store.root,
            catalog_dir=cat_dir,
            track_run=False,
        )
        assert graded_bad.result["cells"][0]["verdict"] == "fail"
        assert set(graded_bad.result["cells"][0]["flags"]) >= {
            "basis_insufficient",
            "input_quantization_confounded",
        }

        # G07 check_cell negative control: missing torch default_dtype in single-arm sealed_dump.v1
        res_no_torch = write_sealed_dump(
            store=grade_store,
            upstream_repo="bjing2016/ProDiT",
            upstream_commit="2de7036f1a2b3c4d5e6f",
            producer_script=script_p,
            arrays={"block_00_out": out_64},
            frameworks=["none"],
        )
        findings_no_torch = check_cell(
            usable_manifests=[
                {
                    "run_id": "r",
                    "ours_arrays": {"block_00_out": {"dtype": "<f8", "shape": [3]}},
                    "compared_calls": [{"side": "ours", "runtime": {"numpy": {"status": "not_applicable"}}, "runtime_complete": True}],
                }
            ],
            runs_by_id={
                "r": Run(
                    id="r",
                    project_slug="bathos",
                    command="bth run eval.py",
                    argv=["bth", "run", "eval.py"],
                    git_hash="a" * 40,
                    git_branch="main",
                    git_dirty=False,
                    git_provenance_source="git",
                    env_completeness="complete",
                )
            },
            store_root=grade_store.root,
            declaration=decl_obj,
            ref_kind="sealed_dump",
            pairing="fixture",
            plan_cell=decl_obj["cell_plan"][0],
            declared_kind="within_tolerance",
            dump_sha256=res_no_torch.dump_sha256,
        )
        assert FLAG_TORCH_DEFAULT_DTYPE_ABSENT in findings_no_torch.g07_flags

        # Tampering MANIFEST.sha256 is refused on ingest_sealed_dump_dir
        manifest_sha_p = export_dir / "MANIFEST.sha256"
        manifest_sha_p.write_text(
            manifest_sha_p.read_text(encoding="utf-8").replace(write_res.dump_sha256, "a" * 64),
            encoding="utf-8",
        )
        with pytest.raises(SealedDumpError, match="MANIFEST.sha256"):
            ingest_sealed_dump_dir(export_dir, expected_sha256=write_res.dump_sha256, store=grade_store)
        assert FLAG_TORCH_DEFAULT_DTYPE_MISMATCH != FLAG_TORCH_DEFAULT_DTYPE_ABSENT
