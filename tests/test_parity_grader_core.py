"""Tests for WP05a grader core: context hooks, ordering (G03), confirmatory class (G05), G20 and verify.

Narrow tests only. Fixtures mirror ``tests/test_parity_grader.py``: a store, a declaration, a ledger
and one run per cell. A run is anchored by the sha256 of the declaration file it names, so a run
that should be evidence is built with :func:`_anchored` after the declaration is declared.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, read_runs, write_run
from bathos.errors import ParityVerifyError
from bathos.parity.declare import declare_parity_record
from bathos.parity.declare import declare_parity_record as declare_without_seeded_judgements
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.grader_core import GradeContext
from bathos.parity.schema import compute_cell_id
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import (
    SCAFFOLD_USE_JUDGEMENT,
    install_declare_seed,
    render_test_declaration,
    seed_scaffold_judgements,
)


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every declare in this module records the scaffold's judgements, except the G16 controls below."""
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run carries a complete code key, so G06 is not what these tests are about (WP05a part B)."""
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ledger entries carry LEDGER_CLOCK, so the G03 tie rule is tested on explicit timestamps."""
    freeze_ledger_clock(monkeypatch)


#: A timestamp before any declaration this test can make (the ledger's entries are stamped "now").
_LONG_AGO = datetime(2001, 1, 1, tzinfo=UTC)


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
    """Declare-ready workspace: a git repo, a project slug, a store, a catalog and an upstream_live declaration."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo), check=True)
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
    seed_passing_nc(store, cat, "demo-record-v1", "score-main")
    decl_path = repo / "demo.parity.bth.toml"
    raw = render_test_declaration("demo-record-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    decl_path.write_text(raw, encoding="utf-8")
    return repo, store, cat, decl_path, tomllib.loads(raw)


def _anchored(
    decl_path: Path,
    run_id: str,
    *,
    cited_sha: str | None = None,
    timestamp: datetime | None = None,
    epistemic_class: str | None = "confirmatory",
    stage_name: str | None = "validation",
    env_completeness: str | None = "complete",
) -> Run:
    """A passing run row that cites the declaration file's current sha (or *cited_sha*)."""
    kwargs: dict[str, Any] = {}
    if timestamp is not None:
        kwargs["timestamp"] = timestamp
    return Run(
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
        epistemic_class=epistemic_class,
        stage_name=stage_name,
        env_completeness=env_completeness,
        declaration_blob_sha256=cited_sha if cited_sha is not None else _sha_of(decl_path),
        **kwargs,
    )


def _write_evidence(store: Path, cat: Path, decl: dict[str, Any], run: Run) -> None:
    """Store the run row and one passing cell-evidence manifest for the declaration's first cell."""
    write_run(run, cat)
    _oa = np.array([1.0, 2.0], dtype=np.float32)
    _ra = np.array([1.0, 2.0], dtype=np.float32)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run.id,
        ours_arrays={"scores": _oa},
        reference_arrays={"scores": _ra},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": _oa}, {"scores": _ra}),
    )


def _cell(result: dict[str, Any], decl: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in result["cells"] if c["cell_id"] == _cell_id(decl))


def _append_assumption(decl_path: Path, status: str) -> None:
    extra = (
        "\n[[assumption]]\n"
        'id = "AS-1"\n'
        'text = "Residues are presented in the same order on both sides"\n'
        "load_bearing = true\n"
        f'status = "{status}"\n'
    )
    extra += (
        'probe = "Compare residue identifiers of both sides parsed inputs"\n'
        if status == "unprobed"
        else 'evidence = "run:run-probe"\n'
    )
    decl_path.write_text(decl_path.read_text(encoding="utf-8") + extra, encoding="utf-8")


def test_pre_existing_overlay_hook_with_old_signature_still_runs(tmp_path: Path) -> None:
    """An overlay hook with the two-argument signature runs unchanged next to a context hook."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-old-hook"))

    seen: list[tuple[str, str]] = []

    def old_hook(cell: dict[str, Any], declaration: dict[str, Any]) -> list[str]:
        seen.append((str(cell["cell_id"]), str(declaration["parity"]["record_id"])))
        return ["stale(old-hook)"]

    contexts: list[GradeContext] = []

    def ctx_hook(
        _cell: dict[str, Any], _declaration: dict[str, Any], context: GradeContext
    ) -> list[str]:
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
    assert "stale(old-hook)" in _cell(grade.result, decl)["overlays"]
    assert contexts, "the context hook must run"
    ctx = contexts[0]
    assert ctx.record_id == "demo-record-v1"
    assert Path(ctx.store_root) == store.resolve() or Path(ctx.store_root) == store
    assert "run-old-hook" in ctx.runs_by_id
    # Both hook identities are recorded, old first.
    ids = grade.result["grade_inputs"]["overlay_hooks"]
    assert ids[0].endswith("old_hook") and ids[1].endswith("ctx_hook")
    assert read_runs(cat)  # the catalog is still readable after the grade


# --- Registration from the ledger (§3.17.3) ---------------------------------------------------


def test_registration_is_prospective_when_declared_before_runs_with_empty_prior_runs(
    tmp_path: Path,
) -> None:
    """A declaration anchored before any run, with empty prior_runs, grades prospective and the badge omits it."""
    from bathos.parity.badge import _axis_tokens_for_clause

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-prospective"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    axes = grade.result["clauses"][0]["axes"]
    assert axes["registration"]["value"] == "prospective"
    assert axes["registration"]["has_registered_declaration"] is True
    # The badge shows only retrospective and amended; prospective is not a token (§9.3.4).
    tokens = _axis_tokens_for_clause(grade.result["clauses"][0], include_knobs_not_computed=False)
    assert not any(t in ("prospective", "retrospective", "amended") for t in tokens)


def test_registration_is_retrospective_when_first_declaration_carries_prior_runs(
    tmp_path: Path,
) -> None:
    """A first declaration with non-empty prior_runs has no registered declaration: RETROSPECTIVE."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    raw = decl_path.read_text(encoding="utf-8")
    assert "prior_runs = []" in raw
    decl_path.write_text(
        raw.replace("prior_runs = []", 'prior_runs = ["run-before-declare"]'), encoding="utf-8"
    )
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-after-declare"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    axes = grade.result["clauses"][0]["axes"]
    assert axes["registration"]["value"] == "retrospective"
    assert axes["registration"]["has_registered_declaration"] is False


# --- G16: judgement records ----------------------------------------------------------------


def test_g16_missing_judgement_makes_a_passing_cell_inconclusive(tmp_path: Path) -> None:
    """NC G16: a judgement-bearing block with no judgement record gives the cell inconclusive, judgement_missing."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-no-judgement"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "inconclusive"
    assert "judgement_missing" in cell["flags"]


def test_g16_recording_the_judgements_clears_the_flag(tmp_path: Path) -> None:
    """Recording the judgement records for the same blocks lets the same evidence pass."""
    from tests._parity_registry_seed import seed_default_test_registry

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    seed_default_test_registry(store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-with-judgement"))
    before = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert _cell(before.result, decl)["verdict"] == "inconclusive"

    seed_scaffold_judgements(store)
    after = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(after.result, decl)
    assert cell["verdict"] == "pass"
    assert "judgement_missing" not in cell["flags"]


def test_g16_is_presence_only_a_record_of_another_step_still_satisfies_it(tmp_path: Path) -> None:
    """Documents the current G16 check: a judgement record of the wrong step still counts as present.

    G16 requires that a record exists (§3.11.2). step and actor checks belong to validate_recorded_judgement,
    which G16 does not call (see grader_core.judgement_ids_upto). A stricter check would change this test.
    """
    from bathos.parity.judgement import append_judgement
    from tests._parity_registry_seed import seed_default_test_registry

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    seed_default_test_registry(store)
    # The use's judgement id, recorded under a set_tolerance step; the tolerance's record is correct.
    wrong_step = {
        "id": SCAFFOLD_USE_JUDGEMENT,
        "step": "set_tolerance",
        "subject": "use:score-main",
        "choice": "atol = 1e-4",
        "rationale": "A record of another step, under the use's id.",
        "wrong_if": "the record is read as a metric judgement",
        "actor": {
            "kind": "agent",
            "name": "specification-specialist",
            "model": "claude-model-x",
            "session_id": "sess-1",
            "dispatch_id": "dsp_a1b2c3d4e5f60001",
            "agent_id": "agt-1",
        },
        "created_at": "2026-11-30T10:00:00+00:00",
    }
    append_judgement(store, wrong_step, mirror=None)
    seed_scaffold_judgements(store)  # records the tolerance judgement; the use's id already exists
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-presence"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert "judgement_missing" not in cell["flags"]
    assert cell["verdict"] == "pass"


def test_g16_judgement_recorded_after_the_grade_does_not_change_verify(tmp_path: Path) -> None:
    """The judgement high-water mark bounds G16 on replay: a judgement appended later is not read."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-verify-judgement"))
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert _cell(graded.result, decl)["verdict"] == "inconclusive"

    seed_scaffold_judgements(store)  # appended after the grade, past its judgement mark

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
    assert verified.verified is True
    assert _cell(verified.result, decl)["verdict"] == "inconclusive"


def test_g20_unprobed_load_bearing_assumption_marks_cells_and_counts_on_badge(
    tmp_path: Path,
) -> None:
    """NC G20: an unprobed load-bearing assumption gives citing cells rests_on_unprobed and the count."""
    from bathos.parity.badge import _qualifiers

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    _append_assumption(decl_path, "unprobed")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-g20"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    assert "rests_on_unprobed:AS-1" in _cell(grade.result, decl)["overlays"]
    assert grade.result["cell_counts"]["unprobed_assumptions"] == 1
    quals = _qualifiers(
        {"cells": grade.result["cells"], "cell_counts": grade.result["cell_counts"]}
    )
    assert "unprobed assumptions (1)" in quals


def test_g20_probed_assumptions_add_no_overlay_and_no_count(tmp_path: Path) -> None:
    """A probed assumption carries no overlay and leaves the count out of the result."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    _append_assumption(decl_path, "probed")
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-probed"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    assert not any(o.startswith("rests_on_unprobed") for o in _cell(grade.result, decl)["overlays"])
    assert "unprobed_assumptions" not in grade.result["cell_counts"]


def _declare_other_record(repo: Path, store: Path, name: str) -> None:
    """Append a ledger entry for a second record. Its file is not the graded declaration."""
    raw = render_test_declaration(name).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "8c2e4a6f0b1d3e5a7c9b1d3f5e7a9c0b2d4e6f8a" }',
    )
    path = repo / f"{name}.parity.bth.toml"
    path.write_text(raw, encoding="utf-8")
    declare_parity_record(path, parity_store=store)


def test_verify_reproduces_bytes_after_a_later_ledger_append(tmp_path: Path) -> None:
    """A ledger append past the recorded high-water mark does not change what --verify reproduces."""
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-verify"))

    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-11-30T12:00:00Z",
        track_run=False,
    )
    recorded_mark = graded.result["grade_inputs"]["ledger_high_water_mark"]
    assert recorded_mark is not None

    _declare_other_record(repo, store, "other-record-v1")  # a later ledger entry, past the mark

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
    assert verified.verified is True
    assert verified.result["grade_inputs"]["ledger_high_water_mark"] == recorded_mark


def test_verify_stable_when_a_later_declaration_shares_the_pair_identity(tmp_path: Path) -> None:
    """prior_records_on_pair is bounded by the recorded mark: a later record on the same pair does not change verify."""
    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-pair"))
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    assert graded.result["prior_records_on_pair"] == 0

    # Another record with the same implementation repository and comparator (same reference commit).
    raw = render_test_declaration("sibling-record-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    sibling = repo / "sibling.parity.bth.toml"
    sibling.write_text(raw, encoding="utf-8")
    declare_parity_record(sibling, parity_store=store)

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
    assert verified.verified is True
    assert verified.result["prior_records_on_pair"] == 0


def test_result_without_recorded_mark_is_refused_for_verify(tmp_path: Path) -> None:
    """A result that predates the recorded mark is refused, not replayed against the whole ledger."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-old"))
    graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    stored = json.loads(graded.result_path.read_text(encoding="utf-8"))
    del stored["grade_inputs"]["ledger_high_water_mark"]
    graded.result_path.write_text(json.dumps(stored), encoding="utf-8")

    with pytest.raises(ParityVerifyError, match="predates grade_inputs.ledger_high_water_mark"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


# --- G03: ordering on the ledger -------------------------------------------------------------


def test_g03_run_citing_no_ledgered_version_is_not_evidence(tmp_path: Path) -> None:
    """NC G03: a run whose declaration sha matches no ledger entry is not evidence; the cell is not_run."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-unanchored", cited_sha="f" * 64))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "ordering_unanchored" in cell["flags"]


def test_g03_run_started_before_the_version_it_cites_is_not_evidence(tmp_path: Path) -> None:
    """NC G03: a run started before the entry of the version it cites is not evidence; the cell is not_run."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-early", timestamp=_LONG_AGO))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "ordering_before_anchor" in cell["flags"]


def test_g03_later_version_run_is_evidence_for_that_version_not_the_registered_one(
    tmp_path: Path,
) -> None:
    """NC G03: a run citing v2 and started after v2 is evidence for v2, and not for the first declaration."""
    _repo, store, cat, decl_path, _decl = _workspace(tmp_path)
    # Declare with prior_runs so no registered declaration exists, then widen atol in v2 so M is non-empty.
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("prior_runs = []", 'prior_runs = ["prior-0"]'),
        encoding="utf-8",
    )
    from datetime import timedelta

    declare_parity_record(decl_path, parity_store=store)  # v1
    set_ledger_clock(LEDGER_CLOCK + timedelta(hours=1))
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1e-2"), encoding="utf-8"
    )
    declare_parity_record(decl_path, parity_store=store)  # v2, graded below
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-v2", timestamp=LEDGER_CLOCK + timedelta(hours=2)))  # cites v2

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    assert _cell(grade.result, decl)["verdict"] == "pass"
    # The first declaration (v1) is graded on the runs that cite it: this run is not evidence for it.
    first = grade.result["dual_display_result"]
    assert first is not None and first["basis"] == "first_declared"
    assert first["clauses"][0]["axes"]["result"]["value"] == "NO RESULT"


def test_g03_tie_rule_run_starting_at_the_entry_instant_is_evidence(tmp_path: Path) -> None:
    """Tie rule (pinned): a run whose start equals its version's ledger entry time is 'at or after', so evidence."""
    from bathos.parity.ledger import read_entries

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    entry = read_entries(store)[-1]
    assert entry.appended_at == LEDGER_CLOCK.isoformat()  # the ledger stamp is the frozen clock

    _write_evidence(store, cat, decl, _anchored(decl_path, "run-tie", timestamp=LEDGER_CLOCK))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "pass"
    assert "ordering_before_anchor" not in cell["flags"]


def test_g03_run_one_microsecond_before_the_entry_is_not_evidence(tmp_path: Path) -> None:
    """Tie rule (pinned): a run started one microsecond before its version's entry is not evidence."""
    from datetime import timedelta

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    just_before = LEDGER_CLOCK - timedelta(microseconds=1)
    _write_evidence(
        store, cat, decl, _anchored(decl_path, "run-just-before", timestamp=just_before)
    )

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "ordering_before_anchor" in cell["flags"]


def test_g05_non_confirmatory_run_is_not_evidence(tmp_path: Path) -> None:
    """NC G05: an evidence run that is not of confirmatory class is not evidence; the cell is not_run."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(
        store, cat, decl, _anchored(decl_path, "run-explore", epistemic_class="exploratory")
    )

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "non_confirmatory_run" in cell["flags"]


def test_g03_unanchored_run_beside_an_anchored_run_does_not_decide_the_cell(tmp_path: Path) -> None:
    """The cell grades from the anchored run; the unanchored run is dropped and flagged."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-anchored"))
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-stray", cited_sha="e" * 64))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "pass"
    assert [rv["run_id"] for rv in cell["run_verdicts"]] == ["run-anchored"]
    assert "ordering_unanchored" in cell["flags"]


# --- Fix round after review ------------------------------------------------------------------


def _at(hours: int) -> datetime:
    """A run start or ledger stamp *hours* after the frozen ledger clock."""
    return LEDGER_CLOCK + timedelta(hours=hours)


def test_registration_reads_runs_before_the_evidence_run_filter(tmp_path: Path) -> None:
    """Naming only the later run must not hide the earlier result: v2 is not registered (§3.17.3)."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)  # v1 at the frozen clock
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-r1", timestamp=_at(1)))  # cites v1

    set_ledger_clock(_at(2))
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8").replace("atol = 1e-4", "atol = 1e-2"), encoding="utf-8"
    )
    declare_parity_record(decl_path, parity_store=store)  # v2, after r1 (widened tolerance -> M non-empty)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-r2", timestamp=_at(3)))  # cites v2

    unfiltered = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, track_run=False
    )
    filtered = grade_parity_record(
        decl_path, parity_store=store, catalog_dir=cat, evidence_run_ids=["run-r2"], track_run=False
    )

    for grade in (unfiltered, filtered):
        axes = grade.result["clauses"][0]["axes"]
        assert axes["registration"]["value"] != "prospective"
        assert axes["registration"]["has_registered_declaration"] is True
    assert (
        filtered.result["clauses"][0]["axes"]["registration"]
        == unfiltered.result["clauses"][0]["axes"]["registration"]
    )


def test_grade_records_that_registration_reads_evidence_runs_only(tmp_path: Path) -> None:
    """Pilot runs are not enumerated, so the result says what the registered declaration was read from."""
    from bathos.parity.ledger import read_entries

    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-basis"))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    inputs = grade.result["grade_inputs"]
    assert inputs["registration_basis"] == "evidence_runs_only"
    assert inputs["ledger_high_water_hash"] == read_entries(store)[-1].entry_hash


def _graded_then_a_later_entry(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, str]:
    """A graded record with a stored result, plus the id of the next ledger entry (not yet written)."""
    from bathos.parity.ledger import format_entry_id

    repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-bound"))
    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        as_of="2026-11-30T12:00:00Z",
        track_run=False,
    )
    mark = graded.result["grade_inputs"]["ledger_high_water_mark"]
    return repo, store, cat, decl_path, graded.result_path, format_entry_id(int(mark) + 1)


def test_verify_ignores_a_corrupt_entry_appended_after_the_mark(tmp_path: Path) -> None:
    """The integrity check reads the ledger only to the mark: a bad later entry cannot fail the replay."""
    from bathos.parity.ledger import _entry_path

    repo, store, cat, decl_path, _out, next_id = _graded_then_a_later_entry(tmp_path)
    _declare_other_record(repo, store, "other-record-v1")
    _entry_path(store, next_id).write_bytes(b"not a parquet file")

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    assert verified.verified is True


def test_verify_ignores_a_later_pair_sibling_with_a_bad_blob(tmp_path: Path) -> None:
    """A later declaration on the same pair whose blob is unreadable does not fail the replay."""
    repo, store, cat, decl_path, _out, _next_id = _graded_then_a_later_entry(tmp_path)
    raw = render_test_declaration("sibling-record-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    sibling = repo / "sibling.parity.bth.toml"
    sibling.write_text(raw, encoding="utf-8")
    sibling_sha = declare_parity_record(sibling, parity_store=store).declaration_sha256
    blob = store / sibling_sha[:2] / sibling_sha  # the content-addressed declaration blob
    assert blob.is_file()
    blob.write_text("{ corrupt", encoding="utf-8")

    verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)

    assert verified.verified is True


def test_verify_refuses_a_mark_that_is_missing_from_the_ledger(tmp_path: Path) -> None:
    """A recorded mark the ledger no longer holds is an error naming the mark, not a silent shorter read."""
    from bathos.parity.ledger import _entry_path

    _repo, store, cat, decl_path, _out, next_id = _graded_then_a_later_entry(tmp_path)
    mark_id = f"{int(next_id) - 1:0{len(next_id)}d}"
    _entry_path(store, mark_id).unlink()

    with pytest.raises(ParityVerifyError, match=mark_id):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_verify_refuses_a_mark_whose_recorded_hash_differs(tmp_path: Path) -> None:
    """The mark's entry hash is recorded beside its id and checked on verify."""
    _repo, store, cat, decl_path, out, _next_id = _graded_then_a_later_entry(tmp_path)
    stored = json.loads(out.read_text(encoding="utf-8"))
    stored["grade_inputs"]["ledger_high_water_hash"] = "0" * 64
    out.write_text(json.dumps(stored), encoding="utf-8")

    with pytest.raises(ParityVerifyError, match="recorded"):
        grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)


def test_g03_run_citing_another_version_is_flagged_not_silent(tmp_path: Path) -> None:
    """A run that cites v1 while v2 is graded is left out of v2's pooling, and the cell says why."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)  # v1
    v1_sha = _sha_of(decl_path)
    decl_path.write_text(
        decl_path.read_text(encoding="utf-8") + "\n# revision 2\n", encoding="utf-8"
    )
    declare_parity_record(decl_path, parity_store=store)  # v2, graded
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))

    _write_evidence(store, cat, decl, _anchored(decl_path, "run-only-v1", cited_sha=v1_sha))
    only_v1 = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    cell = _cell(only_v1.result, decl)
    assert cell["verdict"] == "not_run"
    assert "ordering_other_version" in cell["flags"]

    _write_evidence(store, cat, decl, _anchored(decl_path, "run-v2"))
    both = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
    cell = _cell(both.result, decl)
    assert cell["verdict"] == "pass"  # a diagnostic flag: the verdict is unchanged
    assert "ordering_other_version" in cell["flags"]
    assert [rv["run_id"] for rv in cell["run_verdicts"]] == ["run-v2"]


def test_dirty_run_dropped_by_g03_does_not_count_toward_dirty_runs(tmp_path: Path) -> None:
    """dirty runs (k) counts evidence runs only: a dirty run that G03 dropped is not one."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    clean = _anchored(decl_path, "run-clean")
    dirty_early = _anchored(decl_path, "run-dirty-early", timestamp=_LONG_AGO)  # dropped by G03
    dirty_early.git_dirty = True
    _write_evidence(store, cat, decl, clean)
    _write_evidence(store, cat, decl, dirty_early)

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    assert grade.result["cell_counts"]["dirty_runs"] == 0
    assert grade.result["dirty_evidence_run_ids"] == []
    by_id = {e["run_id"]: e for e in grade.result["evidence_runs"]}
    assert by_id["run-dirty-early"]["cited_by_counted_cell"] is False


def test_dirty_run_that_passes_g03_still_counts_toward_dirty_runs(tmp_path: Path) -> None:
    """Control for the test above: the same dirty run, anchored in time, is counted."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_parity_record(decl_path, parity_store=store)
    dirty = _anchored(decl_path, "run-dirty-ok")
    dirty.git_dirty = True
    _write_evidence(store, cat, decl, dirty)

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    assert grade.result["cell_counts"]["dirty_runs"] == 1


def test_g16_not_run_cell_stays_not_run_and_carries_the_flag(tmp_path: Path) -> None:
    """Only a pass becomes inconclusive. A cell with no evidence stays not_run (G03 or no run at all)."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    _write_evidence(store, cat, decl, _anchored(decl_path, "run-unanchored", cited_sha="f" * 64))

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "judgement_missing" in cell["flags"]
    assert "ordering_unanchored" in cell["flags"]


def test_g16_cell_with_no_run_at_all_stays_not_run_and_carries_the_flag(tmp_path: Path) -> None:
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "not_run"
    assert "judgement_missing" in cell["flags"]


def test_g16_failing_cell_stays_failing_with_the_flag(tmp_path: Path) -> None:
    """A fail is a measured outcome; a missing judgement does not soften it. The flag is still added."""
    _repo, store, cat, decl_path, decl = _workspace(tmp_path)
    declare_without_seeded_judgements(decl_path, parity_store=store)
    run = _anchored(decl_path, "run-fail")
    write_run(run, cat)
    _oa = np.array([1.0, 2.0], dtype=np.float32)
    _ra = np.array([1.0, 9.0], dtype=np.float32)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=_cell_id(decl),
        run_id=run.id,
        ours_arrays={"scores": _oa},
        reference_arrays={"scores": _ra},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": _oa}, {"scores": _ra}),
    )

    grade = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)

    cell = _cell(grade.result, decl)
    assert cell["verdict"] == "fail"
    assert "judgement_missing" in cell["flags"]


def test_g16_judgement_bearing_set_includes_waivers_with_a_judgement_id() -> None:
    """[[waiver]] carries judgement_id (schema.py waiver block, spec §3.10): a missing record is reported."""
    from bathos.parity.grader_core import judgement_bearing_blocks, missing_judgements

    declaration = {
        "waiver": [
            {"cell_selector": {"component_id": "x"}, "judgement_id": "jdg_present"},
            {"cell_selector": {"component_id": "y"}, "judgement_id": "jdg_absent"},
            {"cell_selector": {"component_id": "z"}},
        ]
    }

    assert judgement_bearing_blocks(declaration) == {
        ("waiver", "0"): "jdg_present",
        ("waiver", "1"): "jdg_absent",
        ("waiver", "2"): None,
    }
    assert missing_judgements(declaration, frozenset({"jdg_present"})) == frozenset(
        {("waiver", "1"), ("waiver", "2")}
    )
