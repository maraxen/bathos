"""Tests for WP35g (`PF5`: `G08`, `G09`, `alias_review`) corpus, evaluator, and §7.7 promotion."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from bathos.parity.gate_evaluators.pf5 import (
    PF5_FAMILY,
    PF5_GATES,
    eval_pf5_case,
    run_pf5_promotion,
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
EXPECTED_AUTHOR = "wp35g-non-implementer-261209"


def test_pf5_corpus_metadata_hitl_manifest_and_sidecar() -> None:
    cases = load_family_corpus(REPO_ROOT, PF5_FAMILY)
    positives = [c for c in cases if c.expected_positive]
    negatives = [c for c in cases if not c.expected_positive]

    assert len(positives) >= 36
    assert len(negatives) >= 36
    assert sum(1 for c in positives if c.label_source == "owner_confirmed") == 5
    assert sum(1 for c in negatives if c.label_source == "owner_confirmed") == 5
    for case in cases:
        assert case.family == PF5_FAMILY
        assert case.label_source in ("at_work", "owner_confirmed")
        assert case.author_session_id == EXPECTED_AUTHOR
        assert case.description.strip() != ""

    hitl_path = REPO_ROOT / "tests" / "gates" / "PF5" / "hitl_candidates.json"
    hitl = json.loads(hitl_path.read_text(encoding="utf-8"))
    candidates = hitl["candidates"]
    assert len(candidates) == 10
    assert sum(1 for c in candidates if c["expected_positive"]) == 5
    assert sum(1 for c in candidates if not c["expected_positive"]) == 5
    by_id = {c.case_id: c for c in cases}
    observed_gates: set[str] = set()
    for item in candidates:
        cid = item["case_id"]
        assert cid in by_id
        assert by_id[cid].expected_positive is bool(item["expected_positive"])
        assert item["exercised_gates"]
        assert item["summary"].strip() != ""
        observed_gates.update(item["exercised_gates"])
    assert observed_gates == set(PF5_GATES)

    sidecar_path = REPO_ROOT / "scripts" / "experiments" / "promote_pf5.bth.toml"
    sidecar = parse_sidecar(sidecar_path)
    val = validate_sidecar(sidecar, sidecar_path)
    assert val.ok is True, val.errors


def test_pf5_spec_named_unplanned_registry_knob_detected() -> None:
    cases = {c.case_id: c for c in load_family_corpus(REPO_ROOT, PF5_FAMILY)}
    nc_case = cases["pf5_pos_014_g09_unplanned_registry_knob"]
    assert nc_case.expected_positive is True

    attr = attribute_exercised_gates(PF5_FAMILY, [nc_case], eval_pf5_case)
    assert attr.tp == 1
    assert attr.fn == 0
    assert attr.case_outcomes[0]["exercised_gates"] == ("G09",)
    assert attr.per_gate["G09"].exercised_positives == 1


def _seed_shadow_ms_dir(tmp_dir: Path) -> Path:
    ms_dir = tmp_dir / "shadow_ms"
    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in PF5_GATES:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 PF5 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_pf5_dry_run_clears_clopper_pearson_and_per_gate_attribution(tmp_path: Path) -> None:
    cases = load_family_corpus(REPO_ROOT, PF5_FAMILY)
    rep = run_pf5_promotion(
        repo_root=REPO_ROOT,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf5_dry_shadow",
        cases=cases,
        dry_run=True,
    )
    assert rep.family == PF5_FAMILY
    assert rep.dry_run is True
    assert rep.tp == rep.n_positives
    assert rep.tn == rep.n_negatives
    assert rep.fp == 0
    assert rep.fn == 0
    assert rep.mutation_score == 1.0
    assert rep.precision_cp_lower is not None and rep.precision_cp_lower >= 0.90
    assert rep.recall_cp_lower is not None and rep.recall_cp_lower >= 0.90

    by_gate = {g.gate_id: g for g in rep.gate_results}
    assert tuple(by_gate) == PF5_GATES
    for gate_id in PF5_GATES:
        g = by_gate[gate_id]
        assert g.misses == 0
        assert g.exercised_positives >= 3
        assert g.exercised_negatives >= 1
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True


def test_pf5_demoted_at_work_corpus_fails_closed(tmp_path: Path) -> None:
    demoted = [
        replace(c, label_source="at_work") if c.label_source == "owner_confirmed" else c
        for c in load_family_corpus(REPO_ROOT, PF5_FAMILY)
    ]
    rep = run_pf5_promotion(
        repo_root=REPO_ROOT,
        cases=demoted,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf5_live_shadow",
        dry_run=False,
    )
    assert "insufficient_owner_confirmed" in rep.refusal_codes
    assert rep.owner_confirmed_positives == 0
    assert rep.owner_confirmed_negatives == 0
    assert rep.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep.gate_results)


def test_pf5_owner_confirmed_5_plus_5_passes_full_promotion_and_cisternal(tmp_path: Path) -> None:
    cases = load_family_corpus(REPO_ROOT, PF5_FAMILY)
    hitl = json.loads((REPO_ROOT / "tests" / "gates" / "PF5" / "hitl_candidates.json").read_text(encoding="utf-8"))
    hitl_ids = {item["case_id"] for item in hitl["candidates"]}
    assert {c.case_id for c in cases if c.label_source == "owner_confirmed"} == hitl_ids

    rep = evaluate_family_promotion(
        PF5_FAMILY,
        cases,
        eval_pf5_case,
        mode_state_dir=_seed_shadow_ms_dir(tmp_path),
        shadow_log_dir=tmp_path / "pf5_owner_shadow",
        repo_root=REPO_ROOT,
        implementer_session_ids=(),
        dry_run=False,
    )
    assert rep.pooled_cleared is True
    assert rep.refusal_codes == []
    assert rep.owner_confirmed_positives == 5
    assert rep.owner_confirmed_negatives == 5
    assert rep.tp == rep.n_positives
    assert rep.tn == rep.n_negatives
    assert rep.fp == 0
    assert rep.fn == 0
    assert rep.mutation_score == 1.0
    assert rep.precision_cp_lower is not None and rep.precision_cp_lower >= 0.90
    assert rep.recall_cp_lower is not None and rep.recall_cp_lower >= 0.90

    for g in rep.gate_results:
        assert g.misses == 0
        assert g.exercised_positives >= 3
        assert g.exercised_negatives >= 1
        assert g.cisternal_exit_code == 0
        assert g.cisternal_promotion_permitted is True
        assert g.eligible_to_promote is True
        assert g.cisternal_metrics["precision_ci_lower"] >= 0.90
        assert g.cisternal_metrics["recall_ci_lower"] >= 0.90


def test_all_mode_state_files_promoted_to_advisory() -> None:
    expected = {
        gate
        for fam in ("PF1", "PF2", "PF3", "PF4", "PF5")
        for gate in GATE_FAMILIES[fam]
    }
    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert stages == {g: "advisory" for g in expected}
    for gate in PF5_GATES:
        data = load_gate_mode_state(REPO_MODE_STATE_DIR / f"parity.{gate.lower()}.toml")
        assert data["ladder"]["current_stage"] == "advisory"
        assert data["promotion"]["target_stage"] == "enforce"


def test_promote_pf5_experiment_script_imports_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "scripts/experiments/promote_pf5.py", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--dry-run" in proc.stdout
