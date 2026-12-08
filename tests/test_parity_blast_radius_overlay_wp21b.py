"""Tests for WP21b: blast-radius propagation overlay hook (Spec 261123 §7.5, §12.2 WP21b)."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import bathos.parity.grader as grader_mod
from bathos.blast_radius import (
    BlastRadiusRecord,
    append_ledger_record,
    assess_blast_radius,
    clear_blast_radius_flag,
    flag_blast_radius,
)
from bathos.catalog import init_catalog, write_run
from bathos.parity.blast_radius_overlay import (
    apply_blast_radius_to_cell,
    install_blast_radius_overlay,
    make_blast_radius_context_hook,
    make_blast_radius_overlay_hook,
    uninstall_blast_radius_overlay,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import PortableReplayContext, grade_parity_record
from bathos.parity.grader_core import GradeContext
from bathos.parity.schema import compute_cell_id
from bathos.schema import Run
from bathos.supersession import add_supersession_edge
from bathos.validity import ValidityResult
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed, render_test_declaration


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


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


def _sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "model.py").write_text("def f(): return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "model.py"], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    decl_path = repo / "demo.parity.bth.toml"
    raw = render_test_declaration("wp21b-demo-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    decl_path.write_text(raw, encoding="utf-8")
    return repo, store, cat, decl_path, tomllib.loads(raw)


def _anchored(
    decl_path: Path, run_id: str, *, timestamp: datetime | None = None, outcome: str = "pass"
) -> Run:
    return Run(
        project_slug="demo",
        command="bth run model.py",
        argv=["model.py"],
        git_hash="0" * 40,
        git_branch="main",
        git_dirty=False,
        id=run_id,
        exit_code=0,
        status="completed",
        outcome=outcome,
        epistemic_class="confirmatory",
        stage_name="validation",
        env_completeness="complete",
        declaration_blob_sha256=_sha_of(decl_path),
        timestamp=timestamp or datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )


def _write_passing_evidence(
    store: Path,
    cat: Path,
    decl: dict[str, Any],
    run: Run,
    *,
    decl_sha: str | None = None,
) -> None:
    seed_passing_nc(store, cat, "wp21b-demo-v1", decl_sha=decl_sha)
    write_run(run, cat)
    ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    write_cell_evidence(
        store=store,
        record_id="wp21b-demo-v1",
        cell_id=_cell_id(decl),
        run_id=run.id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides(ours_arr, ref_arr),
    )


def test_acceptance_unaffected_record_unchanged_and_verify_passes(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_passing_evidence(
        store, cat, decl, _anchored(decl_path, "run-clean-1"), decl_sha=_sha_of(decl_path)
    )

    hook = make_blast_radius_overlay_hook(cat)
    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell["verdict"] == "pass"
    assert cell["flags"] == []
    assert grade.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"

    verify_grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        verify=True,
        overlay_hooks=(hook,),
    )
    assert verify_grade.verified is True


def test_nc_affected_evidence_run_marks_cell_inconclusive_with_anchor_flag(tmp_path: Path) -> None:
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    run = _anchored(decl_path, "run-affected-1")
    _write_passing_evidence(store, cat, decl, run, decl_sha=_sha_of(decl_path))

    # Flag via real assess_blast_radius(files=...) + flag_blast_radius
    report = assess_blast_radius(catalog_dir=cat, project_root=repo, files=["model.py"])
    assert [m.run_id for m in report.affected] == ["run-affected-1"]
    flag_blast_radius(report, cat)

    hook = make_blast_radius_overlay_hook(cat)
    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell["verdict"] == "inconclusive"
    assert "blast_radius:file:model.py" in cell["flags"]
    assert grade.result["clauses"][0]["axes"]["result"]["value"] == "INCONCLUSIVE"

    # Also verify clearing restores passing verdict
    clear_blast_radius_flag(
        cat,
        "run",
        "run-affected-1",
        reason="verified model.py fix does not alter parity",
        anchor_kind="file",
        anchor_value="model.py",
    )
    grade_cleared = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    cell_cleared = next(c for c in grade_cleared.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell_cleared["verdict"] == "pass"
    assert "blast_radius:file:model.py" not in cell_cleared["flags"]


def test_unverifiable_package_anchor_and_context_hook(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    run = _anchored(decl_path, "run-unv-1")
    _write_passing_evidence(store, cat, decl, run, decl_sha=_sha_of(decl_path))

    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-unv-1",
            to_state="unverifiable",
            from_state="clean",
            anchor_kind="package",
            anchor_value="denxity@1.0.0",
            match_reason="package anchor unverifiable",
        ),
        cat,
    )

    ctx_hook = make_blast_radius_context_hook(cat)
    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        context_hooks=(ctx_hook,),
    )
    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell["verdict"] == "inconclusive"
    assert "blast_radius:package:denxity@1.0.0" in cell["flags"]


def test_fail_precedence_preserved_when_evidence_run_flagged(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    seed_passing_nc(store, cat, "wp21b-demo-v1", decl_sha=_sha_of(decl_path))
    run = _anchored(decl_path, "run-fail-flagged")
    write_run(run, cat)
    ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
    ref_arr = {"scores": np.array([1.0, 99.0], dtype=np.float32)}
    write_cell_evidence(
        store=store,
        record_id="wp21b-demo-v1",
        cell_id=_cell_id(decl),
        run_id=run.id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides(ours_arr, ref_arr),
    )
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-fail-flagged",
            to_state="unverifiable",
            from_state="clean",
            anchor_kind="registry",
            anchor_value="reg-42",
            match_reason="registry anchor",
        ),
        cat,
    )

    hook = make_blast_radius_overlay_hook(cat)
    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert cell["verdict"] == "fail"
    assert "blast_radius:registry:reg-42" in cell["flags"]

    # Direct helper check on synthetic fail cell with affected anchor
    direct_cell = {
        "cell_id": "c1",
        "verdict": "fail",
        "evidence_run_ids": ["run-fail-flagged"],
        "flags": [],
        "overlays": [],
    }
    apply_blast_radius_to_cell(direct_cell, decl, catalog_dir=cat)
    assert direct_cell["verdict"] == "fail"
    assert "blast_radius:registry:reg-42" in direct_cell["flags"]


def test_superseded_flagged_run_does_not_taint_successor_and_install_hook(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    r1 = _anchored(decl_path, "run-old-bad", timestamp=datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    r2 = _anchored(decl_path, "run-new-good", timestamp=datetime(2026, 12, 1, 12, 5, tzinfo=UTC))
    _write_passing_evidence(store, cat, decl, r1, decl_sha=_sha_of(decl_path))
    _write_passing_evidence(store, cat, decl, r2, decl_sha=_sha_of(decl_path))

    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-old-bad",
            to_state="affected",
            from_state="clean",
            anchor_kind="commit",
            anchor_value="abc1234",
            match_reason="old run affected",
        ),
        cat,
    )
    add_supersession_edge(
        "run",
        "run-old-bad",
        "run",
        "run-new-good",
        "re-run after fix",
        catalog_dir=cat,
    )

    orig_hooks = list(grader_mod._REGISTERED_OVERLAY_HOOKS)
    hook = None
    try:
        hook = install_blast_radius_overlay(cat)
        grade = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-12-01T12:30:00Z",
            track_run=False,
        )
        cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
        assert cell["verdict"] == "pass"
        assert not any(f.startswith("blast_radius:") for f in cell["flags"])
    finally:
        if hook is not None:
            uninstall_blast_radius_overlay(hook)
        grader_mod._REGISTERED_OVERLAY_HOOKS[:] = orig_hooks


def test_multi_anchor_concurrent_and_dependency_range_clear_isolation(tmp_path: Path) -> None:
    """Clearing dependency_range or Anchor A must never suppress active Anchor B (P0-5)."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    run = _anchored(decl_path, "run-multi-1")
    _write_passing_evidence(store, cat, decl, run, decl_sha=_sha_of(decl_path))

    # Flag two distinct anchors concurrently
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-multi-1",
            to_state="affected",
            from_state="clean",
            anchor_kind="file",
            anchor_value="model.py",
            match_reason="bug in model.py",
            amended_at="2026-12-01T12:10:00+00:00",
        ),
        cat,
    )
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-multi-1",
            to_state="affected",
            from_state="affected",
            anchor_kind="commit",
            anchor_value="deadbeef1234",
            match_reason="bug in commit deadbeef1234",
            amended_at="2026-12-01T12:11:00+00:00",
        ),
        cat,
    )
    # Later dependency_range exemption clear MUST NOT clear file or commit anchors
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-multi-1",
            to_state="cleared",
            from_state="affected",
            anchor_kind="dependency_range",
            anchor_value="DEP-001@r1",
            reason="per-revision exemption",
            amended_at="2026-12-01T12:12:00+00:00",
        ),
        cat,
    )

    hook = make_blast_radius_overlay_hook(cat)
    g1 = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    c1 = next(c for c in g1.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert c1["verdict"] == "inconclusive"
    assert "blast_radius:file:model.py" in c1["flags"]
    assert "blast_radius:commit:deadbeef1234" in c1["flags"]

    # Clearing Anchor A (file:model.py) MUST NOT suppress Anchor B (commit:deadbeef1234)
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-multi-1",
            to_state="cleared",
            from_state="affected",
            anchor_kind="file",
            anchor_value="model.py",
            reason="file anchor verified clean",
            amended_at="2026-12-01T12:13:00+00:00",
        ),
        cat,
    )
    g2 = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    c2 = next(c for c in g2.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert c2["verdict"] == "inconclusive"
    assert "blast_radius:file:model.py" not in c2["flags"]
    assert "blast_radius:commit:deadbeef1234" in c2["flags"]

    # Clearing Anchor B restores passing verdict
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-multi-1",
            to_state="cleared",
            from_state="affected",
            anchor_kind="commit",
            anchor_value="deadbeef1234",
            reason="commit anchor verified clean",
            amended_at="2026-12-01T12:14:00+00:00",
        ),
        cat,
    )
    g3 = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-12-01T12:30:00Z",
        track_run=False,
        overlay_hooks=(hook,),
    )
    c3 = next(c for c in g3.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert c3["verdict"] == "pass"
    assert not any(f.startswith("blast_radius:") for f in c3["flags"])


def test_ordering_other_version_does_not_hide_affected_hidden_candidate(tmp_path: Path) -> None:
    """ordering_other_version on a not_run cell must not suppress an affected hidden run (P0-5)."""
    _repo, _store, cat, _decl_path, decl = _workspace(tmp_path)
    init_catalog(cat)
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-other-affected",
            to_state="affected",
            from_state="clean",
            anchor_kind="file",
            anchor_value="model.py",
            match_reason="affected run on other version",
        ),
        cat,
    )
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id="run-other-unverifiable",
            to_state="unverifiable",
            from_state="clean",
            anchor_kind="package",
            anchor_value="pkg@1.0",
            match_reason="unverifiable run on other version",
        ),
        cat,
    )

    cell_affected: dict[str, Any] = {
        "cell_id": "c1",
        "verdict": "not_run",
        "run_verdicts": [],
        "evidence_run_ids": ["run-other-affected"],
        "flags": ["ordering_other_version"],
        "overlays": [],
    }
    apply_blast_radius_to_cell(cell_affected, decl, catalog_dir=cat)
    assert cell_affected["verdict"] == "inconclusive"
    assert "blast_radius:file:model.py" in cell_affected["flags"]

    # Negative control: unverifiable (non-hidden) run on ordering_other_version not_run stays not_run
    cell_unv: dict[str, Any] = {
        "cell_id": "c2",
        "verdict": "not_run",
        "run_verdicts": [],
        "evidence_run_ids": ["run-other-unverifiable"],
        "flags": ["ordering_other_version"],
        "overlays": [],
    }
    apply_blast_radius_to_cell(cell_unv, decl, catalog_dir=cat)
    assert cell_unv["verdict"] == "not_run"
    assert not any(f.startswith("blast_radius:") for f in cell_unv["flags"])


def test_context_catalog_dir_validity_by_id_portable_and_nc_aux_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Respect context.catalog_dir, validity_by_id/portable_context, and NC/aux runs (P0-5)."""
    from types import SimpleNamespace

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    other_cat = tmp_path / "other_empty_catalog"
    init_catalog(other_cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(other_cat))

    declare_parity_record(decl_path, parity_store=store)
    run = _anchored(decl_path, "run-ctx-1")
    _write_passing_evidence(store, cat, decl, run, decl_sha=_sha_of(decl_path))

    # Flag the G23 NC run (not the cell's main evidence run!)
    nc_rid = "nc-wp21b-demo-v1-score-main"
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id=nc_rid,
            to_state="affected",
            from_state="clean",
            anchor_kind="commit",
            anchor_value="ncbad123",
            match_reason="NC run affected",
        ),
        cat,
    )

    # Hook created with catalog_dir=None must honor context.catalog_dir (not BTH_CATALOG_DIR)
    hook = make_blast_radius_context_hook(None)
    ctx = SimpleNamespace(
        record_id="wp21b-demo-v1",
        store_root=store,
        ledger_high_water_mark=None,
        ledger_entries=(),
        runs_by_id={},
        catalog_dir=cat,
        nc_run_ids_by_use={"score-main": [nc_rid]},
    )
    cell: dict[str, Any] = {
        "cell_id": _cell_id(decl),
        "use_id": "score-main",
        "verdict": "pass",
        "run_verdicts": [{"run_id": "run-ctx-1"}],
        "evidence_run_ids": ["run-ctx-1"],
        "flags": [],
        "overlays": [],
    }
    hook(cell, decl, ctx)  # type: ignore[arg-type]
    assert cell["verdict"] == "inconclusive"
    assert "blast_radius:commit:ncbad123" in cell["flags"]

    # Portable clean-shell context with no live catalog uses validity_by_id
    portable_ctx = PortableReplayContext(
        project_slug="demo",
        validity_by_id={
            "run-port-affected": ValidityResult(
                run_id="run-port-affected",
                state="affected",
                reason="flagged in blast radius ledger",
                replacement_id=None,
                version_source="recorded",
                evidence_tier="confirmatory",
                is_hidden=True,
            )
        },
    )
    ctx_portable = SimpleNamespace(
        record_id="wp21b-demo-v1",
        store_root=store,
        ledger_high_water_mark=None,
        ledger_entries=(),
        runs_by_id={},
        catalog_dir=None,
        portable_context=portable_ctx,
        validity_by_id=portable_ctx.validity_by_id,
    )
    cell_portable: dict[str, Any] = {
        "cell_id": "c-port",
        "use_id": "score-main",
        "verdict": "not_run",
        "run_verdicts": [],
        "evidence_run_ids": ["run-port-affected"],
        "flags": ["ordering_other_version"],
        "overlays": [],
    }
    hook(cell_portable, decl, ctx_portable)  # type: ignore[arg-type]
    assert cell_portable["verdict"] == "inconclusive"
    assert any(f.startswith("blast_radius:") for f in cell_portable["flags"])

    # Standard GradeContext without optional attributes still works with explicit catalog_dir
    plain_ctx = GradeContext(
        record_id="wp21b-demo-v1",
        store_root=store,
        ledger_high_water_mark=None,
        ledger_entries=(),
    )
    cell_aux: dict[str, Any] = {
        "cell_id": "c-aux",
        "use_id": "score-main",
        "verdict": "pass",
        "run_verdicts": [{"run_id": "run-ctx-1"}],
        "evidence_run_ids": ["run-ctx-1"],
        "auxiliary_run_ids": [nc_rid],
        "flags": [],
        "overlays": [],
    }
    apply_blast_radius_to_cell(cell_aux, decl, catalog_dir=cat, context=plain_ctx)
    assert cell_aux["verdict"] == "inconclusive"
    assert "blast_radius:commit:ncbad123" in cell_aux["flags"]
