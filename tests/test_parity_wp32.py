"""WP32 tests: standalone zero-numpy parity-run runner, bth parity ingest, and all NCs."""

from __future__ import annotations

import ast
import builtins
import copy
import hashlib
import http.server
import importlib
import json
import shutil
import socketserver
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import tomlkit
from cisternal_core.compare.protocol import canonical_array_digest
from cisternal_core.pack import (
    list_unit_members,
    pack_unit,
    read_unit_member,
    verify_unit_pack,
    write_unit_record,
)
from cisternal_core.schemas import load_schema

from bathos.parity.audit import audit_parity_store
from bathos.parity.badge import validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import grade_parity_record
from bathos.parity.ingest import (
    FORBIDDEN_BUNDLE_RESULT_KEYS,
    ParityIngestError,
    ParitySchemaDisagreementError,
    ingest_parity_bundle,
)
from bathos.parity.judgement import JudgementRecord, parse_judgement
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
)
from bathos.parity.schema import (
    STANDARD_POOL_CRITICAL_1_0_0,
    compute_cell_id,
    validate_cell_evidence_schema_layer,
    validate_declaration_schema_layer,
    validate_report_schema_layer,
    validate_result_schema_layer,
)
from bathos.parity.store import ParityStore, atomic_write_json
from tests._parity_compared_calls import matching_both_sides

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PKG_DIR = REPO_ROOT / "packages" / "bathos-parity-runner"
RUNNER_SRC_DIR = RUNNER_PKG_DIR / "src" / "bathos_parity_runner"


def _make_judgement(
    jid: str,
    *,
    step: str,
    subject: str,
    choice: str = "verified standalone criterion",
    rationale: str = "Explicit physical criterion confirmed against benchmark specification.",
    wrong_if: str = "Fails if reference output diverges outside float32ulp bound.",
    alternatives: list[dict[str, str]] | None = None,
    actor_kind: str = "person",
) -> dict[str, Any]:
    actor: dict[str, Any] = {
        "kind": actor_kind,
        "name": "Marielle Test" if actor_kind == "person" else "RunnerBot",
    }
    if actor_kind == "agent":
        actor["session_id"] = "sess_wp32_agent"
        actor["model"] = "test-model"
    trace = {
        "excerpt_sha256": "a" * 64,
        "event_range": [1, 5],
    }
    raw: dict[str, Any] = {
        "id": jid,
        "step": step,
        "subject": subject,
        "choice": choice,
        "rationale": rationale,
        "alternatives": (
            alternatives
            if alternatives is not None
            else [
                {
                    "option": "l2_norm_relative",
                    "why_set_aside": "Elementwise max_abs tolerance gives stricter localized error bounds.",
                }
            ]
        ),
        "wrong_if": wrong_if,
        "actor": actor,
        "trace": trace,
        "created_at": "2026-12-14T10:00:00+00:00",
    }
    rec: JudgementRecord = parse_judgement(raw)
    return rec.to_dict()


def _write_judgements_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in records), encoding="utf-8"
    )
    return path


def _make_control_declaration(
    *,
    record_id: str = "wp32-control-rec",
    instrumentation: str = "black_box",
    parity_kind: str = "within_tolerance",
    control: bool = True,
    ref_exe_sha: str | None = None,
    ours_path: str = "targets/ours_target.py",
    extra_cells: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    pool = list(STANDARD_POOL_CRITICAL_1_0_0)
    jdg1 = "jdg_8a1b2c3d4e5f6789"
    jdg2 = "jdg_9a1b2c3d4e5f6789"
    ref_sha = ref_exe_sha or hashlib.sha256(b"ref-exe-seed").hexdigest()
    commit_sha = hashlib.sha256(b"ref-commit-seed").hexdigest()[:40]
    reg_sha = hashlib.sha256(b"wp32-registry-seed").hexdigest()
    dump_sha = hashlib.sha256(b"wp32-tol-dump-seed").hexdigest()
    nc_sha = hashlib.sha256(b"wp32-nc-seed").hexdigest()[:8]
    cell0 = {
        "cell_id": "cell_main",
        "use_id": "use_main",
        "component_id": "model",
        "knob_setting": {"precision": "fp64"},
        "axis_value": {"input": "sample_a"},
        "axis": {"input": "sample_a"},
        "data_tier": "toy",
        "pairing": "live",
        "pooling_rule": "all_runs",
        "tolerance_id": "tol_main",
        "inputs": {"vec": [1.0, 2.0, 3.0]},
    }
    cells = [cell0, *(extra_cells or [])]
    decl: dict[str, Any] = {
        "parity": {
            "schema_version": "1.0.0",
            "record_id": record_id,
            "prong": "reimplementation",
            "layer_under_test": "model",
            "instrumentation": instrumentation,
            "mode": "confirmatory",
            "strictness": "inconclusive_blocks",
            "prior_runs": [],
            "control": control,
            "badge_min_tier": "toy",
        },
        "implementation": {
            "name": "wp32-ref-cli",
            "repo": "https://git.local/wp32-ref",
            "licence": "Apache-2.0",
            "third_party": False,
            "paths": [ours_path],
        },
        "reference": [
            {
                "id": "ref_impl",
                "role": "comparator",
                "kind": "reference_implementation",
                "licence": "Apache-2.0",
                "identity": {
                    "commit": commit_sha,
                    "repo": "https://git.local/wp32-ref",
                    "entrypoint": "targets.ref_callable:compute",
                    "executable_sha256": ref_sha,
                },
            }
        ],
        "registry": {
            "registry_id": reg_sha,
            "drift_status_max_age_days": 30,
        },
        "use": [
            {
                "id": "use_main",
                "purpose": "Control check: reference via CLI vs reference via python_callable",
                "output_type": "scores",
                "quantity": "dense float64 vector",
                "parity_kind": parity_kind,
                "metric": {
                    "id": "within_tolerance",
                    "impl": "bathos.parity.metrics:within_tolerance@builtin",
                },
                "negative_control": {
                    "kind": "mutant",
                    "impl": f"tests.parity.mutants:wp32_mutant@{nc_sha}",
                    "expect": "fail",
                },
                "judgement_id": jdg1,
                "precedent": {"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
            }
        ],
        "tolerance": [
            {
                "id": "tol_main",
                "dtype": "float64",
                "applies_to": ["model"],
                "atol": 1e-12,
                "rtol": 1e-12,
                "basis": "exact_identity" if parity_kind == "bitwise" else "published_precision",
                "basis_evidence": {
                    "bound": {"atol": 1e-12, "rtol": 1e-12},
                    "source": "IEEE-754 double identity control",
                    "dump_sha256": dump_sha,
                },
                "judgement_id": jdg2,
            }
        ],
        "cell_plan": cells,
        "environment": {
            "pool_critical": pool,
            "frameworks": {"ours": [], "reference": []},
        },
    }
    return decl


def _seed_registry_and_nc(
    store: ParityStore,
    decl: dict[str, Any],
    cat_dir: Path,
    *,
    write_nc: bool = True,
) -> None:
    from bathos.catalog import write_run
    from bathos.parity.grader_kinds import write_negative_control_evidence
    from bathos.registry.models import DriftRecord, ReferenceSurface, RegistrySnapshot
    from bathos.registry.store import save_drift_record, save_registry
    from bathos.schema import Run

    ref_commit = str(decl["reference"][0]["identity"].get("commit") or ("a" * 40))
    snap = RegistrySnapshot.build(ReferenceSurface(commits={"model": ref_commit}, knobs=()), (), ())
    decl["registry"]["registry_id"] = snap.registry_id
    save_registry(store, snap)
    save_drift_record(
        store,
        DriftRecord(
            drift_run_id="drift_wp32_1",
            registry_id=snap.registry_id,
            status="pass",
            status_detail="pass",
            timestamp="2026-12-14T10:00:00+00:00",
        ),
    )
    if write_nc:
        nc_run = Run(
            id="run_nc_wp32_1",
            project_slug=str(decl["implementation"]["name"]),
            command="parity-nc-mutant",
            argv=["mutant"],
            git_hash=ref_commit,
            git_branch="main",
            git_dirty=False,
            exit_code=0,
            status="completed",
        )
        cat_dir.mkdir(parents=True, exist_ok=True)
        write_run(nc_run, catalog_dir=cat_dir)
        write_negative_control_evidence(
            store=store,
            record_id=str(decl["parity"]["record_id"]),
            use_id="use_main",
            run_id=nc_run.id,
            actor={"kind": "person", "name": "Independent Reviewer"},
            ours_arrays={"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)},
            reference_arrays={"scores": np.array([2.0, 4.0, 6.0], dtype=np.float64)},
            compared_calls=matching_both_sides({"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)}, {"scores": np.array([2.0, 4.0, 6.0], dtype=np.float64)}),
        )


def _default_judgements() -> list[dict[str, Any]]:
    return [
        _make_judgement("jdg_8a1b2c3d4e5f6789", step="choose_metric", subject="use_main"),
        _make_judgement("jdg_9a1b2c3d4e5f6789", step="set_tolerance", subject="tol_main"),
    ]


def _setup_store(tmp_path: Path) -> ParityStore:
    store_root = tmp_path / "parity_store"
    store_root.mkdir(parents=True, exist_ok=True)
    return ParityStore(store_root)


def _install_reference_targets(work_dir: Path) -> tuple[Path, Path, str, str]:
    targets = work_dir / "targets"
    targets.mkdir(parents=True, exist_ok=True)
    cli_script = targets / "ref_cli.py"
    cli_script.write_text(
        (
            "#!/usr/bin/env python3\n"
            "import argparse, json, sys\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--precision', default='fp64')\n"
            "p.add_argument('--seed', type=int, default=0)\n"
            "ns, _ = p.parse_known_args()\n"
            "req = json.loads(sys.stdin.read())\n"
            "vec = req['inputs'].get('vec', [1.0, 2.0, 3.0])\n"
            "out = [float(x) * 2.0 for x in vec]\n"
            "sys.stdout.write(json.dumps({'scores': out}))\n"
        ),
        encoding="utf-8",
    )
    py_mod = targets / "ref_callable.py"
    py_mod.write_text(
        (
            "def compute(*, inputs, knobs):\n"
            "    _ = knobs\n"
            "    vec = inputs.get('vec', [1.0, 2.0, 3.0])\n"
            "    return {'scores': [float(x) * 2.0 for x in vec]}\n"
        ),
        encoding="utf-8",
    )
    cli_sha = hashlib.sha256(cli_script.read_bytes()).hexdigest()
    py_sha = hashlib.sha256(py_mod.read_bytes()).hexdigest()

    ref_commit = hashlib.sha256(b"ref-commit-seed").hexdigest()[:40]
    ours_commit = hashlib.sha256(b"ours-commit-seed").hexdigest()[:40]
    ours_manifest = work_dir / "ours_cli.toml"
    ours_manifest.write_text(
        f"""
[adapter]
kind = "cli"
instrumentation = "black_box"
timeout_s = 15.0

[target]
name = "ref-cli"
argv = ["{sys.executable}", "{cli_script}"]
commit = "{ours_commit}"
executable_sha256 = "{cli_sha}"
determinism_reruns = 2

[knobs]
precision = "--precision"
seed = "--seed"

[io]
input_mode = "json_stdin"
output_format = "json"

[env]
version_cmd = ["{sys.executable}", "--version"]
""",
        encoding="utf-8",
    )

    ref_manifest = work_dir / "ref_py.toml"
    ref_manifest.write_text(
        f"""
[adapter]
kind = "python_callable"
instrumentation = "black_box"
timeout_s = 15.0

[target]
name = "ref-callable"
callable = "targets.ref_callable:compute"
commit = "{ref_commit}"
executable_sha256 = "{py_sha}"
determinism_reruns = 2

[knobs]
precision = "--precision"
seed = "--seed"

[io]
output_format = "json"

[env]
version_cmd = ["{sys.executable}", "--version"]
""",
        encoding="utf-8",
    )
    return ours_manifest, ref_manifest, cli_sha, py_sha


# ---------------------------------------------------------------------------
# Acceptance Test: reference-vs-itself through two adapters -> control PASSES
# ---------------------------------------------------------------------------


def test_acceptance_reference_via_two_adapters_ingest_grade_control_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _cli_sha, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(
        record_id="wp32-accept-control",
        instrumentation="black_box",
        parity_kind="within_tolerance",
        control=True,
        ref_exe_sha=py_sha,
    )
    cat_dir = tmp_path / "cat_dir"
    _seed_registry_and_nc(store, decl, cat_dir)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    decl_toml = tmp_path / "decl.bth.toml"
    decl_toml.write_text(tomlkit.dumps(decl), encoding="utf-8")

    # Anchor before running to exercise full non-provisional PASSES path, plus control.
    declare_parity_record(decl_toml, parity_store=store.root, repo_root=REPO_ROOT)

    run_res = run_standalone_bundle(
        declaration=decl_toml,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "runner_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    assert verify_unit_pack(run_res.bundle_dir)

    main_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_a"},
        "toy",
        "live",
    )
    ingest_res = ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    assert ingest_res["pre_anchored"] is True
    assert ingest_res["self_attested_ordering"] is False
    assert ingest_res["judgements_imported"] == 2
    assert ingest_res["ingested_cells"] == [main_cid]

    audit = audit_parity_store(parity_store=store.root)
    assert audit["ok"] is True, audit

    grade_res = grade_parity_record(
        decl_toml,
        parity_store=store.root,
        catalog_dir=cat_dir,
        output_path=tmp_path / "result.json",
    )
    result = grade_res.result
    assert result["provenance"] == "standalone"
    assert result["self_attested_ordering"] is False
    assert result["cells"][0]["verdict"] == "pass", result["cells"][0]["flags"]
    assert "what_this_run_can_and_cannot_establish" in result
    assert any(er.get("provenance") == "standalone" for er in result["evidence_runs"])

    _, report_body = build_parity_report(
        tmp_path / "result.json",
        decl_path=decl_toml,
        output_path=tmp_path / "report.json",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    t0 = report_body["badge"]["t0"]
    t1 = report_body["badge"]["t1"]
    assert "PASSES" in t0 and "PASSES" in t1
    assert "control" in t1
    assert "PROVISIONAL" not in t0 and "PROVISIONAL" not in t1
    assert "self-attested ordering" not in t0
    assert validate_badge(t0, t1, report_body) == []

    md = render_report_markdown(report_body)
    html = render_report_html(report_body)
    assert "What this run can and cannot establish" in md
    assert "What this run can and cannot establish" in html

    rec_audit = audit_parity_record(
        tmp_path / "result.json",
        decl_path=decl_toml,
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit["ok"] is True, rec_audit["breaks"]
    assert rec_audit["breaks"] == []


# ---------------------------------------------------------------------------
# NC-1: Core import-graph isolation (AST + runtime with numpy/bathos blocked)
# ---------------------------------------------------------------------------


def test_nc_core_import_graph_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tomllib.loads((RUNNER_PKG_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert deps == ["cisternal-core>=0.1.1"]
    assert pyproject["project"]["optional-dependencies"]["compare"] == [
        "cisternal-core[numpy]>=0.1.1"
    ]

    forbidden = {
        "numpy",
        "bathos",
        "jax",
        "torch",
        "xtrax",
        "pyarrow",
        "duckdb",
        "scipy",
        "jsonschema",
        "pydantic",
    }
    allowed_top = set(sys.stdlib_module_names) | {
        "cisternal_core",
        "bathos_parity_runner",
        "__future__",
    }

    for py_file in sorted(RUNNER_SRC_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if py_file.name == "preview.py" and top == "numpy":
                        continue
                    assert top not in forbidden, (
                        f"{py_file.name} imports forbidden module {alias.name}"
                    )
                    assert top in allowed_top, (
                        f"{py_file.name} imports non-core module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if py_file.name == "preview.py" and top == "numpy":
                    continue
                assert top not in forbidden, (
                    f"{py_file.name} imports forbidden module {node.module}"
                )
                assert top in allowed_top, f"{py_file.name} imports non-core module {node.module}"
                if py_file.name != "preview.py":
                    assert not node.module.startswith("cisternal_core.compare.numpy_backend")

    # Runtime import test blocking numpy, bathos, jax, torch, cisternal_core.compare.numpy_backend
    blocked_prefixes = ("numpy", "bathos.", "jax", "torch", "cisternal_core.compare.numpy_backend")
    orig_import = builtins.__import__

    def _guarded_import(
        name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0
    ) -> Any:
        if name == "bathos" or any(name.startswith(p) for p in blocked_prefixes):
            raise ImportError(f"Blocked optional/heavy dependency in core isolation test: {name}")
        return orig_import(name, globals, locals, fromlist, level)

    for key in list(sys.modules):
        if key == "bathos_parity_runner" or key.startswith("bathos_parity_runner."):
            del sys.modules[key]

    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", _guarded_import)
        for mod_name in (
            "bathos_parity_runner",
            "bathos_parity_runner.schema_validator",
            "bathos_parity_runner.npy_writer",
            "bathos_parity_runner.extractors",
            "bathos_parity_runner.degradation",
            "bathos_parity_runner.adapter",
            "bathos_parity_runner._unit_worker",
            "bathos_parity_runner.unit_runner",
            "bathos_parity_runner.bundle",
            "bathos_parity_runner.cli",
        ):
            mod = importlib.import_module(mod_name)
            assert mod is not None


# ---------------------------------------------------------------------------
# NC-2: Two-validator full-block agreement + ingest disagreement refusal
# ---------------------------------------------------------------------------


def test_nc_two_validator_full_block_agreement() -> None:
    from bathos_parity_runner.schema_validator import (
        validate_cell_evidence_schema,
        validate_declaration_schema,
        validate_report_schema,
        validate_result_schema,
    )

    pub_decl = load_schema("parity_declaration.v1.json")
    expected_blocks = {
        "parity",
        "implementation",
        "reference",
        "reference_set",
        "registry",
        "component",
        "rng",
        "check",
        "shared_stage",
        "provenance",
        "use",
        "tolerance",
        "cell_plan",
        "waiver",
        "assumption",
        "environment",
        "amendment",
        "holdout",
    }
    assert expected_blocks <= set(pub_decl["properties"].keys())

    base = _make_control_declaration()
    base["reference"].append(
        {
            "id": "ref_2",
            "role": "comparator",
            "kind": "sealed_dump",
            "identity": {"dump_sha256": "a" * 64},
            "licence": "MIT",
        }
    )
    base["reference_set"] = {
        "authoritative": "ref_impl",
        "authority_judgement": "jdg_8a1b2c3d4e5f6789",
    }
    base["registry"] = {"registry_id": "a" * 64, "drift_status_max_age_days": 30}
    base["component"] = [
        {
            "id": "model",
            "parent": "",
            "kind": "model",
            "seam": {"adapter": "black_box", "locator": "root"},
        }
    ]
    base["rng"] = {
        "strategy": "deterministic",
        "draw_sites": [{"id": "init", "distribution": "uniform", "shape": [4], "dtype": "float32"}],
    }
    base["check"] = [
        {
            "id": "chk_1",
            "status": "required",
            "kind": "invariant",
            "impl": "pkg.checks:chk@builtin",
            "targets": ["model"],
            "positive_control": {"kind": "unit", "impl": "pkg.checks:pos@builtin"},
            "negative_control": {
                "kind": "mutant",
                "impl": "pkg.checks:neg@builtin",
                "expect": "fail",
            },
        }
    ]
    base["shared_stage"] = [
        {
            "id": "tok",
            "name": "tokenizer",
            "library": "stdlib",
            "version": "1.0",
            "produces": "tokens",
        }
    ]
    base["provenance"] = {
        "spec_sha256": ["a" * 64],
        "level_claimed": "L1",
    }
    base["waiver"] = [
        {
            "cell_selector": "*",
            "reason_code": "out_of_scope",
            "reason_text": "deferred for follow-up",
            "judgement_id": "jdg_8a1b2c3d4e5f6789",
        }
    ]
    base["assumption"] = [
        {"id": "asm_1", "text": "stationary distribution", "load_bearing": True, "status": "probed"}
    ]
    base["amendment"] = {"phase": "pre_results", "reason": "pre-result clarification"}
    base["holdout"] = {"pool": ["cell_h"], "permutation": "seeded", "floor": 0.9}

    cases: list[tuple[str, dict[str, Any]]] = [("all_blocks_valid", base)]

    # Mutate EVERY block into valid/invalid variants and confirm identical verdict between both validators.
    def _case(name: str, mutator: Any) -> None:
        d = copy.deepcopy(base)
        mutator(d)
        cases.append((name, d))

    _case("parity_bad_mode", lambda d: d["parity"].__setitem__("mode", "invalid_mode"))
    _case("implementation_missing_name", lambda d: d["implementation"].pop("name"))
    _case("reference_bad_kind", lambda d: d["reference"][0].__setitem__("kind", "bad_kind"))
    _case("reference_set_missing_when_two", lambda d: d.pop("reference_set"))
    _case("registry_bad_days", lambda d: d["registry"].__setitem__("drift_status_max_age_days", -1))
    _case("component_empty", lambda d: d.__setitem__("component", []))
    _case("rng_bad_strategy", lambda d: d["rng"].__setitem__("strategy", "bogus"))
    _case("check_bad_kind", lambda d: d["check"][0].__setitem__("kind", "bogus"))
    _case("shared_stage_missing_lib", lambda d: d["shared_stage"][0].pop("library"))
    _case(
        "provenance_forbidden_live_ref",
        lambda d: d["provenance"].__setitem__("live_reference", True),
    )
    _case("use_missing_judgement", lambda d: d["use"][0].pop("judgement_id"))
    _case("tolerance_negative_atol", lambda d: d["tolerance"][0].__setitem__("atol", -0.1))
    _case(
        "cell_plan_dump_keys_forbidden", lambda d: d["cell_plan"][0].__setitem__("dump_keys", ["k"])
    )
    _case("waiver_missing_reason", lambda d: d["waiver"][0].pop("reason_text"))
    _case("assumption_missing_status", lambda d: d["assumption"][0].pop("status"))
    _case("environment_bad_frameworks", lambda d: d["environment"]["frameworks"].pop("ours"))
    _case(
        "amendment_post_missing_jdg",
        lambda d: d.__setitem__("amendment", {"phase": "post_results", "reason": "x"}),
    )
    _case(
        "amendment_post_valid",
        lambda d: d.__setitem__(
            "amendment",
            {"phase": "post_results", "reason": "x", "judgement_id": "jdg_8a1b2c3d4e5f6789"},
        ),
    )
    _case(
        "amendment_results_seen_forbidden",
        lambda d: d["amendment"].__setitem__("results_seen", True),
    )
    _case("holdout_missing_floor", lambda d: d["holdout"].pop("floor"))
    _case(
        "record_id_trailing_newline_pattern",
        lambda d: d["parity"].__setitem__("record_id", "valid-id\n"),
    )

    for name, doc in cases:
        runner_res = validate_declaration_schema(doc)
        bathos_issues = validate_declaration_schema_layer(doc)
        assert runner_res.valid == (len(bathos_issues) == 0), (
            f"Disagreement on {name}: runner={runner_res.valid} ({runner_res.errors}), "
            f"bathos={len(bathos_issues) == 0} ({bathos_issues})"
        )

    # Also verify agreement across cell_evidence, parity_result, parity_report schemas.
    bad_ev = {"schema_version": "cell_evidence.v1", "record_id": "r1"}
    assert validate_cell_evidence_schema(bad_ev).valid == (
        len(validate_cell_evidence_schema_layer(bad_ev)) == 0
    )
    bad_res = {"schema_version": "parity_result.v1"}
    assert validate_result_schema(bad_res).valid == (
        len(validate_result_schema_layer(bad_res)) == 0
    )
    bad_rep = {"schema_version": "parity_report.v1"}
    assert validate_report_schema(bad_rep).valid == (
        len(validate_report_schema_layer(bad_rep)) == 0
    )


def test_nc_ingest_refuses_schema_validator_disagreement_naming_both_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    from bathos.parity.schema import ValidationIssue

    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(record_id="wp32-disagree", ref_exe_sha=py_sha)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )

    monkeypatch.setattr(
        "bathos.parity.ingest.validate_declaration_schema_layer",
        lambda _d: [
            ValidationIssue("$.parity.mode", "SCHEMA_ENUM", "simulated bathos disagreement")
        ],
    )
    with pytest.raises(ParitySchemaDisagreementError) as exc_info:
        ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    msg = str(exc_info.value)
    assert "runner verdict=valid" in msg
    assert "bathos verdict=invalid" in msg
    assert "simulated bathos disagreement" in msg


# ---------------------------------------------------------------------------
# NC-3: Canonical .npy writer matches cisternal-core + numpy byte-for-byte
# ---------------------------------------------------------------------------


def test_nc_canonical_npy_writer_matches_numpy_digests() -> None:
    import io

    from bathos_parity_runner.npy_writer import (
        canonical_digest_for_value,
        decode_npy_canonical_digest,
        encode_npy,
        encode_npz,
    )
    from cisternal_core.compare.protocol import canonical_array_digest_from_npy

    samples: list[tuple[Any, Any, str | None]] = [
        (3.25, np.array(3.25, dtype=np.float64), None),
        (42, np.array(42, dtype=np.int64), None),
        (True, np.array(True, dtype=np.bool_), None),
        ([1.0, -2.5, 3.5], np.array([1.0, -2.5, 3.5], dtype=np.float64), "float64"),
        ([[1, 2], [3, 4]], np.array([[1, 2], [3, 4]], dtype=np.int32), "int32"),
        ([1.25, 2.5], np.array([1.25, 2.5], dtype=np.float32), "float32"),
        ([True, False, True], np.array([True, False, True], dtype=np.bool_), "bool"),
    ]
    for py_val, np_arr, dtype in samples:
        npy_bytes = encode_npy(py_val, dtype=dtype)
        stdlib_digest = decode_npy_canonical_digest(npy_bytes)
        direct_digest = canonical_digest_for_value(py_val, dtype=dtype)
        np_buf = io.BytesIO()
        np.save(np_buf, np_arr, allow_pickle=False)
        np_digest = canonical_array_digest_from_npy(np_buf.getvalue())
        assert stdlib_digest == np_digest
        assert direct_digest == np_digest

    npz_bytes = encode_npz({"a": [1.0, 2.0], "b": [[1, 2], [3, 4]]})
    import zipfile

    with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
        assert decode_npy_canonical_digest(zf.read("a.npy")) == canonical_digest_for_value(
            [1.0, 2.0]
        )
        assert decode_npy_canonical_digest(zf.read("b.npy")) == canonical_digest_for_value(
            [[1, 2], [3, 4]]
        )


# ---------------------------------------------------------------------------
# NC-4: Preemption safety, abandoned tmp cleanup, digest-verified --resume, timeout
# ---------------------------------------------------------------------------


def test_nc_preemption_resume_and_timeout(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    call_log = tmp_path / "invocations.log"
    targets = tmp_path / "targets"
    targets.mkdir()
    counter_cli = targets / "counter_cli.py"
    counter_cli.write_text(
        (
            f"import json, sys\n"
            f"req = json.loads(sys.stdin.read())\n"
            f"with open({str(call_log)!r}, 'a', encoding='utf-8') as f:\n"
            f"    f.write(req['inputs']['cell_id'] + '\\n')\n"
            f"sys.stdout.write(json.dumps({{'scores': [float(req['inputs'].get('x', 1.0))]}}))\n"
        ),
        encoding="utf-8",
    )
    adapter_toml = tmp_path / "counter.toml"
    adapter_toml.write_text(
        f"""
[adapter]
kind = "cli"
instrumentation = "black_box"
timeout_s = 10.0

[target]
name = "counter"
argv = ["{sys.executable}", "{counter_cli}"]
determinism_reruns = 1

[knobs]
precision = "--precision"

[env]
version_cmd = ["{sys.executable}", "--version"]
""",
        encoding="utf-8",
    )
    extra_cell = {
        "cell_id": "cell_second",
        "use_id": "use_main",
        "component_id": "model",
        "knob_setting": {"precision": "fp64"},
        "axis_value": {"input": "sample_b"},
        "data_tier": "toy",
        "pairing": "live",
        "pooling_rule": "all_runs",
        "tolerance_id": "tol_main",
        "inputs": {"x": 9.0},
    }
    decl = _make_control_declaration(record_id="wp32-resume", extra_cells=[extra_cell])
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())
    out_dir = tmp_path / "resume_work"

    main_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_a"},
        "toy",
        "live",
    )
    second_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_b"},
        "toy",
        "live",
    )
    first = run_standalone_bundle(
        declaration=decl,
        adapter=adapter_toml,
        out_dir=out_dir,
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    assert first.reused_units == ()
    assert call_log.read_text(encoding="utf-8").splitlines() == [main_cid, second_cid]

    # Simulate preemption: remove unit 1, create abandoned .tmp dir, keep completed unit 0.
    unit_dirs = sorted(p for p in (out_dir / "units").iterdir() if p.is_dir())
    assert len(unit_dirs) == 2
    shutil.rmtree(unit_dirs[1])
    abandoned = out_dir / "units" / ".tmp_abandoned_999"
    abandoned.mkdir(parents=True)
    (abandoned / "partial.npy").write_bytes(b"corrupt")

    call_log.write_text("", encoding="utf-8")
    resumed = run_standalone_bundle(
        declaration=decl,
        adapter=adapter_toml,
        out_dir=out_dir,
        judgements_path=jdg_path,
        resume=True,
        base_dir=tmp_path,
    )
    assert not abandoned.exists()
    assert len(resumed.reused_units) == 1
    assert resumed.reused_units[0]["cell_id"] == main_cid
    # Only unit 1 was re-executed; unit 0 was verified by digest and skipped!
    assert call_log.read_text(encoding="utf-8").splitlines() == [second_cid]

    # Corrupt unit 0's .npy and confirm --resume detects tamper and re-runs unit 0!
    (unit_dirs[0] / "ours" / "scores.npy").write_bytes(b"tampered")
    call_log.write_text("", encoding="utf-8")
    resumed_tampered = run_standalone_bundle(
        declaration=decl,
        adapter=adapter_toml,
        out_dir=out_dir,
        judgements_path=jdg_path,
        resume=True,
        base_dir=tmp_path,
    )
    assert len(resumed_tampered.reused_units) == 1
    assert resumed_tampered.reused_units[0]["cell_id"] == second_cid
    assert call_log.read_text(encoding="utf-8").splitlines() == [main_cid]

    # Corrupt unit 1's outputs.npz while leaving its loose .npy intact -> --resume MUST re-run unit 1!
    (unit_dirs[1] / "ours" / "outputs.npz").write_bytes(b"corrupt_npz_bytes")
    call_log.write_text("", encoding="utf-8")
    resumed_npz_tampered = run_standalone_bundle(
        declaration=decl,
        adapter=adapter_toml,
        out_dir=out_dir,
        judgements_path=jdg_path,
        resume=True,
        base_dir=tmp_path,
    )
    assert len(resumed_npz_tampered.reused_units) == 1
    assert resumed_npz_tampered.reused_units[0]["cell_id"] == main_cid
    assert call_log.read_text(encoding="utf-8").splitlines() == [second_cid]

    # Timeout test: target sleeping beyond timeout_s raises AdapterExecutionError cleanly.
    from bathos_parity_runner.adapter import AdapterExecutionError

    sleep_cli = targets / "sleep_cli.py"
    sleep_cli.write_text("import time; time.sleep(5.0)", encoding="utf-8")
    slow_toml = tmp_path / "slow.toml"
    slow_toml.write_text(
        f"""
[adapter]
kind = "cli"
timeout_s = 0.2

[target]
name = "slow"
argv = ["{sys.executable}", "{sleep_cli}"]
determinism_reruns = 1

[knobs]
precision = "--precision"
""",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError, match="timed out"):
        run_standalone_bundle(
            declaration=decl,
            adapter=slow_toml,
            out_dir=tmp_path / "timeout_work",
            judgements_path=jdg_path,
            base_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# NC-5: Adapter kinds (cli/python_callable/http) + IO output parsers
# ---------------------------------------------------------------------------


def test_nc_http_adapter_and_io_parsers(tmp_path: Path) -> None:
    from bathos_parity_runner.adapter import parse_adapter_output
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.npy_writer import encode_npy

    # Exercise all [io] output_format variants.
    assert parse_adapter_output(
        b'{"a": {"b": [1.0, 2.0]}}', {"output_format": "json", "fields": {"vec": "a.b"}}
    ) == {"vec": [1.0, 2.0]}
    assert parse_adapter_output(b"col1,col2\n1.5,true\n", {"output_format": "csv"}) == {
        "col1": 1.5,
        "col2": True,
    }
    assert parse_adapter_output(b"col1\tcol2\n2\t3.25\n", {"output_format": "tsv"}) == {
        "col1": 2,
        "col2": 3.25,
    }
    assert parse_adapter_output(
        b"INFO loss=0.125 done",
        {"output_format": "regex", "pattern": r"loss=(?P<loss>[0-9.]+)"},
    ) == {"loss": 0.125}
    npy_parsed = parse_adapter_output(
        encode_npy([1.0, 2.0]), {"output_format": "npy", "output_name": "vec"}
    )
    v_arr = npy_parsed["vec"]
    assert canonical_array_digest(
        v_arr.dtype, v_arr.shape, v_arr.raw_bytes
    ) == canonical_array_digest("<f8", (2,), np.array([1.0, 2.0], dtype=np.float64).tobytes())

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            vec = body["inputs"].get("vec", [1.0, 2.0])
            resp = json.dumps({"scores": [float(x) * 3.0 for x in vec]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        http_toml = tmp_path / "http_adapter.toml"
        http_toml.write_text(
            f"""
[adapter]
kind = "http"
instrumentation = "black_box"
timeout_s = 5.0

[target]
name = "http-model"
url = "http://127.0.0.1:{port}/eval"
determinism_reruns = 2

[knobs]
precision = "--precision"

[io]
output_format = "json"
""",
            encoding="utf-8",
        )
        decl = _make_control_declaration(record_id="wp32-http")
        jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())
        res = run_standalone_bundle(
            declaration=decl,
            adapter=http_toml,
            out_dir=tmp_path / "http_out",
            judgements_path=jdg_path,
        )
        assert verify_unit_pack(res.bundle_dir)
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# NC-6: Unanchored bundle -> self-attested ordering badge vs tampered anchor
# ---------------------------------------------------------------------------


def test_nc_unanchored_self_attested_ordering_badge_and_tampered_anchor(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(record_id="wp32-self-attested", ref_exe_sha=py_sha)
    cat_dir = tmp_path / "cat_unanchored"
    _seed_registry_and_nc(store, decl, cat_dir)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    # NO prior declare_parity_record -> bundle uses its own-anchor only!
    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "unanchored_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    ingest_res = ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    assert ingest_res["pre_anchored"] is False
    assert ingest_res["self_attested_ordering"] is True

    audit = audit_parity_store(parity_store=store.root)
    assert audit["ok"] is True, audit

    grade_res = grade_parity_record(
        ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        output_path=tmp_path / "result.json",
    )
    result = grade_res.result
    assert result["self_attested_ordering"] is True
    assert result["cells"][0]["verdict"] == "pass", result["cells"][0]["flags"]
    assert "ordering_unanchored" not in result["cells"][0]["flags"]

    _, report_body = build_parity_report(
        tmp_path / "result.json",
        decl_path=ingest_res["declaration_path"],
        output_path=tmp_path / "report.json",
        parity_store=store.root,
        catalog_dir=cat_dir,
    )
    t0 = report_body["badge"]["t0"]
    t1 = report_body["badge"]["t1"]
    assert "self-attested ordering" in t0
    assert "self-attested ordering" in t1
    assert "control" in t1 and "PASSES" in t0
    assert validate_badge(t0, t1, report_body) == []

    rec_audit_sa = audit_parity_record(
        tmp_path / "result.json",
        decl_path=ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit_sa["ok"] is True, rec_audit_sa["breaks"]
    assert rec_audit_sa["breaks"] == []

    # Standalone receipt whose run precedes its own bundle anchor MUST fail closed with ORDER_VIOLATION.
    (sr_file,) = (store.root / "standalone_runs" / "wp32-self-attested").glob("*.json")
    orig_sr = json.loads(sr_file.read_text(encoding="utf-8"))
    forged_sr = copy.deepcopy(orig_sr)
    forged_sr["bundle_anchor"]["anchored_at"] = "2099-01-01T00:00:00+00:00"
    atomic_write_json(sr_file, forged_sr)
    rec_audit_forged = audit_parity_record(
        tmp_path / "result.json",
        decl_path=ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit_forged["ok"] is False
    assert any(b["code"] == "ORDER_VIOLATION" for b in rec_audit_forged["breaks"])

    # Standalone receipt missing the cited run MUST fail closed with RUN_MISSING.
    missing_sr = copy.deepcopy(orig_sr)
    missing_sr["runs"] = []
    atomic_write_json(sr_file, missing_sr)
    rec_audit_missing = audit_parity_record(
        tmp_path / "result.json",
        decl_path=ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit_missing["ok"] is False
    assert any(b["code"] == "RUN_MISSING" for b in rec_audit_missing["breaks"])
    atomic_write_json(sr_file, orig_sr)

    # Invalid anchor where anchored_at > run_started_at is refused on ingest.
    bad_dir = tmp_path / "bad_anchor_bundle"
    bad_dir.mkdir()
    for rel in list_unit_members(run_res.bundle_dir):
        if rel in {"unit.json", "members.idx.json", "members.tar.zst"}:
            continue
        dst = bad_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(read_unit_member(run_res.bundle_dir, rel))
    bad_anchor = json.loads((bad_dir / "bundle_anchor.json").read_text(encoding="utf-8"))
    bad_anchor["anchored_at"] = "2099-01-01T00:00:00+00:00"
    atomic_write_json(bad_dir / "bundle_anchor.json", bad_anchor)
    write_unit_record(bad_dir, input_digest=run_res.declaration_sha256, run_id=run_res.ours_run_id)
    pack_unit(bad_dir)
    with pytest.raises(ParityIngestError, match="own-anchor invalid"):
        ingest_parity_bundle(bad_dir, parity_store=_setup_store(tmp_path / "s2").root)


# ---------------------------------------------------------------------------
# NC-7 & NC-8: Bundle contents restriction + tamper / digest recomputation
# ---------------------------------------------------------------------------


def test_nc_bundle_contents_no_metrics_and_tamper_recomputation(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.npy_writer import encode_npy

    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(record_id="wp32-contents", ref_exe_sha=py_sha)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    members = set(list_unit_members(run_res.bundle_dir))
    assert "judgements.jsonl" in members
    assert "adapter_manifest.json" in members
    assert "reference_adapter_manifest.json" in members
    manifest = json.loads(
        read_unit_member(run_res.bundle_dir, "bundle_manifest.json").decode("utf-8")
    )
    assert manifest["runner"]["adapter_manifest_sha256"]
    assert manifest["runner"]["ref_adapter_manifest_sha256"]
    assert manifest["unit_facts"][0]["equal_output_shas"] is True
    unit0_id = next(iter(manifest["cells"].values()))
    assert f"cells/{unit0_id}/inputs.json" in members

    def _assert_no_forbidden(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert k not in FORBIDDEN_BUNDLE_RESULT_KEYS
                _assert_no_forbidden(v)
        elif isinstance(obj, list):
            for x in obj:
                _assert_no_forbidden(x)

    for rel in members:
        if rel.endswith(".json"):
            _assert_no_forbidden(
                json.loads(read_unit_member(run_res.bundle_dir, rel).decode("utf-8"))
            )

    # Re-pack a bundle where raw array bytes were replaced cleanly at pack level without updating
    # cell_evidence canonical_digest -> ingest MUST recompute digest and refuse tampering!
    tampered_dir = tmp_path / "tampered_bundle"
    tampered_dir.mkdir()
    for rel in members:
        if rel in {"unit.json", "members.idx.json", "members.tar.zst"}:
            continue
        dst = tampered_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(read_unit_member(run_res.bundle_dir, rel))
    main_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_a"},
        "toy",
        "live",
    )
    unit_id = manifest["cells"][main_cid]
    # Corrupt .npy while leaving outputs.npz intact -> .npy vs .npz mismatch caught by ingest!
    (tampered_dir / "cells" / unit_id / "ours" / "scores.npy").write_bytes(
        encode_npy([999.0, 999.0, 999.0])
    )
    write_unit_record(
        tampered_dir, input_digest=run_res.declaration_sha256, run_id=run_res.ours_run_id
    )
    pack_unit(tampered_dir)

    with pytest.raises(ParityIngestError, match="Canonical digest mismatch"):
        ingest_parity_bundle(tampered_dir, parity_store=store.root)


# ---------------------------------------------------------------------------
# NC-9: Black-box degradation, not_exposed, stochastic without seed_knob
# ---------------------------------------------------------------------------


def test_nc_black_box_not_exposed_and_stochastic_validation(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.degradation import StochasticValidationError

    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)

    # Cell 2 uses knob 'hidden_knob' not exposed by ours_manifest -> black_box records not_exposed
    unexposed_cell = {
        "cell_id": "cell_unexposed",
        "use_id": "use_main",
        "component_id": "model",
        "knob_setting": {"hidden_knob": "on"},
        "axis_value": {"input": "sample_c"},
        "data_tier": "toy",
        "pairing": "live",
        "pooling_rule": "all_runs",
        "tolerance_id": "tol_main",
    }
    decl = _make_control_declaration(
        record_id="wp32-blackbox-deg",
        instrumentation="black_box",
        ref_exe_sha=py_sha,
        extra_cells=[unexposed_cell],
    )
    cat_dir = tmp_path / "cat_bb"
    _seed_registry_and_nc(store, decl, cat_dir)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    main_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_a"},
        "toy",
        "live",
    )
    unexp_cid = compute_cell_id(
        "model",
        "use_main",
        {"hidden_knob": "on"},
        {"input": "sample_c"},
        "toy",
        "live",
    )
    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "bb_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    assert len(run_res.not_exposed_cells) == 1
    assert run_res.not_exposed_cells[0]["cell_id"] == unexp_cid
    est = run_res.what_this_run_can_and_cannot_establish
    assert est["title"] == "what this run can and cannot establish"
    assert est["components_scope"] == "root_only"
    assert est["first_divergence_available"] is False

    ingest_res = ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    assert ingest_res["not_exposed_cells"] == [unexp_cid]
    grade_res = grade_parity_record(
        ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        output_path=tmp_path / "bb_result.json",
    )
    by_id = {c["cell_id"]: c for c in grade_res.result["cells"]}
    assert by_id[main_cid]["verdict"] == "pass"
    assert by_id[unexp_cid]["verdict"] == "not_covered"
    assert "not_exposed" in by_id[unexp_cid]["flags"]

    # Stochastic target without seed_knob attempting non-distributional use MUST fail validation!
    stoch_toml = tmp_path / "stoch.toml"
    stoch_toml.write_text(
        """
[adapter]
kind = "python_callable"
instrumentation = "black_box"

[target]
name = "stoch-fn"
callable = "targets.ref_callable:compute"
stochastic = true
""",
        encoding="utf-8",
    )
    with pytest.raises(StochasticValidationError, match="seed_knob"):
        run_standalone_bundle(
            declaration=decl,
            adapter=stoch_toml,
            out_dir=tmp_path / "stoch_out",
            judgements_path=jdg_path,
            base_dir=tmp_path,
        )

    # Distributional use succeeds without seed_knob; k-rerun determinism check catches non-determinism.
    dist_decl = copy.deepcopy(decl)
    dist_decl["cell_plan"] = [decl["cell_plan"][0]]
    dist_decl["use"][0]["parity_kind"] = "distributional"
    dist_res = run_standalone_bundle(
        declaration=dist_decl,
        adapter=stoch_toml,
        out_dir=tmp_path / "dist_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    assert verify_unit_pack(dist_res.bundle_dir)

    nondet_mod = tmp_path / "targets" / "nondet.py"
    counter_f = tmp_path / "nondet_count.txt"
    nondet_mod.write_text(
        (
            f"from pathlib import Path\n"
            f"def compute(*, inputs, knobs):\n"
            f"    _ = inputs, knobs\n"
            f"    p = Path({str(counter_f)!r})\n"
            f"    n = int(p.read_text()) + 1 if p.is_file() else 1\n"
            f"    p.write_text(str(n))\n"
            f"    return {{'scores': [float(n)]}}\n"
        ),
        encoding="utf-8",
    )
    nondet_toml = tmp_path / "nondet.toml"
    nondet_toml.write_text(
        """
[adapter]
kind = "python_callable"
instrumentation = "black_box"

[target]
name = "nondet-fn"
callable = "targets.nondet:compute"
determinism_reruns = 2
""",
        encoding="utf-8",
    )
    nd_res = run_standalone_bundle(
        declaration={**decl, "cell_plan": [decl["cell_plan"][0]]},
        adapter=nondet_toml,
        out_dir=tmp_path / "nondet_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    nd_manifest = json.loads(
        read_unit_member(nd_res.bundle_dir, "bundle_manifest.json").decode("utf-8")
    )
    assert nd_manifest["unit_facts"][0]["determinism_check"]["k"] == 2
    assert nd_manifest["unit_facts"][0]["determinism_check"]["deterministic"] is False


# ---------------------------------------------------------------------------
# NC-10: Optional [compare] preview label and non-ingestion isolation
# ---------------------------------------------------------------------------


def test_nc_preview_label_and_never_bundled(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle

    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(record_id="wp32-preview", ref_exe_sha=py_sha)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    res = run_standalone_bundle(
        declaration=decl,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "prev_out",
        judgements_path=jdg_path,
        preview=True,
        base_dir=tmp_path,
    )
    assert len(res.previews) == 1
    assert res.previews[0]["label"] == "preview, not a graded result"
    assert res.previews[0]["graded"] is False

    # Confirm preview data never leaked into the packed bundle.
    for rel in list_unit_members(res.bundle_dir):
        if rel.endswith((".json", ".jsonl")):
            text = read_unit_member(res.bundle_dir, rel).decode("utf-8")
            assert "preview, not a graded result" not in text
            assert "max_abs_diff" not in text or '"max_abs_diff"' not in text


# ---------------------------------------------------------------------------
# NC-11: cli_help extractor (argparse, click, clap)
# ---------------------------------------------------------------------------


def test_nc_cli_help_extractor_patterns() -> None:
    from bathos_parity_runner.extractors import extract_cli_help

    argparse_help = """
usage: sim.py [-h] [--lr LR] [-s SEED] [--mode {fast,accurate}] [--verbose]

options:
  -h, --help            show this help message and exit
  --lr LR               learning rate (default: 0.001)
  -s, --seed SEED       random seed (default: 42)
  --mode {fast,accurate}  solver mode
  --verbose             enable verbose output
"""
    click_help = """
Options:
  -n, --count INTEGER      Iteration count.  [default: 5]
  --dtype [float32|float64]  Precision mode.
  --cache / --no-cache     Enable disk cache.  [default: True]
"""
    clap_help = """
Options:
  -t, --threads <THREADS>  Worker threads [default: 4]
      --backend <BACKEND>  Compute backend [possible values: cpu, gpu]
"""
    for txt, expected_names in (
        (argparse_help, {"lr", "seed", "mode", "verbose"}),
        (click_help, {"count", "dtype", "cache"}),
        (clap_help, {"threads", "backend"}),
    ):
        cands = extract_cli_help(txt)
        names = {c["canonical_name"] for c in cands}
        assert expected_names <= names
        assert all(c["extracted"] == "help_text" for c in cands)


# ---------------------------------------------------------------------------
# NC-12: use_restriction + owner-confirmed permitted_use_basis refusal
# ---------------------------------------------------------------------------


def test_nc_use_restriction_refuses_missing_or_agent_only_basis(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.degradation import UseRestrictionRefusedError

    invoked = tmp_path / "invoked.txt"
    targets = tmp_path / "targets"
    targets.mkdir()
    spy_cli = targets / "spy_cli.py"
    spy_cli.write_text(
        f"open({str(invoked)!r}, 'w').write('called')\nimport sys, json; sys.stdout.write(json.dumps({{'scores': [1.0]}}))\n",
        encoding="utf-8",
    )
    adapter_toml = tmp_path / "spy.toml"
    adapter_toml.write_text(
        f"""
[adapter]
kind = "cli"
instrumentation = "black_box"

[target]
name = "prop-target"
argv = ["{sys.executable}", "{spy_cli}"]
use_restriction = "non-commercial"
permitted_use_basis = "jdg_7a1b2c3d4e5f6789"
determinism_reruns = 1
""",
        encoding="utf-8",
    )
    decl = _make_control_declaration(record_id="wp32-restricted")
    decl["reference"][0]["use_restriction"] = "non-commercial"

    # 1. Missing permitted_use_basis on declaration reference -> refused BEFORE invocation.
    jdg_path = _write_judgements_jsonl(tmp_path / "jdgements_1.jsonl", _default_judgements())
    with pytest.raises(UseRestrictionRefusedError, match="permitted_use_basis"):
        run_standalone_bundle(
            declaration=decl,
            adapter=adapter_toml,
            out_dir=tmp_path / "out1",
            judgements_path=jdg_path,
        )
    assert not invoked.exists()

    # 2. Agent-only judgement (actor.kind == "agent") -> refused BEFORE invocation!
    agent_jdg = _make_judgement(
        "jdg_7a1b2c3d4e5f6789",
        step="select_authoritative_source",
        subject="ref_impl",
        actor_kind="agent",
    )
    decl["reference"][0]["permitted_use_basis"] = "jdg_7a1b2c3d4e5f6789"
    jdg_agent_path = _write_judgements_jsonl(
        tmp_path / "judgements_agent.jsonl", [*_default_judgements(), agent_jdg]
    )
    with pytest.raises(UseRestrictionRefusedError, match="agent-only"):
        run_standalone_bundle(
            declaration=decl,
            adapter=adapter_toml,
            out_dir=tmp_path / "out2",
            judgements_path=jdg_agent_path,
        )
    assert not invoked.exists()

    # 3. Owner-confirmed judgement (actor.kind == "person") -> allowed and executes!
    owner_ref_jdg = _make_judgement(
        "jdg_7a1b2c3d4e5f6789",
        step="select_authoritative_source",
        subject="ref_impl",
        actor_kind="person",
    )
    owner_tgt_jdg = _make_judgement(
        "jdg_6a1b2c3d4e5f6789",
        step="select_authoritative_source",
        subject="prop-target",
        actor_kind="person",
    )
    adapter_toml.write_text(
        adapter_toml.read_text(encoding="utf-8").replace(
            'permitted_use_basis = "jdg_7a1b2c3d4e5f6789"',
            'permitted_use_basis = "jdg_6a1b2c3d4e5f6789"',
        ),
        encoding="utf-8",
    )
    jdg_owner_path = _write_judgements_jsonl(
        tmp_path / "judgements_owner.jsonl",
        [*_default_judgements(), owner_ref_jdg, owner_tgt_jdg],
    )
    res = run_standalone_bundle(
        declaration=decl,
        adapter=adapter_toml,
        out_dir=tmp_path / "out3",
        judgements_path=jdg_owner_path,
    )
    assert verify_unit_pack(res.bundle_dir)
    assert invoked.exists()


# ---------------------------------------------------------------------------
# NC-13: Unix-only guard + CLI roundtrip (`parity-run` + `bth parity ingest`)
# ---------------------------------------------------------------------------


def test_nc_unix_only_guard_and_cli_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.bundle import PlatformUnsupportedError, require_unix_platform
    from bathos_parity_runner.cli import main as parity_run_main

    with pytest.raises(PlatformUnsupportedError, match="Unix-only"):
        require_unix_platform(os_name="nt", platform_name="win32")

    monkeypatch.setattr("os.name", "nt")
    assert parity_run_main(["--help"]) == 2
    monkeypatch.undo()

    # Full subprocess CLI roundtrip using installed entry points (`parity-run` + `bth parity ingest`).
    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl = _make_control_declaration(record_id="wp32-cli", ref_exe_sha=py_sha)
    decl_toml = tmp_path / "decl.bth.toml"
    decl_toml.write_text(tomlkit.dumps(decl), encoding="utf-8")
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())

    runner_bin = str(Path(sys.executable).parent / "parity-run")
    bth_bin = str(Path(sys.executable).parent / "bth")

    p1 = subprocess.run(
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
            str(tmp_path / "cli_out"),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p1.returncode == 0, p1.stderr
    out1 = json.loads(p1.stdout)

    p2 = subprocess.run(
        [
            bth_bin,
            "parity",
            "ingest",
            out1["bundle_dir"],
            "--parity-store",
            str(store.root),
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p2.returncode == 0, p2.stderr
    out2 = json.loads(p2.stdout)
    assert out2["ok"] is True
    assert out2["self_attested_ordering"] is True
    main_cid = compute_cell_id(
        "model",
        "use_main",
        {"precision": "fp64"},
        {"input": "sample_a"},
        "toy",
        "live",
    )
    assert out2["ingested_cells"] == [main_cid]


# ---------------------------------------------------------------------------
# P1-2 & P2s: StringArray str.utf8 roundtrip, [determinism], compared_calls tamper, CLI/io edges
# ---------------------------------------------------------------------------


def test_nc_string_array_str_utf8_roundtrip(tmp_path: Path) -> None:
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.npy_writer import canonical_digest_for_value
    from cisternal_core.compare.protocol import StringArray

    expected_vals = ["alpha", "beta", "gamma"]
    sa = StringArray(shape=(3,), values=tuple(expected_vals))
    assert canonical_digest_for_value(expected_vals) == sa.canonical_digest()

    targets = tmp_path / "targets"
    targets.mkdir()
    str_mod = targets / "str_worker.py"
    str_mod.write_text(
        (
            "def compute(*, inputs, knobs):\n"
            "    _ = inputs, knobs\n"
            "    return {'tokens': ['alpha', 'beta', 'gamma']}\n"
        ),
        encoding="utf-8",
    )
    str_sha = hashlib.sha256(str_mod.read_bytes()).hexdigest()
    ref_commit = hashlib.sha256(b"ref-commit-seed").hexdigest()[:40]

    str_toml = tmp_path / "str_adapter.toml"
    str_toml.write_text(
        f"""
[adapter]
kind = "python_callable"
instrumentation = "black_box"

[target]
name = "str-target"
callable = "targets.str_worker:compute"
commit = "{ref_commit}"
executable_sha256 = "{str_sha}"
determinism_reruns = 2

[io]
output_format = "csv"
""",
        encoding="utf-8",
    )

    store = _setup_store(tmp_path)
    cat_dir = tmp_path / "cat_str"
    decl = _make_control_declaration(
        record_id="wp32-str-utf8",
        parity_kind="bitwise",
        ref_exe_sha=str_sha,
    )
    decl["reference"][0]["identity"]["entrypoint"] = "targets.str_worker:compute"
    decl["use"][0]["metric"] = {
        "id": "bitwise",
        "impl": "bathos.parity.metrics:bitwise@builtin",
    }
    decl["tolerance"] = []
    decl["cell_plan"][0].pop("tolerance_id", None)
    _seed_registry_and_nc(store, decl, cat_dir, write_nc=False)

    # Record negative control with differing StringArray for bitwise discrimination.
    from bathos.catalog import write_run
    from bathos.parity.grader_kinds import write_negative_control_evidence
    from bathos.parity.npy_stdlib import StringArray as BathosStringArray
    from bathos.schema import Run

    nc_run = Run(
        id="run_nc_str_1",
        project_slug=str(decl["implementation"]["name"]),
        command="parity-nc-str",
        argv=["mutant"],
        git_hash=ref_commit,
        git_branch="main",
        git_dirty=False,
        exit_code=0,
        status="completed",
    )
    cat_dir.mkdir(parents=True, exist_ok=True)
    write_run(nc_run, catalog_dir=cat_dir)
    write_negative_control_evidence(
        store=store,
        record_id="wp32-str-utf8",
        use_id="use_main",
        run_id=nc_run.id,
        actor={"kind": "person", "name": "Independent Reviewer"},
        ours_arrays={"tokens": BathosStringArray(shape=(3,), values=("alpha", "BETA", "gamma"))},
        reference_arrays={"tokens": BathosStringArray(shape=(3,), values=tuple(expected_vals))},
        compared_calls=matching_both_sides({"tokens": BathosStringArray(shape=(3,), values=("alpha", "BETA", "gamma"))}, {"tokens": BathosStringArray(shape=(3,), values=tuple(expected_vals))}),
    )

    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())
    run_res = run_standalone_bundle(
        declaration=decl,
        adapter=str_toml,
        reference_adapter=str_toml,
        out_dir=tmp_path / "str_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    assert verify_unit_pack(run_res.bundle_dir)

    manifest = json.loads(
        read_unit_member(run_res.bundle_dir, "bundle_manifest.json").decode("utf-8")
    )
    unit_id = next(iter(manifest["cells"].values()))
    cell_ev = json.loads(
        read_unit_member(run_res.bundle_dir, f"cells/{unit_id}/cell_evidence.json").decode("utf-8")
    )
    tok_meta = cell_ev["ours_arrays"]["tokens"]
    assert tok_meta["dtype"] == "str.utf8"
    assert tok_meta["shape"] == [3]
    assert tok_meta["member_names"] == ["tokens.offsets.npy", "tokens.utf8.npy"]
    assert tok_meta["canonical_digest"] == sa.canonical_digest()

    ingest_res = ingest_parity_bundle(run_res.bundle_dir, parity_store=store.root)
    grade_res = grade_parity_record(
        ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        output_path=tmp_path / "str_result.json",
    )
    assert grade_res.result["cells"][0]["verdict"] == "pass", grade_res.result["cells"][0]["flags"]

    rec_audit = audit_parity_record(
        tmp_path / "str_result.json",
        decl_path=ingest_res["declaration_path"],
        parity_store=store.root,
        catalog_dir=cat_dir,
        track_run=False,
    )
    assert rec_audit["ok"] is True, rec_audit["breaks"]


def test_nc_p2_determinism_section_table_basis_compared_call_tamper_and_cli_preview_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos_parity_runner.adapter import capture_foreign_env, parse_adapter_manifest
    from bathos_parity_runner.bundle import run_standalone_bundle
    from bathos_parity_runner.cli import main as parity_run_main
    from bathos_parity_runner.degradation import (
        UseRestrictionRefusedError,
        enforce_use_restriction,
        validate_stochastic_uses,
    )

    # 1. [determinism] section with seed_knob satisfies stochastic check; without seed_knob still fails.
    decl = _make_control_declaration(record_id="wp32-det-sec")
    validate_stochastic_uses(
        decl,
        adapter_manifest={
            "target": {"name": "t"},
            "determinism": {"stochastic": True, "seed_knob": "seed"},
        },
    )

    # 2. Table-shaped permitted_use_basis with actor_kind='person' STILL requires a real person judgement in judgements.jsonl.
    restricted_decl = _make_control_declaration(record_id="wp32-tbl-basis")
    restricted_decl["reference"][0]["use_restriction"] = "non-commercial"
    restricted_decl["reference"][0]["permitted_use_basis"] = {
        "actor_kind": "person",
        "basis": "free text claim without judgement id",
    }
    with pytest.raises(UseRestrictionRefusedError, match="not an owner-confirmed judgement id"):
        enforce_use_restriction(restricted_decl, judgements_by_id={})

    # 3. Single-array compared_calls.output_sha256 mismatch is refused (never silently overwritten).
    store = _setup_store(tmp_path)
    ours_manifest, ref_manifest, _, py_sha = _install_reference_targets(tmp_path)
    decl_cc = _make_control_declaration(record_id="wp32-cc-tamper", ref_exe_sha=py_sha)
    jdg_path = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())
    run_res = run_standalone_bundle(
        declaration=decl_cc,
        adapter=ours_manifest,
        reference_adapter=ref_manifest,
        out_dir=tmp_path / "cc_out",
        judgements_path=jdg_path,
        base_dir=tmp_path,
    )
    manifest = json.loads(
        read_unit_member(run_res.bundle_dir, "bundle_manifest.json").decode("utf-8")
    )
    uid = next(iter(manifest["cells"].values()))
    tampered = tmp_path / "cc_tampered"
    tampered.mkdir()
    for rel in list_unit_members(run_res.bundle_dir):
        if rel in {"unit.json", "members.idx.json", "members.tar.zst"}:
            continue
        dst = tampered / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(read_unit_member(run_res.bundle_dir, rel))
    ev_path = tampered / "cells" / uid / "cell_evidence.json"
    ev_obj = json.loads(ev_path.read_text(encoding="utf-8"))
    ev_obj["compared_calls"][0]["output_sha256"] = "0" * 64
    atomic_write_json(ev_path, ev_obj)
    write_unit_record(tampered, input_digest=run_res.declaration_sha256, run_id=run_res.ours_run_id)
    pack_unit(tampered)
    with pytest.raises(ParityIngestError, match="does not match container digest"):
        ingest_parity_bundle(tampered, parity_store=store.root)

    # 4. String version_cmd uses shlex.split (executes clean without FileNotFoundError).
    parsed = parse_adapter_manifest(
        {
            "adapter": {"kind": "python_callable"},
            "target": {"name": "t", "callable": "targets.ref_callable:compute"},
            "env": {"version_cmd": f"{sys.executable} --version"},
        }
    )
    env_cap = capture_foreign_env(parsed)
    assert env_cap["version_outputs"][0]["returncode"] == 0

    # 5. cli.py handles --preview RuntimeError cleanly with exit code 1.
    monkeypatch.setattr(
        "bathos_parity_runner.bundle.compute_local_preview",
        lambda _unit_dir: (_ for _ in ()).throw(RuntimeError("missing [compare] extra")),
    )
    decl_json = tmp_path / "decl.json"
    decl_json.write_text(json.dumps(decl_cc), encoding="utf-8")
    rc = parity_run_main(
        [
            str(ours_manifest),
            "--declaration",
            str(decl_json),
            "--out",
            str(tmp_path / "prev_err_out"),
            "--judgements",
            str(jdg_path),
            "--preview",
        ]
    )
    assert rc == 1


def test_use_restriction_denied_revoked_expired_superseded_and_mismatched_subject() -> None:
    from bathos_parity_runner.degradation import (
        UseRestrictionRefusedError,
        enforce_use_restriction,
    )

    decl = _make_control_declaration(record_id="wp32-jdg-status")
    decl["reference"][0]["use_restriction"] = "non-commercial"
    jid = "jdg_7a1b2c3d4e5f6789"
    decl["reference"][0]["permitted_use_basis"] = jid

    for choice in ("denied", "revoked", "expired"):
        rec = _make_judgement(
            jid, step="select_authoritative_source", subject="ref_impl", choice=choice
        )
        with pytest.raises(UseRestrictionRefusedError, match="not an allowing judgement"):
            enforce_use_restriction(decl, judgements_by_id={jid: rec})

    allowing = _make_judgement(
        jid, step="select_authoritative_source", subject="ref_impl", choice="allowed"
    )
    successor = _make_judgement(
        "jdg_8b2c3d4e5f678901",
        step="select_authoritative_source",
        subject="ref_impl",
        choice="allowed",
    )
    successor["supersedes"] = jid
    with pytest.raises(UseRestrictionRefusedError, match="superseded"):
        enforce_use_restriction(decl, judgements_by_id={jid: allowing, successor["id"]: successor})

    mismatched = _make_judgement(
        jid,
        step="select_authoritative_source",
        subject="some-other-reference",
        choice="allowed",
    )
    with pytest.raises(UseRestrictionRefusedError, match="does not match"):
        enforce_use_restriction(decl, judgements_by_id={jid: mismatched})


def test_use_restriction_rejects_empty_subject() -> None:
    from bathos_parity_runner.degradation import (
        UseRestrictionRefusedError,
        enforce_use_restriction,
    )

    decl = _make_control_declaration(record_id="wp32-empty-subject")
    decl["reference"][0]["use_restriction"] = "non-commercial"
    jid = "jdg_7a1b2c3d4e5f6789"
    decl["reference"][0]["permitted_use_basis"] = jid

    empty = _make_judgement(
        jid, step="select_authoritative_source", subject="ref_impl", choice="allowed"
    )
    empty["subject"] = ""
    with pytest.raises(UseRestrictionRefusedError):
        enforce_use_restriction(decl, judgements_by_id={jid: empty})

    missing = _make_judgement(
        jid, step="select_authoritative_source", subject="ref_impl", choice="allowed"
    )
    missing.pop("subject")
    with pytest.raises(UseRestrictionRefusedError):
        enforce_use_restriction(decl, judgements_by_id={jid: missing})


def test_use_restriction_rejects_substring_subject() -> None:
    from bathos_parity_runner.degradation import (
        UseRestrictionRefusedError,
        enforce_use_restriction,
    )

    decl = _make_control_declaration(record_id="wp32-substring-subject")
    decl["reference"][0]["use_restriction"] = "non-commercial"
    jid = "jdg_7a1b2c3d4e5f6789"
    decl["reference"][0]["permitted_use_basis"] = jid
    rec = _make_judgement(jid, step="select_authoritative_source", subject="ref", choice="allowed")
    with pytest.raises(UseRestrictionRefusedError, match="does not match"):
        enforce_use_restriction(decl, judgements_by_id={jid: rec})


def test_use_restriction_refuses_nameless_idless_restricted_target() -> None:
    from bathos_parity_runner.degradation import (
        UseRestrictionRefusedError,
        enforce_use_restriction,
    )

    decl = _make_control_declaration(record_id="wp32-nameless-target")
    jid = "jdg_7a1b2c3d4e5f6789"
    allowing = _make_judgement(
        jid, step="select_authoritative_source", subject="prop-target", choice="allowed"
    )
    with pytest.raises(
        UseRestrictionRefusedError,
        match="restricted entry has no name or id to match judgement subject",
    ):
        enforce_use_restriction(
            decl,
            adapter_manifest={
                "target": {
                    "use_restriction": "non-commercial",
                    "permitted_use_basis": jid,
                }
            },
            judgements_by_id={jid: allowing},
        )
