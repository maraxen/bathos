"""Distributional breakdown, T3 (spec 261026 D3): `Sidecar.from_declaration` rebuilds the whole
parsed sidecar from the `run.started` declaration, replacing the lossy 7-field rebuild."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from bathos.runlog.emit import sidecar_declaration_for_event
from bathos.sidecar import OutcomeSpec, Sidecar, SidecarKind, compute_evalue, parse_sidecar

_RICH = textwrap.dedent("""
    [experiment]
    hypothesis = "h"
    stage_name = "exploration"
    novel = true
    claim_discriminates = ["H1"]
    claim_isolates = ["C1"]
    [observe]
    looking_for = "worst case"
    sanity = ["e_max_placement < 9"]
    outputs = ["per_unit.parquet"]
    planned_tests = 2
    [calibrate]
    quantity = "noise floor"
    [popper]
    null_pass_rate = 0.1
    alt_pass_rate = 0.9
    stopping_threshold = 20.0
    [popper.weights]
    pass = 1.0
    [reproduction]
    reproduces_paper = "doi:10.1/x"
    tolerance_pct = 5.0
    [controls]
    positive_outcome = ["pass"]
    [differential]
    knob = "SIGNAL"
    off = "0"
    on = "1"
    [requires]
    workload = "jax"
    artifact = "out/*.json"
    json_key = "meta.sha"
    must_equal = "HEAD"
    [budget]
    est_wall_s = 120.0
    n_units = 24
    [status]
    stale = false
    [[review.literature]]
    ref = "10.1/x"
    claim = "c"
    bears_on = "H1"
    disposition = "supports"
    [[review.implementation]]
    source = "repo/file.py"
    commit = "abc"
    what_was_checked = "loss"
    [outputs]
    roots = ["outputs/a"]
    [outcomes.pass]
    condition = "e_max_placement <= 0.5"
    decision = "go"
    reasoning = "r"
    adversarial_check = "e_max_placement__n_over = 0"
    source = "lit"
    [outcomes.fail]
    condition = "e_max_placement > 0.5"
    decision = "stop"
    reasoning = "r"
    is_residual = true
    [breakdown]
    unit = "binder"
    artifact = "per_unit.parquet"
    [breakdown.aggregates.e_max_placement]
    direction = "max"
    bound = 0.5
    margin = 0.05
    [result_schema]
    e_max_placement = "float"
    e_max_placement__worst_unit = "str"
    e_max_placement__second = "float"
    e_max_placement__median = "float"
    e_max_placement__n_units = "int"
    e_max_placement__n_over = "int"
    [result_schema_meta.e_max_placement]
    aggregate = true
""")


def _wire(decl: dict) -> dict:
    """What a reader of the append-only log sees: the declaration after a JSON round trip."""
    return json.loads(json.dumps(decl))


def test_full_round_trip_equals_the_parsed_sidecar(tmp_path: Path):
    path = tmp_path / "s.bth.toml"
    path.write_text(_RICH)
    original = parse_sidecar(path)
    restored = Sidecar.from_declaration(_wire(sidecar_declaration_for_event(original)))
    assert restored == original
    # the fields the old rebuild dropped, spot-checked by name
    assert restored.breakdown is not None
    assert restored.breakdown.aggregates["e_max_placement"].bound == 0.5
    assert restored.result_schema_meta == {"e_max_placement": {"aggregate": True}}
    assert restored.observe is not None and restored.observe.sanity == ["e_max_placement < 9"]
    assert restored.kind is SidecarKind.EXPERIMENT
    assert restored.requires is not None and restored.requires.must_equal == "HEAD"


def test_pre_v3_snapshot_without_breakdown_fields_loads(tmp_path: Path):
    """A `run.started` written before `[breakdown]` existed has no `breakdown` or
    `result_schema_meta` key (and, older still, none of the later blocks)."""
    path = tmp_path / "s.bth.toml"
    path.write_text(_RICH)
    decl = _wire(sidecar_declaration_for_event(parse_sidecar(path)))
    for key in ("breakdown", "result_schema_meta"):
        del decl[key]
    restored = Sidecar.from_declaration(decl)
    assert restored.breakdown is None
    assert restored.result_schema_meta == {}
    assert restored.outcomes["pass"].adversarial_check == "e_max_placement__n_over = 0"


def test_literal_old_seven_field_snapshot_still_drives_evalue():
    snapshot = {
        "kind": "experiment",
        "result_schema": {"x": "float"},
        "outcomes": {
            "pass": {"condition": "x > 0", "decision": "go", "reasoning": "r"},
            "fail": {
                "condition": "x <= 0",
                "decision": "stop",
                "reasoning": "r",
                "is_residual": True,
                "adversarial_check": None,
                "source": "",
                "multiple_comparisons_correction": "",
            },
        },
        "popper_null_pass_rate": 0.1,
        "popper_alt_pass_rate": 0.9,
        "popper_stopping_threshold": 20.0,
        "popper_weights": {},
    }
    sc = Sidecar.from_declaration(snapshot)
    assert isinstance(sc.outcomes["pass"], OutcomeSpec)
    assert sc.outcomes["fail"].is_residual is True
    assert compute_evalue(sc, "pass") == 9.0


def test_sparse_outcome_entries_read_missing_strings_as_empty():
    """The old rebuild defaulted absent strings to "" and a null entry to an empty table; real
    declarations (and the runlog fixtures) rely on both."""
    sc = Sidecar.from_declaration(
        {"result_schema": {}, "outcomes": {"a": {"condition": "x > 0"}, "b": None}}
    )
    assert sc.outcomes["a"] == OutcomeSpec(condition="x > 0", decision="")
    assert sc.outcomes["b"] == OutcomeSpec(condition="", decision="")


def test_unknown_keys_are_ignored_and_kind_defaults_to_experiment():
    sc = Sidecar.from_declaration({"result_schema": {}, "added_by_a_future_version": 1})
    assert sc.kind is SidecarKind.EXPERIMENT
    assert sc.breakdown is None



def test_pre_change_snapshot_without_stoichiometry_or_reagents_loads(tmp_path: Path):
    """Frozen pre-change `run.started` snapshot omitting stoichiometry & reagents loads cleanly."""
    path = tmp_path / "s.bth.toml"
    path.write_text(_RICH)
    decl = _wire(sidecar_declaration_for_event(parse_sidecar(path)))
    decl.pop("stoichiometry", None)
    decl.pop("reagents", None)
    restored = Sidecar.from_declaration(decl)
    assert restored.stoichiometry is None
    assert restored.reagents == {}


def test_round_trip_with_stoichiometry_and_reagents_equals_parsed(tmp_path: Path):
    rich_with_stoich = _RICH + textwrap.dedent(
        """
        [stoichiometry]
        schema_version = 1
        barcoding_mode = "pre_barcoded_vector"
        max_collision_prob = 0.05
        min_consensus_reads = 3.0
        min_template_ratio = 10.0
        target_reads = 100000
        min_group_size = 50

        [[stoichiometry.stages]]
        name = "dna_in"
        kind = "input_molecules"
        molecules = 1e8
        species = ["methylated_circular_vector"]

        [[stoichiometry.stages]]
        name = "cleanup"
        kind = "enzymatic_species_cleanup"
        depends_on = ["dna_in"]
        enzyme = "DpnI"

        [[stoichiometry.stages]]
        name = "colonies"
        kind = "colony_cfu"
        depends_on = ["cleanup"]
        colony_cfu = 1000.0

        [[stoichiometry.stages]]
        name = "bc"
        kind = "barcode_collision"
        depends_on = ["colonies"]
        barcode_diversity = 1000000

        [stoichiometry.subpools.pool_one]
        weight = 1.0
        min_group_size = 50

        [reagents.int_rxns]
        pack_rxns = 96
        experiment_rxns = 100
        pack_cost_usd = 50.0
        max_total_cost_usd = 100.0

        [reagents.float_rxns]
        pack_rxns = 3
        experiment_rxns = 0.9
        max_waste_fraction = 0.7
        """
    )
    path = tmp_path / "s_stoich.bth.toml"
    path.write_text(rich_with_stoich)
    original = parse_sidecar(path)
    restored = Sidecar.from_declaration(_wire(sidecar_declaration_for_event(original)))
    assert restored == original
    assert restored.stoichiometry is not None
    assert len(restored.stoichiometry.stages) == 4
    assert restored.stoichiometry.subpools["pool_one"].weight == 1.0
    assert restored.reagents["int_rxns"].experiment_rxns == 100
    assert restored.reagents["float_rxns"].experiment_rxns == 0.9


def test_round_trip_with_premises_and_pre_premises_hydration(tmp_path: Path):
    """D1/FR-1: Sidecar.from_declaration round-trips premises + OutcomeSpec/InvariantSpec.premises
    and hydrates pre-change declarations without premises as premises=()."""
    rich_with_premises = _RICH + textwrap.dedent(
        """
        [invariants.finite]
        condition = "e_max_placement >= 0"
        reasoning = "physical"
        premises = ["p_owner"]

        [[premises]]
        id = "p_owner"
        exclusion = "Excluded negative values"
        scope_restriction = "Non-negative domain"
        reason = "Physical lower bound"
        consequence = "Negative inputs unvalidated"
        decided_by = "owner_ruling"
        quote = "Restrict to non-negative domain."
        date = "2026-11-30"
        assumes_premises = ["p_agent"]

        [[premises]]
        id = "p_agent"
        scope_restriction = "Top 24 binders"
        reason = "Batch budget"
        consequence = "Tail binders unmeasured"
        decided_by = "agent_default"
        sensitivity_check = "not run"
        """
    )
    path = tmp_path / "s_premises.bth.toml"
    path.write_text(rich_with_premises, encoding="utf-8")
    original = parse_sidecar(path)
    decl = _wire(sidecar_declaration_for_event(original))
    restored = Sidecar.from_declaration(decl)
    assert restored == original
    assert len(restored.premises) == 2
    assert restored.premises[0].assumes_premises == ("p_agent",)
    assert restored.invariants["finite"].premises == ("p_owner",)

    # Backward compatibility: pre-change declaration lacking premises fields
    legacy_decl = _wire(sidecar_declaration_for_event(original))
    legacy_decl.pop("premises", None)
    for out_d in legacy_decl.get("outcomes", {}).values():
        out_d.pop("premises", None)
    for inv_d in legacy_decl.get("invariants", {}).values():
        inv_d.pop("premises", None)
    legacy_restored = Sidecar.from_declaration(legacy_decl)
    assert legacy_restored.premises == ()
    assert legacy_restored.invariants["finite"].premises == ()


def test_round_trip_with_calibration_estimand_nulls_and_assumptions(tmp_path: Path):
    """FR-1: Sidecar.from_declaration round-trips calibration_gate, estimand, nulls, assumptions,
    and threshold_convention, while legacy snapshots without them default cleanly."""
    rich_new = _RICH + textwrap.dedent(
        """
        [calibration_gate]
        status = "exempt"
        exempt_reason = "Direct exact count"

        [estimand]
        quantity = "mean e_max_placement [95% CI]"
        form = "interval"
        reported_with = ["ci_low", "ci_high"]
        coverage_run = "run_cov_1"
        coverage_tolerance = 0.04

        [[nulls]]
        name = "null_zero"
        role = "significance"
        matches_estimand = true
        prior_on_h0 = 0.25
        power_basis = "analytic n=100"
        decision_table = [
          { outcome = "reject", action = "accept effect" },
          { outcome = "fail_to_reject", action = "keep null" },
        ]

        [[assumptions]]
        id = "A_iid"
        claim = "independent replicates"
        source = "sim.py:42"
        status = "verified"
        probe = "run:probe_1"
        """
    )
    path = tmp_path / "s_new.bth.toml"
    path.write_text(rich_new, encoding="utf-8")
    original = parse_sidecar(path)
    decl = _wire(sidecar_declaration_for_event(original))
    restored = Sidecar.from_declaration(decl)
    assert restored == original
    assert restored.calibration_gate is not None
    assert restored.estimand is not None
    assert restored.estimand.reported_with == ("ci_low", "ci_high")
    assert len(restored.nulls) == 1
    assert len(restored.nulls[0].decision_table) == 2
    assert len(restored.assumptions) == 1

    # Legacy declaration without the new fields hydrates with None / ()
    legacy_decl = _wire(sidecar_declaration_for_event(original))
    for k in ("calibration_gate", "estimand", "nulls", "assumptions", "regression_threshold_convention"):
        legacy_decl.pop(k, None)
    legacy_restored = Sidecar.from_declaration(legacy_decl)
    assert legacy_restored.calibration_gate is None
    assert legacy_restored.estimand is None
    assert legacy_restored.nulls == ()
    assert legacy_restored.assumptions == ()
