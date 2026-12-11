"""Tests for cross-repo parity mode-state resolution and CLI --mode-state-dir wiring."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cisternal.shadow.resolution import ResolutionError

from bathos.parity import gate_ladder
from bathos.parity.axes import APPLICABLE_G_CODES
from bathos.parity.gate_ladder import load_parity_gate_stages


def test_cross_repo_layer4_without_parity_files_falls_back_to_bathos_mode_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cisternal Layer 4 points to another project's mode_state without parity.*.toml, fall back to bathos."""
    foreign_ms = tmp_path / "foreign_mode_state"
    foreign_ms.mkdir()
    (foreign_ms / "maraxiom.foo.toml").write_text(
        '[feature]\nname = "maraxiom.foo"\n', encoding="utf-8"
    )

    ext_repo = tmp_path / "external_repo"
    ext_repo.mkdir()

    monkeypatch.setattr(
        gate_ladder,
        "resolve_mode_state_dir",
        lambda **_kwargs: SimpleNamespace(path=foreign_ms, layer=4, provenance="test"),
    )

    stages = load_parity_gate_stages(mode_state_dir=None, start_dir=ext_repo)
    assert set(stages.keys()) >= set(APPLICABLE_G_CODES)
    assert all(stages[code] == "advisory" for code in APPLICABLE_G_CODES)


def test_explicit_empty_mode_state_dir_stays_empty(tmp_path: Path) -> None:
    """Explicit mode_state_dir that is empty must return {} without falling back."""
    empty_dir = tmp_path / "empty_ms"
    empty_dir.mkdir()
    assert load_parity_gate_stages(mode_state_dir=empty_dir) == {}


def test_packaged_wheel_mode_state_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When repo .praxia/mode_state is absent, fall back to packaged parity/_mode_state."""
    fake_pkg = tmp_path / "site_packages" / "bathos" / "parity"
    fake_pkg.mkdir(parents=True)
    wheel_ms = fake_pkg / "_mode_state"
    wheel_ms.mkdir()
    (wheel_ms / "parity.g01.toml").write_text(
        gate_ladder.render_gate_mode_state_template(
            "parity.g01",
            description="G01 schema",
            enforcer_symbol="bathos.parity.schema:validate_declaration",
            threshold_basis="test basis",
            current_stage="advisory",
        ),
        encoding="utf-8",
    )
    fake_gate_ladder = fake_pkg / "gate_ladder.py"
    fake_gate_ladder.write_text("# stub", encoding="utf-8")

    monkeypatch.setattr(gate_ladder, "__file__", str(fake_gate_ladder))
    monkeypatch.setattr(
        gate_ladder,
        "resolve_mode_state_dir",
        lambda **_kwargs: (_ for _ in ()).throw(ResolutionError("Layer 5 (off): unset")),
    )

    stages = load_parity_gate_stages(mode_state_dir=None, start_dir=tmp_path / "ext")
    assert stages == {"G01": "advisory"}


def test_cli_grade_and_report_accept_mode_state_dir_flag() -> None:
    """bth parity grade / report build / report verify expose --mode-state-dir cleanly."""
    for args in (
        ["-m", "bathos.cli_cyclopts", "parity", "grade", "--help"],
        ["-m", "bathos.cli_cyclopts", "parity", "report", "build", "--help"],
        ["-m", "bathos.cli_cyclopts", "parity", "report", "verify", "--help"],
    ):
        proc = subprocess.run(
            [sys.executable, *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "--mode-state-dir" in proc.stdout


def test_cli_grade_with_explicit_mode_state_dir_propagates_to_readiness(
    tmp_path: Path,
) -> None:
    """Explicit --mode-state-dir flows through bth parity grade -> result JSON gates[]."""
    from tests.test_parity_wp50 import _build_ready_fixture

    fx = _build_ready_fixture(tmp_path, stage_default="advisory")
    out_res = tmp_path / "graded_cli.result.json"
    out_rep = tmp_path / "graded_cli.report.json"

    proc_grade = subprocess.run(
        [
            sys.executable,
            "-m",
            "bathos.cli_cyclopts",
            "parity",
            "grade",
            str(fx["decl_path"]),
            "--parity-store",
            str(fx["store"]),
            "--catalog-dir",
            str(fx["cat"]),
            "--mode-state-dir",
            str(fx["msd"]),
            "--out",
            str(out_res),
            "--no-track",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_grade.returncode == 0, proc_grade.stdout + proc_grade.stderr
    res_obj = json.loads(out_res.read_text(encoding="utf-8"))
    assert res_obj["clauses"][0]["axes"]["assurance"]["lowest_stage"] == "advisory"

    proc_build = subprocess.run(
        [
            sys.executable,
            "-m",
            "bathos.cli_cyclopts",
            "parity",
            "report",
            "build",
            str(out_res),
            "--decl-path",
            str(fx["decl_path"]),
            "--parity-store",
            str(fx["store"]),
            "--catalog-dir",
            str(fx["cat"]),
            "--mode-state-dir",
            str(fx["msd"]),
            "--out",
            str(out_rep),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_build.returncode == 0, proc_build.stdout + proc_build.stderr

    proc_verify = subprocess.run(
        [
            sys.executable,
            "-m",
            "bathos.cli_cyclopts",
            "parity",
            "report",
            "verify",
            str(out_rep),
            "--result-path",
            str(out_res),
            "--decl-path",
            str(fx["decl_path"]),
            "--parity-store",
            str(fx["store"]),
            "--catalog-dir",
            str(fx["cat"]),
            "--mode-state-dir",
            str(fx["msd"]),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_verify.returncode == 0, proc_verify.stdout + proc_verify.stderr
    assert json.loads(proc_verify.stdout)["verified"] is True
