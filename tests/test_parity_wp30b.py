"""Tests for WP30b: report diff, shared stages, per-component detail, metric-ledger & provenance sections."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.catalog import init_catalog, write_run
from bathos.mcp import mcp_parity_report_diff_tool, parity_report_diff_tool
from bathos.parity.axes import RING0_ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.badge import render_t0, render_t1, validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import (
    build_parity_report,
    canonical_report_bytes,
    render_report_html,
    render_report_markdown,
    validate_report_structure,
    verify_parity_report,
)
from bathos.parity.report_diff import (
    ParityReportDiffError,
    diff_parity_report_files,
    diff_parity_reports,
)
from bathos.parity.schema import compute_cell_id
from bathos.parity.shared_stages import (
    SHARED_STAGE_UNCONFIRMED_FLAG,
    evaluate_shared_stages,
    format_shared_stage_statement,
)
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import install_declare_seed, render_test_declaration


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_bth_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "bathos.cli_cyclopts", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo_dir), check=True)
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


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _store_env_blob(
    store_dir: Path,
    packages: dict[str, str] | None = None,
    *,
    foreign_runtime: bool = False,
) -> str:
    blob: dict[str, Any] = {
        "schema": "bathos.env_blob/1",
        "env_completeness": "complete",
        "python": {"status": "failed:no_python_interpreter" if foreign_runtime else "captured"},
        "foreign_runtime": (
            {"status": "captured", "engine": "openmm"} if foreign_runtime else {"status": "not_applicable"}
        ),
        "packages": (
            {"status": "failed:no_python_interpreter", "packages": {}}
            if foreign_runtime
            else {"status": "captured", "packages": dict(packages or {})}
        ),
    }
    raw = json.dumps(blob, sort_keys=True).encode("utf-8")
    return ParityStore(store_dir).put_bytes(raw)


def _recompute_badge(rep: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in rep.items() if k != "badge"}
    h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(body, h1)
    out = dict(body)
    out["badge"] = {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    return out


def _build_basic_report(
    tmp_path: Path,
    *,
    record_id: str = "wp30b-demo-v1",
    shared_stages_toml: str = "",
    provenance_toml: str = "",
    ours_packages: dict[str, str] | None = None,
    ref_packages: dict[str, str] | None = None,
    ref_foreign_runtime: bool = False,
    ours_arr: np.ndarray | None = None,
) -> tuple[Path, Path, Path, Path, Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git_hash = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)

    raw_toml = without_declared_frameworks(
        render_test_declaration(record_id, impl_name="expaloma").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
    )
    if shared_stages_toml:
        raw_toml = raw_toml.rstrip() + "\n\n" + shared_stages_toml.strip() + "\n"
    if provenance_toml:
        raw_toml = raw_toml.rstrip() + "\n\n" + provenance_toml.strip() + "\n"

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw_toml, encoding="utf-8")
    decl = tomllib.loads(raw_toml)
    declare_parity_record(decl_path, parity_store=store_dir)

    cid = _cell_id(decl)
    ours_env_sha = _store_env_blob(store_dir, ours_packages)
    ref_env_sha = _store_env_blob(store_dir, ref_packages, foreign_runtime=ref_foreign_runtime)

    arr_ref = np.array([1.0, 2.0], dtype=np.float32)
    arr_ours = ours_arr if ours_arr is not None else np.array([1.0, 2.0], dtype=np.float32)

    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash=git_hash,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=_sha_file(decl_path),
            env_blob_sha256=ours_env_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id="r1",
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat_dir,
    )
    write_cell_evidence(
        store=store_dir,
        record_id=record_id,
        cell_id=cid,
        run_id="r1",
        ours_arrays={"scores": arr_ours},
        reference_arrays={"scores": arr_ref},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store_dir, "r1", ours_arrays={"scores": arr_ours}, ref_arrays={"scores": arr_ref}),
        witnesses={
            "reference_checkout": {
                "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                "dirty": False,
                "status": "ok",
            }
        },
        ref_env_blob_sha256=ref_env_sha,
    )
    seed_passing_nc(store_dir, cat_dir, record_id, "score-main", decl_sha=_sha_file(decl_path))

    graded = grade_parity_record(
        decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        as_of="2026-11-24T12:00:00Z",
        track_run=False,
    )
    rep_path, report = build_parity_report(
        graded.result_path,
        decl_path=decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
    )
    return decl_path, graded.result_path, rep_path, store_dir, cat_dir, report


class TestReportDiffWP30b:
    def test_acceptance_diff_reports_planted_verdict_change_and_metric_deltas(self, tmp_path: Path) -> None:
        _, _, rep_a_path, _, _, rep_a = _build_basic_report(tmp_path / "a")
        _, _, rep_b_path, _, _, rep_b = _build_basic_report(
            tmp_path / "b",
            ours_arr=np.array([1.5, 2.0], dtype=np.float32),
        )
        assert rep_a["cells"][0]["verdict"] == "pass"
        assert rep_b["cells"][0]["verdict"] == "fail"

        diff = diff_parity_report_files(rep_a_path, rep_b_path)
        assert diff["schema_version"] == "parity_report_diff.v1"
        assert diff["summary"]["verdict_changes"] == 1
        assert diff["verdict_changes"][0]["from"] == "pass"
        assert diff["verdict_changes"][0]["to"] == "fail"
        assert diff["summary"]["metric_deltas"] == 1
        delta_entry = diff["metric_deltas"][0]["metrics"]["max_abs_diff"]
        assert delta_entry["from"] == pytest.approx(0.0)
        assert delta_entry["to"] == pytest.approx(0.5)
        assert delta_entry["delta"] == pytest.approx(0.5)
        assert diff["added_cells"] == []
        assert diff["removed_cells"] == []

        # CLI & MCP both emit the same structured JSON diff
        proc = _run_bth_cli("parity", "report", "diff", str(rep_a_path), str(rep_b_path), cwd=tmp_path)
        assert proc.returncode == 0, proc.stderr
        cli_diff = json.loads(proc.stdout)
        assert cli_diff == diff

        mcp_res = parity_report_diff_tool(report_a=str(rep_a_path), report_b=str(rep_b_path))
        assert mcp_res["ok"] is True
        assert mcp_res["summary"]["verdict_changes"] == 1

    def test_nc_planted_overlay_change_only_is_overlay_not_verdict_change(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep_a = _build_basic_report(tmp_path / "a")
        rep_b = copy.deepcopy(rep_a)
        rep_b["cells"][0]["overlays"] = sorted({*rep_b["cells"][0].get("overlays", []), "stale"})
        rep_b = _recompute_badge(rep_b)

        diff = diff_parity_reports(rep_a, rep_b)
        assert diff["verdict_changes"] == []
        assert diff["summary"]["verdict_changes"] == 0
        assert diff["summary"]["overlay_changes"] == 1
        assert diff["overlay_changes"][0]["added"] == ["stale"]
        assert diff["overlay_changes"][0]["removed"] == []

    def test_nc_kind_change_and_added_removed_cells(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep_a = _build_basic_report(tmp_path / "a")
        rep_b = copy.deepcopy(rep_a)
        rep_b["cells"][0]["declared_kind"] = "bitwise"
        rep_b["cells"][0]["achieved_kinds"] = ["within_tolerance"]
        extra_cell = copy.deepcopy(rep_b["cells"][0])
        extra_cell["cell_id"] = "f" * 16
        rep_b["cells"].append(extra_cell)

        rep_c = copy.deepcopy(rep_a)
        rep_c["cells"] = []

        diff_ab = diff_parity_reports(rep_a, rep_b)
        assert diff_ab["summary"]["kind_changes"] == 1
        kc = diff_ab["kind_changes"][0]
        assert kc["declared_kind"] == {"from": "within_tolerance", "to": "bitwise"}
        assert kc["declared_kind_changed"] is True
        assert diff_ab["summary"]["added_cells"] == 1
        assert diff_ab["added_cells"][0]["cell_id"] == "f" * 16
        assert diff_ab["removed_cells"] == []

        diff_ac = diff_parity_reports(rep_a, rep_c)
        assert diff_ac["summary"]["removed_cells"] == 1
        assert diff_ac["removed_cells"][0]["cell_id"] == rep_a["cells"][0]["cell_id"]

    def test_nc_invalid_diff_inputs_refused(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.json"
        bad = tmp_path / "bad.json"
        bad.write_text('{"schema_version": "other"}', encoding="utf-8")

        with pytest.raises(ParityReportDiffError):
            diff_parity_report_files(missing, bad)

        proc = _run_bth_cli("parity", "report", "diff", str(missing), str(bad), cwd=tmp_path)
        assert proc.returncode != 0

        mcp_err = parity_report_diff_tool(report_a=str(missing), report_b=str(bad))
        assert mcp_err["ok"] is False
        assert mcp_err["error_code"] == "parity_report_diff_error"


class TestSharedStagesWP30b:
    _STAGE_TOML = (
        "[[shared_stage]]\n"
        'id = "featurise"\n'
        'name = "molecular graph construction"\n'
        'library = "rdkit-pypi"\n'
        'version = "2024.3.1"\n'
        'produces = "atom features, edges and edge features"\n'
    )

    def test_shared_stage_both_sides_confirmed_and_badge_t1_only(self, tmp_path: Path) -> None:
        _, _, rep_path, store_dir, cat_dir, rep = _build_basic_report(
            tmp_path,
            shared_stages_toml=self._STAGE_TOML,
            ours_packages={"RDKit_PyPI": "2024.3.1", "numpy": "2.0.0"},
            ref_packages={"rdkit-pypi": "2024.3.1", "numpy": "2.0.0"},
        )
        ss = rep["shared_stages"]
        assert ss["declared_count"] == 1
        assert ss["flags"] == []
        st = ss["stages"][0]
        assert st["environment_match"] == "both"
        assert st["confirmed"] is True
        assert st["flags"] == []
        assert st["statement"] == (
            "This record does not test molecular graph construction: both sides run "
            "rdkit-pypi 2024.3.1, so its output (atom features, edges and edge features) "
            "is the same code on both sides."
        )
        assert "shared stages (1)" in rep["badge"]["t1"].split(" · ")
        assert "shared stages" not in rep["badge"]["t0"]
        assert validate_badge(rep["badge"]["t0"], rep["badge"]["t1"], rep) == []
        assert validate_report_structure(rep) == []

        rep_schema = load_schema("parity_report.v1.json")
        jsonschema.validate(instance=rep, schema=rep_schema)
        assert verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"] is True

        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert "Shared Stages" in md
        assert st["statement"] in md
        assert "both" in md
        assert st["statement"] in html_doc

    def test_nc_shared_stage_one_side_only_sets_unconfirmed_without_verdict_change(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep = _build_basic_report(
            tmp_path,
            shared_stages_toml=self._STAGE_TOML,
            ours_packages={"rdkit-pypi": "2024.3.1"},
            ref_packages={"numpy": "2.0.0"},
        )
        assert rep["cells"][0]["verdict"] == "pass"
        assert "PASSES WITHIN-TOLERANCE" in rep["badge"]["t0"]
        ss = rep["shared_stages"]
        assert ss["stages"][0]["environment_match"] == "one side"
        assert ss["stages"][0]["confirmed"] is False
        assert ss["flags"] == [SHARED_STAGE_UNCONFIRMED_FLAG]
        assert SHARED_STAGE_UNCONFIRMED_FLAG in ss["stages"][0]["flags"]
        md = render_report_markdown(rep)
        assert "one side" in md
        assert SHARED_STAGE_UNCONFIRMED_FLAG in md

    def test_nc_shared_stage_neither_and_foreign_runtime_not_computed(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep_neither = _build_basic_report(
            tmp_path / "neither",
            shared_stages_toml=self._STAGE_TOML,
            ours_packages={"numpy": "2.0.0"},
            ref_packages={"numpy": "2.0.0"},
        )
        assert rep_neither["shared_stages"]["stages"][0]["environment_match"] == "neither"
        assert rep_neither["shared_stages"]["flags"] == [SHARED_STAGE_UNCONFIRMED_FLAG]
        assert rep_neither["cells"][0]["verdict"] == "pass"

        _, _, _, _, _, rep_foreign = _build_basic_report(
            tmp_path / "foreign",
            shared_stages_toml=self._STAGE_TOML,
            ours_packages={"rdkit-pypi": "2024.3.1"},
            ref_foreign_runtime=True,
        )
        assert rep_foreign["shared_stages"]["stages"][0]["environment_match"] == "not computed"
        assert rep_foreign["shared_stages"]["flags"] == [SHARED_STAGE_UNCONFIRMED_FLAG]
        assert rep_foreign["cells"][0]["verdict"] == "pass"

    def test_nc_no_shared_stage_block_states_none_declared(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep = _build_basic_report(tmp_path)
        ss = rep["shared_stages"]
        assert ss["declared_count"] == 0
        assert ss["stages"] == []
        assert "No shared stages declared" in ss["statement"]
        assert "shared stages" not in rep["badge"]["t1"]
        assert "shared stages" not in rep["badge"]["t0"]
        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert "No shared stages declared" in md
        assert "No shared stages declared" in html_doc

    def test_nc_badge_validation_rejects_wrong_shared_stage_count_or_t0_leak(self) -> None:
        decl = tomllib.loads(render_test_declaration("ss-badge-v1", impl_name="expaloma"))
        cells = [
            {
                "cell_id": "0" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "pass",
                "overlays": [],
            }
        ]
        clauses, gates, counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=RING0_ACTIVE_G_CODES,
            baseline_sha="a" * 64,
            graded_sha="a" * 64,
        )
        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {"layer_under_test": "model", "badge_min_tier": "toy", "instrumentation": "instrumented", "mode": "confirmatory"},
            "tool": {"name": "expaloma", "revision": "1" * 40, "third_party": False},
            "references": decl["reference"],
            "cells": cells,
            "cell_counts": counts,
            "clauses": clauses,
            "gates": gates,
            "shared_stages": {
                "declared_count": 2,
                "stages": [{"id": "s1"}, {"id": "s2"}],
                "flags": [],
                "statement": "2 shared stages declared.",
            },
        }
        h2 = "b" * 64
        t1 = render_t1(body, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(body, h1)
        assert "shared stages (2)" in t1.split(" · ")
        assert "shared stages" not in t0
        assert validate_badge(t0, t1, body) == []

        # NC: T1 claims shared stages (1) when 2 declared
        errs_wrong_count = validate_badge(t0, t1.replace("shared stages (2)", "shared stages (1)"), body)
        assert any("shared stages (2)" in e for e in errs_wrong_count)

        # NC: T0 carries shared stages (2)
        errs_t0_leak = validate_badge(t0.replace(" · self-reported", " · shared stages (2) · self-reported"), t1, body)
        assert any("T0 must not contain 'shared stages" in e for e in errs_t0_leak)


class TestSectionsAndPerComponentDetailWP30b:
    def test_per_component_detail_metric_ledger_provenance_and_audit(self, tmp_path: Path) -> None:
        spec_sha = hashlib.sha256(b"wp30b-clean-room-spec").hexdigest()
        deny_sha = hashlib.sha256(b"wp30b-deny-policy").hexdigest()
        vonly_sha = hashlib.sha256(b"wp30b-verifier-only-toml").hexdigest()
        prov_toml = (
            "[provenance]\n"
            'level_claimed = "L2-hook"\n'
            f'spec_sha256 = ["{spec_sha}"]\n'
            'spec_author = "spec-author"\n'
            'implementer_sessions = ["sess-impl-1"]\n'
            f'deny_policy_sha256 = "{deny_sha}"\n'
            f'verifier_only_toml_sha256 = "{vonly_sha}"\n'
            "[[provenance.modules]]\n"
            'module = "expaloma.model"\n'
            'upstream = "https://github.com/bathos-tests/upstream"\n'
            'relationship = "clean_room"\n'
            'revision = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"\n'
            'licence = "MIT"\n'
        )
        decl_path, res_path, rep_path, store_dir, cat_dir, rep = _build_basic_report(
            tmp_path / "with_prov",
            provenance_toml=prov_toml,
            ours_packages={"numpy": "2.0.0"},
            ref_packages={"numpy": "2.0.0"},
        )

        # Per-component detail
        assert isinstance(rep["component_details"], list) and len(rep["component_details"]) == 1
        cd = rep["component_details"][0]
        assert cd["id"] == "model"
        assert cd["verdict_counts"]["pass"] == 1
        assert cd["is_first_divergence"] is False

        # Metric-ledger section surfaced from precedents + uses
        ml = rep["metric_ledger"]
        assert isinstance(ml, dict)
        assert ml["all_valid"] is True
        assert ml["uses"][0]["use_id"] == "score-main"
        assert ml["uses"][0]["metric_id"] == "max_abs_diff"

        # Provenance section surfaced with D3 clean-room projection
        prov = rep["provenance"]
        assert isinstance(prov, dict)
        assert prov["clean_room"] is True
        assert prov["level_claimed"] == "L2-hook"
        assert prov["spec_sha256"] == [spec_sha]
        assert prov["deny_policy_sha256"] == deny_sha
        assert "verifier_sessions" not in prov
        assert "verifier_only_toml_path" not in prov
        assert prov["modules"][0]["module"] == "expaloma.model"

        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert "Per-Component Detail" in md
        assert "Metric Ledger" in md
        assert "Provenance" in md
        assert "expaloma.model" in md
        assert "Per-Component Detail" in html_doc

        # Audit built BEFORE report build is surfaced; audit run AFTER report build preserves verify
        assert rep["audit"] == "not computed"
        audit_res = audit_parity_record(
            res_path,
            decl_path=decl_path,
            report_path=rep_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            track_run=False,
        )
        assert isinstance(audit_res["audit_sha256"], str) and len(audit_res["audit_sha256"]) == 64
        # Existing report built pre-audit must STILL verify cleanly
        assert verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"] is True

        # Rebuilding report after audit now surfaces the anchored audit record
        rep_after_p = rep_path.parent / "after_audit.parity.report.json"
        _, rep_after = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=rep_after_p,
        )
        assert isinstance(rep_after["audit"], dict)
        assert rep_after["audit"]["audit_sha256"] == audit_res["audit_sha256"]
        assert rep_after["audit"]["ok"] == audit_res["ok"]
        assert rep_after["audit"]["breaks_count"] == len(audit_res["breaks"])
        assert verify_parity_report(rep_after_p, parity_store=store_dir, catalog_dir=cat_dir)["verified"] is True

    def test_shared_stages_same_process_and_report_diff_clauses_and_stages(self, tmp_path: Path) -> None:
        # same_process compared calls without separate ref_env_blob_sha256 resolves both sides from ours
        store_dir = tmp_path / "sp_store"
        ours_sha = _store_env_blob(store_dir, {"rdkit-pypi": "2024.3.1"})
        decl = {
            "shared_stage": [
                {
                    "id": "feat",
                    "name": "graph builder",
                    "library": "rdkit-pypi",
                    "version": "2024.3.1",
                    "produces": "node and edge tensors",
                }
            ]
        }
        result = {
            "record_id": "sp-rec-v1",
            "evidence_runs": [{"run_id": "r-sp", "env_blob_sha256": ours_sha}],
            "cells": [{"cell_id": "c1", "cell_evidence_sha256": "e1"}],
        }
        from tests._parity_compared_calls import matching_both_sides

        ours_arr = {"y": np.array([1.0], dtype=np.float32)}
        ref_arr = {"y": np.array([1.0], dtype=np.float32)}
        cc_records = matching_both_sides(ours_arr, ref_arr)
        for rec in cc_records:
            rec["pid"] = 1234
        write_cell_evidence(
            store=store_dir,
            record_id="sp-rec-v1",
            cell_id="c1",
            run_id="r-sp",
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=cc_records,
        )
        ss = evaluate_shared_stages(declaration=decl, result=result, store=ParityStore(store_dir))
        assert ss["declared_count"] == 1
        assert ss["stages"][0]["environment_match"] == "both"
        assert ss["flags"] == []

        # Diff detects clause axis and shared_stages changes
        _, _, _, _, _, rep_a = _build_basic_report(tmp_path / "da")
        _, _, _, _, _, rep_b = _build_basic_report(
            tmp_path / "db",
            shared_stages_toml=(
                "[[shared_stage]]\n"
                'id = "feat"\nname = "graph builder"\nlibrary = "rdkit-pypi"\n'
                'version = "2024.3.1"\nproduces = "node and edge tensors"\n'
            ),
            ours_packages={"rdkit-pypi": "2024.3.1"},
            ref_packages={"rdkit-pypi": "2024.3.1"},
            ours_arr=np.array([2.0, 2.0], dtype=np.float32),
        )
        diff = diff_parity_reports(rep_a, rep_b)
        assert diff["summary"]["clause_axis_changes"] == 1
        assert diff["summary"]["shared_stages_changed"] is True
        assert diff["shared_stages_changes"]["from_count"] == 0
        assert diff["shared_stages_changes"]["to_count"] == 1

    def test_defensive_amendments_and_synthetic_render_compatibility(self, tmp_path: Path) -> None:
        _, _, _, _, _, rep = _build_basic_report(tmp_path)
        assert rep["amendments"] == []

        # Exercise WP55-populated report with both uncleared and route-cleared amendment entries
        rep_am = copy.deepcopy(rep)
        rep_am["amendments"] = [
            {
                "entry_id": "amd-1",
                "kind": "threshold_widened",
                "route": None,
                "status": "uncleared",
                "cleared": False,
                "from_baseline_diff": False,
                "scope_cell_ids": ["cell:1"],
                "record_level": False,
                "detail": "widened atol after results",
                "evidence": {},
            },
            {
                "entry_id": "amd-2",
                "kind": "post_change_rerun",
                "route": "R",
                "status": "cleared",
                "cleared": True,
                "from_baseline_diff": True,
                "scope_cell_ids": ["cell:2"],
                "record_level": False,
                "detail": "re-run under unchanged criteria",
                "evidence": {},
            },
        ]
        rep_am["dual_display_result"] = {
            "basis": "registered",
            "clauses": copy.deepcopy(rep_am["clauses"]),
        }
        rep_am["prior_records_on_pair"] = 2
        rep_am = _recompute_badge(rep_am)
        assert "as registered:" in rep_am["badge"]["t0"]
        assert "as registered:" in rep_am["badge"]["t1"]
        assert "amendments after results (1)" in rep_am["badge"]["t1"]
        assert "amended, re-run under unchanged criteria (1)" in rep_am["badge"]["t1"]
        md = render_report_markdown(rep_am)
        html_doc = render_report_html(rep_am)
        assert "amd-1" in md
        assert "amd-2" in md
        assert "prior records on this pair (2)" in md
        assert "amd-1" in html_doc
        assert "amd-2" in html_doc
        assert "prior records on this pair (2)" in html_doc

        # Unused import guard check
        assert callable(evaluate_shared_stages)
        assert callable(format_shared_stage_statement)
        assert callable(mcp_parity_report_diff_tool)

    def test_diff_clauses_matches_semantically_when_result_rank_swaps_positions(self, tmp_path: Path) -> None:
        _, _, _, _, _, base_rep = _build_basic_report(tmp_path / "swap")

        def _make_clause(
            clause_id: str,
            kind: str,
            result_val: str,
            passing: int,
            required: int,
            *,
            fallback_from: str | None = None,
            incompat: str | None = None,
        ) -> dict[str, Any]:
            return {
                "clause_id": clause_id,
                "kinds": [kind],
                "fallback_from": fallback_from,
                "incompatibility_class": incompat,
                "passing": passing,
                "required": required,
                "axes": {
                    "result": {"value": result_val},
                    "coverage": {"value": "full"},
                    "assurance": {"value": "PROVISIONAL"},
                    "freshness": {"value": "current"},
                    "registration": {"value": "prospective"},
                },
            }

        # Report A: bitwise FAILS (sorted to clause_0), within_tolerance PASSES (clause_1)
        rep_a = copy.deepcopy(base_rep)
        rep_a["clauses"] = [
            _make_clause("clause_0", "bitwise", "FAILS", 0, 2),
            _make_clause("clause_1", "within_tolerance", "PASSES", 3, 3),
        ]

        # Report B: bitwise PASSES (now clause_1), within_tolerance FAILS (now clause_0)
        rep_b = copy.deepcopy(base_rep)
        rep_b["clauses"] = [
            _make_clause("clause_0", "within_tolerance", "FAILS", 2, 3),
            _make_clause("clause_1", "bitwise", "PASSES", 2, 2),
        ]

        diff = diff_parity_reports(rep_a, rep_b)
        by_key = {entry["clause_id"]: entry for entry in diff["clause_axis_changes"]}
        assert set(by_key) == {"bitwise", "within_tolerance"}
        assert by_key["bitwise"]["axes"] == {"result": {"from": "FAILS", "to": "PASSES"}}
        assert by_key["bitwise"]["counts"] == {
            "from": {"passing": 0, "required": 2},
            "to": {"passing": 2, "required": 2},
        }
        assert by_key["within_tolerance"]["axes"] == {"result": {"from": "PASSES", "to": "FAILS"}}
        assert by_key["within_tolerance"]["counts"] == {
            "from": {"passing": 3, "required": 3},
            "to": {"passing": 2, "required": 3},
        }

        # Fallback clauses of the same target kind stay distinct from direct clauses via fallback_from/incompat
        rep_c = copy.deepcopy(base_rep)
        rep_c["clauses"] = [
            _make_clause("clause_0", "within_tolerance", "PASSES", 2, 2),
            _make_clause(
                "clause_1",
                "within_tolerance",
                "PASSES",
                1,
                1,
                fallback_from="bitwise",
                incompat="rng_scheme",
            ),
        ]
        rep_d = copy.deepcopy(rep_c)
        rep_d["clauses"][1]["axes"]["result"]["value"] = "FAILS"
        rep_d["clauses"][1]["passing"] = 0
        diff_cd = diff_parity_reports(rep_c, rep_d)
        assert len(diff_cd["clause_axis_changes"]) == 1
        assert "fallback_from=bitwise" in diff_cd["clause_axis_changes"][0]["clause_id"]
