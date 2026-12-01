"""Tests for structured verdicts, scope validation, negative-claim lint gates, and #3352/#3354 contracts."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from bathos.cli_cyclopts import app
from bathos.errors import (
    EXCEPTION_TO_CODE,
    RESOLUTION_HINTS,
    BathosErrorCode,
    VerdictAddendumInvalidError,
    VerdictControlRequiredError,
    VerdictError,
    VerdictFailureClassInvalidError,
    VerdictInvalidError,
    VerdictNegativeUnbackedError,
    VerdictNotFoundError,
)
from bathos.linter import IssueSeverity, check_negative_verdicts
from bathos.mcp import (
    check_tool,
    doc_schema,
    lint_tool,
    mcp_lint_tool,
    mcp_verdict_validate_tool,
    verdict_validate_tool,
)
from bathos.verdicts import (
    CLOSURE_STRENGTHS,
    FAILURE_CLASSES,
    SYNTHETIC_OR_REAL_VALUES,
    is_placeholder_value,
    parse_addendum_file,
    parse_verdict_file,
    parse_verdict_scope,
    validate_verdict,
)
from tests._cyclopts_runner import CyclopticRunner

cli_runner = CyclopticRunner()


def _init_git_project(tmp_path: Path, extra_bth_toml: str = "") -> Path:
    repo = tmp_path / "proj"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "verdictproj"\nroot = "{repo}"\n{extra_bth_toml}',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def test_verdict_error_codes_and_hints_registered() -> None:
    expected = {
        "VerdictError": BathosErrorCode.VERDICT_INVALID,
        "VerdictInvalidError": BathosErrorCode.VERDICT_INVALID,
        "VerdictNotFoundError": BathosErrorCode.VERDICT_NOT_FOUND,
        "VerdictNegativeUnbackedError": BathosErrorCode.VERDICT_NEGATIVE_UNBACKED,
        "VerdictFailureClassInvalidError": BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID,
        "VerdictControlRequiredError": BathosErrorCode.VERDICT_CONTROL_REQUIRED,
        "VerdictAddendumInvalidError": BathosErrorCode.VERDICT_ADDENDUM_INVALID,
    }
    for cls_name, code in expected.items():
        assert EXCEPTION_TO_CODE[cls_name] == code
        assert RESOLUTION_HINTS[code].strip()
    assert issubclass(VerdictNegativeUnbackedError, VerdictError)
    assert issubclass(VerdictFailureClassInvalidError, VerdictError)
    assert issubclass(VerdictControlRequiredError, VerdictError)
    assert issubclass(VerdictAddendumInvalidError, VerdictError)
    assert issubclass(VerdictNotFoundError, VerdictError)


def test_scope_validation_rejects_booleans_and_bad_synthetic_or_real() -> None:
    with pytest.raises(VerdictInvalidError, match="boolean"):
        parse_verdict_scope({"n": True, "model": "F81"})
    with pytest.raises(VerdictInvalidError, match="boolean"):
        parse_verdict_scope({"L": False, "model": "F81"})
    with pytest.raises(VerdictInvalidError, match="boolean string"):
        parse_verdict_scope({"n": "true"})
    with pytest.raises(VerdictInvalidError, match="synthetic_or_real"):
        parse_verdict_scope({"n": 8, "synthetic_or_real": "hybrid"})
    assert SYNTHETIC_OR_REAL_VALUES == ("synthetic", "real", "both")
    assert CLOSURE_STRENGTHS == ("mechanism", "testbed", "instrument-caveated")
    assert FAILURE_CLASSES == (
        "objective_limited",
        "support_or_constraint_limited",
        "gradient_absent",
        "landscape_limited",
        "instrument_or_fitter",
        "undetermined",
    )

    scope = parse_verdict_scope(
        {
            "n": 8,
            "L": [300, 1000],
            "model": "JC",
            "regime": "identifiable",
            "synthetic_or_real": "synthetic",
            "family": "PDZ",
        }
    )
    assert scope.has_populated_axes() is True
    assert scope.to_dict()["family"] == "PDZ"


def test_placeholder_rejection_allows_none_with_reason() -> None:
    for bad in ("", "   ", "TBD", "todo", "N/A", "na", "none", "None.", "${REOPEN}", "TODO: fill"):
        assert is_placeholder_value(bad) is True, f"expected placeholder for {bad!r}"
    assert is_placeholder_value("none — full factorial over declared scope") is False
    assert is_placeholder_value("none - all axes swept") is False
    assert is_placeholder_value("Re-score with multi-start optimizer at L >= 1000") is False


def test_negative_testbed_missing_reopen_or_variables_fails_closed(tmp_path: Path) -> None:
    repo = _init_git_project(tmp_path)
    vdir = repo / ".bth" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)
    bad_path = vdir / "bad_testbed.toml"
    bad_path.write_text(
        """
# Schema: bathos-verdict-v1.0
schema_version = "1.0"
id = "bad-testbed"
outcome = "failed"
closure_strength = "testbed"
reopen_condition = "TBD"
variables_never_varied = []
failure_class = "undetermined"

[scope]
n = 8
model = "spectral_nj"
regime = "L=300"
synthetic_or_real = "synthetic"
""",
        encoding="utf-8",
    )

    res = verdict_validate_tool(str(bad_path), workspace_root=str(repo))
    assert res["ok"] is False
    assert res["error_code"] == BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value

    lint_res = cli_runner.invoke(app, ["lint", "--project-root", str(repo)])
    assert lint_res.exit_code == 1
    issues = check_negative_verdicts(repo)
    issue_names = {i.issue for i in issues if i.severity == IssueSeverity.ERROR}
    assert "negative_testbed_missing_reopen_condition" in issue_names
    assert "negative_scoped_missing_variables_never_varied" in issue_names


def test_mechanism_closure_rejects_undetermined_and_missing_control_or_mechanism(
    tmp_path: Path,
) -> None:
    repo = _init_git_project(tmp_path)
    vdir = repo / ".bth" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)
    bad_mech = vdir / "bad_mech.toml"
    bad_mech.write_text(
        """
schema_version = "1.0"
id = "bad-mech"
outcome = "falsified"
closure_strength = "mechanism"
mechanism = "none"
reopen_condition = "If a non-convex regularizer breaks harmonic convexity"
variables_never_varied = ["none — full factorial over declared scope"]
failure_class = "undetermined"
establishing_control = ""

[scope]
n = 20
model = "harmonic"
regime = "eps=1e-10"
synthetic_or_real = "real"
""",
        encoding="utf-8",
    )

    res = verdict_validate_tool(str(bad_mech), workspace_root=str(repo))
    assert res["ok"] is False
    assert res["error_code"] == BathosErrorCode.VERDICT_NEGATIVE_UNBACKED.value

    parsed = parse_verdict_file(bad_mech, workspace_root=repo)
    val = validate_verdict(parsed)
    assert val.ok is False
    assert any(i.issue == "negative_mechanism_missing_justification" for i in val.issues)


def test_bth_verdicts_and_locked_without_schema_version_fail_closed_while_legacy_exempt(
    tmp_path: Path,
) -> None:
    repo = _init_git_project(tmp_path)

    # 1. Legacy .praxia/verdicts fixture lacking schema_version, locked=true, and #3352/#3354 keys
    praxia_vdir = repo / ".praxia" / "verdicts"
    praxia_vdir.mkdir(parents=True, exist_ok=True)
    legacy_praxia = praxia_vdir / "legacy_note.toml"
    legacy_praxia.write_text(
        """
[verdict]
title = "Legacy exploratory negative note"
outcome = "failed"
""",
        encoding="utf-8",
    )

    # Default lint: INFO advisory, exit 0
    default_lint = lint_tool(project_root=str(repo))
    assert default_lint["ok"] is True
    assert any(i["issue"] == "legacy_verdict_unstructured" and i["severity"] == "info" for i in default_lint["issues"])

    # --legacy validate passes
    legacy_val = verdict_validate_tool(str(legacy_praxia), workspace_root=str(repo), legacy=True)
    assert legacy_val["ok"] is True

    # strict=True escalates legacy_verdict_unstructured to ERROR
    strict_lint = lint_tool(project_root=str(repo), strict=True)
    assert strict_lint["ok"] is False
    assert any(i["issue"] == "legacy_verdict_unstructured" and i["severity"] == "error" for i in strict_lint["issues"])

    # .bth.toml [lint.verdicts] strict_legacy = true also escalates and passes stoichiometry check
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "verdictproj"\nroot = "{repo}"\n\n[lint.verdicts]\nstrict_legacy = true\n',
        encoding="utf-8",
    )
    cfg_strict_lint = lint_tool(project_root=str(repo))
    assert cfg_strict_lint["ok"] is False
    chk = check_tool(project_root=str(repo), check_stoichiometry=True)
    assert chk.get("stoichiometry_ok", True) is True

    # Reset strict_legacy back to false for fail-closed tests
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "verdictproj"\nroot = "{repo}"\n',
        encoding="utf-8",
    )

    # 2. .bth/verdicts/*.toml omitting schema_version STILL fails closed
    bth_vdir = repo / ".bth" / "verdicts"
    bth_vdir.mkdir(parents=True, exist_ok=True)
    bth_no_ver = bth_vdir / "no_version.toml"
    bth_no_ver.write_text('outcome = "failed"\n', encoding="utf-8")
    assert lint_tool(project_root=str(repo))["ok"] is False

    # 3. locked = true in .praxia/verdicts missing outcome fails Rule N4 fail-closed
    bth_no_ver.unlink()
    locked_missing_outcome = praxia_vdir / "locked_no_outcome.toml"
    locked_missing_outcome.write_text("[verdict]\nlocked = true\ntitle = 'Missing outcome'\n", encoding="utf-8")
    l_res = lint_tool(project_root=str(repo))
    assert l_res["ok"] is False
    assert any(i["issue"] == "verdict_outcome_missing" and i["severity"] == "error" for i in l_res["issues"])


def test_valid_mechanism_and_testbed_negative_verdicts_pass(tmp_path: Path) -> None:
    repo = _init_git_project(tmp_path)
    vdir = repo / ".bth" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)

    valid_mech = vdir / "sp104_mech.toml"
    valid_mech.write_text(
        """
# Schema: bathos-verdict-v1.0
schema_version = "1.0"
id = "sp104-mech"
outcome = "objective_misspecified"
verdict_kind = "negative"
locked = true
closure_strength = "mechanism"
mechanism = "Harmonic extension places <1e-6 probability on true residue at pendant leaves"
reopen_condition = "If an equilibrium-frequency term or calibrated surrogate closes D_star at eps=1e-10"
variables_never_varied = ["Potts coupling off", "lambda_anchor = 1.0"]
failure_class = "objective_limited"
establishing_control = "run:79bf0bf5-967a-4c80-bc16-74d6ddbf10a4"

[scope]
n = 20
model = "harmonic_extension"
regime = "eps=1e-10"
synthetic_or_real = "real"
family = "PDZ"
""",
        encoding="utf-8",
    )

    res = verdict_validate_tool(str(valid_mech), workspace_root=str(repo))
    assert res["ok"] is True
    assert lint_tool(project_root=str(repo))["ok"] is True
    assert check_negative_verdicts(repo) == []


def test_failure_class_and_control_rejected_on_verdict_and_addendum_errors(tmp_path: Path) -> None:
    repo = _init_git_project(tmp_path)
    vdir = repo / ".bth" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)

    bad_fc = vdir / "bad_fc.toml"
    bad_fc.write_text(
        """
schema_version = "1.0"
id = "bad-fc"
outcome = "failed"
closure_strength = "testbed"
reopen_condition = "Re-run with 10x restarts"
variables_never_varied = ["seed_count"]
failure_class = "optimizer_vibes"

[scope]
n = 8
synthetic_or_real = "synthetic"
""",
        encoding="utf-8",
    )
    res_fc = verdict_validate_tool(str(bad_fc), workspace_root=str(repo))
    assert res_fc["ok"] is False
    assert res_fc["error_code"] == BathosErrorCode.VERDICT_FAILURE_CLASS_INVALID.value

    bad_ctrl = vdir / "bad_ctrl.toml"
    bad_ctrl.write_text(
        """
schema_version = "1.0"
id = "bad-ctrl"
outcome = "failed"
closure_strength = "testbed"
reopen_condition = "Re-run with 10x restarts"
variables_never_varied = ["seed_count"]
failure_class = "landscape_limited"
establishing_control = "N/A"

[scope]
n = 8
synthetic_or_real = "synthetic"
""",
        encoding="utf-8",
    )
    res_ctrl = verdict_validate_tool(str(bad_ctrl), workspace_root=str(repo))
    assert res_ctrl["ok"] is False
    assert res_ctrl["error_code"] == BathosErrorCode.VERDICT_CONTROL_REQUIRED.value

    bad_add = vdir / "bad_addendum.toml"
    bad_add.write_text(
        """
[addendum]
amends = "sp104-mech"
supersedes_claim = 123
reason = ""
""",
        encoding="utf-8",
    )
    with pytest.raises(VerdictAddendumInvalidError):
        parse_addendum_file(bad_add, workspace_root=repo)
    res_add = verdict_validate_tool(str(bad_add), workspace_root=str(repo))
    assert res_add["ok"] is False
    assert res_add["error_code"] == BathosErrorCode.VERDICT_ADDENDUM_INVALID.value


def test_doc_schema_and_mcp_lint_strict_wiring(tmp_path: Path) -> None:
    v_schema = asyncio.run(doc_schema(kind="verdict"))
    assert v_schema["ok"] is True
    assert "closure_strength" in v_schema["schema"]["properties"]
    assert v_schema["example"]["schema_version"] == "1.0"

    a_schema = asyncio.run(doc_schema(kind="addendum"))
    assert a_schema["ok"] is True
    assert "supersedes_claim" in a_schema["schema"]["properties"]
    assert a_schema["example"]["amends"]

    repo = _init_git_project(tmp_path)
    pdir = repo / ".praxia" / "verdicts"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "legacy.toml").write_text('outcome = "fail"\n', encoding="utf-8")

    mcp_res = asyncio.run(mcp_lint_tool(project_root=str(repo), strict=True))
    assert mcp_res["ok"] is False
    assert any(i["issue"] == "legacy_verdict_unstructured" for i in mcp_res["issues"])

    v_res = asyncio.run(
        mcp_verdict_validate_tool(path=str(pdir / "legacy.toml"), workspace_root=str(repo), legacy=True)
    )
    assert v_res["ok"] is True

    cli_out = cli_runner.invoke(app, ["verdict", "validate", str(pdir / "legacy.toml"), "--legacy", "--workspace-root", str(repo)])
    assert cli_out.exit_code == 0
    assert json.loads(json.dumps({"ok": True}))["ok"] is True
