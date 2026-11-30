"""Stored path forms (WP12c): home collapse, package-relative paths, and the scoped secret scan."""

from __future__ import annotations

from pathlib import Path

import pytest

from bathos.parity.pathdisplay import REDACTED, display_path, path_for_record


def test_home_directory_collapses_to_tilde(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert display_path(str(tmp_path / "proj" / "x.py")) == "~/proj/x.py"


def test_site_packages_file_is_stored_relative_to_its_root() -> None:
    raw = "/home/someone/venv/lib/python3.13/site-packages/scipy/optimize/_highs.py"
    assert display_path(raw) == "<site-packages>/scipy/optimize/_highs.py"
    assert "someone" not in display_path(raw)


def test_token_pattern_in_a_package_path_is_not_redacted() -> None:
    """`gh[pousr]_` matches the tail of `_highs_wrapper`; a package path must keep its name."""
    raw = "/venv/lib/python3.13/site-packages/scipy/optimize/_highs_wrapper.py"
    assert path_for_record(raw) == "<site-packages>/scipy/optimize/_highs_wrapper.py"


def test_secret_pattern_in_an_ordinary_path_redacts_that_path_only() -> None:
    secret = "ghp_" + "A" * 24
    assert path_for_record(f"/work/{secret}/train.py") == REDACTED


def test_plain_project_path_is_kept() -> None:
    assert path_for_record("/work/analysis/run.py") == "/work/analysis/run.py"


def test_token_assignment_in_a_project_directory_is_redacted() -> None:
    """Outside a package or stdlib root the wider credential-assignment pattern applies."""
    assert path_for_record("/work/token=abcd1234efgh/train.py") == REDACTED


def test_token_assignment_inside_site_packages_is_not_redacted() -> None:
    raw = "/venv/lib/python3.13/site-packages/pkg/token=abcd1234efgh/mod.py"
    assert path_for_record(raw) == "<site-packages>/pkg/token=abcd1234efgh/mod.py"


def test_token_assignment_inside_the_stdlib_is_not_redacted() -> None:
    import sysconfig

    stdlib = sysconfig.get_paths()["stdlib"]
    raw = f"{stdlib}/token=abcd1234efgh/mod.py"
    assert path_for_record(raw) == "<stdlib>/token=abcd1234efgh/mod.py"
