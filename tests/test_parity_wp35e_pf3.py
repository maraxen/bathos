"""WP35e PF3 (`G04`..`G25`) corpus integrity, live evaluator, HITL manifest, and promotion gate tests."""

from __future__ import annotations

import dataclasses
import json
import tomllib
from pathlib import Path

from bathos.parity.gate_evaluators.pf3 import (
    PF3_AUTHOR_SESSION_ID,
    PF3_FAMILY,
    PF3_GATES,
    eval_pf3_case,
    run_pf3_promotion,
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

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_MODE_STATE_DIR = REPO_ROOT / ".praxia" / "mode_state"
PF3_DIR = REPO_ROOT / "tests" / "gates" / "PF3"


def test_pf3_corpus_integrity_and_spec_named_ncs() -> None:
    cases = load_family_corpus(REPO_ROOT, PF3_FAMILY)
    pos_cases = [c for c in cases if c.expected_positive]
    neg_cases = [c for c in cases if not c.expected_positive]

    assert len(pos_cases) >= 40
    assert len(neg_cases) >= 40
    assert len(PF3_GATES) == 13
    assert set(PF3_GATES) == set(GATE_FAMILIES["PF3"])

    assert sum(1 for c in pos_cases if c.label_source == "owner_confirmed") == 5
    assert sum(1 for c in neg_cases if c.label_source == "owner_confirmed") == 5

    for case in cases:
        assert case.family == "PF3"
        # g24_pos_04 was added for 0.24.1rc2 by a reviewer who did not write the gate
        assert case.author_session_id in (
            PF3_AUTHOR_SESSION_ID,
            "s211-independent-reviewer-261228",
        )
        assert case.label_source in ("at_work", "owner_confirmed")

    by_id = {c.case_id: c for c in cases}

    # Spec-named NC (a): "ours" array equals reference array / self-comparison (G25 positive)
    g25_nc = by_id["g25_pos_01_ours_equals_reference_self_comparison"]
    assert g25_nc.expected_positive is True
    assert eval_pf3_case(g25_nc, frozenset()) is True
    assert eval_pf3_case(g25_nc, frozenset({"G25"})) is False

    # Spec-named NC (b): Spearman metric under behavioural (G10 positive)
    g10_nc = by_id["g10_pos_01_spearman_under_behavioural"]
    assert g10_nc.expected_positive is True
    assert eval_pf3_case(g10_nc, frozenset()) is True
    assert eval_pf3_case(g10_nc, frozenset({"G10"})) is False


def test_pf3_hitl_candidates_manifest_matches_live_attribution() -> None:
    hitl_path = PF3_DIR / "hitl_candidates.json"
    assert hitl_path.is_file()
    raw = json.loads(hitl_path.read_text(encoding="utf-8"))
    assert raw["family"] == "PF3"
    assert raw["author_session_id"] == PF3_AUTHOR_SESSION_ID

    cands = raw["candidates"]
    assert len(cands) == 10
    pos_cands = [c for c in cands if c["expected_positive"] is True]
    neg_cands = [c for c in cands if c["expected_positive"] is False]
    assert len(pos_cands) == 5
    assert len(neg_cands) == 5

    cases_by_id = {c.case_id: c for c in load_family_corpus(REPO_ROOT, PF3_FAMILY)}
    selected_cases = [cases_by_id[c["case_id"]] for c in cands]
    attr = attribute_exercised_gates(PF3_FAMILY, selected_cases, eval_pf3_case)
    outcomes_by_id = {r["case_id"]: r for r in attr.case_outcomes}

    cand_ids = {c["case_id"] for c in cands}
    assert "g25_pos_01_ours_equals_reference_self_comparison" in cand_ids
    assert "g10_pos_01_spearman_under_behavioural" in cand_ids

    for cand in cands:
        cid = cand["case_id"]
        assert cand["summary"].strip()
        assert outcomes_by_id[cid]["base_prediction"] is cand["expected_positive"]
        assert list(outcomes_by_id[cid]["exercised_gates"]) == cand["exercised_gates"]
        assert len(cand["exercised_gates"]) >= 1


def _seed_shadow_ms_dir(tmp_dir: Path) -> Path:
    ms_dir = tmp_dir / "shadow_ms"
    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in PF3_GATES:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 PF3 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_pf3_dry_run_and_demoted_live_fail_closed(tmp_path: Path) -> None:
    shadow_ms = _seed_shadow_ms_dir(tmp_path)
    # 1. Dry-run clears statistical bounds, 0 misses, >= 3 pos & >= 1 neg on all 13 gates
    rep_dry = run_pf3_promotion(
        repo_root=REPO_ROOT,
        mode_state_dir=shadow_ms,
        shadow_log_dir=tmp_path / "shadow_dry",
        dry_run=True,
    )
    assert rep_dry.dry_run is True
    assert rep_dry.n_positives >= 40
    assert rep_dry.n_negatives >= 40
    assert rep_dry.tp == rep_dry.n_positives
    assert rep_dry.tn == rep_dry.n_negatives
    assert rep_dry.fp == 0
    assert rep_dry.fn == 0
    assert rep_dry.mutation_score == 1.0
    assert rep_dry.precision_cp_lower is not None and rep_dry.precision_cp_lower >= 0.90
    assert rep_dry.recall_cp_lower is not None and rep_dry.recall_cp_lower >= 0.90
    assert rep_dry.owner_confirmed_positives == 5
    assert rep_dry.owner_confirmed_negatives == 5
    assert len(rep_dry.gate_results) == 13

    for g in rep_dry.gate_results:
        assert g.misses == 0
        assert g.exercised_positives >= 3, f"{g.gate_id} had {g.exercised_positives} exercised positives"
        assert g.exercised_negatives >= 1, f"{g.gate_id} had {g.exercised_negatives} exercised negatives"
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True

    # 2. Demoting owner_confirmed to at_work in memory MUST fail closed with insufficient_owner_confirmed
    demoted_cases = [
        dataclasses.replace(c, label_source="at_work") if c.label_source == "owner_confirmed" else c
        for c in load_family_corpus(REPO_ROOT, PF3_FAMILY)
    ]
    rep_demoted = evaluate_family_promotion(
        PF3_FAMILY,
        demoted_cases,
        eval_pf3_case,
        mode_state_dir=shadow_ms,
        shadow_log_dir=tmp_path / "shadow_live_demoted",
        repo_root=REPO_ROOT,
        dry_run=False,
    )
    assert "insufficient_owner_confirmed" in rep_demoted.refusal_codes
    assert rep_demoted.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep_demoted.gate_results)


def test_pf3_owner_confirmed_5_plus_5_passes_full_and_cisternal(tmp_path: Path) -> None:
    hitl = json.loads((PF3_DIR / "hitl_candidates.json").read_text(encoding="utf-8"))
    confirmed_ids = {c["case_id"] for c in hitl["candidates"]}
    cases = load_family_corpus(REPO_ROOT, PF3_FAMILY)
    assert {c.case_id for c in cases if c.label_source == "owner_confirmed"} == confirmed_ids

    rep = evaluate_family_promotion(
        PF3_FAMILY,
        cases,
        eval_pf3_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "shadow_confirmed",
        repo_root=REPO_ROOT,
        implementer_session_ids={"implementer-other-session"},
        dry_run=False,
    )
    assert rep.owner_confirmed_positives == 5
    assert rep.owner_confirmed_negatives == 5
    assert rep.refusal_codes == []
    assert rep.pooled_cleared is True
    assert rep.mutation_score == 1.0
    assert rep.precision_cp_lower is not None and rep.precision_cp_lower >= 0.90
    assert rep.recall_cp_lower is not None and rep.recall_cp_lower >= 0.90

    for g in rep.gate_results:
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True
        assert g.eligible_to_promote is True
        assert g.cisternal_metrics["precision_ci_lower"] >= 0.90
        assert g.cisternal_metrics["recall_ci_lower"] >= 0.90


def test_pf3_experiment_sidecar_and_mode_state_promoted_to_advisory() -> None:
    sidecar_path = REPO_ROOT / "scripts" / "experiments" / "promote_pf3.bth.toml"
    script_path = REPO_ROOT / "scripts" / "experiments" / "promote_pf3.py"
    assert sidecar_path.is_file()
    assert script_path.is_file()

    sidecar = tomllib.loads(sidecar_path.read_text(encoding="utf-8"))
    assert "experiment" in sidecar and sidecar["experiment"]["hypothesis"].strip()
    assert "pass" in sidecar["outcomes"] and "fail" in sidecar["outcomes"]
    assert "result_schema" in sidecar

    # Verify all 30 PF1-PF5 mode_state TOMLs are promoted to advisory (target enforce)
    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert len(stages) == 30
    assert all(stage == "advisory" for stage in stages.values())
    for gate in PF3_GATES:
        ms = load_gate_mode_state(REPO_MODE_STATE_DIR / f"{gate_feature_name(gate)}.toml")
        assert ms["ladder"]["current_stage"] == "advisory"
        assert ms["promotion"]["target_stage"] == "enforce"
