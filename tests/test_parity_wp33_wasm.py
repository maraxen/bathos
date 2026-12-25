"""WP33 tests: WebAssembly adapter, wasm_exports extractor, foreign env capture, and NCs."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import tomlkit
from cisternal_core.pack import verify_unit_pack

from bathos.catalog import init_catalog, write_run
from bathos.parity.audit import audit_parity_store
from bathos.parity.badge import validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.ingest import ingest_parity_bundle
from bathos.parity.judgement import JudgementRecord, parse_judgement
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import build_parity_report, render_report_html, render_report_markdown
from bathos.parity.schema import STANDARD_POOL_CRITICAL_1_0_0, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.registry.drift import run_registry_drift
from bathos.registry.extractors import list_extractors, load_extractor
from bathos.registry.extractors.wasm_exports import WasmExportsExtractor
from bathos.registry.models import ReferenceSurface, RegistrySnapshot
from bathos.registry.store import save_registry
from bathos.schema import Run
from tests._parity_compared_calls import matching_both_sides

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Deterministic minimal WASM binary assembler helpers (pure stdlib bytes)
# ---------------------------------------------------------------------------


def _uleb128(n: int) -> bytes:
    out = bytearray()
    val = int(n)
    while True:
        byte = val & 0x7F
        val >>= 7
        if val != 0:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _wasm_str(s: str) -> bytes:
    raw = s.encode("utf-8")
    return _uleb128(len(raw)) + raw


def _wasm_section(sec_id: int, body: bytes) -> bytes:
    return bytes([sec_id]) + _uleb128(len(body)) + body


def build_toy_scoring_wasm(
    *,
    mul_const: float = 2.0,
    add_op: int = 0xA0,  # 0xA0 = f64.add, 0xA1 = f64.sub (planted mutant)
    bias_f64: float = 1.5,
    include_import: bool = False,
) -> bytes:
    """Assemble a deterministic valid WASM module:

    Exports:
    - ``score(x: f64) -> f64``: ``x * mul_const (+|-) bias_f64``
    - ``add_i32(a: i32, b: i32) -> i32``: ``a + b``
    - ``tbl``: funcref table (min=1, max=4)
    - ``memory``: linear memory (min=1, max=2)
    - ``scale``: immutable f64 global initialized to ``bias_f64``
    - ``bias_i32``: mutable i32 global initialized to 42
    """
    # Type section (id=1):
    #   type 0: (f64) -> f64
    #   type 1: (i32, i32) -> i32
    #   type 2 (if include_import): (i32) -> ()
    types = [
        b"\x60\x01\x7c\x01\x7c",
        b"\x60\x02\x7f\x7f\x01\x7f",
    ]
    if include_import:
        types.append(b"\x60\x01\x7f\x00")
    sec_type = _wasm_section(1, _uleb128(len(types)) + b"".join(types))

    sections: list[bytes] = [b"\x00asm\x01\x00\x00\x00", sec_type]

    func_offset = 0
    if include_import:
        # Import section (id=2): env.log(i32) -> ()
        imp_body = _uleb128(1) + _wasm_str("env") + _wasm_str("log") + b"\x00" + _uleb128(2)
        sections.append(_wasm_section(2, imp_body))
        func_offset = 1

    # Function section (id=3): local func 0 -> type 0, local func 1 -> type 1
    sec_func = _wasm_section(3, _uleb128(2) + _uleb128(0) + _uleb128(1))
    sections.append(sec_func)

    # Table section (id=4): funcref, flags=0x01, min=1, max=4
    sec_table = _wasm_section(4, _uleb128(1) + b"\x70\x01" + _uleb128(1) + _uleb128(4))
    sections.append(sec_table)

    # Memory section (id=5): flags=0x01, min=1, max=2
    sec_mem = _wasm_section(5, _uleb128(1) + b"\x01" + _uleb128(1) + _uleb128(2))
    sections.append(sec_mem)

    # Global section (id=6):
    #   global 0: f64 const(0x00) f64.const(bias_f64) end
    #   global 1: i32 var(0x01) i32.const(42) end
    g0 = b"\x7c\x00\x44" + struct.pack("<d", bias_f64) + b"\x0b"
    g1 = b"\x7f\x01\x41\x2a\x0b"
    sec_global = _wasm_section(6, _uleb128(2) + g0 + g1)
    sections.append(sec_global)

    # Export section (id=7)
    exp_entries = [
        _wasm_str("score") + b"\x00" + _uleb128(func_offset + 0),
        _wasm_str("add_i32") + b"\x00" + _uleb128(func_offset + 1),
        _wasm_str("tbl") + b"\x01" + _uleb128(0),
        _wasm_str("memory") + b"\x02" + _uleb128(0),
        _wasm_str("scale") + b"\x03" + _uleb128(0),
        _wasm_str("bias_i32") + b"\x03" + _uleb128(1),
    ]
    sec_export = _wasm_section(7, _uleb128(len(exp_entries)) + b"".join(exp_entries))
    sections.append(sec_export)

    # Code section (id=10):
    #   body 0: 0 locals | local.get 0 | f64.const mul_const | f64.mul | global.get 0 | add_op | end
    body0_instrs = (
        b"\x00\x20\x00\x44"
        + struct.pack("<d", mul_const)
        + b"\xa2\x23\x00"
        + bytes([add_op])
        + b"\x0b"
    )
    #   body 1: 0 locals | local.get 0 | local.get 1 | i32.add | end
    body1_instrs = b"\x00\x20\x00\x20\x01\x6a\x0b"
    sec_code = _wasm_section(
        10,
        _uleb128(2)
        + _uleb128(len(body0_instrs))
        + body0_instrs
        + _uleb128(len(body1_instrs))
        + body1_instrs,
    )
    sections.append(sec_code)

    # Custom section (id=0) at end to confirm custom section handling
    sec_custom = _wasm_section(0, _wasm_str("bathos.meta") + b"wp33")
    sections.append(sec_custom)

    return b"".join(sections)


def _find_real_node() -> str:
    from bathos_parity_runner.adapter import _find_node_binary

    found = _find_node_binary()
    if found:
        return found
    pytest.fail("Node.js binary not found on PATH or ~/.nvm")


def _make_judgement(jid: str, *, step: str, subject: str) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": jid,
        "step": step,
        "subject": subject,
        "choice": "verified WASM parity criterion",
        "rationale": "Explicit IEEE-754 f64 parity bound against Python scoring reference.",
        "alternatives": [
            {
                "option": "l2_norm_relative",
                "why_set_aside": "Elementwise within_tolerance gives tighter per-score guarantee.",
            }
        ],
        "wrong_if": "Fails if WASM arithmetic differs from reference scoring formula.",
        "actor": {"kind": "person", "name": "Marielle Test"},
        "trace": {"excerpt_sha256": "b" * 64, "event_range": [1, 4]},
        "created_at": "2026-12-15T10:00:00+00:00",
    }
    rec: JudgementRecord = parse_judgement(raw)
    return rec.to_dict()


def _make_wasm_declaration(
    *,
    record_id: str,
    ref_exe_sha: str,
    mode: str = "confirmatory",
    inputs_vec: list[float] | None = None,
) -> dict[str, Any]:
    pool = list(STANDARD_POOL_CRITICAL_1_0_0)
    jdg1 = "jdg_1a2b3c4d5e6f7890"
    jdg2 = "jdg_2a2b3c4d5e6f7890"
    commit_sha = hashlib.sha256(b"wp33-ref-commit").hexdigest()[:40]
    reg_sha = hashlib.sha256(b"wp33-registry").hexdigest()
    dump_sha = hashlib.sha256(b"wp33-tol-dump").hexdigest()
    nc_sha = hashlib.sha256(b"wp33-nc").hexdigest()[:8]
    vec = inputs_vec if inputs_vec is not None else [1.0, 2.0, 3.0]
    return {
        "parity": {
            "schema_version": "1.0.0",
            "record_id": record_id,
            "prong": "reimplementation",
            "layer_under_test": "model",
            "instrumentation": "black_box",
            "mode": mode,
            "strictness": "inconclusive_blocks",
            "prior_runs": [],
            "control": False,
            "badge_min_tier": "toy",
        },
        "implementation": {
            "name": "wp33-wasm-scorer",
            "repo": "https://git.local/wp33-wasm",
            "licence": "Apache-2.0",
            "third_party": False,
            "paths": ["targets/toy_score.wasm"],
        },
        "reference": [
            {
                "id": "ref_impl",
                "role": "comparator",
                "kind": "reference_implementation",
                "licence": "Apache-2.0",
                "identity": {
                    "commit": commit_sha,
                    "repo": "https://git.local/wp33-ref",
                    "entrypoint": "targets.ref_scorer:compute",
                    "executable_sha256": ref_exe_sha,
                },
            }
        ],
        "registry": {
            "registry_id": reg_sha,
            "drift_status_max_age_days": 30,
        },
        "use": [
            {
                "id": "use_score",
                "purpose": "Verify WASM toy scoring function matches Python reference",
                "output_type": "scores",
                "quantity": "dense float64 score vector",
                "parity_kind": "within_tolerance",
                "metric": {
                    "id": "within_tolerance",
                    "impl": "bathos.parity.metrics:within_tolerance@builtin",
                },
                "negative_control": {
                    "kind": "mutant",
                    "impl": f"tests.parity.mutants:wp33_wasm_mutant@{nc_sha}",
                    "expect": "fail",
                },
                "judgement_id": jdg1,
                "precedent": {"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
            }
        ],
        "tolerance": [
            {
                "id": "tol_score",
                "dtype": "float64",
                "applies_to": ["model"],
                "atol": 1e-12,
                "rtol": 1e-12,
                "basis": "published_precision",
                "basis_evidence": {
                    "bound": {"atol": 1e-12, "rtol": 1e-12},
                    "source": "IEEE-754 f64 arithmetic",
                    "dump_sha256": dump_sha,
                },
                "judgement_id": jdg2,
            }
        ],
        "cell_plan": [
            {
                "cell_id": "cell_score",
                "use_id": "use_score",
                "component_id": "model",
                "knob_setting": {"precision": "fp64"},
                "axis_value": {"input": "toy_vec"},
                "axis": {"input": "toy_vec"},
                "data_tier": "toy",
                "pairing": "live",
                "pooling_rule": "all_runs",
                "tolerance_id": "tol_score",
                "inputs": {"vec": vec},
            }
        ],
        "environment": {
            "pool_critical": pool,
            "frameworks": {"ours": [], "reference": []},
        },
    }


def _seed_store_for_decl(
    tmp_path: Path,
    decl: dict[str, Any],
    *,
    store_name: str = "parity_store",
) -> tuple[ParityStore, Path, Path]:
    store_root = tmp_path / store_name
    store_root.mkdir(parents=True, exist_ok=True)
    store = ParityStore(store_root)
    cat_dir = tmp_path / f"{store_name}_cat"
    init_catalog(cat_dir)

    ref_commit = str(decl["reference"][0]["identity"]["commit"])
    snap = RegistrySnapshot.build(ReferenceSurface(commits={"model": ref_commit}, knobs=()), (), ())
    decl["registry"]["registry_id"] = snap.registry_id
    save_registry(store, snap)

    from bathos.registry.models import DriftRecord
    from bathos.registry.store import save_drift_record

    save_drift_record(
        store,
        DriftRecord(
            drift_run_id="drift_wp33_1",
            registry_id=snap.registry_id,
            status="pass",
            status_detail="pass",
            timestamp="2026-12-15T10:00:00+00:00",
        ),
    )

    nc_run = Run(
        id="run_nc_wp33_1",
        project_slug=str(decl["implementation"]["name"]),
        command="parity-nc-wasm-mutant",
        argv=["mutant"],
        git_hash=ref_commit,
        git_branch="main",
        git_dirty=False,
        exit_code=0,
        status="completed",
    )
    write_run(nc_run, catalog_dir=cat_dir)
    write_negative_control_evidence(
        store=store,
        record_id=str(decl["parity"]["record_id"]),
        use_id="use_score",
        run_id=nc_run.id,
        actor={"kind": "person", "name": "Independent Reviewer"},
        ours_arrays={"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)},
        reference_arrays={"scores": np.array([3.5, 5.5, 7.5], dtype=np.float64)},
        compared_calls=matching_both_sides({"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)}, {"scores": np.array([3.5, 5.5, 7.5], dtype=np.float64)}),
    )

    jdg_path = tmp_path / f"{store_name}_judgements.jsonl"
    judgements = [
        _make_judgement("jdg_1a2b3c4d5e6f7890", step="choose_metric", subject="use_score"),
        _make_judgement("jdg_2a2b3c4d5e6f7890", step="set_tolerance", subject="tol_score"),
    ]
    jdg_path.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in judgements),
        encoding="utf-8",
    )
    return store, cat_dir, jdg_path


def _install_python_reference(work_dir: Path) -> tuple[Path, str]:
    targets = work_dir / "targets"
    targets.mkdir(parents=True, exist_ok=True)
    ref_py = targets / "ref_scorer.py"
    ref_py.write_text(
        (
            "def compute(*, inputs, knobs):\n"
            "    _ = knobs\n"
            "    vec = inputs.get('vec', [1.0, 2.0, 3.0])\n"
            "    return {'scores': [float(x) * 2.0 + 1.5 for x in vec]}\n"
        ),
        encoding="utf-8",
    )
    ref_sha = hashlib.sha256(ref_py.read_bytes()).hexdigest()
    ref_commit = hashlib.sha256(b"wp33-ref-commit").hexdigest()[:40]
    ref_manifest = work_dir / "ref_py.toml"
    ref_manifest.write_text(
        f"""
[adapter]
kind = "python_callable"
instrumentation = "black_box"
timeout_s = 15.0

[target]
name = "python-scorer-ref"
callable = "targets.ref_scorer:compute"
commit = "{ref_commit}"
executable_sha256 = "{ref_sha}"
determinism_reruns = 2

[knobs]
precision = "--precision"

[io]
output_format = "json"

[env]
version_cmd = ["{sys.executable}", "--version"]
""",
        encoding="utf-8",
    )
    return ref_manifest, ref_sha


# ---------------------------------------------------------------------------
# Acceptance Test: Real Node WASM execution vs Python reference -> PASSES report
# ---------------------------------------------------------------------------


def test_acceptance_wasm_node_against_python_reference_ingest_grade_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.adapter import capture_foreign_env, load_adapter_manifest
    from cisternal_core.pack import read_unit_member

    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    node_bin = _find_real_node()

    targets = tmp_path / "targets"
    targets.mkdir(parents=True, exist_ok=True)
    wasm_path = targets / "toy_score.wasm"
    wasm_bytes = build_toy_scoring_wasm()
    wasm_path.write_bytes(wasm_bytes)
    wasm_sha = hashlib.sha256(wasm_bytes).hexdigest()

    ref_manifest, ref_sha = _install_python_reference(tmp_path)
    ours_commit = hashlib.sha256(b"wp33-wasm-commit").hexdigest()[:40]
    ours_manifest = tmp_path / "ours_wasm_node.toml"
    ours_manifest.write_text(
        f"""
[adapter]
kind = "wasm"
instrumentation = "black_box"
timeout_s = 20.0

[target]
name = "toy-wasm-scorer"
wasm_path = "targets/toy_score.wasm"
engine = "node"
engine_binary = "{node_bin}"
function = "score"
flags = ["--no-warnings"]
commit = "{ours_commit}"
determinism_reruns = 2

[knobs]
precision = "--precision"

[io]
map_field = "vec"
output_name = "scores"
output_format = "json"
""",
        encoding="utf-8",
    )

    # Verify foreign env capture fields for WASM.
    parsed = load_adapter_manifest(ours_manifest)
    f_env = capture_foreign_env(parsed, base_dir=tmp_path)
    assert f_env["engine"] == "node"
    assert f_env["engine_binary"] == str(Path(node_bin).resolve())
    assert f_env["engine_sha256"] == hashlib.sha256(Path(node_bin).read_bytes()).hexdigest()
    assert f_env["wasm_sha256"] == wasm_sha
    assert f_env["flags"] == ["--no-warnings"]
    assert f_env["engine_version"].startswith("v")
    assert f_env["env_completeness"] == "complete"
    assert f_env["groups"]["wasm"]["status"] == "captured"

    decl = _make_wasm_declaration(record_id="wp33-wasm-accept", ref_exe_sha=ref_sha)
    store, cat_dir, jdg_path = _seed_store_for_decl(tmp_path, decl)
    decl_toml = tmp_path / "decl.bth.toml"
    decl_toml.write_text(tomlkit.dumps(decl), encoding="utf-8")

    declare_parity_record(decl_toml, parity_store=store.root, repo_root=REPO_ROOT)

    runner_bin = str(Path(sys.executable).parent / "parity-run")
    bth_bin = str(Path(sys.executable).parent / "bth")

    p_run = subprocess.run(
        [
            runner_bin,
            str(ours_manifest),
            "--declaration",
            str(decl_toml),
            "--reference-adapter",
            str(ref_manifest),
            "--judgements",
            str(jdg_path),
            "--out",
            str(tmp_path / "runner_out"),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_run.returncode == 0, p_run.stderr
    run_out = json.loads(p_run.stdout)
    bundle_dir = Path(run_out["bundle_dir"])
    assert verify_unit_pack(bundle_dir)

    stored_env = json.loads(read_unit_member(bundle_dir, "env/ours_env.json").decode("utf-8"))
    assert stored_env["engine"] == "node"
    assert stored_env["wasm_sha256"] == wasm_sha
    assert stored_env["groups"]["wasm"]["engine_sha256"] == f_env["engine_sha256"]

    p_ing = subprocess.run(
        [
            bth_bin,
            "parity",
            "ingest",
            str(bundle_dir),
            "--parity-store",
            str(store.root),
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_ing.returncode == 0, p_ing.stderr
    ing_out = json.loads(p_ing.stdout)
    assert ing_out["ok"] is True

    main_cid = compute_cell_id(
        "model",
        "use_score",
        {"precision": "fp64"},
        {"input": "toy_vec"},
        "toy",
        "live",
    )
    assert ing_out["ingested_cells"] == [main_cid]

    audit = audit_parity_store(parity_store=store.root)
    assert audit["ok"] is True, audit

    result_path = tmp_path / "result.json"
    report_path = tmp_path / "report.json"
    p_grade = subprocess.run(
        [
            bth_bin,
            "parity",
            "grade",
            str(decl_toml),
            "--parity-store",
            str(store.root),
            "--catalog-dir",
            str(cat_dir),
            "--out",
            str(result_path),
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_grade.returncode == 0, p_grade.stderr
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["cells"][0]["verdict"] == "pass", result["cells"][0]["flags"]

    _, report_body = build_parity_report(
        result_path,
        decl_path=decl_toml,
        output_path=report_path,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    t0 = report_body["badge"]["t0"]
    t1 = report_body["badge"]["t1"]
    assert "PASSES" in t0 and "PASSES" in t1
    assert validate_badge(t0, t1, report_body) == []
    assert "What this run can and cannot establish" in render_report_markdown(report_body)
    assert "What this run can and cannot establish" in render_report_html(report_body)

    rec_audit = audit_parity_record(
        result_path,
        decl_path=decl_toml,
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit["ok"] is True, rec_audit["breaks"]


# ---------------------------------------------------------------------------
# Engine tests: Node auto-detection, WASI stdio, wasmtime CLI shim, browser hook
# ---------------------------------------------------------------------------


def test_wasm_engine_variants_wasmtime_node_autodetect_and_browser(tmp_path: Path) -> None:
    from bathos_parity_runner.adapter import (
        capture_foreign_env,
        invoke_adapter,
        parse_adapter_manifest,
        resolve_wasm_engine,
    )

    real_node = _find_real_node()
    wasm_path = tmp_path / "toy.wasm"
    wasm_path.write_bytes(build_toy_scoring_wasm())

    # 1. Node auto-detection + multi-arg integer function add_i32(a, b)
    node_auto = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasm-node-auto",
                "wasm_path": str(wasm_path),
                "engine": "node",
                "function": "add_i32",
                "arg_names": ["a", "b"],
            },
            "io": {"output_name": "sum", "output_format": "json"},
        }
    )
    node_info = resolve_wasm_engine(node_auto, base_dir=tmp_path)
    assert node_info["found"] is True
    assert Path(node_info["binary"]).name == "node"
    out_i32 = invoke_adapter(
        node_auto,
        inputs={"a": 19, "b": 23},
        knobs={},
        workdir=tmp_path / "w_node_i32",
        base_dir=tmp_path,
    )
    assert out_i32 == {"sum": 42}

    # 2. wasmtime CLI invocation + output parsing via deterministic executable shim backed by real Node
    wasmtime_shim = tmp_path / "wasmtime"
    wasmtime_shim.write_text(
        f"""#!{sys.executable}
import json, subprocess, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("wasmtime-cli 24.0.1 (shim)")
    sys.exit(0)
if "--invoke" in args:
    idx = args.index("--invoke")
    fn = args[idx + 1]
    pos = args[idx + 2:]
    if pos and pos[0] == "--":
        pos = pos[1:]
    wasm_file = pos[0]
    call_args = [float(a) if "." in a else int(a) for a in pos[1:]]
    js = (
        "const fs=require('fs');"
        "const b=fs.readFileSync(process.argv[1]);"
        "const fn=process.argv[2];"
        "const a=JSON.parse(process.argv[3]);"
        "WebAssembly.instantiate(b).then(({{instance}})=>console.log(String(instance.exports[fn](...a))));"
    )
    res = subprocess.run(["{real_node}", "-e", js, wasm_file, fn, json.dumps(call_args)], capture_output=True, text=True, check=True)
    sys.stdout.write(res.stdout)
    sys.exit(0)
# WASI stdio mode
req = json.loads(sys.stdin.read())
vec = req["inputs"]["vec"]
sys.stdout.write(json.dumps({{"scores": [x * 2.0 + 1.5 for x in vec]}}))
""",
        encoding="utf-8",
    )
    wasmtime_shim.chmod(0o755)

    wt_manifest = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "wasm": {
                "wasm_path": str(wasm_path),
                "engine": "wasmtime",
                "engine_binary": str(wasmtime_shim),
                "function": "score",
                "flags": ["-O", "opt-level=0"],
            },
            "io": {"map_field": "vec", "output_name": "scores", "output_format": "json"},
        }
    )
    wt_env = capture_foreign_env(wt_manifest, base_dir=tmp_path)
    assert wt_env["engine"] == "wasmtime"
    assert wt_env["engine_version"] == "wasmtime-cli 24.0.1 (shim)"
    assert wt_env["engine_binary"] == str(wasmtime_shim.resolve())
    assert wt_env["flags"] == ["-O", "opt-level=0"]
    assert wt_env["env_completeness"] == "complete"

    wt_workdir = tmp_path / "w_wt"
    wt_workdir.mkdir()
    wt_out = invoke_adapter(
        wt_manifest,
        inputs={"vec": [1.0, 2.0, 3.0]},
        knobs={},
        workdir=wt_workdir,
        base_dir=tmp_path,
    )
    assert wt_out == {"scores": [3.5, 5.5, 7.5]}

    # wasmtime WASI stdio mode (no function specified)
    wt_wasi = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wt-wasi",
                "wasm_path": str(wasm_path),
                "engine": "wasmtime",
                "engine_binary": str(wasmtime_shim),
                "invocation_mode": "wasi_stdio",
            },
            "io": {"output_format": "json"},
        }
    )
    wt_wasi_out = invoke_adapter(
        wt_wasi,
        inputs={"vec": [2.0, 4.0]},
        knobs={},
        workdir=wt_workdir,
        base_dir=tmp_path,
    )
    assert wt_wasi_out == {"scores": [5.5, 9.5]}

    # 3. Headless browser runner hook when configured
    browser_hook = tmp_path / "headless_browser_hook.py"
    browser_hook.write_text(
        f"""#!{sys.executable}
import json, subprocess, sys
if "--version" in sys.argv:
    print("chromium-headless-hook 130.0")
    sys.exit(0)
req = json.loads(sys.stdin.read())
js = (
    "const fs=require('fs');"
    "const req=JSON.parse(fs.readFileSync(0,'utf8'));"
    "const b=fs.readFileSync(req.wasm_path);"
    "WebAssembly.instantiate(b).then(({{instance}})=>{{"
    "const fn=instance.exports[req.function];"
    "const vals=req.calls.map(c=>fn(...c));"
    "process.stdout.write(JSON.stringify({{[req.output_name]: req.mapped?vals:vals[0]}}));"
    "}});"
)
res = subprocess.run(["{real_node}", "-e", js], input=json.dumps(req), capture_output=True, text=True, check=True)
sys.stdout.write(res.stdout)
""",
        encoding="utf-8",
    )
    browser_hook.chmod(0o755)
    browser_manifest = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasm-browser",
                "wasm_path": str(wasm_path),
                "engine": "browser",
                "browser_cmd": [str(browser_hook)],
                "function": "score",
                "flags": ["--headless"],
            },
            "io": {"map_field": "vec", "output_name": "scores", "output_format": "json"},
        }
    )
    br_env = capture_foreign_env(browser_manifest, base_dir=tmp_path)
    assert br_env["engine"] == "browser"
    assert br_env["engine_version"] == "chromium-headless-hook 130.0"
    assert br_env["flags"] == ["--headless"]
    assert br_env["env_completeness"] == "complete"
    br_workdir = tmp_path / "w_browser"
    br_workdir.mkdir()
    br_out = invoke_adapter(
        browser_manifest,
        inputs={"vec": [1.0, 2.0]},
        knobs={},
        workdir=br_workdir,
        base_dir=tmp_path,
    )
    br_out = invoke_adapter(
        browser_manifest,
        inputs={"vec": [1.0, 2.0]},
        knobs={},
        workdir=br_workdir,
        base_dir=tmp_path,
    )
    assert br_out == {"scores": [3.5, 5.5]}

    # Also test `engine = "auto"` with explicit `engine_binary`
    auto_manifest = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasm-auto-node",
                "wasm_path": str(wasm_path),
                "engine": "auto",
                "engine_binary": real_node,
                "function": "add_i32",
                "arg_names": ["a", "b"],
            },
            "io": {"output_name": "sum", "output_format": "json"},
        }
    )
    auto_info = resolve_wasm_engine(auto_manifest, base_dir=tmp_path)
    assert auto_info["found"] is True
    assert auto_info["engine"] == "node"
    assert invoke_adapter(
        auto_manifest,
        inputs={"a": 10, "b": 5},
        knobs={},
        workdir=tmp_path / "w_auto",
        base_dir=tmp_path,
    ) == {"sum": 15}


# ---------------------------------------------------------------------------
# P1/P2 Regressions: f64 preservation, NaN/Inf/-0.0, WASI proc_exit, negative args
# ---------------------------------------------------------------------------


def _build_f64_edge_wasm() -> bytes:
    """Build a WASM module with id_f64(x: f64) -> f64, noop() -> (), and i64 import."""
    sec_type = _wasm_section(
        1,
        _uleb128(3)
        + b"\x60\x01\x7c\x01\x7c"  # type 0: (f64) -> f64
        + b"\x60\x00\x00"  # type 1: () -> ()
        + b"\x60\x00\x01\x7e",  # type 2: () -> i64
    )
    sec_imp = _wasm_section(
        2,
        _uleb128(1) + _wasm_str("env") + _wasm_str("get_i64") + b"\x00" + _uleb128(2),
    )
    sec_func = _wasm_section(3, _uleb128(2) + _uleb128(0) + _uleb128(1))
    sec_exp = _wasm_section(
        7,
        _uleb128(2)
        + _wasm_str("id_f64")
        + b"\x00"
        + _uleb128(1)
        + _wasm_str("noop")
        + b"\x00"
        + _uleb128(2),
    )
    body0 = b"\x00\x20\x00\x0b"  # local.get 0; end
    body1 = b"\x00\x0b"  # end
    sec_code = _wasm_section(
        10,
        _uleb128(2) + _uleb128(len(body0)) + body0 + _uleb128(len(body1)) + body1,
    )
    return b"".join([b"\x00asm\x01\x00\x00\x00", sec_type, sec_imp, sec_func, sec_exp, sec_code])


def _build_wasi_exit_wasm(exit_code: int = 7) -> bytes:
    """Build a minimal WASI module exporting _start that calls proc_exit(exit_code)."""
    sec_type = _wasm_section(
        1,
        _uleb128(2)
        + b"\x60\x01\x7f\x00"  # type 0: (i32) -> ()
        + b"\x60\x00\x00",  # type 1: () -> ()
    )
    sec_imp = _wasm_section(
        2,
        _uleb128(1)
        + _wasm_str("wasi_snapshot_preview1")
        + _wasm_str("proc_exit")
        + b"\x00"
        + _uleb128(0),
    )
    sec_func = _wasm_section(3, _uleb128(1) + _uleb128(1))
    sec_mem = _wasm_section(5, _uleb128(1) + b"\x00" + _uleb128(1))
    sec_exp = _wasm_section(
        7,
        _uleb128(2)
        + _wasm_str("memory")
        + b"\x02"
        + _uleb128(0)
        + _wasm_str("_start")
        + b"\x00"
        + _uleb128(1),
    )
    body = b"\x00\x41" + _uleb128(exit_code) + b"\x10\x00\x0b"
    sec_code = _wasm_section(10, _uleb128(1) + _uleb128(len(body)) + body)
    return b"".join(
        [b"\x00asm\x01\x00\x00\x00", sec_type, sec_imp, sec_func, sec_mem, sec_exp, sec_code]
    )


def test_wasm_f64_preservation_special_floats_and_wasi_exit_code(tmp_path: Path) -> None:
    from bathos_parity_runner.adapter import (
        AdapterExecutionError,
        invoke_adapter,
        parse_adapter_manifest,
    )
    from bathos_parity_runner.npy_writer import to_payload

    real_node = _find_real_node()
    edge_wasm = tmp_path / "edge.wasm"
    edge_wasm.write_bytes(_build_f64_edge_wasm())

    # 1. Whole-number float64 (3.0, 0.0), -0.0, NaN, Inf, -Inf preserved as <f8 float64 in Node!
    node_edge = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasm-edge",
                "wasm_path": str(edge_wasm),
                "engine": "node",
                "engine_binary": real_node,
                "function": "id_f64",
            },
            "io": {"map_field": "vec", "output_name": "vals", "output_format": "npy"},
        }
    )
    out = invoke_adapter(
        node_edge,
        inputs={"vec": [3.0, -0.0, float("nan"), float("inf"), float("-inf")]},
        knobs={},
        workdir=tmp_path / "w_edge",
        base_dir=tmp_path,
    )
    vals = out["vals"]
    assert len(vals) == 5
    assert isinstance(vals[0], float) and vals[0] == 3.0
    assert isinstance(vals[1], float) and vals[1] == 0.0 and math.copysign(1.0, vals[1]) < 0.0
    assert isinstance(vals[2], float) and math.isnan(vals[2])
    assert isinstance(vals[3], float) and vals[3] == float("inf")
    assert isinstance(vals[4], float) and vals[4] == float("-inf")

    whole_only = invoke_adapter(
        node_edge,
        inputs={"vec": [3.0, 0.0]},
        knobs={},
        workdir=tmp_path / "w_whole",
        base_dir=tmp_path,
    )
    assert all(isinstance(v, float) for v in whole_only["vals"])
    assert to_payload(whole_only["vals"]).dtype == "<f8"

    # Void () -> () export returns None cleanly (plus i64 import stubbed as 0n without TypeError)
    node_void = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasm-void",
                "wasm_path": str(edge_wasm),
                "engine": "node",
                "engine_binary": real_node,
                "function": "noop",
            },
            "io": {"output_name": "res", "output_format": "json"},
        }
    )
    assert invoke_adapter(
        node_void,
        inputs={},
        knobs={},
        workdir=tmp_path / "w_void",
        base_dir=tmp_path,
    ) == {"res": None}

    # 2. wasmtime --invoke preserves <f8 float on whole numbers AND passes `--` before negative args
    argv_log = tmp_path / "wt_argv.json"
    wt_shim = tmp_path / "wasmtime"
    wt_shim.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
pathlib.Path({str(argv_log)!r}).write_text(json.dumps(args), encoding="utf-8")
if "--invoke" in args:
    idx = args.index("--invoke")
    fn = args[idx + 1]
    pos = args[idx + 2:]
    if pos and pos[0] == "--":
        pos = pos[1:]
    # pos[0] is wasm_path, pos[1] is arg
    val = float(pos[1])
    print("3" if val == 3.0 else str(val))
    sys.exit(0)
""",
        encoding="utf-8",
    )
    wt_shim.chmod(0o755)
    wt_edge = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "wasm": {
                "wasm_path": str(edge_wasm),
                "engine": "wasmtime",
                "engine_binary": str(wt_shim),
                "function": "id_f64",
            },
            "io": {"map_field": "vec", "output_name": "vals", "output_format": "npy"},
        }
    )
    wt_res = invoke_adapter(
        wt_edge,
        inputs={"vec": [3.0, -2.5]},
        knobs={},
        workdir=tmp_path / "w_wt_edge",
        base_dir=tmp_path,
    )
    assert all(isinstance(v, float) for v in wt_res["vals"])
    assert wt_res["vals"] == [3.0, -2.5]
    assert to_payload(wt_res["vals"]).dtype == "<f8"
    logged_argv = json.loads(argv_log.read_text(encoding="utf-8"))
    assert "--" in logged_argv and logged_argv[logged_argv.index("--") + 1] == str(
        edge_wasm.resolve()
    )

    # 3. Node wasi_stdio propagates non-zero WASI proc_exit(7) instead of swallowing it!
    wasi_exit_wasm = tmp_path / "exit7.wasm"
    wasi_exit_wasm.write_bytes(_build_wasi_exit_wasm(7))
    wasi_manifest = parse_adapter_manifest(
        {
            "adapter": {"kind": "wasm", "timeout_s": 15.0},
            "target": {
                "name": "wasi-exit7",
                "wasm_path": str(wasi_exit_wasm),
                "engine": "node",
                "engine_binary": real_node,
                "invocation_mode": "wasi_stdio",
            },
            "io": {"output_format": "json"},
        }
    )
    with pytest.raises(AdapterExecutionError, match="rc=7"):
        invoke_adapter(
            wasi_manifest,
            inputs={},
            knobs={},
            workdir=tmp_path / "w_wasi_exit",
            base_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# NC-1: Planted arithmetic change in .wasm module -> expected cells fail
# ---------------------------------------------------------------------------


def test_nc_wasm_planted_arithmetic_mutant_fails(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    node_bin = _find_real_node()
    targets = tmp_path / "targets"
    targets.mkdir(parents=True, exist_ok=True)
    # Plant arithmetic change: mul_const=3.0 (instead of 2.0) and f64.sub (0xA1 instead of f64.add 0xA0)
    mutant_wasm = targets / "toy_score_mutant.wasm"
    mutant_wasm.write_bytes(build_toy_scoring_wasm(mul_const=3.0, add_op=0xA1))

    ref_manifest, ref_sha = _install_python_reference(tmp_path)
    ours_manifest = tmp_path / "ours_mutant.toml"
    ours_manifest.write_text(
        f"""
[adapter]
kind = "wasm"
instrumentation = "black_box"

[target]
name = "toy-wasm-mutant"
wasm_path = "targets/toy_score_mutant.wasm"
engine = "node"
engine_binary = "{node_bin}"
function = "score"
determinism_reruns = 2

[knobs]
precision = "--precision"

[io]
map_field = "vec"
output_name = "scores"
output_format = "json"
""",
        encoding="utf-8",
    )

    decl = _make_wasm_declaration(record_id="wp33-nc-mutant", ref_exe_sha=ref_sha)
    store, cat_dir, jdg_path = _seed_store_for_decl(tmp_path, decl, store_name="mutant_store")
    decl_toml = tmp_path / "decl.bth.toml"
    decl_toml.write_text(tomlkit.dumps(decl), encoding="utf-8")
    declare_parity_record(decl_toml, parity_store=store.root, repo_root=REPO_ROOT)

    run_res = run_standalone_bundle(
        declaration=decl_toml,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "mutant_runner_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    grade_res = grade_parity_record(
        decl_toml,
        parity_store=store.root,
        catalog_dir=cat_dir,
        output_path=tmp_path / "mutant_result.json",
    )
    assert grade_res.result["cells"][0]["verdict"] == "fail"
    _, report_body = build_parity_report(
        tmp_path / "mutant_result.json",
        decl_path=decl_toml,
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert "FAIL" in report_body["badge"]["t0"]


# ---------------------------------------------------------------------------
# NC-2: Missing engine -> failed: env field AND confirmatory run refused
# ---------------------------------------------------------------------------


def test_nc_wasm_missing_engine_emits_failed_env_and_refuses_confirmatory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.adapter import (
        AdapterExecutionError,
        capture_foreign_env,
        invoke_adapter,
        parse_adapter_manifest,
    )
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.cli import main as parity_run_main
    from bathos_parity_runner.degradation import RunnerPolicyError

    wasm_path = tmp_path / "toy.wasm"
    wasm_path.write_bytes(build_toy_scoring_wasm())
    ref_manifest, ref_sha = _install_python_reference(tmp_path)

    missing_cases = [
        {
            "name": "missing-wasmtime",
            "wasm_path": str(wasm_path),
            "engine": "wasmtime",
            "engine_binary": str(tmp_path / "nonexistent_wasmtime"),
            "function": "score",
        },
        {
            "name": "missing-browser",
            "wasm_path": str(wasm_path),
            "engine": "browser",
            "function": "score",
        },
        {
            "name": "missing-node",
            "wasm_path": str(wasm_path),
            "engine": "node",
            "function": "score",
        },
    ]

    for idx, target_cfg in enumerate(missing_cases):
        if target_cfg["engine"] == "node":
            monkeypatch.setenv("PATH", "")
        else:
            monkeypatch.delenv("BTH_WASM_BROWSER_CMD", raising=False)

        manifest = {
            "adapter": {"kind": "wasm", "instrumentation": "black_box"},
            "target": target_cfg,
            "knobs": {"precision": "--precision"},
            "io": {"map_field": "vec", "output_name": "scores", "output_format": "json"},
        }
        parsed = parse_adapter_manifest(manifest)
        env_cap = capture_foreign_env(parsed, base_dir=tmp_path)
        assert env_cap["engine"] == target_cfg["engine"]
        assert env_cap["engine_binary"] == "failed:missing_engine"
        assert env_cap["engine_version"] == "failed:missing_engine"
        assert env_cap["engine_sha256"] == "failed:missing_engine"
        assert env_cap["env_completeness"] == "failed:missing_engine"
        assert env_cap["groups"]["wasm"]["status"] == "failed:missing_engine"
        assert env_cap["wasm_sha256"] == hashlib.sha256(wasm_path.read_bytes()).hexdigest()

        # Direct invoke_adapter also fails closed.
        with pytest.raises(AdapterExecutionError, match="failed:missing_engine"):
            invoke_adapter(
                parsed,
                inputs={"vec": [1.0]},
                knobs={},
                workdir=tmp_path,
                base_dir=tmp_path,
            )

        # Confirmatory bundle run MUST be refused before executing any units!
        decl = _make_wasm_declaration(record_id=f"wp33-missing-{idx}", ref_exe_sha=ref_sha)
        jdg_path = tmp_path / f"jdg_{idx}.jsonl"
        jdg_path.write_text(
            "".join(
                json.dumps(r, sort_keys=True) + "\n"
                for r in [
                    _make_judgement(
                        "jdg_1a2b3c4d5e6f7890", step="choose_metric", subject="use_score"
                    ),
                    _make_judgement(
                        "jdg_2a2b3c4d5e6f7890", step="set_tolerance", subject="tol_score"
                    ),
                ]
            ),
            encoding="utf-8",
        )
        with pytest.raises(
            RunnerPolicyError, match="Confirmatory parity run refused.*failed:missing_engine"
        ):
            run_standalone_bundle(
                declaration=decl,
                adapter=parsed,
                reference_adapter=ref_manifest,
                out_dir=tmp_path / f"refused_out_{idx}",
                judgements_path=jdg_path,
                base_dir=tmp_path,
            )

        # CLI parity-run returns non-zero exit code 1 on refused confirmatory run.
        adapter_toml = tmp_path / f"missing_{idx}.toml"
        adapter_toml.write_text(tomlkit.dumps(manifest), encoding="utf-8")
        decl_json = tmp_path / f"decl_{idx}.json"
        decl_json.write_text(json.dumps(decl), encoding="utf-8")
        rc = parity_run_main(
            [
                str(adapter_toml),
                "--declaration",
                str(decl_json),
                "--judgements",
                str(jdg_path),
                "--out",
                str(tmp_path / f"cli_refused_{idx}"),
            ]
        )
        assert rc == 1
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# NC-3 & Registry: wasm_exports extractor + entry point + malformed WASM NC
# ---------------------------------------------------------------------------


def test_wasm_exports_extractor_entry_point_and_malformed_nc(tmp_path: Path) -> None:
    from bathos_parity_runner.cli import main as parity_run_main
    from bathos_parity_runner.extractors import (
        WasmBinaryError,
        extract_wasm_exports,
        extract_wasm_exports_from_file,
    )

    wasm_bytes = build_toy_scoring_wasm(include_import=True)
    cands = extract_wasm_exports(wasm_bytes, source="toy.wasm")
    by_name = {c["name"]: c for c in cands}
    assert set(by_name) == {"score", "add_i32", "tbl", "memory", "scale", "bias_i32"}
    assert all(c["extracted"] == "wasm_exports" for c in cands)
    assert all(c["extractor_id"] == "wasm_exports" for c in cands)
    assert all(c["evidence"]["section_id"] == 7 for c in cands)

    # Function descriptor with Type section resolution (shifted by 1 due to import!)
    score_c = by_name["score"]
    assert score_c["export_kind"] == "func"
    assert score_c["export_index"] == 1
    assert score_c["descriptor"]["params"] == ["f64"]
    assert score_c["descriptor"]["results"] == ["f64"]
    assert score_c["descriptor"]["signature"] == "(f64) -> f64"

    add_c = by_name["add_i32"]
    assert add_c["descriptor"]["params"] == ["i32", "i32"]
    assert add_c["descriptor"]["results"] == ["i32"]
    assert add_c["descriptor"]["signature"] == "(i32, i32) -> i32"

    # Global descriptors with parsed defaults
    scale_c = by_name["scale"]
    assert scale_c["export_kind"] == "global"
    assert scale_c["type"] == "f64"
    assert scale_c["default"] == 1.5
    assert scale_c["default_repr"] == "1.5"
    assert scale_c["descriptor"]["mutable"] is False

    bias_c = by_name["bias_i32"]
    assert bias_c["type"] == "i32"
    assert bias_c["default"] == 42
    assert bias_c["descriptor"]["mutable"] is True

    # Memory & Table descriptors
    mem_c = by_name["memory"]
    assert mem_c["export_kind"] == "memory"
    assert mem_c["descriptor"]["min_pages"] == 1
    assert mem_c["descriptor"]["max_pages"] == 2

    tbl_c = by_name["tbl"]
    assert tbl_c["export_kind"] == "table"
    assert tbl_c["descriptor"]["reftype"] == "funcref"
    assert tbl_c["descriptor"]["min"] == 1
    assert tbl_c["descriptor"]["max"] == 4

    # Entry-point registration check in both packages and bathos load_extractor()
    eps = [
        ep
        for ep in importlib.metadata.entry_points(group="bathos.knob_extractors")
        if ep.name == "wasm_exports"
    ]
    ep_values = {ep.value for ep in eps}
    assert "bathos.registry.extractors.wasm_exports:WasmExportsExtractor" in ep_values
    assert "bathos_parity_runner.extractors:WasmExportsExtractor" in ep_values
    assert "wasm_exports" in list_extractors()
    loaded = load_extractor("wasm_exports")
    assert isinstance(loaded, WasmExportsExtractor)

    # Git-backed bathos registry extract + drift integration
    repo = tmp_path / "wasm_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    repo_wasm = repo / "toy_score.wasm"
    repo_wasm.write_bytes(wasm_bytes)
    subprocess.run(["git", "add", "toy_score.wasm"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add wasm"], cwd=repo, check=True)
    pin = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    surface = loaded.extract(repo, pin, config={"repo": "toy_wasm", "wasm_path": "toy_score.wasm"})
    assert surface.extractor == "wasm_exports"
    assert surface.commits == {"toy_wasm": pin}
    assert len(surface.knobs) == 6
    knob_refs = {k.ref for k in surface.knobs}
    assert {"toy_wasm__score", "toy_wasm__scale", "toy_wasm__memory"} <= knob_refs

    # Drift check passes on clean pinned commit
    store_dir = tmp_path / "reg_store"
    cat_dir = tmp_path / "reg_cat"
    init_catalog(cat_dir)
    store = ParityStore(store_dir)
    snap = RegistrySnapshot.build(surface=surface, family="toy_wasm")
    save_registry(
        store, snap, extraction_config={"repo": "toy_wasm", "wasm_path": "toy_score.wasm"}
    )
    drift_res = run_registry_drift(
        snap.registry_id,
        checkout=repo,
        extractor_name="wasm_exports",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert drift_res.exit_code == 0
    assert drift_res.record.status == "pass"

    # CLI parity-run extract-wasm-exports works
    rc_ext = parity_run_main(["extract-wasm-exports", str(repo_wasm)])
    assert rc_ext == 0

    # bth registry extract --extractor wasm_exports CLI discovery & execution
    bth_bin = str(Path(sys.executable).parent / "bth")
    ext_cfg = tmp_path / "wasm_ext_cfg.toml"
    ext_cfg.write_text('repo = "toy_wasm"\nwasm_path = "toy_score.wasm"\n', encoding="utf-8")
    p_bth_ext = subprocess.run(
        [
            bth_bin,
            "registry",
            "extract",
            str(repo),
            "--extractor",
            "wasm_exports",
            "--commit",
            pin,
            "--config",
            str(ext_cfg),
            "--catalog-dir",
            str(cat_dir),
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_bth_ext.returncode == 0, p_bth_ext.stderr
    bth_ext_out = json.loads(p_bth_ext.stdout)
    assert bth_ext_out["ok"] is True
    assert bth_ext_out["extractor"] == "wasm_exports"
    assert bth_ext_out["knob_count"] == 6

    # NC: malformed WASM binaries MUST raise WasmBinaryError cleanly
    malformed_samples: list[tuple[str, bytes]] = [
        ("empty", b""),
        ("too_short", b"\x00asm\x01"),
        ("bad_magic", b"\x7fELF\x01\x00\x00\x00"),
        ("bad_version", b"\x00asm\x02\x00\x00\x00"),
        ("truncated_section", b"\x00asm\x01\x00\x00\x00\x01\x05\x01\x60"),
        (
            "invalid_export_kind",
            b"\x00asm\x01\x00\x00\x00" + _wasm_section(7, b"\x01\x01a\x09\x00"),
        ),
        (
            "oob_export_func_idx",
            b"\x00asm\x01\x00\x00\x00" + _wasm_section(7, b"\x01\x03foo\x00\x00"),
        ),
        (
            "invalid_utf8_export_name",
            b"\x00asm\x01\x00\x00\x00"
            + _wasm_section(1, b"\x01\x60\x00\x00")
            + _wasm_section(3, b"\x01\x00")
            + _wasm_section(7, b"\x01\x02\xff\xfe\x00\x00"),
        ),
        (
            "duplicate_export_name",
            b"\x00asm\x01\x00\x00\x00"
            + _wasm_section(1, b"\x01\x60\x00\x00")
            + _wasm_section(3, b"\x01\x00")
            + _wasm_section(7, b"\x02\x01x\x00\x00\x01x\x00\x00"),
        ),
        (
            "out_of_order_section",
            b"\x00asm\x01\x00\x00\x00" + _wasm_section(3, b"\x00") + _wasm_section(1, b"\x00"),
        ),
        (
            "missing_code_section",
            b"\x00asm\x01\x00\x00\x00"
            + _wasm_section(1, b"\x01\x60\x00\x00")
            + _wasm_section(3, b"\x01\x00"),
        ),
        (
            "invalid_ref_null_reftype",
            b"\x00asm\x01\x00\x00\x00" + _wasm_section(6, b"\x01\x70\x00\xd0\x99\x0b"),
        ),
    ]
    for label, bad_bytes in malformed_samples:
        with pytest.raises(WasmBinaryError, match="."):
            extract_wasm_exports(bad_bytes, source=label)
        bad_file = tmp_path / f"bad_{label}.wasm"
        bad_file.write_bytes(bad_bytes)
        with pytest.raises(WasmBinaryError):
            extract_wasm_exports_from_file(bad_file)
        assert parity_run_main(["extract-wasm-exports", str(bad_file)]) == 1

    # Verify extractor_sha256 covers both wasm_exports.py and bathos_parity_runner/extractors.py
    import bathos_parity_runner.extractors as run_ext_mod

    import bathos.registry.extractors.wasm_exports as wx_mod

    exp_sha_h = hashlib.sha256()
    assert wx_mod.__file__ is not None and run_ext_mod.__file__ is not None
    exp_sha_h.update(Path(wx_mod.__file__).read_bytes())
    exp_sha_h.update(b"\x00")
    exp_sha_h.update(Path(run_ext_mod.__file__).read_bytes())
    assert loaded.extractor_sha256() == exp_sha_h.hexdigest()

    # Duplicate sanitized canonical_name collision ("foo-bar", "foo_bar", "foo.bar") disambiguates cleanly!
    collision_wasm = b"".join(
        [
            b"\x00asm\x01\x00\x00\x00",
            _wasm_section(1, b"\x01\x60\x00\x00"),
            _wasm_section(3, b"\x03\x00\x00\x00"),
            _wasm_section(
                7,
                b"\x03"
                + _wasm_str("foo-bar")
                + b"\x00\x00"
                + _wasm_str("foo_bar")
                + b"\x00\x01"
                + _wasm_str("foo.bar")
                + b"\x00\x02",
            ),
            _wasm_section(10, b"\x03\x02\x00\x0b\x02\x00\x0b\x02\x00\x0b"),
        ]
    )
    col_cands = extract_wasm_exports(collision_wasm, source="col.wasm")
    assert len({c["canonical_name"] for c in col_cands}) == 3
    col_dir = tmp_path / "col_repo"
    col_dir.mkdir()
    (col_dir / "col.wasm").write_bytes(collision_wasm)
    col_surf = loaded.extract(
        col_dir,
        "1" * 40,
        config={"repo": "col_repo", "wasm_path": "col.wasm", "verify_git": False},
    )
    assert len(col_surf.knobs) == 3
    assert "col_repo__foo_bar" in {k.ref for k in col_surf.knobs}

    # Signature change at same export index triggers drift(pinned)
    sig_changed_wasm = b"".join(
        [
            b"\x00asm\x01\x00\x00\x00",
            _wasm_section(1, b"\x01\x60\x01\x7f\x01\x7f"),
            _wasm_section(3, b"\x01\x00"),
            _wasm_section(7, b"\x01" + _wasm_str("score") + b"\x00\x00"),
            _wasm_section(10, b"\x01\x04\x00\x20\x00\x0b"),
        ]
    )
    sig_dir = tmp_path / "sig_changed_repo"
    sig_dir.mkdir()
    (sig_dir / "toy_score.wasm").write_bytes(sig_changed_wasm)
    drift_sig = run_registry_drift(
        snap.registry_id,
        checkout=sig_dir,
        extractor_name="wasm_exports",
        extractor_config={"repo": "toy_wasm", "wasm_path": "toy_score.wasm", "verify_git": False},
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    assert drift_sig.exit_code == 1
    assert drift_sig.record.status == "drift(pinned)"
    assert "toy_wasm__score" in drift_sig.record.changed_refs


def test_nc_ingest_refuses_malformed_or_non_dict_env_json(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle
    from cisternal_core.pack import (
        list_unit_members,
        pack_unit,
        read_unit_member,
        write_unit_record,
    )

    from bathos.parity.ingest import ParityIngestError
    from bathos.parity.store import atomic_write_json

    real_node = _find_real_node()
    targets = tmp_path / "targets"
    targets.mkdir(parents=True, exist_ok=True)
    (targets / "toy_score.wasm").write_bytes(build_toy_scoring_wasm())
    ref_manifest, ref_sha = _install_python_reference(tmp_path)

    ours_manifest = tmp_path / "ours_wasm.toml"
    ours_manifest.write_text(
        f"""
[adapter]
kind = "wasm"
instrumentation = "black_box"

[target]
name = "toy-wasm"
wasm_path = "targets/toy_score.wasm"
engine = "node"
engine_binary = "{real_node}"
function = "score"
determinism_reruns = 1

[io]
map_field = "vec"
output_name = "scores"
output_format = "json"
""",
        encoding="utf-8",
    )
    decl = _make_wasm_declaration(record_id="wp33-bad-env", ref_exe_sha=ref_sha)
    store, _cat_dir, jdg_path = _seed_store_for_decl(tmp_path, decl, store_name="bad_env_store")
    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "run_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )

    bad_dir = tmp_path / "bad_env_bundle"
    bad_dir.mkdir()
    for rel in list_unit_members(run_res.bundle_dir):
        if rel in {"unit.json", "members.idx.json", "members.tar.zst"}:
            continue
        dst = bad_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(read_unit_member(run_res.bundle_dir, rel))

    # Non-dict JSON in env/ours_env.json -> ParityIngestError
    atomic_write_json(bad_dir / "env" / "ours_env.json", [1, 2, 3])
    write_unit_record(bad_dir, input_digest=run_res.declaration_sha256, run_id=run_res.ours_run_id)
    pack_unit(bad_dir)
    with pytest.raises(ParityIngestError, match="must be a JSON object"):
        ingest_parity_bundle(bad_dir, parity_store=store.root)


def test_wasm_map_field_absent_from_arg_names_fails_closed() -> None:
    from bathos_parity_runner.adapter import AdapterExecutionError, _prepare_wasm_export_calls

    with pytest.raises(AdapterExecutionError, match="map_field"):
        _prepare_wasm_export_calls(
            inputs={"vec": [1.0, 2.0], "scale": 3.0},
            knobs={},
            io_spec={"map_field": "vec", "arg_names": ["scale"]},
            target={},
            wasm_sec={},
        )


def test_wasm_map_field_must_be_list_and_named_args_must_exist() -> None:
    from bathos_parity_runner.adapter import AdapterExecutionError, _prepare_wasm_export_calls

    with pytest.raises(AdapterExecutionError, match="map_field"):
        _prepare_wasm_export_calls(
            inputs={"vec": 1.0},
            knobs={},
            io_spec={"map_field": "vec"},
            target={},
            wasm_sec={},
        )
    with pytest.raises(AdapterExecutionError, match="Missing WASM argument"):
        _prepare_wasm_export_calls(
            inputs={"vec": [1.0]},
            knobs={},
            io_spec={"map_field": "vec", "arg_names": ["vec", "missing"]},
            target={},
            wasm_sec={},
        )
    mapped, calls = _prepare_wasm_export_calls(
        inputs={"vec": [1.0, 2.0], "scale": 3.0},
        knobs={},
        io_spec={"map_field": "vec", "arg_names": ["vec", "scale"]},
        target={},
        wasm_sec={},
    )
    assert mapped is True
    assert calls == [[1.0, 3.0], [2.0, 3.0]]
