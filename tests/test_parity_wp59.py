"""Comprehensive WP59 tests: non-float arrays, corpus records, rejection-vs-crash, Run.input_digests."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.catalog import read_runs, write_run
from bathos.parity.compared_call import compared_call, digest_value
from bathos.parity.corpus import (
    CorpusError,
    canonical_corpus_bytes,
    canonical_input_digests_json,
    capture_run_input_digests,
    check_corpus_disjointness,
    classify_per_input_outcome,
    compare_per_input_statuses,
    corpus_sha256,
    hash_array_input,
    hash_file_input,
    hash_input_files,
    load_corpus_list,
    parse_corpus_bytes,
    store_corpus_list,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import (
    CellEvidenceError,
    compared_call_findings,
    validate_cell_evidence,
    write_cell_evidence,
)
from bathos.parity.grader import grade_parity_record
from bathos.parity.metrics import compare_bitwise, compare_bitwise_strings, compare_within_tolerance
from bathos.parity.npy_stdlib import (
    RawArray,
    StringArray,
    canonical_array_digest,
    canonical_array_digest_from_npy,
    coerce_to_raw_array,
    decode_npy,
    decode_npz,
    decode_string_npz,
    encode_npy,
    encode_npz,
)
from bathos.parity.schema import ParityValidationError, compute_cell_id, validate_declaration
from bathos.parity.store import ParityStore
from bathos.runner import run_script
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import both_sides, matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    TEST_REGISTRY_ID,
    install_declare_seed,
)


@pytest.fixture(autouse=True)
def _seed_parity_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _init_git_repo(repo_dir: Path, *, slug: str = "repo") -> str:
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
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _base_decl_toml(
    *,
    record_id: str = "wp59-demo-v1",
    parity_kind: str = "bitwise",
    pooling_rule: str = "all_runs",
    corpus_sha256: str | None = None,
    min_n: int | None = None,
    rejects_with: list[str | int] | None = None,
    with_tolerance: bool = False,
) -> str:
    extra_use = ""
    if min_n is not None:
        extra_use += f"min_n = {min_n}\n"
    if rejects_with is not None:
        extra_use += f"rejects_with = {json.dumps(rejects_with)}\n"
    if parity_kind == "behavioural":
        extra_use += 'decision_function = "bathos.parity.decisions:identity"\nthreshold = 1.0\n'
    tol_block = ""
    tol_cell = ""
    if with_tolerance or parity_kind == "within_tolerance":
        tol_cell = 'tolerance_id = "t1"\n'
        tol_block = (
            "[[tolerance]]\n"
            'id = "t1"\n'
            'dtype = "float32"\n'
            'applies_to = ["u1"]\n'
            "atol = 1e-4\n"
            "rtol = 1e-4\n"
            'basis = "owner_stated"\n'
            f'judgement_id = "{SCAFFOLD_TOLERANCE_JUDGEMENT}"\n\n'
        )
    corpus_line = f'corpus_sha256 = "{corpus_sha256}"\n' if corpus_sha256 else ""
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
        'id = "ref1"\n'
        'role = "comparator"\n'
        'kind = "upstream_live"\n'
        'licence = "MIT"\n'
        'identity = { repo = "https://github.com/org/upstream", commit = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" }\n\n'
        "[registry]\n"
        f'registry_id = "{TEST_REGISTRY_ID}"\n'
        "drift_status_max_age_days = 30\n\n"
        "[[use]]\n"
        'id = "u1"\n'
        'purpose = "parse"\n'
        'output_type = "structures"\n'
        'quantity = "labels"\n'
        f'parity_kind = "{parity_kind}"\n'
        'metric = { id = "exact", impl = "bathos.parity.metrics:compare_bitwise" }\n'
        'negative_control = { kind = "mutant", impl = "tests/nc.py", expect = "fail" }\n'
        f'judgement_id = "{SCAFFOLD_USE_JUDGEMENT}"\n'
        f"{extra_use}\n"
        f"{tol_block}"
        "[[cell_plan]]\n"
        'use_id = "u1"\n'
        'component_id = "root"\n'
        "knob_setting = { k = 1 }\n"
        "axis_value = { len = 4 }\n"
        'data_tier = "smoke"\n'
        'pairing = "live"\n'
        f'pooling_rule = "{pooling_rule}"\n'
        f"{corpus_line}"
        f"{tol_cell}\n"
        "[environment]\n"
        "pool_critical = []\n"
        'frameworks = { ours = ["none"], reference = ["none"] }\n'
    )


def _sample_decision(val: object) -> bool:
    return bool(val)


# ---------------------------------------------------------------------------
# Hard Invariant: strict stdlib-only check (AST + blocked numpy subprocess)
# ---------------------------------------------------------------------------


def test_hard_invariant_stdlib_only_ast_and_import() -> None:
    parity_dir = Path(__file__).resolve().parent.parent / "src" / "bathos" / "parity"
    forbidden = {"numpy", "jax", "torch", "scipy", "pandas", "duckdb", "pyarrow"}
    for fname in ("npy_stdlib.py", "corpus.py", "evidence.py", "compared_call.py"):
        src_path = parity_dir / fname
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden, f"{fname} imports forbidden package {top!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top not in forbidden, f"{fname} imports forbidden package {top!r}"

    src_dir = Path(__file__).resolve().parent.parent / "src"
    script = f"""
import sys
class BlockScientific:
    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".")[0]
        if top in {{"numpy", "jax", "torch", "scipy"}}:
            raise ImportError(f"blocked {{top}}")
        return None
sys.meta_path.insert(0, BlockScientific())
sys.path.insert(0, {str(src_dir)!r})

from bathos.parity.npy_stdlib import RawArray, StringArray, encode_npz, decode_string_npz
from bathos.parity.corpus import canonical_corpus_bytes, classify_per_input_outcome
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.compared_call import compared_call, digest_value

sa = StringArray.from_sequence(["ALA", "GLY", ""])
assert len(sa.canonical_digest()) == 64
assert len(digest_value(sa)) == 64
assert classify_per_input_outcome(["ValueError"], exception_name="ValueError") == "rejected"
assert len(canonical_corpus_bytes(["a" * 64])) > 0
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# A99: bool (|b1) and int64 (<i8) round-trips, digests, and negative controls
# ---------------------------------------------------------------------------


class TestA99BoolAndInt64:
    def test_bool_and_int64_roundtrip_with_numpy(self) -> None:
        b_arr = np.array([[True, False], [False, True]], dtype=np.bool_)
        b_npy = encode_npy(b_arr)
        b_npz = encode_npz({"flags": b_arr})
        d_direct = canonical_array_digest("|b1", (2, 2), b_arr.tobytes("C"))
        assert canonical_array_digest_from_npy(b_npy) == d_direct
        dec_b = decode_npz(b_npz)["flags"]
        assert dec_b.dtype == "|b1" and dec_b.shape == (2, 2)
        assert canonical_array_digest(dec_b.dtype, dec_b.shape, dec_b.data) == d_direct
        with np.load(io.BytesIO(b_npz), allow_pickle=False) as z:
            np.testing.assert_array_equal(z["flags"], b_arr)
            assert z["flags"].dtype == np.bool_

        # int64 above 2^53: exact canonical digest & differs from float64 of same values
        vals = [2**53 + 1, 2**53 + 2, -(2**60) - 7]
        i64_arr = np.array(vals, dtype=np.int64)
        f64_arr = i64_arr.astype(np.float64)
        i64_raw = RawArray.from_sequence(vals, dtype="<i8")
        assert canonical_array_digest("<i8", (3,), i64_raw.data) == canonical_array_digest(
            "<i8", (3,), i64_arr.tobytes("C")
        )
        assert canonical_array_digest("<i8", (3,), i64_raw.data) != canonical_array_digest(
            "<f8", (3,), f64_arr.tobytes("C")
        )
        i64_npz = encode_npz({"ids": i64_raw})
        with np.load(io.BytesIO(i64_npz), allow_pickle=False) as z:
            np.testing.assert_array_equal(z["ids"], i64_arr)
            assert z["ids"].dtype == np.int64

    def test_nc_bool_non_01_bytes_refused_on_encode_and_decode(self) -> None:
        with pytest.raises(ValueError, match="only bytes 0 or 1"):
            RawArray(dtype="|b1", shape=(2,), data=b"\x00\x02")
        with pytest.raises(ValueError, match="bool or 0/1"):
            RawArray.from_sequence([0, 2], dtype="|b1")
        bad_np_bool = np.frombuffer(b"\x01\x05", dtype=np.bool_).copy()
        with pytest.raises(ValueError, match="only bytes 0 or 1"):
            coerce_to_raw_array(bad_np_bool)
        with pytest.raises(ValueError, match="only bytes 0 or 1"):
            encode_npy(bad_np_bool)
        with pytest.raises(ValueError, match="outside \\{0, 1\\}"):
            compare_bitwise(bad_np_bool, bad_np_bool)

        # Corrupt a valid .npy |b1 payload byte to 0x02 and verify decode_npy rejects it
        good_npy = encode_npy(RawArray.from_sequence([True, False], dtype="|b1"))
        corrupt_npy = good_npy[:-2] + b"\x01\x02"
        with pytest.raises(ValueError, match="only bytes 0 or 1"):
            decode_npy(corrupt_npy)

    def test_nc_bool_rejected_for_int64_and_str_utf8_rejected_by_raw_array(self) -> None:
        with pytest.raises(ValueError, match="bool value"):
            RawArray.from_sequence([True, False], dtype="<i8")
        with pytest.raises(ValueError, match="str.utf8"):
            RawArray(dtype="str.utf8", shape=(1,), data=b"a")


# ---------------------------------------------------------------------------
# A100: StringArray (str.utf8), 2-member .npz, edge cases & NCs
# ---------------------------------------------------------------------------


class TestA100StringArray:
    def test_string_array_roundtrip_and_container_independent_digest(self, tmp_path: Path) -> None:
        sa_2d = StringArray.from_sequence([["ALA", "GLY"], ["", "SER"]])
        assert sa_2d.shape == (2, 2)
        assert sa_2d.dtype == "str.utf8"
        assert len(digest_value(sa_2d)) == 64
        npz_bytes = encode_npz({"resnames": sa_2d})

        # Strictly 2 members in .npz: <key>.offsets (<i8) and <key>.utf8 (|u1)
        with np.load(io.BytesIO(npz_bytes), allow_pickle=False) as z:
            assert sorted(z.files) == ["resnames.offsets", "resnames.utf8"]
            assert z["resnames.offsets"].dtype == np.int64
            assert z["resnames.utf8"].dtype == np.uint8

        # Standalone decode defaults to 1D; external shape restores 2D
        standalone = decode_string_npz(npz_bytes)
        assert standalone["resnames"].shape == (4,)
        assert standalone["resnames"].values == ("ALA", "GLY", "", "SER")

        with_shape = decode_string_npz(npz_bytes, shapes={"resnames": (2, 2)})
        assert with_shape["resnames"] == sa_2d
        assert with_shape["resnames"].canonical_digest() == sa_2d.canonical_digest()

        # 0-d scalar StringArray (prod(()) == 1, 2 offsets)
        sa_0d = StringArray.from_sequence("CA")
        assert sa_0d.shape == ()
        off0, utf0 = sa_0d.encode_parts()
        assert off0.shape == (2,)
        assert StringArray.from_parts(off0, utf0, shape=()) == sa_0d

        # Cell evidence manifest round-trip preserves shape & digest
        store = ParityStore(tmp_path / "store")
        _msha, manifest = write_cell_evidence(
            store=store,
            record_id="str-rec-v1",
            cell_id="cell-str-1",
            run_id="run-1",
            ours_arrays={"resnames": sa_2d},
            reference_arrays={"resnames": sa_2d},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"resnames": sa_2d}, {"resnames": sa_2d}),
        )
        assert manifest["ours_arrays"]["resnames"]["dtype"] == "str.utf8"
        assert manifest["ours_arrays"]["resnames"]["shape"] == [2, 2]
        assert manifest["ours_arrays"]["resnames"]["member_names"] == [
            "resnames.offsets.npy",
            "resnames.utf8.npy",
        ]
        assert validate_cell_evidence(manifest, store=store) == []
        ce_schema = load_schema("cell_evidence.v1.json")
        jsonschema.validate(instance=manifest, schema=ce_schema)

    def test_nc_string_edge_cases_and_invalid_inputs(self) -> None:
        # Different strings -> different digests (including boundary split)
        assert (
            StringArray.from_sequence(["a", "bc"]).canonical_digest()
            != StringArray.from_sequence(["ab", "c"]).canonical_digest()
        )
        # NFC vs NFD -> NO normalization -> different digests
        nfc = StringArray.from_sequence(["\u00e9"])
        nfd = StringArray.from_sequence(["e\u0301"])
        assert nfc.canonical_digest() != nfd.canonical_digest()

        # [""] accepted and NOT degenerate; [] is degenerate
        empty_elem = StringArray.from_sequence([""])
        assert empty_elem.size == 1
        bw_empty_elem = compare_bitwise_strings(empty_elem, empty_elem)
        assert bw_empty_elem.equal and not bw_empty_elem.degenerate

        zero_elems = StringArray.from_sequence([])
        assert zero_elems.size == 0
        bw_zero = compare_bitwise_strings(zero_elems, zero_elems)
        assert not bw_zero.equal and bw_zero.degenerate

        # None, non-str, U+0000, lone surrogate refused
        with pytest.raises(ValueError, match="must be str"):
            StringArray.from_sequence([None])
        with pytest.raises(ValueError, match="must be str"):
            StringArray.from_sequence([b"bytes"])
        with pytest.raises(ValueError, match="U\\+0000"):
            StringArray.from_sequence(["a\u0000"])
        with pytest.raises(ValueError, match="lone surrogate|Invalid UTF-8"):
            StringArray.from_sequence(["\ud800"])

        # Non-UTF-8 bytes, NUL byte, and bad offsets refused on decode
        bad_utf = RawArray("|u1", (2,), b"\xff\xfe")
        off_ok = RawArray.from_sequence([0, 2], dtype="<i8")
        with pytest.raises(ValueError, match="Invalid UTF-8"):
            StringArray.from_parts(off_ok, bad_utf)

        nul_utf = RawArray("|u1", (2,), b"a\x00")
        with pytest.raises(ValueError, match="NUL"):
            StringArray.from_parts(off_ok, nul_utf)

        bad_off_start = RawArray.from_sequence([1, 2], dtype="<i8")
        with pytest.raises(ValueError, match="offsets\\[0\\]"):
            StringArray.from_parts(bad_off_start, RawArray("|u1", (2,), b"ab"))

        bad_off_mono = RawArray.from_sequence([0, 2, 1], dtype="<i8")
        with pytest.raises(ValueError, match="monotonic"):
            StringArray.from_parts(bad_off_mono, RawArray("|u1", (1,), b"a"))

        bad_off_end = RawArray.from_sequence([0, 3], dtype="<i8")
        with pytest.raises(ValueError, match="offsets\\[-1\\]"):
            StringArray.from_parts(bad_off_end, RawArray("|u1", (2,), b"ab"))

    def test_nc_key_collision_with_str_utf8_members_refused(self, tmp_path: Path) -> None:
        sa = StringArray.from_sequence(["A", "B"])
        extra = RawArray.from_sequence([1, 2], dtype="<i4")
        with pytest.raises(ValueError, match="Duplicate array member|Duplicate/colliding|collides"):
            encode_npz({"foo": sa, "foo.offsets": extra})
        with pytest.raises(ValueError, match="Duplicate array member|Duplicate/colliding|collides"):
            encode_npz({"foo": sa, "foo.utf8": extra})
        with pytest.raises(ValueError, match="must not end with"):
            encode_npz({"bar.offsets": sa})

        store = ParityStore(tmp_path / "store")
        with pytest.raises(CellEvidenceError, match="collides"):
            write_cell_evidence(
                store=store,
                record_id="rec-coll",
                cell_id="c1",
                run_id="r1",
                ours_arrays={"foo": sa, "foo.offsets": extra},
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=both_sides(),
            )


# ---------------------------------------------------------------------------
# Metrics & G10 non-float kind checks
# ---------------------------------------------------------------------------


class TestMetricsAndG10:
    def test_compare_within_tolerance_refuses_bool_int64_str_keeps_other_ints(self) -> None:
        for a, b in (
            (np.array([True, False], dtype=np.bool_), np.array([True, False], dtype=np.bool_)),
            (np.array([2**53 + 1], dtype=np.int64), np.array([2**53], dtype=np.int64)),
            (StringArray.from_sequence(["a"]), StringArray.from_sequence(["a"])),
            (np.array(["a"], dtype="<U1"), np.array(["a"], dtype="<U1")),
        ):
            with pytest.raises(ValueError, match="G10|forbidden"):
                compare_within_tolerance(a, b, atol=0.0, rtol=0.0)

        # NumPy <U is also refused by compare_bitwise
        with pytest.raises(ValueError, match="StringArray"):
            compare_bitwise(np.array(["a"]), np.array(["a"]))

        # int8..32 and uint8..64 still work
        for dt in (np.int8, np.int16, np.int32, np.uint8, np.uint16, np.uint32, np.uint64):
            x = np.array([10, 20], dtype=dt)
            y = np.array([10, 21], dtype=dt)
            assert compare_within_tolerance(x, y, atol=1.0, rtol=0.0).within_tolerance
            assert not compare_within_tolerance(x, y, atol=0.0, rtol=0.0).within_tolerance

    def test_grader_g10_refuses_within_tolerance_on_non_float_and_passes_bitwise_for_empty_str(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "cat"
        store = ParityStore(store_dir)

        # 1. Bitwise on [""] + bool + int64 > 2^53 passes and is NOT degenerate
        decl_bw = repo / "bw.parity.bth.toml"
        decl_bw.write_text(
            _base_decl_toml(record_id="bw-nonfloat-v1", parity_kind="bitwise"), encoding="utf-8"
        )
        res_bw = declare_parity_record(decl_bw, parity_store=store_dir)
        cid_bw = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "live")
        t_run = datetime.now(UTC) + timedelta(minutes=5)
        write_run(
            Run(
                id="run-bw",
                project_slug="repo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=res_bw.declaration_sha256,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                timestamp=t_run,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        sa_empty_str = StringArray.from_sequence([""])
        b_arr = np.array([True, False], dtype=np.bool_)
        i64_arr = np.array([2**53 + 1, 2**53 + 2], dtype=np.int64)
        write_cell_evidence(
            store=store,
            record_id="bw-nonfloat-v1",
            cell_id=cid_bw,
            run_id="run-bw",
            ours_arrays={"txt": sa_empty_str, "flags": b_arr, "ids": i64_arr},
            reference_arrays={"txt": sa_empty_str, "flags": b_arr, "ids": i64_arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides(
                {"txt": sa_empty_str, "flags": b_arr, "ids": i64_arr},
                {"txt": sa_empty_str, "flags": b_arr, "ids": i64_arr},
            ),
        )
        seed_passing_nc(store_dir, cat_dir, "bw-nonfloat-v1", "u1", project_slug="repo")
        g_bw = grade_parity_record(
            decl_bw, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        cell_bw = g_bw.result["cells"][0]
        assert cell_bw["verdict"] == "pass", cell_bw
        assert cell_bw["achieved_kinds"] == ["bitwise"]
        assert "degenerate_capture" not in cell_bw["flags"]

        # 2. within_tolerance on str.utf8 / bool / int64 refused by G10
        decl_wt = repo / "wt.parity.bth.toml"
        decl_wt.write_text(
            _base_decl_toml(record_id="wt-nonfloat-v1", parity_kind="within_tolerance"),
            encoding="utf-8",
        )
        res_wt = declare_parity_record(decl_wt, parity_store=store_dir)
        write_run(
            Run(
                id="run-wt",
                project_slug="repo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=res_wt.declaration_sha256,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                timestamp=t_run,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        write_cell_evidence(
            store=store,
            record_id="wt-nonfloat-v1",
            cell_id=cid_bw,
            run_id="run-wt",
            ours_arrays={"ids": i64_arr},
            reference_arrays={"ids": i64_arr},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"ids": i64_arr}, {"ids": i64_arr}),
        )
        with pytest.raises(ParityValidationError, match="G10_NON_FLOAT_KIND"):
            grade_parity_record(
                decl_wt, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
            )


# ---------------------------------------------------------------------------
# A103: Corpus lists, O(1) packed per_input .npz, rejection vs crash, disjointness
# ---------------------------------------------------------------------------


class TestCorpusAndPerInput:
    def test_corpus_canonicality_hashing_and_ncs(self, tmp_path: Path) -> None:
        f1 = tmp_path / "a.pdb"
        f2 = tmp_path / "b.pdb"
        f1.write_bytes(b"ATOM 1")
        f2.write_bytes(b"ATOM 1")  # same bytes -> one input
        f3 = tmp_path / "c.pdb"
        f3.write_bytes(b"ATOM 2")
        digs = hash_input_files([f1, f2, f3])
        assert len(digs) == 2
        assert digs == sorted(digs)
        assert hash_file_input(f1) == hash_file_input(f2)
        assert len(hash_array_input(StringArray.from_sequence(["A"]))) == 64

        # NCs: empty, duplicates, non-canonical sort, non-canonical JSON whitespace
        with pytest.raises(CorpusError, match="empty"):
            canonical_corpus_bytes([])
        with pytest.raises(CorpusError, match="Duplicate"):
            canonical_corpus_bytes(["a" * 64, "a" * 64])
        with pytest.raises(CorpusError, match="sorted strictly ascending"):
            canonical_corpus_bytes(["b" * 64, "a" * 64])
        pretty = json.dumps(digs, indent=2).encode("utf-8")
        with pytest.raises(CorpusError, match="not canonical JSON"):
            parse_corpus_bytes(pretty)

        store = ParityStore(tmp_path / "store")
        csha = store_corpus_list(store, digs)
        assert csha == corpus_sha256(digs)
        assert load_corpus_list(store, csha) == digs

    def test_rejection_vs_crash_semantics(self) -> None:
        assert classify_per_input_outcome(["ValueError"], exception_name="ValueError") == "rejected"
        assert (
            classify_per_input_outcome(["ValueError"], exception_name="RuntimeError") == "crashed"
        )
        assert classify_per_input_outcome([2], exit_status=2) == "rejected"
        assert classify_per_input_outcome([2], exit_status=1) == "crashed"
        assert classify_per_input_outcome([2], exit_status=-9) == "crashed"
        assert (
            classify_per_input_outcome(["ValueError"], returned=True, timed_out=True) == "crashed"
        )
        assert classify_per_input_outcome(["ValueError"], returned=True, signal_num=11) == "crashed"

        # Comparison table (§3.4)
        assert compare_per_input_statuses("rejected", "rejected") == (True, "both_rejected")
        assert compare_per_input_statuses("accepted", "rejected") == (False, "rejection_mismatch")
        assert compare_per_input_statuses("rejected", "accepted") == (False, "rejection_mismatch")
        assert compare_per_input_statuses("crashed", "crashed") == (False, "crashed")
        assert compare_per_input_statuses("crashed", "rejected") == (False, "crashed")
        assert compare_per_input_statuses("accepted", "crashed") == (False, "crashed")

    def test_packed_100_input_corpus_o1_blobs_and_all_rejected_side(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "cat"
        store = ParityStore(store_dir)

        corpus = sorted(hashlib.sha256(f"inp-{i}".encode()).hexdigest() for i in range(100))
        csha = store_corpus_list(store, corpus)
        decl_path = repo / "corpus.parity.bth.toml"
        decl_path.write_text(
            _base_decl_toml(
                record_id="corpus-100-v1",
                parity_kind="bitwise",
                pooling_rule="per_input",
                corpus_sha256=csha,
                min_n=10,
                rejects_with=["ValueError", 2],
            ),
            encoding="utf-8",
        )
        res = declare_parity_record(decl_path, parity_store=store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "live")
        t_run = datetime.now(UTC) + timedelta(minutes=5)
        write_run(
            Run(
                id="run-c100",
                project_slug="repo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=res.declaration_sha256,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                timestamp=t_run,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )

        # Build 100 per_input entries (some both_rejected with different reasons, rest accepted str.utf8 + int64)
        per_input = {}
        for idx, inp_sha in enumerate(corpus):
            if idx % 10 == 0:
                per_input[inp_sha] = {
                    "ours": {"accepted": False, "crashed": False, "reason": "ValueError: ours bad"},
                    "reference": {
                        "accepted": False,
                        "crashed": False,
                        "reason": "exit_status=2 ref bad",
                    },
                }
            else:
                sa = StringArray.from_sequence([f"RES_{idx}", ""])
                ids = np.array([2**53 + idx], dtype=np.int64)
                per_input[inp_sha] = {
                    "ours": {"accepted": True, "arrays": {"res": sa, "ids": ids}},
                    "reference": {"accepted": True, "arrays": {"res": sa, "ids": ids}},
                }

        with compared_call(side="ours", frameworks=["none"]) as cc_o:
            cc_o.record_executable("/bin/true", input_sha256=corpus[0], exit_status=2)
        with compared_call(side="reference", frameworks=["none"]) as cc_r:
            cc_r.record_executable("/bin/false", input_sha256=corpus[0], exit_status=2)

        calls_100: list[dict[str, object]] = []
        for idx, inp_sha in enumerate(corpus):
            if idx % 10 == 0:
                co = dict(cc_o.records[0])
                co["input_sha256"] = inp_sha
                cr = dict(cc_r.records[0])
                cr["input_sha256"] = inp_sha
                calls_100.extend([co, cr])
            else:
                sa_c = StringArray.from_sequence([f"RES_{idx}", ""])
                ids_c = np.array([2**53 + idx], dtype=np.int64)
                for rec_c in matching_both_sides(
                    {"res": sa_c, "ids": ids_c}, {"res": sa_c, "ids": ids_c}
                ):
                    rc = dict(rec_c)
                    rc["input_sha256"] = inp_sha
                    calls_100.append(rc)

        files_before = store.usage_stats()[0]
        _msha, manifest = write_cell_evidence(
            store=store,
            record_id="corpus-100-v1",
            cell_id=cid,
            run_id="run-c100",
            per_input=per_input,
            corpus_sha256=csha,
            input_sha256={"ours": corpus, "reference": corpus},
            compared_calls=calls_100,
        )
        files_after = store.usage_stats()[0]
        # A103: O(1) store files added (2 packed .npz bundles + 1 manifest blob + 1 index JSON = 4 files)
        assert files_after - files_before <= 5
        seed_passing_nc(store_dir, cat_dir, "corpus-100-v1", "u1", project_slug="repo")
        assert validate_cell_evidence(manifest, store=store, corpus_sha256=csha) == []

        ce_schema = load_schema("cell_evidence.v1.json")
        jsonschema.validate(instance=manifest, schema=ce_schema)

        graded = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        cell = graded.result["cells"][0]
        assert cell["verdict"] == "pass"
        assert cell["input_counts"] == {
            "total": 100,
            "agreeing": 100,
            "failing": 0,
            "missing": 0,
            "crashed": 0,
            "both_rejected": 10,
        }
        assert len(cell["per_input_results"]) == 100

        # All-rejected side: ours_bundle_sha256 is None, yet _running_sides still expects compared_calls
        all_rej_corpus = corpus[:2]
        all_rej_csha = store_corpus_list(store, all_rej_corpus)
        all_rej_pi = {
            inp_sha: {
                "ours": {"accepted": False, "crashed": False, "reason": "ValueError"},
                "reference": {"accepted": False, "crashed": False, "reason": "exit_status=2"},
            }
            for inp_sha in all_rej_corpus
        }
        _s_rej, m_rej = write_cell_evidence(
            store=store,
            record_id="corpus-100-v1",
            cell_id=cid,
            run_id="run-rej-only",
            per_input=all_rej_pi,
            corpus_sha256=all_rej_csha,
            input_sha256={"ours": all_rej_corpus, "reference": all_rej_corpus},
            compared_calls=cc_o.records + cc_r.records,
        )
        assert m_rej["ours_bundle_sha256"] is None
        assert "reference_bundle_sha256" not in m_rej
        jsonschema.validate(instance=m_rej, schema=ce_schema)
        # Dropping reference compared_call must fail _running_sides check!
        m_missing_cc = dict(m_rej)
        m_missing_cc["compared_calls"] = cc_o.records
        assert compared_call_findings(m_missing_cc)["not_invoked"] == ["reference"]

    def test_nc_corpus_subset_extra_crash_and_disjointness(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "cat"
        store = ParityStore(store_dir)

        c_list = sorted(["a" * 64, "b" * 64, "c" * 64])
        csha = store_corpus_list(store, c_list)
        extra_sha = "f" * 64

        # Extra input outside corpus_sha256 refused at ingest
        with pytest.raises(CellEvidenceError, match="outside declared corpus_sha256"):
            write_cell_evidence(
                store=store,
                record_id="rec-extra",
                cell_id="c1",
                run_id="r1",
                per_input={
                    extra_sha: {
                        "ours": {"accepted": True, "arrays": {"x": np.array([1.0])}},
                        "reference": {"accepted": True, "arrays": {"x": np.array([1.0])}},
                    }
                },
                corpus_sha256=csha,
                input_sha256={"ours": [extra_sha], "reference": [extra_sha]},
                compared_calls=matching_both_sides({"x": np.array([1.0])}, {"x": np.array([1.0])}),
            )

        # Path traversal in packed array key refused
        with pytest.raises(CellEvidenceError, match="forbidden path characters"):
            write_cell_evidence(
                store=store,
                record_id="rec-trav",
                cell_id="c1",
                run_id="r1",
                per_input={
                    c_list[0]: {
                        "ours": {"accepted": True, "arrays": {"../evil": np.array([1.0])}},
                        "reference": {"accepted": True, "arrays": {"x": np.array([1.0])}},
                    }
                },
                corpus_sha256=csha,
                input_sha256={"ours": [c_list[0]], "reference": [c_list[0]]},
                compared_calls=matching_both_sides(
                    {"../evil": np.array([1.0])}, {"x": np.array([1.0])}
                ),
            )

        # Subset evidence (missing c_list[2]) + crash-vs-crash on c_list[1] -> fail with kind_shortfall
        decl_path = repo / "sub.parity.bth.toml"
        decl_path.write_text(
            _base_decl_toml(
                record_id="corpus-sub-v1",
                parity_kind="bitwise",
                pooling_rule="per_input",
                corpus_sha256=csha,
                min_n=1,
            ),
            encoding="utf-8",
        )
        res = declare_parity_record(decl_path, parity_store=store_dir)
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "live")
        t_run = datetime.now(UTC) + timedelta(minutes=5)
        write_run(
            Run(
                id="run-sub",
                project_slug="repo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=res.declaration_sha256,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                timestamp=t_run,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        _sub_x = np.array([1], dtype=np.int64)
        sub_calls = []
        for r_s in matching_both_sides({"x": _sub_x}, {"x": _sub_x}):
            rs = dict(r_s)
            rs["input_sha256"] = c_list[0]
            sub_calls.append(rs)
        for r_s in both_sides():
            rs = dict(r_s)
            rs["input_sha256"] = c_list[1]
            rs["outcome"] = "raised"
            rs["output_sha256"] = None
            rs["exception"] = "RuntimeError"
            sub_calls.append(rs)
        write_cell_evidence(
            store=store,
            record_id="corpus-sub-v1",
            cell_id=cid,
            run_id="run-sub",
            per_input={
                c_list[0]: {
                    "ours": {"accepted": True, "arrays": {"x": _sub_x}},
                    "reference": {"accepted": True, "arrays": {"x": _sub_x}},
                },
                c_list[1]: {
                    "ours": {"accepted": False, "crashed": True, "reason": "SIGSEGV"},
                    "reference": {"accepted": False, "crashed": True, "reason": "SIGSEGV"},
                },
            },
            corpus_sha256=csha,
            input_sha256={"ours": c_list[:2], "reference": c_list[:2]},
            compared_calls=sub_calls,
        )
        seed_passing_nc(store_dir, cat_dir, "corpus-sub-v1", "u1", project_slug="repo")
        g_sub = grade_parity_record(
            decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        c_sub = g_sub.result["cells"][0]
        assert c_sub["verdict"] == "fail"
        assert "kind_shortfall" in c_sub["flags"]
        assert c_sub["input_counts"] == {
            "total": 3,
            "agreeing": 1,
            "failing": 2,
            "missing": 1,
            "crashed": 1,
            "both_rejected": 0,
        }

        # Overlapping corpus lists within same use refused by declare
        assert check_corpus_disjointness({"u1": [("c1", ["a" * 64]), ("c2", ["a" * 64])]})
        csha_overlap = store_corpus_list(store, [c_list[0]])
        overlap_toml = _base_decl_toml(
            record_id="overlap-v1",
            parity_kind="bitwise",
            pooling_rule="per_input",
            corpus_sha256=csha,
            min_n=1,
        ) + (
            "\n[[cell_plan]]\n"
            'use_id = "u1"\n'
            'component_id = "root"\n'
            "knob_setting = { k = 2 }\n"
            "axis_value = { len = 4 }\n"
            'data_tier = "smoke"\n'
            'pairing = "live"\n'
            'pooling_rule = "per_input"\n'
            f'corpus_sha256 = "{csha_overlap}"\n'
        )
        overlap_path = repo / "overlap.parity.bth.toml"
        overlap_path.write_text(overlap_toml, encoding="utf-8")
        with pytest.raises(ParityValidationError, match="G01_CORPUS_OVERLAP"):
            declare_parity_record(overlap_path, parity_store=store_dir)

        # Grader also re-checks disjointness and marks both overlapping cells inconclusive (input_mismatch)
        from bathos.parity.ledger import append_declaration_once, pair_identity_key, pair_key_string
        from bathos.parity.store import atomic_write_json

        raw_ov = overlap_path.read_bytes()
        ov_sha = store.put_bytes(raw_ov)
        import tomllib as _tomllib

        ov_data = _tomllib.loads(raw_ov.decode("utf-8"))
        meta = {
            "record_id": "overlap-v1",
            "declaration_sha256": ov_sha,
            "head_commit": "0" * 40,
            "declared_at": datetime.now(UTC).isoformat(),
            "source_path": str(overlap_path),
        }
        atomic_write_json(store.root / "declarations" / "overlap-v1" / "first.json", meta)
        atomic_write_json(store.root / "declarations" / "overlap-v1" / f"{ov_sha}.json", meta)
        append_declaration_once(
            store.root,
            record_id="overlap-v1",
            declaration_sha256=ov_sha,
            pair_key=pair_key_string(pair_identity_key(ov_data)),
            payload=meta,
            store=store,
        )
        g_ov = grade_parity_record(
            overlap_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
        )
        for ov_cell in g_ov.result["cells"]:
            assert ov_cell["verdict"] == "inconclusive"
            assert "input_mismatch" in ov_cell["flags"]

        # Sharing an input across DIFFERENT uses is allowed
        diff_use_csha = store_corpus_list(store, [c_list[0]])
        assert not check_corpus_disjointness({"u1": [("c1", c_list)], "u2": [("c2", [c_list[0]])]})
        assert diff_use_csha == csha_overlap

    def test_schema_nc_per_input_and_rejects_with(self) -> None:
        import tomllib

        # per_input on distributional -> validation error
        dist_toml = _base_decl_toml(
            record_id="bad-dist-v1",
            parity_kind="distributional",
            pooling_rule="per_input",
            corpus_sha256="c1" * 32,
            min_n=1,
        ).replace(
            'parity_kind = "distributional"',
            'parity_kind = "distributional"\ndelta = 0.1\nindependent_unit = "item"\nprocedure = "ci_within_margin"\nalpha = 0.05\nmultiplicity = "none"',
        )
        issues = validate_declaration(tomllib.loads(dist_toml))
        assert any(i.code == "G10_PER_INPUT_KIND" for i in issues)

        # per_input without corpus_sha256 or without min_n -> validation error
        no_corpus = _base_decl_toml(
            record_id="no-corpus-v1", parity_kind="bitwise", pooling_rule="per_input"
        )
        issues2 = validate_declaration(tomllib.loads(no_corpus))
        assert any("corpus_sha256" in i.path for i in issues2)
        assert any(i.code == "G01_MIN_N" for i in issues2)

        # behavioural per_input threshold < 1 without multiplicity -> validation error
        beh_toml = _base_decl_toml(
            record_id="beh-nomult-v1",
            parity_kind="behavioural",
            pooling_rule="per_input",
            corpus_sha256="c1" * 32,
            min_n=5,
        ).replace("threshold = 1.0", "threshold = 0.9")
        issues3 = validate_declaration(tomllib.loads(beh_toml))
        assert any("multiplicity" in i.message for i in issues3)

        # rejects_with = [0] or [true] -> validation error
        bad_rw = _base_decl_toml(record_id="bad-rw-v1", rejects_with=[0])
        assert any("rejects_with" in i.path for i in validate_declaration(tomllib.loads(bad_rw)))


# ---------------------------------------------------------------------------
# Run.input_digests in sidecar.py, runner.py, and CLI --inputs
# ---------------------------------------------------------------------------


class TestRunInputDigests:
    def _setup_project(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, parity_toml: str = ""
    ) -> tuple[Path, Path, Path, Path]:
        proj = tmp_path / "proj"
        proj.mkdir()
        _init_git_repo(proj)
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "catalog"
        (proj / ".bth.toml").write_text('[project]\nslug = "wp59proj"\n', encoding="utf-8")
        (proj / "pyproject.toml").write_text(
            f'[project]\nname = "wp59proj"\nversion = "0.1.0"\n[tool.bathos.parity]\nstore = "{store_dir}"\n',
            encoding="utf-8",
        )
        script = proj / "run_it.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        sidecar = proj / "run_it.bth.toml"
        sidecar.write_text(
            '[experiment]\nhypothesis = "test"\n'
            '[outcomes.pass]\ncondition = "exit_code == 0"\ndecision = "ok"\n'
            "[result_schema]\n"
            f"{parity_toml}",
            encoding="utf-8",
        )
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        monkeypatch.setenv("BTH_PARITY_STORE", str(store_dir))
        return proj, cat_dir, store_dir, script

    def test_undeclared_inputs_leaves_null_and_declared_inputs_verified(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proj, cat_dir, store_dir, script = self._setup_project(tmp_path, monkeypatch)

        # 1. No declared inputs -> Run.input_digests is None (never "[]")
        rc0 = run_script([sys.executable, str(script)], "wp59proj", cat_dir, [], [], cwd=proj)
        assert rc0 == 0
        runs0 = read_runs(cat_dir)
        assert len(runs0) == 1
        assert runs0[0].input_digests is None

        # 2. [parity] inputs = [...] with duplicate content files -> sorted unique JSON array + blobs stored
        f_b = proj / "b.pdb"
        f_a = proj / "a.pdb"
        f_dup = proj / "dup.pdb"
        f_b.write_bytes(b"BBBB")
        f_a.write_bytes(b"AAAA")
        f_dup.write_bytes(b"AAAA")
        sha_a = hashlib.sha256(b"AAAA").hexdigest()
        sha_b = hashlib.sha256(b"BBBB").hexdigest()
        expected_json = canonical_input_digests_json([sha_a, sha_b])

        cat2 = tmp_path / "catalog2"
        (proj / "run_it.bth.toml").write_text(
            '[experiment]\nhypothesis = "test"\n'
            '[outcomes.pass]\ncondition = "exit_code == 0"\ndecision = "ok"\n'
            "[result_schema]\n"
            '[parity]\ninputs = ["b.pdb", "a.pdb", "dup.pdb"]\n',
            encoding="utf-8",
        )
        rc1 = run_script([sys.executable, str(script)], "wp59proj", cat2, [], [], cwd=proj)
        assert rc1 == 0
        runs1 = read_runs(cat2)
        assert runs1[0].input_digests == expected_json
        store = ParityStore(store_dir)
        assert store.get_bytes(sha_a) == b"AAAA"
        assert store.get_bytes(sha_b) == b"BBBB"

        # 3. NC: Tamper stored blob bytes in parity store -> run fails before executing
        store.blob_path(sha_a).write_bytes(b"TAMPERED")
        cat3 = tmp_path / "catalog3"
        rc_tamper = run_script([sys.executable, str(script)], "wp59proj", cat3, [], [], cwd=proj)
        assert rc_tamper == 1
        assert read_runs(cat3) == []

        # 4. corpus_file + CLI --inputs via run_cli_tool / cli_cyclopts
        store.blob_path(sha_a).write_bytes(b"AAAA")
        corpus_json = proj / "corpus.json"
        corpus_json.write_text(json.dumps([sha_a]), encoding="utf-8")
        (proj / "run_it.bth.toml").write_text(
            '[experiment]\nhypothesis = "test"\n'
            '[outcomes.pass]\ncondition = "exit_code == 0"\ndecision = "ok"\n'
            "[result_schema]\n"
            '[parity]\ncorpus_file = "corpus.json"\n',
            encoding="utf-8",
        )
        f_extra = proj / "extra.pdb"
        f_extra.write_bytes(b"CCCC")
        sha_c = hashlib.sha256(b"CCCC").hexdigest()
        cat4 = tmp_path / "catalog4"
        from bathos.cli_cyclopts import app

        monkeypatch.chdir(proj)
        with pytest.raises(SystemExit) as exc_info:
            app(
                [
                    "run",
                    "--catalog-dir",
                    str(cat4),
                    "--project-slug",
                    "wp59proj",
                    "--inputs",
                    str(f_extra),
                    str(script),
                ]
            )
        assert exc_info.value.code == 0
        runs4 = read_runs(cat4)
        assert runs4[0].input_digests == canonical_input_digests_json([sha_a, sha_c])

        # 5. Direct helper capture_run_input_digests returns None when undeclared; empty corpus_file fails
        assert capture_run_input_digests() is None
        empty_cf = proj / "empty_corpus.json"
        empty_cf.write_text("[]", encoding="utf-8")
        (proj / "run_it.bth.toml").write_text(
            '[experiment]\nhypothesis = "test"\n'
            '[outcomes.pass]\ncondition = "exit_code == 0"\ndecision = "ok"\n'
            "[result_schema]\n"
            '[parity]\ncorpus_file = "empty_corpus.json"\n',
            encoding="utf-8",
        )
        cat5 = tmp_path / "catalog5"
        assert run_script([sys.executable, str(script)], "wp59proj", cat5, [], [], cwd=proj) == 1
