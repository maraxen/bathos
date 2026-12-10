"""Tests for the optional ``[implementation] paths`` field (clean-room OD-CR13, CR-1)."""

from __future__ import annotations

import tomllib

import pytest

from bathos.parity.schema import implementation_paths, validate_declaration
from tests._parity_judgements import render_test_declaration


def _decl() -> dict:
    return tomllib.loads(render_test_declaration("demo-paths-v1"))


def _path_issues(decl: dict) -> list:
    return [i for i in validate_declaration(decl) if i.code == "G01_IMPL_PATHS"]


@pytest.mark.parametrize("bad", ["src/*.py", "/abs", "a/../b", "./src", "src/", ""])
def test_invalid_path_entry_is_refused(bad: str) -> None:
    decl = _decl()
    decl["implementation"]["paths"] = [bad]
    issues = _path_issues(decl)
    assert issues, f"expected G01_IMPL_PATHS for {bad!r}"
    assert all(i.path == "implementation.paths" for i in issues)


@pytest.mark.parametrize("bad", [[], "src/pkg", [1]])
def test_paths_must_be_a_nonempty_list_of_strings(bad: object) -> None:
    decl = _decl()
    decl["implementation"]["paths"] = bad
    issues = _path_issues(decl)
    assert issues
    assert all(i.path == "implementation.paths" for i in issues)


def test_duplicate_path_is_refused() -> None:
    decl = _decl()
    decl["implementation"]["paths"] = ["src/pkg", "src/pkg"]
    issues = _path_issues(decl)
    assert any("duplicate" in i.message for i in issues)


def test_valid_paths_validate_and_are_returned() -> None:
    decl = _decl()
    decl["implementation"]["paths"] = ["src/pkg", "README.md"]
    assert _path_issues(decl) == []
    assert validate_declaration(decl) == []
    assert implementation_paths(decl) == ("src/pkg", "README.md")


def test_absent_field_validates_unchanged() -> None:
    decl = _decl()
    assert "paths" not in decl["implementation"]
    assert validate_declaration(decl) == []
    assert implementation_paths(decl) == ()
