"""Unit and adversarial tests for #4147 Phase 1 declare-time HiTL dialogue."""

from __future__ import annotations

import ast
import json
import tomllib
from pathlib import Path
from typing import get_args

import pytest

from bathos.authoring.models import (
    ParityDataTier,
    ParityDeclarationPayload,
    ParityKind,
    ParityMode,
    ParityProng,
    ParityReferenceKind,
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
)
from bathos.parity.judgement import validate_recorded_judgement_without_actor_check
from bathos.parity.schema import (
    DATA_TIER_RANK,
    MODES,
    PARITY_KINDS,
    PRONGS,
    REFERENCE_KINDS,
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


def _decl_dict(record_id: str = "dialogue-record-v1") -> dict:
    return tomllib.loads(render_test_declaration(record_id))


def _write_decl(tmp_path: Path, data: dict | None = None, name: str = "demo.parity.bth.toml") -> Path:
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
        assert code.value == code.value.lower()
        assert "_" in code.value or code.value.islower()
        assert RESOLUTION_HINTS[code].strip()
    assert EXCEPTION_TO_CODE["ParityDialogueError"] == BathosErrorCode.OWNER_ATTESTATION_REQUIRED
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
    assert set(get_args(ParityReferenceKind)) == set(REFERENCE_KINDS)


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
    assert validate_declaration(parsed, allow_draft=True) == [] or validate_declaration(parsed) == []
    target = tmp_path / "authored.parity.bth.toml"
    result = author_parity_declaration(payload, target, force=True)
    assert result.ok, result.errors
    assert target.is_file()
    reparsed = tomllib.loads(target.read_text())
    assert reparsed["parity"]["record_id"] == data["parity"]["record_id"]


# --- AC-02 / tiering --------------------------------------------------------


def test_data_tier_rank_not_lexicographic() -> None:
    assert DATA_TIER_RANK["production_shape"] > DATA_TIER_RANK["toy"]
    assert "production_shape" < "toy"  # the lexicographic trap the classifier must not use
    decl = _decl_dict()
    decl["cell_plan"][0]["data_tier"] = "production_shape"
    decl["parity"]["badge_min_tier"] = "production_shape"
    assert classify_elicitation_tier(decl) == "F1"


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
    # sealed_dump has no identity.repo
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


# --- AC-04 anti-rubber-stamping --------------------------------------------


def test_concise_falsifiable_wrong_if_passes() -> None:
    items = check_wrong_if_tautological([_good_judgement(wrong_if="rank order flips")])
    assert items == []
    items = check_wrong_if_tautological([_good_judgement(wrong_if="ULP > 4")])
    assert items == []
    entropy = check_judgement_entropy_and_clones([_good_judgement(wrong_if="ULP > 4")])
    assert not any(i.code == "judgement_low_entropy" and "wrong_if" in i.message for i in entropy)


def test_tautological_wrong_if_refused() -> None:
    items = check_wrong_if_tautological([_good_judgement(wrong_if="if the test fails")])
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
    assert list(store.glob("**/*")) == [] or not any(
        p.suffix == ".jsonl" for p in store.rglob("*")
    )


# --- AC-02 CI replay / skip-dialogue ----------------------------------------


def test_skip_dialogue_f0_allowed() -> None:
    decl = _decl_dict()
    decl["parity"]["mode"] = "exploratory"
    ok, reason = skip_dialogue_allowed(decl, parity_store=None)
    assert ok, reason


def test_nontty_replay_of_stored_f1_judgements(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    store = tmp_path / "store"
    store.mkdir()
    seed_scaffold_judgements(store)
    data = tomllib.loads(path.read_text())
    ok, reason = skip_dialogue_allowed(data, parity_store=store)
    assert ok, reason
    rec = validate_recorded_judgement_without_actor_check(
        store, SCAFFOLD_USE_JUDGEMENT, "choose_metric"
    )
    assert rec.id == SCAFFOLD_USE_JUDGEMENT
    rec2 = validate_recorded_judgement_without_actor_check(
        store, SCAFFOLD_TOLERANCE_JUDGEMENT, "set_tolerance"
    )
    assert rec2.id == SCAFFOLD_TOLERANCE_JUDGEMENT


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


def test_f0_dialogue_run_authors_without_cloned_judgements(tmp_path: Path) -> None:
    path = _write_decl(tmp_path)
    data = tomllib.loads(path.read_text())
    data["parity"]["mode"] = "exploratory"
    path.write_text(render_parity_declaration(payload_from_declaration_dict(data)))
    result = run_parity_dialogue(path, non_interactive=True, declare=False)
    assert result.ok, result.error
    assert result.tier == "F0"
    assert result.authored_sha256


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


def test_cli_declare_without_dialogue_still_works_nontty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    path = _write_decl(tmp_path)
    store = tmp_path / "parity-store"
    store.mkdir()
    monkeypatch.setenv("BTH_ALLOW_IN_REPO_PARITY_STORE", "1")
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
    # declare captures git HEAD; tmp_path may not be a repo. Either a clean declare
    # or a structured git error is acceptable; the command must not prompt.
    assert "Confirm" not in result.output
    if result.exit_code == 0:
        payload = json.loads(result.output)
        assert "declaration_sha256" in payload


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


def test_payload_model_accepts_minimal_fields() -> None:
    payload = ParityDeclarationPayload(parity_record_id="x")
    assert payload.parity_schema_version == "1.0.0"
