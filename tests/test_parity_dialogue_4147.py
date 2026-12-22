"""Unit and adversarial tests for #4147 Phase 1 declare-time HiTL dialogue."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import get_args

import pytest

from bathos.authoring.ledger import LedgerAppendError, read_authoring_entries
from bathos.authoring.models import (
    ParityAmendmentPhase,
    ParityAssumptionStatus,
    ParityCheckKind,
    ParityCheckStatus,
    ParityComponentKind,
    ParityDataTier,
    ParityDeclarationPayload,
    ParityDistributionalProcedure,
    ParityInputClass,
    ParityInstrumentation,
    ParityKind,
    ParityLayerUnderTest,
    ParityMetricPoolingLayout,
    ParityMetricSource,
    ParityMode,
    ParityMultiplicity,
    ParityNcDomainScope,
    ParityNcExpectCellsMode,
    ParityPairing,
    ParityPoolingRule,
    ParityProng,
    ParityReferenceKind,
    ParityReferenceRole,
    ParityRngStrategy,
    ParityStrictness,
    ParityToleranceBasis,
)
from bathos.authoring.render import render_parity_declaration
from bathos.authoring.write import author_parity_declaration, payload_from_declaration_dict
from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS, BathosErrorCode, ParityDialogueError
from bathos.parity.dialogue import plan_parity_dialogue, run_parity_dialogue, skip_dialogue_allowed
from bathos.parity.dialogue_checks import (
    check_batch_rubber_stamp,
    check_judgement_entropy_and_clones,
    check_owner_attestation,
    check_tolerance_headroom,
    check_velocity_anomaly,
    check_wrong_if_tautological,
    classify_elicitation,
    classify_elicitation_tier,
    headroom_threshold,
    resolve_requested_tier,
    run_anti_rubber_stamp_gate,
)
from bathos.parity.judgement import (
    load_judgement,
    validate_recorded_judgement_without_actor_check,
)
from bathos.parity.schema import (
    AMENDMENT_PHASES,
    CHECK_KINDS,
    CHECK_STATUSES,
    COMPONENT_KINDS,
    DATA_TIER_RANK,
    DISTRIBUTIONAL_PROCEDURES,
    INPUT_CLASSES,
    INSTRUMENTATIONS,
    LAYERS_UNDER_TEST,
    METRIC_POOLING_LAYOUTS,
    METRIC_SOURCES,
    MODES,
    MULTIPLICITY_VALUES,
    PAIRINGS,
    PARITY_KINDS,
    POOLING_RULES,
    PRONGS,
    REFERENCE_KINDS,
    REFERENCE_ROLES,
    RNG_STRATEGIES,
    SPECIFICATION_KINDS,
    STRICTNESS_VALUES,
    TOLERANCE_BASES,
    validate_declaration,
)
from tests._parity_judgements import (
    SCAFFOLD_TOLERANCE_JUDGEMENT,
    SCAFFOLD_USE_JUDGEMENT,
    render_test_declaration,
    seed_scaffold_judgements,
)

AUTHORING = Path(__file__).resolve().parents[1] / "src" / "bathos" / "authoring"
_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")


def _decl_dict(record_id: str = "dialogue-record-v1") -> dict:
    return tomllib.loads(render_test_declaration(record_id))


def _write_decl(
    tmp_path: Path, data: dict | None = None, name: str = "demo.parity.bth.toml"
) -> Path:
    payload = payload_from_declaration_dict(data or _decl_dict())
    path = tmp_path / name
    path.write_text(render_parity_declaration(payload), encoding="utf-8")
    return path


def _good_judgement(**overrides: object) -> dict:
    rec = {
        "id": "jdg_aaaaaaaaaaaaaaaa",
        "step": "choose_metric",
        "subject": "use:score-main",
        "choice": "max_abs_diff",
        "rationale": "Elementwise max abs diff is what the declared float32 tolerance bounds.",
        "alternatives": [
            {"option": "spearman_rho", "why_set_aside": "rank only; values are compared"}
        ],
        "wrong_if": "rank order flips",
        "actor": {
            "kind": "agent",
            "name": "tester",
            "session_id": "sess-dialogue",
        },
        "created_at": "2026-12-21T00:00:00+00:00",
    }
    rec.update(overrides)
    return rec


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q", "."], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=path, check=True)
    (path / "README").write_text("parity dialogue fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "README"], cwd=path, check=True)
    subprocess.run(["git", "commit", "--no-verify", "-q", "-m", "init"], cwd=path, check=True)


def _full_schema_decl() -> dict:
    data = _decl_dict()
    data["implementation"]["paths"] = ["src/pkg/model.py"]
    data["implementation"]["third_party"] = False
    data["implementation"]["loads_trained_parameters"] = True
    data["implementation"]["weights"] = {
        "source_checkpoint_status": "attested_only",
        "artifact_path": "weights/model.bin",
        "artifact_sha256": "b7c1e4a90d2f6853c1a0e9b8d7c6a594837261504f3e2d1c0b9a887766554431",
    }
    data["reference"].append(
        {
            "id": "paper-spec",
            "role": "specification",
            "kind": "paper",
            "identity": {
                "sha256": "c8d2f5b01e3a7964d2b1f0c9e8d7b6a594837261504f3e2d1c0b9a8877665544"
            },
            "licence": "MIT",
        }
    )
    data["reference_set"] = {
        "authoritative": "upstream-ref",
        "authority_judgement": "jdg_cccccccccccccccc",
    }
    data["shared_stage"] = [
        {
            "id": "tokenize",
            "name": "tokenize",
            "library": "hf-tokenizers",
            "version": "0.20.0",
            "produces": "token_ids",
        }
    ]
    data["amendment"] = {
        "phase": "pre_results",
        "reason": "Clarify the owner-stated float32 floor before any results.",
        "judgement_id": "jdg_dddddddddddddddd",
    }
    data["use"][0]["pairing_unit"] = "residue"
    data["use"][0]["min_n"] = 8
    data["use"][0]["interval"] = "bootstrap"
    data["use"][0]["threshold"] = 0.5
    data["use"][0]["multiplicity"] = "holm"
    data["use"][0]["delta"] = 0.01
    data["use"][0]["independent_unit"] = "sequence"
    data["use"][0]["procedure"] = "tost"
    data["use"][0]["alpha"] = 0.05
    data["use"][0]["decision_function"] = "bathos.parity.decisions:always@builtin"
    data["use"][0]["quality_metric"] = "agreement_rate"
    data["use"][0]["quality_budget"] = 0.99
    data["use"][0]["gained_quantity"] = "wall_time"
    data["use"][0]["gained_measurement"] = "seconds"
    data["use"][0]["floor_multiple"] = 4.0
    data["use"][0]["rejects_with"] = ["ValueError", 2]
    data["use"][0]["report_in_scope_refused"] = True
    data["use"][0]["compare_refusal_codes"] = False
    data["use"][0]["stochastic"] = False
    data["use"][0]["tensor_dtypes"] = {"score": "float32"}
    data["use"][0]["allow_higher_precision_cast"] = False
    data["use"][0]["strict_tensor_keys"] = True
    data["use"][0]["metric"]["source"] = "builtin"
    data["use"][0]["metric"]["requires_scipy"] = False
    data["use"][0]["metric"]["pooling_layout"] = "concat_axis0"
    data["use"][0]["metric"]["kwargs"] = {"axis": 0}
    data["use"][0]["negative_control"]["expect_cells_mode"] = "exact"
    data["use"][0]["negative_control"]["domain_scope"] = "all_planned"
    data["tolerance"][0]["floor_multiple"] = 4.0
    data["tolerance"][0]["basis_evidence"] = {
        "run_id": "run_prod_71c2",
        "data_tier": "toy",
        "shapes": {"n": 8},
        "dtypes": {"score": "float32"},
        "dump_sha256": "d4e6a8c02f1b3957e6d5c4b3a291807f6e5d4c3b2a1908f7e6d5c4b3a291807a",
    }
    data["check"] = [
        {
            "id": "score-probe",
            "status": "required",
            "kind": "probe",
            "impl": "tests/parity/probes.py::score_probe@c4e8a1b93f27",
            "targets": ["score-main"],
            "positive_control": {
                "kind": "identity",
                "impl": "tests/parity/probes.py::score_probe@c4e8a1b93f27",
            },
            "negative_control": {
                "kind": "mutant",
                "impl": "tests/parity/mutants.py::example_mutant@c4e8a1b93f27",
                "expect": "fail",
            },
        }
    ]
    data["holdout"] = {"pool": "held-out", "permutation": 1, "floor": 0.1}
    data["provenance"] = {
        "modules": {
            "pkg.model": {
                "upstream": "https://github.com/bathos-tests/upstream",
                "relationship": "ported",
                "revision": "4f82c19b7d3e6a051c8f2b4d9e7a3c51b06d2e84",
                "licence": "MIT",
            }
        },
        "judgement_id": "jdg_eeeeeeeeeeeeeeee",
    }
    data["rng"] = {
        "strategy": "deterministic",
    }
    return data


# --- AC-11 error taxonomy ---------------------------------------------------


def test_dialogue_error_codes_are_lowercase_snake_and_registered() -> None:
    codes = [
        BathosErrorCode.OWNER_ATTESTATION_REQUIRED,
        BathosErrorCode.AGENT_IMPERSONATION_REFUSED,
        BathosErrorCode.JUDGEMENT_LOW_ENTROPY,
        BathosErrorCode.JUDGEMENT_CLONED_RATIONALE,
        BathosErrorCode.WRONG_IF_TAUTOLOGICAL,
        BathosErrorCode.TOLERANCE_HEADROOM_UNJUSTIFIED,
        BathosErrorCode.BATCH_RUBBER_STAMP_FORBIDDEN,
    ]
    for code in codes:
        assert _SNAKE.fullmatch(code.value)
        assert RESOLUTION_HINTS[code].strip()
    assert EXCEPTION_TO_CODE["ParityDialogueError"] == BathosErrorCode.DOCUMENT_INVALID
    err = ParityDialogueError("x", code=BathosErrorCode.WRONG_IF_TAUTOLOGICAL)
    assert err.error_code == "wrong_if_tautological"


# --- AC-01 / AC-11 authoring isolation + literal vocab ----------------------


def _bathos_imports(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend(a.name for a in node.names if a.name.startswith("bathos"))
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and node.module.startswith("bathos")
        ):
            found.append(node.module)
    return found


@pytest.mark.parametrize("module", ["models.py", "render.py"])
def test_authoring_isolation_holds_for_parity_payload(module: str) -> None:
    offending = [
        name
        for name in _bathos_imports((AUTHORING / module).read_text())
        if not name.startswith("bathos.authoring.")
    ]
    assert not offending


def test_copied_literal_vocabularies_match_schema() -> None:
    assert set(get_args(ParityProng)) == set(PRONGS)
    assert set(get_args(ParityMode)) == set(MODES)
    assert set(get_args(ParityDataTier)) == set(DATA_TIER_RANK)
    assert set(get_args(ParityKind)) == set(PARITY_KINDS)
    assert set(get_args(ParityToleranceBasis)) == set(TOLERANCE_BASES)
    assert set(get_args(ParityReferenceKind)) == set(REFERENCE_KINDS) | set(SPECIFICATION_KINDS)
    assert set(get_args(ParityAssumptionStatus)) == {"probed", "unprobed"}
    assert set(get_args(ParityReferenceRole)) == set(REFERENCE_ROLES)
    assert set(get_args(ParityLayerUnderTest)) == set(LAYERS_UNDER_TEST)
    assert set(get_args(ParityInstrumentation)) == set(INSTRUMENTATIONS)
    assert set(get_args(ParityStrictness)) == set(STRICTNESS_VALUES)
    assert set(get_args(ParityPairing)) == set(PAIRINGS)
    assert set(get_args(ParityPoolingRule)) == set(POOLING_RULES)
    assert set(get_args(ParityComponentKind)) == set(COMPONENT_KINDS)
    assert set(get_args(ParityRngStrategy)) == set(RNG_STRATEGIES)
    assert set(get_args(ParityAmendmentPhase)) == set(AMENDMENT_PHASES)
    assert set(get_args(ParityInputClass)) == set(INPUT_CLASSES)
    assert set(get_args(ParityMultiplicity)) == set(MULTIPLICITY_VALUES)
    assert set(get_args(ParityDistributionalProcedure)) == set(DISTRIBUTIONAL_PROCEDURES)
    assert set(get_args(ParityCheckStatus)) == set(CHECK_STATUSES)
    assert set(get_args(ParityCheckKind)) == set(CHECK_KINDS)
    assert set(get_args(ParityMetricSource)) == set(METRIC_SOURCES)
    assert set(get_args(ParityMetricPoolingLayout)) == set(METRIC_POOLING_LAYOUTS)
    assert set(get_args(ParityNcExpectCellsMode)) == {"exact", "subset"}
    assert set(get_args(ParityNcDomainScope)) == {"agreeing_only", "all_planned"}


def test_author_parity_declaration_unknown_keys_refused(tmp_path: Path) -> None:
    payload = payload_from_declaration_dict(_decl_dict()).model_dump()
    payload["not_a_real_field"] = "typo"
    target = tmp_path / "out.parity.bth.toml"
    result = author_parity_declaration(payload, target)
    assert result.ok is False
    assert result.unknown_keys
    assert not target.exists()


def test_author_parity_declaration_roundtrip(tmp_path: Path) -> None:
    data = _decl_dict()
    payload = payload_from_declaration_dict(data)
    rendered = render_parity_declaration(payload)
    parsed = tomllib.loads(rendered)
    assert validate_declaration(parsed) == []
    target = tmp_path / "authored.parity.bth.toml"
    result = author_parity_declaration(payload, target, force=True)
    assert result.ok, result.errors
    assert target.is_file()
    reparsed = tomllib.loads(target.read_text())
    assert reparsed["parity"]["record_id"] == data["parity"]["record_id"]


def test_full_schema_roundtrip_preserves_tables_and_per_kind_fields(tmp_path: Path) -> None:
    data = _full_schema_decl()
    payload = payload_from_declaration_dict(data)
    rendered = render_parity_declaration(payload)
    parsed = tomllib.loads(rendered)
    assert parsed["reference_set"]["authoritative"] == "upstream-ref"
    assert parsed["reference_set"]["authority_judgement"] == "jdg_cccccccccccccccc"
    assert parsed["shared_stage"][0]["library"] == "hf-tokenizers"
    assert parsed["amendment"]["phase"] == "pre_results"
    assert parsed["tolerance"][0]["basis_evidence"]["run_id"] == "run_prod_71c2"
    assert parsed["tolerance"][0]["floor_multiple"] == 4.0
    use = parsed["use"][0]
    for key in (
        "pairing_unit",
        "min_n",
        "interval",
        "threshold",
        "multiplicity",
        "delta",
        "independent_unit",
        "procedure",
        "alpha",
        "decision_function",
        "quality_metric",
        "quality_budget",
        "gained_quantity",
        "gained_measurement",
        "floor_multiple",
        "rejects_with",
        "tensor_dtypes",
        "allow_higher_precision_cast",
        "strict_tensor_keys",
    ):
        assert key in use
        assert use[key] == data["use"][0][key]
    assert use["metric"]["source"] == "builtin"
    assert use["metric"]["requires_scipy"] is False
    assert use["metric"]["pooling_layout"] == "concat_axis0"
    assert use["metric"]["kwargs"] == {"axis": 0}
    assert use["negative_control"]["expect_cells_mode"] == "exact"
    assert use["negative_control"]["domain_scope"] == "all_planned"
    assert parsed["implementation"]["weights"]["artifact_sha256"] == (
        "b7c1e4a90d2f6853c1a0e9b8d7c6a594837261504f3e2d1c0b9a887766554431"
    )
    assert parsed["implementation"]["loads_trained_parameters"] is True
    assert parsed["provenance"]["modules"]["pkg.model"]["relationship"] == "ported"
    assert parsed["check"][0]["id"] == "score-probe"
    assert parsed["holdout"]["pool"] == "held-out"
    assert validate_declaration(parsed) == []
    target = tmp_path / "full.parity.bth.toml"
    result = author_parity_declaration(payload, target, force=True)
    assert result.ok, result.errors
    assert result.unknown_keys == []


# --- AC-02 / tiering --------------------------------------------------------


def test_data_tier_rank_not_lexicographic() -> None:
    assert DATA_TIER_RANK["production_shape"] > DATA_TIER_RANK["toy"]
    assert "production_shape" < "toy"  # the lexicographic trap the classifier must not use
    decl = _decl_dict()
    decl["cell_plan"][0]["data_tier"] = "production_shape"
    decl["parity"]["badge_min_tier"] = "production_shape"
    assert classify_elicitation_tier(decl) == "F1"


def test_clean_room_level_claimed_is_f2() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "exploratory"
    decl["provenance"] = {"level_claimed": "L1"}
    assert classify_elicitation_tier(decl) == "F2"


def test_exploratory_is_f0() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "exploratory"
    assert classify_elicitation_tier(decl) == "F0"


def test_anti_downgrade_confirmatory_production_shape_never_f0() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "confirmatory"
    decl["parity"]["badge_min_tier"] = "production_shape"
    decl["cell_plan"][0]["data_tier"] = "toy"
    decl["tolerance"][0]["basis"] = "published_precision"
    decl["tolerance"][0].pop("judgement_id", None)
    assert classify_elicitation_tier(decl) != "F0"


def test_control_true_non_repo_reference_warns_and_is_not_f0() -> None:
    decl = _decl_dict()
    decl["parity"]["control"] = True
    decl["parity"]["mode"] = "exploratory"
    classified = classify_elicitation(decl)
    assert "suspicious_control_flag" in classified.warnings
    assert classified.tier != "F0"


def test_control_true_matching_repo_can_be_f0() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "confirmatory"
    decl["parity"]["control"] = True
    repo = decl["implementation"]["repo"]
    decl["reference"][0]["kind"] = "own_prior_version"
    decl["reference"][0]["identity"] = {"repo": repo, "commit": "a" * 40}
    decl["tolerance"][0]["basis"] = "published_precision"
    classified = classify_elicitation(decl)
    assert classified.tier == "F0"
    assert "suspicious_control_flag" not in classified.warnings


def test_headroom_threshold_unified() -> None:
    assert headroom_threshold("float32") == max(1e-2, 1e4 * 1.19e-7)
    assert headroom_threshold("float64") == max(1e-2, 1e4 * 2.22e-16)


def test_tier_downgrade_is_refused() -> None:
    with pytest.raises(ParityDialogueError) as exc:
        resolve_requested_tier("F2", "F1")
    assert exc.value.error_code == BathosErrorCode.INVALID_PARAM.value
    with pytest.raises(ParityDialogueError):
        resolve_requested_tier("F2", "F0")
    with pytest.raises(ParityDialogueError):
        resolve_requested_tier("F1", "F0")
    assert resolve_requested_tier("F1", "F2") == "F2"
    assert resolve_requested_tier("F0", "auto") == "F0"


def test_plan_refuses_tier_downgrade(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    plan = plan_parity_dialogue(path, tier="F0")
    assert plan.ok is False
    assert plan.error_code == BathosErrorCode.INVALID_PARAM.value


def test_exclusion_waiver_without_alias_map_is_f2() -> None:
    decl = _decl_dict()
    decl["waiver"] = [
        {
            "cell_selector": "score-main",
            "reason_code": "exclusion",
            "reason_text": "kernel is out of the compared surface",
            "judgement_id": "jdg_1111111111111111",
        }
    ]
    assert classify_elicitation_tier(decl) == "F2"


def test_exclusion_waiver_with_alias_map_provenance_is_not_forced_f2() -> None:
    decl = _decl_dict()
    sha = "a" * 64
    decl["registry"]["alias_map_sha256"] = sha
    decl["alias_map"] = [{"reason": "exclusion", "ref": "alias-1"}]
    decl["waiver"] = [
        {
            "cell_selector": "score-main",
            "reason_code": "exclusion",
            "reason_text": "kernel is out of the compared surface",
            "judgement_id": "jdg_1111111111111111",
            "alias_map_sha256": sha,
            "alias_ref": "alias-1",
        }
    ]
    assert classify_elicitation_tier(decl) != "F2"


# --- AC-04 anti-rubber-stamping --------------------------------------------


def test_concise_falsifiable_wrong_if_passes() -> None:
    items = check_wrong_if_tautological([_good_judgement(wrong_if="rank order flips")])
    assert items == []
    items = check_wrong_if_tautological([_good_judgement(wrong_if="ULP > 4")])
    assert items == []
    items = check_wrong_if_tautological([_good_judgement(wrong_if="atol > 1e-4")])
    assert items == []
    entropy = check_judgement_entropy_and_clones([_good_judgement(wrong_if="ULP > 4")])
    assert not any(i.code == "judgement_low_entropy" and "wrong_if" in i.message for i in entropy)


def test_tautological_wrong_if_refused() -> None:
    items = check_wrong_if_tautological([_good_judgement(wrong_if="if the test fails")])
    assert items
    assert items[0].code == BathosErrorCode.WRONG_IF_TAUTOLOGICAL.value


def test_tautological_wrong_if_with_bare_digit_refused() -> None:
    items = check_wrong_if_tautological([_good_judgement(wrong_if="if the test fails 1")])
    assert items
    assert items[0].code == BathosErrorCode.WRONG_IF_TAUTOLOGICAL.value


def test_cloned_rationale_across_subjects_refused() -> None:
    a = _good_judgement(subject="use:a", rationale="Same copied rationale text here now.")
    b = _good_judgement(
        id="jdg_bbbbbbbbbbbbbbbb",
        subject="use:b",
        rationale="Same copied rationale text here now.",
        wrong_if="atol exceeds 1e-3 on finite inputs",
    )
    items = check_judgement_entropy_and_clones([a, b])
    assert any(i.code == BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value for i in items)


def test_cloned_rationale_normalized_across_subjects_refused() -> None:
    a = _good_judgement(subject="use:a", rationale="Same copied rationale text here now.")
    b = _good_judgement(
        id="jdg_bbbbbbbbbbbbbbbb",
        subject="use:b",
        rationale="SAME copied rationale, text here now!",
        wrong_if="atol exceeds 1e-3 on finite inputs",
    )
    items = check_judgement_entropy_and_clones([a, b])
    assert any(i.code == BathosErrorCode.JUDGEMENT_CLONED_RATIONALE.value for i in items)


def test_low_entropy_prose_refused() -> None:
    items = check_judgement_entropy_and_clones(
        [_good_judgement(rationale="it is fine", wrong_if="bad")]
    )
    assert any(i.code == BathosErrorCode.JUDGEMENT_LOW_ENTROPY.value for i in items)


def test_owner_attestation_required_on_new_f2_synthesis() -> None:
    items = check_owner_attestation(
        [_good_judgement()],
        tier="F2",
        newly_synthesized=True,
        stdin_isatty=False,
        answers_supplied=True,
        owner_confirmed=False,
    )
    assert any(i.code == BathosErrorCode.OWNER_ATTESTATION_REQUIRED.value for i in items)


def test_agent_impersonation_refused_on_answers_person_actor() -> None:
    items = check_owner_attestation(
        [_good_judgement(actor={"kind": "person", "name": "Owner"})],
        tier="F1",
        newly_synthesized=True,
        stdin_isatty=False,
        answers_supplied=True,
    )
    assert any(i.code == BathosErrorCode.AGENT_IMPERSONATION_REFUSED.value for i in items)


def test_stored_judgement_replay_skips_owner_attestation() -> None:
    items = check_owner_attestation(
        [_good_judgement(actor={"kind": "person", "name": "Owner"})],
        tier="F2",
        newly_synthesized=False,
        stdin_isatty=False,
        answers_supplied=False,
    )
    assert items == []


def test_loose_owner_stated_tolerance_is_blocking_exception() -> None:
    decl = _decl_dict()
    decl["tolerance"][0]["atol"] = 1e-1
    decl["tolerance"][0]["rtol"] = 1e-1
    items = check_tolerance_headroom(decl)
    assert items
    assert items[0].blocking is True
    assert items[0].code == BathosErrorCode.TOLERANCE_HEADROOM_UNJUSTIFIED.value
    assert classify_elicitation_tier(decl) == "F2"


def test_headroom_ack_cannot_bypass_f2_without_owner_attestation() -> None:
    decl = _decl_dict()
    decl["tolerance"][0]["atol"] = 1e-1
    decl["tolerance"][0]["rtol"] = 1e-1
    report = run_anti_rubber_stamp_gate(
        decl,
        [_good_judgement()],
        tier="F2",
        newly_synthesized=True,
        stdin_isatty=False,
        answers_supplied=True,
        owner_confirmed=False,
        answers={"tolerance_headroom_ack": True},
    )
    assert report.ok is False
    assert any(
        i.code == BathosErrorCode.TOLERANCE_HEADROOM_UNJUSTIFIED.value for i in report.blocking
    )


def test_f2_batch_accept_all_refused() -> None:
    items = check_batch_rubber_stamp(
        {"response": "accept all"},
        tier="F2",
        exception_ids=["EX-TOL-LOOSE"],
    )
    assert items
    assert items[0].code == BathosErrorCode.BATCH_RUBBER_STAMP_FORBIDDEN.value


def test_velocity_anomaly_is_advisory_only() -> None:
    items = check_velocity_anomaly([0.2, 0.3, 0.1], edits=0, tier="F2")
    assert items
    assert items[0].blocking is False
    assert items[0].code == "rubber_stamp_velocity_warning"
    assert check_velocity_anomaly([0.2, 0.3, 0.1], edits=1, tier="F2") == []


def test_dialogue_refusal_writes_nothing(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    decl = _decl_dict()
    decl["tolerance"][0]["atol"] = 0.5
    path = _write_decl(tmp_path, decl)
    before = path.read_bytes()
    store = tmp_path / "store"
    store.mkdir()
    result = run_parity_dialogue(
        path,
        answers_path=None,
        non_interactive=True,
        parity_store=store,
        declare=False,
    )
    assert result.ok is False
    assert path.read_bytes() == before
    assert read_authoring_entries(tmp_path) == []
    assert list(store.rglob("*.jsonl")) == []


# --- AC-02 CI replay / skip-dialogue ----------------------------------------


def test_skip_dialogue_f0_allowed() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "exploratory"
    ok, reason, code = skip_dialogue_allowed(decl, parity_store=None)
    assert ok, reason
    assert code == ""


def test_skip_dialogue_f1_without_store_carries_specific_code() -> None:
    decl = _decl_dict()
    ok, reason, code = skip_dialogue_allowed(decl, parity_store=None)
    assert ok is False
    assert reason
    assert code == BathosErrorCode.OWNER_ATTESTATION_REQUIRED.value


def test_nontty_replay_of_stored_f1_judgements(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    seed_scaffold_judgements(store)
    data = tomllib.loads(path.read_text())
    ok, reason, code = skip_dialogue_allowed(data, parity_store=store)
    assert ok, reason
    assert code == ""
    rec = validate_recorded_judgement_without_actor_check(
        store, SCAFFOLD_USE_JUDGEMENT, "choose_metric"
    )
    assert rec.id == SCAFFOLD_USE_JUDGEMENT
    rec2 = validate_recorded_judgement_without_actor_check(
        store, SCAFFOLD_TOLERANCE_JUDGEMENT, "set_tolerance"
    )
    assert rec2.id == SCAFFOLD_TOLERANCE_JUDGEMENT


def test_nontty_declare_replays_preexisting_f1_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    _init_git_repo(tmp_path)
    path = _write_decl(tmp_path)
    store = tmp_path / "parity-store"
    store.mkdir()
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    seed_scaffold_judgements(store)
    result = CyclopticRunner().invoke(
        app,
        [
            "parity",
            "declare",
            str(path),
            "--parity-store",
            str(store),
            "--allow-in-repo-store",
            "--json",
        ],
    )
    assert "Confirm" not in result.output
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["declaration_sha256"]
    assert payload["head_commit"]
    assert payload["record_id"] == "dialogue-record-v1"


# --- plan / CLI / MCP envelopes --------------------------------------------


def test_plan_parity_dialogue_is_read_only(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    before = path.read_bytes()
    plan = plan_parity_dialogue(path)
    assert plan.ok
    assert plan.tier in {"F0", "F1", "F2"}
    assert len(plan.facets) == 8
    assert plan.facilitation.get("reason") == "phase1_noop"
    assert path.read_bytes() == before
    facet4 = next(f for f in plan.facets if f["n"] == 4)
    facet8 = next(f for f in plan.facets if f["n"] == 8)
    assert facet4["present"] is False
    assert facet8["present"] is False


def test_plan_facets_4_and_8_detect_real_presence(tmp_path: Path) -> None:
    data = _decl_dict()
    data["component"] = [
        {
            "id": "model",
            "parent": "",
            "kind": "model",
            "order": 0,
            "seam": {"adapter": "pkg.model:forward", "locator": "scores"},
        }
    ]
    data["assumption"] = [
        {
            "id": "a-floor",
            "text": "float32 noise stays under the owner floor",
            "load_bearing": True,
            "status": "unprobed",
            "probe": "measure ULP on toy inputs",
        }
    ]
    path = _write_decl(tmp_path, data)
    plan = plan_parity_dialogue(path)
    assert plan.ok
    facet4 = next(f for f in plan.facets if f["n"] == 4)
    facet8 = next(f for f in plan.facets if f["n"] == 8)
    assert facet4["present"] is True
    assert facet8["present"] is True


def test_f0_dialogue_run_authors_without_cloned_judgements(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    data = tomllib.loads(path.read_text())
    data["parity"]["mode"] = "exploratory"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)))
    store = tmp_path / "store"
    store.mkdir()
    result = run_parity_dialogue(path, non_interactive=True, declare=False, parity_store=store)
    assert result.ok, result.error
    assert result.tier == "F0"
    assert result.authored_sha256
    rec = load_judgement(store, result.judgement_ids[0])
    assert rec.step == "choose_metric"
    tol = load_judgement(store, result.judgement_ids[1])
    assert tol.step == "set_tolerance"


def test_f0_answers_person_actor_is_impersonation(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    data = tomllib.loads(path.read_text())
    data["parity"]["mode"] = "exploratory"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)))
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps(
            {
                "actor": {"kind": "person", "name": "Owner"},
                "judgements": [
                    _good_judgement(actor={"kind": "person", "name": "Owner"}),
                ],
            }
        ),
        encoding="utf-8",
    )
    before = path.read_bytes()
    result = run_parity_dialogue(
        path, answers_path=answers, non_interactive=True, declare=False
    )
    assert result.ok is False
    assert result.error_code == BathosErrorCode.AGENT_IMPERSONATION_REFUSED.value
    assert path.read_bytes() == before


def test_answers_plus_tty_owner_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CURSOR_AGENT", raising=False)
    path = _write_decl(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps(
            {
                "rationale": (
                    "Elementwise max abs diff is what the declared float32 tolerance bounds."
                ),
                "wrong_if": "rank order flips on score-main",
                "tolerance_rationale": (
                    "The owner-stated bound matches the declared float32 noise floor."
                ),
                "tolerance_wrong_if": "ULP > 4 on f32-owner",
            }
        ),
        encoding="utf-8",
    )
    prompts: list[str] = []

    def _fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "y"

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _fake_input)
    result = run_parity_dialogue(
        path,
        answers_path=answers,
        non_interactive=False,
        declare=False,
        parity_store=store,
        owner_name="Owner",
    )
    assert prompts, "TTY owner confirmation must still run when --answers supplies text"
    assert result.ok, result.error
    rec = load_judgement(store, result.judgement_ids[0])
    assert rec.actor.kind == "person"


def test_cli_dialogue_json_envelope(tmp_path: Path) -> None:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    path = _write_decl(tmp_path)
    data = tomllib.loads(path.read_text())
    data["parity"]["mode"] = "exploratory"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)))
    result = CyclopticRunner().invoke(
        app,
        ["parity", "dialogue", str(path), "--non-interactive", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["tier"] == "F0"


def test_cli_declare_without_dialogue_still_works_nontty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    _init_git_repo(tmp_path)
    path = _write_decl(tmp_path)
    store = tmp_path / "parity-store"
    store.mkdir()
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    seed_scaffold_judgements(store)
    result = CyclopticRunner().invoke(
        app,
        [
            "parity",
            "declare",
            str(path),
            "--parity-store",
            str(store),
            "--allow-in-repo-store",
            "--json",
        ],
    )
    assert "Confirm" not in result.output
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["declaration_sha256"]
    assert payload["record_id"] == "dialogue-record-v1"


def test_cli_tier_downgrade_refused(tmp_path: Path) -> None:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    path = _write_decl(tmp_path)
    result = CyclopticRunner().invoke(
        app,
        ["parity", "dialogue", str(path), "--tier", "F0", "--non-interactive", "--json"],
    )
    assert result.exit_code != 0
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error_code"] == BathosErrorCode.INVALID_PARAM.value


def test_judgements_recorded_before_declare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    path = _write_decl(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
    seed_scaffold_judgements(store)
    from bathos.parity import declare as declare_mod

    real_declare = declare_mod.declare_parity_record
    seen: dict[str, str] = {}

    def _declare(decl_path, *, parity_store=None, **kwargs):
        rec = validate_recorded_judgement_without_actor_check(
            store, SCAFFOLD_USE_JUDGEMENT, "choose_metric"
        )
        seen["use"] = rec.id
        return real_declare(decl_path, parity_store=parity_store, **kwargs)

    monkeypatch.setattr(declare_mod, "declare_parity_record", _declare)
    result = run_parity_dialogue(
        path,
        non_interactive=True,
        declare=True,
        parity_store=store,
    )
    assert seen.get("use") == SCAFFOLD_USE_JUDGEMENT
    assert result.ok, result.error
    assert result.declared is True


def test_draft_save_and_resume(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    data = tomllib.loads(path.read_text())
    data["parity"]["mode"] = "exploratory"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)))
    store = tmp_path / "store"
    store.mkdir()
    first = run_parity_dialogue(
        path, non_interactive=True, draft=True, parity_store=store, declare=False
    )
    assert first.ok, first.error
    assert first.draft is True
    draft_path = Path(first.declaration_path)
    assert draft_path.is_file()
    state_files = list((store / "dialogues").glob("*.state.json"))
    assert len(state_files) == 1
    state = json.loads(state_files[0].read_text(encoding="utf-8"))
    assert state["inputs_sha256"]
    assert "clean_room_partition" in state
    draft_path.write_text(
        draft_path.read_text(encoding="utf-8").replace(
            "dialogue-record-v1", "dialogue-record-v1"
        ),
        encoding="utf-8",
    )
    second = run_parity_dialogue(
        path, non_interactive=True, draft=True, parity_store=store, declare=False
    )
    assert second.ok, second.error
    assert second.draft is True
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    refused = run_parity_dialogue(
        path, non_interactive=True, draft=True, parity_store=store, declare=False
    )
    assert refused.ok is False
    assert "inputs_sha256" in (refused.error or "")


def test_ledger_rollback_on_append_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    payload = payload_from_declaration_dict(_decl_dict())
    target = tmp_path / "rollback.parity.bth.toml"

    def _boom(**_kwargs):
        raise LedgerAppendError("forced ledger failure")

    monkeypatch.setattr("bathos.authoring.write._record_mutation", _boom)
    result = author_parity_declaration(
        payload, target, force=True, workspace_root=tmp_path
    )
    assert result.ok is False
    assert not target.exists()
    assert read_authoring_entries(tmp_path) == []


def test_mcp_dialogue_plan_and_author_envelopes(tmp_path: Path) -> None:
    from bathos.mcp import parity_author_declaration_tool, parity_dialogue_plan_tool

    path = _write_decl(tmp_path)
    plan = parity_dialogue_plan_tool(declaration_path=str(path))
    assert plan["ok"] is True
    assert plan["tier"] in {"F0", "F1", "F2"}
    payload = payload_from_declaration_dict(tomllib.loads(path.read_text())).model_dump()
    target = tmp_path / "mcp.parity.bth.toml"
    env = parity_author_declaration_tool(
        payload, str(target), force=True, workspace_root=str(tmp_path)
    )
    assert env["ok"] is True
    assert target.is_file()
    assert "error_code" in env


def test_mcp_author_declaration_wrapper_requires_write_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.mcp import mcp_parity_author_declaration_tool, mcp_parity_dialogue_plan_tool

    assert "token" in inspect.signature(mcp_parity_author_declaration_tool).parameters
    assert "token" not in inspect.signature(mcp_parity_dialogue_plan_tool).parameters
    monkeypatch.setenv("BTH_MCP_REQUIRE_TOKEN", "1")
    path = _write_decl(tmp_path)
    payload = payload_from_declaration_dict(tomllib.loads(path.read_text())).model_dump()
    target = tmp_path / "mcp-token.parity.bth.toml"
    env = asyncio.run(
        mcp_parity_author_declaration_tool(
            payload=payload,
            target=str(target),
            force=True,
            workspace_root=str(tmp_path),
        )
    )
    assert env["ok"] is False
    assert env["error_code"] == BathosErrorCode.AUTH_ERROR.value
    assert not target.exists()


def test_payload_model_accepts_minimal_fields() -> None:
    payload = ParityDeclarationPayload(parity_record_id="x")
    assert payload.parity_schema_version == "1.0.0"


def test_rng_roundtrip_excludes_forbidden_top_level_keys() -> None:
    data = _full_schema_decl()
    data["rng"] = {
        "strategy": "deterministic",
        "transform": "legacy-ignored",
        "judgement_id": "jdg_1111222233334444",
    }
    payload = payload_from_declaration_dict(data)
    rendered = render_parity_declaration(payload)
    parsed = tomllib.loads(rendered)
    assert "transform" not in parsed["rng"]
    assert "judgement_id" not in parsed["rng"]
    rng_issues = [i for i in validate_declaration(parsed) if i.path.startswith("rng")]
    assert rng_issues == []


def test_clean_room_split_writes_pinned_verifier_toml_and_strips_main(tmp_path: Path) -> None:
    from bathos.parity.dialogue import _split_clean_room_verifier_toml
    from bathos.parity.schema import load_verifier_only_toml, validate_verifier_only_toml

    data = _full_schema_decl()
    data["provenance"]["level_claimed"] = "blind_spec"
    data["provenance"]["verifier_sessions"] = ["vsess_01"]
    data["provenance"]["live_reference"] = {"kind": "upstream_live", "url": "https://example.org/ref"}
    data["component"] = [
        {
            "id": "root",
            "kind": "system",
            "order": 0,
            "seam": {"adapter": "python_callable", "locator": "pkg:run"},
            "reference_seam": {"adapter": "python_callable", "locator": "ref:run"},
        }
    ]
    out_path = tmp_path / "clean.parity.bth.toml"
    split = _split_clean_room_verifier_toml(data, out_path)
    assert split is not None
    v_path, digest = split
    assert v_path.is_file()
    assert hashlib.sha256(v_path.read_bytes()).hexdigest() == digest
    assert "verifier_sessions" not in data["provenance"]
    assert "live_reference" not in data["provenance"]
    assert "reference_seam" not in data["component"][0]
    assert data["provenance"]["verifier_only_toml_sha256"] == digest
    loaded = load_verifier_only_toml(v_path, expected_sha256=digest)
    assert loaded["verifier_sessions"] == ["vsess_01"]
    assert loaded["reference_seam"]["root"] == {"adapter": "python_callable", "locator": "ref:run"}
    issues = validate_verifier_only_toml(
        loaded,
        implementer_sessions=data["provenance"].get("implementer_sessions") or [],
        spec_author=data["provenance"].get("spec_author"),
        component_ids=["root"],
    )
    assert issues == []


def test_alias_map_proves_waiver_requires_matching_sha_and_row() -> None:
    from bathos.parity.dialogue_checks import _alias_map_proves_waiver

    base_decl = {
        "registry": {"alias_map_sha256": "aaa111"},
        "alias_map": [{"ref": "knob_x", "reason": "exclusion"}],
    }
    good = {
        "reason_code": "exclusion",
        "alias_map_sha256": "aaa111",
        "alias_ref": "knob_x",
    }
    wrong_row = {
        "reason_code": "exclusion",
        "alias_map_sha256": "aaa111",
        "alias_ref": "other_knob",
    }
    missing_sha = {"reason_code": "exclusion", "alias_ref": "knob_x"}
    wrong_sha = {
        "reason_code": "exclusion",
        "alias_map_sha256": "bbb222",
        "alias_ref": "knob_x",
    }
    assert _alias_map_proves_waiver(base_decl, good) is True
    assert _alias_map_proves_waiver(base_decl, wrong_row) is False
    assert _alias_map_proves_waiver(base_decl, missing_sha) is False
    assert _alias_map_proves_waiver(base_decl, wrong_sha) is False


def test_plan_surfaces_all_exception_classes(tmp_path: Path) -> None:
    data = _full_schema_decl()
    data["parity"]["mode"] = "confirmatory"
    data["parity"]["control"] = True
    data["cell_plan"] = [
        {
            **dict(data["cell_plan"][0]),
            "data_tier": "production_shape",
        }
    ]
    data["reference"] = [
        {"id": "ext", "role": "comparator", "kind": "sealed_dump", "identity": {"dump_sha256": "d" * 64}, "licence": "MIT"}
    ]
    data["assumption"] = [
        {"id": "a1", "text": "stationary distribution", "load_bearing": True, "status": "unprobed"}
    ]
    data["waiver"] = [
        {"cell_selector": "c1", "reason_code": "out_of_scope", "reason_text": "excluded"}
    ]
    data["provenance"]["level_claimed"] = "blind_spec"
    data["provenance"]["verifier_sessions"] = ["vsess_01"]
    path = tmp_path / "plan.parity.bth.toml"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)), encoding="utf-8")
    # Inject inline verifier_sessions directly to test EX-CLEANROOM-SPLIT detection on load
    text = path.read_text(encoding="utf-8").replace(
        "[provenance]\n", '[provenance]\nverifier_sessions = ["vsess_01"]\n', 1
    )
    path.write_text(text, encoding="utf-8")
    plan = plan_parity_dialogue(path)
    codes = {e["code"] for e in plan.exceptions}
    assert "suspicious_control_flag" in codes
    assert "EX-ASSUMPTION-UNPROBED" in codes
    assert "EX-WAIVER-UNPROVED" in codes
    assert "EX-CLEANROOM-SPLIT" in codes


def test_synthesis_and_writeback_cover_extra_judgement_steps() -> None:
    from bathos.parity.dialogue import _apply_minted_judgement_ids, _synthesize_judgements
    from bathos.parity.judgement import parse_judgement

    decl = {
        "use": [{"id": "u1", "parity_kind": "within_tolerance"}],
        "tolerance": [{"id": "t1", "dtype": "float32", "atol": 1e-5, "rtol": 1e-5}],
        "waiver": [{"cell_selector": "c1", "reason_code": "out_of_scope", "reason_text": "skip c1"}],
        "reference_set": {"authoritative": "upstream-ref"},
        "provenance": {"level_claimed": "blind_spec"},
        "amendment": {"phase": "pre_results", "reason": "clarify axis bounds before anchor"},
        "discrepancies": [{"id": "d1", "kind": "ambiguity", "reason": "tie break rule"}],
    }
    judgements = _synthesize_judgements(decl, {}, actor={"kind": "person", "name": "alice"})
    steps = {j["step"] for j in judgements}
    assert {
        "choose_metric",
        "set_tolerance",
        "waive_cell",
        "select_authoritative_source",
        "issue_clean_room",
        "amend",
        "resolve_discrepancy",
    } <= steps
    for body in judgements:
        parsed = parse_judgement(body)
        assert parsed.id.startswith("jdg_")
    _apply_minted_judgement_ids(decl, judgements)
    assert decl["waiver"][0]["judgement_id"].startswith("jdg_")
    assert decl["reference_set"]["authority_judgement"].startswith("jdg_")
    assert decl["provenance"]["judgement_id"].startswith("jdg_")
    assert decl["amendment"]["judgement_id"].startswith("jdg_")
    assert decl["discrepancies"][0]["judgement_id"].startswith("jdg_")
