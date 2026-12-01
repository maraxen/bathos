"""Tests for #3354: negative-outcome failure_class taxonomy and establishing_control on postmortems."""

from __future__ import annotations

from pathlib import Path

import pytest

from bathos.linter import IssueSeverity, check_failure_taxonomy
from bathos.mcp import postmortem_get_tool
from bathos.postmortem import (
    parse_postmortem,
    scaffold_campaign_postmortem_template,
    scaffold_postmortem_template,
    validate_postmortem,
)
from bathos.verdicts import FAILURE_CLASSES


def _write_pm(
    tmp_path: Path,
    *,
    name: str = "pm.bth.postmortem.toml",
    fmt: int = 2,
    hypothesis_status: str = "refuted",
    verdict_override: str = "fail",
    extra_pm: str = "",
) -> Path:
    p = tmp_path / name
    p.write_text(
        f"""run_id = "11111111-2222-3333-4444-555555555555"
format = {fmt}

[postmortem]
hypothesis_status = "{hypothesis_status}"
verdict_override = "{verdict_override}"
summary = "Diagnostic postmortem"
status = "submitted"
{extra_pm}
""",
        encoding="utf-8",
    )
    return p


@pytest.mark.parametrize("fc", FAILURE_CLASSES)
def test_all_six_failure_classes_accepted_with_proper_control(tmp_path: Path, fc: str) -> None:
    ctrl = "" if fc == "undetermined" else "control_arm_f81"
    pm_path = _write_pm(
        tmp_path,
        extra_pm=f'failure_class = "{fc}"\nestablishing_control = "{ctrl}"\n',
    )
    pm = parse_postmortem(pm_path)
    assert pm.failure_class == fc
    assert pm.establishing_control == ctrl
    res = validate_postmortem(pm, workspace_root=tmp_path, postmortem_path=pm_path)
    assert res.ok is True
    if fc == "undetermined":
        assert any("weak_closure" in w for w in res.warnings)
    else:
        assert not any("weak_closure" in w for w in res.warnings)


def test_invalid_failure_class_rejected(tmp_path: Path) -> None:
    pm_path = _write_pm(
        tmp_path,
        extra_pm='failure_class = "unknown_reason"\nestablishing_control = "ctrl"\n',
    )
    pm = parse_postmortem(pm_path)
    res = validate_postmortem(pm, workspace_root=tmp_path)
    assert res.ok is False
    assert any("Invalid failure_class" in e.message for e in res.errors)


def test_non_string_failure_class_and_control_emit_shape_errors(tmp_path: Path) -> None:
    pm_path = _write_pm(
        tmp_path,
        extra_pm="failure_class = 42\nestablishing_control = true\n",
    )
    pm = parse_postmortem(pm_path)
    assert len(pm.shape_errors) == 2
    res = validate_postmortem(pm, workspace_root=tmp_path)
    assert res.ok is False
    assert any("failure_class must be a string" in e.message for e in res.errors)
    assert any("establishing_control must be a string" in e.message for e in res.errors)


@pytest.mark.parametrize("fc", ["objective_limited", "landscape_limited", "instrument_or_fitter"])
@pytest.mark.parametrize("bad_ctrl", ["", "TBD", "N/A", "none", "${CTRL}"])
def test_determined_failure_class_rejects_empty_or_placeholder_control(
    tmp_path: Path, fc: str, bad_ctrl: str
) -> None:
    pm_path = _write_pm(
        tmp_path,
        extra_pm=f'failure_class = "{fc}"\nestablishing_control = "{bad_ctrl}"\n',
    )
    pm = parse_postmortem(pm_path)
    res = validate_postmortem(pm, workspace_root=tmp_path)
    assert res.ok is False
    assert any("establishing_control" in e.message for e in res.errors)


def test_establishing_control_without_failure_class_fails(tmp_path: Path) -> None:
    pm_path = _write_pm(
        tmp_path,
        extra_pm='establishing_control = "run:deadbeef"\n',
    )
    pm = parse_postmortem(pm_path)
    res = validate_postmortem(pm, workspace_root=tmp_path)
    assert res.ok is False
    assert any("requires failure_class" in e.message for e in res.errors)


def test_run_ref_establishing_control_resolved_via_run_lookup(tmp_path: Path) -> None:
    pm_path = _write_pm(
        tmp_path,
        extra_pm='failure_class = "objective_limited"\nestablishing_control = "run:deadbeef"\n',
    )
    pm = parse_postmortem(pm_path)

    # Without run_lookup -> warning, ok=True
    no_lookup = validate_postmortem(pm, workspace_root=tmp_path)
    assert no_lookup.ok is True
    assert any("run-id check skipped" in w for w in no_lookup.warnings)

    # With run_lookup returning None -> error
    missing = validate_postmortem(pm, workspace_root=tmp_path, run_lookup=lambda _rid: None)
    assert missing.ok is False
    assert any("not found in catalog" in e.message for e in missing.errors)

    # With run_lookup returning an object -> ok=True
    found = validate_postmortem(pm, workspace_root=tmp_path, run_lookup=lambda _rid: object())
    assert found.ok is True


def test_legacy_format2_refuted_without_failure_class_warns_unless_strict_taxonomy(
    tmp_path: Path,
) -> None:
    pm_path = _write_pm(tmp_path)
    pm = parse_postmortem(pm_path)

    default_res = validate_postmortem(pm, workspace_root=tmp_path)
    assert default_res.ok is True
    assert any("omits failure_class" in w for w in default_res.warnings)

    strict_res = validate_postmortem(pm, workspace_root=tmp_path, strict_taxonomy=True)
    assert strict_res.ok is False
    assert any("omits failure_class" in e.message for e in strict_res.errors)

    # Linter check_failure_taxonomy mirrors default warning -> strict error
    warn_issues = check_failure_taxonomy(tmp_path)
    assert any(
        i.issue == "postmortem_missing_failure_class" and i.severity == IssueSeverity.WARNING
        for i in warn_issues
    )
    err_issues = check_failure_taxonomy(tmp_path, strict=True)
    assert any(
        i.issue == "postmortem_taxonomy_invalid" and i.severity == IssueSeverity.ERROR
        for i in err_issues
    )


def test_scaffolds_and_postmortem_get_include_failure_taxonomy(tmp_path: Path) -> None:
    pm1 = scaffold_postmortem_template("python train.py", "11112222-3333-4444-5555-666677778888", tmp_path)
    assert "failure_class" in pm1.read_text(encoding="utf-8")
    assert "establishing_control" in pm1.read_text(encoding="utf-8")

    pm2 = scaffold_campaign_postmortem_template("camp-123", tmp_path)
    assert "failure_class" in pm2.read_text(encoding="utf-8")
    assert "establishing_control" in pm2.read_text(encoding="utf-8")

    # Populate valid taxonomy and inspect via postmortem_get_tool
    _write_pm(
        tmp_path / ".bth" / "postmortems",
        name="run_9999.bth.postmortem.toml",
        extra_pm='failure_class = "landscape_limited"\nestablishing_control = "multistart_k32"\n',
    )
    got = postmortem_get_tool(
        run_id="11111111-2222-3333-4444-555555555555",
        workspace_root=str(tmp_path),
    )
    assert got["failure_class"] == "landscape_limited"
    assert got["establishing_control"] == "multistart_k32"
