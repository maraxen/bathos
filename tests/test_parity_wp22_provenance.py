"""WP22 (#6955 / #2314): Port provenance, D3 clean-room tooling, AST scanner, and sidecar gates."""

from __future__ import annotations

import ast
import builtins
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cite import format_citation
from bathos.claim import attest_parity, parity_confound_check, parse_claim, validate_claim
from bathos.cli_cyclopts import app
from bathos.corpus import applicable_cards, build_context, load_corpus
from bathos.linter import IssueSeverity, check_port_provenance
from bathos.parity.declare import declare_parity_record
from bathos.parity.provenance import (
    check_spec_sha256_append_only,
    detect_undeclared_port_cues,
    parse_module_provenance,
    project_implementer_result,
    project_implementer_view,
    scan_repo_provenance,
)
from bathos.parity.schema import ParityValidationError
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import Sidecar, parse_sidecar
from bathos.validate import validate_sidecar
from tests._cyclopts_runner import CyclopticRunner

_SHA_A = hashlib.sha256(b"wp22-sha-a").hexdigest()
_SHA_B = hashlib.sha256(b"wp22-sha-b").hexdigest()
_SHA_C = hashlib.sha256(b"wp22-sha-c").hexdigest()
_SHA_D = hashlib.sha256(b"wp22-sha-d").hexdigest()
_SHA_E = hashlib.sha256(b"wp22-sha-e").hexdigest()
_UPSTREAM_COMMIT = hashlib.sha1(b"wp22-upstream-commit").hexdigest()

cli_runner = CyclopticRunner()


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _cleanroom_decl_toml(
    *,
    spec_shas: list[str],
    spec_author: str = "spec-author-1",
    impl_sessions: list[str] | None = None,
    verifier_only_toml_sha256: str = _SHA_E,
    verifier_only_toml_path: str | None = "verifier_only.toml",
    supersedes: str = "",
    mod_rel: str = "clean_room",
) -> str:
    impls = impl_sessions if impl_sessions is not None else ["impl-session-1"]
    sup_line = f'supersedes = "{supersedes}"\n' if supersedes else ""
    amend_block = (
        '\n[amendment]\nphase = "pre_results"\nreason = "append spec revision"\n'
        if supersedes
        else ""
    )
    vpath_line = (
        f'verifier_only_toml_path = "{verifier_only_toml_path}"\n'
        if verifier_only_toml_path
        else ""
    )
    return (
        '[parity]\n'
        'schema_version = "1.0.0"\n'
        'record_id = "cr-demo-v1"\n'
        'prong = "reimplementation"\n'
        'layer_under_test = "module"\n'
        'instrumentation = "instrumented"\n'
        'mode = "confirmatory"\n'
        'strictness = "inconclusive_blocks"\n'
        'prior_runs = []\n'
        'badge_min_tier = "toy"\n'
        f"{sup_line}"
        f"{amend_block}"
        '\n[implementation]\n'
        'name = "demo_port"\n'
        'repo = "https://github.com/acme-lab/demo_port"\n'
        'licence = "MIT"\n'
        '\n[[reference]]\n'
        'id = "upstream-ref"\n'
        'role = "comparator"\n'
        'kind = "upstream_live"\n'
        'licence = "MIT"\n'
        '\n[reference.identity]\n'
        'repo = "https://github.com/acme-lab/upstream_ref"\n'
        f'commit = "{_UPSTREAM_COMMIT}"\n'
        'entrypoint = "upstream.pkg:fn"\n'
        '\n[registry]\n'
        f'registry_id = "{_SHA_A}"\n'
        'drift_status_max_age_days = 30\n'
        '\n[provenance]\n'
        f"spec_sha256 = {json.dumps(spec_shas)}\n"
        f'spec_author = "{spec_author}"\n'
        f"implementer_sessions = {json.dumps(impls)}\n"
        f'deny_policy_sha256 = "{_SHA_D}"\n'
        'level_claimed = "L2-hook"\n'
        f'verifier_only_toml_sha256 = "{verifier_only_toml_sha256}"\n'
        f"{vpath_line}"
        '\n[[provenance.modules]]\n'
        'module = "demo_port.core"\n'
        'upstream = "https://github.com/acme-lab/upstream_ref"\n'
        f'relationship = "{mod_rel}"\n'
        f'revision = "{_UPSTREAM_COMMIT}"\n'
        'licence = "MIT"\n'
        '\n[[component]]\n'
        'id = "root"\n'
        'parent = ""\n'
        'kind = "module"\n'
        'seam = { adapter = "torch_module", locator = "demo_port.core" }\n'
        '\n[[use]]\n'
        'id = "u1"\n'
        'purpose = "equivalence"\n'
        'quantity = "logits"\n'
        'output_type = "logits"\n'
        'parity_kind = "within_tolerance"\n'
        'metric = { id = "max_abs", impl = "bathos.parity.metrics:max_abs" }\n'
        'threshold = 1e-4\n'
        'negative_control = { kind = "mutant", impl = "tests/nc.py::test_nc", expect = "fail" }\n'
        'judgement_id = "jdg_1234567890abcdef"\n'
        'precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }\n'
        '\n[[tolerance]]\n'
        'id = "tol_fp32"\n'
        'dtype = "float32"\n'
        'applies_to = ["u1"]\n'
        'atol = 1e-4\n'
        'rtol = 1e-4\n'
        'basis = "owner_stated"\n'
        'judgement_id = "jdg_1234567890abcdef"\n'
        '\n[[cell_plan]]\n'
        'component_id = "root"\n'
        'use_id = "u1"\n'
        'knob_setting = {}\n'
        'axis_value = { dtype = "float32" }\n'
        'data_tier = "toy"\n'
        'pairing = "live"\n'
        'pooling_rule = "all_runs"\n'
        '\n[environment]\n'
        'frameworks = { ours = ["numpy"], reference = ["numpy"] }\n'
        'pool_critical = ["platform"]\n'
    )


# ── NC1-NC5: Clean-room declaration, spec_sha256 chain, D3 verifier TOML & projection ───────────


def test_nc1_nc2_spec_author_and_verifier_session_disjointness(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    store = tmp_path / "store"

    # NC1: spec_author equal to implementer session -> rejected
    decl_bad_author = repo / "bad_author.parity.bth.toml"
    decl_bad_author.write_text(
        _cleanroom_decl_toml(spec_shas=[_SHA_B], spec_author="impl-session-1", verifier_only_toml_path=None),
        encoding="utf-8",
    )
    with pytest.raises(ParityValidationError) as exc_nc1:
        declare_parity_record(decl_bad_author, parity_store=store, repo_root=repo)
    assert any(i.code == "G01_CLEANROOM_ACTOR_CONFLICT" for i in exc_nc1.value.issues)

    # NC2: verifier_sessions overlaps implementer_sessions or spec_author -> rejected
    vtoml = repo / "sub" / "verifier_only.toml"
    vtoml.parent.mkdir()
    v_text = 'verifier_sessions = ["impl-session-1"]\n'
    vtoml.write_text(v_text, encoding="utf-8")
    v_sha = hashlib.sha256(v_text.encode("utf-8")).hexdigest()
    decl_overlap = repo / "overlap.parity.bth.toml"
    decl_overlap.write_text(
        _cleanroom_decl_toml(
            spec_shas=[_SHA_B],
            verifier_only_toml_sha256=v_sha,
            verifier_only_toml_path="sub/verifier_only.toml",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ParityValidationError) as exc_nc2:
        declare_parity_record(decl_overlap, parity_store=store, repo_root=repo)
    assert any(i.code == "G01_CLEANROOM_ACTOR_CONFLICT" for i in exc_nc2.value.issues)

    # Also spec_author overlap in verifier_sessions
    v_text_sa = 'verifier_sessions = ["spec-author-1"]\n'
    vtoml.write_text(v_text_sa, encoding="utf-8")
    v_sha_sa = hashlib.sha256(v_text_sa.encode("utf-8")).hexdigest()
    decl_overlap.write_text(
        _cleanroom_decl_toml(
            spec_shas=[_SHA_B],
            verifier_only_toml_sha256=v_sha_sa,
            verifier_only_toml_path="sub/verifier_only.toml",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ParityValidationError) as exc_nc2b:
        declare_parity_record(decl_overlap, parity_store=store, repo_root=repo)
    assert any(i.code == "G01_CLEANROOM_ACTOR_CONFLICT" for i in exc_nc2b.value.issues)


def test_nc3_nc4_spec_sha256_append_only_and_d3_verifier_toml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    store = tmp_path / "store"

    vtoml = repo / "verifier_only.toml"
    v_text = (
        'verifier_sessions = ["verifier-1"]\n'
        '[live_reference]\nentrypoint = "upstream.pkg:fn"\n'
        '[reference_seam.root]\nadapter = "torch_module"\nlocator = "upstream.core"\n'
    )
    vtoml.write_text(v_text, encoding="utf-8")
    v_sha = hashlib.sha256(v_text.encode("utf-8")).hexdigest()

    decl_path = repo / "cr.parity.bth.toml"
    decl_path.write_text(
        _cleanroom_decl_toml(
            spec_shas=[_SHA_A, _SHA_B],
            verifier_only_toml_sha256=v_sha,
            verifier_only_toml_path="verifier_only.toml",
        ),
        encoding="utf-8",
    )
    res1 = declare_parity_record(
        decl_path, parity_store=store, repo_root=repo, require_verifier_toml=True
    )
    assert res1.verifier_toml_verified is True

    # NC3: replacing/reordering prior spec_sha256 entry -> rejected
    sup_ref = f"cr-demo-v1@{res1.declaration_sha256[:12]}"
    decl_path.write_text(
        _cleanroom_decl_toml(
            spec_shas=[_SHA_A, _SHA_C],  # replaced _SHA_B!
            verifier_only_toml_sha256=v_sha,
            verifier_only_toml_path="verifier_only.toml",
            supersedes=sup_ref,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ParityValidationError) as exc_nc3:
        declare_parity_record(decl_path, parity_store=store, repo_root=repo)
    assert any(i.code == "G02_SPEC_SHA256_NOT_APPEND_ONLY" for i in exc_nc3.value.issues)

    # Truncating spec_sha256 -> rejected
    assert check_spec_sha256_append_only([_SHA_A, _SHA_B], [_SHA_A]) != []

    # Appending a new revision passes
    decl_path.write_text(
        _cleanroom_decl_toml(
            spec_shas=[_SHA_A, _SHA_B, _SHA_C],
            verifier_only_toml_sha256=v_sha,
            verifier_only_toml_path="verifier_only.toml",
            supersedes=sup_ref,
        ),
        encoding="utf-8",
    )
    res2 = declare_parity_record(decl_path, parity_store=store, repo_root=repo)
    assert res2.verifier_toml_verified is True

    # NC4: tampered verifier-only TOML -> rejected by sha256
    vtoml.write_text(v_text + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(ParityValidationError) as exc_nc4:
        declare_parity_record(
            decl_path, parity_store=store, repo_root=repo, verifier_toml=vtoml
        )
    assert any(i.code == "G01_SHA256_MISMATCH" for i in exc_nc4.value.issues)

    # CLI --require-verifier-toml fails when missing on disk
    vtoml.unlink()
    cli_res = cli_runner.invoke(
        app,
        [
            "parity",
            "declare",
            str(decl_path),
            "--parity-store",
            str(store),
            "--require-verifier-toml",
        ],
    )
    assert cli_res.exit_code != 0


def test_nc5_implementer_redaction_and_od7_result_projection() -> None:
    raw_decl: dict[str, Any] = {
        "parity": {"record_id": "cr-demo-v1"},
        "provenance": {
            "spec_sha256": [_SHA_A],
            "spec_author": "author-1",
            "implementer_sessions": ["impl-1"],
            "deny_policy_sha256": _SHA_D,
            "level_claimed": "L2-os",
            "verifier_only_toml_sha256": _SHA_E,
            "verifier_only_toml_path": "secret/verifier.toml",
            "verifier_sessions": ["ver-1"],
            "live_reference": {"entrypoint": "secret:fn"},
            "modules": [{"module": "m", "upstream": "u", "relationship": "clean_room", "revision": "r", "licence": "MIT"}],
        },
        "component": [
            {
                "id": "root",
                "parent": "",
                "seam": {"adapter": "torch_module", "locator": "ours.root"},
                "reference_seam": {"adapter": "torch_module", "locator": "secret.upstream.root"},
            }
        ],
        "reference": [
            {
                "id": "up",
                "role": "comparator",
                "kind": "upstream_live",
                "licence": "MIT",
                "identity": {
                    "repo": "https://github.com/org/up",
                    "commit": "1" * 40,
                    "entrypoint": "secret.up:run",
                    "local_path": "/private/upstream",
                },
            }
        ],
    }

    projected = project_implementer_view(raw_decl)
    assert "verifier_sessions" not in projected["provenance"]
    assert "live_reference" not in projected["provenance"]
    assert "verifier_only_toml_path" not in projected["provenance"]
    assert projected["provenance"]["spec_sha256"] == [_SHA_A]
    assert "reference_seam" not in projected["component"][0]
    assert "entrypoint" not in projected["reference"][0]["identity"]
    assert "local_path" not in projected["reference"][0]["identity"]
    # Original untouched
    assert "reference_seam" in raw_decl["component"][0]

    # OD7: per-component pass/fail counts only by default; per-cell only when released by judgement
    report = {
        "record_id": "cr-demo-v1",
        "cells": [
            {"cell_id": "c1", "component_id": "enc", "verdict": "pass", "max_abs": 1e-6},
            {"cell_id": "c2", "component_id": "enc", "verdict": "fail", "max_abs": 0.9},
            {"cell_id": "c3", "component_id": "dec", "verdict": "inconclusive"},
        ],
    }
    summary_only = project_implementer_result(report)
    assert summary_only["component_counts"] == {
        "enc": {"pass": 1, "fail": 1, "other": 0},
        "dec": {"pass": 0, "fail": 0, "other": 1},
    }
    assert "released_cells" not in summary_only
    assert "cells" not in summary_only

    released = project_implementer_result(report, release_judgement_ids={"c2": "jdg_abc123"})
    assert released["released_cell_count"] == 1
    assert released["released_cells"][0]["cell_id"] == "c2"
    assert released["released_cells"][0]["released_by_judgement"] == "jdg_abc123"


# ── NC6-NC8: Zero-import AST scanner, xtrax decoupling, lint rule, PRTY-005 ──────────────────


def test_nc6_nc7_nc8_ast_scanner_zero_import_and_lint_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # NC8: Both xtrax Provenance(...) call and dict forms validate, including clean_room before xtrax lands
    call_src = (
        "from xtrax.provenance import Provenance\n"
        '__provenance__ = Provenance(\n'
        '    upstream="https://github.com/org/upstream",\n'
        '    relationship="clean_room",\n'
        '    revision="deadbeef",\n'
        '    licence="Apache-2.0",\n'
        ")\n"
    )
    dict_src = (
        "__provenance__: dict[str, str] = {\n"
        '    "upstream": "https://github.com/org/upstream",\n'
        '    "relationship": "ported",\n'
        '    "revision": "123456",\n'
        '    "licence": "MIT",\n'
        "}\n"
    )
    rec_call = parse_module_provenance(call_src, path="pkg/mod_a.py", module_name="pkg.mod_a")
    assert rec_call is not None
    assert rec_call.relationship == "clean_room"
    assert rec_call.form == "call"

    rec_dict = parse_module_provenance(dict_src, path="pkg/mod_b.py", module_name="pkg.mod_b")
    assert rec_dict is not None
    assert rec_dict.relationship == "ported"
    assert rec_dict.form == "dict"

    # Zero-import check: poison xtrax & block importing target modules at runtime
    pkg_dir = tmp_path / "src" / "demo_port"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "cr_mod.py").write_text(call_src + "raise RuntimeError('must never execute')\n", encoding="utf-8")
    (pkg_dir / "cue_mod.py").write_text(
        '"""Copied from https://github.com/org/upstream/blob/main/foo.py."""\n\ndef f():\n    return 1\n',
        encoding="utf-8",
    )
    # Networking prose "TCP ports" and tests/ + scripts/scratch/ must NOT trigger false positives
    (pkg_dir / "net_mod.py").write_text(
        '"""Listen on TCP ports and supports HTTP."""\n\nPORTS = [80, 443]\n',
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_copied.py").write_text(
        '"""Copied from upstream."""\n', encoding="utf-8"
    )
    (tmp_path / "scripts" / "scratch").mkdir(parents=True)
    (tmp_path / "scripts" / "scratch" / "261207_probe.py").write_text(
        '"""Ported from upstream."""\n', encoding="utf-8"
    )

    real_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "xtrax" or name.startswith("xtrax.") or name.startswith("demo_port"):
            raise AssertionError(f"forbidden import during AST provenance scan: {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    scanned, scan_errs = scan_repo_provenance(tmp_path, exclude_tests=True)
    assert scan_errs == []
    assert [r.module_name for r in scanned] == ["demo_port.cr_mod"]

    # NC6: lint flags undeclared __provenance__ and heuristic copied-from module, ignores TCP ports & tests/scratch
    issues = check_port_provenance(tmp_path)
    by_path = {(i.path.name, i.issue): i for i in issues}
    assert ("cr_mod.py", "port_provenance_undeclared") in by_path
    assert by_path[("cr_mod.py", "port_provenance_undeclared")].severity == IssueSeverity.ERROR
    assert ("cue_mod.py", "port_provenance_missing") in by_path
    assert by_path[("cue_mod.py", "port_provenance_missing")].severity == IssueSeverity.WARNING
    assert all(i.path.name not in ("net_mod.py", "test_copied.py", "261207_probe.py") for i in issues)
    assert detect_undeclared_port_cues('"""TCP ports."""\n') == []

    # NC7: clean-room contradiction (__provenance__ says clean_room while declaration says ported + upstream file:line ref)
    (pkg_dir / "cr_mod.py").write_text(
        call_src + '# ported from upstream/model.py:42\n',
        encoding="utf-8",
    )
    decl_file = tmp_path / "demo.parity.bth.toml"
    decl_file.write_text(
        _cleanroom_decl_toml(spec_shas=[_SHA_B], mod_rel="ported").replace(
            '"demo_port.core"', '"demo_port.cr_mod"'
        ),
        encoding="utf-8",
    )
    contradiction_issues = [
        i for i in check_port_provenance(tmp_path) if i.path.name == "cr_mod.py"
    ]
    assert any(i.issue == "clean_room_contradiction" for i in contradiction_issues)
    assert len(contradiction_issues) >= 2  # relationship mismatch + upstream ref leak


def test_zero_xtrax_imports_in_bathos_source() -> None:
    src_root = Path(__file__).resolve().parent.parent / "src" / "bathos"
    offenders: list[str] = []
    for py_path in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "xtrax" or alias.name.startswith("xtrax."):
                        offenders.append(f"{py_path.relative_to(src_root)}:{node.lineno}")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and (node.module == "xtrax" or node.module.startswith("xtrax."))
            ):
                offenders.append(f"{py_path.relative_to(src_root)}:{node.lineno}")
    assert offenders == [], f"bathos must never import xtrax (§8.2): {offenders}"


# ── NC9-NC11: [port_provenance] sidecar, Run.metadata, bth cite, claim.py, D1 PROVENANCE_KEYS ─


def test_nc10_d1_runtime_provenance_keys_no_unknown_warnings(tmp_path: Path, caplog) -> None:
    sc_path = tmp_path / "exp.bth.toml"
    sc_path.write_text(
        """
[experiment]
hypothesis = "env capture settings should parse without warnings"

[provenance]
track_packages = ["numpy"]
anchor_timeout_s = 15
env_capture = "on"
probe_timeout_s = 30
shim_hash_budget_s = 5

[outcomes.pass]
condition = "x > 0"
decision = "ok"

[result_schema]
x = "float"
""",
        encoding="utf-8",
    )
    with caplog.at_level("WARNING"):
        sc = parse_sidecar(sc_path)
    assert sc.anchor_timeout_s == 15.0
    assert "Unknown key in [provenance]" not in caplog.text


def test_nc9_port_provenance_sidecar_validation_runner_cite_and_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Invalid [port_provenance] rejected in validate.py
    bad_sc_path = tmp_path / "bad.bth.toml"
    bad_sc_path.write_text(
        """
[experiment]
hypothesis = "bad port provenance"

[port_provenance]
upstream = "https://github.com/org/upstream"
relationship = "bogus_rel"
license = "MIT"
licence_sha256 = "not-hex"

[outcomes.pass]
condition = "x > 0"
decision = "ok"

[result_schema]
x = "float"
""",
        encoding="utf-8",
    )
    bad_sc = parse_sidecar(bad_sc_path)
    res_bad = validate_sidecar(bad_sc, bad_sc_path)
    assert not res_bad.ok
    msgs = "\n".join(e.message for e in res_bad.errors)
    assert "relationship" in msgs
    assert "UK spelling 'licence'" in msgs
    assert "licence_sha256" in msgs

    # clean_room + read_upstream_source=true contradiction rejected
    cr_bad_path = tmp_path / "cr_bad.bth.toml"
    cr_bad_path.write_text(
        """
[experiment]
hypothesis = "contradictory clean_room"

[port_provenance]
upstream = "https://github.com/org/upstream"
relationship = "clean_room"
revision = "abc123"
licence = "MIT"
read_upstream_source = true

[outcomes.pass]
condition = "x > 0"
decision = "ok"

[result_schema]
x = "float"
""",
        encoding="utf-8",
    )
    res_cr = validate_sidecar(parse_sidecar(cr_bad_path), cr_bad_path)
    assert not res_cr.ok
    assert any("read_upstream_source" in e.message for e in res_cr.errors)

    # 2. Valid [port_provenance] round-trip, runner Run.metadata, bth cite
    proj = tmp_path / "proj"
    scripts_dir = proj / "scripts" / "experiments"
    scripts_dir.mkdir(parents=True)
    _init_git_repo(proj)
    (proj / ".bth.toml").write_text('project_slug = "port-demo"\n', encoding="utf-8")

    script_py = scripts_dir / "check_port.py"
    script_py.write_text(
        'import json, os, pathlib\n'
        'pathlib.Path(os.environ["BTH_RESULTS_PATH"]).write_text(json.dumps({"err": 0.001}))\n',
        encoding="utf-8",
    )
    good_sc_path = scripts_dir / "check_port.bth.toml"
    good_sc_path.write_text(
        f"""
[experiment]
hypothesis = "ported method matches upstream within tolerance"
stage_name = "exploration"

[observe]
outputs = ["err"]

[port_provenance]
upstream = "https://github.com/org/upstream"
relationship = "ported"
revision = "deadbeef1234"
licence = "Apache-2.0"
licence_sha256 = "{_SHA_A}"
read_upstream_source = true

[outcomes.pass]
condition = "err < 0.01"
decision = "accept"
reasoning = "within tolerance"
source = "provisional:parity tolerance check"

[outcomes.fail]
condition = "err >= 0.01"
decision = "debug"
reasoning = "exceeds tolerance"
is_residual = true

[result_schema]
err = "float"
""",
        encoding="utf-8",
    )
    parsed_good = parse_sidecar(good_sc_path)
    assert validate_sidecar(parsed_good, good_sc_path).ok
    rebuilt = Sidecar.from_declaration(parsed_good.to_declaration())
    assert rebuilt.port_provenance is not None
    assert rebuilt.port_provenance.relationship == "ported"
    assert rebuilt.port_provenance.read_upstream_source is True

    cat_dir = tmp_path / "cat"
    init_catalog(cat_dir)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "port-demo")
    subprocess.run(["git", "add", "."], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add script"], cwd=proj, check=True)

    rc = run_script(
        argv=[sys.executable, str(script_py)],
        project_slug="port-demo",
        catalog_dir=cat_dir,
        output_paths=[],
        tags=[],
        cwd=proj,
    )
    assert rc == 0

    from bathos.query import list_runs

    runs = list_runs(catalog_dir=cat_dir, project="port-demo")
    assert len(runs) == 1
    run = runs[0]
    meta = json.loads(run.metadata)
    assert meta["port_provenance"]["relationship"] == "ported"
    assert meta["port_provenance"]["revision"] == "deadbeef1234"
    assert meta["port_provenance"]["read_upstream_source"] is True

    cited_md = format_citation(run, fmt="markdown")
    assert "Port provenance:" in cited_md
    assert "relationship=ported" in cited_md
    assert "parity proves behaviour, never independence" in cited_md

    cited_json = json.loads(format_citation(run, fmt="json"))
    assert cited_json["port_provenance"]["revision"] == "deadbeef1234"
    assert cited_json["port_provenance_note"] == "parity proves behaviour, never independence"

    # 3. claim.py checks: "parity proves behaviour, never independence" & upstream revision mismatch
    db = duckdb.connect(":memory:")
    db.execute(
        """
        CREATE TABLE campaigns (
            id TEXT PRIMARY KEY,
            project_slug TEXT NOT NULL,
            name TEXT NOT NULL,
            mode TEXT NOT NULL,
            question TEXT,
            hypothesis TEXT,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            concluded_at TEXT,
            conclusion TEXT,
            outcome_label TEXT,
            parent_campaign_id TEXT,
            stopping_threshold REAL,
            claim_path TEXT,
            claim_sha256 TEXT,
            claim_mode TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE runs (
            id VARCHAR, project_slug VARCHAR, command VARCHAR, argv VARCHAR,
            git_hash VARCHAR, git_branch VARCHAR, git_dirty BOOLEAN,
            timestamp TIMESTAMP, duration_s DOUBLE, exit_code INTEGER,
            status VARCHAR, output_paths VARCHAR, tags VARCHAR, outcome VARCHAR,
            metadata VARCHAR, sidecar_sha256 VARCHAR, manifest_sha256 VARCHAR,
            manifest_path VARCHAR, campaign_id VARCHAR, slurm_job_id VARCHAR,
            slurm_array_task_id VARCHAR, parity_run_type VARCHAR,
            claim_discriminates VARCHAR, claim_isolates VARCHAR
        )
        """
    )
    parity_meta = json.dumps(
        {
            "port_provenance": {
                "upstream": "https://github.com/org/upstream",
                "relationship": "ported",
                "revision": "deadbeef1234",
                "licence": "Apache-2.0",
                "read_upstream_source": True,
            },
            "parity_scope": {
                "comparison_kind": "reference",
                "layer_under_test": "module",
                "oracle": "upstream:fn",
            },
            "parity_regime": {"scored_scope": "all"},
        }
    )
    parity_run = Run(
        id="11111111-1111-1111-1111-111111111111",
        project_slug="port-demo",
        command="uv run python scripts/validation/check_port.py",
        argv=["uv", "run", "python", "scripts/validation/check_port.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.now(UTC),
        duration_s=1.0,
        exit_code=0,
        status="completed",
        output_paths=[],
        tags=[],
        outcome="pass",
        metadata=parity_meta,
        parity_run_type="literature_parity",
    )
    write_run(parity_run, cat_dir)
    db.execute(
        "INSERT INTO runs VALUES (?, ?, ?, '[]', ?, 'main', false, NOW(), 1.0, 0, 'completed', '[]', '[]', 'pass', ?, '', '', '', NULL, NULL, NULL, 'literature_parity', NULL, NULL)",
        [parity_run.id, parity_run.project_slug, parity_run.command, parity_run.git_hash, parity_meta],
    )

    claims_dir = proj / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    claim_indep = claims_dir / "claim_indep.toml"
    claim_indep.write_text(
        f"""
[claim]
headline = "Ported baseline claim"
kill_condition = "Divergence exceeds tolerance"
kill_condition_satisfiable_by_null = false
campaign_id = "camp1"

[[hypotheses]]
id = "H_main"
label = "Method beats baseline"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Clause"
hypothesis_ids = ["H_main", "H_null"]

[[confounds]]
id = "C_ref"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = "{parity_run.id}"
independent = true
upstream_revision = "deadbeef1234"
""",
        encoding="utf-8",
    )
    val_indep = validate_claim(
        parse_claim(claim_indep), db=db, catalog_dir=cat_dir, workspace_root=proj
    )
    assert not val_indep.ok
    assert any("parity proves behaviour, never independence" in e.message for e in val_indep.errors)

    chk_indep = parity_confound_check(claim_indep, db=db)
    assert chk_indep["confounds"][0]["status"] == "uncontrolled"
    assert chk_indep["confounds"][0]["independence_note"] == "parity proves behaviour, never independence"

    # Revision mismatch -> rejected in validate_claim and attest_parity
    claim_rev_mismatch = claims_dir / "claim_rev.toml"
    claim_rev_mismatch.write_text(
        f"""
[claim]
headline = "Ported baseline claim"
kill_condition = "Divergence exceeds tolerance"
kill_condition_satisfiable_by_null = false
campaign_id = "camp1"

[[hypotheses]]
id = "H_main"
label = "Method beats baseline"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Clause"
hypothesis_ids = ["H_main", "H_null"]

[[confounds]]
id = "C_ref"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = "{parity_run.id}"
upstream_revision = "000000000000"
""",
        encoding="utf-8",
    )
    val_rev = validate_claim(
        parse_claim(claim_rev_mismatch), db=db, catalog_dir=cat_dir, workspace_root=proj
    )
    assert not val_rev.ok
    assert any("revision mismatch" in e.message for e in val_rev.errors)

    # attest_parity refuses revision mismatch before mutating claim file
    claim_attest = claims_dir / "claim_attest.toml"
    claim_attest_text = """
[claim]
headline = "Attest revision mismatch"
kill_condition = "Divergence exceeds tolerance"
kill_condition_satisfiable_by_null = false
campaign_id = "camp_attest"

[[hypotheses]]
id = "H_main"
label = "Method beats baseline"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Clause"
hypothesis_ids = ["H_main", "H_null"]

[[confounds]]
id = "C_ref"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = ""
upstream_revision = "000000000000"
"""
    claim_attest.write_text(claim_attest_text, encoding="utf-8")
    claim_attest_sha = hashlib.sha256(claim_attest.read_bytes()).hexdigest()
    db.execute(
        "INSERT INTO campaigns VALUES ('camp_attest', 'port-demo', 'camp_attest', 'confirmatory', 'q', 'h', 'active', '2026-12-07T00:00:00Z', NULL, NULL, NULL, NULL, NULL, '.bth/claims/claim_attest.toml', ?, 'strict')",
        [claim_attest_sha],
    )
    with pytest.raises(ValueError, match="revision mismatch"):
        attest_parity(
            "camp_attest",
            parity_run.id,
            db=db,
            workspace_root=proj,
            catalog_dir=cat_dir,
        )

    # Valid ported baseline WITHOUT independence claim -> controlled + independence_note surfaced
    claim_ok = claims_dir / "claim_ok.toml"
    claim_ok.write_text(
        f"""
[claim]
headline = "Ported baseline claim"
kill_condition = "Divergence exceeds tolerance"
kill_condition_satisfiable_by_null = false
campaign_id = "camp1"

[[hypotheses]]
id = "H_main"
label = "Method beats baseline"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Clause"
hypothesis_ids = ["H_main", "H_null"]

[[confounds]]
id = "C_ref"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = "{parity_run.id}"
upstream_revision = "deadbeef1234"
""",
        encoding="utf-8",
    )
    chk_ok = parity_confound_check(claim_ok, db=db)
    assert chk_ok["confounds"][0]["status"] == "controlled"
    assert chk_ok["confounds"][0]["independence_note"] == "parity proves behaviour, never independence"
    assert validate_claim(
        parse_claim(claim_ok), db=db, catalog_dir=cat_dir, workspace_root=proj
    ).ok

    # Corpus PRTY-005 fires on [port_provenance] sidecars
    ctx = build_context(script_py, catalog_dir=cat_dir)
    assert ctx["has_port_provenance"] is True
    fired, uneval = applicable_cards(ctx)
    assert uneval == []
    assert "PRTY-005" in {c.id for c in fired}
    assert "PRTY-005" in load_corpus().by_id()


def test_sidecar_port_provenance_lint_revision_mismatch(tmp_path: Path) -> None:
    decl_dir = tmp_path / "parity"
    decl_dir.mkdir()
    (decl_dir / "demo.parity.bth.toml").write_text(
        _cleanroom_decl_toml(spec_shas=[_SHA_B], mod_rel="ported"),
        encoding="utf-8",
    )
    scripts = tmp_path / "scripts" / "experiments"
    scripts.mkdir(parents=True)
    (scripts / "check_rev.py").write_text("print(1)\n", encoding="utf-8")
    (scripts / "check_rev.bth.toml").write_text(
        """
[experiment]
hypothesis = "rev mismatch check"

[parity]
record = "cr-demo-v1"
declaration = "../../parity/demo.parity.bth.toml"

[port_provenance]
upstream = "https://github.com/acme-lab/upstream_ref"
relationship = "ported"
revision = "0000000000000000000000000000000000000000"
licence = "MIT"

[outcomes.pass]
condition = "x < 1"
decision = "go"

[result_schema]
x = "float"
""",
        encoding="utf-8",
    )
    issues = check_port_provenance(tmp_path)
    assert any(i.issue == "port_provenance_revision_mismatch" for i in issues)
