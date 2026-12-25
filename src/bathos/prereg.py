from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from bathos.index import catalog_readable, connect_read
from bathos.schema import Run, lookup_run_failed_reason, run_failed_reason
from bathos.sidecar import Sidecar, find_sidecar, parse_sidecar, snapshot_sidecar_file
from bathos.telemetry import event
from bathos.validate import ValidationResult, validate_sidecar

AgentMode = Literal["collaborative", "autonomous"]

logger = logging.getLogger(__name__)


class GateErrorCode(str, Enum):  # noqa: UP042 - inheriting str preserves str(Enum) returning Enum member value for serialization
    """Enumeration of structured error codes for pre-registration gate failures."""

    SIDECAR_MISSING = "sidecar_missing"
    SIDECAR_INVALID = "sidecar_invalid"
    SIDECAR_HASH_MISMATCH = "sidecar_hash_mismatch"  # drift vs. the first-run manifest (B2-04)
    NOT_FIRST_OF_KIND = "not_first_of_kind"
    MANIFEST_WRITE_FAILED = (
        "manifest_write_failed"  # reserved: manifest write permission checks on cluster
    )
    ADVERSARIAL_CHECK_MISSING = "adversarial_check_missing"
    HYPOTHESIS_LOCK_MISSING = "hypothesis_lock_missing"  # reserved: hypothesis lock file validation
    OUTCOME_EVALUATION_ERROR = "outcome_evaluation_error"
    RESULT_SCHEMA_MISMATCH = "result_schema_mismatch"  # reserved: strict schema enforcement in v0.7
    OUTCOME_AMBIGUOUS = "outcome_ambiguous"  # reserved: multiple outcome conditions evaluating true
    DIFFERENTIAL_INVARIANT_VIOLATED = "differential_invariant_violated"  # debt #1071
    SCRIPT_STALE = "script_stale"
    REQUIRES_UNMET = "requires_unmet"  # [requires] precondition not met (spec 261016 B2)
    BUDGET_UNMET = "budget_unmet"  # [budget] per_unit_s underestimates the probe record (B2)
    INTERNAL = "internal"


@dataclass
class GateErrorPayload:
    """Structured payload for gate check failures, ready for MCP serialization."""

    error_code: GateErrorCode
    phase: Literal["pre_execution", "post_execution"]
    taxonomy_label: str
    errors: list[str]
    agent_mode: str
    resolution_hint: str
    gate_schema_version: int = 2


class GateError(Exception):
    """Exception raised when a pre-registration gate check fails."""

    def __init__(self, message: str, payload: GateErrorPayload | None = None):
        super().__init__(message)
        self.payload = payload


@dataclass
class SidecarBundle:
    path: Path | None
    sha256: str  # hex digest, "" if no sidecar
    found: bool
    generated: bool = False  # True if agent-generated in autonomous mode


@dataclass
class GateResult:
    ok: bool
    mode: AgentMode
    bundle: SidecarBundle
    validation: ValidationResult | None = None
    error_payload: GateErrorPayload | None = None  # structured MCP-ready error
    waiver_reason: str | None = None  # set when a [requires.waiver] let the run through


_RESOLUTION_HINTS: dict[GateErrorCode, str] = {
    GateErrorCode.SIDECAR_MISSING: "Create a .bth.toml sidecar adjacent to the script",
    GateErrorCode.SIDECAR_INVALID: "Fix the sidecar TOML syntax or missing required sections",
    GateErrorCode.SIDECAR_HASH_MISMATCH: "Re-run 'bth hypothesis lock' to regenerate the manifest",
    GateErrorCode.NOT_FIRST_OF_KIND: "Use --derived-from to link to the parent run",
    GateErrorCode.MANIFEST_WRITE_FAILED: "Check write permissions where the lock is written (the repo's .git for lock_location=git, the lock_dir fallback, or the script directory for lock_location=tree)",
    GateErrorCode.ADVERSARIAL_CHECK_MISSING: "Add adversarial_check to all outcomes.pass blocks in the sidecar",
    GateErrorCode.HYPOTHESIS_LOCK_MISSING: "Run 'bth hypothesis lock <script>' before executing",
    GateErrorCode.OUTCOME_EVALUATION_ERROR: "Fix the DuckDB SQL condition in the sidecar outcomes block",
    GateErrorCode.RESULT_SCHEMA_MISMATCH: "Ensure script output JSON matches the result_schema in the sidecar",
    GateErrorCode.OUTCOME_AMBIGUOUS: "Ensure exactly one outcome condition evaluates to true",
    GateErrorCode.DIFFERENTIAL_INVARIANT_VIOLATED: "Investigate why the measurement pipeline produces the same/different result regardless of the [differential] knob",
    GateErrorCode.SCRIPT_STALE: "Remove [status] stale=true once the script is fixed, or pass --allow-stale to run it anyway despite the flag",
    GateErrorCode.REQUIRES_UNMET: 'Produce the artifact named in [requires] at the current commit, or add [requires.waiver] reason = "..."',
    GateErrorCode.BUDGET_UNMET: "Re-measure with the probe and update [budget] per_unit_s / est_wall_s to at least the measured value",
    GateErrorCode.INTERNAL: "File a bug report with the full error message",
}


def _gate_failure_payload(
    error_code: GateErrorCode,
    phase: Literal["pre_execution", "post_execution"],
    errors: list[str],
    agent_mode: str,
    taxonomy_label: str = "",
) -> GateErrorPayload:
    """Generate structured error payload for gate check failures."""
    return GateErrorPayload(
        error_code=error_code,
        phase=phase,
        taxonomy_label=taxonomy_label or error_code.value,
        errors=errors,
        agent_mode=agent_mode,
        resolution_hint=_RESOLUTION_HINTS.get(error_code, ""),
        gate_schema_version=2,
    )


def resolve_sidecar(script_path: Path) -> SidecarBundle:
    """Find and hash the sidecar adjacent to script_path."""
    p = find_sidecar(script_path)
    if p is None:
        return SidecarBundle(path=None, sha256="", found=False)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    return SidecarBundle(path=p.resolve(), sha256=sha, found=True)


def resolve_agent_mode(
    cli_flag: str | None,
    sidecar: Sidecar | None,
    project_config=None,  # ProjectConfig | None
    global_config: dict | None = None,
) -> AgentMode:
    """Priority: CLI flag → sidecar [experiment] agent_mode → project [defaults] → global → 'collaborative'."""
    if cli_flag in ("collaborative", "autonomous"):
        return cli_flag
    if sidecar and sidecar.agent_mode in ("collaborative", "autonomous"):
        return sidecar.agent_mode
    if project_config is not None:
        # ProjectConfig may have a .defaults dict from [defaults] section
        defaults = getattr(project_config, "defaults", {}) or {}
        if defaults.get("agent_mode") in ("collaborative", "autonomous"):
            return defaults["agent_mode"]
    if global_config:
        val = global_config.get("defaults", {}).get("agent_mode")
        if val in ("collaborative", "autonomous"):
            return val
    return "collaborative"


def check_first_of_kind(script_path: Path, catalog_dir: Path, git_hash: str) -> bool:
    """Return True if no prior run in the catalog shares (script_path, git_hash).

    Uses HEAD hash (same value runner.py writes as run.git_hash) so the check
    is semantically consistent with what the catalog contains.
    Q5 resolution: first-of-kind = no prior run with same (command LIKE script_path%, git_hash).

    Raises GateError if warm DB check fails (not merely absent).
    """

    # Normalize script path to a comparable string
    script_str = str(script_path.resolve())
    try:
        if catalog_readable(catalog_dir):
            con = connect_read(catalog_dir, read_only=True)
            try:
                rows = con.execute(
                    "SELECT COUNT(*) FROM runs WHERE command LIKE ? AND git_hash = ?",
                    [f"%{script_str}%", git_hash],
                ).fetchall()
                return rows[0][0] == 0
            finally:
                con.close()
    except Exception as e:
        logger.warning(f"Warm tier gate check failed: {e}")
    # If warm tier unavailable, scan cool tier
    from bathos.query import list_runs

    runs = list_runs(catalog_dir)
    return not any(script_str in (r.command or "") and r.git_hash == git_hash for r in runs)


def _norm_path_str(value: str) -> str:
    return (value or "").replace("\\", "/").strip()


def _script_rel_suffixes(script_path: Path) -> list[str]:
    """Path suffixes of `script_path`, longest first, including cwd-relative forms."""
    resolved = _norm_path_str(str(script_path.resolve()))
    parts = [p for p in resolved.split("/") if p]
    suffixes: list[str] = []
    for i in range(len(parts)):
        suffixes.append("/".join(parts[i:]))
    given = _norm_path_str(str(script_path))
    if given and given not in suffixes:
        suffixes.append(given)
    try:
        cwd_rel = _norm_path_str(str(script_path.resolve().relative_to(Path.cwd().resolve())))
        if cwd_rel and cwd_rel not in suffixes:
            suffixes.append(cwd_rel)
    except ValueError:
        pass
    suffixes.sort(key=len, reverse=True)
    return suffixes


def _token_matches_script(token: str, script_path: Path) -> bool:
    """True when `token` names `script_path` without basename-only subdir collisions."""
    tok = _norm_path_str(token)
    if not tok:
        return False
    resolved = _norm_path_str(str(script_path.resolve()))
    if tok == resolved:
        return True
    if "/" in tok:
        return resolved.endswith("/" + tok) or tok.endswith("/" + resolved)
    return Path(tok).name == script_path.name


def _command_argv_tokens(command: str = "", argv: object = None) -> list[str]:
    """Normalize ``argv`` / ``command`` into shell tokens for path matching."""
    tokens: list[str] = []
    if isinstance(argv, str) and argv.strip():
        try:
            parsed = json.loads(argv)
            if isinstance(parsed, list):
                tokens = [str(x) for x in parsed if x is not None]
        except (json.JSONDecodeError, TypeError):
            tokens = []
    elif isinstance(argv, (list, tuple)):
        tokens = [str(x) for x in argv if x is not None]
    if not tokens and command:
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
    elif command:
        try:
            tokens.extend(shlex.split(command))
        except ValueError:
            tokens.extend(command.split())
    return tokens


def _token_has_path_suffix(token: str, suffix: str) -> bool:
    """True when `token` equals `suffix` or ends with `/` + `suffix` (component boundary)."""
    tok = _norm_path_str(token)
    suf = _norm_path_str(suffix)
    if not tok or not suf:
        return False
    return tok == suf or tok.endswith("/" + suf)


def _run_matches_script(
    script_path: Path,
    *,
    command: str = "",
    argv: object = None,
    sidecar_path: str = "",
) -> bool:
    """Match a catalog run to `script_path` via resolved/relative path, token, or sidecar."""
    resolved = _norm_path_str(str(script_path.resolve()))
    tokens = _command_argv_tokens(command, argv)
    tok = _extract_script_token(command, argv)
    # Exact resolved-path equality must use the extracted script token. Scanning
    # every argv token would treat `--input /abs/.../exp.py` as the executed
    # script after a different `other.py` was already identified.
    if tok is not None:
        if resolved and _norm_path_str(tok) == resolved:
            return True
        if resolved:
            try:
                if _norm_path_str(str(Path(tok).resolve())) == resolved:
                    return True
            except (OSError, RuntimeError, ValueError):
                pass
    elif resolved and any(_norm_path_str(t) == resolved for t in tokens):
        return True

    if tok and _token_matches_script(tok, script_path):
        return True

    # Suffix-match only the extracted script token. Scanning every argv token
    # would treat `--input scripts/experiments/exp.py` (or `--input=...`) as the
    # executed script after a different `other.py` was already identified.
    if tok is not None:
        for suf in _script_rel_suffixes(script_path):
            if "/" in suf and _token_has_path_suffix(tok, suf):
                return True
    else:
        for suf in _script_rel_suffixes(script_path):
            if "/" not in suf:
                continue
            for t in tokens:
                if t.startswith("-") or _is_env_assignment(t):
                    continue
                if _token_has_path_suffix(t, suf):
                    return True

    if sidecar_path:
        suffix, exact = _sidecar_match_keys(script_path)
        sp = _norm_path_str(sidecar_path)
        if sp == exact or sp.endswith(suffix):
            return True
        if "/" not in sp and sp == f"{script_path.stem}.bth.toml":
            return True
    return False


def _run_matches_exact_path(script_path: Path, *, command: str = "", argv: object = None) -> bool:
    """True only when the run's script token is an absolute path resolving to `script_path`.

    Used when the caller's project is unknown: relative and suffix matches are not allowed,
    because they can name another project's checkout of the same relative path.
    """
    tok = _extract_script_token(command, argv)
    if not tok:
        return False
    candidate = Path(tok)
    if not candidate.is_absolute():
        return False
    try:
        resolved_tok = _norm_path_str(str(candidate.resolve()))
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved_tok == _norm_path_str(str(script_path.resolve()))


def _baseline_from_run_rows(
    script_path: Path, rows: list[tuple], *, exact_only: bool = False
) -> str | None:
    """Earliest sidecar_sha256 among rows that match `script_path`.

    `exact_only` (the project is unknown) keeps only absolute exact-path matches.
    """
    matched: list[tuple[object, str]] = []
    for row in rows:
        sha = row[0] if row else ""
        command = row[1] if len(row) > 1 else ""
        argv = row[2] if len(row) > 2 else None
        sidecar_path = row[3] if len(row) > 3 else ""
        timestamp = row[4] if len(row) > 4 else None
        if not sha:
            continue
        if exact_only:
            if _run_matches_exact_path(script_path, command=command or "", argv=argv):
                matched.append((timestamp, sha))
            continue
        if _run_matches_script(
            script_path,
            command=command or "",
            argv=argv,
            sidecar_path=sidecar_path or "",
        ):
            matched.append((timestamp, sha))
    if not matched:
        return None
    matched.sort(key=lambda item: (item[0] is None, item[0]))
    return matched[0][1]


def check_sidecar_drift(
    script_path: Path,
    catalog_dir: Path,
    current_sidecar_sha256: str,
    *,
    project_slug: str | None = None,
) -> bool:
    """Return True if `current_sidecar_sha256` drifted from the script's first-run manifest.

    B2-04 (AC-18): the sidecar hash recorded on a script's earliest catalog run (by
    timestamp) is that script's "first-run manifest" — every later run's sidecar hash
    must match it, or the pre-registration has silently changed after evidence started
    accumulating under it (the cheapest, highest-leverage immutable-evaluator safeguard).

    Returns False (no drift) if the script has no prior run carrying a sidecar hash yet —
    the current run establishes the baseline, nothing to compare against.

    Prior runs match by resolved path, repo/cwd-relative script path, normalized script
    token, or sidecar_path. Warm/index is queried first; if that yields no match, the
    fallback scans cool-tier Parquet via `bathos.catalog.read_runs` rather than
    `list_runs` (which `_resolve_backend` would route back to warm/index). Never raises
    on backend failure, since B2-04's own call site chooses deny-vs-warn by agent_mode
    after this returns, not on a gate-internal error.

    `project_slug` scopes the baseline to one project, so another project's script with the
    same relative path never sets this script's baseline. Worktrees of one project share it.
    ``None`` (a library caller that says nothing) keeps the unscoped matching. An empty
    string means the project is unknown: only an absolute exact-resolved-path match counts.
    """
    if not current_sidecar_sha256:
        return False

    try:
        baseline = _drift_baseline(script_path, catalog_dir, project_slug)
    except Exception as e:
        logger.warning(f"Sidecar drift check failed: {e}")
        return False

    return baseline is not None and baseline != current_sidecar_sha256


def drift_only_under_other_project(
    script_path: Path, catalog_dir: Path, current_sidecar_sha256: str, project_slug: str
) -> bool:
    """True when this project has no baseline but the unscoped one differs (rename/override)."""
    if not project_slug or not current_sidecar_sha256:
        return False
    try:
        # Unscoped first: when it finds nothing different, the second scan is not needed.
        other = _drift_baseline(script_path, catalog_dir, None)
        if other is None or other == current_sidecar_sha256:
            return False
        return _drift_baseline(script_path, catalog_dir, project_slug) is None
    except Exception as e:
        logger.warning(f"Sidecar drift check failed: {e}")
        return False


def _drift_baseline(script_path: Path, catalog_dir: Path, project_slug: str | None) -> str | None:
    """Sidecar hash of the script's first run, scoped as `check_sidecar_drift` describes."""
    scope = project_slug or None  # non-empty slug -> only that project's runs
    exact_only = project_slug == ""
    baseline: str | None = None
    if catalog_readable(catalog_dir):
        con = connect_read(catalog_dir, read_only=True)
        try:
            params: list[object] = [scope] if scope else []
            scope_sql = " AND project_slug = ?" if scope else ""
            try:
                rows = con.execute(
                    "SELECT sidecar_sha256, command, argv, sidecar_path, timestamp "
                    "FROM runs WHERE sidecar_sha256 IS NOT NULL AND sidecar_sha256 != ''"
                    f"{scope_sql} ORDER BY timestamp ASC",
                    params,
                ).fetchall()
            except Exception:
                rows = [
                    (sha, cmd, None, "", ts)
                    for sha, cmd, ts in con.execute(
                        "SELECT sidecar_sha256, command, timestamp FROM runs "
                        "WHERE sidecar_sha256 IS NOT NULL AND sidecar_sha256 != ''"
                        f"{scope_sql} ORDER BY timestamp ASC",
                        params,
                    ).fetchall()
                ]
            baseline = _baseline_from_run_rows(script_path, list(rows), exact_only=exact_only)
        finally:
            con.close()
    if baseline is None:
        from bathos.catalog import read_runs

        cool_rows = [
            (r.sidecar_sha256, r.command, r.argv, r.sidecar_path, r.timestamp)
            for r in read_runs(catalog_dir)
            if r.sidecar_sha256 and (scope is None or r.project_slug == scope)
        ]
        baseline = _baseline_from_run_rows(script_path, cool_rows, exact_only=exact_only)
    return baseline


def _sidecar_match_keys(path: Path) -> tuple[str, str]:
    """Return ``(suffix, exact)`` identifying the sidecar that a script or sidecar path names.

    The sidecar is ``<stem>.bth.toml`` beside the script. ``suffix`` is ``/<parent>/<stem>.bth.toml``
    (matches a stored ``sidecar_path`` under any checkout root); ``exact`` is the resolved sidecar
    path. A ``.bth.toml`` input contributes its stem directly, because ``Path.stem`` would give
    ``foo.bth`` there.
    """
    resolved = path.resolve()
    name = resolved.name
    stem = name[: -len(".bth.toml")] if name.endswith(".bth.toml") else resolved.stem
    sidecar_name = f"{stem}.bth.toml"
    parent = resolved.parent
    return f"/{parent.name}/{sidecar_name}", str(parent / sidecar_name).replace("\\", "/")


# Only pre-v17 tracked runs count as "the stem has prior runs". Every post-v17 run carries an
# epistemic_class except a `bth run --no-sidecar` run, which stores the sidecar_path it skipped
# with sidecar_mode='bypassed' and no class; excluding bypassed runs means a new stem cannot
# manufacture history from a throwaway run.
_PRIOR_RUN_PREDICATE_WARM = (
    "epistemic_class IS NULL AND COALESCE(sidecar_path, '') <> '' AND "
    "COALESCE(sidecar_mode, '') <> 'bypassed' AND "
    "(ends_with(replace(sidecar_path, ?, '/'), ?) OR replace(sidecar_path, ?, '/') = ?)"
)


def _warm_stem_has_prior_runs(catalog_dir: Path, suffix: str, exact: str) -> bool | None:
    """Warm-tier half of `_stem_has_prior_runs`. Returns None when the warm DB is not readable."""
    if not catalog_readable(catalog_dir):
        return None
    con = connect_read(catalog_dir, read_only=True)
    try:
        rows = con.execute(
            f"SELECT 1 FROM runs WHERE {_PRIOR_RUN_PREDICATE_WARM} LIMIT 1",
            ["\\", suffix, "\\", exact],
        ).fetchall()
        return bool(rows)
    finally:
        # DuckDB connections have no `.closed` attribute, so close unconditionally.
        con.close()


def _cool_stem_has_prior_runs(catalog_dir: Path, suffix: str, exact: str) -> bool:
    """Cool-tier fallback: the same predicate as `_PRIOR_RUN_PREDICATE_WARM`, in Python."""
    from bathos.query import list_runs

    for r in list_runs(catalog_dir, limit=100_000):
        if r.epistemic_class is not None or not r.sidecar_path or r.sidecar_mode == "bypassed":
            continue
        sp = r.sidecar_path.replace("\\", "/")
        if sp.endswith(suffix) or sp == exact:
            return True
    return False


def _stem_has_prior_runs(path: Path, catalog_dir: Path | None) -> bool:
    """Return True if a pre-v17 tracked run exists for this stem (spec §3.1 "stem has runs").

    `path` is the script or its `.bth.toml` sidecar; both name the same sidecar. A run counts
    when its stored ``sidecar_path`` ends with ``/<parent>/<stem>.bth.toml`` or equals the
    resolved sidecar path. The match is on the sidecar, not the ``command`` argv, which stores
    the path as typed (usually relative). Only pre-v17 runs count: ``epistemic_class IS NULL``,
    a non-empty ``sidecar_path``, and not a ``--no-sidecar`` (bypassed) run.
    See `_PRIOR_RUN_PREDICATE_WARM`.

    Warm DuckDB is queried first. The cool-tier scan runs only when warm is unreadable or found
    nothing, or the warm query itself raised. If the cool scan also fails, this returns True
    (legacy) and logs a warning. A lookup error therefore never turns a legacy sidecar into a
    validation error.
    """
    if catalog_dir is None:
        return False
    suffix, exact = _sidecar_match_keys(path)
    try:
        warm = _warm_stem_has_prior_runs(catalog_dir, suffix, exact)
    except Exception as e:
        logger.warning(f"Prior-run warm lookup failed for {path}: {e}; trying cool tier")
        warm = None
    if warm:
        return True
    try:
        return _cool_stem_has_prior_runs(catalog_dir, suffix, exact)
    except Exception as e:
        logger.warning(
            f"Prior-run lookup failed for {path}: {e}; treating stem as having prior runs (legacy)"
        )
        return True


def check_component_sidecar_drift(
    component_id: str, catalog_dir: Path, current_component_sidecar_sha256: str
) -> bool:
    """B2-08 analog of `check_sidecar_drift`, keyed by `component_id` instead of `script_path`.

    xtrax's component-level sidecars (StageBundle/composition-node slots, not script files —
    B2-08's own framing) bind by an opaque `component_id` string, not a filesystem path, so
    this queries the `component_id` column directly rather than substring-matching `command`
    (the pattern `check_sidecar_drift` uses because a script path IS embedded in `command`;
    a component ID is not).

    Returns False (no drift) if `component_id` has no prior run carrying a component sidecar
    hash yet — the current run establishes the baseline.

    Same warm-then-cool fallback and never-raises-on-backend-failure contract as
    `check_sidecar_drift` — see that function's docstring.
    """
    if not current_component_sidecar_sha256 or not component_id:
        return False

    baseline: str | None = None
    try:
        if catalog_readable(catalog_dir):
            con = connect_read(catalog_dir, read_only=True)
            try:
                rows = con.execute(
                    "SELECT component_sidecar_sha256 FROM runs WHERE component_id = ? "
                    "AND component_sidecar_sha256 IS NOT NULL AND component_sidecar_sha256 != '' "
                    "ORDER BY timestamp ASC LIMIT 1",
                    [component_id],
                ).fetchall()
                if rows:
                    baseline = rows[0][0]
            finally:
                con.close()
        if baseline is None:
            from bathos.query import list_runs

            candidates = [
                r
                for r in list_runs(catalog_dir, limit=100_000)
                if r.component_id == component_id and r.component_sidecar_sha256
            ]
            if candidates:
                baseline = min(candidates, key=lambda r: r.timestamp).component_sidecar_sha256
    except Exception as e:
        logger.warning(f"Component sidecar drift check failed: {e}")
        return False

    if baseline is None:
        return False
    return baseline != current_component_sidecar_sha256


_STEM_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RUNNER_WRAPPER_EXECUTABLES = frozenset(
    {
        "env",
        "timeout",
        "nice",
        "taskset",
        "stdbuf",
        "ionice",
        "numactl",
        "nohup",
        "setsid",
        "srun",
        "mpirun",
        "mpiexec",
        "orterun",
        "torchrun",
    }
)
_RUNNER_INTERPRETERS = frozenset({"python", "python3", "uv", "run", "bash", "sh"})
_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "env": frozenset(
        {
            "-u",
            "--unset",
            "-C",
            "--chdir",
            "-S",
            "--split-string",
            "-a",
            "--argv0",
            "--block-signal",
            "--default-signal",
            "--ignore-signal",
        }
    ),
    "taskset": frozenset({"-c", "--cpu-list", "-p", "--pid"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "ionice": frozenset(
        {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}
    ),
    "numactl": frozenset(
        {
            "-C",
            "--physcpubind",
            "-N",
            "--cpunodebind",
            "-m",
            "--membind",
            "-p",
            "--preferred",
            "-i",
            "--interleave",
        }
    ),
    "srun": frozenset(
        {
            "-n",
            "--ntasks",
            "-N",
            "--nodes",
            "-c",
            "--cpus-per-task",
            "-p",
            "--partition",
            "-A",
            "--account",
            "-t",
            "--time",
            "-J",
            "--job-name",
            "-o",
            "--output",
            "-e",
            "--error",
            "-w",
            "--nodelist",
            "-x",
            "--exclude",
            "-D",
            "--chdir",
            "--gres",
            "--gpus",
            "--mem",
            "--cpu-bind",
            "--export",
            "-q",
            "--qos",
        }
    ),
    "mpirun": frozenset(
        {
            "-n",
            "-np",
            "-N",
            "--host",
            "-H",
            "--hostfile",
            "-machinefile",
            "-wdir",
            "-x",
            "--bind-to",
            "--map-by",
            "-mca",
        }
    ),
    "mpiexec": frozenset(
        {
            "-n",
            "-np",
            "-N",
            "--host",
            "-H",
            "--hostfile",
            "-machinefile",
            "-wdir",
            "-x",
            "--bind-to",
            "--map-by",
            "-mca",
        }
    ),
    "orterun": frozenset(
        {
            "-n",
            "-np",
            "-N",
            "--host",
            "-H",
            "--hostfile",
            "-machinefile",
            "-wdir",
            "-x",
            "--bind-to",
            "--map-by",
            "-mca",
        }
    ),
    "torchrun": frozenset(
        {
            "--nproc_per_node",
            "--nnodes",
            "--node_rank",
            "--master_addr",
            "--master_port",
            "--rdzv_backend",
            "--rdzv_endpoint",
            "--rdzv_id",
            "--max_restarts",
            "--monitor_interval",
            "--role",
            "--tee",
            "--log_dir",
            "--redirects",
            "--local_ranks_filter",
        }
    ),
}
_RUNNER_VALUE_FLAGS = frozenset(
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


def _normalize_sha256_pin(pin: str | None) -> tuple[str | None, bool]:
    """Normalize an optional SHA256 pin string; returns ``(hex_or_none, malformed)``."""
    if pin is None:
        return None, False
    cleaned = pin.strip().lower()
    if not cleaned:
        return None, False
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :].strip()
    if not _STEM_SHA256_RE.fullmatch(cleaned):
        return None, True
    return cleaned, False


def _parse_requires_pass_spec(requires_pass_stem: str) -> tuple[str, str | None, bool]:
    """Split ``stem`` and optional inline ``@sha256:<hex>`` pin."""
    raw = (requires_pass_stem or "").strip()
    if "@" not in raw:
        return raw, None, False
    stem_part, _, pin_part = raw.partition("@")
    pin, malformed = _normalize_sha256_pin(pin_part)
    if pin is None:
        # An '@' with an empty or non-64-hex pin fails closed.
        return stem_part.strip(), None, True
    return stem_part.strip(), pin, malformed


_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_env_assignment(tok: str) -> bool:
    """True for a shell `KEY=VAL` assignment, including values that end in `.py`."""
    return bool(_ENV_ASSIGNMENT_RE.match(tok))


def _advance_wrapper_args(base: str, tokens: list[str], i: int) -> int:
    """Advance index past wrapper executable `tokens[i]` and its wrapper-specific args."""
    value_flags = _WRAPPER_VALUE_FLAGS.get(base, frozenset())
    i += 1
    saw_taskset_mask = False
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in value_flags:
            if base == "taskset" and tok in ("-c", "--cpu-list", "-p", "--pid"):
                saw_taskset_mask = True
            i += 2
            continue
        if base == "env" and (tok == "-" or _is_env_assignment(tok)):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if base == "timeout":
            # Consume timeout's positional DURATION argument, then hand off to command.
            i += 1
            break
        if base == "taskset" and not saw_taskset_mask:
            # Consume taskset's positional hex/int CPU mask when -c/-p was not passed.
            i += 1
            break
        break
    return i


def _extract_script_token(command: str, argv: object = None) -> str | None:
    """Return the executed script token from ``argv`` or ``command`` (skipping flags/wrappers)."""
    tokens: list[str] = []
    if isinstance(argv, str) and argv.strip():
        try:
            parsed = json.loads(argv)
            if isinstance(parsed, list):
                tokens = [str(x) for x in parsed if x is not None]
        except (json.JSONDecodeError, TypeError):
            tokens = []
    elif isinstance(argv, (list, tuple)):
        tokens = [str(x) for x in argv if x is not None]
    elif command:
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()

    if not tokens:
        return None

    i = 0
    module_tok: str | None = None
    while i < len(tokens):
        tok = tokens[i]
        base = Path(tok.replace("\\", "/")).name.lower()
        if tok == "--":
            i += 1
            continue
        if base in _RUNNER_WRAPPER_EXECUTABLES:
            i = _advance_wrapper_args(base, tokens, i)
            continue
        if base in _RUNNER_INTERPRETERS or base.startswith("python3."):
            i += 1
            continue
        if tok == "-m":
            # python -m <mod> ... : consume the module, keep scanning for a .py script.
            if i + 1 < len(tokens):
                module_tok = tokens[i + 1]
                i += 2
            else:
                i += 1
            continue
        if tok in _RUNNER_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if _is_env_assignment(tok):
            i += 1
            continue
        tok_norm = tok.replace("\\", "/")
        if module_tok is not None and not (tok_norm.endswith(".py") or "/" in tok_norm):
            # Remaining bare words after `python -m mod` are module CLI values, not scripts.
            i += 1
            continue
        return tok
    return module_tok


def _py_script_tokens(command: str = "", argv: object = None) -> list[str]:
    """Return `.py` tokens from command/argv, skipping the value after `--sidecar`."""
    tokens = _command_argv_tokens(command, argv)
    py_tokens: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok == "--sidecar":
            skip_next = True
            continue
        if tok.startswith("--sidecar="):
            continue
        tok_norm = tok.replace("\\", "/").strip()
        if tok_norm.endswith(".py"):
            py_tokens.append(tok_norm)
    return py_tokens


def _py_token_matches_stem(tok_norm: str, target_stem: str, *, has_sep: bool) -> bool:
    tok_no_ext = tok_norm[:-3] if tok_norm.endswith(".py") else tok_norm
    if has_sep:
        return tok_no_ext == target_stem or tok_no_ext.endswith("/" + target_stem)
    tok_name = tok_norm.rsplit("/", 1)[-1]
    return Path(tok_name).stem == target_stem


def _matches_exact_stem(
    stem: str,
    *,
    command: str = "",
    argv: object = None,
    sidecar_path: str = "",
) -> bool:
    """Exact script-stem / sidecar-stem match (replaces loose substring matching)."""
    if not stem:
        return False
    norm_stem = stem.replace("\\", "/").strip()
    has_sep = "/" in norm_stem
    target_stem = norm_stem[:-3] if norm_stem.endswith(".py") else norm_stem

    script_tok = _extract_script_token(command, argv)
    if script_tok:
        tok_norm = script_tok.replace("\\", "/").strip()
        tok_is_py = tok_norm.endswith(".py")
        if tok_is_py:
            if has_sep:
                tok_no_ext = tok_norm[:-3]
                return tok_no_ext == target_stem or tok_no_ext.endswith("/" + target_stem)

            tok_name = tok_norm.rsplit("/", 1)[-1]
            tok_stem = Path(tok_name).stem
            return tok_stem == target_stem
        # Non-.py tokens (launchers, `python -m` leftovers, flag values) are not a
        # conflicting script path: fall through and verify sidecar_path.

    # Fail closed when any .py token names a different script than `target_stem`.
    # `--sidecar <stem>.bth.toml` is excluded; a leftover launcher/flag value must
    # not let sidecar_path override a conflicting script path in the command.
    py_tokens = _py_script_tokens(command, argv)
    if py_tokens and any(
        not _py_token_matches_stem(tok, target_stem, has_sep=has_sep) for tok in py_tokens
    ):
        return False

    if sidecar_path:
        sp_norm = sidecar_path.replace("\\", "/").strip()
        sp_name = sp_norm.rsplit("/", 1)[-1]
        sp_stem = (
            sp_name[: -len(".bth.toml")] if sp_name.endswith(".bth.toml") else Path(sp_name).stem
        )
        if has_sep:
            sp_base = sp_norm[: -len(".bth.toml")] if sp_norm.endswith(".bth.toml") else sp_norm
            if sp_base == target_stem or sp_base.endswith("/" + target_stem):
                return True
        elif sp_stem == target_stem:
            return True

    return False


def _matches_hash_pins(
    *,
    sidecar_sha256: str,
    script_sha256: str,
    pin_any: str | None,
    pin_sidecar: str | None,
    pin_script: str | None,
) -> bool:
    sc_sha = (sidecar_sha256 or "").strip().lower()
    sr_sha = (script_sha256 or "").strip().lower()
    if pin_sidecar is not None and sc_sha != pin_sidecar:
        return False
    if pin_script is not None and sr_sha != pin_script:
        return False
    return not (pin_any is not None and pin_any not in {sc_sha, sr_sha})


def check_reproduction_prerequisite(
    requires_pass_stem: str,
    catalog_dir: Path,
    *,
    expected_sidecar_sha256: str | None = None,
    expected_script_sha256: str | None = None,
    expected_sha256: str | None = None,
) -> bool:
    """Check if a passing run of ``requires_pass_stem`` exists in the catalog.

    Uses exact script-stem / sidecar-stem matching (never substring matching) and
    supports optional SHA256 content-hash pinning either via ``stem@sha256:<hex>``
    inline syntax or via ``expected_sidecar_sha256`` / ``expected_script_sha256`` /
    ``expected_sha256`` keyword arguments.

    Uses warm-then-cool fallback pattern:
    - Warm path: DuckDB query on bathos.db / index.db (fast)
    - Cool-tier fallback: PyArrow glob scan of runs/**/*.parquet (slower)
    """
    import pyarrow.parquet as pq

    stem, inline_pin, inline_bad = _parse_requires_pass_spec(requires_pass_stem)
    pin_any, any_bad = _normalize_sha256_pin(expected_sha256)
    pin_sidecar, sc_bad = _normalize_sha256_pin(expected_sidecar_sha256)
    pin_script, sr_bad = _normalize_sha256_pin(expected_script_sha256)
    if not stem or inline_bad or any_bad or sc_bad or sr_bad:
        return False
    if inline_pin is not None:
        if pin_any is not None and pin_any != inline_pin:
            return False
        pin_any = inline_pin

    # Warm / index path: query DuckDB if available
    if catalog_readable(catalog_dir):
        try:
            with connect_read(catalog_dir, read_only=True) as conn:
                leaf = stem.replace("\\", "/").rsplit("/", 1)[-1]
                if leaf.endswith(".py"):
                    leaf = leaf[:-3]
                like_pat = f"%{leaf}%"
                try:
                    rows = conn.execute(
                        "SELECT command, argv, sidecar_path, sidecar_sha256, script_sha256, id "
                        "FROM runs WHERE outcome = 'pass' "
                        "AND (command LIKE ? OR sidecar_path LIKE ?)",
                        [like_pat, like_pat],
                    ).fetchall()
                except Exception:
                    rows = [
                        (cmd, None, "", "", "", rid)
                        for (cmd, rid) in conn.execute(
                            "SELECT command, id FROM runs WHERE outcome = 'pass' AND command LIKE ?",
                            [like_pat],
                        ).fetchall()
                    ]
                for cmd, argv_val, sp_val, sc_sha, sr_sha, run_id in rows:
                    if lookup_run_failed_reason(conn, run_id):
                        continue
                    if _matches_exact_stem(
                        stem,
                        command=cmd or "",
                        argv=argv_val,
                        sidecar_path=sp_val or "",
                    ) and _matches_hash_pins(
                        sidecar_sha256=sc_sha or "",
                        script_sha256=sr_sha or "",
                        pin_any=pin_any,
                        pin_sidecar=pin_sidecar,
                        pin_script=pin_script,
                    ):
                        return True
        except Exception as e:
            logger.warning(f"Warm tier reproduction prerequisite check failed: {e}")

    # Cool-tier fallback: scan Parquet files
    try:
        runs_dir = catalog_dir / "runs"
        if not runs_dir.exists():
            return False

        want_cols = [
            "command",
            "argv",
            "sidecar_path",
            "outcome",
            "sidecar_sha256",
            "script_sha256",
            "status",
            "exit_code",
        ]
        for parquet_file in sorted(runs_dir.glob("**/*.parquet")):
            try:
                avail = set(pq.read_schema(str(parquet_file)).names)
                read_cols = [c for c in want_cols if c in avail]
                if "outcome" not in read_cols or (
                    "command" not in read_cols and "sidecar_path" not in read_cols
                ):
                    continue
                table = pq.read_table(str(parquet_file), columns=read_cols)
                data = table.to_pydict()
                n_rows = len(data["outcome"])
                for idx in range(n_rows):
                    if data["outcome"][idx] != "pass" or run_failed_reason(
                        data.get("status", [""] * n_rows)[idx],
                        data.get("exit_code", [None] * n_rows)[idx],
                    ):
                        continue
                    cmd = data.get("command", [""] * n_rows)[idx] or ""
                    argv_val = data.get("argv", [None] * n_rows)[idx]
                    sp_val = data.get("sidecar_path", [""] * n_rows)[idx] or ""
                    sc_sha = data.get("sidecar_sha256", [""] * n_rows)[idx] or ""
                    sr_sha = data.get("script_sha256", [""] * n_rows)[idx] or ""
                    if _matches_exact_stem(
                        stem,
                        command=cmd,
                        argv=argv_val,
                        sidecar_path=sp_val,
                    ) and _matches_hash_pins(
                        sidecar_sha256=sc_sha,
                        script_sha256=sr_sha,
                        pin_any=pin_any,
                        pin_sidecar=pin_sidecar,
                        pin_script=pin_script,
                    ):
                        return True
            except Exception as e:
                logger.warning(f"Failed to read {parquet_file}: {e}")
                continue
    except Exception as e:
        logger.warning(f"Cool tier reproduction prerequisite check failed: {e}")

    return False


def verify_run_manifest(run: Run) -> bool:
    """Verify a run's self-signed manifest hasn't been tampered with post-hoc (B2-07, AC-19).

    "Signed" here means the existing self-signed-manifest scheme (content-hash + git-
    commit-bound, per ADR `.praxia/docs/decisions/260526_nonrepudiation-v06.md`) — there
    is no cryptographic signature key anywhere in this codebase, and that ADR explicitly
    defers full K-Veritas RSA-PSS + hardware telemetry. This function verifies exactly
    what the existing scheme can verify: that the manifest file recorded at run time
    (`run.manifest_path`) still hashes to the value recorded at run time
    (`run.manifest_sha256`). It does not attempt to verify `run.stdout_sha256` against
    anything — bathos does not persist raw stdout for a general run, so there is nothing
    to re-hash; that field exists for a caller (e.g. a harness-style wrapper that *does*
    capture stdout, mirroring `bathos.harness_run`'s existing narrower stdout_hash) to
    populate and independently verify against its own stored artifact.

    Returns:
        False if there is no manifest recorded (`manifest_sha256` or `manifest_path`
        empty), the file is missing/unreadable, or the current file hash does not match
        the recorded hash — any of these means the run's evidence is not admissible
        (AC-19's "unverifiable run excluded from evidence, loud" — the caller is
        responsible for the "loud" part; this function only answers the yes/no question).
        True iff the manifest file exists and its hash matches exactly.
    """
    return verify_run_manifest_detail(run).ok


@dataclass(frozen=True)
class ManifestVerification:
    """Why :func:`verify_run_manifest` answered as it did.

    ``reason``: ``ok``, ``no_manifest_recorded``, ``hash_mismatch``, ``lock_unlocatable`` (no repo or file could be
    found to look in) or ``lock_not_found`` (a repo was found but holds neither the file nor the lock ref).
    """

    ok: bool
    reason: str
    source: str = ""


def verify_run_manifest_detail(run: Run) -> ManifestVerification:
    """:func:`verify_run_manifest` with the reason, over the three forms of ``run.manifest_path``.

    A ``git:`` URI, a plain existing path, or a plain missing path whose lock ref still holds the blob (a record
    relocated by ``bth lock relocate``). See :func:`bathos.lock_ref.locate_lock_bytes`. The hash is taken over
    the bytes read (``cat-file blob`` for refs), so it equals ``run.manifest_sha256`` iff the body is unchanged.
    **Limit:** a record synced from another host whose ``sidecar_path`` does not exist here, or a worktree outside
    the repo whose directory was removed, is unverifiable (``lock_unlocatable``) until ``bth lock fetch`` runs in
    a local clone and the path exists.
    """
    from bathos.lock_ref import locate_lock_bytes

    if not run.manifest_sha256 or not run.manifest_path:
        return ManifestVerification(False, "no_manifest_recorded")
    try:
        lookup = locate_lock_bytes(run.manifest_path, run.id, run.sidecar_path or "")
    except (OSError, ValueError) as e:
        logger.warning(f"Manifest verification failed to read {run.manifest_path}: {e}")
        return ManifestVerification(False, "lock_unlocatable")

    local_sc: Path | None = None
    if lookup.data is None and getattr(run, "imported_from_host", None):
        try:
            from bathos.query import resolve_local_sidecar_path

            local_sc = resolve_local_sidecar_path(run)
            if local_sc is not None:
                lookup = locate_lock_bytes(run.manifest_path, run.id, str(local_sc))
        except (OSError, ValueError):
            pass
        if lookup.data is None:
            try:
                from bathos.workspace import resolve_workspace

                ws_root = resolve_workspace(Path.cwd()).fs_root
                if ws_root.is_dir():
                    lookup = locate_lock_bytes(
                        run.manifest_path, run.id, str(ws_root / "scripts" / "sidecar")
                    )
            except (OSError, ValueError, RuntimeError):
                pass

    if lookup.data is None:
        return ManifestVerification(False, lookup.reason, str(local_sc) if local_sc else "")
    if hashlib.sha256(lookup.data).hexdigest() != run.manifest_sha256:
        return ManifestVerification(False, "hash_mismatch", lookup.source)
    return ManifestVerification(True, "ok", lookup.source)


def gate_check(
    script_path: Path,
    bundle: SidecarBundle,
    mode: AgentMode,
    catalog_dir: Path | None = None,
    git_hash: str = "",
    allow_stale: bool = False,
    enforce_stat005: bool = False,
    project_slug: str | None = None,
) -> GateResult:
    """Run the pre-registration gate. Returns GateResult with ok=True or structured error.

    `project_slug` is the caller's resolved project. The drift check never receives None:
    a caller that does not know its project gets the exact-path-only baseline (``""``).
    """
    from bathos.config import EnforcementConfigError
    from bathos.sidecar import is_in_enforced_dir

    try:
        enforced = is_in_enforced_dir(script_path)
    except EnforcementConfigError as e:
        # An invalid `.bth.toml [enforcement]` block fails CLOSED: we cannot tell whether this script is gated.
        payload = _gate_failure_payload(
            error_code=GateErrorCode.INTERNAL,
            phase="pre_execution",
            errors=[f"invalid project enforcement config: {e}"],
            agent_mode=mode,
            taxonomy_label="enforcement_config_invalid",
        )
        payload.resolution_hint = (
            "Fix [enforcement] in .bth.toml: 'dirs' must be a list of directory names or "
            'project-root-relative paths (e.g. "scripts/method")'
        )
        return GateResult(ok=False, mode=mode, bundle=bundle, error_payload=payload)
    if not enforced:
        # Ungated directory — always pass
        return GateResult(ok=True, mode=mode, bundle=bundle)

    if not bundle.found or bundle.path is None:
        payload = _gate_failure_payload(
            error_code=GateErrorCode.SIDECAR_MISSING,
            phase="pre_execution",
            errors=[f"No sidecar found: {script_path.stem}.bth.toml"],
            agent_mode=mode,
        )
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason="sidecar_missing",
            agent_mode=mode,
        )
        return GateResult(ok=False, mode=mode, bundle=bundle, error_payload=payload)

    sidecar = parse_sidecar(bundle.path)
    if catalog_dir is not None and bundle.path is not None:
        snapshot_sidecar_file(bundle.path, catalog_dir, sha256=bundle.sha256)
    # The prior-run lookup only decides exploration/calibration stages (see resolve_epistemic_class).
    needs_lookup = sidecar.stage_name_raw in ("exploration", "calibration")
    has_prior = needs_lookup and _stem_has_prior_runs(script_path, catalog_dir)
    from bathos.calibration_probe import _legacy_is_calibration_or_provenance_annotated
    from bathos.sidecar import SidecarKind, resolve_epistemic_class

    epistemic_cls = (
        resolve_epistemic_class(sidecar, stem_has_prior_runs=has_prior)
        if sidecar.kind == SidecarKind.EXPERIMENT
        else None
    )
    gate_ready = (
        epistemic_cls == "confirmatory"
        or sidecar.kind in (SidecarKind.BENCHMARK, SidecarKind.VALIDATION)
        or (epistemic_cls == "legacy" and _legacy_is_calibration_or_provenance_annotated(sidecar))
    )
    has_direction = getattr(sidecar, "direction", None) is not None
    try:
        from bathos.workspace import resolve_workspace

        ws_root = resolve_workspace(script_path.parent).fs_root
    except Exception:
        ws_root = script_path.parent

    validation = validate_sidecar(
        sidecar,
        sidecar_path=bundle.path,
        stem_has_prior_runs=has_prior,
        catalog_dir=catalog_dir,
        enforce_stat005=enforce_stat005,
        workspace_root=ws_root,
        gate_ready=gate_ready,
        direction_gate_ready=has_direction,
        strict_parity_regime=(epistemic_cls != "exploratory"),
    )
    # Warnings (e.g. migration-window missing sources) are surfaced but never deny the gate.
    for w in validation.warnings:
        logger.warning(f"sidecar warning for {script_path.name}: {w}")

    if not validation.ok:
        from bathos.errors import RESOLUTION_HINTS, BathosErrorCode

        is_direction_gate = any(
            e.field == "direction.headroom_waiver" and "Headroom gate blocked" in e.message
            for e in validation.errors
        )
        tax_label = ""
        res_hint: str | None = None
        if is_direction_gate:
            tax_label = BathosErrorCode.DIRECTION_HEADROOM_GATE.value
            res_hint = RESOLUTION_HINTS[BathosErrorCode.DIRECTION_HEADROOM_GATE]
        else:
            for err in validation.errors:
                ef = err.field or ""
                em = err.message or ""
                if (
                    "calibration_gate" in ef
                    or "calibration_uncertain" in ef
                    or "calibration_probe_run" in ef
                    or "calibration_" in em
                ):
                    mapped = BathosErrorCode.CALIBRATION_GATE_UNMET
                elif (
                    "coverage" in ef
                    or "power" in ef
                    or "coverage" in em.lower()
                    or "power" in em.lower()
                ):
                    mapped = BathosErrorCode.COVERAGE_VALIDATION_UNMET
                elif (
                    "threshold_convention" in ef
                    or "threshold_convention" in em
                    or ef.startswith("result_schema_meta")
                ):
                    mapped = BathosErrorCode.MEASURE_PROVENANCE_MISMATCH
                elif ef.startswith(("estimand", "nulls", "assumptions")):
                    mapped = BathosErrorCode.ESTIMAND_CONTRACT_INVALID
                else:
                    mapped = None
                if mapped is not None:
                    tax_label = mapped.value
                    res_hint = RESOLUTION_HINTS[mapped]
                    break

        payload = _gate_failure_payload(
            error_code=GateErrorCode.SIDECAR_INVALID,
            phase="pre_execution",
            errors=[f"[{e.field}] {e.message}" for e in validation.errors],
            agent_mode=mode,
            taxonomy_label=tax_label,
        )
        if res_hint is not None:
            payload.resolution_hint = res_hint
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason="direction_headroom_gate" if is_direction_gate else "sidecar_invalid",
            agent_mode=mode,
        )
        return GateResult(
            ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
        )

    # Reopen guard (Spec §4.4.C, AC-P2-05): if question_slug matches a settled finding, require reopen_reason
    if getattr(sidecar, "question_slug", ""):
        from bathos.findings import get_findings_dir, parse_finding_file, resolve_finding_status

        fdir = get_findings_dir()
        if fdir.exists():
            for p in fdir.glob("*.toml"):
                try:
                    f = parse_finding_file(p)
                    if f.question_slug == sidecar.question_slug:
                        act_status = resolve_finding_status(f, catalog_dir=catalog_dir)
                        if (
                            act_status == "settled"
                            and not getattr(sidecar, "reopen_reason", "").strip()
                        ):
                            from bathos.errors import RESOLUTION_HINTS, BathosErrorCode

                            payload = _gate_failure_payload(
                                error_code=GateErrorCode.SIDECAR_INVALID,
                                phase="pre_execution",
                                errors=[
                                    f"Question '{sidecar.question_slug}' is already settled: '{f.answer}'. "
                                    "Provide reopen_reason in [experiment] to proceed."
                                ],
                                agent_mode=mode,
                                taxonomy_label=BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED.value,
                            )
                            payload.resolution_hint = RESOLUTION_HINTS[
                                BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED
                            ]
                            return GateResult(
                                ok=False, mode=mode, bundle=bundle, error_payload=payload
                            )
                except Exception as exc:
                    logger.debug("Skipping unreadable finding file %s: %s", p, exc)

    # Stale-script gate: block in BOTH collaborative and autonomous mode, unlike the
    # autonomous-only checks below -- a human re-running a script with a known-wrong
    # default is exactly as dangerous as an agent doing so. Bypassable only via the
    # explicit --allow-stale flag, never implicitly by agent_mode.
    if sidecar.status and sidecar.status.stale and not allow_stale:
        payload = _gate_failure_payload(
            error_code=GateErrorCode.SCRIPT_STALE,
            phase="pre_execution",
            errors=[
                sidecar.status.stale_reason or "script marked stale in [status]",
                f"superseded_by={sidecar.status.superseded_by or '(unset)'}",
            ],
            agent_mode=mode,
        )
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason="script_stale",
            agent_mode=mode,
        )
        return GateResult(
            ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
        )

    # Sidecar drift (B2-04, AC-18): deny in autonomous mode, warn (non-blocking) in
    # collaborative mode — a human is presumed to have a reason for the edit, an
    # autonomous agent is not.
    drift_slug = project_slug if project_slug is not None else ""
    if catalog_dir and check_sidecar_drift(
        script_path, catalog_dir, bundle.sha256, project_slug=drift_slug
    ):
        if mode == "autonomous":
            payload = _gate_failure_payload(
                error_code=GateErrorCode.SIDECAR_HASH_MISMATCH,
                phase="pre_execution",
                errors=[f"Sidecar hash for {script_path.stem} differs from its first-run manifest"],
                agent_mode=mode,
            )
            event(
                "prereg.gate_deny",
                script_path=str(script_path),
                reason="sidecar_hash_mismatch",
                agent_mode=mode,
            )
            return GateResult(
                ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
            )
        logger.warning(
            f"Sidecar hash drift detected for {script_path}: differs from its first-run manifest"
        )
        event(
            "prereg.gate_warn",
            script_path=str(script_path),
            reason="sidecar_hash_mismatch",
            agent_mode=mode,
        )

    # [requires] / [budget] (spec 261016 B2): block at validation/ablation/production once enforcement
    # is active, otherwise warn. Runs in BOTH modes, like the stale check above.
    from bathos.requires_gate import _project_root, check_requires

    assert bundle.path is not None  # narrowed by `bundle.found` above
    try:
        requires_outcome = check_requires(
            sidecar,
            bundle.path,
            script_path=script_path,
            project_root=_project_root(bundle.path),
            enforce_stat005=enforce_stat005,
        )
    except EnforcementConfigError as e:
        # An invalid [gate] requires_enforce_after fails CLOSED, as an invalid [enforcement] does.
        payload = _gate_failure_payload(
            error_code=GateErrorCode.INTERNAL,
            phase="pre_execution",
            errors=[f"invalid project gate config: {e}"],
            agent_mode=mode,
            taxonomy_label="gate_config_invalid",
        )
        payload.resolution_hint = (
            'Fix [gate] requires_enforce_after in .bth.toml: a TOML date or a "YYYY-MM-DD" string'
        )
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason="gate_config_invalid",
            agent_mode=mode,
        )
        return GateResult(ok=False, mode=mode, bundle=bundle, error_payload=payload)
    if requires_outcome.status == "block":
        assert requires_outcome.error_code is not None
        code = requires_outcome.error_code
        payload = _gate_failure_payload(
            error_code=code,
            phase="pre_execution",
            errors=requires_outcome.errors,
            agent_mode=mode,
            taxonomy_label=code.value,
        )
        payload.resolution_hint = requires_outcome.hint
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason=code.value,
            agent_mode=mode,
        )
        return GateResult(
            ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
        )
    if requires_outcome.status == "warn":
        for w in requires_outcome.errors:
            logger.warning(f"requires gate warning for {script_path.name}: {w}")
        event(
            "prereg.requires_warn",
            script_path=str(script_path),
            reason=requires_outcome.error_code.value
            if requires_outcome.error_code
            else "jax_without_requires",
            agent_mode=mode,
        )
    waiver_reason = requires_outcome.waiver_reason

    # Autonomous mode: enforce first-of-kind
    if (
        mode == "autonomous"
        and catalog_dir
        and git_hash
        and not check_first_of_kind(script_path, catalog_dir, git_hash)
    ):
        payload = _gate_failure_payload(
            error_code=GateErrorCode.NOT_FIRST_OF_KIND,
            phase="pre_execution",
            errors=[
                "Script has prior runs — autonomous sidecar generation disallowed for iterated scripts"
            ],
            agent_mode=mode,
        )
        event(
            "prereg.gate_deny",
            script_path=str(script_path),
            reason="not_first_of_kind",
            agent_mode=mode,
        )
        return GateResult(
            ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
        )

    # Adversarial check enforcement (required for all non-residual outcomes in autonomous mode)
    if mode == "autonomous":
        missing_adversarial = [
            label
            for label, outcome in sidecar.outcomes.items()
            if not getattr(outcome, "is_residual", False) and outcome.adversarial_check is None
        ]
        if missing_adversarial:
            payload = _gate_failure_payload(
                error_code=GateErrorCode.ADVERSARIAL_CHECK_MISSING,
                phase="pre_execution",
                errors=[
                    f"outcomes.{label}.adversarial_check is missing"
                    for label in missing_adversarial
                ],
                agent_mode=mode,
            )
            event(
                "prereg.gate_deny",
                script_path=str(script_path),
                reason="adversarial_check_missing",
                agent_mode=mode,
            )
            return GateResult(
                ok=False, mode=mode, bundle=bundle, validation=validation, error_payload=payload
            )

    event(
        "prereg.gate_pass",
        script_path=str(script_path),
        sidecar_sha256=bundle.sha256,
        agent_mode=mode,
    )
    return GateResult(
        ok=True, mode=mode, bundle=bundle, validation=validation, waiver_reason=waiver_reason
    )
