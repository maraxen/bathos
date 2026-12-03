from __future__ import annotations

import json
import shlex
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from bathos.runtime_info import PARITY_CAPABILITIES, PARITY_RING, get_bathos_identity

if TYPE_CHECKING:
    from bathos.config import ProjectConfig


@dataclass
class ClusterConfig:
    remote: str
    preset: str
    project: str


def resolve_cluster_config(
    config: ProjectConfig,
    sidecar_data: dict | None = None,
    cli_remote: str | None = None,
    cli_preset: str | None = None,
    cli_project: str | None = None,
) -> ClusterConfig:
    """Resolve cluster config from sidecar, project config, and CLI flags.

    Resolution order (highest wins):
    1. CLI flags (cli_remote, cli_preset, cli_project)
    2. Sidecar data (sidecar_data["cluster"])
    3. Project config (config.slurm)

    Raises ValueError if remote or preset are empty after resolution.
    Defaults project to config.slug if not specified.
    """
    # Start with project config
    slurm_dict = config.slurm or {}
    remote = slurm_dict.get("remote", "")
    preset = slurm_dict.get("preset", "")
    project = slurm_dict.get("project", config.slug)

    # Layer in sidecar data
    if sidecar_data:
        cluster_section = sidecar_data.get("cluster", {})
        if cluster_section.get("remote"):
            remote = cluster_section["remote"]
        if cluster_section.get("preset"):
            preset = cluster_section["preset"]
        if cluster_section.get("project"):
            project = cluster_section["project"]

    # Layer in CLI flags (highest priority)
    if cli_remote:
        remote = cli_remote
    if cli_preset:
        preset = cli_preset
    if cli_project:
        project = cli_project

    # Validate required fields
    if not remote:
        raise ValueError(
            "cluster remote not specified. Set via [cluster].remote in .bth.toml sidecar, "
            "[slurm].remote in .bth/config.toml, or --cli-remote flag."
        )
    if not preset:
        raise ValueError(
            "cluster preset not specified. Set via [cluster].preset in .bth.toml sidecar, "
            "[slurm].preset in .bth/config.toml, or --cli-preset flag."
        )

    return ClusterConfig(remote=remote, preset=preset, project=project)


def _portable_submit_sidecar(sidecar: str, project_root: Path | None) -> str:
    """Relativize sidecar path against project_root when inside it so remote SLURM jobs resolve it."""
    p = Path(sidecar)
    if project_root is not None:
        try:
            root_res = project_root.resolve()
            p_res = (p if p.is_absolute() else (root_res / p)).resolve()
            return p_res.relative_to(root_res).as_posix()
        except ValueError:
            pass
    return str(sidecar)


def _inject_sidecar_for_bth_run(tokens: list[str], sidecar_arg: str) -> list[str]:
    """Forward ``--sidecar <path>`` to an inner ``bth run`` command when not already specified."""
    if not tokens:
        return tokens
    run_idx: int | None = None
    for i, tok in enumerate(tokens):
        if Path(tok).name == "bth" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            run_idx = i + 1
            break
        if (
            i + 2 < len(tokens)
            and Path(tok).name in ("python", "python3")
            and tokens[i + 1] == "-m"
            and tokens[i + 2] == "bathos"
            and i + 3 < len(tokens)
            and tokens[i + 3] == "run"
        ):
            run_idx = i + 3
            break
    if run_idx is None:
        return tokens

    # Scan bth run's own options (before a `--` passthrough marker or positional script)
    # to avoid duplicating an explicit --sidecar or overriding --no-sidecar.
    j = run_idx + 1
    while j < len(tokens):
        t = tokens[j]
        if t == "--":
            break
        if t in ("--sidecar", "--no-sidecar") or t.startswith("--sidecar="):
            return tokens
        j += 1

    return [*tokens[: run_idx + 1], "--sidecar", sidecar_arg, *tokens[run_idx + 1 :]]


def _is_python_token(token: str) -> bool:
    name = Path(token).name
    return name == "python" or name == "python3" or name.startswith("python3.")


def _derive_probe_exe_tokens(tokens: list[str], *, is_single_string: bool) -> list[str]:
    """Derive probe executable from leading ``bth`` (or ``.../bth``) or ``<python> -m bathos``."""
    lead = tokens
    if is_single_string and tokens:
        lx = shlex.shlex(tokens[0], posix=True, punctuation_chars=";&|")
        lx.whitespace_split = True
        try:
            lead = list(lx)
        except ValueError:
            lead = tokens[0].split()
    if lead:
        if Path(lead[0]).name == "bth":
            return [lead[0]]
        if len(lead) >= 3 and _is_python_token(lead[0]) and lead[1] == "-m" and lead[2] == "bathos":
            return lead[:3]
    return ["bth"]


def _resolve_parity_probe_requirements(
    *,
    sidecar: str | None,
    project_root: Path | None,
    require_parity_ring: int | None,
    require_capabilities: Sequence[str] | None,
    require_commit: str | None,
) -> tuple[int, tuple[str, ...], str | None] | None:
    """Return ``(ring, capabilities, commit)`` when a parity-bound probe is required, else None."""
    if (
        require_parity_ring is not None
        or require_capabilities is not None
        or require_commit is not None
    ):
        ring = PARITY_RING if require_parity_ring is None else require_parity_ring
        caps = PARITY_CAPABILITIES if require_capabilities is None else tuple(require_capabilities)
        return ring, caps, require_commit

    if not sidecar:
        return None
    p = Path(sidecar)
    if not p.is_absolute() and project_root is not None:
        p = project_root / p
    if not p.is_file():
        return None
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    parity = raw.get("parity")
    if not isinstance(parity, dict):
        return None
    raw_record = parity.get("record")
    if not isinstance(raw_record, str) or not raw_record.strip():
        return None
    raw_ring = parity.get("min_parity_ring")
    ring = (
        raw_ring
        if isinstance(raw_ring, int) and not isinstance(raw_ring, bool) and raw_ring >= 0
        else PARITY_RING
    )
    raw_caps = parity.get("required_capabilities")
    caps = (
        tuple(c.strip() for c in raw_caps)
        if isinstance(raw_caps, list) and raw_caps and all(isinstance(c, str) and c.strip() for c in raw_caps)
        else PARITY_CAPABILITIES
    )
    commit = get_bathos_identity().commit
    return ring, caps, commit


def build_submit_command(
    command: list[str],
    *,
    env_pairs: list[str] | None = None,
    sidecar: str | None = None,
    project_root: Path | None = None,
    require_parity_ring: int | None = None,
    require_capabilities: Sequence[str] | None = None,
    require_commit: str | None = None,
) -> str:
    """Build the shell command string passed to ``myxcel submit-job --command``.

    Preserves single-string shell commands verbatim, safely quotes multi-token
    commands, prepends log-mode env vars when provided, forwards an explicit
    ``--sidecar`` into an inner ``bth run`` invocation, and prepends a fail-fast
    ``bth capability-probe`` gate when submitting a parity-bound job (#6928).
    """
    tokens = list(command)
    if sidecar:
        portable = _portable_submit_sidecar(sidecar, project_root)
        tokens = _inject_sidecar_for_bth_run(tokens, portable)

    is_single_string = len(tokens) == 1 and any(
        ch in tokens[0] for ch in (" ", "\t", "\n", ";", "&", "|")
    )
    body = tokens[0] if is_single_string else shlex.join(tokens)

    probe_req = _resolve_parity_probe_requirements(
        sidecar=sidecar,
        project_root=project_root,
        require_parity_ring=require_parity_ring,
        require_capabilities=require_capabilities,
        require_commit=require_commit,
    )
    if probe_req is None:
        if env_pairs:
            return "env " + " ".join(env_pairs) + (" " + body if body else "")
        return body

    ring, caps, commit = probe_req
    probe_exe = _derive_probe_exe_tokens(tokens, is_single_string=is_single_string)
    probe_tokens = [
        *probe_exe,
        "capability-probe",
        "--require-parity-ring",
        str(ring),
    ]
    if caps:
        probe_tokens.extend(["--require-capabilities", ",".join(caps)])
    if commit:
        probe_tokens.extend(["--require-commit", commit])
    probe_cmd = shlex.join(probe_tokens)

    if is_single_string:
        if env_pairs:
            return f"{probe_cmd} && {{\nexport {' '.join(env_pairs)};\n{body}\n}}"
        return f"{probe_cmd} && {{\n{body}\n}}"

    if env_pairs:
        env_prefix = "env " + " ".join(env_pairs)
        return f"{probe_cmd} && {env_prefix}" + (f" {body}" if body else "")
    return f"{probe_cmd} && {body}" if body else probe_cmd


def _parse_myxcel_json(result, what: str, *, hint: str = "") -> dict:
    """Parse a myxcel subprocess's JSON stdout, converting empty/invalid output into a
    RuntimeError (debt #2228) -- callers (e.g. `bth submit --wait`) catch RuntimeError,
    but not json.JSONDecodeError, so a bare json.loads crashed them with a traceback."""
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if not stdout:
        msg = f"{what} produced empty stdout (expected JSON)."
    else:
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as e:
            msg = f"{what} produced invalid JSON ({e}): {stdout[:200]!r}"
    if stderr:
        msg += f" stderr: {stderr[:500]}"
    if hint:
        msg += f" {hint}"
    raise RuntimeError(msg)


def push_project(remote: str, project: str) -> None:
    """Run `myxcel push <remote> <project> --apply --yes`.

    `myxcel push` (there is no `push-project` subcommand -- #1951/#1947) is
    dry-run by default; `--apply` is required to actually transfer anything,
    and `--yes` auto-confirms the interactive preflight prompt that would
    otherwise block forever on this subprocess's closed stdin.
    """
    result = subprocess.run(
        ["myxcel", "push", remote, project, "--apply", "--yes"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)


def submit_job(
    remote: str,
    project: str,
    preset: str,
    command: str,
    *,
    job_name: str = "",
    array: str = "",
    dependency: str = "",
    sbatch_args: list[str] | None = None,
) -> dict:
    """Run `myxcel submit-job --json <remote> <project> --preset <preset> --command <command> ...`
    Returns parsed JSON dict with keys: slurm_job_id, script_path, preset_used, job_name."""
    argv = [
        "myxcel",
        "submit-job",
        "--json",
        remote,
        project,
        "--preset",
        preset,
        "--command",
        command,
    ]

    if job_name:
        argv.extend(["--job-name", job_name])
    if array:
        argv.extend(["--array", array])
    if dependency:
        argv.extend(["--dependency", dependency])
    if sbatch_args:
        argv.extend(sbatch_args)

    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)

    return _parse_myxcel_json(result, "myxcel submit-job")


def job_wait(remote: str, slurm_job_id: str, timeout: int = 3600) -> dict:
    """Run `myxcel job-wait --json <remote> <slurm_job_id> --timeout <timeout>`
    Returns parsed JSON dict. Raises RuntimeError on subprocess failure."""
    result = subprocess.run(
        ["myxcel", "job-wait", "--json", remote, slurm_job_id, "--timeout", str(timeout)],
        capture_output=True,
        text=True,
        timeout=7200,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)

    return _parse_myxcel_json(
        result,
        f"myxcel job-wait for job {slurm_job_id}",
        hint=(
            f"The job may still be running; check it with the myxcel job_status "
            f"monitor (remote {remote}) rather than assuming failure."
        ),
    )


def pull_project(remote: str, project: str) -> None:
    """Run `myxcel pull <remote> <project>`.

    There is no `pull-project` subcommand (#1951/#1947); `myxcel pull` is the
    real one. Unlike `push`, `pull` actually transfers by default (no
    `--apply` gate) and never prompts interactively, so no extra flags are
    needed here.
    """
    result = subprocess.run(
        ["myxcel", "pull", remote, project],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)


class MyxcelCapabilityGapError(RuntimeError):
    """Raised when a bathos call needs a myxcel capability that the installed
    `myxcel` CLI/API does not currently expose. Not a transient failure --
    retrying will not help; the gap has to be closed in myxcel itself (see
    `pull_path`'s docstring).

    ``error_code`` is the JSON error code a command reports for it (output tiering,
    spec 261023 section 6.1 step 1)."""

    error_code = "myxcel_capability_gap"


# How an installed myxcel that predates `pull-path` rejects it. typer-era
# myxcel: "No such command 'pull-path'." (exit 2). cyclopts-era myxcel
# (myxcel #30 onward): "Unused Tokens: ['pull-path', ...]" (exit 2), observed
# 261012 on myxcel main 9e14d3a.
_UNKNOWN_SUBCOMMAND_MARKERS = ("no such command", "unused tokens: ['pull-path'")


def _is_unknown_subcommand(stderr: str | None) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in _UNKNOWN_SUBCOMMAND_MARKERS)


def pull_path(remote: str, remote_path: str, local_dest: str) -> None:
    """Pull an arbitrary remote directory to an explicit local destination via
    `myxcel pull-path <remote> <remote_path> --dest <local_dest>`.

    Needed for the cluster run-log pull (spec "Cluster"): the source
    directories (`<remote root>/.bth/log/`, `~/.bth/log/fallback/<slug>/`,
    `~/.bth/log-mirror/<project_id>/`) are not addressable through
    `pull_project`'s project-name mapping, and CLAUDE.md ("Bathos Sync
    Delegates to Myxcel") requires the myxcel boundary here rather than a
    direct rsync call. The myxcel subcommand is backlog #5880.

    Contract (agreed with myxcel): exit 0 only on success (returns None);
    non-zero on refusal, error, or timeout, with the reason on stderr.

    `remote` is the myxcel PROFILE name (e.g. "engaging", "titanix"), not an
    ssh host string. `sync.pull_cluster_log` passes `remote_config["host"]`,
    which equals the profile name in every current .bth.toml; that coupling
    is noted at the call site.

    `local_dest` must already exist -- this wrapper does not create it.

    Gap detection: if the installed myxcel predates `pull-path`, it prints
    "No such command" (typer era) or "Unused Tokens: ['pull-path', ...]"
    (cyclopts era) on stderr and this raises
    `MyxcelCapabilityGapError` (a `RuntimeError` subclass; retrying will not
    help, myxcel must be upgraded). To verify an installed myxcel, grep its
    package for `def pull_path` in `rsync.py`
    (`~/.local/share/uv/tools/myxcel/lib/python*/site-packages/myxcel/rsync.py`).
    Any other non-zero exit raises `RuntimeError(stderr)`, like `pull_project`.
    A subprocess timeout is re-raised as a `RuntimeError` with a clear message.

    Callers in the best-effort cluster-log pull path
    (`bathos.sync.pull_cluster_log`) catch `Exception` per sub-path and record
    the failure, so one unavailable sub-path does not abort the others.
    """
    try:
        result = subprocess.run(
            ["myxcel", "pull-path", remote, remote_path, "--dest", local_dest],
            capture_output=True,
            text=True,
            timeout=900,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"myxcel pull-path {remote}:{remote_path} -> {local_dest} timed out after 900s"
        ) from exc
    if result.returncode != 0:
        if _is_unknown_subcommand(result.stderr):
            raise MyxcelCapabilityGapError(
                "the installed myxcel predates `pull-path` (myxcel backlog #5880); "
                f"cannot pull {remote}:{remote_path!r} to {local_dest!r}. Upgrade myxcel. "
                "To verify the installed package, grep its rsync.py for `def pull_path` "
                "(~/.local/share/uv/tools/myxcel/lib/python*/site-packages/myxcel/rsync.py)."
            )
        raise RuntimeError(result.stderr)
