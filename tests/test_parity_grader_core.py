"""Tests for WP05a grader core: context hooks, ordering (G03), code G05, judgement G16, assumptions G20.

Narrow tests only. Fixtures mirror ``tests/test_parity_grader.py`` (a store, a declaration, a ledger
and one anchored run per cell).
"""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, read_runs, write_run
from bathos.errors import ParityVerifyError
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_core import GradeContext
from bathos.parity.schema import compute_cell_id, render_declaration_scaffold
from bathos.schema import Run
from tests._parity_compared_calls import both_sides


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


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path, dict[str, Any]]:
    """Declare-ready workspace: a project slug, a store, a catalog and an upstream_live declaration."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    decl_path = repo / "demo.parity.bth.toml"
    raw = render_declaration_scaffold("demo-record-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "0000000000000000000000000000000000000000000000000000000000000000", producer_run_id = "run_0000", upstream_commit = "0000000000000000000000000000000000000000" }',
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/example/upstream", commit = "{"a" * 40}" }}',
    )
    decl_path.write_text(raw, encoding="utf-8")
    return repo, store, cat, decl_path, tomllib.loads(raw)


def _write_good_evidence(store: Path, cat: Path, decl: dict[str, Any], run_id: str, *, run: Run | None = None) -> None:
    """One passing cell-evidence manifest for the declaration's first cell, from a run row."""
    write_run(
        run
        or Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            id=run_id,
            exit_code=0,
            status="completed",
            outcome="pass",
            epistemic_class="confirmatory",
        ),
        cat,
    )
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run_id,
        ours_arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
        reference_arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
        input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
        compared_calls=both_sides(),
    )


def test_pre_existing_overlay_hook_with_old_signature_still_runs(tmp_path: Path) -> None:
    """An overlay hook with the two-argument signature runs unchanged next to a context hook."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_good_evidence(store, cat, decl, "run-old-hook")

    seen: list[tuple[str, str]] = []

    def old_hook(cell: dict[str, Any], declaration: dict[str, Any]) -> list[str]:
        seen.append((str(cell["cell_id"]), str(declaration["parity"]["record_id"])))
        return ["stale(old-hook)"]

    contexts: list[GradeContext] = []

    def ctx_hook(_cell: dict[str, Any], _declaration: dict[str, Any], context: GradeContext) -> list[str]:
        contexts.append(context)
        return []

    grade = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-11-30T12:00:00Z",
        track_run=False,
        overlay_hooks=(old_hook,),
        context_hooks=(ctx_hook,),
    )

    assert seen == [(_cell_id(decl), "demo-record-v1")]
    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert "stale(old-hook)" in cell["overlays"]
    assert contexts, "the context hook must run"
    ctx = contexts[0]
    assert ctx.record_id == "demo-record-v1"
    assert Path(ctx.store_root) == store.resolve() or Path(ctx.store_root) == store
    assert "run-old-hook" in ctx.runs_by_id
    # Both hook identities are recorded, old first.
    ids = grade.result["grade_inputs"]["overlay_hooks"]
    assert ids[0].endswith("old_hook") and ids[1].endswith("ctx_hook")
    assert read_runs(cat)  # the catalog is still readable after the grade


def test_g20_unprobed_load_bearing_assumption_marks_cells_and_counts_on_badge(tmp_path: Path) -> None:
    """NC G20: an unprobed load-bearing assumption gives citing cells rests_on_unprobed and the count."""
    from bathos.parity.badge import _qualifiers

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    raw = decl_path.read_text(encoding="utf-8")
    decl_path.write_text(
        raw
        + "\n[[assumption]]\n"
        + 'id = "AS-1"\n'
        + 'text = "Residues are presented in the same order on both sides"\n'
        + "load_bearing = true\n"
        + 'status = "unprobed"\n'
        + 'probe = "Compare residue identifiers of both sides parsed inputs"\n',
        encoding="utf-8",
    )
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    _write_good_evidence(store, cat, decl, "run-g20")

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert "rests_on_unprobed:AS-1" in cell["overlays"]
    assert grade.result["cell_counts"]["unprobed_assumptions"] == 1
    quals = _qualifiers({"cells": grade.result["cells"], "cell_counts": grade.result["cell_counts"]})
    assert "unprobed assumptions (1)" in quals


def test_g20_probed_assumptions_add_no_overlay_and_no_count(tmp_path: Path) -> None:
    """A probed assumption carries no overlay and leaves the count out of the result."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    raw = decl_path.read_text(encoding="utf-8")
    decl_path.write_text(
        raw
        + "\n[[assumption]]\n"
        + 'id = "AS-1"\n'
        + 'text = "Residues are presented in the same order on both sides"\n'
        + "load_bearing = true\n"
        + 'status = "probed"\n'
        + 'evidence = "run:run-probe"\n',
        encoding="utf-8",
    )
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    _write_good_evidence(store, cat, decl, "run-probed")

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = next(c for c in grade.result["cells"] if c["cell_id"] == _cell_id(decl))
    assert not any(o.startswith("rests_on_unprobed") for o in cell["overlays"])
    assert "unprobed_assumptions" not in grade.result["cell_counts"]


def _declare_other_record(repo: Path, store: Path, name: str) -> None:
    """Append a ledger entry for a second record. Its file is not the graded declaration."""
    raw = render_declaration_scaffold(name).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "0000000000000000000000000000000000000000000000000000000000000000", producer_run_id = "run_0000", upstream_commit = "0000000000000000000000000000000000000000" }',
        'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/example/upstream", commit = "{"b" * 40}" }}',
    )
    path = repo / f"{name}.parity.bth.toml"
    path.write_text(raw, encoding="utf-8")
    declare_parity_record(path, parity_store=store)


def test_verify_reproduces_bytes_after_a_later_ledger_append(tmp_path: Path) -> None:
    """A ledger append past the recorded high-water mark does not change what --verify reproduces."""
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_good_evidence(store, cat, decl, "run-verify")

    graded = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, as_of="2026-11-30T12:00:00Z", track_run=False
    )
    recorded_mark = graded.result["grade_inputs"]["ledger_high_water_mark"]
    assert recorded_mark is not None

    _declare_other_record(repo, store, "other-record-v1")  # a later ledger entry, past the mark

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
    assert verified.verified is True
    assert verified.result["grade_inputs"]["ledger_high_water_mark"] == recorded_mark


def test_result_without_recorded_mark_is_refused_for_verify(tmp_path: Path) -> None:
    """A result that predates the recorded mark is refused, not replayed against the whole ledger."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_good_evidence(store, cat, decl, "run-old")
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    stored = json.loads(graded.result_path.read_text(encoding="utf-8"))
    del stored["grade_inputs"]["ledger_high_water_mark"]
    graded.result_path.write_text(json.dumps(stored), encoding="utf-8")

    with pytest.raises(ParityVerifyError, match="predates grade_inputs.ledger_high_water_mark"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
