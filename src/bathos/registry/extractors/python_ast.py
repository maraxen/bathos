"""Pure-AST knob extractor (spec 261123 §4.1, WP10a).

HARD INVARIANT: Never imports ``torch``, ``jax``, or any upstream package.
Reads ``*.py`` as text and parses with :mod:`ast`; reads example YAML / TOML
as plain text/data. Holds NO default checkout paths (no ``~/repos/...``).
"""

from __future__ import annotations

import ast
import hashlib
import json
import keyword
import os
import re
import subprocess
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from bathos.catalog import record_run
from bathos.config import default_catalog_dir
from bathos.git import capture_git_state
from bathos.registry.models import KnobEntry, ReferenceSurface
from bathos.schema import Run

_BUILTIN_NAMES = frozenset({"int", "float", "str", "bool", "bytes", "object"})

_GIT_REPO_LOCATION_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
)


class CheckoutError(RuntimeError):
    """Base error for missing, non-git, dirty, or wrong-commit upstream checkouts."""

    def __init__(self, message: str, *, reason: str) -> None:
        self.reason = reason
        super().__init__(message)


class DirtyCheckoutError(CheckoutError):
    """Raised when the upstream checkout has uncommitted or untracked changes."""

    def __init__(self, checkout: Path, detail: str = "") -> None:
        msg = f"Upstream checkout {checkout} is dirty"
        if detail:
            msg = f"{msg}: {detail}"
        super().__init__(msg, reason="dirty_checkout")


class PinnedCommitMismatchError(CheckoutError):
    """Raised when the upstream checkout HEAD does not match the pinned commit."""

    def __init__(self, checkout: Path, *, expected: str, actual: str) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Upstream checkout {checkout} HEAD {actual!r} != pinned commit {expected!r}",
            reason="head_mismatch",
        )


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _GIT_REPO_LOCATION_ENV_VARS}


def resolve_explicit_checkout(
    checkout: Path | str | None = None,
    *,
    env_var: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an upstream checkout path strictly from explicit arg or explicit *env_var*.

    Never falls back to any default path (e.g. ``~/repos/...``).
    """
    if checkout is not None and str(checkout).strip():
        candidate = Path(str(checkout)).expanduser().resolve()
        if not candidate.is_dir():
            raise CheckoutError(
                f"Upstream checkout directory does not exist: {candidate}",
                reason="checkout_absent",
            )
        return candidate

    env_map = os.environ if environ is None else environ
    if env_var:
        raw = env_map.get(env_var, "").strip()
        if raw:
            candidate = Path(raw).expanduser().resolve()
            if not candidate.is_dir():
                raise CheckoutError(
                    f"Upstream checkout from env {env_var}={raw!r} does not exist: {candidate}",
                    reason="checkout_absent",
                )
            return candidate
        raise CheckoutError(
            f"Upstream checkout absent: pass explicit checkout path or set {env_var}",
            reason="checkout_absent",
        )

    raise CheckoutError(
        "Upstream checkout absent: explicit checkout path is required (no default path)",
        reason="checkout_absent",
    )


def verify_checkout(
    checkout: Path,
    pinned_commit: str | None = None,
    *,
    require_clean: bool = True,
    allow_head_mismatch: bool = False,
) -> str:
    """Verify *checkout* is a clean git worktree at *pinned_commit*, returning actual ``HEAD``."""
    resolved = checkout.expanduser().resolve()
    if not resolved.is_dir():
        raise CheckoutError(f"Checkout directory does not exist: {resolved}", reason="checkout_absent")

    env = _clean_git_env()
    try:
        inside = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckoutError(
            f"Failed to inspect git checkout {resolved}: {exc}", reason="git_unavailable"
        ) from exc

    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise CheckoutError(f"Checkout is not a git worktree: {resolved}", reason="not_a_git_repo")

    head_proc = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    if head_proc.returncode != 0 or not head_proc.stdout.strip():
        raise CheckoutError(f"Cannot resolve HEAD commit in {resolved}", reason="head_unresolvable")
    actual_head = head_proc.stdout.strip().lower()

    if require_clean:
        status_proc = subprocess.run(
            ["git", "-C", str(resolved), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        if status_proc.returncode != 0:
            raise CheckoutError(
                f"git status failed in {resolved}: {status_proc.stderr.strip()}",
                reason="git_status_failed",
            )
        if status_proc.stdout.strip():
            first_line = status_proc.stdout.strip().splitlines()[0]
            raise DirtyCheckoutError(resolved, detail=first_line)

    if pinned_commit and not allow_head_mismatch:
        norm_pin = pinned_commit.strip().lower()
        if actual_head != norm_pin:
            raise PinnedCommitMismatchError(resolved, expected=norm_pin, actual=actual_head)

    return actual_head


@dataclass(frozen=True)
class PythonAstConfig:
    """Declarative pure-AST extraction configuration for one upstream repo/family."""

    repo: str
    class_prefix: str = ""
    extract_argparse: bool = False
    argparse_exclude_dirs: tuple[str, ...] = ("__pycache__", ".git")
    function_targets: tuple[tuple[str, tuple[str, ...]], ...] = ()
    function_names: tuple[str, ...] = ()
    dataclass_targets: tuple[tuple[str, tuple[str, ...]], ...] = ()
    cfg_attr_roots: tuple[tuple[str, tuple[str, ...]], ...] = ()
    yaml_globs: tuple[str, ...] = ()
    cfg_slug: str = ""
    cfg_class_name: str = ""
    dict_key_targets: tuple[str, ...] = ()
    dict_parent_keys: tuple[str, ...] = ()
    dict_slug: str = ""
    dict_class_name: str = ""
    include_tests_in_dict_scan: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.repo, str) or not self.repo.strip():
            raise ValueError("PythonAstConfig.repo must be a non-empty string")
        if not self.class_prefix:
            object.__setattr__(self, "class_prefix", _pascal(self.repo))

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to a JSON-compatible dictionary."""
        return {
            "repo": self.repo,
            "class_prefix": self.class_prefix,
            "extract_argparse": self.extract_argparse,
            "argparse_exclude_dirs": list(self.argparse_exclude_dirs),
            "function_targets": [
                [path, list(names)] for path, names in self.function_targets
            ],
            "function_names": list(self.function_names),
            "dataclass_targets": [
                [path, list(names)] for path, names in self.dataclass_targets
            ],
            "cfg_attr_roots": [
                [root, list(attrs)] for root, attrs in self.cfg_attr_roots
            ],
            "yaml_globs": list(self.yaml_globs),
            "cfg_slug": self.cfg_slug,
            "cfg_class_name": self.cfg_class_name,
            "dict_key_targets": list(self.dict_key_targets),
            "dict_parent_keys": list(self.dict_parent_keys),
            "dict_slug": self.dict_slug,
            "dict_class_name": self.dict_class_name,
            "include_tests_in_dict_scan": self.include_tests_in_dict_scan,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PythonAstConfig:
        """Construct from a mapping (e.g. TOML/JSON config)."""
        fn_targets = tuple(
            (str(pair[0]), tuple(str(n) for n in pair[1]))
            for pair in data.get("function_targets", ())
        )
        dc_targets = tuple(
            (str(pair[0]), tuple(str(n) for n in pair[1]))
            for pair in data.get("dataclass_targets", ())
        )
        cfg_roots = tuple(
            (str(pair[0]), tuple(str(a) for a in pair[1]))
            for pair in data.get("cfg_attr_roots", ())
        )
        return cls(
            repo=str(data["repo"]),
            class_prefix=str(data.get("class_prefix", "")),
            extract_argparse=bool(data.get("extract_argparse", False)),
            argparse_exclude_dirs=tuple(
                str(d) for d in data.get("argparse_exclude_dirs", ("__pycache__", ".git"))
            ),
            function_targets=fn_targets,
            function_names=tuple(str(n) for n in data.get("function_names", ())),
            dataclass_targets=dc_targets,
            cfg_attr_roots=cfg_roots,
            yaml_globs=tuple(str(g) for g in data.get("yaml_globs", ())),
            cfg_slug=str(data.get("cfg_slug", "")),
            cfg_class_name=str(data.get("cfg_class_name", "")),
            dict_key_targets=tuple(str(k) for k in data.get("dict_key_targets", ())),
            dict_parent_keys=tuple(str(k) for k in data.get("dict_parent_keys", ())),
            dict_slug=str(data.get("dict_slug", "")),
            dict_class_name=str(data.get("dict_class_name", "")),
            include_tests_in_dict_scan=bool(data.get("include_tests_in_dict_scan", False)),
        )


def _pascal(stem: str) -> str:
    parts = re.split(r"[^0-9A-Za-z]+", stem)
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def _ident(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_]", "_", name)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"k_{cleaned}"
    if keyword.iskeyword(cleaned):
        cleaned = f"{cleaned}_"
    return cleaned


def _one_line(text: str, limit: int = 240) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) > limit:
        return collapsed[: limit - 3] + "..."
    return collapsed


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _py_files(root: Path, exclude_dirs: Sequence[str] = ("__pycache__", ".git")) -> list[Path]:
    excluded = set(exclude_dirs)
    files = [
        path
        for path in root.rglob("*.py")
        if not (excluded & set(path.parts))
    ]
    return sorted(files, key=lambda path: path.as_posix())


def _literal(node: ast.AST) -> tuple[bool, object]:
    if isinstance(node, ast.Constant):
        return True, node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    ):
        value = node.operand.value
        return (True, -value) if isinstance(node.op, ast.USub) else (True, value)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        items: list[object] = []
        for elt in node.elts:
            ok, value = _literal(elt)
            if not ok:
                return False, None
            items.append(value)
        if isinstance(node, (ast.List, ast.Set)):
            return True, items
        return True, tuple(items)
    return False, None


def _freeze(value: object) -> object:
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _annotation_for(value: object, declared: str | None, resolved: bool) -> str:
    if not resolved:
        if declared in _BUILTIN_NAMES:
            return f"{declared} | None"
        return "object | None"
    if declared in _BUILTIN_NAMES and not isinstance(value, tuple):
        if value is None:
            return f"{declared} | None"
        return declared
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int) and not isinstance(value, bool):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if value is None:
        return "object | None"
    if isinstance(value, tuple):
        return "tuple[object, ...]"
    return "object"


def _declared_type(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Name) and node.id in _BUILTIN_NAMES:
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr if node.attr in _BUILTIN_NAMES else None
    return None


def _type_comment(node: ast.AST | None) -> str:
    if node is None:
        return "unknown"
    try:
        return _one_line(ast.unparse(node), 120)
    except (ValueError, TypeError):
        return "unknown"


def _kw_map(call: ast.Call) -> dict[str, ast.AST]:
    return {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _option_dest(call: ast.Call, keywords: Mapping[str, ast.AST]) -> tuple[str | None, str]:
    if "dest" in keywords:
        ok, value = _literal(keywords["dest"])
        if ok and isinstance(value, str) and value:
            return value, ""
        rendered = _one_line(ast.unparse(keywords["dest"]), 160)
        return None, f"dest is not a string literal ({rendered})"
    strings: list[str] = []
    for arg in call.args:
        ok, value = _literal(arg)
        if ok and isinstance(value, str):
            strings.append(value)
        elif not strings:
            return None, "add_argument option string is not a literal"
    if not strings:
        return None, "add_argument has no option string"
    long_opts = [item for item in strings if item.startswith("--")]
    chosen = long_opts[0] if long_opts else strings[0]
    if chosen.startswith("--"):
        return chosen[2:].replace("-", "_"), ""
    if chosen.startswith("-"):
        return chosen[1:].replace("-", "_"), ""
    return chosen.replace("-", "_"), ""


def _imports_argparse(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                alias.name == "argparse" or alias.name.startswith("argparse.")
                for alias in node.names
            ):
                return True
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module is not None
            and (node.module == "argparse" or node.module.startswith("argparse."))
        ):
            return True
    return False


def _has_add_argument(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        for node in ast.walk(tree)
    )


def _enclosing_class(tree: ast.AST, lineno: int) -> str | None:
    best: tuple[int, str] | None = None

    def visit(node: ast.AST, current: str | None) -> None:
        nonlocal best
        if isinstance(node, ast.ClassDef):
            current = node.name
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.lineno == lineno
            and current is not None
            and (best is None or node.lineno >= best[0])
        ):
            best = (node.lineno, current)
        for child in ast.iter_child_nodes(node):
            visit(child, current)

    visit(tree, None)
    return None if best is None else best[1]


def _extract_argparse_file(
    cfg: PythonAstConfig,
    root: Path,
    path: Path,
    unresolved: list[str],
) -> list[KnobEntry]:
    rel = _rel(root, path)
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        unresolved.append(f"{rel}:{exc.lineno or 0}: syntax error: {exc.msg}")
        return []
    except OSError as exc:
        unresolved.append(f"{rel}:0: unreadable: {exc}")
        return []

    if not _imports_argparse(tree) and not _has_add_argument(tree):
        return []

    stem = path.stem
    slug = _ident(f"{cfg.repo}_{stem}")
    class_name = f"{cfg.class_prefix}{_pascal(stem)}Knobs"
    knobs: list[KnobEntry] = []
    seen: set[str] = set()

    for node in sorted(
        (n for n in ast.walk(tree) if isinstance(n, ast.Call)),
        key=lambda n: (n.lineno, n.col_offset),
    ):
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument"):
            continue
        keywords = _kw_map(node)
        if any(kw.arg is None for kw in node.keywords):
            unresolved.append(f"{rel}:{node.lineno}: add_argument has **kwargs; dest not fully static")
        option_strings: list[str] = []
        for arg in node.args:
            literal_ok, literal_value = _literal(arg)
            if literal_ok and isinstance(literal_value, str):
                option_strings.append(literal_value)
        optional = any(item.startswith("-") for item in option_strings)
        dest, dest_problem = _option_dest(node, keywords)
        if dest is None:
            unresolved.append(f"{rel}:{node.lineno}: {dest_problem}")
            continue
        dest = _ident(dest)
        if dest in seen:
            unresolved.append(f"{rel}:{node.lineno}: duplicate dest {dest}; kept the earlier definition")
            continue
        seen.add(dest)

        action = ""
        if "action" in keywords:
            ok, value = _literal(keywords["action"])
            if ok and isinstance(value, str):
                action = value
            else:
                unresolved.append(
                    f"{rel}:{node.lineno}: action for {dest} is not a string literal; default left unresolved"
                )
        if action in {"help", "version"}:
            continue

        declared = _declared_type(keywords.get("type"))
        type_comment = _type_comment(keywords.get("type"))
        help_text = ""
        if "help" in keywords:
            ok, value = _literal(keywords["help"])
            if ok and isinstance(value, str):
                help_text = value
            else:
                try:
                    help_text = ast.unparse(keywords["help"])
                except (ValueError, TypeError):
                    help_text = ""
                unresolved.append(f"{rel}:{node.lineno}: help for {dest} is not a string literal")

        resolved = True
        unresolved_reason = ""
        default_value: object = None

        if action == "store_true":
            declared = "bool"
            type_comment = "bool"
            if "default" in keywords:
                ok, default_value = _literal(keywords["default"])
                resolved = ok
                if not ok:
                    unresolved_reason = "store_true default is not a literal"
            else:
                default_value = False
        elif action == "store_false":
            declared = "bool"
            type_comment = "bool"
            if "default" in keywords:
                ok, default_value = _literal(keywords["default"])
                resolved = ok
                if not ok:
                    unresolved_reason = "store_false default is not a literal"
            else:
                default_value = True
        elif action in {"append", "append_const", "extend"} and "default" not in keywords:
            default_value = ()
            type_comment = f"{type_comment}; action={action}"
        elif "default" in keywords:
            ok, default_value = _literal(keywords["default"])
            resolved = ok
            if not ok:
                unresolved_reason = (
                    "default is not a literal ("
                    + _one_line(ast.unparse(keywords["default"]), 160)
                    + ")"
                )
        else:
            required_flag = False
            if "required" in keywords:
                ok, required_value = _literal(keywords["required"])
                required_flag = bool(ok and required_value is True)
            if optional and not required_flag and action in {"", "store"}:
                resolved = True
                default_value = None
            elif required_flag:
                resolved = False
                unresolved_reason = "required; no upstream default"
            else:
                resolved = False
                unresolved_reason = (
                    "no default literal" if not action else f"action={action} has no literal default"
                )

        if not resolved:
            unresolved.append(f"{rel}:{node.lineno}: {dest}: {unresolved_reason}")
            default_repr = "None"
            default_value = None
        else:
            frozen = _freeze(default_value)
            default_value = frozen
            default_repr = repr(frozen)

        if action and action not in {"store", "store_true", "store_false"}:
            type_comment = f"{type_comment}; action={action}"
        if "choices" in keywords:
            ok, value = _literal(keywords["choices"])
            if ok:
                type_comment = f"{type_comment}; choices={_freeze(value)!r}"
            else:
                unresolved.append(f"{rel}:{node.lineno}: choices for {dest} is not a literal")
                type_comment = f"{type_comment}; choices=UNRESOLVED"

        ref = f"{slug}__{dest}"
        knobs.append(
            KnobEntry(
                repo=cfg.repo,
                ref=ref,
                type=_annotation_for(default_value, declared, resolved),
                default_repr=default_repr,
                source=rel,
                line=node.lineno,
                resolved=resolved,
                unresolved_reason=unresolved_reason,
                slug=slug,
                dest=dest,
                class_name=class_name,
                type_comment=type_comment,
                help_text=help_text,
            )
        )
    return knobs


def _param_knob(
    repo: str,
    slug: str,
    class_name: str,
    source: str,
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    arg: ast.arg,
    default: ast.AST | None,
    unresolved: list[str],
) -> KnobEntry:
    dest = _ident(arg.arg)
    ref = f"{slug}__{dest}"
    declared = _declared_type(arg.annotation)
    type_comment = _type_comment(arg.annotation)

    if default is None:
        reason = "required parameter; no upstream default"
        unresolved.append(f"{source}:{func.lineno}: {func.name}.{dest}: {reason}")
        return KnobEntry(
            repo=repo,
            ref=ref,
            type=_annotation_for(None, declared, False),
            default_repr="None",
            source=source,
            line=arg.lineno,
            resolved=False,
            unresolved_reason=reason,
            slug=slug,
            dest=dest,
            class_name=class_name,
            type_comment=type_comment,
            help_text=f"parameter of {func.name}",
        )

    ok, value = _literal(default)
    if not ok:
        reason = "default is not a literal (" + _one_line(ast.unparse(default), 160) + ")"
        unresolved.append(f"{source}:{arg.lineno}: {func.name}.{dest}: {reason}")
        return KnobEntry(
            repo=repo,
            ref=ref,
            type=_annotation_for(None, declared, False),
            default_repr="None",
            source=source,
            line=arg.lineno,
            resolved=False,
            unresolved_reason=reason,
            slug=slug,
            dest=dest,
            class_name=class_name,
            type_comment=type_comment,
            help_text=f"parameter of {func.name}",
        )

    frozen = _freeze(value)
    return KnobEntry(
        repo=repo,
        ref=ref,
        type=_annotation_for(frozen, declared, True),
        default_repr=repr(frozen),
        source=source,
        line=arg.lineno,
        resolved=True,
        unresolved_reason="",
        slug=slug,
        dest=dest,
        class_name=class_name,
        type_comment=type_comment,
        help_text=f"parameter of {func.name}",
    )


def _extract_functions_file(
    cfg: PythonAstConfig,
    root: Path,
    path: Path,
    names: frozenset[str],
    unresolved: list[str],
) -> tuple[list[KnobEntry], set[str]]:
    rel = _rel(root, path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, OSError) as exc:
        if isinstance(exc, SyntaxError):
            unresolved.append(f"{rel}:{exc.lineno or 0}: syntax error: {exc.msg}")
        else:
            unresolved.append(f"{rel}:0: cannot read file: {exc}")
        return [], set()

    stem = path.stem
    knobs: list[KnobEntry] = []
    found_names: set[str] = set()
    for node in sorted(
        (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))),
        key=lambda n: n.lineno,
    ):
        if node.name not in names:
            continue
        found_names.add(node.name)
        owner = _enclosing_class(tree, node.lineno)
        if owner is not None:
            slug = _ident(f"{cfg.repo}_{stem}_{owner}_{node.name}")
            class_name = (
                f"{cfg.class_prefix}{_pascal(stem)}{_pascal(owner)}{_pascal(node.name)}Knobs"
            )
        else:
            slug = _ident(f"{cfg.repo}_{stem}_{node.name}")
            class_name = f"{cfg.class_prefix}{_pascal(stem)}{_pascal(node.name)}Knobs"

        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults = list(args.defaults)
        pad = len(positional) - len(defaults)
        paired: list[tuple[ast.arg, ast.AST | None]] = []
        for index, arg in enumerate(positional):
            if arg.arg in {"self", "cls"}:
                continue
            default = defaults[index - pad] if index >= pad else None
            paired.append((arg, default))
        for arg, default in zip(args.kwonlyargs, list(args.kw_defaults), strict=True):
            paired.append((arg, default))

        for arg, default in paired:
            knobs.append(_param_knob(cfg.repo, slug, class_name, rel, node, arg, default, unresolved))
    return knobs, found_names


def _field_default(value: ast.AST | None) -> tuple[ast.AST | None, str]:
    if value is None:
        return None, "required field; no upstream default"
    if not (isinstance(value, ast.Call) and _call_name(value) == "field"):
        return value, ""
    keywords = _kw_map(value)
    if "default" in keywords:
        return keywords["default"], ""
    factory = keywords.get("default_factory")
    if isinstance(factory, ast.Lambda):
        return factory.body, ""
    if isinstance(factory, ast.Name) and factory.id == "list":
        return ast.List(elts=[], ctx=ast.Load()), ""
    if factory is not None:
        return None, "default_factory is not a lambda (" + _one_line(ast.unparse(factory), 120) + ")"
    return None, "field() has neither default nor default_factory"


def _extract_dataclasses_file(
    cfg: PythonAstConfig,
    root: Path,
    path: Path,
    class_names: frozenset[str],
    unresolved: list[str],
) -> tuple[list[KnobEntry], set[str]]:
    rel = _rel(root, path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, OSError) as exc:
        if isinstance(exc, SyntaxError):
            unresolved.append(f"{rel}:{exc.lineno or 0}: syntax error: {exc.msg}")
        else:
            unresolved.append(f"{rel}:0: cannot read file: {exc}")
        return [], set()

    knobs: list[KnobEntry] = []
    found_classes: set[str] = set()
    for node in sorted(
        (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name in class_names),
        key=lambda n: n.lineno,
    ):
        found_classes.add(node.name)
        slug = _ident(f"{cfg.repo}_{path.stem}_{node.name}")
        class_name = f"{cfg.class_prefix}{_pascal(path.stem)}{_pascal(node.name)}Knobs"
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            dest = _ident(stmt.target.id)
            ref = f"{slug}__{dest}"
            declared = _declared_type(stmt.annotation)
            expression, reason = _field_default(stmt.value)
            resolved = False
            value: object = None
            if expression is not None:
                resolved, value = _literal(expression)
                if not resolved:
                    reason = "default is not a literal (" + _one_line(ast.unparse(expression), 160) + ")"
            if not resolved:
                unresolved.append(f"{rel}:{stmt.lineno}: {node.name}.{dest}: {reason}")
            frozen = _freeze(value) if resolved else None
            knobs.append(
                KnobEntry(
                    repo=cfg.repo,
                    ref=ref,
                    type=_annotation_for(frozen, declared, resolved),
                    default_repr=repr(frozen) if resolved else "None",
                    source=rel,
                    line=stmt.lineno,
                    resolved=resolved,
                    unresolved_reason="" if resolved else reason,
                    slug=slug,
                    dest=dest,
                    class_name=class_name,
                    type_comment=_type_comment(stmt.annotation),
                    help_text=f"field of {node.name}",
                )
            )
    return knobs, found_classes


def _parse_scalar(text: str) -> object:
    if text in {"null", "Null", "NULL", "~"}:
        return None
    if text in {"true", "True", "TRUE"}:
        return True
    if text in {"false", "False", "FALSE"}:
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        parts = [part.strip() for part in inner.split(",")]
        return [_parse_scalar(part) for part in parts if part]
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _parse_yaml_documents(text: str) -> dict[str, tuple[object, int]]:
    raw_lines = text.splitlines()
    items: list[tuple[int, int, str]] = []
    for index, raw in enumerate(raw_lines, start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        items.append((index, indent, raw.strip()))

    def parse_map(pos: int, indent: int) -> tuple[dict[str, tuple[object, int]], int]:
        mapped: dict[str, tuple[object, int]] = {}
        while pos < len(items) and items[pos][1] == indent:
            line_no, _item_indent, content = items[pos]
            key, sep, rest = content.partition(":")
            if not sep:
                pos += 1
                continue
            key = key.strip()
            rest = rest.strip()
            if rest == "":
                if pos + 1 < len(items) and items[pos + 1][1] > indent:
                    child, pos = parse_map(pos + 1, items[pos + 1][1])
                    mapped[key] = (child, line_no)
                else:
                    mapped[key] = (None, line_no)
                    pos += 1
            else:
                mapped[key] = (_parse_scalar(rest), line_no)
                pos += 1
        return mapped, pos

    if not items:
        return {}
    parsed, _ = parse_map(0, items[0][1])
    return parsed


def _flatten_yaml(
    node: object,
    line: int,
    prefix: tuple[str, ...] = (),
) -> list[tuple[tuple[str, ...], object, int]]:
    if isinstance(node, dict):
        rows: list[tuple[tuple[str, ...], object, int]] = []
        mapping = cast("dict[str, tuple[object, int]]", node)
        for key in sorted(mapping):
            child, child_line = mapping[key]
            rows.extend(_flatten_yaml(child, child_line, (*prefix, str(key))))
        return rows
    return [(prefix, node, line)]


def _extract_cfg_and_yaml(
    cfg: PythonAstConfig,
    root: Path,
    unresolved: list[str],
) -> list[KnobEntry]:
    if not cfg.cfg_attr_roots and not cfg.yaml_globs:
        return []
    slug = cfg.cfg_slug or _ident(f"{cfg.repo}_cfg")
    class_name = cfg.cfg_class_name or f"{cfg.class_prefix}CfgKnobs"
    values: dict[str, list[tuple[object, str, int]]] = {}

    for pattern in cfg.yaml_globs:
        yaml_paths = sorted(root.glob(pattern))
        if not yaml_paths:
            unresolved.append(f"{pattern}:0: no config YAML matched glob")
        for path in yaml_paths:
            rel = _rel(root, path)
            try:
                parsed = _parse_yaml_documents(path.read_text(encoding="utf-8"))
            except OSError as exc:
                unresolved.append(f"{rel}:0: unreadable YAML: {exc}")
                continue
            for key in sorted(parsed):
                child, line = parsed[key]
                for dotted, value, value_line in _flatten_yaml(child, line, (key,)):
                    dest = _ident("__".join(dotted))
                    values.setdefault(dest, []).append((value, rel, value_line))

    if cfg.cfg_attr_roots:
        root_map = {root_name: set(attrs) for root_name, attrs in cfg.cfg_attr_roots}
        found_reads: dict[tuple[str, str], tuple[str, int]] = {}
        for path in _py_files(root, cfg.argparse_exclude_dirs):
            rel = _rel(root, path)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (SyntaxError, OSError) as exc:
                if isinstance(exc, SyntaxError):
                    unresolved.append(f"{rel}:{exc.lineno or 0}: syntax error: {exc.msg}")
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    parent = node.value
                    if (
                        isinstance(parent, ast.Attribute)
                        and isinstance(parent.value, ast.Name)
                        and parent.value.id in root_map
                        and parent.attr in root_map[parent.value.id]
                    ):
                        chain = (parent.attr, node.attr)
                        found_reads.setdefault(chain, (rel, node.lineno))
                elif (
                    isinstance(node, ast.Compare)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.In)
                    and len(node.comparators) == 1
                ):
                    comp = node.comparators[0]
                    if (
                        isinstance(comp, ast.Attribute)
                        and isinstance(comp.value, ast.Name)
                        and comp.value.id in root_map
                        and comp.attr in root_map[comp.value.id]
                    ):
                        ok, value = _literal(node.left)
                        if ok and isinstance(value, str) and value:
                            found_reads.setdefault((comp.attr, value), (rel, node.lineno))
                        else:
                            unresolved.append(
                                f"{rel}:{node.lineno}: membership test on {comp.value.id}.{comp.attr} is not a string literal"
                            )

        for section, name in sorted(found_reads):
            dest = _ident(f"{section}__{name}")
            src, line = found_reads[(section, name)]
            values.setdefault(dest, []).append((None, src, line))

    knobs: list[KnobEntry] = []
    for dest in sorted(values):
        observations = values[dest]
        yaml_obs = [item for item in observations if not item[1].endswith(".py")]
        ast_obs = [item for item in observations if item[1].endswith(".py")]
        chosen_source, chosen_line = (yaml_obs or ast_obs)[0][1], (yaml_obs or ast_obs)[0][2]
        resolved = True
        reason = ""
        default_value: object = None
        if yaml_obs:
            unique = {repr(item[0]) for item in yaml_obs}
            if len(unique) == 1:
                default_value = _freeze(yaml_obs[0][0])
            else:
                resolved = False
                reason = "YAML defaults disagree: " + "; ".join(
                    f"{src}:{line}={value!r}" for value, src, line in yaml_obs
                )
                unresolved.append(f"{chosen_source}:{chosen_line}: {dest}: {reason}")
        else:
            resolved = False
            reason = "cfg attribute is read but has no example-YAML default"
            unresolved.append(f"{chosen_source}:{chosen_line}: {dest}: {reason}")

        if ast_obs and yaml_obs:
            help_text = f"yaml+ast; first read {ast_obs[0][1]}:{ast_obs[0][2]}"
        elif yaml_obs:
            help_text = "example YAML key"
        else:
            help_text = "cfg attribute read"

        knobs.append(
            KnobEntry(
                repo=cfg.repo,
                ref=f"{slug}__{dest}",
                type=_annotation_for(default_value, None, resolved),
                default_repr=repr(default_value) if resolved else "None",
                source=chosen_source,
                line=chosen_line,
                resolved=resolved,
                unresolved_reason=reason,
                slug=slug,
                dest=dest,
                class_name=class_name,
                type_comment="yaml" if yaml_obs else "cfg-attr",
                help_text=help_text,
            )
        )
    return knobs


def _subscript_chain(node: ast.Subscript) -> list[str] | None:
    keys: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Subscript):
        ok, value = _literal(current.slice)
        if not ok or not isinstance(value, str):
            return None
        keys.append(value)
        current = current.value
    keys.reverse()
    return keys


def _extract_dict_keys(
    cfg: PythonAstConfig,
    root: Path,
    unresolved: list[str],
) -> list[KnobEntry]:
    if not cfg.dict_key_targets and not cfg.dict_parent_keys:
        return []
    slug = cfg.dict_slug or _ident(f"{cfg.repo}_checkpoint")
    class_name = cfg.dict_class_name or f"{cfg.class_prefix}CheckpointParamsKnobs"
    scalar_targets = set(cfg.dict_key_targets)
    parent_targets = set(cfg.dict_parent_keys)
    literals: dict[str, list[tuple[object, str, int]]] = {}
    mentions: dict[str, tuple[str, int]] = {}

    for path in _py_files(root, cfg.argparse_exclude_dirs):
        if not cfg.include_tests_in_dict_scan and "tests" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, OSError):
            continue
        rel = _rel(root, path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=False):
                    if key is None or value is None:
                        continue
                    ok, key_value = _literal(key)
                    if not ok or not isinstance(key_value, str):
                        continue
                    if key_value in scalar_targets:
                        lit_ok, lit = _literal(value)
                        if lit_ok:
                            literals.setdefault(key_value, []).append((lit, rel, key.lineno))
                        else:
                            mentions.setdefault(key_value, (rel, key.lineno))
                            unresolved.append(f"{rel}:{key.lineno}: {key_value} default is not a literal")
                    if key_value in parent_targets and isinstance(value, ast.Dict):
                        mentions.setdefault(key_value, (rel, key.lineno))
                        for subkey, subvalue in zip(value.keys, value.values, strict=False):
                            if subkey is None or subvalue is None:
                                unresolved.append(
                                    f"{rel}:{key.lineno}: {key_value} has a non-literal key"
                                )
                                continue
                            sub_ok, sub_name = _literal(subkey)
                            if not sub_ok or not isinstance(sub_name, str):
                                unresolved.append(
                                    f"{rel}:{getattr(subkey, 'lineno', key.lineno)}: {key_value} key is not a string"
                                )
                                continue
                            dest = _ident(f"{key_value}__{sub_name}")
                            val_ok, val = _literal(subvalue)
                            if val_ok:
                                literals.setdefault(dest, []).append((val, rel, subkey.lineno))
                            else:
                                mentions.setdefault(dest, (rel, subkey.lineno))
                                unresolved.append(
                                    f"{rel}:{subkey.lineno}: {dest} default is not a literal"
                                )
            elif isinstance(node, ast.Subscript):
                chain = _subscript_chain(node)
                if chain is None:
                    continue
                for target in scalar_targets:
                    if target in chain:
                        mentions.setdefault(target, (rel, node.lineno))
                for parent_key in parent_targets:
                    if parent_key in chain:
                        mentions.setdefault(parent_key, (rel, node.lineno))
                        idx = chain.index(parent_key)
                        if idx + 1 < len(chain):
                            dest = _ident(f"{parent_key}__" + "__".join(chain[idx + 1 :]))
                            mentions.setdefault(dest, (rel, node.lineno))

    dests = sorted((set(literals) | set(mentions)) - parent_targets)
    knobs: list[KnobEntry] = []
    for dest in dests:
        obs = literals.get(dest, [])
        unique = {repr(_freeze(item[0])) for item in obs}
        if len(unique) == 1:
            frozen = _freeze(obs[0][0])
            source, line = obs[0][1], obs[0][2]
            knobs.append(
                KnobEntry(
                    repo=cfg.repo,
                    ref=f"{slug}__{dest}",
                    type=_annotation_for(frozen, None, True),
                    default_repr=repr(frozen),
                    source=source,
                    line=line,
                    resolved=True,
                    unresolved_reason="",
                    slug=slug,
                    dest=dest,
                    class_name=class_name,
                    type_comment="checkpoint literal",
                    help_text="checkpoint-derived key",
                )
            )
        else:
            if len(unique) > 1:
                reason = "checkpoint literals disagree: " + "; ".join(
                    f"{src}:{line}={value!r}" for value, src, line in obs
                )
            else:
                reason = "checkpoint key is read but has no literal default"
            source, line = mentions.get(dest, (obs[0][1], obs[0][2]) if obs else ("", 0))
            unresolved.append(f"{source}:{line}: {dest}: {reason}")
            knobs.append(
                KnobEntry(
                    repo=cfg.repo,
                    ref=f"{slug}__{dest}",
                    type="object | None",
                    default_repr="None",
                    source=source,
                    line=line,
                    resolved=False,
                    unresolved_reason=reason,
                    slug=slug,
                    dest=dest,
                    class_name=class_name,
                    type_comment="checkpoint",
                    help_text="checkpoint-derived key",
                )
            )
    return knobs


def extract_surface_from_config(
    checkout: Path,
    commit: str,
    cfg: PythonAstConfig,
    *,
    extractor_sha256: str,
    verify_git: bool = True,
) -> ReferenceSurface:
    """Walk *checkout* purely via AST according to *cfg* and build a :class:`ReferenceSurface`."""
    resolved_root = checkout.expanduser().resolve()
    actual_commit = (
        verify_checkout(resolved_root, commit, require_clean=True, allow_head_mismatch=False)
        if verify_git
        else commit.strip().lower()
    )

    unresolved: list[str] = []
    knobs: list[KnobEntry] = []

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=SyntaxWarning)
        if cfg.extract_argparse:
            for path in _py_files(resolved_root, cfg.argparse_exclude_dirs):
                knobs.extend(_extract_argparse_file(cfg, resolved_root, path, unresolved))

        if cfg.function_names:
            fn_set = frozenset(cfg.function_names)
            for path in _py_files(resolved_root, cfg.argparse_exclude_dirs):
                file_knobs, _found = _extract_functions_file(
                    cfg, resolved_root, path, fn_set, unresolved
                )
                knobs.extend(file_knobs)

        for rel_path_str, fn_names in cfg.function_targets:
            target_path = resolved_root / rel_path_str
            if not target_path.is_file():
                unresolved.append(
                    f"{_rel(resolved_root, target_path)}:0: target function file is absent"
                )
                continue
            file_knobs, found = _extract_functions_file(
                cfg, resolved_root, target_path, frozenset(fn_names), unresolved
            )
            knobs.extend(file_knobs)
            for name in sorted(set(fn_names) - found):
                unresolved.append(
                    f"{_rel(resolved_root, target_path)}:0: expected {name} was not found"
                )

        for rel_path_str, class_names in cfg.dataclass_targets:
            target_path = resolved_root / rel_path_str
            if not target_path.is_file():
                unresolved.append(
                    f"{_rel(resolved_root, target_path)}:0: target dataclass file is absent"
                )
                continue
            dc_knobs, found = _extract_dataclasses_file(
                cfg, resolved_root, target_path, frozenset(class_names), unresolved
            )
            knobs.extend(dc_knobs)
            for name in sorted(set(class_names) - found):
                unresolved.append(
                    f"{_rel(resolved_root, target_path)}:0: expected {name} was not found"
                )

        knobs.extend(_extract_cfg_and_yaml(cfg, resolved_root, unresolved))
        knobs.extend(_extract_dict_keys(cfg, resolved_root, unresolved))

    deduped: dict[str, KnobEntry] = {}
    for knob in knobs:
        if knob.ref in deduped:
            unresolved.append(
                f"{knob.source}:{knob.line}: duplicate knob ref {knob.ref}; kept earlier definition"
            )
            continue
        deduped[knob.ref] = knob

    return ReferenceSurface(
        schema_version="1.0.0",
        extractor="python_ast",
        extractor_sha256=extractor_sha256,
        commits={cfg.repo: actual_commit},
        knobs=tuple(sorted(deduped.values(), key=lambda k: (k.repo, k.ref))),
        unresolved=tuple(sorted(set(unresolved))),
    )


class PythonAstExtractor:
    """Pure-AST :class:`~bathos.registry.extractors.KnobExtractor` implementation."""

    name = "python_ast"

    def extractor_sha256(self) -> str:
        """Return SHA-256 of ``python_ast.py`` bytes."""
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def extract(
        self,
        checkout: Path,
        commit: str,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> ReferenceSurface:
        """Extract knobs from *checkout* at *commit* after verifying clean tree + HEAD."""
        if config is None:
            raise ValueError(
                "PythonAstExtractor.extract requires a config mapping with at least 'repo'"
            )
        ast_cfg = (
            config
            if isinstance(config, PythonAstConfig)
            else PythonAstConfig.from_dict(config)
        )
        return extract_surface_from_config(
            checkout,
            commit,
            ast_cfg,
            extractor_sha256=self.extractor_sha256(),
            verify_git=True,
        )


def extract_knobs_run(
    checkout: Path | str | None,
    commit: str,
    config: PythonAstConfig | Mapping[str, Any],
    *,
    checkout_env_var: str | None = None,
    catalog_dir: Path | str | None = None,
    out_path: Path | str | None = None,
    project_slug: str = "",
) -> tuple[ReferenceSurface, str]:
    """Run pure-AST extraction as a tracked ``bth`` run (§4.1).

    Returns ``(surface, run_id)``.
    """
    ast_cfg = config if isinstance(config, PythonAstConfig) else PythonAstConfig.from_dict(config)
    resolved_checkout = resolve_explicit_checkout(checkout, env_var=checkout_env_var)
    extractor = PythonAstExtractor()
    surface = extractor.extract(resolved_checkout, commit, config=ast_cfg.to_dict())

    written_outputs: list[str] = []
    if out_path is not None:
        out = Path(out_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(surface.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written_outputs.append(str(out))

    cat_dir = Path(catalog_dir).resolve() if catalog_dir is not None else default_catalog_dir()
    slug = project_slug or ast_cfg.repo
    git_state = capture_git_state(resolved_checkout)
    run = Run(
        project_slug=slug,
        command=f"bth registry extract --repo {ast_cfg.repo} --commit {commit}",
        argv=[
            "bth",
            "registry",
            "extract",
            str(resolved_checkout),
            "--repo",
            ast_cfg.repo,
            "--commit",
            commit,
        ],
        git_hash=str(getattr(git_state, "git_hash", commit)),
        git_branch=str(getattr(git_state, "git_branch", "unknown")),
        git_dirty=bool(getattr(git_state, "git_dirty", False)),
        exit_code=0,
        status="completed",
        output_paths=written_outputs,
        metadata=json.dumps(
            {
                "repo": ast_cfg.repo,
                "pinned_commit": commit,
                "extractor": extractor.name,
                "extractor_sha256": surface.extractor_sha256,
                "knob_count": len(surface.knobs),
                "unresolved_count": len(surface.unresolved),
            },
            sort_keys=True,
        ),
        tags=[
            "registry_extract",
            f"repo:{ast_cfg.repo}",
            f"extractor:{extractor.name}",
        ],
    )
    record_run(run, cat_dir)  # in the project of the caller, not in the checkout
    return surface, run.id
