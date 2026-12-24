"""Pushed-branch provenance gate (debt #4272, backlog #7331, Phase 1).

A run that produces a finding is refused when the code behind it is not on a pushed branch.
This module holds the gate's core: configuration, the entry-file scan, `bth submit` segment
parsing, the one decision table (`classify`), the git check (`check`), the attestation that
lets a compute node skip the check, the metadata record and the refusal payload.

Nothing here connects to `bth run` or `bth submit`; the wiring is a later track. The module
imports no `duckdb`, `bathos.parity` or `bathos.runner`, so it stays light on a compute node.
Git runs only for a finding or advisory run (`check` is never called for `level = none`).
No git command contacts a remote: the check reads local remote-tracking refs only.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import zlib
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, NoReturn

from bathos.cluster import _find_bth_run_idx
from bathos.code_closure import compute_closure
from bathos.dependency_provenance import _strip_wrapper_prefix
from bathos.errors import PushedGateConfigError
from bathos.git import _GIT_REPO_LOCATION_ENV_VARS
from bathos.pristine import _discover_python_source_roots

if TYPE_CHECKING:  # sidecar.py imports duckdb; the gate only reads attributes of a Sidecar.
    from bathos.sidecar import Sidecar

__all__ = [
    "Attested",
    "CheckResult",
    "Classification",
    "Entry",
    "PushedGateConfig",
    "Problem",
    "Segment",
    "check",
    "emit_no_remote_notice",
    "classify",
    "adjacent_sidecar",
    "decode_attestation",
    "encode_attestation",
    "entry_digest",
    "entry_files",
    "gate_record",
    "load_config",
    "match_attestation",
    "parse_submit_command",
    "refusal_payload",
]

# ── Configuration (FR-9) ─────────────────────────────────────────────────────

# "cli" when `bth run` is the caller; it only picks the wording of hints.
surface_var: ContextVar[str] = ContextVar("bth_pushed_surface", default="")

_POLICIES = ("off", "warn", "refuse")
_CONFIG_KEYS = ("policy", "no_remote", "remote", "finding_dirs", "check_imports")
_ENV_POLICY = "BTH_PUSHED_POLICY"
_GIT_TIMEOUT_S = 30
_SCRIPT_SUFFIXES = (".py", ".sh", ".bash", ".slurm", ".R", ".jl")
_INTERPRETER_RE = re.compile(r"python(?:3(?:\.\d+)?)?|uv")
_INTERPRETER_PASSTHROUGH = {"run", "python", "python3"}
# Options of `bth run`, as the real cyclopts app declares them (test_pushed_gate compares both
# lists with the app). `_bth_run_segment` reads these to find the inner argv and the sidecar.
_BTH_RUN_VALUE_OPTS = frozenset(
    {
        "--script-path",
        "--project-slug",
        "--catalog-dir",
        "--output-paths",
        "--tags",
        "--agent-mode",
        "--derived-from",
        "--campaign-id",
        "--sidecar",
        "--component-id",
        "--component-sidecar-sha256",
        "--bth-seed",
        "--from-observation",
        "--bth-on-remote",
        "--bth-remote-worktree",
        "--bth-remote-bth",
        "--deciding-check-for",
        "--inputs",
        "--bth-project-root",
        "--bth-allow-dirty-reason",
        "--bth-pristine-root",
        "--bth-pristine-share",
    }
)
# Read by the gate from a `bth submit` run but not an option of the `bth run` app itself.
_GATE_ONLY_VALUE_OPTS = frozenset({"--bth-allow-unpushed-reason"})
_BTH_RUN_FLAG_OPTS = frozenset(
    {
        "--no-sidecar",
        "--allow-stale",
        "--bth-allow-unbound-outputs",
        "--bth-push-bundle",
        "--coverage-validation",
        "--bth-require-clean",
        "--bth-pristine",
        "--heldout-fast-path",
    }
)
_PY_VALUE_FLAGS = frozenset(
    {
        "-c",
        "-m",
        "-W",
        "-X",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--project",
        "--directory",
        "--python",
        "-p",
        "--extra",
        "--group",
        "--only-group",
        "--no-group",
        "--package",
        "--from",
        "--index",
        "--default-index",
        "--index-url",
        "--extra-index-url",
        "--env-file",
        "--config-file",
        "--cache-dir",
        "--prerelease",
        "--resolution",
    }
)


@dataclass(frozen=True)
class PushedGateConfig:
    """The resolved `[run.pushed]` table and `BTH_PUSHED_POLICY` (FR-9)."""

    policy: str = "refuse"
    no_remote: str = "warn"
    remote: str = ""
    finding_dirs: tuple[str, ...] = ()
    check_imports: bool = True
    policy_source: str = "default"
    project_dir: Path | None = None
    advisories: tuple[str, ...] = ()


def _find_config_file(start: Path) -> Path | None:
    here = start if start.is_dir() else start.parent
    for d in (here, *here.parents):
        cand = d / ".bth.toml"
        if cand.is_file():
            return cand
    return None


def _fail_config(cfg: Path | None, key: str, message: str) -> NoReturn:
    line = _key_line(cfg, key) if key else 0
    at = f"{cfg}:{line}" if line else str(cfg)
    hint = f"fix that line: {at}" if line else f"fix the [run.pushed] table in {cfg}"
    raise PushedGateConfigError(f"{at}: {message}", hint=hint)


def _normalise_finding_dir(value: str, cfg: Path) -> str:
    """A relative directory prefix, normalised ("." = every script in the project)."""
    text = value.strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in PurePosixPath(text).parts:
        _fail_config(
            cfg,
            "finding_dirs",
            f"[run.pushed].finding_dirs entry {value!r} must be a relative directory "
            "prefix with no '..' part",
        )
    return "/".join(part for part in PurePosixPath(text).parts if part != ".") or "."


def _key_line(path: Path | None, key: str) -> int:
    """The 1-based line of `key = ...` under `[run.pushed]`, or 0 when it cannot be found."""
    if path is None:
        return 0
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
    section = ""
    for number, text in enumerate(lines, start=1):
        if text.lstrip().startswith("["):
            section = text.split("#")[0].strip().strip("[]").replace(" ", "").replace('"', "")
        elif section == "run.pushed" and pattern.match(text):
            return number
    return 0


def load_config(start: Path) -> PushedGateConfig:
    """Read `[run.pushed]` from the nearest `.bth.toml` at or above `start`.

    `start` is the first entry file, or the cwd when there is none. An unknown key, a wrong
    type or an invalid `BTH_PUSHED_POLICY` raises `PushedGateConfigError`; a `.bth.toml` that
    is not valid TOML is skipped with an advisory, as the runner already tolerates one.
    """
    cfg_path = _find_config_file(Path(start))
    advisories: list[str] = []
    data: dict = {}
    project_dir: Path | None = None
    if cfg_path is not None:
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            project_dir = cfg_path.parent
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            advisories.append(f"{cfg_path}: skipped, not readable as TOML ({exc})")
            data = {}
            project_dir = None

    run = data.get("run", {})
    if not isinstance(run, dict):
        _fail_config(cfg_path, "", "[run] must be a table")
    pushed = run.get("pushed", {})
    if not isinstance(pushed, dict):
        _fail_config(cfg_path, "", "[run.pushed] must be a table")
    for key in pushed:
        if key not in _CONFIG_KEYS:
            _fail_config(
                cfg_path,
                key,
                f"[run.pushed] unknown key {key!r}; allowed keys: {', '.join(_CONFIG_KEYS)}",
            )

    policy = "refuse"
    policy_source = "default"
    if "policy" in pushed:
        policy = pushed["policy"]
        if not isinstance(policy, str) or policy not in _POLICIES:
            _fail_config(cfg_path, "policy", f"[run.pushed].policy must be one of {_POLICIES}")
        policy_source = "config"

    no_remote = "warn"
    if "no_remote" in pushed:
        no_remote = pushed["no_remote"]
        if not isinstance(no_remote, str) or no_remote not in _POLICIES:
            _fail_config(
                cfg_path, "no_remote", f"[run.pushed].no_remote must be one of {_POLICIES}"
            )

    remote = ""
    if "remote" in pushed:
        remote = pushed["remote"]
        if not isinstance(remote, str):
            _fail_config(cfg_path, "remote", "[run.pushed].remote must be a string")

    finding_dirs: tuple[str, ...] = ()
    if "finding_dirs" in pushed:
        raw = pushed["finding_dirs"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            _fail_config(
                cfg_path, "finding_dirs", "[run.pushed].finding_dirs must be a list of strings"
            )
        finding_dirs = tuple(_normalise_finding_dir(x, cfg_path or Path(".")) for x in raw)

    check_imports = True
    if "check_imports" in pushed:
        check_imports = pushed["check_imports"]
        if not isinstance(check_imports, bool):
            _fail_config(
                cfg_path, "check_imports", "[run.pushed].check_imports must be true or false"
            )

    if _ENV_POLICY in os.environ:
        env_value = os.environ[_ENV_POLICY]
        if env_value not in _POLICIES:
            raise PushedGateConfigError(
                f"{_ENV_POLICY}={env_value!r} is invalid; must be one of {_POLICIES}",
                hint=f"fix or unset {_ENV_POLICY}",
            )
        policy = env_value
        policy_source = "env"

    return PushedGateConfig(
        policy=policy,
        no_remote=no_remote,
        remote=remote,
        finding_dirs=finding_dirs,
        check_imports=check_imports,
        policy_source=policy_source,
        project_dir=project_dir,
        advisories=tuple(advisories),
    )


# ── Entry files (FR-3 input, BLOCKER 2 rules 1-3) ───────────────────────────


@dataclass(frozen=True)
class Entry:
    """One entry file of an invocation and the sidecar its run will use.

    ``via_module`` marks a file found through `-m`. ``package_depth`` is how many package
    directories enclose it, taken from the dotted name, so its `__init__.py` chain is walked up
    to the search root and not up to the first gap (recheck 6).
    """

    path: Path
    sidecar: Path | None = None
    via_module: bool = False
    package_depth: int = 0


def _is_file(path: Path) -> bool:
    """``Path.is_file`` that reads an OS refusal (name too long, bad bytes) as "not a file"."""
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def adjacent_sidecar(script: Path) -> Path | None:
    """The `<stem>.bth.toml` next to ``script`` when it exists, else None."""
    cand = script.with_name(script.stem + ".bth.toml")
    return cand if _is_file(cand) else None


def _is_harness_adapter(path: Path) -> bool:
    adapters = Path(__file__).resolve().parent / "harness_adapters"
    try:
        path.resolve().relative_to(adapters)
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def _repo_top(cwd: Path) -> Path | None:
    """The nearest directory at or above ``cwd`` that holds a `.git` entry (no git call)."""
    here = cwd.resolve()
    for d in (here, *here.parents):
        try:
            if (d / ".git").exists():
                return d
        except (OSError, ValueError):
            return d
    return None


def _search_roots(cwd: Path) -> list[Path]:
    """Where a `-m` module may live (recheck 3, 8): cwd, cwd/src, the project base and its src,
    the repository top and its src, and any discovered source root. Each one that exists."""
    base = _base_dir(cwd / "_probe.py")
    top = _repo_top(cwd)
    roots = [cwd, cwd / "src", base, base / "src"]
    if top is not None:
        roots += [top, top / "src"]
    try:
        discovered, _names = _discover_python_source_roots(cwd)
    except OSError:
        discovered = []
    roots.extend(Path(d) for d in discovered)
    out: list[Path] = []
    for root in roots:
        if root.is_dir() and root not in out:
            out.append(root)
    return out


def _module_files(name: str, cwd: Path) -> list[tuple[Path, int]]:
    """Every local file the `-m` name resolves to, one per search root that has it, as
    (file, package depth). A package gives its `__main__.py`, whose depth counts the package."""
    parts = name.split(".") if name else []
    if not parts or not all(parts) or parts[0] == "bathos":
        return []
    found: list[tuple[Path, int]] = []
    for root in _search_roots(cwd):
        base = root.joinpath(*parts)
        for cand, depth in (
            (base / "__main__.py", len(parts)),
            (base.with_suffix(".py"), len(parts) - 1),
        ):
            if _is_file(cand):
                hit = (cand.resolve(), depth)
                if all(hit[0] != path for path, _d in found):
                    found.append(hit)
                break
    return found


def _scan_script(argv: list[str], cwd: Path) -> tuple[Path | None, list[tuple[Path, int]]]:
    """The script `_find_script_path` would return, and the `-m` module files met before it.

    Mirrors `runner._find_script_path` without importing `runner` (which imports duckdb).
    Differences, each pinned by test_pushed_gate: `python3.<n>` counts as `python3` (also after
    `uv run`); `-m` yields modules, never the script; the harness adapter rule is in
    `entry_files`. `-m` is read in every spelling: `-m pkg`, `-mpkg`, `-um pkg`, `--module pkg`,
    `--module=pkg`. Only the first `-m` is used.
    """
    if not argv:
        return None, []
    wrapped = _strip_wrapper_prefix(argv)
    if wrapped is not None:
        return _scan_script(wrapped, cwd)

    first = Path(argv[0]).name.lower()
    if not _INTERPRETER_RE.fullmatch(first):
        candidate = cwd / argv[0] if not Path(argv[0]).is_absolute() else Path(argv[0])
        if _is_file(candidate) and candidate.suffix == ".py":
            return candidate.resolve(), []
        return None, []

    modules: list[tuple[Path, int]] = []
    module_seen = False
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg.lower() in _INTERPRETER_PASSTHROUGH or _INTERPRETER_RE.fullmatch(arg.lower()):
            i += 1
            continue
        if arg in _PY_VALUE_FLAGS:
            if arg == "-m" and i + 1 < len(argv) and not module_seen:
                modules, module_seen = _module_files(argv[i + 1], cwd), True
            i += 2
            continue
        if arg == "--module" or arg.startswith("--module="):
            if arg == "--module":
                value, step = (argv[i + 1] if i + 1 < len(argv) else ""), 2
            else:
                value, step = arg.split("=", 1)[1], 1
            if not module_seen:
                modules, module_seen = _module_files(value, cwd), True
            i += step
            continue
        if re.fullmatch(r"-[A-Za-z][^=]*", arg) and "m" in arg[1:]:
            letters = arg[1:]
            k = letters.index("m")
            if not any(c in "cWX" for c in letters[:k]):
                # `-mpkg` carries the module; `-um` takes it from the next argument.
                if k == len(letters) - 1:
                    value, step = (argv[i + 1] if i + 1 < len(argv) else ""), 2
                else:
                    value, step = letters[k + 1 :], 1
                if not module_seen:
                    modules, module_seen = _module_files(value, cwd), True
                i += step
                continue
        if arg.startswith("-"):
            i += 1
            continue
        candidate = cwd / arg if not Path(arg).is_absolute() else Path(arg)
        if _is_file(candidate) and candidate.suffix == ".py":
            return candidate.resolve(), modules
        return None, modules
    return None, modules


def entry_files(argv: Sequence[str], cwd: Path) -> list[Entry]:
    """The entry files of one invocation, in order, without duplicates (BLOCKER 2 rules 1-3).

    1. The script `_find_script_path` would return.
    2. Each `-m` module the scan meets before any script, resolved under the search roots
       (`_search_roots`); each match is an entry with ``via_module`` set.
    3. With neither, every argv token that names an existing file with a script suffix.

    Files under the running package's `harness_adapters/` are never entry files; the rest of
    argv is then scanned by rule 3, so a harness run checks the harness file it is given.
    """
    cwd = Path(cwd)
    tokens = [str(a) for a in argv]
    script, modules = _scan_script(tokens, cwd)
    if script is not None and _is_harness_adapter(script):
        return _rule_three(tokens, cwd, skip_adapter=True)
    found: list[Entry] = []
    if script is not None:
        found.append(Entry(script))
    found.extend(Entry(path, via_module=True, package_depth=depth) for path, depth in modules)
    return _dedupe_entries(found) if found else _rule_three(tokens, cwd, skip_adapter=False)


def _rule_three(tokens: Sequence[str], cwd: Path, *, skip_adapter: bool) -> list[Entry]:
    found: list[Entry] = []
    for tok in tokens:
        if skip_adapter and _names_adapter(tok, cwd):
            continue
        p = cwd / tok if not Path(tok).is_absolute() else Path(tok)
        if _is_file(p) and p.suffix in _SCRIPT_SUFFIXES:
            found.append(Entry(p.resolve()))
    return _dedupe_entries(found)


def _names_adapter(token: str, cwd: Path) -> bool:
    p = cwd / token if not Path(token).is_absolute() else Path(token)
    try:
        return p.exists() and _is_harness_adapter(p)
    except OSError:
        return False


def _dedupe_entries(entries: Sequence[Entry]) -> list[Entry]:
    out: list[Entry] = []
    seen: set[Path] = set()
    for entry in entries:
        if entry.path not in seen:
            seen.add(entry.path)
            out.append(entry)
    return out


# ── `bth submit` segments (BLOCKER 2) ───────────────────────────────────────


@dataclass(frozen=True)
class Segment:
    """One command of a `bth submit` line.

    For a `bth run` segment ``argv`` is the inner argv: the script path and its arguments, as
    cyclopts binds them, with every `bth run` option removed. Options are read from anywhere
    before the first `--` (``sidecar``, ``no_sidecar``, ``campaign``, ``deciding_check_for``,
    ``allow_unpushed_reason``). For other commands ``argv`` is the segment's own tokens.

    A non-empty ``unresolved`` says why the script cannot be read (an unknown or unterminated
    shell construct, or unparseable quoting). Then ``argv`` is empty and the segment is handled
    as a `bth run` with no entry file: checked, noted, no attestation (spec, submit rules).
    """

    argv: tuple[str, ...]
    is_bth_run: bool
    sidecar: str = ""
    no_sidecar: bool = False
    campaign: str = ""
    deciding_check_for: str = ""
    allow_unpushed_reason: str = ""
    unresolved: str = ""


def _is_single_string(command: Sequence[str]) -> bool:
    return len(command) == 1 and any(ch in command[0] for ch in (" ", "\t", "\n", ";", "&", "|"))


def _match_bt(text: str, i: int) -> int:
    """Index just past the backtick that closes a `...` body that starts at ``i``."""
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            return i + 1
        i += 1
    raise ValueError("unterminated backtick")


def _match_dq(text: str, i: int) -> int:
    """Index just past the double quote that closes a "..." body that starts at ``i``."""
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return i + 1
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            i = _match_close(text, i + 2, ")" if text[i + 1] == "(" else "}") + 1
            continue
        if ch == "`":
            i = _match_bt(text, i + 1)
            continue
        i += 1
    raise ValueError("unterminated double quote")


def _match_close(text: str, i: int, close: str) -> int:
    """Index of the ``close`` that ends a `$(...)` or `${...}` body starting at ``i``. Quotes,
    backslashes, nested substitutions and, for `$(`, plain parentheses are skipped over."""
    n = len(text)
    depth = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise ValueError("unterminated single quote")
            i = j + 1
            continue
        if ch == '"':
            i = _match_dq(text, i + 1)
            continue
        if ch == "`":
            i = _match_bt(text, i + 1)
            continue
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            i = _match_close(text, i + 2, ")" if text[i + 1] == "(" else "}") + 1
            continue
        if ch == "(" and close == ")":
            depth += 1
        elif ch == close:
            if depth == 0:
                return i
            depth -= 1
        i += 1
    raise ValueError(f"unterminated {close}")


def _substitution_bodies(text: str, *, in_dq: bool = False) -> list[str]:
    """The bodies of the outermost `$(...)` and backtick substitutions in ``text``."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_dq:
            j = text.find("'", i + 1)
            if j < 0:
                break
            i = j + 1
            continue
        try:
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                end = _match_close(text, i + 2, ")")
                out.append(text[i + 2 : end])
                i = end + 1
                continue
            if ch == "`":
                end = _match_bt(text, i + 1)
                out.append(text[i + 1 : end - 1])
                i = end
                continue
        except ValueError:
            break
        i += 1
    return out


def _ansi_c(text: str, i: int) -> tuple[str, int]:
    """A `$'...'` word at ``i``, as one shell-quoted word, and the index after it."""
    n = len(text)
    j = i + 2
    buf: list[str] = []
    while j < n and text[j] != "'":
        if text[j] == "\\" and j + 1 < n:
            buf.append(text[j : j + 2])
            j += 2
        else:
            buf.append(text[j])
            j += 1
    if j >= n:
        raise ValueError("unterminated $'")
    raw = "".join(buf)
    try:
        value = codecs.decode(raw, "unicode_escape")
    except (UnicodeDecodeError, ValueError):
        value = raw
    return shlex.quote(value), j + 1


def _skip_redirect(text: str, i: int, cur: list[str]) -> int:
    """Consume a redirection at ``i``: the operator, the fd digit before it, and its target."""
    cur[:] = list(re.sub(r"(^|\s)\d+$", r"\1", "".join(cur)))
    n = len(text)
    while i < n and text[i] in "<>&":
        i += 1
    while i < n and text[i] in " \t":
        i += 1
    quote = ""
    while i < n:
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"':
                i += 1
        elif ch in "'\"":
            quote = ch
        elif ch == "\\":
            i += 1
        elif ch in " \t\n;&|()<>":
            break
        i += 1
    return i


def _split_raw(text: str) -> list[tuple[str, str, list[str]]]:
    """Split a shell line into ``(segment text, unresolved reason, nested texts)``.

    Breaks at unquoted newlines, `;`, `&&`, `||`, `|`, `&`, `(` and `)`. A `$(...)`, `$((...))`,
    `${...}` or backtick word stays one word (quoted for shlex). Its body is a nested text when
    it mentions `bth`, so a `bth run` inside it is parsed as a segment of its own (recheck 1).
    Redirections are removed with their targets, `$'...'` is decoded, and a construct that does
    not close ends the line: that segment carries the reason.
    """
    out: list[tuple[str, str, list[str]]] = []
    cur: list[str] = []
    nested: list[str] = []
    i = 0
    n = len(text)
    word_start = True
    reason = ""
    try:
        while i < n:
            ch = text[i]
            nxt = text[i + 1] if i + 1 < n else ""
            if ch == "$" and nxt == "'":
                piece, i = _ansi_c(text, i)
                cur.append(piece)
                word_start = False
                continue
            if ch == "$" and nxt in ("(", "{"):
                end = _match_close(text, i + 2, ")" if nxt == "(" else "}")
                if nxt == "(" and "bth" in text[i + 2 : end]:
                    nested.append(text[i + 2 : end])
                cur.append(shlex.quote(text[i : end + 1]))
                word_start = False
                i = end + 1
                continue
            if ch == "`":
                end = _match_bt(text, i + 1)
                if "bth" in text[i + 1 : end - 1]:
                    nested.append(text[i + 1 : end - 1])
                cur.append(shlex.quote(text[i:end]))
                word_start = False
                i = end
                continue
            if ch == '"':
                end = _match_dq(text, i + 1)
                raw = text[i:end]
                nested.extend(b for b in _substitution_bodies(raw, in_dq=True) if "bth" in b)
                cur.append(raw)
                word_start = False
                i = end
                continue
            if ch == "'":
                j = text.find("'", i + 1)
                if j < 0:
                    raise ValueError("unterminated single quote")
                cur.append(text[i : j + 1])
                word_start = False
                i = j + 1
                continue
            if ch == "\\" and nxt:
                if nxt != "\n":
                    cur.append(ch)
                    cur.append(nxt)
                    word_start = False
                i += 2
                continue
            if ch == "#" and word_start:
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch in "<>" or (ch == "&" and nxt == ">"):
                i = _skip_redirect(text, i, cur)
                word_start = False
                continue
            if ch in "\n;()&|":
                out.append(("".join(cur), "", nested))
                cur, nested, word_start = [], [], True
                i += 2 if ch in "&|" and nxt == ch else 1
                continue
            cur.append(ch)
            word_start = ch in " \t"
            i += 1
    except ValueError as exc:
        reason = str(exc)
    out.append(("".join(cur), reason, nested))
    return [(seg, why, nest) for seg, why, nest in out if seg.strip() or why]


def _tokens_of_or_none(text: str) -> list[str] | None:
    try:
        return shlex.split(text, comments=False)
    except ValueError:
        return None


def _segment_of(seg_text: str, reason: str) -> Segment:
    mentions_bth = re.search(r"\bbth\b", seg_text) is not None
    if reason:
        if mentions_bth:
            return Segment(argv=(), is_bth_run=True, unresolved=reason)
        return Segment(argv=(seg_text,), is_bth_run=False)
    tokens = _tokens_of_or_none(seg_text)
    if tokens is None:
        if mentions_bth:
            return Segment(argv=(), is_bth_run=True, unresolved="unparseable quoting")
        return Segment(argv=(seg_text,), is_bth_run=False)
    if _find_bth_run_idx(tokens) is not None:
        return _bth_run_segment(tokens)
    return Segment(argv=tuple(tokens), is_bth_run=False)


def _segments_of(text: str) -> list[Segment]:
    out: list[Segment] = []
    for seg_text, reason, nested in _split_raw(text):
        for body in nested:
            out.extend(_segments_of(body))
        out.append(_segment_of(seg_text, reason))
    return out


def _bth_run_segment(tokens: list[str]) -> Segment:
    run_idx = _find_bth_run_idx(tokens)
    assert run_idx is not None
    rest = tokens[run_idx + 1 :]
    sidecar = campaign = deciding = allow = ""
    no_sidecar = False
    inner: list[str] = []
    started = False  # an unknown option before the script is skipped; after it, an argument
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            inner.extend(rest[i + 1 :])
            break
        if not tok.startswith("--"):
            inner.append(tok)
            started = True
            i += 1
            continue
        name, has_eq, inline = tok.partition("=")
        name = name.replace("_", "-")  # the app accepts either spelling (recheck 7)
        if name in _BTH_RUN_VALUE_OPTS or name in _GATE_ONLY_VALUE_OPTS:
            if has_eq:
                value, i = inline, i + 1
            else:
                value, i = (rest[i + 1] if i + 1 < len(rest) else ""), i + 2
            if name == "--script-path":
                inner.append(value)
                started = True
            elif name == "--sidecar":
                sidecar = value
            elif name == "--campaign-id":
                campaign = value
            elif name == "--deciding-check-for":
                deciding = value
            elif name == "--bth-allow-unpushed-reason":
                allow = value
            continue
        if name in _BTH_RUN_FLAG_OPTS:
            no_sidecar = no_sidecar or name == "--no-sidecar"
            i += 1
            continue
        # The app drops these from the script's argv too: list companions and negations (recheck 11).
        negated = name.startswith("--no-") and "--" + name[len("--no-") :] in _BTH_RUN_FLAG_OPTS
        if name.startswith(("--empty-", "--no-no-")) or negated:
            i += 1
            continue
        if started:
            inner.append(tok)
        i += 1
    argv: tuple[str, ...] = tuple(inner)
    unresolved = ""
    if inner and any(mark in inner[0] for mark in ("$(", "`", "${")):
        argv = ()
        unresolved = "unknown construct in the script path"
    return Segment(
        argv=argv,
        is_bth_run=True,
        sidecar=sidecar,
        no_sidecar=no_sidecar,
        campaign=campaign,
        deciding_check_for=deciding,
        allow_unpushed_reason=allow,
        unresolved=unresolved,
    )


def parse_submit_command(command: Sequence[str]) -> list[Segment]:
    """Split a `bth submit` command into segments.

    A token-list command is one segment. A single-string command is split on its raw text (see
    `_split_raw`); a `bth run` inside a `$(...)` or backtick is a segment too. A segment whose
    tokens hold a `bth run` becomes a `bth run` segment whose argv is the inner argv. A `bth run`
    whose script cannot be read carries ``unresolved`` (recheck 1).
    """
    if _is_single_string(command):
        return _segments_of(command[0])
    if not command:
        return []
    tokens = list(command)
    if _find_bth_run_idx(tokens) is not None:
        return [_bth_run_segment(tokens)]
    return [Segment(argv=tuple(tokens), is_bth_run=False)]


# ── The decision table (FR-1, BLOCKER 3) ────────────────────────────────────


@dataclass(frozen=True)
class Classification:
    """`level` from the first matching row of the decision table; ``exempt_reason`` "" = none."""

    level: Literal["finding", "advisory", "none"]
    triggers: tuple[str, ...]
    exempt_reason: str


_FINDING_STAGES = frozenset({"validation", "ablation", "production"})


def _kind(sidecar: Sidecar) -> str:
    return str(getattr(sidecar.kind, "value", sidecar.kind))


def _stage_trigger(sc: Sidecar) -> bool:
    return bool(sc.stage_name_declared) and sc.gate_stage in _FINDING_STAGES


def _spike(sc: Sidecar) -> bool:
    return bool(sc.stage_name_declared) and sc.stage_name_raw == "spike"


def _in_finding_dir(entries: Sequence[Entry | Path], config: PushedGateConfig) -> bool:
    if not config.finding_dirs or config.project_dir is None:
        return False
    root = config.project_dir.resolve()
    for entry in entries:
        try:
            path = entry.path if isinstance(entry, Entry) else Path(entry)
            rel = path.resolve().relative_to(root).as_posix()
        except ValueError:
            continue
        for prefix in config.finding_dirs:
            if prefix == "." or rel == prefix or rel.startswith(prefix + "/"):
                return True
    return False


def classify(
    *,
    sidecars: Sequence[Sidecar],
    entries: Sequence[Path],
    config: PushedGateConfig,
    campaign: str = "",
    deciding_check_for: str = "",
    override_reason: str = "",
) -> Classification:
    """Classify one invocation as `finding`, `advisory` or `none` (FR-1). Pure: no git, no catalog."""
    triggers: list[str] = []
    if any(_stage_trigger(sc) for sc in sidecars):
        triggers.append("stage")
    if campaign:
        triggers.append("campaign")
    if any(sc.parity_record for sc in sidecars):
        triggers.append("parity_record")
    if deciding_check_for:
        triggers.append("deciding_check")
    if _in_finding_dir(entries, config):
        triggers.append("finding_dir")
    if triggers:
        level: Literal["finding", "advisory", "none"] = "finding"
    else:
        advisory: list[str] = []
        for sc in sidecars:
            kind = _kind(sc)
            if kind == "benchmark":
                advisory.append("benchmark_sidecar")
            elif kind == "validation":
                advisory.append("validation_sidecar")
            elif kind == "experiment" and not sc.stage_name_declared and sc.outcomes:
                advisory.append("unstaged_outcomes")
        if advisory:
            triggers = advisory
            level = "advisory"
        elif any(_spike(sc) for sc in sidecars):
            triggers = ["spike_stage"]
            level = "advisory"
        else:
            return Classification(level="none", triggers=(), exempt_reason="")

    exempt = ""
    if override_reason.strip():
        exempt = f"cli:{override_reason.strip()}"
    elif not any(_stage_trigger(sc) for sc in sidecars) and any(
        _kind(sc) == "experiment" and _spike(sc) for sc in sidecars
    ):
        # A spike is exempt only when no sidecar declares a finding stage (W3).
        exempt = "stage:spike"
    return Classification(level=level, triggers=tuple(triggers), exempt_reason=exempt)


# ── The git check (FR-2, FR-4, FR-12, FR-13; "A file is pushed only if ...") ─

_NO_REMOTE_NOTICE = (
    'note: pushed-gate: no remote-tracking ref confirms this code is pushed (no_remote = "warn"); '
    'running anyway (no_remote = "off" silences this)'
)
_notice_printed = False


def emit_no_remote_notice() -> bool:
    """Print the one `no_remote` stderr line, at most once per process (FR-10). True if printed."""
    global _notice_printed
    if _notice_printed:
        return False
    _notice_printed = True
    print(_NO_REMOTE_NOTICE, file=sys.stderr)
    return True


@dataclass(frozen=True)
class Problem:
    """One reason the check does not pass. ``hint`` holds the commands that fix it."""

    kind: str
    path: str = ""
    repo: str = ""
    detail: str = ""
    hint: str = ""

    def __post_init__(self) -> None:
        if self.kind == "git_error" and not self.hint:
            if "did not finish" in self.detail:
                hint = "git did not answer in 30 s; retry the same command."
            elif "could not start" in self.detail:
                hint = "git could not be run; install git or fix PATH, then rerun."
            else:
                hint = (
                    "git could not read this repository; fix the git error named above, then rerun."
                )
            object.__setattr__(self, "hint", hint)


@dataclass(frozen=True)
class CheckResult:
    status: Literal["passed", "warned", "refused", "no_remote", "off"]
    head_sha: str = ""
    branch: str = ""
    remote_ref: str = ""
    problems: tuple[Problem, ...] = ()
    untracked_unchecked: bool = False
    external_files: tuple[str, ...] = ()
    dynamic_sites: tuple[str, ...] = ()
    parse_errors: tuple[str, ...] = ()
    limits: tuple[str, ...] = ()


class _GitError(Exception):
    """A git command failed or timed out. Never read as "pushed"."""


# Variables that steer git's object or repository lookup. An inherited value would make the
# gate read another repository, replaced objects or grafted history (C6, C7).
_GIT_SCRUBBED_ENV = frozenset(
    {"GIT_CEILING_DIRECTORIES", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE", "GIT_NO_REPLACE_OBJECTS"}
)


def _git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _GIT_REPO_LOCATION_ENV_VARS and k not in _GIT_SCRUBBED_ENV
    }
    # English messages ("not a git repository") and no replace refs or grafts.
    env.update(LC_ALL="C", GIT_GRAFT_FILE=os.devnull, GIT_NO_REPLACE_OBJECTS="1")
    return env


def _git(cwd: Path, args: Sequence[str], *, stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            input=stdin,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            env=_git_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _GitError(f"git {args[0]} did not finish: {exc}") from exc
    except OSError as exc:
        raise _GitError(f"git {args[0]} could not start: {exc}") from exc
    return proc.returncode, proc.stdout, proc.stderr


def _git_marker_above(directory: Path) -> bool:
    """True when ``directory`` or an ancestor holds a `.git` entry (a repository or a broken one)."""
    for d in (directory.absolute(), *directory.absolute().parents):
        try:
            if (d / ".git").exists():
                return True
        except (OSError, ValueError):
            return True
    return False


def _toplevel(directory: Path) -> tuple[str, str]:
    """("ok", repo root), or ("outside", "") when no repository holds ``directory``.

    A "not a git repository" answer under a `.git` entry (a broken gitfile, say) is a git
    error, never "outside": the gate must not read it as unchecked.
    """
    rc, out, err = _git(directory, ["rev-parse", "--show-toplevel"])
    if rc == 0:
        return "ok", os.fsdecode(out).strip()
    if b"not a git repository" in err.lower() and not _git_marker_above(directory):
        return "outside", ""
    raise _GitError((err or out).decode(errors="replace").strip() or f"git rc={rc}")


def _remote_refs(root: Path) -> list[tuple[str, bool]]:
    """Every remote-tracking ref of ``root``, as (name, is_symref)."""
    rc, out, err = _git(root, ["for-each-ref", "--format=%(refname)%00%(symref)", "refs/remotes/"])
    if rc != 0:
        raise _GitError(err.decode(errors="replace").strip() or f"for-each-ref rc={rc}")
    return _parse_refs(out)


def _parse_refs(out: bytes) -> list[tuple[str, bool]]:
    refs: list[tuple[str, bool]] = []
    for line in os.fsdecode(out).splitlines():
        if not line:
            continue
        name, _, symref = line.partition("\0")
        refs.append((name, bool(symref)))
    return refs


def _remote_name(config: PushedGateConfig, remote_ref: str) -> str:
    if config.remote:
        return config.remote
    if remote_ref.startswith("refs/remotes/"):
        return remote_ref[len("refs/remotes/") :].split("/", 1)[0]
    return "origin"


# Above this many paths a command reads them from a file, so the hint stays short.
_INLINE_PATHS = 8


def _pathspec_args(root: Path, paths: Sequence[str], *, bounded: bool) -> str:
    """The path arguments of one suggested command: inline, or (``bounded``, many paths) a
    NUL-separated list in the git directory, where it cannot make the tree dirty."""
    if bounded and len(paths) > _INLINE_PATHS:
        data = b"".join(os.fsencode(p) + b"\0" for p in paths)
        try:
            rc, out, _ = _git(root, ["rev-parse", "--absolute-git-dir"])
            if rc == 0:
                name = f"bth-pathspec-{hashlib.sha256(data).hexdigest()[:12]}"
                target = Path(os.fsdecode(out).strip()) / name
                tmp = target.with_name(f"{name}.{os.getpid()}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, target)
                return f"--pathspec-from-file={shlex.quote(str(target))} --pathspec-file-nul"
        except (OSError, _GitError):
            pass
    return "-- " + " ".join(shlex.quote(p) for p in paths)


_DEFAULT_BRANCHES = ("main", "master")
_IN_PROGRESS = (
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
)
_FINISH_FIRST = "# finish or abort the "


def _in_progress(root: Path) -> str:
    """The git operation left unfinished in ``root``: "merge", "rebase", ... or ""."""
    rc, out, _ = _git(root, ["rev-parse", "--absolute-git-dir"])
    if rc != 0:
        return ""
    git_dir = Path(os.fsdecode(out).strip())
    return next((op for name, op in _IN_PROGRESS if (git_dir / name).exists()), "")


def _is_default_branch(root: Path, remote: str, branch: str) -> bool:
    """main, master, or what `<remote>/HEAD` points at. A hint never pushes to one of these.
    Without `<remote>/HEAD` (usual after `git remote add`) the default is unknown, so every
    branch counts as it."""
    if branch in _DEFAULT_BRANCHES:
        return True
    rc, out, _ = _git(root, ["symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD"])
    if rc == 0:
        return os.fsdecode(out).strip() == f"refs/remotes/{remote}/{branch}"
    return True


def _has_remote_head(root: Path, remote: str) -> bool:
    rc, _out, _err = _git(root, ["symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD"])
    return rc == 0


def _tracks(root: Path, remote: str, branch: str) -> bool:
    """True when a push of ``branch`` updates a tracking ref: the remote's fetch refspecs cover
    it. A single-branch clone covers one branch only."""
    rc, out, _ = _git(root, ["config", "--get-all", f"remote.{remote}.fetch"])
    specs = os.fsdecode(out).split() if rc == 0 else []
    ref = f"refs/heads/{branch}"
    return any(
        fnmatchcase(ref, spec.lstrip("+").partition(":")[0])
        for spec in specs
        if not spec.startswith("^")
    )


def _unpushed_count(root: Path, remote: str) -> int:
    rc, out, _ = _git(root, ["rev-list", "--count", "HEAD", "--not", f"--remotes={remote}"])
    return int(os.fsdecode(out).strip() or 0) if rc == 0 else 0


def _publish_hint(
    top: str,
    rels: Sequence[str],
    remote: str,
    branch: str,
    *,
    new: Sequence[str] = (),
    dirty_paths: Sequence[str] = (),
    push: bool = True,
    bounded: bool = False,
    unshallow: bool = False,
) -> str:
    """One repository's publish sequence. The commands are joined with `&&` on one line, so a
    failed commit pushes nothing. Only the named files are committed: other changes are listed,
    never committed. A default branch, a detached HEAD or a branch that cannot fast-forward goes
    to a new `bth-run-<sha>` branch, never forced. Explanations are `#` lines of their own."""
    root = Path(top)
    repo = shlex.quote(top)
    git_c = f"git -C {repo}"
    name = shlex.quote(remote)
    notes: list[str] = []
    commands: list[str] = []
    others = [p for p in dirty_paths if p not in rels]
    if others:
        more = len(others) - _INLINE_PATHS
        listed = ", ".join(others[:_INLINE_PATHS]) + (f" (+{more} more)" if more > 0 else "")
        notes.append(f"# uncommitted changes, commit what this run needs yourself: {listed}")
    args = ""
    if rels:
        args = _pathspec_args(root, rels, bounded=bounded)
        commands.append(f"{git_c} --literal-pathspecs add {args}")
        commands.append(f"{git_c} --literal-pathspecs commit -m 'bth: commit run code' {args}")
    if new:
        warn = "check them for secrets"
        source = re.match(r"--pathspec-from-file=(.+) --pathspec-file-nul", args)
        if source:  # too many to print: show the command that lists what gets committed
            notes.append(f"# {len(new)} new files, {warn}; list them: tr '\\0' '\\n' < {source[1]}")
        else:
            notes.append(f"# new files, {warn}: {', '.join(sorted(new))}")
    side = False
    if push or rels:
        ahead = _unpushed_count(root, remote)
        if ahead:
            earlier = "earlier " if rels else ""
            notes.append(f"# the push publishes {ahead} {earlier}unpushed commit(s) to {name}")
        head = ""
        if branch:
            rc, out, _ = _git(root, ["rev-parse", "HEAD"])
            head = os.fsdecode(out).strip() if rc == 0 else ""
        side = (
            not branch
            or _is_default_branch(root, remote, branch)
            or bool(head and _cannot_fast_forward(root, remote, branch, head))
        )
        if side:
            sha = f"$({git_c} rev-parse --short HEAD)"
            target = f"bth-run-{sha}"
            if branch and branch not in _DEFAULT_BRANCHES and not _has_remote_head(root, remote):
                notes.append(
                    f"# {name}'s default branch is unknown here, so {shlex.quote(branch)} is not "
                    f"pushed by name (git remote set-head {name} -a records it)"
                )
            notes.append(f"# push to a new branch bth-run-{sha}, nothing is forced")
            commands.append(f"{git_c} push {name} HEAD:refs/heads/{target}")
            tracked = _tracks(root, remote, "bth-run-0000000")
        else:
            target = shlex.quote(branch)
            # Both sides named in full: push.default = upstream must not send it elsewhere.
            refspec = shlex.quote(f"refs/heads/{branch}:refs/heads/{branch}")
            commands.append(f"{git_c} push -u {name} {refspec}")
            tracked = _tracks(root, remote, branch)
        if not tracked:
            commands.append(
                f"{git_c} fetch {name} +refs/heads/{target}:refs/remotes/{name}/{target}"
            )
    if unshallow:
        notes.append("# shallow clone: HEAD may be pushed but not fetched")
        commands.append(f"{git_c} fetch --unshallow")
    lines = list(notes)
    if commands:
        lines.append(" && ".join(commands))
    if (push or rels) and not side:
        lines.append(f"# if the push is rejected: {git_c} fetch {name}, then rerun")
    return "\n".join(lines)


def _publish_remote(
    root: Path, branch: str, config: PushedGateConfig, shared: Sequence[str]
) -> str:
    """The remote a publish hint names: config.remote, else the branch's upstream when it is a
    remote (a local upstream is "."), else origin, else the first remote."""
    if config.remote:
        return config.remote
    rc, out, _ = _git(root, ["remote"])
    names = os.fsdecode(out).split() if rc == 0 else []
    if branch:
        rc, out, _ = _git(root, ["config", "--get", f"branch.{branch}.remote"])
        upstream = os.fsdecode(out).strip() if rc == 0 else ""
        if upstream in names:
            return upstream
    if "origin" in names:
        return "origin"
    return names[0] if names else _remote_name(config, shared[0] if shared else "")


def _cannot_fast_forward(root: Path, remote: str, branch: str, head: str) -> bool:
    """True when the branch's remote-tracking tip exists and HEAD does not contain it."""
    ref = f"refs/remotes/{remote}/{branch}"
    rc, tip, _ = _git(root, ["rev-parse", "--verify", "-q", ref])
    if rc != 0:
        return False
    tip_sha = os.fsdecode(tip).strip()
    rc, _out, _err = _git(root, ["merge-base", "--is-ancestor", tip_sha, head])
    return rc != 0


_NO_REMOTE_HINT = (
    "no remote-tracking ref confirms this code is pushed; add a remote and push the branch that "
    "holds it, or pass --bth-allow-unpushed-reason '<why>' to run once with a recorded reason"
)


def _gitlink_walk(root: Path, head: str) -> list[Problem]:
    """Each superproject HEAD gitlink must equal the child's HEAD, up to the top (FR-12)."""
    problems: list[Problem] = []
    child, child_head = root, head
    for _ in range(64):
        rc, out, _err = _git(child, ["rev-parse", "--show-superproject-working-tree"])
        if rc != 0:
            raise _GitError("rev-parse --show-superproject-working-tree failed")
        sup = os.fsdecode(out).strip()
        if not sup:
            break
        sup_path = Path(sup)
        rel = os.path.relpath(child, sup_path).replace(os.sep, "/")
        rc, lout, lerr = _git(sup_path, ["ls-tree", "-z", "HEAD", "--", rel])
        if rc != 0:
            raise _GitError(lerr.decode(errors="replace").strip() or f"ls-tree rc={rc}")
        gitlink = ""
        for entry in os.fsdecode(lout).split("\0"):
            if not entry:
                continue
            meta, _, path = entry.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[0] == "160000" and path == rel:
                gitlink = parts[2]
        if gitlink != child_head:
            problems.append(
                Problem(
                    kind="gitlink_mismatch",
                    path=rel,
                    repo=str(child),
                    detail=f"superproject {sup} records {gitlink or 'no gitlink'}, "
                    f"submodule HEAD is {child_head}",
                    hint=(
                        f"commit and push {rel} (in {child}), then commit the updated gitlink "
                        f"in {sup} and push it"
                    ),
                )
            )
            break
        rc, sup_head_out, _ = _git(sup_path, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
        if rc != 0:
            problems.append(
                Problem(
                    kind="gitlink_mismatch",
                    path=rel,
                    repo=str(child),
                    detail=f"superproject {sup} has no HEAD commit",
                    hint=f"commit and push {sup} so its gitlink can be checked",
                )
            )
            break
        child, child_head = sup_path, os.fsdecode(sup_head_out).strip()
    return problems


@dataclass
class _GroupOutcome:
    top: str
    head: str = ""
    branch: str = ""
    remote_ref: str = ""
    no_remote: bool = False
    step7_ran: bool = False
    problems: list[Problem] = field(default_factory=list)


def _hash_paths(root: Path, paths: Sequence[str]) -> list[str]:
    """Blob digests of working-tree files, one `git hash-object` per chunk of paths."""
    digests: list[str] = []
    for start in range(0, len(paths), 200):
        chunk = list(paths[start : start + 200])
        rc, hout, herr = _git(root, ["hash-object", "--", *chunk])
        got = os.fsdecode(hout).split()
        if rc != 0 or len(got) != len(chunk):
            raise _GitError(herr.decode(errors="replace").strip() or "hash-object failed")
        digests.extend(got)
    return digests


_PUBLISH_KINDS = frozenset({"untracked", "modified", "head_not_pushed", "dirty_tree"})


def _is_shallow(root: Path) -> bool:
    rc, out, _ = _git(root, ["rev-parse", "--is-shallow-repository"])
    return rc == 0 and os.fsdecode(out).strip() == "true"


def _check_group(
    top: str,
    files: Sequence[Path],
    *,
    config: PushedGateConfig,
    on_host: bool,
    step7: bool,
    bounded: bool,
) -> _GroupOutcome:
    """Steps 3 to 7 for one repository (FR-2, FR-12, FR-13). ``step7`` is set for the cwd's
    repository of a run with no entry file. Every problem that needs a publish sequence shares
    one block (recheck 4), so following the hints in order ends in a passed check."""
    root = Path(top)
    out = _GroupOutcome(top=top)
    problems = out.problems
    # An unborn branch has no HEAD ref; a HEAD whose object is missing is a git error later.
    rc, head_out, _ = _git(root, ["rev-parse", "--verify", "-q", "HEAD"])
    head = os.fsdecode(head_out).strip() if rc == 0 else ""
    rc, br_out, _ = _git(root, ["symbolic-ref", "-q", "--short", "HEAD"])
    branch = os.fsdecode(br_out).strip() if rc == 0 else ""
    # "Pushed" means any remote's tracking ref; config.remote only narrows step 5 (C1).
    shared = [name for name, sym in _remote_refs(root) if not sym]
    no_remote = (not head) or (not shared)
    out.head, out.branch, out.no_remote = head, branch, no_remote
    to_add: list[str] = []
    ignored: set[str] = set()

    if no_remote:
        if on_host:
            problems.append(
                Problem(
                    kind="unverifiable",
                    repo=top,
                    detail="no_remote",
                    hint="this host cannot confirm the push (no commit or no remote-tracking "
                    "ref here); submit the run with bth submit so its attestation carries the check",
                )
            )
        elif config.no_remote == "refuse":
            problems.append(
                Problem(
                    kind="no_remote",
                    repo=top,
                    detail="no remote-tracking ref",
                    hint=_NO_REMOTE_HINT,
                )
            )
    else:
        to_add, ignored = _check_files(root, top, files, head, problems)
        out.remote_ref, step5 = _check_head_pushed(root, top, head, branch, config)
        problems.extend(step5)

    if head:  # Step 6: a submodule's HEAD must match each superproject's gitlink.
        problems.extend(_gitlink_walk(root, head))

    # Step 7: a run with no entry file must have no tracked changes.
    dirty_paths: list[str] = []
    if step7 and not no_remote:
        out.step7_ran = True
        # --no-optional-locks: a read-only status that never refreshes the index.
        rc, sout, serr = _git(
            root,
            [
                "--no-optional-locks",
                "status",
                "--porcelain",
                "-z",
                "--no-renames",
                "--untracked-files=no",
            ],
        )
        if rc != 0:
            raise _GitError(serr.decode(errors="replace").strip() or f"status rc={rc}")
        # "XY path" records; --no-renames lists a rename as its two paths.
        changed = [rec for rec in os.fsdecode(sout).split("\0") if rec]
        if changed:
            dirty_paths = [rec[3:] for rec in changed]
            problems.append(Problem(kind="dirty_tree", repo=top, detail="\n".join(changed)))

    needs_block = [
        i
        for i, p in enumerate(problems)
        if p.kind in _PUBLISH_KINDS and not p.hint and p.detail not in ignored
    ]
    operation = _in_progress(root) if problems else ""
    if operation:
        # Committing or pushing now would publish a half-finished state.
        finish = f"{_FINISH_FIRST}{operation} in {shlex.quote(top)}, then rerun"
        problems[0] = replace(problems[0], hint=finish)
    elif needs_block:
        rc, rout, _ = _git(root, ["remote"])
        names = os.fsdecode(rout).split() if rc == 0 else []
        if config.remote and config.remote not in names:
            block = (
                f"# [run.pushed] remote = '{config.remote}' is not a git remote of "
                f"{shlex.quote(top)} (remotes: {', '.join(names) or 'none'}); fix .bth.toml"
            )
        else:
            not_pushed = any(p.kind == "head_not_pushed" for p in problems)
            publish = _publish_remote(root, branch, config, shared)
            block = _publish_hint(
                top,
                to_add,
                publish,
                branch,
                new=[p.detail for p in problems if p.kind == "untracked" and p.detail in to_add],
                dirty_paths=dirty_paths,
                push=not_pushed,
                unshallow=not_pushed and _is_shallow(root),
                bounded=bounded,
            )
        # One block per repository: the first problem carries it, the rest name no commands.
        problems[needs_block[0]] = replace(problems[needs_block[0]], hint=block)
    return out


def _check_files(
    root: Path,
    top: str,
    files: Sequence[Path],
    head: str,
    problems: list[Problem],
) -> tuple[list[str], set[str]]:
    """Step 4: each file's bytes must equal HEAD's blob for that path. Returns the repository
    paths to stage (the group's publish block carries the commands for them) and the git-ignored
    ones, which share one hint and are never staged."""
    if not files:
        return [], set()
    rels = [os.path.relpath(f, root).replace(os.sep, "/") for f in files]
    rc, lout, lerr = _git(root, ["ls-tree", "-z", head, "--", *rels])
    if rc != 0:
        raise _GitError(lerr.decode(errors="replace").strip() or f"ls-tree rc={rc}")
    tracked: dict[str, str] = {}
    for entry in os.fsdecode(lout).split("\0"):
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if len(parts) == 3:
            tracked[path] = parts[2]
    digests = _hash_paths(root, [str(f) for f in files])
    to_add: list[str] = []
    ignored: list[str] = []
    first_ignored = -1
    for f, rel, digest in zip(files, rels, digests, strict=True):
        if rel not in tracked:
            if _git(root, ["check-ignore", "-q", "--", rel])[0] == 0:
                if first_ignored < 0:
                    first_ignored = len(problems)
                ignored.append(rel)
            else:
                to_add.append(rel)
            problems.append(Problem(kind="untracked", path=str(f), repo=top, detail=rel))
        elif tracked[rel] != digest:
            to_add.append(rel)
            problems.append(Problem(kind="modified", path=str(f), repo=top, detail=rel))
    if ignored:
        override = (
            "Run once with --bth-allow-unpushed-reason '<why>', set [run.pushed] policy = warn "
            "for this project, or git add -f "
        )
        if len(ignored) == 1:
            hint = f"{ignored[0]} is git-ignored (generated?). {override}it if it is source."
        else:
            more = len(ignored) - _INLINE_PATHS
            names = ", ".join(ignored[:_INLINE_PATHS]) + (f" (+{more} more)" if more > 0 else "")
            hint = (
                f"{len(ignored)} git-ignored files (generated?): {names}. "
                f"{override}them if they are source."
            )
        problems[first_ignored] = replace(problems[first_ignored], hint=hint)
    return to_add, set(ignored)


def _check_head_pushed(
    root: Path,
    top: str,
    head: str,
    branch: str,
    config: PushedGateConfig,
) -> tuple[str, list[Problem]]:
    """Step 5: HEAD must be contained in a pushed remote-tracking ref (of ``config.remote`` when
    it is set). Returns the first containing ref ("" if none) and the problems."""
    pattern = "refs/remotes/" + (f"{config.remote}/" if config.remote else "")
    rc, cout, cerr = _git(
        root, ["for-each-ref", "--contains", head, "--format=%(refname)%00%(symref)", pattern]
    )
    if rc != 0:
        raise _GitError(cerr.decode(errors="replace").strip() or f"for-each-ref rc={rc}")
    containing = [name for name, sym in _parse_refs(cout) if not sym]
    if containing:
        return containing[0], []
    return "", [Problem(kind="head_not_pushed", repo=top, detail=branch or f"detached at {head}")]


def _outside_problem(path: Path, on_host: bool) -> Problem:
    synced = any((d / ".myxcel_provenance.json").is_file() for d in path.parents)
    if synced and not on_host:
        return Problem(
            kind="outside_repo",
            path=str(path),
            hint="this is a synced copy without git: run it with bth submit from the source "
            "repository, or use the one-off reason",
        )
    if on_host:
        return Problem(
            kind="unverifiable",
            path=str(path),
            detail="outside_repo",
            hint="this host has no git repository for the script; submit it with bth submit "
            "so its attestation carries the check",
        )
    return Problem(
        kind="outside_repo",
        path=str(path),
        hint="move the script into a git repository, commit it and push it",
    )


def _closure_roots(entry: Entry, cwd: Path, base: Path, repo_top: str | None) -> list[Path]:
    roots: list[Path] = []
    if entry.via_module:
        roots.append(cwd)
    roots.append(entry.path.parent)
    try:
        discovered, _names = _discover_python_source_roots(base)
    except OSError:
        discovered = []
    roots.extend(discovered)
    roots.extend([base, base / "src", base / "scripts"])
    if repo_top:
        top = Path(repo_top)
        roots.extend([top, top / "src", top / "scripts"])
    seen: set[Path] = set()
    out: list[Path] = []
    for r in roots:
        try:
            key = r.resolve()
        except OSError:
            continue
        if key in seen or not key.is_dir():
            continue
        seen.add(key)
        out.append(key)
    return out


def check(
    entries: Sequence[Entry],
    *,
    cwd: Path,
    config: PushedGateConfig,
    level: str,
    on_host: bool,
    sidecar: Path | None = None,
) -> CheckResult:
    """Run the pushed check for one invocation (FR-2, FR-4, FR-13).

    ``sidecar`` is the effective sidecar of the run; it is checked even when there are no
    entries. Callers must not call this for ``level = "none"`` (it returns "passed" without a
    check). The caller applies an exemption and prints the no_remote notice; this function does
    neither. ``policy = "off"`` makes no git call. ``on_host`` is true on a compute or remote
    host, where ``no_remote`` and outside-repo cases become ``unverifiable`` problems instead.
    """
    if level == "none":
        return CheckResult(status="passed")
    if config.policy == "off":
        return CheckResult(status="off")
    cwd = Path(cwd)
    problems: list[Problem] = []
    own: set[Path] = set()
    imported: set[Path] = set()
    dynamic: set[str] = set()
    parse_errors: set[str] = set()
    dir_cache: dict[str, tuple[str, str]] = {}

    def toplevel_of(directory: Path) -> tuple[str, str]:
        key = str(directory)
        if key not in dir_cache:
            dir_cache[key] = _toplevel(directory)
        return dir_cache[key]

    # 1. Files: each entry, its module package (C5), its sidecar and its import closure.
    for entry in entries:
        ep = entry.path.resolve()
        own.add(ep)
        if entry.sidecar is not None and _is_file(entry.sidecar):
            own.add(entry.sidecar.resolve())
        inits = _package_inits(entry) if entry.via_module else []
        imported.update(inits)
        if not config.check_imports:
            continue
        repo_top = None
        try:
            status, top = toplevel_of(ep.parent)
            repo_top = top if status == "ok" else None
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(ep), detail=str(exc)))
        base = _base_dir(ep)
        closure = compute_closure(
            [ep, *inits], roots=_closure_roots(entry, cwd, base, repo_top), follow_imports=True
        )
        imported.update(closure.files)
        dynamic.update(closure.dynamic_sites)
        parse_errors.update(closure.parse_errors)
    if sidecar is not None and _is_file(sidecar):
        own.add(sidecar.resolve())

    # 2. Group by repository of each file's own directory.
    groups: dict[str, list[Path]] = {}
    external: list[str] = []
    for f in sorted(own | imported):
        try:
            status, top = toplevel_of(f.parent)
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(f), detail=str(exc)))
            continue
        if status == "outside":
            if f in imported and f not in own:
                external.append(str(f))
            else:
                problems.append(_outside_problem(f, on_host))
            continue
        groups.setdefault(top, []).append(f)

    # 3. No entry file: the only group is the cwd's repository (step 7 applies there).
    cwd_top = ""
    cwd_outside = False
    if not entries:
        try:
            status, cwd_top = toplevel_of(cwd)
        except _GitError as exc:
            problems.append(Problem(kind="git_error", path=str(cwd), detail=str(exc)))
            status = "error"
        if status == "ok":
            groups.setdefault(cwd_top, [])
        elif status == "outside":
            cwd_outside = True
    if cwd_outside and on_host:
        problems.append(
            Problem(
                kind="unverifiable",
                path=str(cwd),
                detail="outside_repo",
                hint="this host has no git repository for the run; submit it with bth submit "
                "so its attestation carries the check",
            )
        )

    if cwd_outside and not on_host and config.no_remote == "refuse":
        problems.append(
            Problem(kind="no_remote", path=str(cwd), detail="outside_repo", hint=_NO_REMOTE_HINT)
        )

    # 4. Per-repository checks.
    outcomes: list[_GroupOutcome] = []
    no_remote_seen = cwd_outside and not on_host
    for top, files in groups.items():
        try:
            outcome = _check_group(
                top,
                files,
                config=config,
                on_host=on_host,
                step7=(not entries and top == cwd_top),
                # Only a run that will be refused prints commands, so only it writes a list file.
                bounded=level == "finding" and config.policy == "refuse",
            )
        except _GitError as exc:
            problems.append(Problem(kind="git_error", repo=top, detail=str(exc)))
            continue
        outcomes.append(outcome)
        problems.extend(outcome.problems)
        if outcome.no_remote and not on_host:
            no_remote_seen = True

    primary = next((o for o in outcomes if o.head), outcomes[0] if outcomes else None)
    limits = _source_limits(entries, own | imported, config)
    if any(o.remote_ref and _remote_is_local(Path(o.top), o.remote_ref) for o in outcomes):
        limits.append("the remote is a local path, not a server")

    # 5. The outcome table (FR-1 level, policy, no_remote).
    if problems:
        status = "refused" if (config.policy == "refuse" and level == "finding") else "warned"
    elif no_remote_seen:
        status = "no_remote"
    else:
        status = "passed"

    return CheckResult(
        status=status,  # type: ignore[arg-type]
        head_sha=primary.head if primary else "",
        branch=primary.branch if primary else "",
        remote_ref=primary.remote_ref if primary else "",
        problems=tuple(problems),
        untracked_unchecked=any(o.step7_ran for o in outcomes),
        external_files=tuple(sorted(external)),
        dynamic_sites=tuple(sorted(dynamic)),
        parse_errors=tuple(sorted(parse_errors)),
        limits=tuple(limits),
    )


_SYS_PATH_EDIT = re.compile(
    r"sys\.path\s*(\.(insert|append|extend)\s*\(|\+=|=(?!=)|\[[^]]*\]\s*=(?!=))"
    r"|site\.addsitedir\s*\("
)


def _is_python(path: Path) -> bool:
    if path.suffix == ".py":
        return True
    try:
        with path.open("rb") as fh:
            first = fh.readline(200)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def _some(names: Sequence[str]) -> str:
    more = len(names) - _SHOWN_PATHS
    return ", ".join(names[:_SHOWN_PATHS]) + (f" (+{more} more)" if more > 0 else "")


def _source_limits(
    entries: Sequence[Entry], files: set[Path], config: PushedGateConfig
) -> list[str]:
    """What the import check cannot see in these files. A pass with a limit is a qualified pass:
    `bth show` prints each one."""
    if not config.check_imports:
        return []
    out: list[str] = []
    if os.environ.get("PYTHONPATH") and any(_is_python(e.path) for e in entries):
        out.append("imports found only through PYTHONPATH are not checked (it is set)")
    other = sorted(e.path.name for e in entries if not _is_python(e.path))
    if other:
        out.append(f"imports not checked, not a Python file: {_some(other)}")
    edits: list[str] = []
    for f in sorted(files):
        if f.suffix != ".py":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        code = (ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        if any(_SYS_PATH_EDIT.search(ln) for ln in code):
            edits.append(f.name)
    if edits:
        out.append(f"imports found only through sys.path are not checked ({_some(edits)} edits it)")
    return out


def _remote_is_local(root: Path, remote_ref: str) -> bool:
    name = remote_ref.removeprefix("refs/remotes/").split("/", 1)[0]
    try:
        rc, out, _ = _git(root, ["remote", "get-url", name])
    except _GitError:
        return False
    url = os.fsdecode(out).strip()
    if rc != 0 or not url:
        return False
    if url.startswith("file:"):
        return True
    return "://" not in url and not re.match(r"[^/]+:", url)


def node_limits(entries: Sequence[Entry], *, cwd: Path, config: PushedGateConfig) -> list[str]:
    """Imported files the submit check covers through git but the node never compares: those
    outside the project directory, which the attestation digest leaves out."""
    if not config.check_imports:
        return []
    outside: set[str] = set()
    for entry in entries:
        ep = entry.path.resolve()
        base = _base_dir(ep)
        inits = _package_inits(entry) if entry.via_module else []
        try:
            status, top = _toplevel(ep.parent)
        except _GitError:
            status, top = "error", ""
        roots = _closure_roots(entry, cwd, base, top if status == "ok" else None)
        for f in compute_closure([ep, *inits], roots=roots, follow_imports=True).files:
            if not f.is_relative_to(base):
                outside.add(os.path.relpath(f, base).replace(os.sep, "/"))
    if not outside:
        return []
    return [f"imports not compared on the node, outside the project: {_some(sorted(outside))}"]


def _base_dir(script: Path) -> Path:
    """The base of a script: nearest `.bth.toml`, else nearest `.git` or `.myxcel_provenance.json`,
    else the script's own directory."""
    here = script.resolve().parent
    chain = (here, *here.parents)
    for d in chain:
        if (d / ".bth.toml").is_file():
            return d
    for d in chain:
        if (d / ".git").exists() or (d / ".myxcel_provenance.json").is_file():
            return d
    return here


# ── Attestation (FR-7; the digest is computed without git) ──────────────────


def _package_inits(entry: Entry) -> list[Path]:
    """The `__init__.py` files a `-m` run executes: one per package directory that encloses the
    module, walked by the dotted name's depth (recheck 2, 6), not up to the first gap."""
    out: list[Path] = []
    d = entry.path.parent
    for _ in range(entry.package_depth):
        init = d / "__init__.py"
        if _is_file(init):
            out.append(init.resolve())
        d = d.parent
    return out


def entry_digest(entry: Entry, *, cwd: Path, config: PushedGateConfig) -> tuple[str, str]:
    """(entry relpath, SHA-256) over the entry, its effective sidecar, its `-m` package inits and
    its closure under the base.

    The digest is SHA-256 over, for each digest file in sorted relpath order,
    ``relpath + "\\0" + sha256(bytes) + "\\n"`` (relpath as bytes, so any filename is covered).
    Relpaths are relative to the base. The closure is included only when ``config.check_imports``
    is true, so both sides must share the config. The closure is seeded with the same inits as
    `check` (recheck 2).
    """
    base, items = _digest_items(entry, cwd=cwd, config=config)
    body = b"".join(
        os.fsencode(rel) + b"\0" + hashlib.sha256(f.read_bytes()).hexdigest().encode() + b"\n"
        for rel, f in items
    )
    digest = hashlib.sha256(body).hexdigest()
    return os.path.relpath(entry.path.resolve(), base).replace(os.sep, "/"), digest


def file_hashes(entry: Entry, *, cwd: Path, config: PushedGateConfig) -> dict[str, str]:
    """relpath -> short hash of each file in ``entry``'s digest, so a node can name the file
    that differs."""
    _base, items = _digest_items(entry, cwd=cwd, config=config)
    return {rel: hashlib.sha256(f.read_bytes()).hexdigest()[:12] for rel, f in items}


def _digest_items(
    entry: Entry, *, cwd: Path, config: PushedGateConfig
) -> tuple[Path, list[tuple[str, Path]]]:
    ep = entry.path.resolve()
    base = _base_dir(ep)
    files: dict[Path, None] = {ep: None}
    if entry.sidecar is not None and _is_file(entry.sidecar):
        files[entry.sidecar.resolve()] = None
    inits = _package_inits(entry) if entry.via_module else []
    for init in inits:
        if init.is_relative_to(base):
            files[init] = None
    if config.check_imports:
        closure = compute_closure([ep, *inits], roots=_closure_roots(entry, cwd, base, None))
        for f in closure.files:
            if f.is_relative_to(base):
                files[f] = None
    return base, sorted((os.path.relpath(f, base).replace(os.sep, "/"), f) for f in files)


@dataclass(frozen=True)
class Attested:
    digest: str
    level: str
    status: str
    reason: str
    head_sha: str
    limits: tuple[str, ...] = ()

    @property
    def overridden(self) -> bool:
        """The user's one-off reason covers this entry, so its bytes are not compared."""
        return self.status == "exempt" and self.reason.startswith("cli:")


_ATT_LEVELS = frozenset({"finding", "advisory"})
_ATT_STATUSES = frozenset({"passed", "warned", "exempt", "no_remote", "off"})
_STATUS_WEAKNESS = ("warned", "no_remote", "off", "exempt", "passed")


# Past this the per-file hashes are left out: they only serve to name a mismatch, and an
# environment variable has a size limit.
_MAX_ENCODED_WITH_FILES = 60_000


def encode_attestation(
    entries: Mapping[str, Attested], files: Mapping[str, str] | None = None
) -> str:
    """``v1:`` + base64url (no padding) of zlib-compressed JSON (FR-7 transport)."""
    payload = {
        "v": 1,
        "entries": {
            rel: {
                "digest": a.digest,
                "level": a.level,
                "status": a.status,
                "reason": a.reason,
                "head_sha": a.head_sha,
                **({"limits": list(a.limits)} if a.limits else {}),
            }
            for rel, a in sorted(entries.items())
        },
    }
    if files:
        payload["files"] = dict(files)
        if len(_pack(payload)) <= _MAX_ENCODED_WITH_FILES:
            return _pack(payload)
        del payload["files"]
    return _pack(payload)


def _pack(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii").rstrip("=")
    return "v1:" + body


_MAX_ATTESTATION_BYTES = 1 << 20


def _unpack(value: str) -> dict | None:
    if not isinstance(value, str) or not value.startswith("v1:"):
        return None
    body = value[3:]
    try:
        packed = base64.urlsafe_b64decode((body + "=" * (-len(body) % 4)).encode("ascii"))
        inflater = zlib.decompressobj()
        raw = inflater.decompress(packed, _MAX_ATTESTATION_BYTES)
        if inflater.unconsumed_tail or not inflater.eof:
            return None
        data = json.loads(raw)
    except (ValueError, zlib.error, TypeError, RecursionError):
        return None
    if not isinstance(data, dict) or type(data.get("v")) is not int or data.get("v") != 1:
        return None
    return data


def decode_attestation(value: str) -> dict[str, Attested] | None:
    """The attested entries, or None when the value is malformed, not version 1, or inflates
    past ``_MAX_ATTESTATION_BYTES``."""
    data = _unpack(value)
    if data is None:
        return None
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, dict):
        return None
    out: dict[str, Attested] = {}
    for rel, item in raw_entries.items():
        if not isinstance(rel, str) or not isinstance(item, dict):
            return None
        fields = [item.get(k) for k in ("digest", "level", "status", "reason", "head_sha")]
        if not all(isinstance(x, str) for x in fields):
            return None
        digest, level, status, reason, head_sha = fields
        if level not in _ATT_LEVELS or status not in _ATT_STATUSES:
            return None
        limits = item.get("limits", [])
        if not isinstance(limits, list) or not all(isinstance(x, str) for x in limits):
            return None
        out[rel] = Attested(
            digest=digest,
            level=level,
            status=status,
            reason=reason,
            head_sha=head_sha,
            limits=tuple(limits),
        )
    return out


def attestation_mismatch(
    value: str, entries: Sequence[Entry], *, cwd: Path, config: PushedGateConfig
) -> list[str]:
    """Lines naming the files that differ between this host and the submitted code."""
    data = _unpack(value)
    if data is None:
        return []
    sent = data.get("files")
    if not isinstance(sent, dict):
        return []
    differs: list[str] = []
    extra: list[str] = []
    here: set[str] = set()
    bases: list[Path] = []
    for entry in entries:
        try:
            base, items = _digest_items(entry, cwd=cwd, config=config)
            if os.path.relpath(entry.path.resolve(), base).replace(os.sep, "/") not in (
                data.get("entries") or {}
            ):
                continue  # never attested: a wrapper ran it, so there is nothing to compare
            bases.append(base)
            for rel, f in items:
                here.add(rel)
                if rel not in sent:
                    extra.append(str(f))
                elif sent[rel] != hashlib.sha256(f.read_bytes()).hexdigest()[:12]:
                    differs.append(rel)
        except OSError:
            continue
    missing = sorted(
        rel for rel in sent if rel not in here and bases and not (bases[0] / rel).is_file()
    )
    lines: list[str] = []
    if differs:
        lines.append(f"differs from the submitted code: {_some(sorted(set(differs)))}")
    if extra:
        lines.append(
            "here but not submitted (a push never deletes, so an old copy stays; if it is "
            f"one, remove it, then submit again): {_some(sorted(set(extra)))}"
        )
    if missing:
        lines.append(f"submitted but not here: {_some(missing)}")
    return lines


def _status_accepted_for_finding(status: str, config: PushedGateConfig) -> bool:
    if status in ("passed", "exempt"):
        return True
    if status == "no_remote":
        return config.no_remote != "refuse"
    if status in ("warned", "off"):
        return config.policy != "refuse"
    return False


_BYTES_DIFFER = "the code on this host differs from the code that was submitted"


def match_attestation(
    value: str,
    entries: Sequence[Entry],
    *,
    cwd: Path,
    level: str,
    config: PushedGateConfig,
) -> dict[str, Attested] | None:
    """The matching attested entries, or None: every entry must match on digest and level.

    A finding run needs an attested `finding` entry whose status the consumer's own settings
    accept; an advisory run accepts any attested entry. Any mismatch, error or missing entry
    returns None, so an error never turns into a skip.
    """
    if level not in ("finding", "advisory"):
        return None
    decoded = decode_attestation(value)
    if decoded is None or not entries:
        return None
    matched: dict[str, Attested] = {}
    for entry in entries:
        try:
            rel, digest = entry_digest(entry, cwd=cwd, config=config)
        except OSError:
            return None
        att = decoded.get(rel)
        if att is None or (att.digest != digest and not att.overridden):
            return None
        if att.digest != digest:
            att = replace(att, limits=(*att.limits, _BYTES_DIFFER))
        if level == "finding" and (
            att.level != "finding" or not _status_accepted_for_finding(att.status, config)
        ):
            return None
        matched[rel] = att
    return matched


# ── Record and refusal (FR-10, FR-11) ───────────────────────────────────────


def _head_match(head_sha: str, node_sha: str, node_sha_source: str) -> str:
    if head_sha and node_sha:
        if head_sha == node_sha:
            return "verified" if node_sha_source == "git" else "claimed"
        return "differs"
    return "none"


def _problem_dict(p: Problem) -> dict:
    return {"kind": p.kind, "path": p.path, "repo": p.repo, "detail": p.detail, "hint": p.hint}


def gate_record(
    classification: Classification,
    config: PushedGateConfig,
    *,
    result: CheckResult | None = None,
    attested: Mapping[str, Attested] | None = None,
    node_sha: str = "",
    node_sha_source: str = "",
    host_attestation: str = "",
    mismatch: Sequence[str] = (),
) -> dict:
    """The `metadata["pushed_gate"]` fields for one decision (FR-10).

    Pass ``result`` for a local check, ``attested`` for a skip, or neither for an exempt run
    or `policy = off` (the record then says ``exempt`` or ``off``). ``host_attestation`` is
    ``"absent"`` or ``"mismatch"`` for a local check on a compute or remote host.
    """
    if result is not None and attested is not None:
        raise ValueError("gate_record takes a local result or an attestation, not both")
    problems: list[dict] = []
    external: list[str] = []
    dynamic: list[str] = []
    parse: list[str] = []
    untracked_unchecked = False
    limits: list[str] = []
    branch = remote_ref = ""
    exempt_reason = classification.exempt_reason
    if result is not None:
        status = result.status
        head_sha = result.head_sha
        branch = result.branch
        remote_ref = result.remote_ref
        checked_by = "local"
        problems = [_problem_dict(p) for p in result.problems]
        untracked_unchecked = result.untracked_unchecked
        external = list(result.external_files)
        dynamic = list(result.dynamic_sites)
        parse = list(result.parse_errors)
        limits = list(result.limits)
        if dynamic:
            limits.append(f"dynamic import sites are not checked: {_some(dynamic)}")
        if external:
            limits.append(f"files outside git are not checked: {_some(external)}")
        if untracked_unchecked:
            limits.append("no script file: untracked files are not checked")
    elif attested:
        chosen = None
        for want in _STATUS_WEAKNESS:
            for att in attested.values():
                if att.status == want:
                    chosen = att
                    break
            if chosen is not None:
                break
        assert chosen is not None
        status = chosen.status
        head_sha = chosen.head_sha
        checked_by = "attestation"
        if status == "exempt":
            exempt_reason = chosen.reason
        limits = list(dict.fromkeys(x for att in attested.values() for x in att.limits))
    else:
        status = "exempt" if classification.exempt_reason else "off"
        head_sha = ""
        checked_by = "local"
    record = {
        "v": 1,
        "level": classification.level,
        "status": status,
        "triggers": list(classification.triggers),
        "exempt_reason": exempt_reason,
        "policy": config.policy,
        "policy_source": config.policy_source,
        "head_sha": head_sha,
        "node_sha": node_sha,
        "branch": branch,
        "remote_ref": remote_ref,
        "checked_by": checked_by,
        "head_match": _head_match(head_sha, node_sha, node_sha_source),
        "problems": problems,
        "untracked_unchecked": untracked_unchecked,
        "external_files": external,
        "dynamic_sites": dynamic,
        "parse_errors": parse,
        "check_imports": config.check_imports,
        # A matching attestation digest covers the closure when check_imports is on.
        "imports_checked": bool(config.check_imports)
        and status not in ("exempt", "off")
        and not any(x.startswith("imports ") for x in limits),
        "limits": limits,
    }
    if mismatch:
        record["mismatch"] = list(mismatch)
    if host_attestation:
        record["host_attestation"] = host_attestation
    return record


_OVERRIDE_CLI = "One-off: pass --bth-allow-unpushed-reason '<why>' (recorded)."
_OVERRIDE_MCP = "One-off: pass allow_unpushed_reason='<why>' (recorded)."
_SHOWN_PATHS = 3


def _paths_of(problems: Sequence[dict]) -> list[str]:
    out: list[str] = []
    for p in problems:
        path = str(p.get("path") or "")
        if path and path not in out:
            out.append(path)
    return out


_HOST_HINTS = {
    "absent": "no attestation reached this host: submit with bth submit, and add --bth-attest "
    "<script.py> for a script run by a wrapper",
    "mismatch": "the attestation does not cover this code: it changed after submit (submit "
    "again), or a wrapper ran it (add --bth-attest <script.py> to bth submit)",
    "no_entry": "this run has no script file, so no attestation can cover it: use the one-off "
    "reason below on the bth run inside the job",
}


def _git_detail(problems: Sequence[dict]) -> str:
    """The first git failure as one short line, "" when there is none."""
    for p in problems:
        if p.get("kind") == "git_error":
            return " ".join(str(p.get("detail", "")).split())[:200]
    return ""


def _shown(paths: Sequence[str]) -> str:
    more = len(paths) - _SHOWN_PATHS
    return ", ".join(paths[:_SHOWN_PATHS]) + (f" (+{more} more)" if more > 0 else "")


def refusal_payload(record: dict, surface: str = "cli") -> dict:
    """The refusal a caller prints or returns. The stored record keeps every problem; this keeps
    the text short: the first few paths and a count, each fix command once, one override line.
    Every line of ``resolution_hint`` is a `git` command or a `#` comment, so it can be pasted.
    ``surface`` is ``"mcp"`` when the caller takes parameters, not flags."""
    problems = list(record.get("problems") or [])
    kinds = sorted({str(p.get("kind", "")) for p in problems})
    paths = _paths_of(problems)
    commands: list[str] = []
    host = _HOST_HINTS.get(str(record.get("host_attestation", "")))
    if host:
        commands.append(host)
    for p in problems:
        if host and p.get("kind") == "unverifiable":
            continue  # its own advice ("submit it") is what the host line already corrects
        for line in str(p.get("hint", "")).splitlines():
            if line and line not in commands:
                commands.append(line)
    commands.extend(record.get("mismatch") or [])
    if any(k != "attestation_conflict" for k in kinds):
        if record.get("level") == "finding":
            triggers = ", ".join(record.get("triggers") or []) or "finding"
            commands.append(
                f"this run is a finding ({triggers}), so its code must be pushed "
                "([run.pushed] policy = warn or off)"
            )
        commands.append(_OVERRIDE_CLI)
    unfinished = [c for c in commands if c.startswith(_FINISH_FIRST)]
    if unfinished:
        commands = unfinished
    lines = commands
    if kinds != ["attestation_conflict"]:  # that one is advice only, with no command
        lines = [c if c.startswith(("git ", "#")) else f"# {c}" for c in commands]
    if surface == "mcp":
        lines = [
            ln.replace("--bth-allow-unpushed-reason '<why>'", "allow_unpushed_reason='<why>'")
            for ln in lines
        ]
    named = ", ".join(kinds) or "no problem recorded"
    detail = _git_detail(problems)
    if "unverifiable" in kinds:
        why = _shown(paths) or ", ".join(sorted({str(p.get("detail", "")) for p in problems}))
        summary = f"pushed-gate: refused, cannot verify on this host: {why}"
    elif detail and kinds == ["git_error"]:
        summary = f"pushed-gate: refused, git failed: {detail}"
    elif paths:
        summary = f"pushed-gate: refused, not pushed: {_shown(paths)}"
    else:
        summary = f"pushed-gate: refused: {named}"
    error = f"run refused by the pushed-branch gate: {named}"
    return {
        "error_code": "unpushed_run_code",
        "error": error + (f" ({detail})" if detail else ""),
        "summary": summary,
        "resolution_hint": "\n".join(lines),
        "kinds": kinds,
        "count": len(problems),
        "paths": paths[:_SHOWN_PATHS],
        "pushed_gate": record,
    }


_SHORT_KEYS = ("error_code", "error", "kinds", "count", "paths", "resolution_hint")


def short_refusal(payload: Mapping[str, object]) -> dict:
    """A refusal as `bth run` prints it and MCP returns it: no full record."""
    return {k: payload[k] for k in _SHORT_KEYS if k in payload}


def config_uncommitted(config: PushedGateConfig) -> bool:
    """True when the `.bth.toml` that sets the gate is not committed as it stands (M5): it is
    untracked, modified, or not in a repository at all. An env setting is never 'committed'."""
    if config.project_dir is None or not (config.project_dir / ".bth.toml").is_file():
        return False
    try:
        rc, out, _ = _git(
            config.project_dir, ["status", "--porcelain", "--ignored", "--", ".bth.toml"]
        )
    except _GitError:
        return True
    return rc != 0 or bool(os.fsdecode(out).strip())


def gate_state_line(record: dict) -> str:
    """What `bth show` says about a stored gate record: "" when the run was checked as written."""
    if str(record.get("status")) == "exempt":
        exempt = str(record.get("exempt_reason", ""))
        if exempt.startswith("cli:"):
            differs = _BYTES_DIFFER in (record.get("limits") or [])
            tail = f"; {_BYTES_DIFFER}" if differs else ""
            return f"not checked: one-off reason '{exempt[4:]}' recorded{tail}"
        return "not checked: spike stage"
    status = str(record.get("status"))
    if status == "off":
        return "not checked: policy = off"
    if status == "warned":
        kinds = sorted({str(p.get("kind", "")) for p in record.get("problems") or []})
        return f"not verified as pushed: warned ({', '.join(kinds) or 'at submit'})"
    if status == "no_remote":
        return "not verified as pushed: no remote-tracking ref"
    if record.get("check_imports") is False:
        return "imports not checked: check_imports = false"
    limits = [str(x) for x in record.get("limits") or []]
    return "limits: " + "; ".join(limits) if limits else ""


def unchecked_note(config: PushedGateConfig, record: dict) -> str:
    """The one stderr line for a run the gate did not check, or a weakened setting that is not
    committed (M5, M8). "" when the run was checked as written."""
    exempt = str(record.get("exempt_reason", ""))
    if str(record.get("status")) == "exempt" and exempt.startswith("cli:"):
        differs = _BYTES_DIFFER in (record.get("limits") or [])
        tail = f"; {_BYTES_DIFFER}" if differs else ""
        return f"pushed-gate: this run was not checked; the one-off reason is recorded{tail}"
    if str(record.get("status")) == "exempt":
        return "pushed-gate: spike stage: this run was not checked"
    if config.policy == "off":
        if config.policy_source == "env":
            source = "BTH_PUSHED_POLICY"
        else:
            source = "uncommitted .bth.toml" if config_uncommitted(config) else ".bth.toml"
        return f"pushed-gate: policy = off ({source}): this run was not checked"
    if not config.check_imports and config_uncommitted(config):
        return (
            "pushed-gate: check_imports = false in uncommitted .bth.toml: imports are not checked"
        )
    return ""


def gate_lines(
    config: PushedGateConfig, record: dict, level: str, *, verb: str = "running"
) -> list[tuple[str, str]]:
    """(advisory code, stderr line) pairs for a run that proceeds, the same for `bth run`,
    `bth submit` and the remote launch. The no_remote line is separate (once per process)."""
    out: list[tuple[str, str]] = []
    note = unchecked_note(config, record)
    if note:
        out.append(("pushed_gate_unchecked", note))
    if str(record.get("status")) != "warned":
        return out
    problems = list(record.get("problems") or [])
    kinds = ", ".join(sorted({str(p.get("kind", "")) for p in problems}))
    paths = _paths_of(problems)
    detail = _git_detail(problems)
    anyway = f"{verb} anyway (policy = {config.policy})"
    code = "pushed_gate_warn" if level == "finding" else "pushed_gate_advisory"
    if detail:
        msg = f"pushed-gate: git failed: {detail}; {anyway}"
    elif not problems:  # carried by an attestation: the paths were printed at submit
        msg = f"pushed-gate: not pushed (warned at submit); {anyway}"
    elif "unverifiable" in kinds:
        msg = f"pushed-gate: cannot verify on this host ({_shown(paths) or kinds}); {anyway}"
    elif level == "finding":
        msg = f"pushed-gate: not pushed ({_shown(paths) or kinds}); {anyway}"
    else:
        what = f"{_shown(paths)} not pushed" if paths else "the commit is not pushed"
        msg = f"pushed-gate: {what}; advisory run, not blocked"
    out.append((code, msg))
    return out


# ── Submit and remote launch (#4272, Task 6, FR-6 to FR-8). Pure decisions; callers print. ───

# Least permissive first (spec "Attestation": same digest, two invocations).
_SUBMIT_STATUS_ORDER = ("warned", "off", "no_remote", "exempt", "passed")


@dataclass(frozen=True)
class InvocationGate:
    """The decision for one invocation. ``attested`` is empty when refused or level none."""

    level: str
    record: dict | None
    refused: bool
    attested: dict[str, Attested]
    lines: tuple[str, ...]
    files: dict[str, str] = field(default_factory=dict)


def decide_invocation(
    entries: Sequence[Entry],
    *,
    cwd: Path,
    config: PushedGateConfig,
    sidecar_file: Path | None,
    sidecar: Sidecar | None,
    campaign: str = "",
    deciding_check_for: str = "",
    override_reason: str = "",
    on_host: bool = False,
    attest: bool = True,
    verb: str = "running",
) -> InvocationGate:
    """Classify and check one invocation locally. Each entry must already carry its sidecar.

    ``attest`` is False when the invocation names a sidecar that is not a file: it then gets no
    attestation, and the node checks it alone (spec, submit rules).
    """
    cls = classify(
        sidecars=[sidecar] if sidecar is not None else [],
        entries=[e.path for e in entries],
        config=config,
        campaign=campaign,
        deciding_check_for=deciding_check_for,
        override_reason=override_reason,
    )
    if cls.level == "none":
        return InvocationGate("none", None, False, {}, ())
    # Digests are taken before the check, so an edit made between the check and the digest
    # cannot be attested as checked. An unreadable entry attests nothing and says so once.
    digests: list[tuple[str, str]] = []
    unreadable: str = ""
    hashes: dict[str, str] = {}
    if attest:
        try:
            digests = [entry_digest(e, cwd=cwd, config=config) for e in entries]
            for e in entries:
                hashes.update(file_hashes(e, cwd=cwd, config=config))
        except OSError as exc:
            digests = []
            unreadable = f"could not read {exc.filename or 'an entry'} ({exc.strerror or exc}); nothing attested"
    if cls.exempt_reason or config.policy == "off":
        record = gate_record(cls, config)
    else:
        result = check(
            entries,
            cwd=cwd,
            config=config,
            level=cls.level,
            on_host=on_host,
            sidecar=sidecar_file,
        )
        record = gate_record(cls, config, result=result)
    status = str(record["status"])
    if status == "refused":
        return InvocationGate(cls.level, record, True, {}, ())
    lines = [msg for _code, msg in gate_lines(config, record, cls.level, verb=verb)]
    if status == "no_remote" and config.no_remote == "warn":
        lines.append(_NO_REMOTE_NOTICE)
    if unreadable:
        lines.append(f"pushed-gate: {unreadable}")
    limits = [str(x) for x in record.get("limits") or []]
    if digests and record.get("checked_by") == "local" and not record.get("exempt_reason"):
        limits += node_limits(entries, cwd=cwd, config=config)
    attested: dict[str, Attested] = {}
    for rel, digest in digests:
        attested[rel] = Attested(
            digest=digest,
            level=cls.level,
            status=status,
            reason=str(record["exempt_reason"]),
            head_sha=str(record["head_sha"]),
            limits=tuple(limits),
        )
    return InvocationGate(cls.level, record, False, attested, tuple(lines), hashes)


@dataclass(frozen=True)
class SubmitGate:
    """What `bth submit` does with one command: the attestation to send, a refusal, notes."""

    attestation: str | None
    refusal: dict | None
    lines: tuple[str, ...]


def _sidecar_refusal(path: Path, exc: Exception) -> dict:
    return {
        "error_code": "sidecar_invalid",
        "error": f"sidecar {path} does not parse: {exc}",
        "resolution_hint": "Fix the sidecar TOML syntax, or pass --sidecar with a valid file.",
    }


def _conflict_refusal(rel: str) -> dict:
    return {
        "error_code": "unpushed_run_code",
        "error": "run refused by the pushed-branch gate: attestation_conflict",
        "resolution_hint": (
            f"{rel} is named by two invocations with different sidecars or contents. "
            "Submit the two invocations separately; an override does not clear this."
        ),
    }


def _merge_same_digest(items: Sequence[Attested]) -> Attested:
    level = "finding" if any(a.level == "finding" for a in items) else "advisory"
    for want in _SUBMIT_STATUS_ORDER:
        for a in items:
            if a.status == want:
                return Attested(
                    digest=a.digest,
                    level=level,
                    status=a.status,
                    reason=a.reason,
                    head_sha=a.head_sha,
                    limits=tuple(dict.fromkeys(x for item in items for x in item.limits)),
                )
    return items[0]


def _expand_segments(segments: Sequence[Segment], cwd: Path) -> list[tuple[Segment, Path]]:
    """Each segment with the directory it runs in: a literal `cd` moves the later ones, and the
    string of `bash -c` (or `-lc`) is read as commands of its own."""
    out: list[tuple[Segment, Path]] = []
    here = cwd
    for seg in segments:
        argv = list(seg.argv)
        if not seg.is_bth_run and argv:
            if len(argv) == 2 and argv[0] == "cd" and not set("$`*?") & set(argv[1]):
                moved = here / Path(argv[1]).expanduser()
                if moved.is_dir():
                    here = moved
                    continue
            flag = next((i for i, t in enumerate(argv[1:-1], 1) if re.fullmatch(r"-[a-z]*c", t)), 0)
            if flag and PurePosixPath(argv[0]).name in _SHELLS:
                out.extend(_expand_segments(parse_submit_command([argv[flag + 1]]), here))
                continue
        out.append((seg, here))
    return out


_SHELL_SUFFIXES = (".sh", ".bash", ".slurm")
_SHELLS = frozenset({"bash", "sh", "zsh", "source", "."})


def _shell_scripts(argv: Sequence[str], cwd: Path) -> list[str]:
    """The shell scripts one command segment names: by suffix, or as a shell's script file."""
    found = [t for t in argv if t.endswith(_SHELL_SUFFIXES)]
    if argv and (PurePosixPath(argv[0]).name or argv[0]) in _SHELLS:
        script = next((t for t in argv[1:] if not t.startswith("-")), "")
        if script and script not in found and _is_file(cwd / script):
            found.append(script)
    return found


def submit_gate(
    command: Sequence[str],
    *,
    cwd: Path,
    config_start: Path,
    submit_sidecar: Path | None,
    submit_override: str = "",
    submit_campaign: str = "",
    submit_deciding: str = "",
    attest_paths: Sequence[str] = (),
) -> SubmitGate:
    """Classify and check every invocation in one `bth submit` command (FR-6, submit rules).

    Runs before anything is pushed or sent to the cluster. A refusal, a sidecar that does not
    parse or an attestation conflict stops the submit; ``lines`` are stderr notes in order.
    ``submit_sidecar`` is the submit-level ``--sidecar``; ``submit_override`` covers every entry.
    """
    from bathos.sidecar import parse_sidecar

    placed = _expand_segments(parse_submit_command(list(command)), cwd)
    segments = [seg for seg, _where in placed]
    start = cwd
    all_files: dict[str, str] = {}
    has_run = any(s.is_bth_run for s in segments)
    single = len(segments) == 1 and segments[0].is_bth_run
    token_list = len(command) > 1
    lines: list[str] = []
    if not single and any(s.allow_unpushed_reason for s in segments):
        lines.append(
            "note: pushed-gate: --bth-allow-unpushed-reason inside a command with more than one "
            "segment is ignored; pass it to bth submit, which covers every entry"
        )
    collected: dict[str, list[Attested]] = {}
    refuse_policy = False
    named_entry = bool(attest_paths)

    def run_one(
        ents: list[Entry],
        eff: Path | None,
        *,
        attest: bool,
        campaign: str,
        deciding: str,
        override: str,
    ) -> dict | None:
        """Decide one invocation. Returns a refusal payload, or None; notes go to ``lines``."""
        nonlocal refuse_policy
        parsed = None
        if eff is not None and eff.is_file():
            try:
                parsed = parse_sidecar(eff)
            except Exception as exc:  # noqa: BLE001 - any parse failure blocks the submit
                return _sidecar_refusal(eff, exc)
        config = load_config(ents[0].path if ents else config_start)
        refuse_policy = refuse_policy or config.policy == "refuse"
        gate = decide_invocation(
            ents,
            cwd=cwd,
            config=config,
            sidecar_file=eff if eff is not None and eff.is_file() else None,
            sidecar=parsed,
            campaign=campaign,
            deciding_check_for=deciding,
            override_reason=override,
            attest=attest,
            verb="submitting",
        )
        if gate.refused:
            return refusal_payload(gate.record or {})
        lines.extend(gate.lines)
        if (
            config.policy_source == "env"
            and config.policy in ("warn", "off")
            and gate.level == "finding"
        ):
            lines.append(
                "note: pushed-gate: BTH_PUSHED_POLICY is not forwarded to the node, so the node may refuse this finding run"
            )
        for rel, att in gate.attested.items():
            collected.setdefault(rel, []).append(att)
        all_files.update(gate.files)
        return None

    first_run = True
    for seg, where in placed:
        cwd = where  # run_one reads it: the directory this segment runs in
        if seg.is_bth_run:
            # The submit-level --sidecar is classified even when the inner run says --no-sidecar
            # (review W1): the inner flag only suppresses the adjacent sidecar.
            injectable = token_list and first_run
            first_run = False
            entries = [] if seg.unresolved else entry_files(list(seg.argv), cwd)
            script = entries[0].path if entries else None
            eff: Path | None
            if seg.sidecar:
                eff = Path(seg.sidecar)
                eff = eff if eff.is_absolute() else cwd / eff
            elif submit_sidecar is not None and injectable:
                eff = submit_sidecar
            else:
                eff = adjacent_sidecar(script) if script is not None else None
            sidecar_ok = eff is None or eff.is_file()
            reasons: list[str] = []
            if seg.unresolved:
                reasons.append(f"a script that cannot be read ({seg.unresolved})")
            if not entries:
                reasons.append("no entry file")
            if not sidecar_ok:
                reasons.append(f"a sidecar that is not a file ({eff})")
            if reasons:
                name = " ".join(seg.argv) or "<unreadable>"
                lines.append(
                    f"note: pushed-gate: bth run `{name}` has {', '.join(reasons)}; it gets no "
                    "attestation, so the node checks it alone and refuses a finding run. Name "
                    "the script with --bth-attest, or put an override on the inner bth run."
                )
            named_entry = named_entry or bool(entries)
            payload = run_one(
                [replace(e, sidecar=eff) for e in entries],
                eff,
                attest=sidecar_ok,
                campaign=seg.campaign or submit_campaign,
                deciding=seg.deciding_check_for or submit_deciding,
                override=submit_override or (seg.allow_unpushed_reason if single else ""),
            )
            if payload is not None:
                return SubmitGate(None, payload, tuple(lines))
            continue
        # BLOCKER 2 for a non-bth segment: every entry the scanner names, every existing script
        # token, and -m modules; each is classified with its own adjacent sidecar.
        argv = list(seg.argv)
        for e in _dedupe_entries(
            [*entry_files(argv, cwd), *_rule_three(argv, cwd, skip_adapter=True)]
        ):
            named_entry = True
            eff = submit_sidecar if submit_sidecar is not None and not has_run else None
            if eff is None:
                eff = adjacent_sidecar(e.path)
            payload = run_one(
                [replace(e, sidecar=eff)],
                eff,
                attest=eff is None or eff.is_file(),
                campaign=submit_campaign,
                deciding=submit_deciding,
                override=submit_override,
            )
            if payload is not None:
                return SubmitGate(None, payload, tuple(lines))

    cwd = start
    for raw in attest_paths:
        path = Path(raw)
        path = path if path.is_absolute() else cwd / path
        if not path.is_file():
            lines.append(
                f"note: pushed-gate: --bth-attest {raw} is not a file; nothing is attested for it"
            )
            continue
        eff = adjacent_sidecar(path)
        payload = run_one(
            [Entry(path=path, sidecar=eff)],
            eff,
            attest=eff is None or eff.is_file(),
            campaign=submit_campaign,
            deciding=submit_deciding,
            override=submit_override,
        )
        if payload is not None:
            return SubmitGate(None, payload, tuple(lines))

    if not attest_paths:
        # A shell script is never inspected: say so once per script, and name the way out.
        for seg in segments:
            if seg.is_bth_run:
                continue
            for tok in _shell_scripts(seg.argv, cwd):
                lines.append(
                    f"pushed-gate: {tok} was not inspected; for each finding run inside it "
                    "add --bth-attest <script.py>"
                )

    merged: dict[str, Attested] = {}
    for rel, items in collected.items():
        if len({a.digest for a in items}) > 1:
            if refuse_policy and any(a.level == "finding" for a in items):
                return SubmitGate(None, _conflict_refusal(rel), tuple(lines))
            lines.append(
                f"note: pushed-gate: {rel} is named by two invocations with different contents; "
                "neither is attested, so the node checks it alone"
            )
            continue
        merged[rel] = _merge_same_digest(items)
    attestation = encode_attestation(merged, all_files) if merged else None
    return SubmitGate(attestation, None, tuple(dict.fromkeys(lines)))
