"""AST completeness and registry invariants for `BTH_PATH_ROLES` (#4146)."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

from bathos.git_pin import BOOKKEEPING_IGNORE_LINES, BTH_PATH_ROLES
from bathos.init import init_project

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "bathos"


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.body
        ):
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first.value))
    return ids


def _flatten_div_chain(node: ast.BinOp) -> list[ast.expr]:
    parts: list[ast.expr] = []
    cur: ast.expr = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        parts.append(cur.right)
        cur = cur.left
    parts.append(cur)
    parts.reverse()
    return parts


def _is_home_root(expr: ast.expr) -> bool:
    src = ast.unparse(expr)
    return "Path.home()" in src or "bth_home" in src or "HOME" in src


def _collect_project_bth_subpaths(src_root: Path) -> set[tuple[str, str]]:
    """Collect ``(file_rel, ".bth/<subpath>")`` references across ``src/bathos/``."""
    found: set[tuple[str, str]] = set()
    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        doc_ids = _docstring_nodes(tree)
        rel_file = py_file.relative_to(src_root).as_posix()

        # 1. Path division chains containing `".bth"`: e.g. `root / ".bth" / "claims"`
        parent_divs: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and isinstance(node.left, ast.BinOp)
                and isinstance(node.left.op, ast.Div)
            ):
                parent_divs.add(id(node.left))

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and id(node) not in parent_divs
            ):
                chain = _flatten_div_chain(node)
                if not chain or _is_home_root(chain[0]):
                    continue
                for i, part in enumerate(chain):
                    if (
                        isinstance(part, ast.Constant)
                        and part.value == ".bth"
                        and i + 1 < len(chain)
                    ):
                        nxt = chain[i + 1]
                        if isinstance(nxt, ast.Constant) and isinstance(nxt.value, str):
                            segs = [nxt.value]
                            if (
                                i + 2 < len(chain)
                                and isinstance(chain[i + 2], ast.Constant)
                                and isinstance(chain[i + 2].value, str)
                            ):
                                segs.append(chain[i + 2].value)
                            subpath = ".bth/" + "/".join(s.strip("/") for s in segs if s.strip("/"))
                            found.add((rel_file, subpath))

        # 2. Literal strings representing `.bth/<subpath>` paths (excluding home-dir and docstrings).
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in doc_ids
                and ".bth/" in node.value
            ):
                val = node.value.strip()
                if "~/.bth/" in val or "$HOME/.bth/" in val:
                    continue
                # Standalone path literals (no whitespace / prose sentences).
                if any(ch.isspace() for ch in val):
                    continue
                if re.fullmatch(r"/?\.bth/[A-Za-z0-9_.\-/]+", val):
                    tok = val.lstrip("/").rstrip("/")
                    if tok in (".bth/x", ".bth/refs"):
                        continue
                    found.add((rel_file, tok))
    return found


def test_every_project_bth_subpath_is_registered_in_bth_path_roles():
    """Every project-local `.bth/<subpath>` reference in `src/bathos/` must match `BTH_PATH_ROLES`."""
    registered = [spec.relpath for spec in BTH_PATH_ROLES]
    assert len(registered) == len(set(registered)), "Duplicate relpath in BTH_PATH_ROLES"

    refs = _collect_project_bth_subpaths(SRC_ROOT)
    assert len(refs) >= 15, f"AST scan found suspiciously few .bth/ refs ({len(refs)})"

    unregistered: list[tuple[str, str]] = []
    for rel_file, subpath in sorted(refs):
        if any(subpath == reg or subpath.startswith(reg + "/") for reg in registered):
            continue
        unregistered.append((rel_file, subpath))

    assert not unregistered, (
        "Project-local .bth/ subpaths found in src/bathos/ without a matching BTH_PATH_ROLES prefix:\n  "
        + "\n  ".join(f"{f}: {p}" for f, p in unregistered)
    )


def test_bth_path_roles_invariants():
    committed = [s for s in BTH_PATH_ROLES if s.role == "committed_provenance"]
    bookkeeping = [s for s in BTH_PATH_ROLES if s.role in ("local_bookkeeping", "runtime_cache")]
    forbidden = [s for s in BTH_PATH_ROLES if s.role == "forbidden_in_repo"]

    assert all(s.ignore_line is None for s in committed)
    assert all(s.probe_relpath is not None for s in committed)
    assert all(s.ignore_line is not None and s.probe_relpath is not None for s in bookkeeping)
    assert all(s.ignore_line is None and s.probe_relpath is None for s in forbidden)
    for spec in bookkeeping:
        assert spec.ignore_line in BOOKKEEPING_IGNORE_LINES


def test_reinit_does_not_mutate_existing_gitignore_and_writes_info_exclude(tmp_path: Path):
    """Re-`init` on an existing repo must not dirty tracked `.gitignore`; bookkeeping goes to `.git/info/exclude`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)

    cat = tmp_path / "cat"
    init_project(repo, slug="p", catalog_dir=cat)
    (repo / ".gitignore").write_text("*.pyc\nscripts/scratch/\n/outputs/\n")
    subprocess.run(["git", "add", ".bth.toml", ".gitignore", "scripts"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

    before_gitignore = (repo / ".gitignore").read_text(encoding="utf-8")
    init_project(repo, slug="p", catalog_dir=cat)
    assert (repo / ".gitignore").read_text(encoding="utf-8") == before_gitignore

    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert status.strip() == ""

    exclude_out = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    exclude_path = Path(exclude_out) if Path(exclude_out).is_absolute() else (repo / exclude_out)
    from bathos.git_pin import inspect_bth_excludes

    exclude_lines = set(exclude_path.read_text(encoding="utf-8").splitlines())
    for line in BOOKKEEPING_IGNORE_LINES:
        if line == "/outputs/provenance/":
            # Covered by `/outputs/` already present in `.gitignore`.
            continue
        assert line in exclude_lines
    assert inspect_bth_excludes(repo).ok is True
