"""Tests for WP35f PF4 promotion corpus, live evaluator, pre-registered experiment, and HITL candidates."""

from __future__ import annotations

import json
import sys
import types
from dataclasses import replace
from pathlib import Path

import pytest

from bathos.parity.gate_evaluators.pf4 import (
    PF4_AUTHOR_SESSION_ID,
    PF4_FAMILY,
    PF4_GATES,
    eval_pf4_case,
)
from bathos.parity.gate_ladder import (
    GATE_FAMILIES,
    gate_feature_name,
    load_all_parity_gate_stages,
    load_gate_mode_state,
    render_gate_mode_state_template,
)
from bathos.parity.gate_promotion import (
    FamilyCase,
    attribute_exercised_gates,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.sidecar import parse_sidecar
from bathos.validate import validate_sidecar

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_MODE_STATE_DIR = REPO_ROOT / ".praxia" / "mode_state"
HITL_PATH = REPO_ROOT / "tests" / "gates" / "PF4" / "hitl_candidates.json"
SIDECAR_PATH = REPO_ROOT / "scripts" / "experiments" / "promote_pf4.bth.toml"


@pytest.fixture(scope="module")
def pf4_cases() -> list[FamilyCase]:
    return load_family_corpus(REPO_ROOT, PF4_FAMILY)


def test_pf4_corpus_loading_authorship_and_hitl_manifest(pf4_cases: list[FamilyCase]) -> None:
    positives = [c for c in pf4_cases if c.expected_positive]
    negatives = [c for c in pf4_cases if not c.expected_positive]
    assert len(positives) >= 36
    assert len(negatives) >= 36
    assert sum(1 for c in positives if c.label_source == "owner_confirmed") == 5
    assert sum(1 for c in negatives if c.label_source == "owner_confirmed") == 5
    assert all(c.family == "PF4" for c in pf4_cases)
    assert all(c.author_session_id == PF4_AUTHOR_SESSION_ID for c in pf4_cases)
    assert all(c.label_source in ("at_work", "owner_confirmed") for c in pf4_cases)

    raw_hitl = json.loads(HITL_PATH.read_text(encoding="utf-8"))
    assert raw_hitl["family"] == "PF4"
    candidates = raw_hitl["candidates"]
    assert len(candidates) == 10
    pos_cand = [c for c in candidates if c["expected_positive"] is True]
    neg_cand = [c for c in candidates if c["expected_positive"] is False]
    assert len(pos_cand) == 5
    assert len(neg_cand) == 5

    by_id = {c.case_id: c for c in pf4_cases}
    cand_cases = [by_id[item["case_id"]] for item in candidates]
    attr = attribute_exercised_gates("PF4", cand_cases, eval_pf4_case)
    by_outcome = {row["case_id"]: row for row in attr.case_outcomes}
    for item in candidates:
        cid = item["case_id"]
        assert cid in by_id
        assert by_id[cid].expected_positive is item["expected_positive"]
        assert list(by_outcome[cid]["exercised_gates"]) == item["exercised_gates"]
        assert len(item["exercised_gates"]) >= 1
        assert isinstance(item["summary"], str) and item["summary"].strip()


def test_pf4_spec_nc_declared_torch_never_loaded(pf4_cases: list[FamilyCase]) -> None:
    by_id = {c.case_id: c for c in pf4_cases}
    nc_case = by_id["pf4_g07_pos_001_declared_torch_never_loaded"]
    assert nc_case.expected_positive is True
    assert eval_pf4_case(nc_case, frozenset()) is True
    assert eval_pf4_case(nc_case, frozenset({"G07"})) is False


def test_pf4_declared_torch_never_loaded_isolated_from_preloaded_sys_modules(
    pf4_cases: list[FamilyCase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    by_id = {c.case_id: c for c in pf4_cases}
    nc_case = by_id["pf4_g07_pos_001_declared_torch_never_loaded"]
    stub = types.ModuleType("torch")
    monkeypatch.setitem(sys.modules, "torch", stub)
    assert eval_pf4_case(nc_case, frozenset()) is True
    assert sys.modules["torch"] is stub


def _seed_shadow_ms_dir(tmp_dir: Path) -> Path:
    ms_dir = tmp_dir / "shadow_ms"
    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in PF4_GATES:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 PF4 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_pf4_dry_run_promotion_clears_statistical_and_attribution_gates(
    pf4_cases: list[FamilyCase],
    tmp_path: Path,
) -> None:
    n_pos = sum(1 for c in pf4_cases if c.expected_positive)
    n_neg = sum(1 for c in pf4_cases if not c.expected_positive)

    rep = evaluate_family_promotion(
        "PF4",
        pf4_cases,
        eval_pf4_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf4_dry_run_shadow",
        repo_root=REPO_ROOT,
        min_owner_confirmed_pos=0,
        min_owner_confirmed_neg=0,
        dry_run=True,
    )
    assert rep.dry_run is True
    assert rep.tp == n_pos
    assert rep.tn == n_neg
    assert rep.fp == 0
    assert rep.fn == 0
    assert rep.mutation_score == 1.0
    assert rep.precision_cp_lower is not None and rep.precision_cp_lower >= 0.90
    assert rep.recall_cp_lower is not None and rep.recall_cp_lower >= 0.90
    assert rep.pooled_cleared is True
    assert rep.refusal_codes == []

    by_gate = {g.gate_id: g for g in rep.gate_results}
    assert set(by_gate) == set(PF4_GATES)
    for gate_id in PF4_GATES:
        g = by_gate[gate_id]
        assert g.misses == 0
        assert g.exercised_positives >= 3
        assert g.exercised_negatives >= 1
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True
        assert g.eligible_to_promote is True


def test_pf4_demoted_at_work_corpus_fails_closed(
    pf4_cases: list[FamilyCase],
    tmp_path: Path,
) -> None:
    demoted = [
        replace(c, label_source="at_work") if c.label_source == "owner_confirmed" else c
        for c in pf4_cases
    ]
    rep = evaluate_family_promotion(
        "PF4",
        demoted,
        eval_pf4_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf4_live_shadow",
        repo_root=REPO_ROOT,
        dry_run=False,
    )
    assert "insufficient_owner_confirmed" in rep.refusal_codes
    assert rep.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep.gate_results)


def test_pf4_owner_confirmed_promotion_passes_full_and_cisternal(
    pf4_cases: list[FamilyCase],
    tmp_path: Path,
) -> None:
    raw_hitl = json.loads(HITL_PATH.read_text(encoding="utf-8"))
    hitl_ids = {item["case_id"] for item in raw_hitl["candidates"]}
    assert {c.case_id for c in pf4_cases if c.label_source == "owner_confirmed"} == hitl_ids

    rep = evaluate_family_promotion(
        "PF4",
        pf4_cases,
        eval_pf4_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf4_owner_confirmed_shadow",
        repo_root=REPO_ROOT,
        dry_run=False,
    )
    assert rep.owner_confirmed_positives == 5
    assert rep.owner_confirmed_negatives == 5
    assert rep.pooled_cleared is True
    assert rep.refusal_codes == []
    assert rep.mutation_score == 1.0
    assert len(rep.gate_results) == len(PF4_GATES)
    for g in rep.gate_results:
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True
        assert g.eligible_to_promote is True
        assert g.cisternal_metrics["precision_ci_lower"] >= 0.90
        assert g.cisternal_metrics["recall_ci_lower"] >= 0.90


def test_pf4_mode_state_files_promoted_to_advisory_and_experiment_sidecar_valid() -> None:
    expected = {
        gate
        for fam in ("PF1", "PF2", "PF3", "PF4", "PF5")
        for gate in GATE_FAMILIES[fam]
    }
    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert stages == {g: "advisory" for g in expected}
    for gate in PF4_GATES:
        data = load_gate_mode_state(REPO_MODE_STATE_DIR / f"{gate_feature_name(gate)}.toml")
        assert data["ladder"]["current_stage"] == "advisory"
        assert data["promotion"]["target_stage"] == "enforce"

    sidecar = parse_sidecar(SIDECAR_PATH)
    assert sidecar.kind == "experiment"
    validation = validate_sidecar(sidecar)
    assert validation.ok is True
    assert validation.errors == []
    assert validation.warnings == []
