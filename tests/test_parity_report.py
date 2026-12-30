"""Tests for WP30a: report core, disclosure tiers T0-T3, badge worked examples, and lints."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.parity.axes import RING0_ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.badge import (
    ReportLintError,
    lint_rendered_text,
    render_t0,
    render_t1,
    split_t1_groups,
    validate_badge,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import ParityVerifyError, grade_parity_record
from bathos.parity.report import (
    ParityReportVerifyError,
    build_parity_report,
    canonical_report_bytes,
    render_report_html,
    render_report_markdown,
    validate_report_structure,
    verify_parity_report,
)
from bathos.parity.schema import ALL_G_CODES, compute_cell_id, render_declaration_scaffold
from bathos.parity.store import ParityStore
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
    write_pin_copy,
)
from tests._parity_judgements import (
    install_declare_seed,
    materialize_test_declaration,
    render_test_declaration,
)


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every declare in this module records the scaffold's judgements (G16, WP05a). See _parity_judgements."""
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run carries a complete code key, so G06 is not what these tests are about (WP05a part B)."""
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ledger entries carry a fixed stamp, so G03 never depends on wall-clock order (WP05a). See _parity_clock."""
    freeze_ledger_clock(monkeypatch)


def _run_bth_cli(
    *args: str, env_extra: dict[str, str] | None = None, cwd: Path | None = None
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
        ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
    ).stdout.strip()


def _cell_id(decl: dict, idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


class TestWorkedBadgeExamples:
    def test_example_1_ring0_and_example_20_loosened(self) -> None:
        decl = tomllib.loads(
            render_declaration_scaffold("aminx-frustrampnn-score-v1", impl_name="aminx")
        )
        decl["reference"][0] = {
            "id": "frustrampnn-1ubq",
            "role": "comparator",
            "kind": "sealed_dump",
            "identity": {
                "dump_sha256": "ded4dbb6f472" + "0" * 52,
                "producer_run_id": "run_prod",
                "upstream_commit": "3a03cdc300bf" + "0" * 28,
            },
            "licence": "MIT",
        }
        decl["waiver"] = [
            {
                "cell_selector": f"k{i}",
                "reason_code": "out_of_scope",
                "reason_text": "out of scope",
                "judgement_id": "jdg_w",
            }
            for i in range(3)
        ]
        cells = [
            {
                "cell_id": f"{i:016x}",
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "pass",
                "overlays": [],
                "exploratory": False,
            }
            for i in range(4)
        ]
        clauses, gates, counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=RING0_ACTIVE_G_CODES,
            baseline_sha="a" * 64,
            graded_sha="a" * 64,
            has_registered_declaration=False,
            knobs_uncovered=None,
        )
        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "toy",
                "instrumentation": "instrumented",
                "mode": "confirmatory",
                "has_owner_stated_tolerance": True,
                "control": False,
            },
            "tool": {"name": "aminx", "revision": "1234567890ab" + "0" * 28, "third_party": False},
            "references": decl["reference"],
            "cells": cells,
            "cell_counts": counts,
            "clauses": clauses,
            "gates": gates,
            "dual_display_result": None,
            "amendments": "not computed",
        }
        h2 = "bbbbbbbbbbbb" + "0" * 52
        t1 = render_t1(body, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(body, h1)

        assert t0 == (
            f"PROVISIONAL · PASSES WITHIN-TOLERANCE 4/4 · knobs not computed · retrospective · "
            f"aminx@1234567890ab vs sealed dump frustrampnn-1ubq@3a03cdc300bf (dump ded4dbb6f472) · "
            f"owner-stated tolerance · risk flags (2) · self-reported · std 1.0.0 · T1 {h1[:12]}"
        )
        assert t1 == (
            "PROVISIONAL (21 checks pending) · PASSES WITHIN-TOLERANCE 4/4 · retrospective · "
            "aminx@1234567890ab vs sealed dump frustrampnn-1ubq@3a03cdc300bf (dump ded4dbb6f472) · "
            "‖ · owner-stated tolerance · waived (3) · ‖ · "
            "layer model · tier toy · pairing fixture · knobs not computed · "
            "gates: 0 enforce, 0 advisory, 3 shadow, 23 not active · "
            f"self-reported · std 1.0.0 · T2 {h2[:12]}"
        )
        t1_groups = t1.split(" · ‖ · ")
        assert len(t1_groups) == 3
        assert "owner-stated tolerance" in t1_groups[1]
        assert "layer model" in t1_groups[2]
        assert validate_badge(t0, t1, body) == []

        # Example 20: tolerance loosened after first declaration (Rev 9: no knobs not computed inside dual-display)
        fail_cells = [{**c, "verdict": "fail"} for c in cells]
        dual_clauses, _, _ = compute_axes_and_clauses(
            declaration=decl,
            cells=fail_cells,
            active_g_codes=RING0_ACTIVE_G_CODES,
            baseline_sha="a" * 64,
            graded_sha="a" * 64,
            has_registered_declaration=False,
            knobs_uncovered=None,
        )
        amended_clauses, _, _ = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=RING0_ACTIVE_G_CODES,
            baseline_sha="a" * 64,
            graded_sha="b" * 64,
            has_registered_declaration=False,
            knobs_uncovered=None,
        )
        body["clauses"] = amended_clauses
        body["dual_display_result"] = {"basis": "first_declared", "clauses": dual_clauses}
        t1_20 = render_t1(body, h2)
        h1_20 = hashlib.sha256(t1_20.encode("utf-8")).hexdigest()
        t0_20 = render_t0(body, h1_20)
        assert (
            "PROVISIONAL · PASSES WITHIN-TOLERANCE 4/4 · knobs not computed · amended · "
            "as first declared: FAILS WITHIN-TOLERANCE 0/4, retrospective"
        ) in t0_20
        assert ("as first declared: FAILS WITHIN-TOLERANCE 0/4, retrospective") in t1_20
        assert validate_badge(t0_20, t1_20, body) == []

    def test_example_15_and_16_singular_knob_and_clause_axis_split(self) -> None:
        decl = tomllib.loads(render_declaration_scaffold("ex15-v1", impl_name="aminx"))
        cells_15 = [
            {
                "cell_id": f"{i:016x}",
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "not_run" if i == 0 else "pass",
                "overlays": [],
            }
            for i in range(4)
        ]
        all_active = set(ALL_G_CODES)
        cl15, g15, cnt15 = compute_axes_and_clauses(
            declaration=decl,
            cells=cells_15,
            active_g_codes=all_active,
            has_registered_declaration=True,
            knobs_uncovered=1,
        )
        body15 = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "toy",
                "instrumentation": "instrumented",
                "mode": "confirmatory",
                "has_owner_stated_tolerance": False,
                "control": False,
            },
            "tool": {"name": "aminx", "revision": "1234567890ab" + "0" * 28, "third_party": False},
            "references": decl["reference"],
            "cells": cells_15,
            "cell_counts": cnt15,
            "clauses": cl15,
            "gates": g15,
            "dual_display_result": None,
            "amendments": [],
        }
        t0_15 = render_t0(body15, "c" * 64)
        assert "PASSES WITHIN-TOLERANCE 3/4 · partial (1 not run, 1 knob uncovered)" in t0_15

        # Example 16: differing stale axes across two kinds
        cells_16 = [
            {
                "cell_id": "a" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "fail",
                "overlays": ["stale(code)"],
            },
            {
                "cell_id": "b" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "behavioural",
                "verdict": "pass",
                "overlays": [],
            },
        ]
        cl16, g16, cnt16 = compute_axes_and_clauses(
            declaration=decl,
            cells=cells_16,
            active_g_codes=all_active,
            has_registered_declaration=True,
            knobs_uncovered=0,
        )
        body16 = {**body15, "cells": cells_16, "cell_counts": cnt16, "clauses": cl16, "gates": g16}
        t0_16 = render_t0(body16, "d" * 64)
        assert "FAILS WITHIN-TOLERANCE 0/1, stale (1); PASSES BEHAVIOURAL 1/1" in t0_16


def _recompute_badge(rep: dict) -> dict:
    body = {k: v for k, v in rep.items() if k != "badge"}
    h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(body, h1)
    out = dict(body)
    out["badge"] = {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    return out


def _sha_file(path: Path) -> str:
    """The sha256 a run row carries when it is launched with this declaration file (G03, §3.17)."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _after_declare(fixed: datetime) -> datetime:
    """A run timestamp after this test's declaration that keeps *fixed*'s relative order (G03)."""
    return datetime.now(UTC) + timedelta(hours=1) + (fixed - datetime(2026, 11, 24, tzinfo=UTC))


def _build_graded_fixture(
    tmp_path: Path, *, run_evidence: bool = True
) -> tuple[Path, Path, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    decl_path = repo / "demo.parity.bth.toml"
    raw_toml = without_declared_frameworks(
        render_test_declaration("demo-report-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
    )
    decl_path.write_text(raw_toml, encoding="utf-8")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store_dir)
    if run_evidence:
        cid = _cell_id(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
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
        ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_dir,
            record_id="demo-report-v1",
            cell_id=cid,
            run_id="r1",
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            # A real stored code key: the CLI verify below runs in a subprocess, where the seed is absent.
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=keyed_both_sides(
                store_dir, "r1", ours_arrays=ours_arr, ref_arrays=ref_arr
            ),
            witnesses={
                "reference_checkout": {
                    "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                    "dirty": False,
                    "status": "ok",
                }
            },
            ref_env_blob_sha256=complete_reference_env_blob(
                store_dir
            ),  # G07: a live reference needs its env
        )
    graded = grade_parity_record(
        decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        as_of="2026-11-24T12:00:00Z",
        track_run=False,
    )
    return decl_path, graded.result_path, store_dir, cat_dir


class TestReportGenerationAndNegativeControls:
    def _build_graded_fixture(
        self, tmp_path: Path, *, run_evidence: bool = True
    ) -> tuple[Path, Path, Path, Path]:
        return _build_graded_fixture(tmp_path, run_evidence=run_evidence)

    def test_determinism_hash_links_and_not_computed_sections(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = self._build_graded_fixture(tmp_path)
        out1 = tmp_path / "r1.parity.report.json"
        out2 = tmp_path / "r2.parity.report.json"
        _, rep1 = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=out1,
        )
        _, rep2 = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=out2,
        )

        # Determinism
        assert out1.read_bytes() == out2.read_bytes()

        # Recompute h1 and h2 independently from written report file
        disk_report = json.loads(out1.read_text(encoding="utf-8"))
        badge = disk_report["badge"]
        body_without_badge = {k: v for k, v in disk_report.items() if k != "badge"}
        assert (
            hashlib.sha256(canonical_report_bytes(body_without_badge)).hexdigest()
            == badge["t2_sha256"]
        )
        assert hashlib.sha256(badge["t1"].encode("utf-8")).hexdigest() == badge["t1_sha256"]

        # Discrepancies, staleness, and G26 amendments are populated structurally (shadow); audit and provenance remain 'not computed'
        assert isinstance(disk_report["discrepancies"], dict)
        assert disk_report["discrepancies"]["entries"] == []
        assert disk_report["discrepancies"]["summary"]["declared_deviations"] == 0
        assert isinstance(disk_report["staleness"], dict)
        assert disk_report["staleness"]["freshness"] == "current"
        assert disk_report["staleness"]["stale_count"] == 0
        assert disk_report["amendments"] == []
        assert disk_report["audit"] == "not computed"
        assert disk_report["provenance"] == "not computed"
        assert next(g["stage"] for g in disk_report["gates"] if g["code"] == "G21") == "advisory"
        assert next(g["stage"] for g in disk_report["gates"] if g["code"] == "G26") == "advisory"

        # T3 bundle manifest written with absent markers for un-stored inputs
        store = ParityStore(store_dir)
        t3_file = store.root / "bundles" / "demo-report-v1.parity.bundle.json"
        t3_data = json.loads(t3_file.read_text(encoding="utf-8"))
        assert hashlib.sha256(t3_file.read_bytes()).hexdigest() == disk_report["bundle_sha256"]
        assert all(item["status"] == "absent" for item in t3_data["inputs"])

        # MD and HTML renderers work cleanly from JSON only and pass lints
        md = render_report_markdown(disk_report)
        html_doc = render_report_html(disk_report)
        assert "not computed" in md
        assert "<table>" in html_doc

        # NC: hash-cycle test — changing badge must not alter h2
        mutated = json.loads(out1.read_text(encoding="utf-8"))
        mutated["badge"] = {
            "t0": "changed",
            "t1": "changed",
            "t1_sha256": "0" * 64,
            "t2_sha256": "0" * 64,
        }
        body_after = {k: v for k, v in mutated.items() if k != "badge"}
        assert hashlib.sha256(canonical_report_bytes(body_after)).hexdigest() == badge["t2_sha256"]

    def test_nc_bare_parity_and_unprefixed_passes_lints(self) -> None:
        # Bare 'parity' without kind word/'record'/'report' fails lint
        issues_bare = lint_rendered_text(
            "Our model achieves parity with upstream.", checks_pending=False
        )
        assert issues_bare
        assert lint_rendered_text("Our parity report shows 4/4.", checks_pending=False) == []
        # A quoted command is no claim; the same word in prose beside it still is
        assert lint_rendered_text("Run `bth parity regrade`.", checks_pending=False) == []
        assert lint_rendered_text("Run `bth parity regrade` for parity.", checks_pending=False)

        # PASSES without PROVISIONAL while checks_pending=True fails lint
        issues_prov = lint_rendered_text("PASSES WITHIN-TOLERANCE 4/4", checks_pending=True)
        assert issues_prov
        assert (
            lint_rendered_text("PROVISIONAL · PASSES WITHIN-TOLERANCE 4/4", checks_pending=True)
            == []
        )

    def test_nc_badge_validation_rejects_omitted_axis(self) -> None:
        decl = tomllib.loads(render_declaration_scaffold("bad-t0-v1", impl_name="aminx"))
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
            knobs_uncovered=None,
        )
        body = {
            "tool": {"name": "aminx", "revision": "1234567890ab"},
            "references": decl["reference"],
            "clauses": clauses,
            "gates": gates,
            "cell_counts": counts,
            "dual_display_result": None,
        }
        bad_t0 = "PROVISIONAL · PASSES WITHIN-TOLERANCE 1/1 · aminx@1234567890ab vs upstream x@123 · std 1.0.0 · T1 abc"
        t1 = render_t1(body, "b" * 64)
        errs = validate_badge(bad_t0, t1, body)
        assert any("knobs not computed" in e or "retrospective" in e for e in errs)

    def test_nc_not_run_and_not_covered_render_partial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decl_path, res_path, store_dir, cat_dir = self._build_graded_fixture(
            tmp_path, run_evidence=False
        )
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        _, rep = build_parity_report(res_path, decl_path=decl_path, parity_store=store_dir)
        t0 = rep["badge"]["t0"]
        assert "NO RESULT WITHIN-TOLERANCE 0/1" in t0
        assert "partial (1 not run)" in t0
        assert "PASSES" not in t0

        # Editing result.json to forge verdict="not_covered" MUST be refused by build_parity_report
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        res_obj["cells"][0]["verdict"] = "not_covered"
        cl, g, cnt = compute_axes_and_clauses(
            declaration=decl,
            cells=res_obj["cells"],
            active_g_codes=RING0_ACTIVE_G_CODES,
            baseline_sha=res_obj["record_sha256"],
            graded_sha=res_obj["record_sha256"],
            has_registered_declaration=False,
        )
        res_obj["clauses"] = cl
        res_obj["gates"] = g
        # Keep the revision 11 count from the original result: the forgery is a verdict, not a missing field.
        res_obj["cell_counts"] = {**cnt, "dirty_runs": res_obj["cell_counts"]["dirty_runs"]}
        nc_res_path = tmp_path / "nc.parity.result.json"
        nc_res_path.write_text(
            json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        with pytest.raises(ParityVerifyError):
            build_parity_report(nc_res_path, decl_path=decl_path, parity_store=store_dir)

        # In-memory report with not_covered and consistent badge renders partial (1 not covered) cleanly
        rep_nc = json.loads(json.dumps(rep))
        rep_nc["cells"][0]["verdict"] = "not_covered"
        rep_nc["not_covered_cells"] = list(rep_nc["cells"])
        rep_nc["clauses"] = cl
        rep_nc["gates"] = g
        rep_nc["cell_counts"] = cnt
        body_nc = {k: v for k, v in rep_nc.items() if k != "badge"}
        h2 = hashlib.sha256(canonical_report_bytes(body_nc)).hexdigest()
        t1_nc = render_t1(body_nc, h2)
        h1 = hashlib.sha256(t1_nc.encode("utf-8")).hexdigest()
        t0_nc = render_t0(body_nc, h1)
        rep_nc["badge"] = {"t0": t0_nc, "t1": t1_nc, "t1_sha256": h1, "t2_sha256": h2}
        assert "partial (1 not covered" in rep_nc["badge"]["t0"]
        assert "partial (1 not covered" in rep_nc["badge"]["t1"]
        md = render_report_markdown(rep_nc)
        html_doc = render_report_html(rep_nc)
        assert "not_covered" in md
        assert "not_covered" in html_doc

    def test_full_ex20_grade_to_report_build_and_t3_fidelity(self, tmp_path: Path) -> None:
        decl_path, _res_path, store_dir, cat_dir = self._build_graded_fixture(
            tmp_path, run_evidence=False
        )
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        # First declaration has strict atol=1e-6; evidence fails strict, passes after loosening
        strict_toml = (
            decl_path.read_text(encoding="utf-8")
            .replace("atol = 1e-4", "atol = 1e-6")
            .replace("rtol = 1e-4", "rtol = 0.0")
        )
        decl_path.write_text(strict_toml, encoding="utf-8")
        res_dir = tmp_path / "ex20"
        res_dir.mkdir()
        (res_dir / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        d20 = res_dir / "ex20.parity.bth.toml"
        d20.write_text(strict_toml.replace("demo-report-v1", "aminx-parity-v1"), encoding="utf-8")
        first_decl_res = declare_parity_record(
            d20, parity_store=store_dir, repo_root=decl_path.parent
        )
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(d20),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-ex20",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        ours_ex20 = {"scores": np.array([1.001], dtype=np.float32)}
        ref_ex20 = {"scores": np.array([1.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_dir,
            record_id="aminx-parity-v1",
            cell_id=cid,
            run_id="r-ex20",
            ours_arrays=ours_ex20,
            reference_arrays=ref_ex20,
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides(ours_ex20, ref_ex20),
        )
        d20.write_text(
            d20.read_text(encoding="utf-8").replace("atol = 1e-6", "atol = 1e-2"), encoding="utf-8"
        )
        graded = grade_parity_record(
            d20,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        _, rep = build_parity_report(
            graded.result_path, decl_path=d20, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert "as registered: FAILS WITHIN-TOLERANCE 0/1" in rep["badge"]["t0"]
        assert "as registered: FAILS WITHIN-TOLERANCE 0/1" in rep["badge"]["t1"]

        # Hyphenated aminx-parity-v1 must NOT false-trigger bare-parity lint in MD/HTML
        md = render_report_markdown(rep)
        assert "aminx-parity-v1" in md
        html_doc = render_report_html(rep)
        assert "Prior records on pair:" in html_doc
        assert validate_report_structure(rep) == []

        # JSON schema validation of actual report + T3 manifest fidelity
        rep_schema = load_schema("parity_report.v1.json")
        jsonschema.validate(instance=rep, schema=rep_schema)

        t3_data = json.loads(
            (
                ParityStore(store_dir).root / "bundles" / "aminx-parity-v1.parity.bundle.json"
            ).read_text(encoding="utf-8")
        )
        decl_shas = {d["sha256"] for d in t3_data["declarations"]}
        assert first_decl_res.declaration_sha256 in decl_shas
        # Distinct ours and reference entries even when input sha is shared
        assert {(i["sha256"], i["side"]) for i in t3_data["inputs"]} == {
            ("a" * 64, "ours"),
            ("a" * 64, "reference"),
        }
        assert {(a["side"], a["name"]) for a in t3_data["arrays"]} == {
            ("ours", "scores"),
            ("reference", "scores"),
        }

    def test_report_lint_error_from_renderers_and_non_provisional_bypass_blocked(
        self, tmp_path: Path
    ) -> None:
        decl_path, res_path, store_dir, cat_dir = self._build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )

        # NON-PROVISIONAL must NOT satisfy PROVISIONAL check
        assert lint_rendered_text(
            "NON-PROVISIONAL · PASSES WITHIN-TOLERANCE 1/1", checks_pending=True
        )
        assert lint_rendered_text("Our parity records show 4/4.", checks_pending=False) == []

        # Author-authored discrepancy prose may contain bare "parity"; generated badges still lint.
        prose_rep = _recompute_badge(
            json.loads(json.dumps(rep)) | {"discrepancies": "achieves parity on toy"}
        )
        md_prose = render_report_markdown(prose_rep)
        html_prose = render_report_html(prose_rep)
        assert "achieves parity on toy" in md_prose
        assert "achieves parity on toy" in html_prose

        # build_parity_report raises ReportLintError when bare 'parity' enters rendered badge via tool name
        bad_decl = decl_path.read_text(encoding="utf-8").replace(
            'name = "aminx"', 'name = "tool achieves parity"'
        )
        bad_dpath = decl_path.parent / "bad_lint.parity.bth.toml"
        bad_dpath.write_text(bad_decl, encoding="utf-8")
        g_bad = grade_parity_record(
            bad_dpath,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        with pytest.raises(ReportLintError):
            build_parity_report(
                g_bad.result_path, decl_path=bad_dpath, parity_store=store_dir, catalog_dir=cat_dir
            )

    def test_validate_badge_failures_exploratory_and_nonhex_rev(self) -> None:
        decl = tomllib.loads(render_declaration_scaffold("badge-checks-v1", impl_name="aminx!"))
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
            graded_sha="b" * 64,
        )
        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "toy",
                "instrumentation": "instrumented",
                "mode": "exploratory",
                "has_owner_stated_tolerance": True,
                "control": False,
            },
            "tool": {"name": "aminx!", "revision": "failed:not_a_repo", "third_party": False},
            "references": decl["reference"],
            "cells": cells,
            "cell_counts": counts,
            "clauses": clauses,
            "gates": gates,
            "dual_display_result": None,
        }
        t1 = render_t1(body, "b" * 64)
        t0 = render_t0(body, "c" * 64)
        assert t0.startswith("EXPLORATORY · ") and t1.startswith("EXPLORATORY · ")
        errs = validate_badge(t0, t1, body)
        assert any("dual_display_result is missing" in e for e in errs)
        assert not any("<IMPL>@<rev>" in e for e in errs)

        # Non-exploratory badge when mode=exploratory fails validate_badge
        body["dual_display_result"] = {"basis": "first_declared", "clauses": clauses}
        t1_ok = render_t1(body, "b" * 64)
        t0_ok = render_t0(body, "c" * 64)
        assert validate_badge(t0_ok, t1_ok, body) == []
        assert any(
            "EXPLORATORY" in e
            for e in validate_badge(t0_ok.replace("EXPLORATORY · ", ""), t1_ok, body)
        )
        assert any(
            "owner-stated tolerance" in e
            for e in validate_badge(t0_ok, t1_ok.replace("owner-stated tolerance · ", ""), body)
        )

    def test_html_xss_md_pipe_escaping_and_mismatched_decl_rejected(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = self._build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )

        # Mismatched declaration rejected by build_parity_report
        other_decl = decl_path.parent / "other.parity.bth.toml"
        other_decl.write_text(
            decl_path.read_text(encoding="utf-8").replace("demo-report-v1", "other-report-v1"),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="record_id"):
            build_parity_report(
                res_path, decl_path=other_decl, parity_store=store_dir, catalog_dir=cat_dir
            )

        # HTML escapes <script> and MD escapes | in table cells
        xss_rep = json.loads(json.dumps(rep))
        xss_rep["cells"][0]["component_id"] = "<script>alert(1)</script>|pipe"
        xss_rep = _recompute_badge(xss_rep)
        html_doc = render_report_html(xss_rep)
        assert "<script>" not in html_doc
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc
        md = render_report_markdown(xss_rep)
        assert "\\|pipe" in md

    def test_cli_build_and_render(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        decl_path, res_path, store_dir, cat_dir = self._build_graded_fixture(tmp_path)
        monkeypatch.setenv("BTH_PARITY_STORE", str(store_dir))
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        rep_out = tmp_path / "cli_report.json"
        md_out = tmp_path / "cli_report.md"
        html_out = tmp_path / "cli_report.html"
        app(
            [
                "parity",
                "report",
                "build",
                str(res_path),
                "--decl-path",
                str(decl_path),
                "--parity-store",
                str(store_dir),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(rep_out),
            ],
            exit_on_error=False,
        )
        app(
            ["parity", "report", "render", str(rep_out), "--format", "md", "--out", str(md_out)],
            exit_on_error=False,
        )
        assert rep_out.is_file()
        assert md_out.is_file()

        # Subprocess HTML render + CLI error paths exit 1 cleanly
        proc_html = _run_bth_cli(
            "parity",
            "report",
            "render",
            str(rep_out),
            "--format",
            "html",
            "--out",
            str(html_out),
            cwd=tmp_path,
        )
        assert proc_html.returncode == 0 and "<table>" in html_out.read_text(encoding="utf-8")

        assert (
            _run_bth_cli(
                "parity", "report", "render", str(rep_out), "--format", "xml", cwd=tmp_path
            ).returncode
            == 1
        )
        assert (
            _run_bth_cli(
                "parity", "report", "render", str(tmp_path / "missing.json"), cwd=tmp_path
            ).returncode
            == 1
        )
        bad_json = tmp_path / "bad.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        assert (
            _run_bth_cli("parity", "report", "render", str(bad_json), cwd=tmp_path).returncode == 1
        )
        assert (
            _run_bth_cli(
                "parity",
                "report",
                "build",
                str(bad_json),
                "--decl-path",
                str(decl_path),
                cwd=tmp_path,
            ).returncode
            == 1
        )


class TestReportCoreAndDisclosureTiers:
    def test_b2_edit_result_then_build_report_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(
            tmp_path, run_evidence=False
        )
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        # Hand-edit axes.result.value to PASSES and cells[0]["verdict"] to pass
        res_obj["clauses"][0]["axes"]["result"]["value"] = "PASSES"
        res_obj["cells"][0]["verdict"] = "pass"
        res_path.write_text(json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityVerifyError):
            build_parity_report(res_path, decl_path=decl_path, parity_store=store_dir)

    def test_s7_report_verify_tier_chain_cli_and_render_tamper(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        rep_path = decl_path.parent / "demo.parity.report.json"
        _, rep = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=rep_path,
        )
        # S4: parity_store recorded in report_body and T3 bundle
        from bathos.parity.pathdisplay import display_path

        assert rep["parity_store"] == {
            "path": display_path(str(store_dir.resolve())),
            "layer": "cli_arg",
        }
        store = ParityStore(store_dir)
        t3_obj = json.loads(store.get_bytes(rep["bundle_sha256"]).decode("utf-8"))
        assert t3_obj["parity_store"] == rep["parity_store"]

        # API verify succeeds (with companion discovery and explicit args)
        info = verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert (
            info["verified"] is True
            and info["result_verified"] is True
            and info["present_members"] >= 1
        )

        # CLI `bth parity report verify` succeeds + --json
        proc_v = _run_bth_cli(
            "parity",
            "report",
            "verify",
            str(rep_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            "--json",
            cwd=tmp_path,
        )
        assert proc_v.returncode == 0
        assert json.loads(proc_v.stdout)["verified"] is True

        # Tamper T0 -> TIER_LINK_BROKEN:T0 (and render_report_markdown/html refuse)
        t0_bad = json.loads(rep_path.read_text(encoding="utf-8"))
        t0_bad["badge"]["t0"] = "FORGED"
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T0"):
            render_report_markdown(t0_bad)
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T0"):
            render_report_html(t0_bad)
        t0_bad_p = tmp_path / "t0_bad.json"
        t0_bad_p.write_text(json.dumps(t0_bad), encoding="utf-8")
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T0"):
            verify_parity_report(t0_bad_p, parity_store=store_dir, catalog_dir=cat_dir)

        # Tamper T1 -> TIER_LINK_BROKEN:T1
        t1_bad = json.loads(rep_path.read_text(encoding="utf-8"))
        t1_bad["badge"]["t1"] = "FORGED"
        t1_bad_p = tmp_path / "t1_bad.json"
        t1_bad_p.write_text(json.dumps(t1_bad), encoding="utf-8")
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T1"):
            verify_parity_report(t1_bad_p, parity_store=store_dir, catalog_dir=cat_dir)

        # Tamper T2 body -> TIER_LINK_BROKEN:T2
        t2_bad = json.loads(rep_path.read_text(encoding="utf-8"))
        t2_bad["prior_records_on_pair"] = 99
        t2_bad_p = tmp_path / "t2_bad.json"
        t2_bad_p.write_text(json.dumps(t2_bad), encoding="utf-8")
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T2"):
            verify_parity_report(t2_bad_p, parity_store=store_dir, catalog_dir=cat_dir)

        # Tamper T3 bundle -> TIER_LINK_BROKEN:T3 and CLI exits 1
        store.blob_path(rep["bundle_sha256"]).unlink()
        with pytest.raises(ParityReportVerifyError, match="TIER_LINK_BROKEN:T3"):
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert (
            _run_bth_cli(
                "parity",
                "report",
                "verify",
                str(rep_path),
                "--parity-store",
                str(store_dir),
                "--catalog-dir",
                str(cat_dir),
                cwd=tmp_path,
            ).returncode
            == 1
        )

    def test_s7_rev9_badge_multiclause_smoke_and_within_tolerance_lint(self) -> None:
        # Rev 9 L2260: `parity within-tolerance` and `parity within tolerance` allowed; bare `parity` rejected
        assert (
            lint_rendered_text(
                "Achieved parity within-tolerance and parity within tolerance.",
                checks_pending=False,
            )
            == []
        )
        assert lint_rendered_text("Achieved parity on smoke.", checks_pending=False)
        assert lint_rendered_text("Achieved within-tolerance parity.", checks_pending=False)

        # Multi-clause badge differing in not_run with knobs_uncovered=2 and tier="smoke"
        decl = tomllib.loads(render_declaration_scaffold("rev9-mc-v1", impl_name="aminx"))
        decl["parity"]["badge_min_tier"] = "smoke"
        cells = [
            {
                "cell_id": "a" * 16,
                "data_tier": "smoke",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "not_run",
                "overlays": [],
            },
            {
                "cell_id": "b" * 16,
                "data_tier": "smoke",
                "pairing": "fixture",
                "declared_kind": "behavioural",
                "verdict": "pass",
                "overlays": [],
            },
        ]
        clauses, gates, counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=set(ALL_G_CODES),
            has_registered_declaration=True,
            knobs_uncovered=2,
            knobs_non_excluded=5,
            knobs_covered=3,
        )
        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "smoke",
                "instrumentation": "instrumented",
                "mode": "confirmatory",
                "has_owner_stated_tolerance": False,
                "control": False,
            },
            "tool": {"name": "aminx", "revision": "1234567890ab" + "0" * 28, "third_party": False},
            "references": decl["reference"],
            "cells": cells,
            "cell_counts": counts,
            "clauses": clauses,
            "gates": gates,
            "dual_display_result": None,
            "evidence_level": "self_reported",
        }
        t1 = render_t1(body, "a" * 64)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(body, h1)
        assert (
            "NO RESULT WITHIN-TOLERANCE 0/1, partial (1 not run); PASSES BEHAVIOURAL 1/1 · partial (2 knobs uncovered)"
            in t0
        )
        assert "tier smoke" in t1
        assert "knobs 3/5" in t1
        assert validate_badge(t0, t1, body) == []

    def test_item1_report_verify_refuses_unreplayed_or_forged_result_with_default_names(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        decl_path = repo / "frustra_demo.parity.bth.toml"
        raw_toml = render_test_declaration("aminx-demo-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-fail",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        _oa_788 = np.array([2.0], dtype=np.float32)
        _ra_789 = np.array([1.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="aminx-demo-v1",
            cell_id=cid,
            run_id="r-fail",
            ours_arrays={"scores": _oa_788},
            reference_arrays={"scores": _ra_789},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _oa_788}, {"scores": _ra_789}),
        )
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert graded.result_path.name == "frustra_demo.parity.result.json"
        assert graded.result["clauses"][0]["axes"]["result"]["value"] == "FAILS"

        rep_path, _rep = build_parity_report(
            graded.result_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
        )
        assert rep_path.name == "aminx-demo-v1.parity.report.json"

        # (a) Missing result file -> ParityReportVerifyError and CLI exit 1 (never VERIFIED)
        orig_res_bytes = graded.result_path.read_bytes()
        graded.result_path.unlink()
        with pytest.raises(ParityReportVerifyError):
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        proc_missing = _run_bth_cli(
            "parity",
            "report",
            "verify",
            str(rep_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            cwd=repo,
        )
        assert proc_missing.returncode == 1
        assert "VERIFIED" not in proc_missing.stdout

        # (b) Forged result + recomputed report_body/T2/T1/T0 -> verify_parity_report refuses without --result-path
        forged_res = json.loads(orig_res_bytes.decode("utf-8"))
        forged_res["clauses"][0]["axes"]["result"]["value"] = "PASSES"
        forged_res_bytes = (json.dumps(forged_res, indent=2, sort_keys=True) + "\n").encode("utf-8")
        graded.result_path.write_bytes(forged_res_bytes)

        forged_rep = json.loads(rep_path.read_text(encoding="utf-8"))
        forged_rep["result_sha256"] = hashlib.sha256(forged_res_bytes).hexdigest()
        forged_rep["clauses"] = forged_res["clauses"]
        forged_rep = _recompute_badge(forged_rep)
        rep_path.write_bytes(canonical_report_bytes(forged_rep))

        with pytest.raises((ParityVerifyError, ParityReportVerifyError)):
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        proc_forged = _run_bth_cli(
            "parity",
            "report",
            "verify",
            str(rep_path),
            "--parity-store",
            str(store_dir),
            "--catalog-dir",
            str(cat_dir),
            cwd=repo,
        )
        assert proc_forged.returncode == 1
        assert "VERIFIED" not in proc_forged.stdout

    def test_item5_non_sealed_reference_disclosed_on_badge_and_evidence_level_derived(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.npy_stdlib import encode_npz
        from bathos.parity.sealed_dump import ingest_sealed_dump

        # 1. upstream_live with reference_arrays in manifest -> reference_source=="evidence_bundle", reference_self_reported==True
        (tmp_path / "live").mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(
            tmp_path / "live", run_evidence=True
        )
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        assert res_obj["cells"][0]["reference_source"] == "evidence_bundle"
        assert res_obj["cells"][0]["evidence_level"] == "self_reported"
        _, rep_live = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert rep_live["parity_metadata"]["reference_self_reported"] is True
        assert "reference self-reported" in rep_live["badge"]["t0"]
        assert "reference self-reported" in rep_live["badge"]["t1"]
        live_body = {k: v for k, v in rep_live.items() if k != "badge"}
        assert validate_badge(rep_live["badge"]["t0"], rep_live["badge"]["t1"], live_body) == []

        # 2. sealed_dump -> reference_source=="sealed_dump", reference_self_reported==False, NOT in T0 or T1
        s_root = tmp_path / "sealed"
        s_repo = s_root / "repo"
        s_repo.mkdir(parents=True)
        _init_git_repo(s_repo)
        (s_repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        s_store_dir = s_root / "store"
        s_cat_dir = s_root / "catalog"
        init_catalog(s_cat_dir)
        s_store = ParityStore(s_store_dir)
        dump_bytes = encode_npz({"scores": np.array([1.0, 2.0], dtype=np.float32)})
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_p = s_root / "dump.npz"
        dump_p.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_p, expected_sha256=dump_sha, store=s_store, stem="dump")

        s_decl_path = s_repo / "sealed.parity.bth.toml"
        s_toml = materialize_test_declaration(
            render_declaration_scaffold("sealed-badge-v1", impl_name="aminx").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        s_decl_path.write_text(s_toml, encoding="utf-8")
        s_decl = tomllib.loads(s_toml)
        declare_parity_record(s_decl_path, parity_store=s_store_dir)
        s_cid = _cell_id(s_decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(s_decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-sealed",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            s_cat_dir,
        )
        s_ours = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=s_store,
            record_id="sealed-badge-v1",
            cell_id=s_cid,
            run_id="r-sealed",
            ours_arrays=s_ours,
            reference_dump_sha256=dump_sha,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(s_ours, s_ours),
        )
        g_sealed = grade_parity_record(
            s_decl_path,
            parity_store=s_store_dir,
            catalog_dir=s_cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert g_sealed.result["cells"][0]["reference_source"] == "sealed_dump"
        assert g_sealed.result["cells"][0]["evidence_level"] == "self_reported"
        _, rep_sealed = build_parity_report(
            g_sealed.result_path,
            decl_path=s_decl_path,
            parity_store=s_store_dir,
            catalog_dir=s_cat_dir,
        )
        assert rep_sealed["parity_metadata"]["reference_self_reported"] is False
        assert "reference self-reported" not in rep_sealed["badge"]["t0"]
        assert "reference self-reported" not in rep_sealed["badge"]["t1"]

        # 3. Derived evidence_level: "none" when not_run; "reexecuted" when reexecuted hook propagates
        (tmp_path / "nr").mkdir()
        nr_decl_path, nr_res_path, nr_store, nr_cat = _build_graded_fixture(
            tmp_path / "nr", run_evidence=False
        )
        nr_res = json.loads(nr_res_path.read_text(encoding="utf-8"))
        assert nr_res["cells"][0]["evidence_level"] == "none"

        def _reexec_hook(_cell: dict, _decl: dict) -> list[str]:
            return ["reexecuted"]

        g_re = grade_parity_record(
            s_decl_path,
            parity_store=s_store_dir,
            catalog_dir=s_cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
            overlay_hooks=(_reexec_hook,),
        )
        assert g_re.result["cells"][0]["evidence_level"] == "reexecuted"
        _, rep_re = build_parity_report(
            g_re.result_path,
            decl_path=s_decl_path,
            parity_store=s_store_dir,
            catalog_dir=s_cat_dir,
            overlay_hooks=(_reexec_hook,),
        )
        assert rep_re["evidence_level"] == "reexecuted"
        assert "reexecuted" in rep_re["badge"]["t0"].split(" · ")
        assert "reexecuted" in rep_re["badge"]["t1"].split(" · ")

    def test_a3_weights_attested_only_t1_qualifier(self, tmp_path: Path) -> None:
        (tmp_path / "attested").mkdir()
        decl_path, _res_path, store_dir, cat_dir = _build_graded_fixture(
            tmp_path / "attested", run_evidence=False
        )
        wfile = decl_path.parent / "data" / "weights" / "example.eqx.zst"
        wfile.parent.mkdir(parents=True)
        wbytes = b"attested-weights-bytes"
        wfile.write_bytes(wbytes)
        wsha = hashlib.sha256(wbytes).hexdigest()

        decl_text = decl_path.read_text(encoding="utf-8") + (
            "\n[implementation.weights]\n"
            'artifact_path = "data/weights/example.eqx.zst"\n'
            f'artifact_sha256 = "{wsha}"\n'
            'source_checkpoint_status = "attested_only_source_deleted"\n'
        )
        decl_path.write_text(decl_text, encoding="utf-8")
        declare_parity_record(decl_path, parity_store=store_dir)
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        _, rep = build_parity_report(
            graded.result_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
        )
        assert rep["parity_metadata"]["weights_attested_only"] is True
        assert rep["parity_metadata"]["weights_status"] == "attested_only_source_deleted"
        t0_segs = rep["badge"]["t0"].split(" · ")
        t1_segs = rep["badge"]["t1"].split(" · ")
        assert "weights attested-only" in t1_segs
        assert "weights attested-only" not in t0_segs

        report_body = {k: v for k, v in rep.items() if k != "badge"}
        t1_missing = " · ".join(s for s in t1_segs if s != "weights attested-only")
        errs = validate_badge(rep["badge"]["t0"], t1_missing, report_body)
        assert any("weights attested-only" in e for e in errs)
        errs_t0 = validate_badge(
            rep["badge"]["t0"] + " · weights attested-only", rep["badge"]["t1"], report_body
        )
        assert any("T0 must not contain 'weights attested-only'" in e for e in errs_t0)

        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        # Assert "Weights provenance" line specifically in T2 body isolated from T1 badge line
        md_body_lines = [
            ln
            for ln in md.splitlines()
            if not ln.startswith("- **T0 Badge:**") and not ln.startswith("- **T1 Badge:**")
        ]
        assert any("Weights provenance" in ln and "attested-only" in ln for ln in md_body_lines)
        assert "<strong>Weights provenance:</strong> attested-only" in html_doc

        # Negative control: rederived status omits 'weights attested-only' qualifier but emits clean T2 Weights provenance
        (tmp_path / "local").mkdir()
        decl_local, _res_local, store_local, cat_local = _build_graded_fixture(
            tmp_path / "local", run_evidence=False
        )
        wfile_local = decl_local.parent / "data" / "weights" / "example.eqx.zst"
        wfile_local.parent.mkdir(parents=True)
        wfile_local.write_bytes(wbytes)
        decl_local_text = decl_local.read_text(encoding="utf-8") + (
            "\n[implementation.weights]\n"
            'artifact_path = "data/weights/example.eqx.zst"\n'
            f'artifact_sha256 = "{wsha}"\n'
            'source_checkpoint_status = "rederived"\n'
        )
        decl_local.write_text(decl_local_text, encoding="utf-8")
        declare_parity_record(decl_local, parity_store=store_local)
        g_local = grade_parity_record(
            decl_local,
            parity_store=store_local,
            catalog_dir=cat_local,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        _, rep_local = build_parity_report(
            g_local.result_path,
            decl_path=decl_local,
            parity_store=store_local,
            catalog_dir=cat_local,
        )
        assert rep_local["parity_metadata"]["weights_attested_only"] is False
        assert rep_local["parity_metadata"]["weights_status"] == "rederived"
        assert "weights attested-only" not in rep_local["badge"]["t1"].split(" · ")
        assert "weights attested-only" not in rep_local["badge"]["t0"].split(" · ")
        md_local = render_report_markdown(rep_local)
        md_local_body_lines = [
            ln
            for ln in md_local.splitlines()
            if not ln.startswith("- **T0 Badge:**") and not ln.startswith("- **T1 Badge:**")
        ]
        assert any(
            "Weights provenance" in ln and "rederived" in ln and "attested-only" not in ln
            for ln in md_local_body_lines
        )
        html_local = render_report_html(rep_local)
        assert "<strong>Weights provenance:</strong> rederived" in html_local

    def test_item_c_evidence_level_propagation_and_none_badge(self, tmp_path: Path) -> None:
        # 1. Manifest carrying evidence_level="reexecuted" propagates without overlay hooks
        (tmp_path / "reexec").mkdir()
        decl_path, _res_path, store_dir, cat_dir = _build_graded_fixture(
            tmp_path / "reexec", run_evidence=False
        )
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-reexec-manifest",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        ours_re = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_re = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_dir,
            record_id="demo-report-v1",
            cell_id=cid,
            run_id="r-reexec-manifest",
            ours_arrays=ours_re,
            reference_arrays=ref_re,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(ours_re, ref_re),
            evidence_level="reexecuted",
        )
        g_re = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert g_re.result["cells"][0]["evidence_level"] == "reexecuted"
        _, rep_re = build_parity_report(
            g_re.result_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert rep_re["evidence_level"] == "reexecuted"
        assert "reexecuted" in rep_re["badge"]["t0"].split(" · ")
        assert "reexecuted" in rep_re["badge"]["t1"].split(" · ")

        # 2. All-not_run record (evidence_level == "none") prints 'no evidence', never 'self-reported'
        (tmp_path / "none").mkdir()
        d_none, r_none, st_none, cat_none = _build_graded_fixture(
            tmp_path / "none", run_evidence=False
        )
        _, rep_none = build_parity_report(
            r_none, decl_path=d_none, parity_store=st_none, catalog_dir=cat_none
        )
        assert rep_none["evidence_level"] == "none"
        t0_none = rep_none["badge"]["t0"].split(" · ")
        t1_none = rep_none["badge"]["t1"].split(" · ")
        assert "no evidence" in t0_none
        assert "no evidence" in t1_none
        assert "self-reported" not in t0_none
        assert "self-reported" not in t1_none
        body_none = {k: v for k, v in rep_none.items() if k != "badge"}
        bad_t0 = " · ".join("self-reported" if s == "no evidence" else s for s in t0_none)
        errs = validate_badge(bad_t0, rep_none["badge"]["t1"], body_none)
        assert any("no evidence" in e for e in errs)

    def test_item_d_report_requires_grader_version(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        monkeypatch.setattr("bathos.parity.report.grade_parity_record", lambda *_a, **_k: None)
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        for bad_ver in (None, "", "   "):
            mut = dict(res_obj)
            if bad_ver is None:
                mut.pop("grader_version", None)
            else:
                mut["grader_version"] = bad_ver
            mut_path = tmp_path / "no_ver.parity.result.json"
            mut_path.write_text(json.dumps(mut, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            with pytest.raises(ParityReportVerifyError, match="grader_version"):
                build_parity_report(
                    mut_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
                )

    def test_item_e_superseded_runs_t1_qualifier(self, tmp_path: Path) -> None:
        from datetime import UTC, datetime

        from bathos.compact import compact
        from bathos.supersession import add_supersession_edge

        decl_path, _res_path, store_dir, cat_dir = _build_graded_fixture(
            tmp_path, run_evidence=False
        )
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-fail-e",
                timestamp=_after_declare(datetime(2026, 11, 25, 9, 0, tzinfo=UTC)),
                exit_code=1,
                status="failed",
                outcome="fail",
            ),
            cat_dir,
        )
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-pass-e",
                timestamp=_after_declare(datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        ours_e = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_e = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store_dir,
            record_id="demo-report-v1",
            cell_id=cid,
            run_id="r-fail-e",
            ours_arrays=ours_e,
            reference_arrays=ref_e,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(ours_e, ref_e),
        )
        write_cell_evidence(
            store=store_dir,
            record_id="demo-report-v1",
            cell_id=cid,
            run_id="r-pass-e",
            ours_arrays=ours_e,
            reference_arrays=ref_e,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(ours_e, ref_e),
        )
        compact(cat_dir)
        add_supersession_edge(
            "run",
            "r-fail-e",
            "run",
            "r-pass-e",
            "retried after transient failure",
            catalog_dir=cat_dir,
        )
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        _, rep = build_parity_report(
            graded.result_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert rep["parity_metadata"]["superseded_runs_count"] == 1
        t0_segs = rep["badge"]["t0"].split(" · ")
        t1_segs = rep["badge"]["t1"].split(" · ")
        assert "superseded runs (1)" in t1_segs
        assert not any(s.startswith("superseded runs (") for s in t0_segs)
        body = {k: v for k, v in rep.items() if k != "badge"}
        t1_missing = " · ".join(s for s in t1_segs if s != "superseded runs (1)")
        assert any(
            "superseded runs (1)" in e for e in validate_badge(rep["badge"]["t0"], t1_missing, body)
        )

    def test_finding2_verify_report_refuses_tampered_parity_metadata_with_recomputed_tier_hashes(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import verify_report_tier_chain_in_memory

        decl_path, _res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        wfile = decl_path.parent / "data" / "weights" / "example.eqx.zst"
        wfile.parent.mkdir(parents=True)
        wbytes = b"weights-bytes-for-verify-tamper"
        wfile.write_bytes(wbytes)
        wsha = hashlib.sha256(wbytes).hexdigest()

        decl_path.write_text(
            decl_path.read_text(encoding="utf-8")
            + (
                "\n[implementation.weights]\n"
                'artifact_path = "data/weights/example.eqx.zst"\n'
                f'artifact_sha256 = "{wsha}"\n'
                'source_checkpoint_status = "attested_only"\n'
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_path, parity_store=store_dir)
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        rep_path, _rep = build_parity_report(
            graded.result_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
        )
        # Positive check
        assert (
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"]
            is True
        )

        # Mutate parity_metadata + evidence_level and recompute T0/T1/T2 hashes so in-memory chain passes
        tampered = json.loads(rep_path.read_text(encoding="utf-8"))
        tampered["parity_metadata"]["weights_attested_only"] = False
        tampered["parity_metadata"]["weights_status"] = "rederived"
        tampered["evidence_level"] = "reexecuted"
        tampered = _recompute_badge(tampered)
        # Confirm in-memory tier chain check passes on the forged report
        verify_report_tier_chain_in_memory(tampered)

        rep_path.write_bytes(canonical_report_bytes(tampered))
        with pytest.raises(ParityReportVerifyError, match="mismatch"):
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)

    def test_finding3_weights_attested_only_and_fail_closed(self, tmp_path: Path) -> None:
        from bathos.parity.report import verify_report_tier_chain_in_memory

        # 1. attested_only emits 'weights attested-only' in T1 ONLY and 'Weights provenance' in T2
        (tmp_path / "att").mkdir()
        decl_path, _res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path / "att")
        wfile = decl_path.parent / "data" / "weights" / "w.bin"
        wfile.parent.mkdir(parents=True)
        wbytes = b"w-attested"
        wfile.write_bytes(wbytes)
        wsha = hashlib.sha256(wbytes).hexdigest()
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8")
            + (
                "\n[implementation.weights]\n"
                'artifact_path = "data/weights/w.bin"\n'
                f'artifact_sha256 = "{wsha}"\n'
                'source_checkpoint_status = "attested_only"\n'
            ),
            encoding="utf-8",
        )
        declare_parity_record(decl_path, parity_store=store_dir)
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        _, rep = build_parity_report(
            graded.result_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert "weights attested-only" in rep["badge"]["t1"].split(" · ")
        assert "weights attested-only" not in rep["badge"]["t0"].split(" · ")
        md = render_report_markdown(rep)
        md_body_lines = [
            ln
            for ln in md.splitlines()
            if not ln.startswith("- **T0 Badge:**") and not ln.startswith("- **T1 Badge:**")
        ]
        assert any("Weights provenance" in ln for ln in md_body_lines)

        # 2. Missing [implementation.weights] omits Weights provenance line
        (tmp_path / "none").mkdir()
        d_none, r_none, st_none, cat_none = _build_graded_fixture(tmp_path / "none")
        _, rep_none = build_parity_report(
            r_none, decl_path=d_none, parity_store=st_none, catalog_dir=cat_none
        )
        assert "Weights provenance" not in render_report_markdown(rep_none)

        # 3. Invalid weights_status in report fails closed
        from bathos.parity.badge import BadgeValidationError

        bad_rep = json.loads(json.dumps(rep))
        bad_rep["parity_metadata"]["weights_status"] = "verified_local"
        with pytest.raises(BadgeValidationError, match="weights_status"):
            render_t1(bad_rep, "a" * 64)
        with pytest.raises(ParityReportVerifyError):
            verify_report_tier_chain_in_memory(bad_rep)

        # 4. Omitted source_checkpoint_status in [implementation.weights] fails closed in build_parity_report
        bad_decl = decl_path.parent / "bad_weights.parity.bth.toml"
        bad_decl.write_text(
            decl_path.read_text(encoding="utf-8").replace(
                'source_checkpoint_status = "attested_only"\n', ""
            ),
            encoding="utf-8",
        )
        res_for_bad = json.loads(graded.result_path.read_text(encoding="utf-8"))
        res_for_bad["record_sha256"] = hashlib.sha256(bad_decl.read_bytes()).hexdigest()
        bad_res_path = decl_path.parent / "bad_weights.parity.result.json"
        bad_res_path.write_text(
            json.dumps(res_for_bad, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("bathos.parity.report.grade_parity_record", lambda *_a, **_k: None)
            with pytest.raises(ParityReportVerifyError, match="source_checkpoint_status"):
                build_parity_report(
                    bad_res_path, decl_path=bad_decl, parity_store=store_dir, catalog_dir=cat_dir
                )

    def test_finding4_dirty_evidence_run_labels_t0_t1_t2_and_enforced_in_memory(
        self, tmp_path: Path
    ) -> None:
        from bathos.parity.report import verify_report_tier_chain_in_memory

        repo = tmp_path / "repo"
        repo.mkdir()
        head_sha = _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
        store_dir = tmp_path / "store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)
        decl_path = repo / "dirty.parity.bth.toml"
        raw_toml = render_test_declaration("demo-dirty-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        declare_parity_record(decl_path, parity_store=store_dir)
        cid = _cell_id(decl)
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash=head_sha,
                git_branch="main",
                git_dirty=True,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="r-dirty-1",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        _oa_dirty = np.array([1.0, 2.0], dtype=np.float32)
        _ra_dirty = np.array([1.0, 2.0], dtype=np.float32)
        write_cell_evidence(
            store=store_dir,
            record_id="demo-dirty-v1",
            cell_id=cid,
            run_id="r-dirty-1",
            ours_arrays={"scores": _oa_dirty},
            reference_arrays={"scores": _ra_dirty},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides({"scores": _oa_dirty}, {"scores": _ra_dirty}),
        )
        seed_passing_nc(store_dir, cat_dir, "demo-dirty-v1", "score-main")
        # G07: a dirty implementation tree needs a pin snapshot (the pin-record copy, WP12c).
        write_pin_copy(store_dir, "r-dirty-1")
        graded = grade_parity_record(
            decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            as_of="2026-11-24T12:00:00Z",
            track_run=False,
        )
        assert graded.result["cells"][0]["verdict"] == "pass"
        assert graded.result["has_dirty_evidence_run"] is True
        assert graded.result["dirty_evidence_run_ids"] == ["r-dirty-1"]

        rep_path, rep = build_parity_report(
            graded.result_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert rep["parity_metadata"]["has_dirty_evidence_run"] is True
        assert rep["parity_metadata"]["dirty_evidence_run_ids"] == ["r-dirty-1"]
        # Revision 11 (spec §9.3.4): no '+dirty' on the revision; the qualifier is 'dirty runs (k)' at T0 and T1.
        expected_tok = f"aminx@{head_sha[:12]} vs "
        assert expected_tok in rep["badge"]["t0"]
        assert expected_tok in rep["badge"]["t1"]
        assert "+dirty" not in rep["badge"]["t0"]
        assert "+dirty" not in rep["badge"]["t1"]
        assert "dirty runs (1)" in rep["badge"]["t0"].split(" · ")
        assert "dirty runs (1)" in rep["badge"]["t1"].split(" · ")
        assert "dirty evidence run" not in rep["badge"]["t1"]
        assert head_sha[:12] in render_report_markdown(rep)
        assert head_sha[:12] in render_report_html(rep)
        assert "+dirty" not in render_report_markdown(rep)
        assert "+dirty" not in render_report_html(rep)

        rep_schema = load_schema("parity_report.v1.json")
        jsonschema.validate(instance=rep, schema=rep_schema)

        # Enforced by validate_badge if 'dirty runs (1)' is stripped from T1
        body = {k: v for k, v in rep.items() if k != "badge"}
        t1_no_qual = " · ".join(s for s in rep["badge"]["t1"].split(" · ") if s != "dirty runs (1)")
        assert any(
            "dirty runs (1)" in e for e in validate_badge(rep["badge"]["t0"], t1_no_qual, body)
        )
        tampered_t1 = dict(rep)
        tampered_t1["badge"] = {**rep["badge"], "t1": t1_no_qual}
        with pytest.raises(ParityReportVerifyError):
            verify_report_tier_chain_in_memory(tampered_t1)

        assert (
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"]
            is True
        )

        # Revision 11: k is recomputed from environment.evidence_runs[] (spec §9.3.4). The rendered badge
        # carries k = 1; a body with three dirty runs must fail validation on the token...
        three_dirty = copy.deepcopy(body)
        three_dirty["environment"]["evidence_runs"] = [
            {
                **body["environment"]["evidence_runs"][0],
                "run_id": f"dirty-{i}",
                "git_dirty": True,
                "is_hidden": False,
            }
            for i in range(3)
        ]
        errs_three = validate_badge(rep["badge"]["t0"], rep["badge"]["t1"], three_dirty)
        assert "T0 missing 'dirty runs (3)' qualifier" in errs_three
        assert "T1 missing 'dirty runs (3)' qualifier" in errs_three
        # ...and a clean body (k = 0) must fail on the token that is still printed.
        clean = copy.deepcopy(body)
        clean["environment"]["evidence_runs"] = [
            {**er, "git_dirty": False, "git_hash": "a" * 40, "git_provenance_source": "git"}
            for er in body["environment"]["evidence_runs"]
        ]
        errs_clean = validate_badge(rep["badge"]["t0"], rep["badge"]["t1"], clean)
        assert "T0 must not contain 'dirty runs (k)' when k = 0" in errs_clean
        assert "T1 must not contain 'dirty runs (k)' when k = 0" in errs_clean
        # A run whose git_hash is "unknown" counts as dirty (spec §3.11.2), so the k = 1 token still validates.
        unknown = copy.deepcopy(body)
        unknown["environment"]["evidence_runs"] = [
            {**er, "git_dirty": False, "git_hash": "unknown"}
            for er in body["environment"]["evidence_runs"]
        ]
        assert not [
            e
            for e in validate_badge(rep["badge"]["t0"], rep["badge"]["t1"], unknown)
            if "dirty runs" in e
        ]


class TestRing1Findings5And6Report:
    COMMIT_F530 = "f530f919" + "0" * 32
    RUN_EARLY_CLEAN = "b822a73d000000000000000000000001"
    RUN_MID_DIRTY = "1559f25c000000000000000000000002"
    RUN_LATEST_CLEAN = "211bdde3000000000000000000000003"

    def _build_report_with_backend(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        recorded_numpy: str,
    ) -> tuple[Path, Path, Path, Path, Path]:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        def _fake_recorded() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = recorded_numpy
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_recorded)
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        rep_path, _rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        return decl_path, res_path, rep_path, store_dir, cat_dir

    def test_finding5_verify_report_propagates_backend_version_mismatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.errors import ParityBackendVersionMismatchError
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        # (a) Recorded 2.5.5 vs local 2.5.1 with identical content -> revision 11: environment only, verify passes
        sub_a = tmp_path / "case_a"
        sub_a.mkdir()
        _decl_a, _res_a, rep_a, store_a, cat_a = self._build_report_with_backend(
            sub_a, monkeypatch, recorded_numpy="2.5.5"
        )

        def _fake_local() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        info_a = verify_parity_report(rep_a, parity_store=store_a, catalog_dir=cat_a)
        assert info_a["verified"] is True
        assert info_a["result_verified"] is True
        assert info_a["environment_note"] == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"

        # CLI `bth parity report verify` exits 0 (the CLI prints VERIFIED: <report>)
        app(
            [
                "parity",
                "report",
                "verify",
                str(rep_a),
                "--parity-store",
                str(store_a),
                "--catalog-dir",
                str(cat_a),
            ],
            exit_on_error=False,
        )
        out_a = capsys.readouterr().out.splitlines()
        assert out_a[0] == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert out_a[1].startswith("VERIFIED: ")

        # (b) Recorded 2.5.5 vs local 2.5.1 + tampered cell verdict -> semantic_match=False
        sub_b = tmp_path / "case_b"
        sub_b.mkdir()
        _decl_b, res_b, rep_b, store_b, cat_b = self._build_report_with_backend(
            sub_b, monkeypatch, recorded_numpy="2.5.5"
        )
        res_obj_b = json.loads(res_b.read_text(encoding="utf-8"))
        res_obj_b["cells"][0]["verdict"] = "fail"
        res_b.write_text(json.dumps(res_obj_b, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        rep_obj_b = json.loads(rep_b.read_text(encoding="utf-8"))
        rep_obj_b["result_sha256"] = hashlib.sha256(res_b.read_bytes()).hexdigest()
        rep_obj_b = _recompute_badge(rep_obj_b)
        rep_b.write_bytes(canonical_report_bytes(rep_obj_b))

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        # Content differs and numpy differs: the plain verify error, with numpy only as a secondary line.
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_b:
            verify_parity_report(rep_b, parity_store=store_b, catalog_dir=cat_b)
        assert not isinstance(exc_b.value, ParityBackendVersionMismatchError)
        assert "numpy 2.5.1 vs 2.5.5" in str(exc_b.value)

        # (c) Matching backend + tampered cell -> base ParityVerifyError (NOT ParityBackendVersionMismatchError)
        sub_c = tmp_path / "case_c"
        sub_c.mkdir()
        _decl_c, res_c, rep_c, store_c, cat_c = self._build_report_with_backend(
            sub_c, monkeypatch, recorded_numpy="2.5.1"
        )
        res_obj_c = json.loads(res_c.read_text(encoding="utf-8"))
        res_obj_c["cells"][0]["verdict"] = "fail"
        res_c.write_text(json.dumps(res_obj_c, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        rep_obj_c = json.loads(rep_c.read_text(encoding="utf-8"))
        rep_obj_c["result_sha256"] = hashlib.sha256(res_c.read_bytes()).hexdigest()
        rep_obj_c = _recompute_badge(rep_obj_c)
        rep_c.write_bytes(canonical_report_bytes(rep_obj_c))

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        with pytest.raises(ParityVerifyError, match="regenerated bytes differ") as exc_c:
            verify_parity_report(rep_c, parity_store=store_c, catalog_dir=cat_c)
        assert not isinstance(exc_c.value, ParityBackendVersionMismatchError)

    def test_report_verify_refuses_result_recorded_under_another_grader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.grader import _package_version
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "grader_mismatch"
        sub.mkdir()
        _decl, _res, rep, store_dir, cat_dir = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        recorded = _package_version()
        monkeypatch.setattr("bathos.parity.grader._package_version", lambda: "9.9.9-other")
        with pytest.raises(ParityVerifyError) as exc_info:
            verify_parity_report(rep, parity_store=store_dir, catalog_dir=cat_dir)
        assert str(exc_info.value).startswith(
            f"recorded under grader {recorded!r}, this is grader '9.9.9-other': "
        )

    def test_report_verify_names_pre_revision11_result_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.cli_cyclopts import app
        from bathos.parity.grader import _package_version
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "pre_rev11"
        sub.mkdir()
        _decl, res_path, rep_path, store_dir, cat_dir = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        for er in res_obj["evidence_runs"]:
            for key in ("git_hash", "git_provenance_source", "cited_by_counted_cell"):
                er.pop(key, None)
        res_obj["cell_counts"].pop("dirty_runs", None)
        res_path.write_text(json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        rep_obj = json.loads(rep_path.read_text(encoding="utf-8"))
        rep_obj["result_sha256"] = hashlib.sha256(res_path.read_bytes()).hexdigest()
        rep_obj = _recompute_badge(rep_obj)
        rep_path.write_bytes(canonical_report_bytes(rep_obj))

        running = _package_version()
        with pytest.raises(ParityVerifyError) as exc_info:
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert str(exc_info.value).startswith(
            "this result predates the dirty-run fields (revision 11) and was graded by an earlier build "
            f"of grader {running!r}; regrade it"
        )
        with pytest.raises(SystemExit) as sysexit:
            app(
                [
                    "parity",
                    "report",
                    "verify",
                    str(rep_path),
                    "--parity-store",
                    str(store_dir),
                    "--catalog-dir",
                    str(cat_dir),
                ],
                exit_on_error=False,
            )
        assert sysexit.value.code == 1
        captured = capsys.readouterr()
        assert "predates the dirty-run fields (revision 11)" in captured.err + captured.out

    def test_report_build_under_differing_numpy_prints_verified_statement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        def _fake_recorded() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.5"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_recorded)
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)

        def _fake_local() -> dict[str, str]:
            ident = real_get_backend_identity()
            ident["numpy_version"] = "2.5.1"
            return ident

        monkeypatch.setattr("bathos.parity.grader.get_backend_identity", _fake_local)
        res_out = tmp_path / "built_np.parity.report.json"
        built = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            output_path=res_out,
        )
        out_p, rep = built
        assert out_p == res_out.resolve()
        assert built.environment_note == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert built.environment_differs == [
            {"field": "numpy", "replay": "2.5.1", "recorded": "2.5.5"}
        ]
        assert "environment_note" not in rep

        cli_out = tmp_path / "cli_np.parity.report.json"
        app(
            [
                "parity",
                "report",
                "build",
                str(res_path),
                "--decl-path",
                str(decl_path),
                "--parity-store",
                str(store_dir),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(cli_out),
            ],
            exit_on_error=False,
        )
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        assert lines[1] == rep["badge"]["t0"]
        assert lines[2] == rep["badge"]["t1"]
        assert lines[3].startswith("report: ")

        # --json keeps stdout valid parity_report.v1 JSON and prints the VERIFIED statement to stderr
        cli_json_out = tmp_path / "cli_np_json.parity.report.json"
        app(
            [
                "parity",
                "report",
                "build",
                str(res_path),
                "--decl-path",
                str(decl_path),
                "--parity-store",
                str(store_dir),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(cli_json_out),
                "--json",
            ],
            exit_on_error=False,
        )
        captured_json = capsys.readouterr()
        assert captured_json.err.strip() == "VERIFIED (environment differs: numpy 2.5.1 vs 2.5.5)"
        parsed_rep = json.loads(captured_json.out)
        assert parsed_rep["badge"]["t0"] == rep["badge"]["t0"]

        # Negative control: tampered result refuses to build or print VERIFIED
        bad_res = tmp_path / "tampered.parity.result.json"
        bad_obj = json.loads(res_path.read_text(encoding="utf-8"))
        bad_obj["cells"][0]["verdict"] = "fail"
        bad_res.write_text(json.dumps(bad_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        never_written = tmp_path / "never.parity.report.json"
        with pytest.raises(SystemExit) as sysexit:
            app(
                [
                    "parity",
                    "report",
                    "build",
                    str(bad_res),
                    "--decl-path",
                    str(decl_path),
                    "--parity-store",
                    str(store_dir),
                    "--catalog-dir",
                    str(cat_dir),
                    "--out",
                    str(never_written),
                ],
                exit_on_error=False,
            )
        assert sysexit.value.code == 1
        assert not never_written.exists()
        assert "VERIFIED" not in capsys.readouterr().out

    def test_report_build_under_differing_parity_store_prints_verified_statement(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import shutil

        from bathos.parity.pathdisplay import display_path

        sub = tmp_path / "moved_build"
        sub.mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(sub)
        moved = tmp_path / "moved_store_for_build"
        shutil.copytree(store_dir, moved)

        built_out = tmp_path / "built_moved.parity.report.json"
        app(
            [
                "parity",
                "report",
                "build",
                str(res_path),
                "--decl-path",
                str(decl_path),
                "--parity-store",
                str(moved),
                "--catalog-dir",
                str(cat_dir),
                "--out",
                str(built_out),
            ],
            exit_on_error=False,
        )
        lines = capsys.readouterr().out.splitlines()
        expected_note = (
            f"VERIFIED (environment differs: parity_store.path "
            f"{display_path(str(moved.resolve()))} vs {display_path(str(store_dir.resolve()))})"
        )
        assert lines[0] == expected_note
        assert built_out.is_file()
        info = verify_parity_report(
            built_out,
            result_path=res_path,
            decl_path=decl_path,
            parity_store=moved,
            catalog_dir=cat_dir,
        )
        assert info["verified"] is True
        assert info["environment_note"] == expected_note

    def test_report_verify_refuses_extra_key_in_recorded_report_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "extra_key"
        sub.mkdir()
        _decl, _res, rep_path, store_dir, cat_dir = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        rep["parity_store"]["note"] = "extra"
        rep = _recompute_badge(rep)
        rep_path.write_bytes(canonical_report_bytes(rep))
        with pytest.raises(
            ParityReportVerifyError, match="content keys outside the environment fields"
        ) as exc_info:
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert "['note']" in str(exc_info.value)

    def test_report_verify_layer_only_difference_passes_with_its_note(self, tmp_path: Path) -> None:
        from bathos.parity.pathdisplay import display_path

        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        rep_path, _rep = build_parity_report(
            res_path,
            decl_path=decl_path,
            parity_store=store_dir,
            catalog_dir=cat_dir,
            pinned_store_meta={"path": display_path(str(store_dir)), "layer": "other"},
        )
        info = verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert info["result_verified"] is True
        assert [d["field"] for d in info["environment_differs"]] == ["report.parity_store.layer"]
        assert info["environment_differs"][0]["recorded"] == "other"
        assert info["environment_note"].startswith(
            "VERIFIED (environment differs: report.parity_store.layer "
        )

    def test_report_verify_under_moved_store_is_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "moved"
        sub.mkdir()
        _decl, _res, rep, store_dir, cat_dir = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        moved = tmp_path / "moved_store"
        shutil.copytree(store_dir, moved)
        info = verify_parity_report(rep, parity_store=moved, catalog_dir=cat_dir)
        assert info["verified"] is True
        assert info["result_verified"] is True
        # The store is environment, so the same content verifies and the store difference is listed.
        assert [d["field"] for d in info["environment_differs"]] == ["parity_store.path"]
        from bathos.parity.pathdisplay import display_path

        assert info["environment_differs"][0]["replay"] == display_path(str(moved.resolve()))
        assert info["environment_note"].startswith(
            "VERIFIED (environment differs: parity_store.path "
        )

    def test_store_under_home_writes_tilde_path_and_verifies_legacy_raw_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.declare import load_parsed_declaration
        from bathos.parity.grader import serialize_result
        from bathos.parity.report import build_t3_bundle_manifest

        fake_home = tmp_path / "home_user"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        sub = fake_home / "work"
        sub.mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(sub)
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        assert res_obj["parity_store"]["path"].startswith("~/")
        assert res_obj["grade_inputs"]["parity_store"]["path"] == res_obj["parity_store"]["path"]
        assert str(fake_home) not in res_obj["parity_store"]["path"]

        rep_path, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert rep["parity_store"]["path"] == res_obj["parity_store"]["path"]
        assert str(fake_home) not in rep["parity_store"]["path"]
        assert (
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"]
            is True
        )

        # Legacy record with raw /home/... store path still verifies as an environment difference.
        raw_path = str(store_dir.resolve())
        res_obj["parity_store"]["path"] = raw_path
        res_obj["grade_inputs"]["parity_store"]["path"] = raw_path
        res_path.write_bytes(serialize_result(res_obj))
        res_sha = hashlib.sha256(res_path.read_bytes()).hexdigest()
        t3_sha, _ = build_t3_bundle_manifest(
            result=res_obj,
            declaration=load_parsed_declaration(decl_path)[1],
            store=ParityStore(store_dir),
            store_meta={"path": raw_path, "layer": "cli_arg"},
            write=True,
        )
        rep["result_sha256"] = res_sha
        rep["bundle_sha256"] = t3_sha
        rep["parity_store"]["path"] = raw_path
        rep = _recompute_badge(rep)
        rep_path.write_bytes(canonical_report_bytes(rep))
        info = verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)
        assert info["verified"] is True
        assert info["environment_note"].startswith("VERIFIED (environment differs: ")
        assert any(
            d["field"] == "parity_store.path" and d["recorded"] == raw_path
            for d in info["environment_differs"]
        )

    def test_report_build_refuses_result_without_revision11_fields(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "old"
        sub.mkdir()
        decl, res, _rep, store_dir, cat_dir = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        obj = json.loads(res.read_text(encoding="utf-8"))
        assert obj["evidence_runs"], "fixture must cite at least one evidence run"
        for er in obj["evidence_runs"]:
            for key in ("git_hash", "git_provenance_source", "cited_by_counted_cell"):
                er.pop(key, None)
        res.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        with pytest.raises(ParityReportVerifyError, match="git_hash") as exc_info:
            build_parity_report(
                res, decl_path=decl, parity_store=store_dir, catalog_dir=cat_dir, write=False
            )
        assert "revision 11" in str(exc_info.value)

    def test_validate_badge_reports_bad_dirty_tokens_as_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.parity.metrics import get_backend_identity as real_get_backend_identity

        real_np = str(real_get_backend_identity()["numpy_version"])
        sub = tmp_path / "tok"
        sub.mkdir()
        _decl, _res, rep_path, _store, _cat = self._build_report_with_backend(
            sub, monkeypatch, recorded_numpy=real_np
        )
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        body = {k: v for k, v in rep.items() if k != "badge"}
        t0, t1 = rep["badge"]["t0"], rep["badge"]["t1"]
        # A hand-edited non-numeric k is an error string, not a ValueError.
        errs = validate_badge(t0 + " · dirty runs (x)", t1, body)
        assert any("not exactly 'dirty runs (<n>)'" in e for e in errs)
        # A duplicate token fails.
        errs = validate_badge(t0 + " · dirty runs (0) · dirty runs (0)", t1, body)
        assert any("2 'dirty runs (k)' tokens" in e for e in errs)
        # A non-integer cell_counts.dirty_runs is an error string.
        bad_body = copy.deepcopy(body)
        bad_body["cell_counts"]["dirty_runs"] = "x"
        errs = validate_badge(t0, t1, bad_body)
        assert any("must be an integer (not bool)" in e for e in errs)
        # A dirty-runs claim embedded in another segment is refused, whatever k is.
        errs = validate_badge(t0 + " · self-reported dirty runs (3)", t1, body)
        assert any("not exactly 'dirty runs (<n>)'" in e for e in errs)
        errs = validate_badge(t0 + " · x dirty runs (0)", t1, body)
        assert any("not exactly 'dirty runs (<n>)'" in e for e in errs)
        # cell_counts.dirty_runs must be a non-bool int: True, "3" and 3.7 are refused, not coerced.
        for bad in (True, "3", 3.7):
            coerced = copy.deepcopy(body)
            coerced["cell_counts"]["dirty_runs"] = bad
            errs = validate_badge(t0, t1, coerced)
            assert any("must be an integer (not bool)" in e for e in errs), bad

    def _setup_aminx_report_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[Path, Path, Path, Path]:
        from datetime import UTC, datetime

        from bathos.parity.npy_stdlib import encode_npz
        from bathos.parity.sealed_dump import ingest_sealed_dump

        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text('[project]\nslug = "aminx"\n', encoding="utf-8")
        store_dir = tmp_path / "parity-store"
        cat_dir = tmp_path / "catalog"
        init_catalog(cat_dir)

        store = ParityStore(store_dir)
        dump_bytes = encode_npz({"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
        dump_sha = hashlib.sha256(dump_bytes).hexdigest()
        dump_p = tmp_path / "frustrampnn_1ubq.npz"
        dump_p.write_bytes(dump_bytes)
        ingest_sealed_dump(dump_p, expected_sha256=dump_sha, store=store, stem="frustrampnn_1ubq")

        raw_toml = materialize_test_declaration(
            render_declaration_scaffold("aminx-frustrampnn-score-v1", impl_name="aminx").replace(
                "0000000000000000000000000000000000000000000000000000000000000000",
                dump_sha,
                1,
            )
        )
        base_decl = tomllib.loads(raw_toml)
        c0 = base_decl["cell_plan"][0]
        raw_toml = raw_toml + (
            "\n[[cell_plan]]\n"
            f'use_id = "{c0["use_id"]}"\n'
            f'component_id = "{c0["component_id"]}"\n'
            "knob_setting = { k = 2 }\n"
            'axis_value = { target = "2ptl" }\n'
            'data_tier = "toy"\n'
            'pairing = "fixture"\n'
            'pooling_rule = "all_runs"\n'
            f'tolerance_id = "{c0["tolerance_id"]}"\n'
        )
        decl_path = repo / "aminx-frustrampnn-score-v1.parity.bth.toml"
        decl_path.write_text(raw_toml, encoding="utf-8")
        decl = tomllib.loads(raw_toml)
        cids = [_cell_id(decl, 0), _cell_id(decl, 1)]

        monkeypatch.setattr("bathos.parity.declare._capture_git_head", lambda _d: self.COMMIT_F530)
        declare_parity_record(decl_path, parity_store=store_dir)

        for rid, is_dirty, ts in (
            (self.RUN_EARLY_CLEAN, False, datetime(2026, 11, 25, 8, 0, tzinfo=UTC)),
            (self.RUN_MID_DIRTY, True, datetime(2026, 11, 25, 9, 0, tzinfo=UTC)),
            (self.RUN_LATEST_CLEAN, False, datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),
        ):
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    id=rid,
                    timestamp=ts,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                    # G03/G05: a run is evidence only if it cites the declared version and is confirmatory.
                    declaration_blob_sha256=_sha_file(decl_path),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                ),
                cat_dir,
            )
            if is_dirty:
                write_pin_copy(store_dir, rid)  # G07: a dirty tree needs a pin snapshot
            _oa_f6 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            for cid in cids:
                write_cell_evidence(
                    store=store,
                    record_id="aminx-frustrampnn-score-v1",
                    cell_id=cid,
                    run_id=rid,
                    ours_arrays={"scores": _oa_f6},
                    reference_dump_sha256=dump_sha,
                    input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                    compared_calls=matching_both_sides({"scores": _oa_f6}),
                )
        seed_passing_nc(
            store_dir, cat_dir, "aminx-frustrampnn-score-v1", "score-main", project_slug="aminx",
            ref_arr=np.array([1.0, 2.0, 3.0], dtype=np.float32),
        )
        return repo, store_dir, cat_dir, decl_path

    def test_finding6_aminx_multi_run_single_store_badges_and_supersession(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.compact import compact
        from bathos.supersession import add_supersession_edge

        # (a) All 3 runs in one store, NO supersession edge -> +dirty badge & dirty evidence run qualifier
        sub_a = tmp_path / "no_edge"
        sub_a.mkdir()
        _ra, store_a, cat_a, decl_a = self._setup_aminx_report_env(sub_a, monkeypatch)
        ga = grade_parity_record(
            decl_a,
            parity_store=store_a,
            catalog_dir=cat_a,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        # The dirty run carries a full pin snapshot (G07), so the fixture depicts a passing dirty run.
        assert all(c["verdict"] == "pass" for c in ga.result["cells"])
        rep_path_a, rep_a = build_parity_report(
            ga.result_path, decl_path=decl_a, parity_store=store_a, catalog_dir=cat_a
        )
        assert "aminx@f530f9190000 vs " in rep_a["badge"]["t0"]
        assert "aminx@f530f9190000 vs " in rep_a["badge"]["t1"]
        assert "+dirty" not in rep_a["badge"]["t0"] and "+dirty" not in rep_a["badge"]["t1"]
        assert "dirty runs (1)" in rep_a["badge"]["t0"].split(" · ")
        assert "dirty runs (1)" in rep_a["badge"]["t1"].split(" · ")
        assert (
            verify_parity_report(rep_path_a, parity_store=store_a, catalog_dir=cat_a)["verified"]
            is True
        )

        # (b) Valid forward supersession edge (211bdde3 supersedes 1559f25c) -> clean T0 without +dirty, T1 has superseded runs (1)
        sub_b = tmp_path / "valid_edge"
        sub_b.mkdir()
        _rb, store_b, cat_b, decl_b = self._setup_aminx_report_env(sub_b, monkeypatch)
        compact(cat_b)
        add_supersession_edge(
            "run",
            self.RUN_MID_DIRTY,
            "run",
            self.RUN_LATEST_CLEAN,
            "dirty evidence run superseded by clean rerun",
            catalog_dir=cat_b,
        )
        gb = grade_parity_record(
            decl_b,
            parity_store=store_b,
            catalog_dir=cat_b,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        rep_path_b, rep_b = build_parity_report(
            gb.result_path, decl_path=decl_b, parity_store=store_b, catalog_dir=cat_b
        )
        assert "aminx@f530f9190000" in rep_b["badge"]["t0"]
        assert "+dirty" not in rep_b["badge"]["t0"]
        assert "+dirty" not in rep_b["badge"]["t1"]
        assert not any(s.startswith("dirty runs (") for s in rep_b["badge"]["t0"].split(" · "))
        assert not any(s.startswith("dirty runs (") for s in rep_b["badge"]["t1"].split(" · "))
        assert "superseded runs (1)" in rep_b["badge"]["t1"].split(" · ")
        assert (
            verify_parity_report(rep_path_b, parity_store=store_b, catalog_dir=cat_b)["verified"]
            is True
        )

        # (c) Invalid supersession edges (empty reason "" and reverse chronological) do NOT supersede 1559f25c
        sub_c1 = tmp_path / "invalid_empty"
        sub_c1.mkdir()
        _rc1, store_c1, cat_c1, decl_c1 = self._setup_aminx_report_env(sub_c1, monkeypatch)
        compact(cat_c1)
        add_supersession_edge(
            "run", self.RUN_MID_DIRTY, "run", self.RUN_LATEST_CLEAN, "", catalog_dir=cat_c1
        )
        gc1 = grade_parity_record(
            decl_c1,
            parity_store=store_c1,
            catalog_dir=cat_c1,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        _, rep_c1 = build_parity_report(
            gc1.result_path, decl_path=decl_c1, parity_store=store_c1, catalog_dir=cat_c1
        )
        assert "aminx@f530f9190000 vs " in rep_c1["badge"]["t0"]
        assert "+dirty" not in rep_c1["badge"]["t0"]
        assert "dirty runs (1)" in rep_c1["badge"]["t1"].split(" · ")
        assert not any(
            s.startswith("superseded runs (") for s in rep_c1["badge"]["t1"].split(" · ")
        )

        sub_c2 = tmp_path / "invalid_reverse"
        sub_c2.mkdir()
        _rc2, store_c2, cat_c2, decl_c2 = self._setup_aminx_report_env(sub_c2, monkeypatch)
        compact(cat_c2)
        add_supersession_edge(
            "run",
            self.RUN_LATEST_CLEAN,
            "run",
            self.RUN_MID_DIRTY,
            "reverse chronological edge",
            catalog_dir=cat_c2,
        )
        gc2 = grade_parity_record(
            decl_c2,
            parity_store=store_c2,
            catalog_dir=cat_c2,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        _, rep_c2 = build_parity_report(
            gc2.result_path, decl_path=decl_c2, parity_store=store_c2, catalog_dir=cat_c2
        )
        assert "aminx@f530f9190000 vs " in rep_c2["badge"]["t0"]
        assert "+dirty" not in rep_c2["badge"]["t0"]
        assert "dirty runs (1)" in rep_c2["badge"]["t1"].split(" · ")
        assert not any(
            s.startswith("superseded runs (") for s in rep_c2["badge"]["t1"].split(" · ")
        )

    def test_finding6_partial_cell_supersession_and_other_cell_dirty_report_badges(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime

        from bathos.compact import compact
        from bathos.parity.npy_stdlib import encode_npz
        from bathos.parity.sealed_dump import ingest_sealed_dump
        from bathos.supersession import add_supersession_edge

        def _setup_two_cell(sub: Path):
            repo = sub / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            (repo / ".bth.toml").write_text('[project]\nslug = "aminx"\n', encoding="utf-8")
            store_dir = sub / "parity-store"
            cat_dir = sub / "catalog"
            init_catalog(cat_dir)
            store = ParityStore(store_dir)
            dump_bytes = encode_npz({"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)})
            dump_sha = hashlib.sha256(dump_bytes).hexdigest()
            dump_p = sub / "frustrampnn_1ubq.npz"
            dump_p.write_bytes(dump_bytes)
            ingest_sealed_dump(
                dump_p, expected_sha256=dump_sha, store=store, stem="frustrampnn_1ubq"
            )
            raw_toml = materialize_test_declaration(
                render_declaration_scaffold(
                    "aminx-frustrampnn-score-v1", impl_name="aminx"
                ).replace(
                    "0000000000000000000000000000000000000000000000000000000000000000",
                    dump_sha,
                    1,
                )
            )
            base_decl = tomllib.loads(raw_toml)
            c0 = base_decl["cell_plan"][0]
            raw_toml = raw_toml + (
                "\n[[cell_plan]]\n"
                f'use_id = "{c0["use_id"]}"\n'
                f'component_id = "{c0["component_id"]}"\n'
                "knob_setting = { k = 2 }\n"
                'axis_value = { target = "2ptl" }\n'
                'data_tier = "toy"\n'
                'pairing = "fixture"\n'
                'pooling_rule = "all_runs"\n'
                f'tolerance_id = "{c0["tolerance_id"]}"\n'
            )
            decl_path = repo / "aminx-frustrampnn-score-v1.parity.bth.toml"
            decl_path.write_text(raw_toml, encoding="utf-8")
            decl = tomllib.loads(raw_toml)
            monkeypatch.setattr(
                "bathos.parity.declare._capture_git_head", lambda _d: self.COMMIT_F530
            )
            declare_parity_record(decl_path, parity_store=store_dir)
            return (
                store,
                store_dir,
                cat_dir,
                decl_path,
                dump_sha,
                _cell_id(decl, 0),
                _cell_id(decl, 1),
            )

        # 1. Hidden failed dirty run in cell 0 + active dirty run in cell 1 -> +dirty & dirty evidence run kept
        sub1 = tmp_path / "other_cell_dirty"
        sub1.mkdir()
        store1, store_dir1, cat1, decl1, dsha1, cid1_0, cid1_1 = _setup_two_cell(sub1)
        r_fail_dirty = "1559f25c000000000000000000000021"
        r_clean_c0 = "211bdde3000000000000000000000022"
        r_dirty_c1 = "1559f25c000000000000000000000023"
        for rid, is_dirty, status, outcome, ts, cid in (
            (
                r_fail_dirty,
                True,
                "failed",
                "fail",
                datetime(2026, 11, 25, 8, 0, tzinfo=UTC),
                cid1_0,
            ),
            (
                r_clean_c0,
                False,
                "completed",
                "pass",
                datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
                cid1_0,
            ),
            (
                r_dirty_c1,
                True,
                "completed",
                "pass",
                datetime(2026, 11, 25, 10, 0, tzinfo=UTC),
                cid1_1,
            ),
        ):
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    id=rid,
                    timestamp=ts,
                    exit_code=0 if status == "completed" else 1,
                    status=status,
                    outcome=outcome,
                    # G03/G05: a run is evidence only if it cites the declared version and is confirmatory.
                    declaration_blob_sha256=_sha_file(decl1),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                ),
                cat1,
            )
            if is_dirty:
                write_pin_copy(store_dir1, rid)  # G07: a dirty tree needs a pin snapshot
            _oa_p1 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            write_cell_evidence(
                store=store1,
                record_id="aminx-frustrampnn-score-v1",
                cell_id=cid,
                run_id=rid,
                ours_arrays={"scores": _oa_p1},
                reference_dump_sha256=dsha1,
                input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                compared_calls=matching_both_sides({"scores": _oa_p1}),
            )
        seed_passing_nc(
            store_dir1, cat1, "aminx-frustrampnn-score-v1", "score-main", project_slug="aminx",
        ref_arr=np.array([1.0, 2.0, 3.0], dtype=np.float32),
    )
        compact(cat1)
        add_supersession_edge(
            "run", r_fail_dirty, "run", r_clean_c0, "retried failed dirty run", catalog_dir=cat1
        )
        g1 = grade_parity_record(
            decl1,
            parity_store=store_dir1,
            catalog_dir=cat1,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        # The active dirty run in cell 1 has a pin snapshot (G07): its cell passes.
        assert {c["cell_id"]: c["verdict"] for c in g1.result["cells"]}[cid1_1] == "pass"
        rep_p1, rep1 = build_parity_report(
            g1.result_path, decl_path=decl1, parity_store=store_dir1, catalog_dir=cat1
        )
        assert "aminx@f530f9190000 vs " in rep1["badge"]["t0"]
        assert "+dirty" not in rep1["badge"]["t0"]
        assert "dirty runs (1)" in rep1["badge"]["t1"].split(" · ")
        assert "superseded runs (1)" in rep1["badge"]["t1"].split(" · ")
        assert (
            verify_parity_report(rep_p1, parity_store=store_dir1, catalog_dir=cat1)["verified"]
            is True
        )

        # 2. Partial-cell supersession: R_dirty superseded in cell 0 only while cell 1 still grades R_dirty
        sub2 = tmp_path / "partial_cell"
        sub2.mkdir()
        store2, store_dir2, cat2, decl2, dsha2, cid2_0, cid2_1 = _setup_two_cell(sub2)
        for rid, is_dirty, ts, cids in (
            (self.RUN_MID_DIRTY, True, datetime(2026, 11, 25, 9, 0, tzinfo=UTC), (cid2_0, cid2_1)),
            (self.RUN_LATEST_CLEAN, False, datetime(2026, 11, 25, 10, 0, tzinfo=UTC), (cid2_0,)),
        ):
            write_run(
                Run(
                    project_slug="aminx",
                    command="bth run score_frustrampnn.py",
                    argv=[],
                    git_hash=self.COMMIT_F530,
                    git_branch="main",
                    git_dirty=is_dirty,
                    id=rid,
                    timestamp=ts,
                    exit_code=0,
                    status="completed",
                    outcome="pass",
                    # G03/G05: a run is evidence only if it cites the declared version and is confirmatory.
                    declaration_blob_sha256=_sha_file(decl2),
                    epistemic_class="confirmatory",
                    stage_name="validation",
                    env_completeness="complete",
                ),
                cat2,
            )
            if is_dirty:
                write_pin_copy(store_dir2, rid)  # G07: a dirty tree needs a pin snapshot
            _oa_p2 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            for cid in cids:
                write_cell_evidence(
                    store=store2,
                    record_id="aminx-frustrampnn-score-v1",
                    cell_id=cid,
                    run_id=rid,
                    ours_arrays={"scores": _oa_p2},
                    reference_dump_sha256=dsha2,
                    input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
                    compared_calls=matching_both_sides({"scores": _oa_p2}),
                )
        seed_passing_nc(
            store_dir2, cat2, "aminx-frustrampnn-score-v1", "score-main", project_slug="aminx",
        ref_arr=np.array([1.0, 2.0, 3.0], dtype=np.float32),
    )
        compact(cat2)
        add_supersession_edge(
            "run",
            self.RUN_MID_DIRTY,
            "run",
            self.RUN_LATEST_CLEAN,
            "partial rerun for cell 0",
            catalog_dir=cat2,
        )
        g2 = grade_parity_record(
            decl2,
            parity_store=store_dir2,
            catalog_dir=cat2,
            as_of="2026-11-25T11:00:00Z",
            track_run=False,
        )
        # Cell 1 still grades the dirty run, whose pin snapshot (G07) lets it pass.
        assert {c["cell_id"]: c["verdict"] for c in g2.result["cells"]}[cid2_1] == "pass"
        rep_p2, rep2 = build_parity_report(
            g2.result_path, decl_path=decl2, parity_store=store_dir2, catalog_dir=cat2
        )
        assert rep2["parity_metadata"]["has_dirty_evidence_run"] is True
        assert rep2["parity_metadata"]["dirty_evidence_run_ids"] == [self.RUN_MID_DIRTY]
        assert "aminx@f530f9190000 vs " in rep2["badge"]["t0"]
        assert "aminx@f530f9190000 vs " in rep2["badge"]["t1"]
        assert "+dirty" not in rep2["badge"]["t0"] and "+dirty" not in rep2["badge"]["t1"]
        assert "dirty runs (1)" in rep2["badge"]["t0"].split(" · ")
        assert "dirty runs (1)" in rep2["badge"]["t1"].split(" · ")
        assert "superseded runs (1)" in rep2["badge"]["t1"].split(" · ")
        assert (
            verify_parity_report(rep_p2, parity_store=store_dir2, catalog_dir=cat2)["verified"]
            is True
        )


def test_report_and_badge_refuse_pending_conversion_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from bathos.parity import report as report_mod
    from bathos.parity.badge import BadgeValidationError, _weights_attested_only_checked
    from bathos.parity.grader import ParityGradeError
    from bathos.parity.report import _weights_provenance_text

    with pytest.raises(BadgeValidationError, match="weights_status"):
        _weights_attested_only_checked({"weights_status": "pending_conversion"})

    with pytest.raises(ParityReportVerifyError, match="source_checkpoint_status"):
        _weights_provenance_text({"parity_metadata": {"weights_status": "pending_conversion"}})

    (tmp_path / "pend").mkdir()
    decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(
        tmp_path / "pend", run_evidence=False
    )
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8")
        + (
            "\n[implementation.weights]\n"
            'source_checkpoint_status = "pending_conversion"\n'
            'attested_source_checkpoint = "checkpoints/source.pt"\n'
            'attested_source_checkpoint_sha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"\n'
        ),
        encoding="utf-8",
    )
    res_obj = json.loads(res_path.read_text(encoding="utf-8"))
    res_obj["record_sha256"] = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    res_path.write_text(json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(ParityGradeError, match="pending_conversion"):
        build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )

    with monkeypatch.context() as mp:
        mp.setattr(
            report_mod,
            "grade_parity_record",
            lambda *_a, **_k: SimpleNamespace(environment_note=None, environment_differs=[]),
        )
        with pytest.raises(ParityReportVerifyError, match="source_checkpoint_status"):
            build_parity_report(
                res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
            )

    # Also verify validate_report_structure rejects pending_conversion in parity_metadata.weights_status
    (tmp_path / "ok").mkdir()
    decl_ok, res_ok, store_ok, cat_ok = _build_graded_fixture(tmp_path / "ok", run_evidence=False)
    _, rep_ok = build_parity_report(
        res_ok, decl_path=decl_ok, parity_store=store_ok, catalog_dir=cat_ok
    )
    rep_ok["parity_metadata"]["weights_status"] = "pending_conversion"
    rep_issues = validate_report_structure(rep_ok)
    assert any(i.code == "REPORT_ENUM" and "weights_status" in i.path for i in rep_issues), (
        rep_issues
    )


def test_report_forwards_g17_consistency_flags_and_first_divergence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build_parity_report forwards G17 consistency_flags and first_divergence and preserves legacy fallback."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_hash = _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store_dir = tmp_path / "store"
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)

    decl_path = repo / "g17-rep.parity.bth.toml"
    base_toml = without_declared_frameworks(
        render_test_declaration("g17-rep-v1", impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
        )
    )
    # Insert a 3-node component tree before [[use]] and replace [[cell_plan]] so G17 detects masked_divergence
    use_start = base_toml.index("[[use]]")
    cell_start = base_toml.index("[[cell_plan]]")
    env_start = base_toml.index("[environment]")
    comp_block = (
        "[[component]]\n"
        'id = "model"\nparent = ""\nkind = "model"\norder = 0\n'
        'seam = { adapter = "torch_module", locator = "" }\n'
        "[[component]]\n"
        'id = "stage1"\nparent = "model"\nkind = "module"\norder = 1\n'
        'seam = { adapter = "torch_module", locator = "stage1" }\n'
        "[[component]]\n"
        'id = "stage2"\nparent = "model"\nkind = "module"\norder = 2\n'
        'seam = { adapter = "torch_module", locator = "stage2" }\n\n'
    )
    cells_block = (
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "model"\nknob_setting = {}\n'
        'axis_value = { input = "example" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "stage1"\nknob_setting = {}\n'
        'axis_value = { input = "example" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
        "[[cell_plan]]\n"
        'use_id = "score-main"\ncomponent_id = "stage2"\nknob_setting = {}\n'
        'axis_value = { input = "example" }\ndata_tier = "toy"\npairing = "live"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n\n'
    )
    # Also ensure f32-owner applies to model, stage1, stage2
    middle = base_toml[use_start:cell_start].replace(
        'applies_to = ["model"]', 'applies_to = ["model", "stage1", "stage2"]'
    )
    decl_path.write_text(
        base_toml[:use_start] + comp_block + middle + cells_block + base_toml[env_start:],
        encoding="utf-8",
    )

    declare_parity_record(decl_path, parity_store=store_dir)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    env_sha = complete_reference_env_blob(store_dir)
    arr = np.array([1.0, 2.0], dtype=np.float32)

    for idx, (rid, o_arr) in enumerate([("r-m", arr), ("r-s1", arr + 5.0), ("r-s2", arr)]):
        cid = compute_cell_id(
            str(decl["cell_plan"][idx]["component_id"]),
            str(decl["cell_plan"][idx]["use_id"]),
            decl["cell_plan"][idx]["knob_setting"],
            decl["cell_plan"][idx]["axis_value"],
            str(decl["cell_plan"][idx]["data_tier"]),
            str(decl["cell_plan"][idx]["pairing"]),
        )
        write_run(
            Run(
                project_slug="demo",
                command="bth run ev.py",
                argv=[],
                git_hash=git_hash,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=_sha_file(decl_path),
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id=rid,
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat_dir,
        )
        write_cell_evidence(
            store=store_dir,
            record_id="g17-rep-v1",
            cell_id=cid,
            run_id=rid,
            ours_arrays={"scores": o_arr},
            reference_arrays={"scores": arr.copy()},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=keyed_both_sides(
                store_dir, rid, ours_arrays={"scores": o_arr}, ref_arrays={"scores": arr.copy()}
            ),
            witnesses={
                "reference_checkout": {
                    "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                    "dirty": False,
                    "status": "ok",
                }
            },
            ref_env_blob_sha256=env_sha,
        )
    seed_passing_nc(store_dir, cat_dir, "g17-rep-v1", "score-main", decl_sha=_sha_file(decl_path))

    graded = grade_parity_record(
        decl_path, parity_store=store_dir, catalog_dir=cat_dir, track_run=False
    )
    assert any(f["flag"] == "masked_divergence" for f in graded.result["consistency_flags"]), [
        (c["component_id"], c["verdict"], c["flags"]) for c in graded.result["cells"]
    ]
    assert isinstance(graded.result["first_divergence"], dict)
    assert graded.result["first_divergence"]["status"] == "not_defined"

    rep_path, rep = build_parity_report(
        graded.result_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
    )
    assert rep["consistency_flags"] == graded.result["consistency_flags"]
    assert any(f["flag"] == "masked_divergence" for f in rep["consistency_flags"])
    assert rep["first_divergence"] == graded.result["first_divergence"]
    assert isinstance(rep["first_divergence"], dict)
    assert validate_report_structure(rep) == []

    schema_obj = load_schema("parity_report.v1.json")
    jsonschema.validate(instance=rep, schema=schema_obj)
    assert (
        verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"]
        is True
    )

    # Legacy/un-checked result missing G17 keys (or with None) falls back cleanly to [] / "not computed"
    from types import SimpleNamespace

    from bathos.parity import report as report_mod

    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    leg_decl, leg_res, leg_store, leg_cat = _build_graded_fixture(legacy_dir, run_evidence=False)
    leg_obj = json.loads(leg_res.read_text(encoding="utf-8"))
    leg_obj.pop("consistency_flags", None)
    leg_obj["first_divergence"] = None
    leg_res.write_text(json.dumps(leg_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(
            report_mod,
            "grade_parity_record",
            lambda *_a, **_k: SimpleNamespace(environment_note=None, environment_differs=[]),
        )
        _, leg_rep = build_parity_report(
            leg_res, decl_path=leg_decl, parity_store=leg_store, catalog_dir=leg_cat
        )
    assert leg_rep["consistency_flags"] == []
    assert leg_rep["first_divergence"] == "not computed"
    assert validate_report_structure(leg_rep) == []
    jsonschema.validate(instance=leg_rep, schema=schema_obj)


def test_wp30a_report_verify_cli_catalog_dir_overrides_env_and_missing_returns_catalog_error(
    tmp_path: Path,
) -> None:
    """#7134: `bth parity report verify --catalog-dir` overrides BTH_CATALOG_DIR for isolated stores."""
    decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
    rep_path = decl_path.parent / "demo.parity.report.json"
    build_parity_report(
        res_path,
        decl_path=decl_path,
        parity_store=store_dir,
        catalog_dir=cat_dir,
        output_path=rep_path,
    )
    wrong_cat = tmp_path / "wrong_empty_cat"
    init_catalog(wrong_cat)

    # Without --catalog-dir while BTH_CATALOG_DIR points to a mismatched/empty catalog -> catalog_error
    proc_fail = _run_bth_cli(
        "parity",
        "report",
        "verify",
        str(rep_path),
        "--parity-store",
        str(store_dir),
        "--json",
        env_extra={"BTH_CATALOG_DIR": str(wrong_cat)},
        cwd=tmp_path,
    )
    assert proc_fail.returncode == 1
    err_payload = json.loads(proc_fail.stdout or proc_fail.stderr)
    assert err_payload["ok"] is False
    assert err_payload["error_code"] == "catalog_error"

    # With explicit --catalog-dir overriding BTH_CATALOG_DIR -> verified: true
    proc_ok = _run_bth_cli(
        "parity",
        "report",
        "verify",
        str(rep_path),
        "--parity-store",
        str(store_dir),
        "--catalog-dir",
        str(cat_dir),
        "--json",
        env_extra={"BTH_CATALOG_DIR": str(wrong_cat)},
        cwd=tmp_path,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    ok_payload = json.loads(proc_ok.stdout)
    assert ok_payload["verified"] is True
    assert ok_payload["result_verified"] is True


class TestInputClassesReportSpec261214:
    """Spec 261214 Part 1 Task 3: input_classes report section, renderers, A8, FR-4, OD-6."""

    def test_input_class_line(self, tmp_path: Path) -> None:
        from bathos.parity.report import _build_input_classes_section

        (tmp_path / "unlabelled").mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path / "unlabelled")
        _, rep_unlabelled = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert "input classes: 0 of 4 (not declared)" in rep_unlabelled["input_classes"]["line"]
        assert "several" not in rep_unlabelled["input_classes"]["line"]
        md_u = render_report_markdown(rep_unlabelled)
        html_u = render_report_html(rep_unlabelled)
        assert rep_unlabelled["input_classes"]["line"] in md_u
        assert rep_unlabelled["input_classes"]["line"] in html_u
        assert "variants (settings, inputs)" in md_u
        assert "variants (settings, inputs)" in html_u
        assert "knob_setting" not in md_u
        assert "knob_setting" not in html_u

        def _make_decl_and_cells(cell_specs: list[dict]) -> tuple[dict, list[dict]]:
            cplan = []
            cells = []
            for idx, spec in enumerate(cell_specs):
                pc = {
                    "component_id": "model",
                    "use_id": "score-main",
                    "knob_setting": {"idx": idx},
                    "axis_value": {"case": f"c{idx}"},
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "pooling_rule": spec.get("pooling_rule", "all_runs"),
                }
                if "corpus_sha256" in spec:
                    pc["corpus_sha256"] = spec["corpus_sha256"]
                if "input_class" in spec:
                    pc["input_class"] = spec["input_class"]
                if "input_assertion" in spec:
                    pc["input_assertion"] = spec["input_assertion"]
                cplan.append(pc)
                cid = compute_cell_id(
                    pc["component_id"],
                    pc["use_id"],
                    pc["knob_setting"],
                    pc["axis_value"],
                    pc["data_tier"],
                    pc["pairing"],
                )
                cells.append({"cell_id": cid, "verdict": spec.get("verdict", "pass")})
            return {"cell_plan": cplan}, cells

        # Only random passing -> not counted as breadth, no "several"
        d_rand, c_rand = _make_decl_and_cells([{"input_class": "random"}])
        ic_rand = _build_input_classes_section(declaration=d_rand, cells=c_rand)
        assert ic_rand["count"] == 1
        assert "not counted as breadth" in ic_rand["line"]
        assert "several" not in ic_rand["line"]
        assert "random: code path only" in ic_rand["line"]

        # OD-6: random + bounded_random -> generator-only, not counted as breadth, no "several"
        d_gen, c_gen = _make_decl_and_cells(
            [{"input_class": "random"}, {"input_class": "bounded_random"}]
        )
        ic_gen = _build_input_classes_section(declaration=d_gen, cells=c_gen)
        assert ic_gen["count"] == 2
        assert ic_gen["breadth"] is False
        assert "not counted as breadth" in ic_gen["line"]
        assert "several" not in ic_gen["line"]

        # Clean: bounded_random + asserted representative with corpus -> "several" form
        d_clean, c_clean = _make_decl_and_cells(
            [
                {"input_class": "bounded_random"},
                {
                    "input_class": "representative",
                    "pooling_rule": "per_input",
                    "corpus_sha256": "a" * 64,
                    "input_assertion": {
                        "asserter": "Dr. Researcher",
                        "role": "record_user",
                        "covers": "canonical test set",
                        "not_covers": "synthetic edge inputs",
                    },
                },
            ]
        )
        ic_clean = _build_input_classes_section(declaration=d_clean, cells=c_clean)
        assert ic_clean["count"] == 2
        assert ic_clean["breadth"] is True
        assert "several" in ic_clean["line"]
        assert "bounded random: declared domain" in ic_clean["line"]
        assert "representative: stated use" in ic_clean["line"]
        assert "not machine-checked" in ic_clean["line"]

    def test_input_class_bytes_and_a8(self, tmp_path: Path) -> None:
        from bathos.parity.schema import validate_report_schema_layer

        (tmp_path / "a8").mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path / "a8")
        res_bytes_before = res_path.read_bytes()
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        # Result file bytes stay completely untouched (A8)
        assert res_path.read_bytes() == res_bytes_before
        # validate_report_structure & JSON schema layer both accept input_classes
        assert validate_report_structure(rep) == []
        assert validate_report_schema_layer(rep) == []
        assert len(ALL_G_CODES) == 26
        rep_path = res_path.with_name("demo-report-v1.parity.report.json")
        assert (
            verify_parity_report(rep_path, parity_store=store_dir, catalog_dir=cat_dir)["verified"]
            is True
        )

    def test_input_class_assertion_fixtures(self, tmp_path: Path) -> None:
        from bathos.parity.report import _build_input_classes_section

        (tmp_path / "assert").mkdir()
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path / "assert")
        _, base_rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
        cid = _cell_id(decl, 0)

        # 1. representative with all_runs and no corpus -> not counted, prints no registered corpus
        decl_no_corp = copy.deepcopy(decl)
        decl_no_corp["cell_plan"][0]["pooling_rule"] = "all_runs"
        decl_no_corp["cell_plan"][0]["input_class"] = "representative"
        ic_no_corp = _build_input_classes_section(
            declaration=decl_no_corp, cells=[{"cell_id": cid, "verdict": "pass"}]
        )
        assert ic_no_corp["count"] == 0
        assert "representative (declared, no registered corpus)" in ic_no_corp["line"]

        # 2. representative with per_input + corpus_sha256, no assertion -> not counted, prints no assertion
        decl_no_assert = copy.deepcopy(decl)
        decl_no_assert["cell_plan"][0]["pooling_rule"] = "per_input"
        decl_no_assert["cell_plan"][0]["corpus_sha256"] = "b" * 64
        decl_no_assert["cell_plan"][0]["input_class"] = "representative"
        ic_no_assert = _build_input_classes_section(
            declaration=decl_no_assert, cells=[{"cell_id": cid, "verdict": "pass"}]
        )
        assert ic_no_assert["count"] == 0
        assert "representative (declared, no assertion)" in ic_no_assert["line"]

        # 3. representative with corpus + assertion -> counted and renders asserter/role/covers/not_covers
        decl_full = copy.deepcopy(decl_no_assert)
        decl_full["cell_plan"][0]["input_assertion"] = {
            "asserter": "Prof. Domain",
            "role": "domain_expert",
            "covers": "CASP15 targets",
            "not_covers": "cyclic peptides",
        }
        ic_full = _build_input_classes_section(
            declaration=decl_full, cells=[{"cell_id": cid, "verdict": "pass"}]
        )
        assert ic_full["count"] == 1
        assert ic_full["representative_cells"][0]["asserter"] == "Prof. Domain"
        assert ic_full["representative_cells"][0]["role"] == "domain_expert"
        assert ic_full["representative_cells"][0]["covers"] == "CASP15 targets"
        assert ic_full["representative_cells"][0]["not_covers"] == "cyclic peptides"

        # Render via MD & HTML cleanly without ReportLintError
        syn = {k: v for k, v in base_rep.items() if k != "badge"}
        syn["input_classes"] = ic_full
        h2 = hashlib.sha256(canonical_report_bytes(syn)).hexdigest()
        t1 = render_t1(syn, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(syn, h1)
        syn["badge"] = {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
        md_out = render_report_markdown(syn)
        html_out = render_report_html(syn)
        for text in (md_out, html_out):
            assert "Prof. Domain" in text
            assert "domain_expert" in text
            assert "CASP15 targets" in text
            assert "cyclic peptides" in text
            assert "knob_setting" not in text


class TestStage5ReportBadgeOverhaul:
    """Debt #4153 Stage 5: badge grouping, T2 traceability, lint scope, exploratory counts."""

    def test_author_prose_bare_parity_and_valid_passes_renders(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        mutated = json.loads(json.dumps(rep))
        if mutated.get("uses"):
            mutated["uses"][0]["purpose"] = "Check encoder parity with PyTorch"
        mutated["what_this_run_can_and_cannot_establish"] = {
            "can_establish": ["VALID encoder outputs PASSES smoke checks"],
            "cannot_establish": ["Unmeasured production shapes"],
        }
        disc = mutated.get("discrepancies")
        if isinstance(disc, dict):
            disc = dict(disc)
            disc["entries"] = [
                {
                    "id": "D-author",
                    "kind": "declared_deviation",
                    "we_follow": "reference",
                    "measured": False,
                    "reason": "Check encoder parity with PyTorch; result is VALID",
                    "linked_cell_ids": [],
                    "cell_verdicts": {},
                }
            ]
            mutated["discrepancies"] = disc
        ss = mutated.get("shared_stages")
        if isinstance(ss, dict):
            ss = dict(ss)
            ss["statement"] = "Shared tokenizer parity with PyTorch is VALID for this smoke run"
            mutated["shared_stages"] = ss
        mutated = _recompute_badge(mutated)
        md = render_report_markdown(mutated)
        html_doc = render_report_html(mutated)
        assert "Check encoder parity with PyTorch" in md
        assert "VALID encoder outputs PASSES smoke checks" in md
        assert "Check encoder parity with PyTorch" in html_doc
        assert "VALID encoder outputs PASSES smoke checks" in html_doc

    def test_t2_traceability_sections_and_html_parity(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        for heading in (
            "## Discrepancies",
            "## Tolerances & Thresholds",
            "## Waivers & Not-Covered Cells",
            "## Amendments & Dual-Display Lineage",
            "## Staleness & Environment Diff",
            "## Audit & T3 Bundle Member Verification",
        ):
            assert heading in md
        for heading in (
            "Discrepancies",
            "Tolerances &amp; Thresholds",
            "Waivers &amp; Not-Covered Cells",
            "Amendments &amp; Dual-Display Lineage",
            "Staleness &amp; Environment Diff",
            "Audit &amp; T3 Bundle Member Verification",
        ):
            assert heading in html_doc
        assert "tolerance_ref" in md and "tolerance_ref" in html_doc
        assert "evidence_run_ids" in md and "evidence_run_ids" in html_doc
        assert "discrepancy_ids" in md and "discrepancy_ids" in html_doc
        assert "waiver_id" in md and "waiver_id" in html_doc
        assert "max_abs_diff=" in md and "max_abs_diff=" in html_doc
        assert "consistency_flags=" in md and "consistency_flags=" in html_doc
        assert "<details>" in html_doc
        assert "Verdict & Clauses:" in md
        assert "Provenance &amp; Contract Metadata:" in html_doc

    def test_exploratory_inputs_excluded_from_input_class_counts(self) -> None:
        from bathos.parity.report import _build_input_classes_section

        plan = []
        cells = []
        for idx, exploratory in enumerate((False, True)):
            pc = {
                "component_id": "model",
                "use_id": "score-main",
                "knob_setting": {"idx": idx},
                "axis_value": {"case": f"c{idx}"},
                "data_tier": "toy",
                "pairing": "fixture",
                "pooling_rule": "all_runs",
                "input_class": "exemplar",
                "exploratory": exploratory,
            }
            plan.append(pc)
            cid = compute_cell_id(
                pc["component_id"],
                pc["use_id"],
                pc["knob_setting"],
                pc["axis_value"],
                pc["data_tier"],
                pc["pairing"],
            )
            cells.append({"cell_id": cid, "verdict": "pass", "exploratory": exploratory})
        ic = _build_input_classes_section(declaration={"cell_plan": plan}, cells=cells)
        assert ic["count"] == 1
        assert ic["counted_classes"] == ["exemplar"]
        assert "exemplar: inspected cases" in ic["line"]

    def test_declared_deviations_not_duplicated_when_split_token_present(self) -> None:
        from bathos.parity.badge import render_t1

        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "toy",
                "mode": "confirmatory",
            },
            "tool": {"name": "aminx", "revision": "1234567890ab"},
            "references": [],
            "cells": [],
            "cell_counts": {
                "declared_deviations": 2,
                "deviations_by_category": {"defect": 1, "policy": 1, "mixed": 0},
                "deviation_inputs_affected": 2,
                "deviation_inputs_total": 3,
            },
            "clauses": [
                {
                    "kinds": ["within_tolerance"],
                    "passing": 1,
                    "required": 1,
                    "axes": {
                        "result": {"value": "PASSES"},
                        "coverage": {"value": "full"},
                        "assurance": {"value": "gated"},
                        "freshness": {"value": "current"},
                        "registration": {"value": "prospective"},
                    },
                }
            ],
            "gates": [],
        }
        t1 = render_t1(body, "a" * 64)
        assert "deviations: defect 1, policy 1 (2 of 3 inputs)" in t1
        assert "declared deviations (2)" not in t1

    def test_clean_badge_keeps_provenance_out_of_risk_group(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        clean = json.loads(json.dumps(rep))
        clean["parity_metadata"]["has_owner_stated_tolerance"] = False
        clean["parity_metadata"]["registry_unverified"] = False
        for cell in clean["cells"]:
            cell["flags"] = [f for f in (cell.get("flags") or []) if f != "registry_unverified"]
        # hand-built evidence runs record no editable checkout, which is a risk flag of its own
        assert clean["implementation_revision"]["commit_source"] == "run_script_checkout"
        clean["implementation_revision"]["commit_source"] = "implementation_checkout"
        clean = _recompute_badge(clean)
        t1 = clean["badge"]["t1"]
        groups = split_t1_groups(t1)
        assert groups["risk"] == []
        assert groups["provenance"]
        assert any(tok.startswith("layer ") for tok in groups["provenance"])
        assert (
            validate_badge(
                clean["badge"]["t0"], t1, {k: v for k, v in clean.items() if k != "badge"}
            )
            == []
        )

        md = render_report_markdown(clean)
        html_doc = render_report_html(clean)
        md_prov = next(
            line
            for line in md.splitlines()
            if line.startswith("  - **Provenance & Contract Metadata:**")
        )
        assert "layer model" in md_prov
        assert "—" not in md_prov.split(":**", 1)[1]
        md_risk_lines = [line for line in md.splitlines() if "Risk / Caveat Flags:" in line]
        assert md_risk_lines == [] or all(
            line.split(":**", 1)[1].strip() in {"", "—"} for line in md_risk_lines
        )
        assert "layer model" not in "".join(md_risk_lines)

        assert "Provenance &amp; Contract Metadata:" in html_doc
        html_prov = html_doc.split("Provenance &amp; Contract Metadata:</strong> ", 1)[1].split(
            "</div>", 1
        )[0]
        assert "layer model" in html_prov
        assert html_prov.strip() != "—"
        if "Risk / Caveat Flags:" in html_doc:
            html_risk = html_doc.split("Risk / Caveat Flags:</strong> ", 1)[1].split("</div>", 1)[0]
            assert html_risk.strip() in {"", "—"}
            assert "layer model" not in html_risk
        else:
            assert "Risk / Caveat Flags:" not in html_doc

    def test_t2_html_escapes_script_in_discrepancy_tolerance_and_waiver(
        self, tmp_path: Path
    ) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        payload = "<script>alert(1)</script>"
        xss_rep = json.loads(json.dumps(rep))
        disc = dict(xss_rep.get("discrepancies") or {})
        disc["entries"] = [
            {
                "id": "D-xss",
                "kind": "declared_deviation",
                "we_follow": "reference",
                "measured": False,
                "reason": payload,
                "linked_cell_ids": [],
                "cell_verdicts": {},
            }
        ]
        xss_rep["discrepancies"] = disc
        tols = [dict(t) for t in (xss_rep.get("tolerances") or [])]
        assert tols
        tols[0]["basis"] = payload
        xss_rep["tolerances"] = tols
        xss_rep["waivers"] = [
            {
                "id": "W-xss",
                "reason_code": "out_of_scope",
                "reason_text": payload,
                "judgement_id": "jdg_xss",
            }
        ]
        xss_rep = _recompute_badge(xss_rep)
        html_doc = render_report_html(xss_rep)
        assert "<details>" in html_doc
        details = html_doc.split("<details>", 1)[1]
        assert payload not in html_doc
        assert payload not in details
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in details
        waiver_details = html_doc.split("Waivers &amp; Not-Covered Cells", 1)[1]
        assert payload not in waiver_details
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in waiver_details

    def test_t3_summary_counts_and_displays_metadata_only(self, tmp_path: Path) -> None:
        from bathos.parity.report import _summarize_t3_members

        summary = _summarize_t3_members(
            {
                "declarations": [{"sha256": "a" * 64, "status": "present"}],
                "metric_artifacts": [
                    {
                        "use_id": "score-main",
                        "sha256": "b" * 64,
                        "status": "metadata_only",
                    }
                ],
                "inputs": [{"sha256": "c" * 64, "status": "absent"}],
                "arrays": [{"sha256": "d" * 64, "status": "withheld", "reason": "portable"}],
            }
        )
        assert summary["present"] == 1
        assert summary["absent"] == 1
        assert summary["withheld"] == 1
        assert summary["metadata_only"] == 1
        assert any(m.get("status") == "metadata_only" for m in summary["members"])

        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        t3_manifest = {
            "declarations": [{"sha256": "a" * 64, "status": "present"}],
            "metric_artifacts": [
                {
                    "use_id": "score-main",
                    "sha256": "b" * 64,
                    "status": "metadata_only",
                }
            ],
            "inputs": [{"sha256": "c" * 64, "status": "absent"}],
            "arrays": [{"sha256": "d" * 64, "status": "withheld", "reason": "portable"}],
        }
        md = render_report_markdown(rep, t3_manifest=t3_manifest)
        html_doc = render_report_html(rep, t3_manifest=t3_manifest)
        assert "metadata_only=1" in md
        assert "metadata_only=1" in html_doc
        t3_line = next(line for line in md.splitlines() if line.startswith("- **T3 members:**"))
        assert "present=" in t3_line
        assert "absent=" in t3_line
        assert "withheld=" in t3_line
        assert "metadata_only=1" in t3_line

    def test_t2_waiver_renders_reason_text_in_markdown_and_html(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        mutated = json.loads(json.dumps(rep))
        mutated["waivers"] = [
            {
                "judgement_id": "jdg_reason_text",
                "reason_code": "out_of_scope",
                "reason_text": "canonical checkpoint only",
                "cell_selector": "cell:deadbeefdeadbeef",
            }
        ]
        mutated = _recompute_badge(mutated)
        md = render_report_markdown(mutated)
        html_doc = render_report_html(mutated)
        assert "canonical checkpoint only" in md
        assert "out_of_scope" in md
        assert "canonical checkpoint only" in html_doc
        assert "out_of_scope" in html_doc
        details = html_doc.split("<details>", 1)[1]
        assert "canonical checkpoint only" in details

    def test_cell_matrix_resolves_mapping_and_knob_waiver_selectors(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        mutated = json.loads(json.dumps(rep))
        cell = dict(mutated["cells"][0])
        cell.pop("waiver_id", None)
        cell.pop("waiver_ids", None)
        cell["verdict"] = "waived"
        mutated["cells"] = [cell]
        mutated["waived_cells"] = [cell]
        knob_setting = cell.get("knob_setting") or {}
        knob_name = next(iter(knob_setting), "score")
        mutated["waivers"] = [
            {
                "judgement_id": "jdg_map_waiver",
                "reason_code": "out_of_scope",
                "reason_text": "mapping selector waiver",
                "cell_selector": {
                    "component_id": cell["component_id"],
                    "use_id": cell["use_id"],
                    "knob_setting": dict(knob_setting) if knob_setting else {knob_name: True},
                },
            }
        ]
        if not knob_setting:
            cell["knob_setting"] = {knob_name: True}
            mutated["cells"] = [cell]
            mutated["waived_cells"] = [cell]
        mutated = _recompute_badge(mutated)
        md = render_report_markdown(mutated)
        html_doc = render_report_html(mutated)
        matrix_row = next(
            line for line in md.splitlines() if line.startswith(f"| `{cell['cell_id']}`")
        )
        assert "jdg_map_waiver" in matrix_row
        assert "jdg_map_waiver" in html_doc
        assert matrix_row.rstrip().endswith("|")
        assert "—" not in matrix_row.split("|")[-2]

        knob_mut = json.loads(json.dumps(mutated))
        knob_cell = dict(knob_mut["cells"][0])
        knob_cell["knob_setting"] = {knob_name: knob_setting.get(knob_name, True)}
        knob_mut["cells"] = [knob_cell]
        knob_mut["waived_cells"] = [knob_cell]
        knob_mut["waivers"] = [
            {
                "judgement_id": "jdg_knob_waiver",
                "reason_code": "out_of_scope",
                "reason_text": "knob selector waiver",
                "cell_selector": f"knob:{knob_name}",
            }
        ]
        knob_mut = _recompute_badge(knob_mut)
        knob_md = render_report_markdown(knob_mut)
        knob_row = next(
            line for line in knob_md.splitlines() if line.startswith(f"| `{knob_cell['cell_id']}`")
        )
        assert "jdg_knob_waiver" in knob_row
        assert "—" not in knob_row.split("|")[-2]

    def test_t3_summary_counts_grade_runs(self) -> None:
        from bathos.parity.report import _summarize_t3_members

        summary = _summarize_t3_members(
            {
                "declarations": [{"sha256": "a" * 64, "status": "present"}],
                "grade_runs": [{"run_id": "grade-run-1", "status": "present"}],
                "inputs": [{"sha256": "c" * 64, "status": "absent"}],
            }
        )
        assert summary["present"] == 2
        assert summary["absent"] == 1
        assert any(m.get("section") == "grade_runs" for m in summary["members"])

    def test_build_parity_report_does_not_embed_t3_members_in_t2(self, tmp_path: Path) -> None:
        decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
        _, rep = build_parity_report(
            res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
        )
        assert "t3_members" not in rep
        body = {k: v for k, v in rep.items() if k != "badge"}
        assert "t3_members" not in body
        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert "T3 member verification: not computed" in md
        assert f"- **T3 bundle:** `{rep['bundle_sha256']}`" in md
        assert "T3 member verification: not computed" in html_doc
        assert f"**T3 bundle:** `{rep['bundle_sha256']}`" in html_doc
