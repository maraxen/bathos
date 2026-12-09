"""Tests for WP35c PF1 (schema & declaration) corpus, live evaluator, HITL manifest, and promotion."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from bathos.parity.gate_evaluators.pf1 import (
    DEFAULT_IMPLEMENTER_SESSION_IDS,
    PF1_AUTHOR_SESSION_ID,
    PF1_FAMILY,
    PF1_GATES,
    eval_pf1_case,
    run_pf1_promotion,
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
from bathos.validate import validate_sidecar

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_MODE_STATE_DIR = REPO_ROOT / ".praxia" / "mode_state"
HITL_PATH = REPO_ROOT / "tests" / "gates" / "PF1" / "hitl_candidates.json"

SPEC_NAMED_DEFECT_CASES: tuple[str, ...] = (
    "pf1_pos_g01_01_two_part_schema_version",
    "pf1_pos_g01_03_empty_cell_plan",
    "pf1_pos_g01_06_negative_tolerance_atol",
    "pf1_pos_g01_07_unknown_precedent_field",
    "pf1_pos_g02_01_sealed_dump_live_pairing",
    "pf1_pos_g02_04_published_values_bitwise_unsupported",
    "pf1_pos_g16_01_empty_judgement_store",
    "pf1_pos_g16_03_missing_tolerance_judgement_in_store",
    "pf1_pos_g20_01_single_unprobed_load_bearing",
    "pf1_pos_pcj_01_use_missing_judgement_id",
    "pf1_pos_pcj_03_waiver_missing_judgement_id",
    "pf1_pos_pcj_04_owner_stated_tolerance_empty_judgement_id",
)


def test_pf1_corpus_integrity_authorship_and_hitl_manifest() -> None:
    assert GATE_FAMILIES["PF1"] == ("G01", "G02", "G16", "G20", "pre_commit_judgement")
    assert "G17" not in PF1_GATES
    assert "G18" not in PF1_GATES

    cases = load_family_corpus(REPO_ROOT, PF1_FAMILY)
    pos_cases = [c for c in cases if c.expected_positive]
    neg_cases = [c for c in cases if not c.expected_positive]
    assert len(pos_cases) >= 36
    assert len(neg_cases) >= 36

    pos_owner = sum(1 for c in pos_cases if c.label_source == "owner_confirmed")
    neg_owner = sum(1 for c in neg_cases if c.label_source == "owner_confirmed")
    assert pos_owner == 5
    assert neg_owner == 5

    for case in cases:
        assert case.family == "PF1"
        assert case.label_source in ("at_work", "owner_confirmed")
        assert case.author_session_id == PF1_AUTHOR_SESSION_ID
        assert case.author_session_id not in DEFAULT_IMPLEMENTER_SESSION_IDS
        assert case.source_path is not None
        expected_dir = "positive" if case.expected_positive else "negative"
        assert case.source_path.parent.name == expected_dir

    attr = attribute_exercised_gates(PF1_FAMILY, cases, eval_pf1_case)
    assert attr.tp == len(pos_cases)
    assert attr.tn == len(neg_cases)
    assert attr.fp == 0
    assert attr.fn == 0

    by_id = {row["case_id"]: row for row in attr.case_outcomes}
    for spec_case_id in SPEC_NAMED_DEFECT_CASES:
        assert spec_case_id in by_id
        assert by_id[spec_case_id]["base_prediction"] is True
        assert by_id[spec_case_id]["missed_gates"] == ()

    for gate in PF1_GATES:
        stats = attr.per_gate[gate]
        assert stats.exercised_positives >= 7
        assert stats.exercised_negatives >= 7
        assert stats.misses == 0

    hitl = json.loads(HITL_PATH.read_text(encoding="utf-8"))
    assert hitl["family"] == "PF1"
    candidates = hitl["candidates"]
    assert len(candidates) == 10
    assert sum(1 for item in candidates if item["expected_positive"] is True) == 5
    assert sum(1 for item in candidates if item["expected_positive"] is False) == 5

    for item in candidates:
        cid = item["case_id"]
        assert cid in by_id
        assert by_id[cid]["base_prediction"] is item["expected_positive"]
        assert list(by_id[cid]["exercised_gates"]) == item["exercised_gates"]
        assert isinstance(item["summary"], str) and item["summary"].strip()


def test_pf1_dry_run_promotion_metrics_and_attribution(tmp_path: Path) -> None:
    cases = load_family_corpus(REPO_ROOT, PF1_FAMILY)
    n_pos = sum(1 for c in cases if c.expected_positive)
    n_neg = sum(1 for c in cases if not c.expected_positive)

    report = run_pf1_promotion(
        repo_root=REPO_ROOT,
        cases=cases,
        mode_state_dir=REPO_MODE_STATE_DIR,
        shadow_log_dir=tmp_path / "shadow_dry_run",
        dry_run=True,
    )

    assert report.dry_run is True
    assert report.tp == n_pos
    assert report.tn == n_neg
    assert report.fp == 0
    assert report.fn == 0
    assert report.mutation_score == 1.0
    assert report.precision == 1.0
    assert report.recall == 1.0
    assert report.precision_cp_lower is not None and report.precision_cp_lower >= 0.90
    assert report.recall_cp_lower is not None and report.recall_cp_lower >= 0.90

    by_gate = {g.gate_id: g for g in report.gate_results}
    assert set(by_gate) == set(PF1_GATES)
    for gate in PF1_GATES:
        gr = by_gate[gate]
        assert gr.exercised_positives >= 3
        assert gr.exercised_negatives >= 1
        assert gr.misses == 0
        assert gr.cisternal_exit_code == 0
        assert gr.cisternal_promotion_permitted is True


def _seed_shadow_ms_dir(tmp_dir: Path) -> Path:
    ms_dir = tmp_dir / "shadow_ms"
    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in PF1_GATES:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 PF1 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_pf1_live_corpus_demoted_to_at_work_fails_closed(tmp_path: Path) -> None:
    demoted_cases = [
        replace(c, label_source="at_work") if c.label_source == "owner_confirmed" else c
        for c in load_family_corpus(REPO_ROOT, PF1_FAMILY)
    ]
    report = evaluate_family_promotion(
        PF1_FAMILY,
        demoted_cases,
        eval_pf1_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "shadow_live_fail_closed",
        repo_root=REPO_ROOT,
        implementer_session_ids=DEFAULT_IMPLEMENTER_SESSION_IDS,
        dry_run=False,
    )

    assert report.dry_run is False
    assert report.owner_confirmed_positives == 0
    assert report.owner_confirmed_negatives == 0
    assert "insufficient_owner_confirmed" in report.refusal_codes
    assert report.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in report.gate_results)


def test_pf1_owner_confirmed_promotion_passes_full_cisternal(tmp_path: Path) -> None:
    cases = load_family_corpus(REPO_ROOT, PF1_FAMILY)
    hitl = json.loads(HITL_PATH.read_text(encoding="utf-8"))
    hitl_ids = {item["case_id"] for item in hitl["candidates"]}
    confirmed_ids = {c.case_id for c in cases if c.label_source == "owner_confirmed"}
    assert confirmed_ids == hitl_ids

    report = evaluate_family_promotion(
        PF1_FAMILY,
        cases,
        eval_pf1_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "shadow_promoted",
        repo_root=REPO_ROOT,
        implementer_session_ids=DEFAULT_IMPLEMENTER_SESSION_IDS,
        dry_run=False,
    )

    assert report.owner_confirmed_positives == 5
    assert report.owner_confirmed_negatives == 5
    assert report.refusal_codes == []
    assert report.pooled_cleared is True
    assert report.mutation_score == 1.0
    assert report.precision_cp_lower is not None and report.precision_cp_lower >= 0.90
    assert report.recall_cp_lower is not None and report.recall_cp_lower >= 0.90

    for gr in report.gate_results:
        assert gr.eligible_to_promote is True
        assert gr.cisternal_exit_code == 0
        assert gr.cisternal_promotion_permitted is True
        assert gr.cisternal_blocking_reasons == []
        assert gr.cisternal_metrics["precision_ci_lower"] >= 0.90
        assert gr.cisternal_metrics["recall_ci_lower"] >= 0.90


def test_pf1_mode_state_promoted_to_advisory_and_experiment_sidecar_valid() -> None:
    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert len(stages) == 30
    assert all(stage == "advisory" for stage in stages.values())
    for gate in PF1_GATES:
        data = load_gate_mode_state(REPO_MODE_STATE_DIR / f"{gate_feature_name(gate)}.toml")
        assert data["ladder"]["current_stage"] == "advisory"
        assert data["promotion"]["target_stage"] == "enforce"

    sidecar = parse_sidecar(REPO_ROOT / "scripts" / "experiments" / "promote_pf1.bth.toml")
    validation = validate_sidecar(sidecar)
    assert validation.ok is True
    assert validation.errors == []
