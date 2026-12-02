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


def test_symlinked_home_collapses_both_lexical_and_canonical_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_home = tmp_path / "data" / "alice"
    real_home.mkdir(parents=True)
    link_home = tmp_path / "home_alice"
    link_home.symlink_to(real_home)
    monkeypatch.setenv("HOME", str(link_home))

    assert display_path(str(link_home)) == "~"
    assert display_path(str(real_home)) == "~"
    assert display_path(str(link_home / "proj" / "x.py")) == "~/proj/x.py"
    assert display_path(str(real_home / "proj" / "x.py")) == "~/proj/x.py"
    assert "alice" not in display_path(str(real_home / "proj" / "x.py"))


def test_symlinked_paths_under_home_and_pointing_into_home_collapse_to_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home_bob"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("HOME", str(home))

    in_home_link = home / "linked_out.py"
    in_home_link.symlink_to(outside / "target.py")
    assert display_path(str(in_home_link)) == "~/linked_out.py"

    outside_link = outside / "linked_in.py"
    outside_link.symlink_to(home / "secret.py")
    assert display_path(str(outside_link)) == "~/secret.py"
    assert "home_bob" not in display_path(str(outside_link))


def test_symlinked_site_packages_and_stdlib_resolve_by_realpath(tmp_path: Path) -> None:
    import sysconfig

    from bathos.parity import pathdisplay

    site_pkg = tmp_path / "venv" / "lib" / "python3.13" / "site-packages" / "pkg"
    site_pkg.mkdir(parents=True)
    target = site_pkg / "mod.py"
    target.write_text("X = 1\n", encoding="utf-8")
    link = tmp_path / "alias.py"
    link.symlink_to(target)
    assert display_path(str(link)) == "<site-packages>/pkg/mod.py"

    stdlib_link = tmp_path / "stdlib_alias"
    stdlib_link.symlink_to(sysconfig.get_paths()["stdlib"])
    pathdisplay._stdlib_root.cache_clear()
    try:
        assert display_path(str(stdlib_link / "os.py")) == "<stdlib>/os.py"
    finally:
        pathdisplay._stdlib_root.cache_clear()
