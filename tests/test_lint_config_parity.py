"""Verify bathos pyproject.toml complies with cisternal's canonical lint baseline."""

from pathlib import Path

import pytest


def test_pyproject_matches_cisternal_lint_baseline() -> None:
    lint_config = pytest.importorskip(
        "cisternal.lint_config",
        reason="requires cisternal with lint_config baseline",
    )
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    result = lint_config.check_pyproject_lint_config(pyproject_path)
    assert result.ok, result.format_text()
