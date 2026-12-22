"""Tests for bathos.code_closure: the stdlib-only repo-local import closure (FR-3)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from bathos.code_closure import compute_closure


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _rel(result_files, base: Path) -> set[str]:
    return {p.relative_to(base.resolve()).as_posix() for p in result_files}


def test_absolute_import_follows_module_and_ancestor_inits(tmp_path: Path) -> None:
    root = tmp_path / "src"
    entry = _write(tmp_path / "scripts" / "run.py", "import pkg.sub.mod\n")
    _write(root / "pkg" / "__init__.py")
    _write(root / "pkg" / "sub" / "__init__.py")
    _write(root / "pkg" / "sub" / "mod.py")
    res = compute_closure([entry], roots=[root])
    assert _rel(res.files, tmp_path) == {
        "scripts/run.py",
        "src/pkg/__init__.py",
        "src/pkg/sub/__init__.py",
        "src/pkg/sub/mod.py",
    }


def test_from_import_looks_up_submodule_and_module(tmp_path: Path) -> None:
    root = tmp_path / "src"
    entry = _write(tmp_path / "run.py", "from pkg import helper, mod\n")
    _write(root / "pkg" / "__init__.py", "")
    _write(root / "pkg" / "helper.py", "")
    _write(root / "pkg" / "mod" / "__init__.py", "")
    res = compute_closure([entry], roots=[root])
    got = _rel(res.files, tmp_path)
    assert "src/pkg/helper.py" in got
    assert "src/pkg/mod/__init__.py" in got


def test_relative_imports_resolve_from_importing_directory(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "pkg"
    _write(pkg / "__init__.py")
    _write(pkg / "a.py", "from . import b\nfrom .c import thing\n")
    _write(pkg / "b.py")
    _write(pkg / "c.py", "thing = 1\n")
    res = compute_closure([pkg / "a.py"], roots=[tmp_path / "src"])
    got = _rel(res.files, tmp_path)
    assert {"src/pkg/b.py", "src/pkg/c.py", "src/pkg/__init__.py"} <= got


def test_every_root_match_is_included(tmp_path: Path) -> None:
    entry = _write(tmp_path / "run.py", "import shared\n")
    _write(tmp_path / "src" / "shared.py")
    _write(tmp_path / "scripts" / "shared.py")
    res = compute_closure([entry], roots=[tmp_path / "src", tmp_path / "scripts"])
    got = _rel(res.files, tmp_path)
    assert {"src/shared.py", "scripts/shared.py"} <= got


def test_cycles_terminate(tmp_path: Path) -> None:
    root = tmp_path / "src"
    _write(root / "a.py", "import b\n")
    _write(root / "b.py", "import a\n")
    entry = _write(tmp_path / "run.py", "import a\n")
    res = compute_closure([entry], roots=[root])
    assert _rel(res.files, tmp_path) == {"run.py", "src/a.py", "src/b.py"}


def test_syntax_error_is_listed_and_file_kept(tmp_path: Path) -> None:
    root = tmp_path / "src"
    _write(root / "broken.py", "def f(:\n")
    entry = _write(tmp_path / "run.py", "import broken\n")
    res = compute_closure([entry], roots=[root])
    assert "src/broken.py" in _rel(res.files, tmp_path)
    assert any(p.endswith("broken.py") for p in res.parse_errors)


def test_dynamic_loads_are_listed_not_followed(tmp_path: Path) -> None:
    entry = _write(
        tmp_path / "run.py",
        "import importlib\nname = input()\nimportlib.import_module(name)\n"
        "importlib.util.spec_from_file_location('x', name)\n",
    )
    res = compute_closure([entry], roots=[tmp_path])
    assert len(res.dynamic_sites) == 2
    assert all("run.py" in site for site in res.dynamic_sites)


def test_literal_import_module_and_dunder_import_are_followed(tmp_path: Path) -> None:
    root = tmp_path / "src"
    _write(root / "lit_a.py")
    _write(root / "lit_b.py")
    entry = _write(
        tmp_path / "run.py",
        "import importlib\nimportlib.import_module('lit_a')\n__import__('lit_b')\n",
    )
    res = compute_closure([entry], roots=[root])
    got = _rel(res.files, tmp_path)
    assert {"src/lit_a.py", "src/lit_b.py"} <= got
    assert res.dynamic_sites == ()


def test_third_party_and_stdlib_names_are_ignored(tmp_path: Path) -> None:
    entry = _write(tmp_path / "run.py", "import numpy\nimport json\nfrom os import path\n")
    res = compute_closure([entry], roots=[tmp_path / "src"])
    assert _rel(res.files, tmp_path) == {"run.py"}


def test_follow_imports_false_returns_entries_only(tmp_path: Path) -> None:
    root = tmp_path / "src"
    _write(root / "dep.py")
    entry = _write(tmp_path / "run.py", "import dep\n")
    res = compute_closure([entry], roots=[root], follow_imports=False)
    assert _rel(res.files, tmp_path) == {"run.py"}


def test_symlink_target_outside_roots_is_external(tmp_path: Path) -> None:
    outside = _write(tmp_path / "elsewhere" / "dep.py")
    root = tmp_path / "src"
    root.mkdir()
    (root / "dep.py").symlink_to(outside)
    entry = _write(tmp_path / "run.py", "import dep\n")
    res = compute_closure([entry], roots=[root])
    assert outside.resolve() in res.external_files
    assert outside.resolve() in res.files


def test_module_import_loads_neither_duckdb_nor_parity() -> None:
    code = (
        "import sys, bathos.code_closure as c; "
        "bad = [m for m in sys.modules if m == 'duckdb' or m.startswith('bathos.parity')]; "
        "print(bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert out.stdout.strip() == "[]"
