"""Enforcement of the optional ``[requires]`` and ``[budget]`` sidecar tables (spec 261016 B2).

``check_requires`` is the single decision point. ``gate_check`` (``bathos.prereg``) and the
``bth submit`` / ``bth preflight`` commands all call it, so a verdict cannot differ by entry point.

Outcomes:
  * ``pass``  -- nothing to enforce, every requirement met, or a ``[requires.waiver]`` is present.
  * ``warn``  -- a requirement is unmet but not enforced yet (exploration/calibration stage, or the
    ``[gate] requires_enforce_after`` cutoff is unset or in the future), or the JAX heuristic fired.
  * ``block`` -- a requirement is unmet at a validation, ablation or production stage once enforcement is
    active. A sidecar with no stage resolves to exploration and only warns.

Every unexpected failure inside the checks is reported as unmet, never as a pass (fail closed).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from bathos.config import _git_root, find_project_config
from bathos.prereg import GateErrorCode
from bathos.telemetry import event

if TYPE_CHECKING:
    from bathos.sidecar import BudgetBlock, RequiresBlock, Sidecar

logger = logging.getLogger(__name__)

_ENFORCED_STAGES = ("validation", "ablation", "production")
_JAX_IMPORT = re.compile(r"^\s*(import jax|from jax\b)", re.MULTILINE)
_HEX = re.compile(r"[0-9a-fA-F]{7,}")
_GENERIC_HINT = 'Produce the artifact named in [requires] at the current commit, or add [requires.waiver] reason = "..."'
_BUDGET_HINT = "Re-measure with the probe and update [budget] per_unit_s / est_wall_s to at least the measured value"
_JAX_HINT = (
    "Profile one unit with `xtrax profile` and cite it, or add a [requires] table to the sidecar"
)
_GIT_TIMEOUT_S = 10


@dataclass(frozen=True)
class RequiresOutcome:
    status: Literal["pass", "warn", "block"]
    error_code: GateErrorCode | None  # set when status != "pass" due to an unmet requirement
    errors: list[str]
    hint: str
    waiver_reason: str | None


def _pass(waiver_reason: str | None = None) -> RequiresOutcome:
    return RequiresOutcome("pass", None, [], "", waiver_reason)


def _jax_heuristic(script_path: Path | None) -> RequiresOutcome:
    """A JAX script with no [requires]/[budget] table only ever warns."""
    if script_path is None:
        return _pass()
    try:
        source = script_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _pass()
    if _JAX_IMPORT.search(source):
        return RequiresOutcome(
            "warn",
            None,
            [
                "JAX workload with no [requires] table; profile one unit with `xtrax profile` and cite it"
            ],
            _JAX_HINT,
            None,
        )
    return _pass()


def _walk_key(data: object, dotted: str) -> tuple[bool, object]:
    """Follow a dotted key path through nested dicts. Returns (found, value)."""
    current = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def _project_root(sidecar_path: Path) -> Path:
    """The project root that ``[requires].artifact`` and ``[budget].probe_record`` resolve from.

    Spec 261016 B2, user decision: sidecars sit next to scripts while ``xtrax profile`` records go to
    ``outputs/profiling/``, so these paths are relative to the project root, not the sidecar's directory.
    The root is the same one the ``[gate]`` lookup uses: the outermost ``.bth.toml`` between the
    sidecar's directory and the git root. Without a ``.bth.toml`` on that walk it is the git root; with
    no git root it is the nearest ``.bth.toml``'s directory; failing both, the sidecar's directory.
    """
    start = Path(os.path.abspath(sidecar_path.parent))
    git = _git_root(start)
    if git is not None:
        outermost: Path | None = None
        for directory in [start, *start.parents]:
            if (directory / ".bth.toml").exists():
                outermost = directory
            if directory == git:
                break
        return outermost if outermost is not None else git
    nearest = find_project_config(start)
    return nearest.parent if nearest is not None else start


def _inside(path: Path, root: Path) -> bool:
    """True iff ``path`` (symlinks followed) lies within ``root`` (symlinks followed)."""
    return path.resolve().is_relative_to(root.resolve())


def _hashes_match(value: str, expected: str, *, allow_prefix: bool) -> bool:
    """Equal strings; with ``allow_prefix`` (HEAD only), two hex strings (>= 7 chars) where the longer
    starts with the shorter. A literal ``must_equal`` never prefix-matches."""
    if value == expected:
        return True
    if allow_prefix and _HEX.fullmatch(value) and _HEX.fullmatch(expected):
        short, long_ = sorted((value.lower(), expected.lower()), key=len)
        return long_.startswith(short)
    return False


def _resolve_head(sidecar_dir: Path) -> str:
    """The current commit of the repository holding the sidecar. Raises on any failure."""
    # Drop every GIT_* redirect (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, GIT_COMMON_DIR, ...): an
    # ambient one would make `-C dir` resolve HEAD in another repository and pass a stale sha.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", "-C", str(sidecar_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git exited {proc.returncode}")
    sha = proc.stdout.strip()
    if not sha:
        raise RuntimeError("git printed no commit")
    return sha


def _requires_errors(requires: RequiresBlock, sidecar_path: Path, project_root: Path) -> list[str]:
    """Unmet-requirement messages for a [requires] table. Empty means met."""
    if requires.artifact is None:
        return ["[requires] declares no artifact"]
    glob = requires.artifact
    matches = [p for p in project_root.glob(glob) if p.is_file()]
    if not matches:
        return [f"no file matches artifact glob {glob}"]
    chosen = max(matches, key=lambda p: p.stat().st_mtime)
    if not _inside(chosen, project_root):
        return [f"artifact resolves outside the project root: {chosen.name} -> {chosen.resolve()}"]
    notes: list[str] = []
    if len(matches) > 1:
        notes.append(f"{len(matches)} files match {glob}; used the newest, {chosen.name}")

    if requires.json_key is None:
        return []  # artifact existence is the whole requirement

    try:
        data = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return [*notes, f"cannot read {chosen.name} as JSON: {e}"]
    found, raw_value = _walk_key(data, requires.json_key)
    if not found:
        return [*notes, f"{chosen.name} has no key {requires.json_key}"]
    if not isinstance(raw_value, str):
        return [*notes, f"{requires.json_key} is {type(raw_value).__name__}, expected a string"]
    value = raw_value.strip()

    errors: list[str] = []
    for suffix in requires.reject_suffixes:
        if value.casefold().endswith(suffix.casefold()):
            errors.append(f"{requires.json_key} = {value} ends with {suffix}")
            break

    if requires.must_equal is not None:
        token = requires.must_equal.strip()
        if token == "HEAD":
            try:
                expected = _resolve_head(sidecar_path.parent)
            except Exception as e:  # noqa: BLE001 - any failure to resolve HEAD is unmet
                return [*notes, *errors, f"cannot resolve HEAD: {e}"]
            if not _hashes_match(value, expected, allow_prefix=True):
                errors.append(f"{requires.json_key} = {value}, expected HEAD {expected}")
        elif not _hashes_match(value, token, allow_prefix=False):
            errors.append(f"{requires.json_key} = {value}, expected {token}")

    if errors:
        errors = [*notes, *errors]
    return errors


def _budget_errors(budget: BudgetBlock, project_root: Path) -> list[str]:
    """Unmet-budget messages for a [budget] table. Empty means met."""
    if budget.probe_record is None:
        return []
    probe = project_root / budget.probe_record
    if probe.exists() and not _inside(probe, project_root):
        return [f"probe_record {budget.probe_record} resolves outside the project root"]
    try:
        record = json.loads(probe.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"probe_record {budget.probe_record} not found"]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        return [f"cannot read probe_record {budget.probe_record} as JSON: {e}"]

    if budget.record_per_unit_key is None or budget.per_unit_s is None:
        return []
    found, raw_value = _walk_key(record, budget.record_per_unit_key)
    if not found:
        return [f"probe_record {budget.probe_record} has no key {budget.record_per_unit_key}"]
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return [
            f"probe_record {budget.probe_record} key {budget.record_per_unit_key} is not a number: "
            f"{raw_value!r}"
        ]
    measured = float(raw_value)
    if not math.isfinite(measured) or measured <= 0:
        return [
            f"probe record value at {budget.record_per_unit_key} is {raw_value}, "
            "not a positive finite number"
        ]
    floor = measured * (1 - budget.tolerance)
    if budget.per_unit_s < floor:
        return [
            f"budget per_unit_s {budget.per_unit_s} underestimates the measured {measured} "
            f"by more than tolerance {budget.tolerance}"
        ]
    return []


def _enforcement_active(sidecar_path: Path, today: date) -> bool:
    """True iff [gate] requires_enforce_after is set and today >= it. Raises on a malformed value."""
    from bathos.config import load_requires_enforce_after

    cutoff = load_requires_enforce_after(sidecar_path.parent)
    return cutoff is not None and today >= cutoff


_STAT005_HINT = (
    'Declare [breakdown.aggregates.<column>] or [breakdown] waive = "reason" (rule STAT-005)'
)


def _stat005_errors(sidecar: Sidecar) -> list[str]:
    """Return formatted STAT-005 gate-readiness errors for ``sidecar``."""
    from bathos.validate import validate_breakdown_block

    bd_errors, _ = validate_breakdown_block(sidecar, enforce_stat005=True)
    return [f"[{e.field}] {e.message}" for e in bd_errors]


def check_requires(
    sidecar: Sidecar,
    sidecar_path: Path,
    *,
    script_path: Path | None,
    project_root: Path | None,
    today: date | None = None,
    enforce_stat005: bool = False,
) -> RequiresOutcome:
    """Decide the [requires]/[budget] verdict for one sidecar. See the module docstring.

    ``project_root`` is where ``[requires].artifact`` and ``[budget].probe_record`` resolve. None means
    :func:`_project_root` of the sidecar. The ``[gate] requires_enforce_after`` cutoff is found by the
    outermost-``.bth.toml`` rule in :func:`bathos.config.load_requires_enforce_after`, from the sidecar's
    directory.

    Raises :class:`bathos.config.EnforcementConfigError` when a sidecar has a [requires]/[budget] table
    and the ``[gate]`` cutoff is malformed (the caller maps that to a block).
    """
    root = project_root if project_root is not None else _project_root(sidecar_path)
    requires = sidecar.requires
    budget = sidecar.budget
    stat005_errors = _stat005_errors(sidecar) if enforce_stat005 else []
    if requires is None and budget is None:
        if stat005_errors:
            return RequiresOutcome(
                "block", GateErrorCode.SIDECAR_INVALID, stat005_errors, _STAT005_HINT, None
            )
        return _jax_heuristic(script_path)

    # Validated eagerly: a malformed [gate] cutoff fails closed even when every requirement is met.
    enforce = _enforcement_active(sidecar_path, today or date.today())

    unmet: list[str] = []
    codes: list[GateErrorCode] = []
    hints: list[str] = []
    waiver_reason: str | None = None

    if requires is not None:
        if requires.waiver is not None:
            waiver_reason = requires.waiver.reason
            event("prereg.requires_waived", sidecar=str(sidecar_path), reason=waiver_reason)
        else:
            try:
                errors = _requires_errors(requires, sidecar_path, root)
            except Exception as e:  # noqa: BLE001 - fail closed on anything unexpected
                errors = [f"internal error in requires gate: {type(e).__name__}: {e}"]
            if errors:
                unmet.extend(errors)
                codes.append(GateErrorCode.REQUIRES_UNMET)
                hints.append((requires.hint if requires.hint else None) or _GENERIC_HINT)

    if budget is not None:
        try:
            errors = _budget_errors(budget, root)
        except Exception as e:  # noqa: BLE001 - fail closed on anything unexpected
            unmet.append(f"internal error in requires gate: {type(e).__name__}: {e}")
            codes.append(GateErrorCode.REQUIRES_UNMET)
            hints.append(_BUDGET_HINT)
        else:
            if errors:
                unmet.extend(errors)
                codes.append(GateErrorCode.BUDGET_UNMET)
                hints.append(_BUDGET_HINT)

    if stat005_errors:
        unmet.extend(stat005_errors)
        hints.append(_STAT005_HINT)
        error_code = (
            GateErrorCode.REQUIRES_UNMET
            if GateErrorCode.REQUIRES_UNMET in codes
            else (
                GateErrorCode.BUDGET_UNMET
                if GateErrorCode.BUDGET_UNMET in codes
                else GateErrorCode.SIDECAR_INVALID
            )
        )
        return RequiresOutcome("block", error_code, unmet, " ; ".join(hints), waiver_reason)

    if not unmet:
        return _pass(waiver_reason)

    error_code = (
        GateErrorCode.REQUIRES_UNMET
        if GateErrorCode.REQUIRES_UNMET in codes
        else GateErrorCode.BUDGET_UNMET
    )
    stage = sidecar.gate_stage
    status: Literal["warn", "block"] = (
        "block" if (stage in _ENFORCED_STAGES and enforce) else "warn"
    )
    return RequiresOutcome(status, error_code, unmet, " ; ".join(hints), waiver_reason)


def discover_sidecar(script_path: Path) -> Path | None:
    """The sidecar adjacent to a script (``<stem>.bth.toml``), or None."""
    from bathos.sidecar import is_parity_or_discrepancy_toml

    candidate = script_path.parent / f"{script_path.stem}.bth.toml"
    if not candidate.exists() or is_parity_or_discrepancy_toml(candidate):
        return None
    return candidate


def preflight(
    script_path: Path | None,
    sidecar_path: Path | None,
    *,
    today: date | None = None,
) -> RequiresOutcome:
    """Parse a sidecar (when there is one) and run :func:`check_requires`.

    With no sidecar, or one that declares neither table, only the JAX heuristic applies (plus
    gate-readiness STAT-005 check when an ``[experiment]`` block is present). A sidecar that
    declares a table and fails to parse raises ``SidecarError``; callers treat that as a block.
    """
    import tomllib

    from bathos.sidecar import parse_sidecar

    if script_path is not None:
        from bathos.sidecar import is_in_enforced_dir

        # Same rule as gate_check: a script outside an enforced directory is not gated (pass).
        if not is_in_enforced_dir(script_path):
            return _pass()
    if sidecar_path is None:
        return _jax_heuristic(script_path)
    # A sidecar that declares neither table (e.g. a [cluster]-only sidecar used for submit config)
    # has nothing to enforce, so it is not parsed as an experiment sidecar here — except
    # experiment sidecars still undergo gate-readiness STAT-005 enforcement.
    raw = tomllib.loads(sidecar_path.read_text(encoding="utf-8"))
    if "requires" not in raw and "budget" not in raw:
        if "experiment" in raw:
            sidecar = parse_sidecar(sidecar_path)
            stat005_errors = _stat005_errors(sidecar)
            if stat005_errors:
                return RequiresOutcome(
                    "block",
                    GateErrorCode.SIDECAR_INVALID,
                    stat005_errors,
                    _STAT005_HINT,
                    None,
                )
        return _jax_heuristic(script_path)
    sidecar = parse_sidecar(sidecar_path)
    return check_requires(
        sidecar,
        sidecar_path,
        script_path=script_path,
        project_root=_project_root(sidecar_path),
        today=today,
        enforce_stat005=True,
    )


_MAINT_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_MAINT_CONTROL_TOKENS = frozenset({";", "&&", "||", "|", "&", ";;", "|&"})
_MAINT_FORBIDDEN_EXECUTABLES = frozenset(
    {
        "python",
        "python3",
        "bash",
        "sh",
        "zsh",
        "dash",
        "fish",
        "srun",
        "sbatch",
        "myxcel",
        "eval",
        "exec",
        "xargs",
        "source",
        ".",
    }
)
_MAINT_DIAGNOSTICS = frozenset({"nvidia-smi", "lscpu", "module", "which", "hostname"})
_MAINT_PIP_SUBCMDS = frozenset({"install", "uninstall", "list", "show"})
_MAINT_UV_PIP_SUBCMDS = frozenset({"install", "sync", "uninstall", "list", "show"})
_MAINT_UV_TOOL_SUBCMDS = frozenset({"install", "upgrade", "uninstall"})
_MAINT_UV_SINGLE_SUBCMDS = frozenset({"sync", "venv", "cache"})
_MAINT_BTH_SUBCMDS = frozenset({"capability-probe", "--version", "verify"})
_MAINT_UV_BOOL_FLAGS = frozenset(
    {
        "--offline",
        "--no-cache",
        "--quiet",
        "-q",
        "--verbose",
        "-v",
        "--no-progress",
        "--native-tls",
        "--no-config",
        "--frozen",
        "--locked",
    }
)
_MAINT_UV_VALUE_FLAGS = frozenset({"--directory", "--project", "--python", "--color"})
_MAINT_PIP_FLAGS = frozenset(
    {"-q", "--quiet", "-v", "--verbose", "--no-input", "--disable-pip-version-check"}
)


_MAINT_HAZARD_SUBSTRINGS = ("$(", "${", "<(", ">(", "(", ")", "`", "<<")


def _split_shell_segments(command_text: str) -> list[list[str]] | None:
    """Split *command_text* into per-command token lists, returning None on parse hazard."""
    if not command_text or not command_text.strip():
        return None
    if any(hazard in command_text for hazard in _MAINT_HAZARD_SUBSTRINGS):
        return None

    segments: list[list[str]] = []
    for line in command_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            return None

        current: list[str] = []
        expect_segment = False
        for tok in tokens:
            if tok in ("(", ")"):
                return None
            if tok in _MAINT_CONTROL_TOKENS or (tok and set(tok) <= set(";&|")):
                if not current:
                    return None
                segments.append(current)
                current = []
                expect_segment = tok in ("&&", "||", "|", "|&")
            else:
                current.append(tok)
                expect_segment = False
        if expect_segment:
            return None
        if current:
            segments.append(current)
    return segments or None


_PY_REF_RE = re.compile(r"\.py(?:$|[:,'\"()<>])")


def _token_references_py(token: str) -> bool:
    cleaned = token.strip("\"'()<>").rstrip(":,")
    lower = cleaned.lower()
    return lower.endswith(".py") or ".py:" in lower or bool(_PY_REF_RE.search(token.lower()))


def _is_uv_maintenance_segment(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in _MAINT_UV_BOOL_FLAGS:
            i += 1
            continue
        if any(tok.startswith(f + "=") for f in _MAINT_UV_VALUE_FLAGS):
            i += 1
            continue
        if tok in _MAINT_UV_VALUE_FLAGS:
            if i + 1 >= len(args):
                return False
            i += 2
            continue
        if tok.startswith("-"):
            return False
        break
    sub = args[i:]
    if not sub:
        return False
    if sub[0] == "tool":
        return len(sub) >= 2 and sub[1] in _MAINT_UV_TOOL_SUBCMDS
    if sub[0] == "pip":
        return len(sub) >= 2 and sub[1] in _MAINT_UV_PIP_SUBCMDS
    if sub[0] == "python":
        return len(sub) >= 2 and sub[1] == "install"
    return sub[0] in _MAINT_UV_SINGLE_SUBCMDS


def _is_maintenance_segment(tokens: list[str]) -> bool:
    if any(_token_references_py(tok) for tok in tokens):
        return False
    idx = 0
    while idx < len(tokens) and _MAINT_ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False
    cmd_tok = tokens[idx]
    if "$" in cmd_tok:
        return False
    cmd = os.path.basename(cmd_tok)
    if cmd in _MAINT_FORBIDDEN_EXECUTABLES or cmd.startswith("python3"):
        return False
    args = tokens[idx + 1 :]
    if cmd == "uv":
        return _is_uv_maintenance_segment(args)
    if cmd in ("pip", "pip3"):
        j = 0
        while j < len(args) and args[j] in _MAINT_PIP_FLAGS:
            j += 1
        return j < len(args) and args[j] in _MAINT_PIP_SUBCMDS
    if cmd == "bth":
        return bool(args) and args[0] in _MAINT_BTH_SUBCMDS
    return cmd in _MAINT_DIAGNOSTICS


def is_maintenance_command_exempt(command_text: str) -> bool:
    """Return True iff EVERY shell segment is an allowlisted maintenance/packaging command (#4083).

    Fail-closed anti-smuggling rule: returns False if parsing fails, command substitution is
    present, any segment invokes ``python``/``python3``/``bash``/``sh``/``srun`` or references
    a ``.py`` file, or any single segment falls outside the narrow maintenance allowlist.
    """
    segments = _split_shell_segments(command_text)
    if not segments:
        return False
    return all(_is_maintenance_segment(seg) for seg in segments)
