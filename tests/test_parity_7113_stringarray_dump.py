"""Tests for #7113: StringArray (str.utf8) in sealed_dump.v1 & per-input sealed-dump member scoping."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.parity.compared_call import compared_call
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import _evaluate_per_input_manifest, grade_parity_record
from bathos.parity.npy_stdlib import STRING_DTYPE, RawArray, StringArray
from bathos.parity.schema import ParityValidationError, compute_cell_id
from bathos.parity.sealed_dump import (
    SEALED_DUMP_SCHEMA,
    SealedDumpError,
    ingest_sealed_dump_dir,
    load_sealed_dump_array,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
    load_sealed_reference_array,
    load_sealed_reference_arrays,
)
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    TEST_UPSTREAM_COMMIT,
    install_declare_seed,
)


@pytest.fixture(autouse=True)
def _seed_parity_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _init_git_repo(repo_dir: Path, *, slug: str = "demo") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt", ".bth.toml"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _write_terminal_run(cat_dir: Path, decl_path: Path, run_id: str, *, slug: str = "demo") -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug=slug,
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            timestamp=datetime.now(UTC) + timedelta(minutes=1),
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )


def _sealed_per_input_decl_toml(
    *,
    record_id: str,
    dump_sha: str,
    corpus_sha: str,
    parity_kind: str = "bitwise",
    reference_members: dict[str, str] | None = None,
) -> str:
    rm_block = ""
    if reference_members is not None:
        items = ", ".join(f'"{k}" = "{v}"' for k, v in reference_members.items())
        rm_block = f"reference_members = {{ {items} }}\n"
    tol_block = ""
    tol_cell = ""
    if parity_kind == "within_tolerance":
        tol_cell = 'tolerance_id = "t32"\n'
        tol_block = (
            "[[tolerance]]\n"
            'id = "t32"\n'
            'dtype = "float32"\n'
            'applies_to = ["root"]\n'
            "atol = 1e-5\n"
            "rtol = 1e-5\n"
            'basis = "owner_stated"\n'
            f'judgement_id = "{SCAFFOLD_TOLERANCE_JUDGEMENT}"\n\n'
        )
    metric_impl = (
        "bathos.parity.metrics:compare_bitwise"
        if parity_kind == "bitwise"
        else "bathos.parity.metrics:within_tolerance@builtin"
    )
    metric_id = "exact" if parity_kind == "bitwise" else "max_abs_diff"
    return (
        "[parity]\n"
        'schema_version = "1.0.0"\n'
        f'record_id = "{record_id}"\n'
        'prong = "reimplementation"\n'
        'layer_under_test = "module"\n'
        'instrumentation = "instrumented"\n'
        'mode = "confirmatory"\n'
        'strictness = "inconclusive_blocks"\n'
        "prior_runs = []\n"
        'badge_min_tier = "smoke"\n\n'
        "[implementation]\n"
        'name = "demo"\n'
        'repo = "https://github.com/org/demo"\n'
        'licence = "MIT"\n\n'
        "[[reference]]\n"
        'id = "sealed-ref"\n'
        'role = "comparator"\n'
        'kind = "sealed_dump"\n'
        f'identity = {{ dump_sha256 = "{dump_sha}", producer_run_id = "run-prod-gaff2", upstream_commit = "{TEST_UPSTREAM_COMMIT}" }}\n'
        'licence = "MIT"\n\n'
        "[registry]\n"
        f'registry_id = "{TEST_REGISTRY_ID}"\n'
        "drift_status_max_age_days = 30\n\n"
        "[environment]\n"
        "pool_critical = []\n"
        'frameworks = { ours = [], reference = [] }\n\n'
        "[provenance]\n"
        f'registry_id = "{TEST_REGISTRY_ID}"\n'
        f'judgement_ids = ["{SCAFFOLD_USE_JUDGEMENT}"]\n\n'
        "[[component]]\n"
        'id = "root"\n'
        'kind = "module"\n'
        'parent = ""\n'
        'seam = { adapter = "gaff2", locator = "atom_types" }\n'
        'description = "GAFF2 atom typing"\n\n'
        "[[use]]\n"
        'id = "u1"\n'
        'purpose = "atom type assignment"\n'
        'output_type = "other:atom_types"\n'
        'quantity = "atom_types"\n'
        f'parity_kind = "{parity_kind}"\n'
        "min_n = 1\n"
        'independent_unit = "molecule"\n'
        f'metric = {{ id = "{metric_id}", impl = "{metric_impl}" }}\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        'negative_control = { kind = "mutant", impl = "m.py::m@c4e8a1b93f27", expect = "fail" }\n'
        'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }\n\n'
        + tol_block
        + "[[cell_plan]]\n"
        'component_id = "root"\n'
        'use_id = "u1"\n'
        'knob_setting = { k = 1 }\n'
        'axis_value = { len = 4 }\n'
        'data_tier = "smoke"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "per_input"\n'
        f'corpus_sha256 = "{corpus_sha}"\n'
        + tol_cell
        + rm_block
    )


def _per_input_ours_calls(per_input_arrays: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    def _entry_ours(x: Any) -> Any:
        return x

    records: list[dict[str, Any]] = []
    for inp_sha in sorted(per_input_arrays):
        arrs = per_input_arrays[inp_sha]
        with compared_call(side="ours", frameworks=["none"]) as cc_o:
            arg_o = next(iter(arrs.values())) if len(arrs) == 1 else dict(arrs)
            cc_o.call(_entry_ours, arg_o)
        rec = dict(cc_o.records[0])
        rec["input_sha256"] = inp_sha
        records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Part 1: StringArray (str.utf8) & NumPy <U/|S in sealed_dump.v1
# ---------------------------------------------------------------------------


class TestSealedDumpStringArray:
    def test_python_isolated_stdlib_only_write_and_roundtrip_canonical_digest(self, tmp_path: Path) -> None:
        """sealed_dump_writer writes StringArray (str.utf8) under python -I without numpy, matching WP59 digests."""
        src_dir = Path(__file__).resolve().parent.parent / "src"
        store_dir = tmp_path / "writer_store"
        out_dir = tmp_path / "exported_dump"
        script_file = tmp_path / "producer_gaff2.py"
        script_file.write_text("# stdlib producer\n", encoding="utf-8")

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
from bathos.parity.npy_stdlib import RawArray, StringArray

for mod in BLOCKED:
    assert mod not in sys.modules, f"unexpected module at import: {{mod}}"

with sdw.sealed_dump_arm("ref", frameworks=["none"]) as arm_ref:
    sa_1d = StringArray.from_sequence(["c3", "ca", "", "n3", "C\\u03b1"])
    sa_2d = StringArray.from_sequence([["ALA", "GLY"], ["e\\u0301", "\\u00e9"]])
    sa_0d = StringArray.from_sequence("CA")
    scores = RawArray.from_sequence([1.0, 2.5], dtype="<f4")

res = sdw.write_sealed_dump(
    store=Path({str(store_dir)!r}),
    upstream_repo="org/gaff2-oracle",
    upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
    producer_script=Path({str(script_file)!r}),
    producer_run_id="run-gaff2-1",
    cases={{
        "mol_01": {{
            "atom_types": sa_1d,
            "res_grid": sa_2d,
            "scalar_tag": sa_0d,
            "scores": scores,
        }}
    }},
    arm_runtimes={{"ref": arm_ref}},
    out_dir=Path({str(out_dir)!r}),
)
for mod in BLOCKED:
    assert mod not in sys.modules, f"unexpected module after write: {{mod}}"

print(json.dumps({{
    "dump_sha256": res.dump_sha256,
    "members": res.manifest["cases"]["mol_01"]["members"],
    "digests": {{
        "atom_types": sa_1d.canonical_digest(),
        "res_grid": sa_2d.canonical_digest(),
        "scalar_tag": sa_0d.canonical_digest(),
    }},
}}))
"""
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        dump_sha = info["dump_sha256"]
        members = info["members"]

        assert members["atom_types"]["dtype"] == STRING_DTYPE
        assert members["atom_types"]["shape"] == [5]
        assert members["atom_types"]["member_names"] == ["atom_types.offsets.npy", "atom_types.utf8.npy"]
        assert members["atom_types"]["canonical_digest"] == info["digests"]["atom_types"]

        assert members["res_grid"]["dtype"] == STRING_DTYPE
        assert members["res_grid"]["shape"] == [2, 2]
        assert members["res_grid"]["member_names"] == ["res_grid.offsets.npy", "res_grid.utf8.npy"]
        assert members["res_grid"]["canonical_digest"] == info["digests"]["res_grid"]

        assert members["scalar_tag"]["dtype"] == STRING_DTYPE
        assert members["scalar_tag"]["shape"] == []
        assert members["scalar_tag"]["canonical_digest"] == info["digests"]["scalar_tag"]

        assert members["scores"]["dtype"] == "<f4"
        assert members["scores"]["member_name"] == "scores.npy"

        # Verify canonical digest matches WP59 evidence.py exactly
        ev_store = ParityStore(tmp_path / "ev_store")
        sa_1d_local = StringArray.from_sequence(["c3", "ca", "", "n3", "C\u03b1"])
        sa_2d_local = StringArray.from_sequence([["ALA", "GLY"], ["e\u0301", "\u00e9"]])
        sa_0d_local = StringArray.from_sequence("CA")
        _msha, ev_manifest = write_cell_evidence(
            store=ev_store,
            record_id="cmp-rec-v1",
            cell_id="c1",
            run_id="r1",
            ours_arrays={"atom_types": sa_1d_local, "res_grid": sa_2d_local, "scalar_tag": sa_0d_local},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides(
                {"atom_types": sa_1d_local, "res_grid": sa_2d_local, "scalar_tag": sa_0d_local}
            ),
        )
        for k in ("atom_types", "res_grid", "scalar_tag"):
            assert members[k]["canonical_digest"] == ev_manifest["ours_arrays"][k]["canonical_digest"]

        # Ingest exported directory into a fresh store and round-trip via load_sealed_dump_arrays
        fresh_store = ParityStore(tmp_path / "fresh_store")
        ingested = ingest_sealed_dump_dir(out_dir, expected_sha256=dump_sha, store=fresh_store)
        assert ingested["schema_version"] == SEALED_DUMP_SCHEMA
        assert ingested["members"]["mol_01/res_grid"]["member_names"] == [
            "res_grid.offsets.npy",
            "res_grid.utf8.npy",
        ]

        loaded = load_sealed_dump_arrays(fresh_store, dump_sha)
        assert isinstance(loaded["mol_01/atom_types"], StringArray)
        assert loaded["mol_01/atom_types"] == sa_1d_local
        assert isinstance(loaded["mol_01/res_grid"], StringArray)
        assert loaded["mol_01/res_grid"] == sa_2d_local
        assert loaded["mol_01/res_grid"].shape == (2, 2)
        assert isinstance(loaded["mol_01/scalar_tag"], StringArray)
        assert loaded["mol_01/scalar_tag"] == sa_0d_local
        assert loaded["mol_01/scalar_tag"].shape == ()
        assert isinstance(loaded["mol_01/scores"], np.ndarray)
        np.testing.assert_allclose(loaded["mol_01/scores"], np.array([1.0, 2.5], dtype=np.float32))

        assert load_sealed_dump_array(fresh_store, dump_sha, "mol_01/res_grid") == sa_2d_local
        ref_loaded = load_sealed_reference_arrays(fresh_store, recorded_dump_sha256=dump_sha)
        assert ref_loaded["mol_01/atom_types"] == sa_1d_local
        assert load_sealed_reference_array(fresh_store, "mol_01/scalar_tag", recorded_dump_sha256=dump_sha) == sa_0d_local

    def test_numpy_unicode_and_bytes_string_coercion_single_and_multi_case(self, tmp_path: Path) -> None:
        """NumPy <U, >U, |S (including 0D, 2D, and empty shaped arrays) coerce to str.utf8."""
        store = ParityStore(tmp_path / "store")
        script = tmp_path / "prod.py"
        script.write_text("# prod\n", encoding="utf-8")

        u_1d = np.array(["c3", "ca", "n3"], dtype="<U2")
        u_2d = np.array([["ALA", "GLY"], ["", "SER"]], dtype="<U3")
        u_be = np.array(["x", "yz"], dtype=">U2")
        u_0d = np.array("CA", dtype="<U2")
        s_1d = np.array([b"ALA", b"GLY", b""], dtype="|S3")
        u_empty = np.empty((0, 3), dtype="<U3")

        res = write_sealed_dump(
            store=store,
            upstream_repo="org/proxide",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            arrays={
                "u_1d": u_1d,
                "u_2d": u_2d,
                "u_be": u_be,
                "u_0d": u_0d,
                "s_1d": s_1d,
                "u_empty": u_empty,
            },
        )

        loaded = load_sealed_dump_arrays(store, res.dump_sha256)
        assert loaded["u_1d"] == StringArray.from_sequence(["c3", "ca", "n3"])
        assert loaded["u_2d"] == StringArray.from_sequence([["ALA", "GLY"], ["", "SER"]])
        assert loaded["u_be"] == StringArray.from_sequence(["x", "yz"])
        assert loaded["u_0d"] == StringArray.from_sequence("CA")
        assert loaded["s_1d"] == StringArray.from_sequence(["ALA", "GLY", ""])
        assert loaded["u_empty"] == StringArray(shape=(0, 3), values=())
        assert loaded["u_empty"].shape == (0, 3)

        loaded_manifest = load_sealed_dump_manifest(store, res.dump_sha256)
        for key in ("u_1d", "u_2d", "u_be", "u_0d", "s_1d", "u_empty"):
            assert loaded_manifest["members"][key]["dtype"] == STRING_DTYPE
            assert loaded_manifest["members"][key]["canonical_digest"] == loaded[key].canonical_digest()

    def test_nc_string_key_collisions_invalid_bytes_widening_and_tampering(self, tmp_path: Path) -> None:
        store = ParityStore(tmp_path / "store")
        script = tmp_path / "prod.py"
        script.write_text("# prod\n", encoding="utf-8")
        sa = StringArray.from_sequence(["A", "B"])

        # 1. Forbidden .offsets / .utf8 suffixes & collisions
        with pytest.raises(SealedDumpError, match="must not end with"):
            write_sealed_dump(
                store=store,
                upstream_repo="org/proxide",
                upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
                producer_script=script,
                arrays={"atom_types.offsets": sa},
            )
        with pytest.raises(SealedDumpError, match="collides"):
            write_sealed_dump(
                store=store,
                upstream_repo="org/proxide",
                upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
                producer_script=script,
                arrays={"atom_types": sa, "atom_types.utf8": np.array([1, 2], dtype=np.uint8)},
            )

        # 2. Invalid UTF-8 in NumPy |S and embedded NUL in <U refused
        with pytest.raises(SealedDumpError, match="UTF-8|utf-8"):
            write_sealed_dump(
                store=store,
                upstream_repo="org/proxide",
                upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
                producer_script=script,
                arrays={"bad": np.array([b"\xff\xfe"], dtype="|S2")},
            )
        with pytest.raises(SealedDumpError, match="NUL|U\\+0000"):
            write_sealed_dump(
                store=store,
                upstream_repo="org/proxide",
                upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
                producer_script=script,
                arrays={"bad": np.array(["a\x00b"], dtype="<U3")},
            )

        # 3. StringArray refused as quantized_to_lower_arm input pair
        with pytest.raises(SealedDumpError, match="Unsupported array"):
            write_sealed_dump(
                store=store,
                upstream_repo="org/proxide",
                upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
                producer_script=script,
                arrays={"s1": sa, "s2": sa},
                input_quantization="quantized_to_lower_arm",
                input_pairs=[{"lower_key": "s1", "higher_key": "s2"}],
            )

        # 4. Tampered manifest canonical_digest on exported str.utf8 dump fails ingest verification
        out_dir = tmp_path / "tamper_dir"
        res = write_sealed_dump(
            store=store,
            upstream_repo="org/proxide",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            arrays={"atom_types": sa},
            out_dir=out_dir,
        )
        manifest_file = out_dir / "sealed_dump.manifest.json"
        tampered = json.loads(manifest_file.read_text(encoding="utf-8"))
        tampered["cases"]["arrays"]["members"]["atom_types"]["canonical_digest"] = "0" * 64
        tampered_bytes = (json.dumps(tampered, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        manifest_file.write_bytes(tampered_bytes)
        tampered_sha = hashlib.sha256(tampered_bytes).hexdigest()
        with pytest.raises(SealedDumpError, match="canonical_digest mismatch|producer_digest mismatch|MANIFEST"):
            ingest_sealed_dump_dir(out_dir, expected_sha256=tampered_sha, store=ParityStore(tmp_path / "s2"))

        # Check untampered res still loads cleanly
        assert load_sealed_dump_arrays(store, res.dump_sha256)["atom_types"] == sa


# ---------------------------------------------------------------------------
# Part 2: Per-input sealed-dump member scoping in _evaluate_per_input_manifest
# ---------------------------------------------------------------------------


class TestPerInputSealedDumpScoping:
    def _build_corpus_and_dump(
        self, tmp_path: Path, *, key_by_sha: bool = False
    ) -> tuple[Path, Path, Path, str, list[str], str, dict[str, StringArray]]:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "cat"
        init_catalog(cat_dir)
        store = ParityStore(store_dir)

        inp_1 = hashlib.sha256(b"mol-ethanol").hexdigest()
        inp_2 = hashlib.sha256(b"mol-benzene").hexdigest()
        corpus = sorted([inp_1, inp_2])
        csha = store_corpus_list(store, corpus)

        sa_by_inp = {
            inp_1: StringArray.from_sequence(["c3", "c3", "oh", "ho", "h1"]),
            inp_2: StringArray.from_sequence(["ca", "ca", "ca", "ha"]),
        }
        script = tmp_path / "gaff2_oracle.py"
        script.write_text("# oracle\n", encoding="utf-8")

        if key_by_sha:
            cases_payload = {
                inp_1: {
                    "atom_types": sa_by_inp[inp_1],
                    "extra_diag": RawArray.from_sequence([1.0], dtype="<f4"),
                },
                inp_2: {
                    "atom_types": sa_by_inp[inp_2],
                    "extra_diag": RawArray.from_sequence([2.0], dtype="<f4"),
                },
            }
        else:
            cases_payload = {
                "mol_ethanol": {
                    "atom_types": sa_by_inp[inp_1],
                    "extra_diag": RawArray.from_sequence([1.0], dtype="<f4"),
                },
                "mol_benzene": {
                    "atom_types": sa_by_inp[inp_2],
                    "extra_diag": RawArray.from_sequence([2.0], dtype="<f4"),
                },
                "mol_unused": {
                    "atom_types": StringArray.from_sequence(["ow", "hw"]),
                },
            }

        dump_res = write_sealed_dump(
            store=store,
            upstream_repo="org/ambertools-gaff2",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            cases=cases_payload,
        )
        return repo, store_dir, cat_dir, csha, corpus, dump_res.dump_sha256, sa_by_inp

    def test_per_input_sealed_dump_stringarray_bitwise_pass_and_planted_mismatch_fail(
        self, tmp_path: Path
    ) -> None:
        repo, store_dir, cat_dir, csha, corpus, dump_sha, sa_by_inp = self._build_corpus_and_dump(tmp_path)
        inp_1 = hashlib.sha256(b"mol-ethanol").hexdigest()
        inp_2 = hashlib.sha256(b"mol-benzene").hexdigest()
        store = ParityStore(store_dir)

        ref_members = {
            f"{inp_1}/atom_types": "mol_ethanol/atom_types",
            f"{inp_2}/atom_types": "mol_benzene/atom_types",
        }
        decl_path = repo / "gaff2_pass.parity.bth.toml"
        decl_path.write_text(
            _sealed_per_input_decl_toml(
                record_id="gaff2-pass-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members=ref_members,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "fixture")

        # 1. Bitwise match -> PASS
        _write_terminal_run(cat_dir, decl_path, "run-gaff2-pass")
        per_input_ok = {
            inp_sha: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_sha]}}}
            for inp_sha in corpus
        }
        write_cell_evidence(
            store=store,
            record_id="gaff2-pass-v1",
            cell_id=cid,
            run_id="run-gaff2-pass",
            per_input=per_input_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys=ref_members,
            compared_calls=_per_input_ours_calls({k: {"atom_types": sa_by_inp[k]} for k in corpus}),
        )
        wrong = StringArray.from_sequence(["xx", "xx", "xx", "xx"])
        seed_passing_nc(
            store_dir,
            cat_dir,
            "gaff2-pass-v1",
            "u1",
            ours_arr={k: wrong for k in ref_members},
            ref_arr={f"{k}/atom_types": sa_by_inp[k] for k in corpus},
        )
        graded_pass = grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        cell_pass = graded_pass.result["cells"][0]
        assert cell_pass["verdict"] == "pass", cell_pass
        assert cell_pass["achieved_kinds"] == ["bitwise"]
        assert cell_pass["input_counts"] == {
            "total": 2,
            "agreeing": 2,
            "failing": 0,
            "missing": 0,
            "crashed": 0,
            "both_rejected": 0,
        }
        assert cell_pass["per_input_results"][inp_1]["agreed"] is True
        assert cell_pass["per_input_results"][inp_2]["agreed"] is True

        # 2. Planted 1-token string mismatch on inp_2 -> FAIL (kind_shortfall)
        decl_fail = repo / "gaff2_fail.parity.bth.toml"
        decl_fail.write_text(
            _sealed_per_input_decl_toml(
                record_id="gaff2-fail-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members=ref_members,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_fail, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_fail, "run-gaff2-fail")
        bad_sa_2 = StringArray.from_sequence(["ca", "c3", "ca", "ha"])  # planted mismatch at idx 1
        per_input_bad = {
            inp_1: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_1]}}},
            inp_2: {"ours": {"status": "accepted", "arrays": {"atom_types": bad_sa_2}}},
        }
        write_cell_evidence(
            store=store,
            record_id="gaff2-fail-v1",
            cell_id=cid,
            run_id="run-gaff2-fail",
            per_input=per_input_bad,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys=ref_members,
            compared_calls=_per_input_ours_calls(
                {inp_1: {"atom_types": sa_by_inp[inp_1]}, inp_2: {"atom_types": bad_sa_2}}
            ),
        )
        seed_passing_nc(store_dir, cat_dir, "gaff2-fail-v1", "u1", nc_run_id="nc-gaff2-fail", per_input={"a": {"agreed": False}})
        graded_fail = grade_parity_record(decl_fail, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        cell_fail = graded_fail.result["cells"][0]
        assert cell_fail["verdict"] == "fail", cell_fail
        assert cell_fail["flags"] == ["kind_shortfall"]
        assert cell_fail["per_input_results"][inp_1] == {"agreed": True, "status": "agree"}
        assert cell_fail["per_input_results"][inp_2] == {"agreed": False, "status": "disagree"}

    def test_per_input_template_and_sha_keyed_dump_scoping(self, tmp_path: Path) -> None:
        """{input_sha256} template in reference_members scopes each input cleanly."""
        repo, store_dir, cat_dir, csha, corpus, dump_sha, sa_by_inp = self._build_corpus_and_dump(
            tmp_path, key_by_sha=True
        )
        store = ParityStore(store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "fixture")

        decl_tmpl = repo / "gaff2_tmpl.parity.bth.toml"
        decl_tmpl.write_text(
            _sealed_per_input_decl_toml(
                record_id="gaff2-tmpl-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members={"atom_types": "{input_sha256}/atom_types"},
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_tmpl, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_tmpl, "run-gaff2-tmpl")
        write_cell_evidence(
            store=store,
            record_id="gaff2-tmpl-v1",
            cell_id=cid,
            run_id="run-gaff2-tmpl",
            per_input={
                k: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[k]}}}
                for k in corpus
            },
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"atom_types": "{input_sha256}/atom_types"},
            compared_calls=_per_input_ours_calls({k: {"atom_types": sa_by_inp[k]} for k in corpus}),
        )
        seed_passing_nc(
            store_dir,
            cat_dir,
            "gaff2-tmpl-v1",
            "u1",
            ours_arr={"atom_types": StringArray.from_sequence(["xx", "xx", "xx", "xx"])},
            ref_arr={"atom_types": sa_by_inp[corpus[1]]},
        )
        graded = grade_parity_record(decl_tmpl, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert graded.result["cells"][0]["verdict"] == "pass", graded.result["cells"][0]
        assert graded.result["cells"][0]["achieved_kinds"] == ["bitwise"]

        # Auto-scoping without reference_members when dump is keyed by inp_sha and matches single-member ours
        script = tmp_path / "gaff2_exact_sha.py"
        script.write_text("# exact sha\n", encoding="utf-8")
        exact_dump = write_sealed_dump(
            store=store,
            upstream_repo="org/ambertools-gaff2",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            cases={k: {"atom_types": sa_by_inp[k]} for k in corpus},
        )
        decl_auto = repo / "gaff2_auto_sha.parity.bth.toml"
        decl_auto.write_text(
            _sealed_per_input_decl_toml(
                record_id="gaff2-auto-sha-v1",
                dump_sha=exact_dump.dump_sha256,
                corpus_sha=csha,
                reference_members=None,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_auto, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_auto, "run-gaff2-auto")
        write_cell_evidence(
            store=store,
            record_id="gaff2-auto-sha-v1",
            cell_id=cid,
            run_id="run-gaff2-auto",
            per_input={
                k: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[k]}}}
                for k in corpus
            },
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=exact_dump.dump_sha256,
            compared_calls=_per_input_ours_calls({k: {"atom_types": sa_by_inp[k]} for k in corpus}),
        )
        seed_passing_nc(store_dir, cat_dir, "gaff2-auto-sha-v1", "u1", per_input={"a": {"agreed": False}})
        graded_auto = grade_parity_record(decl_auto, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert graded_auto.result["cells"][0]["verdict"] == "pass", graded_auto.result["cells"][0]

        # NC: sha-keyed dump missing one corpus input -> fixture_mismatch
        partial_dump = write_sealed_dump(
            store=store,
            upstream_repo="org/ambertools-gaff2",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            cases={corpus[0]: {"atom_types": sa_by_inp[corpus[0]]}},
        )
        decl_partial = repo / "gaff2_partial_sha.parity.bth.toml"
        decl_partial.write_text(
            _sealed_per_input_decl_toml(
                record_id="gaff2-partial-sha-v1",
                dump_sha=partial_dump.dump_sha256,
                corpus_sha=csha,
                reference_members=None,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_partial, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_partial, "run-gaff2-partial")
        write_cell_evidence(
            store=store,
            record_id="gaff2-partial-sha-v1",
            cell_id=cid,
            run_id="run-gaff2-partial",
            per_input={
                k: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[k]}}}
                for k in corpus
            },
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=partial_dump.dump_sha256,
            compared_calls=_per_input_ours_calls({k: {"atom_types": sa_by_inp[k]} for k in corpus}),
        )
        seed_passing_nc(store_dir, cat_dir, "gaff2-partial-sha-v1", "u1", per_input={"a": {"agreed": False}})
        graded_partial = grade_parity_record(
            decl_partial, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        assert graded_partial.result["cells"][0]["verdict"] == "fail"
        assert graded_partial.result["cells"][0]["flags"] == ["fixture_mismatch"]

    def test_nc_per_input_dump_key_mismatch_missing_member_sha_conflict_and_g10(
        self, tmp_path: Path
    ) -> None:
        """NCs: mismatched reference_dump_keys, missing member, dump SHA conflict, spoofed ref_side, and G10."""
        repo, store_dir, cat_dir, csha, corpus, dump_sha, sa_by_inp = self._build_corpus_and_dump(tmp_path)
        inp_1 = hashlib.sha256(b"mol-ethanol").hexdigest()
        inp_2 = hashlib.sha256(b"mol-benzene").hexdigest()
        store = ParityStore(store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "fixture")

        ref_members = {
            f"{inp_1}/atom_types": "mol_ethanol/atom_types",
            f"{inp_2}/atom_types": "mol_benzene/atom_types",
        }
        pi_ok = {
            k: {"ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[k]}}} for k in corpus
        }
        calls_ok = _per_input_ours_calls({k: {"atom_types": sa_by_inp[k]} for k in corpus})

        # NC 1: manifest reference_dump_keys disagrees with declaration reference_members -> fixture_mismatch
        decl_mm = repo / "nc_map_mismatch.parity.bth.toml"
        decl_mm.write_text(
            _sealed_per_input_decl_toml(
                record_id="nc-map-mismatch-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members=ref_members,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_mm, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_mm, "r-mm")
        write_cell_evidence(
            store=store,
            record_id="nc-map-mismatch-v1",
            cell_id=cid,
            run_id="r-mm",
            per_input=pi_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={
                f"{inp_1}/atom_types": "mol_benzene/atom_types",
                f"{inp_2}/atom_types": "mol_benzene/atom_types",
            },
            compared_calls=calls_ok,
        )
        seed_passing_nc(store_dir, cat_dir, "nc-map-mismatch-v1", "u1", per_input={"a": {"agreed": False}})
        g_mm = grade_parity_record(decl_mm, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert g_mm.result["cells"][0]["verdict"] == "fail"
        assert g_mm.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # NC 2: declaration reference_members names missing dump member -> fixture_mismatch
        decl_miss = repo / "nc_missing_member.parity.bth.toml"
        decl_miss.write_text(
            _sealed_per_input_decl_toml(
                record_id="nc-miss-member-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members={
                    f"{inp_1}/atom_types": "mol_ethanol/atom_types",
                    f"{inp_2}/atom_types": "mol_nonexistent/atom_types",
                },
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_miss, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_miss, "r-miss")
        write_cell_evidence(
            store=store,
            record_id="nc-miss-member-v1",
            cell_id=cid,
            run_id="r-miss",
            per_input=pi_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            compared_calls=calls_ok,
        )
        seed_passing_nc(store_dir, cat_dir, "nc-miss-member-v1", "u1", per_input={"a": {"agreed": False}})
        g_miss = grade_parity_record(decl_miss, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert g_miss.result["cells"][0]["verdict"] == "fail"
        assert g_miss.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # NC 3: missing reference_members when dump uses non-sha case names -> fixture_mismatch
        decl_nomap = repo / "nc_nomap.parity.bth.toml"
        decl_nomap.write_text(
            _sealed_per_input_decl_toml(
                record_id="nc-nomap-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members=None,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_nomap, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_nomap, "r-nomap")
        write_cell_evidence(
            store=store,
            record_id="nc-nomap-v1",
            cell_id=cid,
            run_id="r-nomap",
            per_input=pi_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            compared_calls=calls_ok,
        )
        seed_passing_nc(store_dir, cat_dir, "nc-nomap-v1", "u1", per_input={"a": {"agreed": False}})
        g_nomap = grade_parity_record(decl_nomap, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert g_nomap.result["cells"][0]["verdict"] == "fail"
        assert g_nomap.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # NC 4: manifest reference_dump_sha256 disagrees with declaration dump_sha256 -> fixture_mismatch
        decl_shamm = repo / "nc_shamm.parity.bth.toml"
        decl_shamm.write_text(
            _sealed_per_input_decl_toml(
                record_id="nc-shamm-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                reference_members=ref_members,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_shamm, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_shamm, "r-shamm")
        write_cell_evidence(
            store=store,
            record_id="nc-shamm-v1",
            cell_id=cid,
            run_id="r-shamm",
            per_input=pi_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256="f" * 64,
            reference_dump_keys=ref_members,
            compared_calls=calls_ok,
        )
        seed_passing_nc(store_dir, cat_dir, "nc-shamm-v1", "u1", per_input={"a": {"agreed": False}})
        g_shamm = grade_parity_record(decl_shamm, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        assert g_shamm.result["cells"][0]["verdict"] == "fail"
        assert g_shamm.result["cells"][0]["flags"] == ["fixture_mismatch"]

        # NC 5: within_tolerance on StringArray from sealed_dump refused by G10_NON_FLOAT_KIND
        decl_wt = repo / "nc_wt_g10.parity.bth.toml"
        decl_wt.write_text(
            _sealed_per_input_decl_toml(
                record_id="nc-wt-g10-v1",
                dump_sha=dump_sha,
                corpus_sha=csha,
                parity_kind="within_tolerance",
                reference_members=ref_members,
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_wt, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_wt, "r-wt")
        write_cell_evidence(
            store=store,
            record_id="nc-wt-g10-v1",
            cell_id=cid,
            run_id="r-wt",
            per_input=pi_ok,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys=ref_members,
            compared_calls=calls_ok,
        )
        seed_passing_nc(store_dir, cat_dir, "nc-wt-g10-v1", "u1", per_input={"a": {"agreed": False}})
        with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
            grade_parity_record(decl_wt, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)

    def test_nc_per_input_both_rejected_contradicting_sealed_dump_and_empty_required_map(
        self, tmp_path: Path
    ) -> None:
        """P2 fix: self-reported reference.status='rejected' contradicting sealed_dump and empty required_map both fail with fixture_mismatch."""
        repo, store_dir, cat_dir, csha, corpus, dump_sha, sa_by_inp = self._build_corpus_and_dump(
            tmp_path, key_by_sha=True
        )
        inp_1, inp_2 = corpus[0], corpus[1]
        store = ParityStore(store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "fixture")

        # 1. Self-reported reference.status='rejected' while sealed_dump has accepted outputs for inp_2 -> fixture_mismatch
        decl_path = repo / "nc_fake_both_rej.parity.bth.toml"
        decl_text = _sealed_per_input_decl_toml(
            record_id="nc-fake-both-rej-v1",
            dump_sha=dump_sha,
            corpus_sha=csha,
            reference_members={"atom_types": "{input_sha256}/atom_types"},
        ).replace(
            'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }',
            'rejects_with = ["ValueError"]\nprecedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }',
        )
        decl_path.write_text(decl_text, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_path, "r-fake-rej")

        with compared_call(side="ours", frameworks=["none"]) as cc_ok:
            cc_ok.call(lambda x: x, sa_by_inp[inp_1])
        call_1 = dict(cc_ok.records[0])
        call_1["input_sha256"] = inp_1
        with compared_call(side="reference", frameworks=["none"]) as cc_ref_ok:
            cc_ref_ok.call(lambda x: x, sa_by_inp[inp_1])
        call_1_ref = dict(cc_ref_ok.records[0])
        call_1_ref["input_sha256"] = inp_1

        def _boom(_x: Any) -> Any:
            raise ValueError("rejected input")

        with (
            compared_call(side="ours", frameworks=["none"]) as cc_rej,
            pytest.raises(ValueError),
        ):
            cc_rej.call(_boom, "bad")
        call_2 = dict(cc_rej.records[0])
        call_2["input_sha256"] = inp_2
        with (
            compared_call(side="reference", frameworks=["none"]) as cc_ref_rej,
            pytest.raises(ValueError),
        ):
            cc_ref_rej.call(_boom, "bad")
        call_2_ref = dict(cc_ref_rej.records[0])
        call_2_ref["input_sha256"] = inp_2

        write_cell_evidence(
            store=store,
            record_id="nc-fake-both-rej-v1",
            cell_id=cid,
            run_id="r-fake-rej",
            per_input={
                inp_1: {
                    "ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_1]}},
                    "reference": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_1]}},
                },
                inp_2: {
                    "ours": {"status": "rejected", "reason": "ValueError: bad"},
                    "reference": {"status": "rejected", "reason": "ValueError: spoofed"},
                },
            },
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=dump_sha,
            reference_dump_keys={"atom_types": "{input_sha256}/atom_types"},
            compared_calls=[call_1, call_1_ref, call_2, call_2_ref],
        )
        seed_passing_nc(store_dir, cat_dir, "nc-fake-both-rej-v1", "u1", per_input={"a": {"agreed": False}})
        graded = grade_parity_record(decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False)
        cell = graded.result["cells"][0]
        assert cell["verdict"] == "fail", cell
        assert cell["flags"] == ["fixture_mismatch"], cell
        assert cell["per_input_results"][inp_2] == {"agreed": False, "status": "fixture_mismatch"}

        # 2. Positive control: when SHA-keyed sealed_dump genuinely lacks inp_2, both_rejected passes
        script = tmp_path / "only_inp1.py"
        script.write_text("# only inp1\n", encoding="utf-8")
        partial_dump = write_sealed_dump(
            store=store,
            upstream_repo="org/ambertools-gaff2",
            upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
            producer_script=script,
            cases={inp_1: {"atom_types": sa_by_inp[inp_1]}},
        )
        decl_ok_rej = repo / "ok_both_rej.parity.bth.toml"
        decl_ok_rej.write_text(
            _sealed_per_input_decl_toml(
                record_id="ok-both-rej-v1",
                dump_sha=partial_dump.dump_sha256,
                corpus_sha=csha,
                reference_members=None,
            ).replace(
                'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }',
                'rejects_with = ["ValueError"]\nprecedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }',
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_ok_rej, parity_store=store_dir)
        _write_terminal_run(cat_dir, decl_ok_rej, "r-ok-rej")
        _msha_ok, manifest_ok = write_cell_evidence(
            store=store,
            record_id="ok-both-rej-v1",
            cell_id=cid,
            run_id="r-ok-rej",
            per_input={
                inp_1: {
                    "ours": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_1]}},
                    "reference": {"status": "accepted", "arrays": {"atom_types": sa_by_inp[inp_1]}},
                },
                inp_2: {
                    "ours": {"status": "rejected", "reason": "ValueError: bad"},
                    "reference": {"status": "rejected", "reason": "ValueError: ref rejected"},
                },
            },
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            reference_dump_sha256=partial_dump.dump_sha256,
            compared_calls=[call_1, call_1_ref, call_2, call_2_ref],
        )
        seed_passing_nc(store_dir, cat_dir, "ok-both-rej-v1", "u1", per_input={"a": {"agreed": False}})
        graded_ok = grade_parity_record(
            decl_ok_rej, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        assert graded_ok.result["cells"][0]["verdict"] == "pass", graded_ok.result["cells"][0]
        assert graded_ok.result["cells"][0]["per_input_results"][inp_2] == {
            "agreed": True,
            "status": "both_rejected",
        }

        # 3. Direct raw-tampered manifest with empty ours_arrays and empty required_map -> fixture_mismatch
        tampered_res = _evaluate_per_input_manifest(
            manifest={
                "run_id": "r-tamper",
                "manifest_sha256": "a" * 64,
                "ours_bundle_sha256": manifest_ok["ours_bundle_sha256"],
                "reference_dump_sha256": partial_dump.dump_sha256,
                "per_input": {
                    inp_1: manifest_ok["per_input"][inp_1],
                    inp_2: {"ours": {"status": "accepted", "arrays": {}}},
                },
                "compared_calls": [call_1, call_1_ref, call_2, call_2_ref],
            },
            declaration={
                "use": [{"id": "u1", "parity_kind": "bitwise", "min_n": 1}],
                "component": [{"id": "root", "seam": {"adapter": "gaff2", "locator": "atom_types"}}],
            },
            plan_cell={
                "use_id": "u1",
                "component_id": "root",
                "corpus_sha256": csha,
            },
            declared_kind="bitwise",
            ref_kind="sealed_dump",
            ref_entry={"identity": {"dump_sha256": partial_dump.dump_sha256}},
            store=store,
            sealed_dump_cache={},
            rid="r-tamper",
            m_sha="a" * 64,
            input_key=((inp_1, inp_2), (inp_1, inp_2)),
            inp={"ours": corpus, "reference": corpus},
            ref_source="sealed_dump",
            manifest_ev_level="self_reported",
        )
        assert tampered_res["verdict"] == "fail"
        assert tampered_res["flags"] == ["fixture_mismatch"]
        assert tampered_res["per_input_results"][inp_2] == {
            "agreed": False,
            "status": "fixture_mismatch",
        }
