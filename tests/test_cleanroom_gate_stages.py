"""AC-8.7: clean-room gate stages load beside the G-code stages (PF6)."""

from __future__ import annotations

from pathlib import Path

from bathos.parity.gate_ladder import (
    CLEANROOM_GATE_NAMES,
    GATE_FAMILIES,
    load_cleanroom_gate_stages,
    load_parity_gate_stages,
    render_gate_mode_state_template,
)

ENFORCER = "tests/test_cleanroom_gate_stages.py::test_configured_gate_is_read"


def _write_mode_state(directory: Path, feature: str, stage: str) -> None:
    text = render_gate_mode_state_template(
        feature,
        description=f"{feature} test record",
        enforcer_symbol=ENFORCER,
        threshold_basis="test basis",
        current_stage=stage,
        target_stage="advisory",
    )
    (directory / f"{feature}.toml").write_text(text, encoding="utf-8")


def test_missing_files_resolve_to_shadow_with_finding(tmp_path):
    stages, unconfigured = load_cleanroom_gate_stages(tmp_path)
    assert stages == {name: "shadow" for name in CLEANROOM_GATE_NAMES}
    assert set(unconfigured) == set(CLEANROOM_GATE_NAMES)


def test_configured_gate_is_read(tmp_path):
    _write_mode_state(tmp_path, "parity.cleanroom_exposure", "enforce")
    stages, unconfigured = load_cleanroom_gate_stages(tmp_path)
    assert stages["cleanroom_exposure"] == "enforce"
    assert "cleanroom_exposure" not in unconfigured
    assert stages["cleanroom_licence"] == "shadow"
    assert "cleanroom_licence" in unconfigured


def test_g_code_loader_unchanged(tmp_path):
    _write_mode_state(tmp_path, "parity.g08", "shadow")
    _write_mode_state(tmp_path, "parity.cleanroom_exposure", "enforce")
    assert set(load_parity_gate_stages(tmp_path)) == {"G08"}


def test_pf6_family_lists_five_gates():
    assert GATE_FAMILIES["PF6"] == CLEANROOM_GATE_NAMES
    assert set(CLEANROOM_GATE_NAMES) == {
        "clean_room_hook",
        "cleanroom_spec_review",
        "cleanroom_similarity",
        "cleanroom_licence",
        "cleanroom_exposure",
    }
