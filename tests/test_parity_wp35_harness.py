"""Tests for WP35 §7.7 gate-family promotion harness, Clopper-Pearson bounds, and WP35c NCs."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from bathos.parity.gate_ladder import (
    GATE_FAMILIES,
    GateLadderConfigError,
    gate_feature_name,
    load_all_parity_gate_stages,
    load_gate_mode_state,
)
from bathos.parity.gate_promotion import (
    FamilyCase,
    attribute_exercised_gates,
    clopper_pearson_lower_bound,
    evaluate_family_promotion,
    load_family_corpus,
    promote_gate_mode_state,
    regularized_incomplete_beta,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_MODE_STATE_DIR = REPO_ROOT / ".praxia" / "mode_state"


def _make_pf1_case(
    idx: int,
    *,
    expected_positive: bool,
    target_gate: str | None,
    label_source: str = "at_work",
    author_session_id: str = "non-implementer-session",
    diagnostic_target_gate: str | None = None,
    miss_when_enabled: bool = False,
) -> FamilyCase:
    return FamilyCase(
        case_id=f"pf1_{'pos' if expected_positive else 'neg'}_{idx:03d}",
        family="PF1",
        expected_positive=expected_positive,
        label_source=label_source,
        author_session_id=author_session_id,
        description=f"PF1 case {idx}",
        payload={
            "defect_gate": target_gate,
            "spoofed_author_gates": ["G02"],
            "miss_when_enabled": miss_when_enabled,
        },
        diagnostic_target_gate=diagnostic_target_gate,
    )


def _pf1_eval(case: FamilyCase, disabled: frozenset[str]) -> bool:
    if case.payload.get("miss_when_enabled"):
        return False
    gate = case.payload.get("defect_gate")
    if case.expected_positive:
        return gate is not None and gate not in disabled
    # Synthetic negative discriminator: every non-disabled gate inspects its matching clean fixture
    # cleanly (alt != base happens if a gate injects false positives ONLY in negative tests, OR when
    # clean fixtures rely on a gate-guarded pass condition). Here clean fixtures have a benign marker
    # `clean_guard_gate` that only fires False if that guard gate stays enabled; disabling the guard
    # turns an unguarded edge-case ambiguous so eval_case flips True.
    guard = case.payload.get("guard_gate")
    return bool(guard is not None and guard in disabled)


def _build_balanced_pf1_cases(
    *,
    n_pos: int = 36,
    n_neg: int = 36,
    owner_pos: int = 5,
    owner_neg: int = 5,
    gates: tuple[str, ...] = GATE_FAMILIES["PF1"],
    pos_counts: dict[str, int] | None = None,
    neg_counts: dict[str, int] | None = None,
) -> list[FamilyCase]:
    cases: list[FamilyCase] = []
    # Assign positive defect gates cycling across *gates* (or explicit counts).
    pos_targets: list[str] = []
    if pos_counts is not None:
        for g, cnt in pos_counts.items():
            pos_targets.extend([g] * cnt)
        while len(pos_targets) < n_pos:
            pos_targets.append(gates[len(pos_targets) % len(gates)])
    else:
        pos_targets = [gates[i % len(gates)] for i in range(n_pos)]

    for i in range(n_pos):
        src = "owner_confirmed" if i < owner_pos else "at_work"
        cases.append(
            _make_pf1_case(
                i,
                expected_positive=True,
                target_gate=pos_targets[i],
                label_source=src,
            )
        )

    neg_guards: list[str | None] = []
    if neg_counts is not None:
        for g in gates:
            neg_guards.extend([g] * neg_counts.get(g, 0))
        while len(neg_guards) < n_neg:
            neg_guards.append(None)
    else:
        neg_guards = [gates[i % len(gates)] for i in range(n_neg)]

    for i in range(n_neg):
        src = "owner_confirmed" if i < owner_neg else "at_work"
        cases.append(
            FamilyCase(
                case_id=f"pf1_neg_{i:03d}",
                family="PF1",
                expected_positive=False,
                label_source=src,
                author_session_id="non-implementer-session",
                description=f"PF1 clean case {i}",
                payload={"guard_gate": neg_guards[i], "spoofed_author_gates": ["G02"]},
            )
        )
    return cases


def test_clopper_pearson_lower_bound_exact_values() -> None:
    assert clopper_pearson_lower_bound(0, 30, 0.95) == 0.0
    lb_30_30 = clopper_pearson_lower_bound(30, 30, 0.95)
    assert lb_30_30 == pytest.approx(0.05 ** (1.0 / 30.0), abs=1e-12)
    assert lb_30_30 > 0.90

    # 29/30 drops below 0.90
    lb_29_30 = clopper_pearson_lower_bound(29, 30, 0.95)
    assert 0.85 < lb_29_30 < 0.90

    # 95/100 is strictly below 0.90 (~0.8975), 49/50 clears 0.90 (~0.9092)
    lb_95_100 = clopper_pearson_lower_bound(95, 100, 0.95)
    assert 0.89 < lb_95_100 < 0.90
    lb_49_50 = clopper_pearson_lower_bound(49, 50, 0.95)
    assert lb_49_50 > 0.90

    # Check regularized_incomplete_beta at the inverse root
    assert regularized_incomplete_beta(lb_29_30, 29.0, 2.0) == pytest.approx(0.05, abs=1e-9)

    with pytest.raises(ValueError):
        clopper_pearson_lower_bound(0, 0)
    with pytest.raises(ValueError):
        clopper_pearson_lower_bound(31, 30)
    with pytest.raises(ValueError):
        clopper_pearson_lower_bound(10, 20, confidence=1.0)


def test_all_30_pf1_pf5_mode_state_files_valid_advisory_and_exclude_g17_g18() -> None:
    expected = {
        gate
        for fam in ("PF1", "PF2", "PF3", "PF4", "PF5")
        for gate in GATE_FAMILIES[fam]
    }
    assert len(expected) == 30
    assert "G17" not in expected
    assert "G18" not in expected

    stages = load_all_parity_gate_stages(REPO_MODE_STATE_DIR)
    assert stages == {g: "advisory" for g in expected}
    for gate in sorted(expected):
        data = load_gate_mode_state(REPO_MODE_STATE_DIR / f"{gate_feature_name(gate)}.toml")
        assert data["ladder"]["current_stage"] == "advisory"
        assert data["promotion"]["target_stage"] == "enforce"
        assert data["shadow"]["writes_isolated"] is True


def _seed_pf1_shadow_mode_states(ms_dir: Path) -> Path:
    from bathos.parity.gate_ladder import render_gate_mode_state_template

    ms_dir.mkdir(parents=True, exist_ok=True)
    for gate in GATE_FAMILIES["PF1"]:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} shadow promotion test",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 WP35c NC test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(text, encoding="utf-8")
    return ms_dir


def test_wp35c_ncs_and_end_to_end_cisternal_shadow_check(tmp_path: Path) -> None:
    shadow_ms_dir = _seed_pf1_shadow_mode_states(tmp_path / "shadow_mode_state")
    # NC 1: 29 positives -> insufficient_labels
    cases_29 = _build_balanced_pf1_cases(n_pos=29, n_neg=30, owner_pos=5, owner_neg=5)
    rep_29 = evaluate_family_promotion(
        "PF1",
        cases_29,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_29",
        repo_root=REPO_ROOT,
    )
    assert "insufficient_labels" in rep_29.refusal_codes
    assert rep_29.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep_29.gate_results)

    # NC 2: 4 owner-confirmed negatives -> insufficient_owner_confirmed
    cases_4neg = _build_balanced_pf1_cases(n_pos=36, n_neg=36, owner_pos=5, owner_neg=4)
    rep_4neg = evaluate_family_promotion(
        "PF1",
        cases_4neg,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_4neg",
        repo_root=REPO_ROOT,
    )
    assert "insufficient_owner_confirmed" in rep_4neg.refusal_codes
    assert rep_4neg.pooled_cleared is False
    assert all(not g.eligible_to_promote for g in rep_4neg.gate_results)

    # NC 3: implementer-authored positive refused
    cases_impl = _build_balanced_pf1_cases(n_pos=36, n_neg=36, owner_pos=5, owner_neg=5)
    cases_impl[0] = _make_pf1_case(
        0,
        expected_positive=True,
        target_gate="G01",
        label_source="owner_confirmed",
        author_session_id="implementer-g01-session",
    )
    rep_impl = evaluate_family_promotion(
        "PF1",
        cases_impl,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_impl",
        repo_root=REPO_ROOT,
        implementer_session_ids={"implementer-g01-session"},
    )
    assert "implementer_authored_positive" in rep_impl.refusal_codes
    assert all(not g.eligible_to_promote for g in rep_impl.gate_results)

    # NC 4: pooled lower bound 0.8975 (<0.90) blocks EVERY gate in family
    cases_lb = _build_balanced_pf1_cases(n_pos=100, n_neg=40, owner_pos=5, owner_neg=5)
    for idx in range(5):
        orig = cases_lb[idx + 5]
        cases_lb[idx + 5] = _make_pf1_case(
            900 + idx,
            expected_positive=True,
            target_gate=str(orig.payload["defect_gate"]),
            miss_when_enabled=True,
            diagnostic_target_gate=str(orig.payload["defect_gate"]),
        )
    rep_lb = evaluate_family_promotion(
        "PF1",
        cases_lb,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_lb",
        repo_root=REPO_ROOT,
    )
    assert rep_lb.recall_cp_lower is not None
    assert 0.89 < rep_lb.recall_cp_lower < 0.90
    assert "pooled_lower_bound_below_threshold" in rep_lb.refusal_codes
    assert all(not g.eligible_to_promote for g in rep_lb.gate_results)

    # NC 5: one missed positive for G02 while pooled family clears (49/50 -> CP=0.9092 >= 0.90)
    # -> G02 stays at shadow; other qualifying gates in PF1 qualify & pass cisternal shadow check
    cases_g02_miss = _build_balanced_pf1_cases(n_pos=50, n_neg=40, owner_pos=5, owner_neg=5)
    # Replace one G02 case cleanly (indices where i % 5 == 1 have G02 -> pick index 6)
    cases_g02_miss[6] = _make_pf1_case(
        6,
        expected_positive=True,
        target_gate="G02",
        miss_when_enabled=True,
        diagnostic_target_gate="G02",
    )
    rep_g02_miss = evaluate_family_promotion(
        "PF1",
        cases_g02_miss,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_g02_miss",
        repo_root=REPO_ROOT,
    )
    assert rep_g02_miss.pooled_cleared is True
    assert rep_g02_miss.tp == 49 and rep_g02_miss.fn == 1
    assert rep_g02_miss.mutation_score == pytest.approx(49 / 50)
    by_gate = {g.gate_id: g for g in rep_g02_miss.gate_results}
    assert by_gate["G02"].misses == 1
    assert by_gate["G02"].eligible_to_promote is False
    for other in ("G01", "G16", "G20", "pre_commit_judgement"):
        assert by_gate[other].misses == 0
        assert by_gate[other].cisternal_promotion_permitted is True
        assert by_gate[other].eligible_to_promote is True

    # NC 6: gate exercised by only 2 positives -> stays at shadow
    cases_2pos = _build_balanced_pf1_cases(
        n_pos=36,
        n_neg=36,
        owner_pos=5,
        owner_neg=5,
        pos_counts={"G01": 10, "G02": 2, "G16": 8, "G20": 8, "pre_commit_judgement": 8},
        gates=("G01", "G16", "G20", "pre_commit_judgement"),
    )
    rep_2pos = evaluate_family_promotion(
        "PF1",
        cases_2pos,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_2pos",
        repo_root=REPO_ROOT,
    )
    by_2pos = {g.gate_id: g for g in rep_2pos.gate_results}
    assert by_2pos["G02"].exercised_positives == 2
    assert by_2pos["G02"].eligible_to_promote is False
    assert any("insufficient_exercised_positives" in r for r in by_2pos["G02"].blocking_reasons)
    assert by_2pos["G01"].eligible_to_promote is True

    # NC 7: gate with 0 exercised negatives -> stays at shadow
    cases_0neg = _build_balanced_pf1_cases(
        n_pos=36,
        n_neg=36,
        owner_pos=5,
        owner_neg=5,
        neg_counts={"G01": 9, "G02": 0, "G16": 9, "G20": 9, "pre_commit_judgement": 9},
    )
    rep_0neg = evaluate_family_promotion(
        "PF1",
        cases_0neg,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_0neg",
        repo_root=REPO_ROOT,
    )
    by_0neg = {g.gate_id: g for g in rep_0neg.gate_results}
    assert by_0neg["G02"].exercised_negatives == 0
    assert by_0neg["G02"].eligible_to_promote is False
    assert any("insufficient_exercised_negatives" in r for r in by_0neg["G02"].blocking_reasons)
    assert by_0neg["G01"].eligible_to_promote is True

    # NC 8: spoofed author tags do NOT grant exercised credit under disable-one-gate
    spoofed_case = _make_pf1_case(999, expected_positive=True, target_gate="G01")
    attr = attribute_exercised_gates("PF1", [spoofed_case], _pf1_eval)
    assert attr.per_gate["G01"].exercised_positives == 1
    assert attr.per_gate["G02"].exercised_positives == 0  # spoofed_author_gates=["G02"] ignored!

    # NC 9: reusing non-fresh shadow telemetry directory raises GateLadderConfigError
    with pytest.raises(GateLadderConfigError, match="must be fresh"):
        evaluate_family_promotion(
            "PF1",
            cases_0neg,
            _pf1_eval,
            mode_state_dir=shadow_ms_dir,
            shadow_log_dir=tmp_path / "shadow_0neg",
            repo_root=REPO_ROOT,
        )

    # NC 10: end-to-end clean 36+36 run clears BOTH Clopper-Pearson and cisternal shadow check
    cases_ok = _build_balanced_pf1_cases(n_pos=36, n_neg=36, owner_pos=5, owner_neg=5)
    rep_ok = evaluate_family_promotion(
        "PF1",
        cases_ok,
        _pf1_eval,
        mode_state_dir=shadow_ms_dir,
        shadow_log_dir=tmp_path / "shadow_ok",
        repo_root=REPO_ROOT,
    )
    assert rep_ok.pooled_cleared is True
    assert rep_ok.tp == 36 and rep_ok.tn == 36 and rep_ok.fp == 0 and rep_ok.fn == 0
    assert rep_ok.mutation_score == 1.0
    assert all(g.eligible_to_promote and g.cisternal_promotion_permitted and g.cisternal_exit_code == 0 for g in rep_ok.gate_results)


def test_load_family_corpus_rejects_bad_metadata(tmp_path: Path) -> None:
    pos = tmp_path / "tests" / "gates" / "PF5" / "corpus" / "positive"
    neg = tmp_path / "tests" / "gates" / "PF5" / "corpus" / "negative"
    pos.mkdir(parents=True)
    neg.mkdir(parents=True)
    (pos / "c1.json").write_text(
        '{"case_id": "c1", "family": "PF5", "expected_positive": false, "label_source": "at_work", "author_session_id": "s1", "payload": {}}',
        encoding="utf-8",
    )
    with pytest.raises(GateLadderConfigError, match="disagrees with directory"):
        load_family_corpus(tmp_path, "PF5")

    shutil.rmtree(tmp_path / "tests")


def test_promote_gate_mode_state_enforces_eligibility_and_rewrites_cleanly(tmp_path: Path) -> None:
    """promote_gate_mode_state refuses ineligible decisions and promotes shadow->advisory cleanly."""
    from bathos.parity.gate_ladder import render_gate_mode_state_template

    ms_dir = tmp_path / "mode_state"
    ms_dir.mkdir()
    for gate in GATE_FAMILIES["PF5"]:
        feat = gate_feature_name(gate)
        text = render_gate_mode_state_template(
            feat,
            description=f"{gate} test gate",
            enforcer_symbol="tests/test_parity_gate_ladder.py::test_parity_gate_shadow_writes_isolated",
            threshold_basis="§7.7 D2 test",
            current_stage="shadow",
            target_stage="advisory",
        )
        (ms_dir / f"{feat}.toml").write_text(f"# header comment\n{text}", encoding="utf-8")

    # Build a minimal eligible vs ineligible decision pair
    cases = [
        FamilyCase(
            case_id=f"pf5_{'pos' if i < 36 else 'neg'}_{i}",
            family="PF5",
            expected_positive=(i < 36),
            label_source="owner_confirmed" if (i < 5 or 36 <= i < 41) else "at_work",
            author_session_id="non-impl",
            description="c",
            payload={"gate": GATE_FAMILIES["PF5"][i % 3]},
        )
        for i in range(72)
    ]

    def _pf5_synth_eval(c: FamilyCase, disabled: frozenset[str]) -> bool:
        g = c.payload["gate"]
        if c.expected_positive:
            return g not in disabled
        return g in disabled

    rep = evaluate_family_promotion(
        "PF5",
        cases,
        _pf5_synth_eval,
        mode_state_dir=ms_dir,
        shadow_log_dir=tmp_path / "shadow_pf5",
        repo_root=REPO_ROOT,
    )
    assert rep.pooled_cleared is True
    for dec in rep.gate_results:
        promoted = promote_gate_mode_state(dec, ms_dir, expected_current_stage="shadow")
        loaded = load_gate_mode_state(promoted)
        assert loaded["ladder"]["current_stage"] == "advisory"
        assert loaded["promotion"]["target_stage"] == "enforce"
        assert "# header comment" in promoted.read_text(encoding="utf-8")

    # Re-promoting an already-advisory gate under expected_current_stage='shadow' fails closed
    with pytest.raises(GateLadderConfigError, match="expected 'shadow'"):
        promote_gate_mode_state(rep.gate_results[0], ms_dir, expected_current_stage="shadow")

    # Ineligible decision is refused
    import dataclasses

    bad_dec = dataclasses.replace(rep.gate_results[0], eligible_to_promote=False, blocking_reasons=["gate_misses:1"])
    with pytest.raises(GateLadderConfigError, match="Refusing to promote"):
        promote_gate_mode_state(bad_dec, ms_dir, expected_current_stage="advisory")
