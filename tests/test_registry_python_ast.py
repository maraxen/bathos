"""Tests for pure-AST knob extractor, git checks, and entry-point loading (WP10a)."""

from __future__ import annotations

import ast
import hashlib
import subprocess
import tomllib
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.registry.extractors import list_extractors, load_extractor
from bathos.registry.extractors.python_ast import (
    CheckoutError,
    DirtyCheckoutError,
    PinnedCommitMismatchError,
    PythonAstConfig,
    PythonAstExtractor,
    extract_knobs_run,
    resolve_explicit_checkout,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _make_upstream_repo(root: Path) -> tuple[Path, str]:
    repo = root / "upstream_demo"
    repo.mkdir(parents=True)
    _git(["init"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test User"], repo)

    (repo / "cli_tool.py").write_text(
        """import argparse

def build_parser():
    p = argparse.ArgumentParser()
    p.add_argument("--temperature", type=float, default=0.2, help="Sampling temperature")
    p.add_argument("--verbose", action="store_true", help="Verbose logging")
    p.add_argument("--no-strict", dest="strict_load", action="store_false")
    p.add_argument("--input", required=True, type=str)
    return p
""",
        encoding="utf-8",
    )
    (repo / "engine.py").write_text(
        """from dataclasses import dataclass, field

@dataclass
class EngineOptions:
    num_steps: int = 8
    tags: list[str] = field(default_factory=lambda: ["a"])

class Sampler:
    def sample(self, batch, temperature: float = 1.0, *, seed: int = 0) -> None:
        pass
""",
        encoding="utf-8",
    )
    (repo / "runner.py").write_text(
        """def run(cfg):
    _ = cfg.inference.ddG
    return "x" in cfg.inference
""",
        encoding="utf-8",
    )
    (repo / "inputs").mkdir()
    (repo / "inputs" / "example_config_a.yaml").write_text(
        """inference:
  ddG: true
  temperature: 0.1
""",
        encoding="utf-8",
    )
    (repo / "trainer.py").write_text(
        """params = {"build_hydrogens": True, "graph_structure": {"k": 48}}
""",
        encoding="utf-8",
    )
    _git(["add", "."], repo)
    _git(["commit", "-m", "initial upstream"], repo)
    head = _git(["rev-parse", "HEAD"], repo)
    return repo, head


def test_python_ast_is_strictly_pure_ast_and_has_no_home_defaults() -> None:
    ast_mod_path = REPO_ROOT / "src" / "bathos" / "registry" / "extractors" / "python_ast.py"
    source = ast_mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(ast_mod_path))

    docstrings: set[ast.AST] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            docstrings.add(node.body[0].value)

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in docstrings:
            assert "~/repos" not in node.value

    forbidden = {"torch", "jax", "jaxlib", "aminx", "flax", "equinox"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & forbidden), f"forbidden imports found: {sorted(imported & forbidden)}"


def test_pyproject_and_entrypoint_loader_register_python_ast() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ep_table = pyproject["project"]["entry-points"]["bathos.knob_extractors"]
    assert ep_table["python_ast"] == "bathos.registry.extractors.python_ast:PythonAstExtractor"

    assert "python_ast" in list_extractors()
    ext = load_extractor("python_ast")
    assert ext.name == "python_ast"
    expected_sha = hashlib.sha256(
        (REPO_ROOT / "src" / "bathos" / "registry" / "extractors" / "python_ast.py").read_bytes()
    ).hexdigest()
    assert ext.extractor_sha256() == expected_sha


def test_no_default_checkout_paths_and_git_checks(tmp_path: Path) -> None:
    with pytest.raises(CheckoutError) as exc_info:
        resolve_explicit_checkout(None, env_var="UNSET_UPSTREAM_ROOT", environ={})
    assert exc_info.value.reason == "checkout_absent"

    repo, head = _make_upstream_repo(tmp_path)
    cfg = PythonAstConfig(repo="demo", extract_argparse=True)
    extractor = PythonAstExtractor()

    # Wrong commit refused
    with pytest.raises(PinnedCommitMismatchError):
        extractor.extract(repo, "0" * 40, config=cfg.to_dict())

    # Dirty tree refused (even untracked file)
    (repo / "scratch.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(DirtyCheckoutError):
        extractor.extract(repo, head, config=cfg.to_dict())


def test_full_python_ast_extraction_and_tracked_run(tmp_path: Path) -> None:
    repo, head = _make_upstream_repo(tmp_path)
    cat_dir = tmp_path / "catalog"
    init_catalog(cat_dir)
    out_file = tmp_path / "surface.json"

    cfg = PythonAstConfig(
        repo="demo",
        extract_argparse=True,
        function_names=("sample",),
        dataclass_targets=(("engine.py", ("EngineOptions",)),),
        cfg_attr_roots=(("cfg", ("inference",)),),
        yaml_globs=("inputs/example_config_*.yaml",),
        dict_key_targets=("build_hydrogens",),
        dict_parent_keys=("graph_structure",),
    )

    surface, run_id = extract_knobs_run(
        repo,
        head,
        cfg,
        catalog_dir=cat_dir,
        out_path=out_file,
    )
    assert out_file.is_file()
    assert surface.commits == {"demo": head}
    assert surface.extractor == "python_ast"
    assert len(surface.extractor_sha256) == 64

    by_ref = {k.ref: k for k in surface.knobs}
    assert by_ref["demo_cli_tool__temperature"].default_repr == "0.2"
    assert by_ref["demo_cli_tool__verbose"].default_repr == "False"
    assert by_ref["demo_cli_tool__strict_load"].default_repr == "True"
    assert by_ref["demo_cli_tool__input"].resolved is False
    assert by_ref["demo_engine_Sampler_sample__temperature"].default_repr == "1.0"
    assert by_ref["demo_engine_Sampler_sample__batch"].resolved is False
    assert by_ref["demo_engine_EngineOptions__tags"].default_repr == "('a',)"
    assert by_ref["demo_cfg__inference__ddG"].default_repr == "True"
    assert by_ref["demo_cfg__inference__x"].resolved is False
    assert by_ref["demo_checkpoint__build_hydrogens"].default_repr == "True"
    assert by_ref["demo_checkpoint__graph_structure__k"].default_repr == "48"

    runs = read_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].id == run_id
    assert "registry_extract" in runs[0].tags
