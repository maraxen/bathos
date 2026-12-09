"""Tests for WP35d PF2 corpus, real gate evaluator, HITL candidates, and promotion readiness."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from bathos.parity.gate_evaluators.pf2 import (
    PF2_FAMILY,
    PF2_GATES,
    eval_pf2_case,
    run_pf2_promotion,
)
from bathos.parity.gate_ladder import (
    GATE_FAMILIES,
    gate_feature_name,
    load_all_parity_gate_stages,
    load_gate_mode_state,
    render_gate_mode_state_template,
)
from bathos.parity.gate_promotion import (
    attribute_exercised_gates,
    evaluate_family_promotion,
    load_family_corpus,
)
from bathos.sidecar import parse_sidecar

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_MODE_STATE_DIR = REPO_ROOT / ".praxia" / "mode_state"
PF2_CORPUS_AUTHOR = "wp35d-non-implementer-261209"


def test_pf2_corpus_parses_with_non_implementer_at_work_labels() -> None:
    """All >=36+36 PF2 fixtures parse, match dirs, carry non-implementer id, and stay at_work."""
    cases = load_family_corpus(REPO_ROOT, PF2_FAMILY)
    pos = [c for c in cases if c.expected_positive]
    neg = [c for c in cases if not c.expected_positive]

    assert len(pos) >= 36
    assert len(neg) >= 36
    assert sum(1 for c in pos if c.label_source == "owner_confirmed") == 5
    assert sum(1 for c in neg if c.label_source == "owner_confirmed") == 5
    for case in cases:
        assert case.family == PF2_FAMILY
        assert case.author_session_id == PF2_CORPUS_AUTHOR
        assert case.label_source in ("at_work", "owner_confirmed")


def test_pf2_spec_named_g26_post_results_waiver_case_detected() -> None:
    """Spec-named NC: a waiver added after results is present, detected by G26, and flips on disable."""
    cases = {c.case_id: c for c in load_family_corpus(REPO_ROOT, PF2_FAMILY)}
    waiver_case = cases.get("pf2_pos_017")
    assert waiver_case is not None
    assert waiver_case.expected_positive is True
    assert "waiver" in waiver_case.description.lower()

    assert eval_pf2_case(waiver_case, frozenset()) is True
    assert eval_pf2_case(waiver_case, frozenset({"G26"})) is False

    attr = attribute_exercised_gates(PF2_FAMILY, [waiver_case], eval_pf2_case)
    assert attr.tp == 1 and attr.fn == 0
    assert attr.per_gate["G26"].exercised_positives == 1


def _seed_shadow_ms_dir(tmp_dir: Path) -> Path:
    ms_dir = tmp_dir / "shadow_ms"
    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in PF2_GATES:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 PF2 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_pf2_dry_run_promotion_clears_bounds_and_per_gate_attribution(tmp_path: Path) -> None:
    """Dry-run evaluation over full corpus achieves 0 misses, mut=1.0, CP>=0.90, >=3 pos / >=1 neg per gate."""
    rep = run_pf2_promotion(
        repo_root=REPO_ROOT,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf2_dry_run_shadow",
        dry_run=True,
        min_owner_confirmed_pos=0,
        min_owner_confirmed_neg=0,
    )

    assert rep.family == PF2_FAMILY
    assert rep.dry_run is True
    assert rep.tp == rep.n_positives
    assert rep.tn == rep.n_negatives
    assert rep.fp == 0
    assert rep.fn == 0
    assert rep.mutation_score == 1.0
    assert rep.precision_cp_lower is not None and rep.precision_cp_lower >= 0.90
    assert rep.recall_cp_lower is not None and rep.recall_cp_lower >= 0.90
    assert rep.pooled_cleared is True
    assert rep.refusal_codes == []

    by_gate = {g.gate_id: g for g in rep.gate_results}
    assert tuple(by_gate) == PF2_GATES
    for gate_id in PF2_GATES:
        g = by_gate[gate_id]
        assert g.misses == 0
        assert g.exercised_positives >= 3
        assert g.exercised_negatives >= 1
        assert g.eligible_to_promote is True
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True


def test_pf2_demoted_at_work_corpus_fails_closed(tmp_path: Path) -> None:
    """Live promotion with owner_confirmed stripped MUST fail closed with insufficient_owner_confirmed."""
    demoted_cases = [
        dataclasses.replace(c, label_source="at_work") if c.label_source == "owner_confirmed" else c
        for c in load_family_corpus(REPO_ROOT, PF2_FAMILY)
    ]
    rep = evaluate_family_promotion(
        PF2_FAMILY,
        demoted_cases,
        eval_pf2_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf2_live_shadow",
        repo_root=REPO_ROOT,
        dry_run=False,
    )

    assert rep.owner_confirmed_positives == 0
    assert rep.owner_confirmed_negatives == 0
    assert "insufficient_owner_confirmed" in rep.refusal_codes
    assert rep.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep.gate_results)


def test_pf2_owner_confirmed_5_plus_5_passes_full_promotion(tmp_path: Path) -> None:
    """Committed corpus with 5+5 HITL owner_confirmed labels passes full promotion + cisternal check."""
    hitl_path = REPO_ROOT / "tests" / "gates" / "PF2" / "hitl_candidates.json"
    hitl = json.loads(hitl_path.read_text(encoding="utf-8"))
    candidates = hitl["candidates"]
    assert len([c for c in candidates if c["expected_positive"]]) == 5
    assert len([c for c in candidates if not c["expected_positive"]]) == 5
    hitl_ids = {c["case_id"] for c in candidates}

    live_cases = load_family_corpus(REPO_ROOT, PF2_FAMILY)
    assert {c.case_id for c in live_cases if c.label_source == "owner_confirmed"} == hitl_ids

    rep = evaluate_family_promotion(
        PF2_FAMILY,
        live_cases,
        eval_pf2_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf2_promoted_shadow",
        repo_root=REPO_ROOT,
        dry_run=False,
    )

    assert rep.owner_confirmed_positives == 5
    assert rep.owner_confirmed_negatives == 5
    assert rep.pooled_cleared is True
    assert rep.refusal_codes == []
    assert rep.tp == rep.n_positives and rep.tn == rep.n_negatives
    assert rep.fp == 0 and rep.fn == 0
    assert rep.mutation_score == 1.0
    for g in rep.gate_results:
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True
        assert g.eligible_to_promote is True
        assert g.exercised_positives >= 3
        assert g.exercised_negatives >= 1
        assert g.misses == 0

    # Verify HITL manifest exercised_gates matches live disable-one-gate attribution
    attr = attribute_exercised_gates(
        PF2_FAMILY,
        [c for c in live_cases if c.case_id in hitl_ids],
        eval_pf2_case,
    )
    outcomes_by_id = {row["case_id"]: row for row in attr.case_outcomes}
    for cand in candidates:
        obs_gates = list(outcomes_by_id[cand["case_id"]]["exercised_gates"])
        assert cand["exercised_gates"] == obs_gates
        assert obs_gates


def test_pf2_mode_state_promoted_to_advisory_and_experiment_sidecar_valid() -> None:
    """All 30 parity mode-state files are promoted to advisory and promote_pf2 sidecar parses cleanly."""
    expected_gates = {
        gate for fam in ("PF1", "PF2", "PF3", "PF4", "PF5") for gate in GATE_FAMILIES[fam]
    }
    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert len(stages) == 30
    assert stages == {g: "advisory" for g in expected_gates}
    for gate in PF2_GATES:
        ms = load_gate_mode_state(REPO_MODE_STATE_DIR / f"{gate_feature_name(gate)}.toml")
        assert ms["ladder"]["current_stage"] == "advisory"
        assert ms["promotion"]["target_stage"] == "enforce"

    sc = parse_sidecar(REPO_ROOT / "scripts" / "experiments" / "promote_pf2.bth.toml")
    assert sc.hypothesis
    assert "pass" in sc.outcomes and "fail" in sc.outcomes
    assert (REPO_ROOT / "scripts" / "experiments" / "promote_pf2.py").is_file()
