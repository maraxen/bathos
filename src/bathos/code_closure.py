"""Repo-local import closure for the pushed-branch gate (FR-3, #4272).

Stdlib only: this module imports no ``duckdb``, ``bathos.parity`` or ``bathos.pristine``, so the
gate can run on a compute node that has neither the catalog nor the parity stack.

The caller passes the source roots. A module is looked up as ``root/a/b.py`` and
``root/a/b/__init__.py`` in every root, and every match is included. Relative imports resolve
from the importing file's own directory, as Python resolves them.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# Copy of the call names that load code dynamically (src/bathos/parity/pins.py:87-97). Kept
# here, not imported, because pins.py imports duckdb. Phase 1 does not share the two copies.
_DYNAMIC_CALLS = frozenset(
    {
        "import_module",
        "__import__",
        "spec_from_file_location",
        "run_path",
        "entry_points",
        "iter_modules",
        "files",
    }
)
_LITERAL_IMPORT_CALLS = frozenset({"import_module", "__import__"})


@dataclass(frozen=True)
class ClosureResult:
    """The repo-local files a set of entry scripts reaches.

    ``files`` holds the entries, every module reached through an import, and the ``__init__.py``
    of each ancestor package, all resolved. ``external_files`` holds the reached files whose
    resolved path lies outside every root (a symlink target). ``dynamic_sites`` lists
    ``path:line`` for each dynamic load that is not a literal import; a dynamic load never
    refuses a run. ``parse_errors`` lists each file that did not parse; the file stays checked.
    """

    files: tuple[Path, ...]
    external_files: tuple[Path, ...]
    dynamic_sites: tuple[str, ...]
    parse_errors: tuple[str, ...]


def _is_file(path: Path) -> bool:
    """``Path.is_file`` that reads an OS refusal (name too long, bad bytes) as "not a file"."""
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def _module_candidates(root: Path, dotted: str) -> list[Path]:
    """Files that define ``dotted`` under ``root``: ``a/b.py`` and ``a/b/__init__.py``."""
    parts = dotted.split(".")
    if not all(parts):
        return []
    base = root.joinpath(*parts)
    out: list[Path] = []
    for cand in (base.with_suffix(".py"), base / "__init__.py"):
        if _is_file(cand):
            out.append(cand)
    return out


def _ancestor_inits(root: Path, dotted: str) -> list[Path]:
    """``__init__.py`` files of every ancestor package of ``dotted`` below ``root``."""
    parts = dotted.split(".")
    out: list[Path] = []
    for i in range(1, len(parts)):
        init = root.joinpath(*parts[:i], "__init__.py")
        if _is_file(init):
            out.append(init)
    return out


def _anchor_dirs(path: Path) -> list[Path]:
    """Directories a relative import in ``path`` may resolve from: the link's own directory and
    the directory of its resolved target (a symlinked module imports from both)."""
    dirs = [path.absolute().parent]
    try:
        target = path.resolve().parent
    except (OSError, RuntimeError):
        return dirs
    if target not in dirs:
        dirs.append(target)
    return dirs


def _package_arg(node: ast.Call) -> str | None:
    """The literal ``package=`` (keyword or second positional) of an import_module call."""
    for kw in node.keywords:
        if kw.arg == "package":
            value = kw.value
            return (
                value.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
                else None
            )
    if len(node.args) >= 2:
        value = node.args[1]
        return (
            value.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
            else None
        )
    return None


class _Walker:
    def __init__(self, roots: Sequence[Path], follow_imports: bool) -> None:
        self.roots = [r.resolve() for r in roots if r.is_dir()]
        self.follow = follow_imports
        self.seen: set[Path] = set()  # resolved files in the closure
        # A file is scanned once per directory it is reached from (recheck 9): a symlink's
        # relative imports resolve from the link's own directory too.
        self.visited: set[tuple[Path, Path]] = set()
        self.queue: list[Path] = []
        self.external: set[Path] = set()
        self.dynamic: set[str] = set()
        self.parse_errors: set[str] = set()

    def add(self, path: Path, *, entry: bool = False) -> None:
        # The queue keeps the unresolved path: a relative import resolves from the link's own
        # directory as well as from its target's (see `_anchor_dirs`).
        unresolved = path.absolute()
        try:
            resolved = unresolved.resolve()
        except (OSError, RuntimeError):
            resolved = unresolved
        try:
            link_dir = unresolved.parent.resolve()
        except (OSError, RuntimeError):
            link_dir = unresolved.parent
        key = (resolved, link_dir)
        if key in self.visited:
            return
        self.visited.add(key)
        self.seen.add(resolved)
        self.queue.append(unresolved)
        if not entry and self.roots and not any(resolved.is_relative_to(r) for r in self.roots):
            self.external.add(resolved)

    def add_dotted(self, dotted: str) -> None:
        """Include every match of ``dotted`` in every root, with ancestor inits."""
        for root in self.roots:
            for cand in _module_candidates(root, dotted):
                self.add(cand)
            if _module_candidates(root, dotted):
                for init in _ancestor_inits(root, dotted):
                    self.add(init)

    def run(self, entries: Sequence[Path]) -> None:
        for entry in entries:
            self.add(entry, entry=True)
        while self.queue:
            current = self.queue.pop()
            self._scan(current)

    def _scan(self, path: Path) -> None:
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except (SyntaxError, ValueError, OSError, RecursionError):
            # RecursionError: a nest the parser cannot build. The file stays checked.
            self.parse_errors.add(str(path))
            return
        if not self.follow:
            return
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.add_dotted(alias.name)
            elif isinstance(node, ast.ImportFrom):
                self._scan_import_from(path, node)
            elif isinstance(node, ast.Call):
                self._scan_call(path, node)

    def _scan_import_from(self, path: Path, node: ast.ImportFrom) -> None:
        if node.level and node.level > 0:
            for start_dir in _anchor_dirs(path):
                anchor = start_dir
                for _ in range(node.level - 1):
                    anchor = anchor.parent
                self._relative(anchor, node)
            return
        if not node.module:
            return
        self.add_dotted(node.module)
        for alias in node.names:
            if alias.name != "*":
                self.add_dotted(f"{node.module}.{alias.name}")

    def _relative(self, anchor: Path, node: ast.ImportFrom) -> None:
        if node.module:
            # `from .x.y import z`: the module below the anchor, then `z` inside it.
            target = anchor.joinpath(*node.module.split("."))
            for cand in (target.with_suffix(".py"), target / "__init__.py"):
                if _is_file(cand):
                    self.add(cand)
                    self._add_anchor_inits(anchor, node.module)
            for alias in node.names:
                for cand in _module_candidates(target, alias.name):
                    self.add(cand)
            return
        # `from . import y`: each name is a module or a package under the anchor.
        for alias in node.names:
            for cand in _module_candidates(anchor, alias.name):
                self.add(cand)
        init = anchor / "__init__.py"
        if _is_file(init):
            self.add(init)

    def _add_anchor_inits(self, anchor: Path, dotted: str) -> None:
        parts = dotted.split(".")
        for i in range(1, len(parts)):
            init = anchor.joinpath(*parts[:i], "__init__.py")
            if _is_file(init):
                self.add(init)
        init = anchor / "__init__.py"
        if _is_file(init):
            self.add(init)

    def _scan_call(self, path: Path, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            return
        if name not in _DYNAMIC_CALLS:
            return
        literal = (
            bool(node.args)
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        )
        if name in _LITERAL_IMPORT_CALLS and literal:
            assert isinstance(node.args[0], ast.Constant)
            dotted = str(node.args[0].value)
            if not dotted.startswith("."):
                self.add_dotted(dotted)
                return
            # `import_module(".x", package="pkg")`: relative to a literal package only.
            package = _package_arg(node) if name == "import_module" else None
            if package:
                level = len(dotted) - len(dotted.lstrip("."))
                pkg_parts = package.split(".")
                keep = pkg_parts[: max(len(pkg_parts) - (level - 1), 0)]
                tail = dotted.lstrip(".")
                self.add_dotted(".".join([*keep, *([tail] if tail else [])]))
                return
        self.dynamic.add(f"{path}:{node.lineno}")


def compute_closure(
    entries: Sequence[Path],
    *,
    roots: Sequence[Path],
    follow_imports: bool = True,
) -> ClosureResult:
    """Walk the imports of ``entries`` through ``roots``; see :class:`ClosureResult`."""
    walker = _Walker(roots, follow_imports)
    walker.run([Path(e) for e in entries])
    return ClosureResult(
        files=tuple(sorted(walker.seen)),
        external_files=tuple(sorted(walker.external)),
        dynamic_sites=tuple(sorted(walker.dynamic)),
        parse_errors=tuple(sorted(walker.parse_errors)),
    )
