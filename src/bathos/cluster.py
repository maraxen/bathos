from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bathos.remote_exec import run_bounded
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


def _find_bth_run_idx(tokens: list[str]) -> int | None:
    if not tokens:
        return None
    if len(tokens) == 1 and any(ch in tokens[0] for ch in (" ", "\t", "\n", ";", "&", "|")):
        return None
    for i, tok in enumerate(tokens):
        if Path(tok).name == "bth" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            return i + 1
        if (
            i + 2 < len(tokens)
            and Path(tok).name in ("python", "python3")
            and tokens[i + 1] == "-m"
            and tokens[i + 2] == "bathos"
            and i + 3 < len(tokens)
            and tokens[i + 3] == "run"
        ):
            return i + 3
    return None


def _inject_sidecar_for_bth_run(tokens: list[str], sidecar_arg: str) -> list[str]:
    """Forward ``--sidecar <arg>`` into an inner ``bth run`` command when not already given."""
    run_idx = _find_bth_run_idx(tokens)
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


def _inject_pristine_for_bth_run(tokens: list[str]) -> list[str]:
    """Forward ``--bth-pristine`` into an inner ``bth run`` command when not already given."""
    run_idx = _find_bth_run_idx(tokens)
    if run_idx is None:
        return tokens
    j = run_idx + 1
    while j < len(tokens):
        t = tokens[j]
        if t == "--":
            break
        if t in ("--bth-pristine", "--no-bth-pristine"):
            return tokens
        j += 1
    return [*tokens[: run_idx + 1], "--bth-pristine", *tokens[run_idx + 1 :]]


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
        if isinstance(raw_caps, list)
        and raw_caps
        and all(isinstance(c, str) and c.strip() for c in raw_caps)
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
    pristine: bool = False,
    attestation: str | None = None,
) -> str:
    """Build the shell command string passed to ``myxcel submit-job --command``.

    Preserves single-string shell commands verbatim, safely quotes multi-token
    commands, prepends log-mode env vars when provided, forwards an explicit
    ``--sidecar`` into an inner ``bth run`` invocation, and prepends a fail-fast
    ``bth capability-probe`` gate when submitting a parity-bound job (#6928).

    ``attestation`` (#4272) prefixes ``export BTH_PUSHED_ATTESTATION=...;`` so the node can skip
    its own pushed check for an entry whose bytes the submit side already checked.
    """
    if attestation:
        inner = build_submit_command(
            command,
            env_pairs=env_pairs,
            sidecar=sidecar,
            project_root=project_root,
            require_parity_ring=require_parity_ring,
            require_capabilities=require_capabilities,
            require_commit=require_commit,
            pristine=pristine,
        )
        return f"export BTH_PUSHED_ATTESTATION={shlex.quote(attestation)};\n{inner}"
    tokens = list(command)
    if sidecar:
        portable = _portable_submit_sidecar(sidecar, project_root)
        tokens = _inject_sidecar_for_bth_run(tokens, portable)
    if pristine:
        tokens = _inject_pristine_for_bth_run(tokens)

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


_TRANSFER_TIMEOUT_S = 900  # as for `pull_path`
_SUBMIT_TIMEOUT_S = 120
_RESUME_HINT = "Files already copied are kept; run the command again to continue."


def push_project(remote: str, project: str) -> None:
    """Run `myxcel push <remote> <project> --apply --yes`.

    `myxcel push` (there is no `push-project` subcommand -- #1951/#1947) is
    dry-run by default; `--apply` is required to actually transfer anything,
    and `--yes` auto-confirms the interactive preflight prompt that would
    otherwise block forever on this subprocess's closed stdin.
    """
    result = run_bounded(
        ["myxcel", "push", remote, project, "--apply", "--yes"],
        timeout=_TRANSFER_TIMEOUT_S,
        what=f"myxcel push {remote} {project}",
        hint=_RESUME_HINT,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)


def default_job_name(command: list[str]) -> str:
    """Base name of the command's first word, in characters an `#SBATCH --job-name=` line accepts.

    A command quoted as one string is a single list item, so only its first word is used."""
    words = command[0].split() if command else []
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", words[0].rstrip("/").split("/")[-1]) if words else ""
    return name.strip("-") or "bth-submit"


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

    result = run_bounded(
        argv,
        timeout=_SUBMIT_TIMEOUT_S,
        what=f"myxcel submit-job {remote} {project}",
        hint=(
            "The job may already be submitted: look at `squeue` there before you submit again."
        ),
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)

    return _parse_myxcel_json(result, "myxcel submit-job")


def job_wait(remote: str, slurm_job_id: str, timeout: int = 3600) -> dict:
    """Run `myxcel job-wait --json <remote> <slurm_job_id> --timeout <timeout>`
    Returns parsed JSON dict. Raises RuntimeError on subprocess failure."""
    result = run_bounded(
        ["myxcel", "job-wait", "--json", remote, slurm_job_id, "--timeout", str(timeout)],
        timeout=max(7200, timeout + 60),
        what=f"myxcel job-wait for job {slurm_job_id}",
        hint=f"The job may still be running: check `myxcel job-status {remote} {slurm_job_id}`.",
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
    result = run_bounded(
        ["myxcel", "pull", remote, project],
        timeout=_TRANSFER_TIMEOUT_S,
        what=f"myxcel pull {remote} {project}",
        hint=_RESUME_HINT,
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


@dataclass(frozen=True)
class SubmitEnvSnapshot:
    """Submit-time environment snapshot captured alongside ``bth submit``."""

    blob: dict[str, Any]
    blob_sha256: str
    completeness: str
    storage: str
    inline_json: str | None
    pool_critical: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class SubmitRunEnvComparison:
    """Comparison between submit-time and remote run-time pool-critical env fields."""

    run_id: str
    slurm_job_id: str
    matched: bool
    comparable: bool
    mismatches: list[dict[str, Any]]
    submit_sha256: str | None
    run_sha256: str | None
    summary: str


def _unwrap_command_for_probe(command: Sequence[str] | str) -> list[str]:
    """Extract the inner command argv from a ``bth submit`` command for env probing."""
    if isinstance(command, str):
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
    else:
        tokens = list(command)
    if not tokens:
        return [sys.executable, "-m", "site"]

    run_idx: int | None = None
    if Path(tokens[0]).name == "bth" and len(tokens) >= 2 and tokens[1] == "run":
        run_idx = 1
    elif (
        len(tokens) >= 4
        and _is_python_token(tokens[0])
        and tokens[1] == "-m"
        and tokens[2] == "bathos"
        and tokens[3] == "run"
    ):
        run_idx = 3

    if run_idx is not None:
        inner = tokens[run_idx + 1 :]
        if "--" in inner:
            inner = inner[inner.index("--") + 1 :]
        else:
            value_flags = {
                "--sidecar",
                "--tags",
                "--tag",
                "--derived-from",
                "--output-paths",
                "--campaign",
                "--deciding-check-for",
                "--from-observation",
                "--seed",
            }
            i = 0
            while i < len(inner):
                tok = inner[i]
                if tok in value_flags:
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                break
            inner = inner[i:]
        if inner:
            tokens = inner

    return tokens


def extract_pool_critical_fields(blob: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Extract static pool-critical fields from an ``env_blob/1`` mapping."""
    from bathos.env_capture import POOL_CRITICAL_STATIC

    if not isinstance(blob, Mapping):
        return {}
    groups = blob.get("groups") if isinstance(blob.get("groups"), Mapping) else blob
    if not isinstance(groups, Mapping):
        return {}
    extracted: dict[str, dict[str, Any]] = {}
    for dotted in POOL_CRITICAL_STATIC:
        group, _, key = dotted.partition(".")
        grp_obj = groups.get(group)
        if not isinstance(grp_obj, Mapping):
            continue
        entry = grp_obj.get(key)
        if isinstance(entry, Mapping):
            extracted[dotted] = {
                "status": entry.get("status"),
                "value": entry.get("value"),
            }
        elif entry is not None:
            extracted[dotted] = {"status": "captured", "value": entry}
    return extracted


def capture_submit_env_snapshot(
    command: Sequence[str] | str,
    *,
    cwd: Path,
    sidecar_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    git: Any = None,
) -> SubmitEnvSnapshot:
    """Capture a submit-time environment snapshot for ``bth submit`` (WP12b)."""
    from bathos.env_capture import capture_env
    from bathos.git import capture_run_git_state

    probe_argv = _unwrap_command_for_probe(command)
    eff_git = git if git is not None else capture_run_git_state(None, cwd)
    cap = capture_env(
        argv=probe_argv,
        cwd=cwd,
        git=eff_git,
        lock_sha256=None,
        sidecar_path=sidecar_path,
        environ=environ,
        allow_off=False,
    )
    assert cap is not None
    return SubmitEnvSnapshot(
        blob=cap.blob,
        blob_sha256=cap.blob_sha256,
        completeness=cap.completeness,
        storage=cap.storage,
        inline_json=cap.inline_json,
        pool_critical=extract_pool_critical_fields(cap.blob),
    )


def compare_submit_run_env(
    submit_blob: Mapping[str, Any] | None,
    run_blob: Mapping[str, Any] | None,
    *,
    run_id: str = "",
    slurm_job_id: str = "",
    submit_sha256: str | None = None,
    run_sha256: str | None = None,
) -> SubmitRunEnvComparison:
    """Compare submit-time and run-time pool-critical fields, flagging any mismatch."""
    from bathos.env_capture import POOL_CRITICAL_STATIC

    if not isinstance(submit_blob, Mapping) or not isinstance(run_blob, Mapping):
        missing = []
        if not isinstance(submit_blob, Mapping):
            missing.append("submit_env_blob")
        if not isinstance(run_blob, Mapping):
            missing.append("run_env_blob")
        return SubmitRunEnvComparison(
            run_id=run_id,
            slurm_job_id=slurm_job_id,
            matched=False,
            comparable=False,
            mismatches=[{"field": m, "reason": "missing_env_blob"} for m in missing],
            submit_sha256=submit_sha256,
            run_sha256=run_sha256,
            summary=f"cannot compare submit/run env ({', '.join(missing)} missing)",
        )

    s_fields = extract_pool_critical_fields(submit_blob)
    r_fields = extract_pool_critical_fields(run_blob)
    mismatches: list[dict[str, Any]] = []
    for dotted in POOL_CRITICAL_STATIC:
        s_entry = s_fields.get(dotted)
        r_entry = r_fields.get(dotted)
        s_status = s_entry.get("status") if isinstance(s_entry, Mapping) else None
        r_status = r_entry.get("status") if isinstance(r_entry, Mapping) else None
        s_val = s_entry.get("value") if isinstance(s_entry, Mapping) else None
        r_val = r_entry.get("value") if isinstance(r_entry, Mapping) else None
        if s_status != r_status or s_val != r_val:
            mismatches.append(
                {
                    "field": dotted,
                    "submit_status": s_status,
                    "submit_value": s_val,
                    "run_status": r_status,
                    "run_value": r_val,
                }
            )

    matched = len(mismatches) == 0
    if matched:
        summary = "submit and run pool-critical environment fields match"
    else:
        names = ", ".join(m["field"] for m in mismatches)
        summary = f"submit/run pool-critical environment mismatch on: {names}"
    return SubmitRunEnvComparison(
        run_id=run_id,
        slurm_job_id=slurm_job_id,
        matched=matched,
        comparable=True,
        mismatches=mismatches,
        submit_sha256=submit_sha256,
        run_sha256=run_sha256,
        summary=summary,
    )


def _load_blob_json(
    *,
    inline_json: str | None,
    blob_sha256: str | None,
    store_root: Path | None,
    environ: Mapping[str, str] | None,
) -> Mapping[str, Any] | None:
    if isinstance(inline_json, str) and inline_json.strip():
        try:
            parsed = json.loads(inline_json)
            if isinstance(parsed, Mapping):
                return parsed
        except (ValueError, TypeError):
            pass
    if isinstance(blob_sha256, str) and len(blob_sha256.strip()) == 64:
        from bathos.parity.store import ParityStore, resolve_parity_store

        target_root = store_root
        if target_root is None:
            with contextlib.suppress(Exception):
                res = resolve_parity_store(
                    start_dir=Path.cwd(), env=dict(os.environ if environ is None else environ)
                )
                target_root = res.path
        if target_root is not None:
            with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                raw = ParityStore(target_root).get_bytes(blob_sha256.strip().lower())
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, Mapping):
                    return parsed
    return None


def _lookup_submit_records(catalog_dir: Path) -> list[dict[str, Any]]:
    """Read submit provenance records from index.db or submits/*.parquet."""
    from bathos.index import read_submit_records

    rows = read_submit_records(catalog_dir)
    if rows:
        return rows

    submits_dir = catalog_dir / "submits"
    if not submits_dir.is_dir():
        return rows
    import pyarrow.parquet as pq

    for pq_file in sorted(submits_dir.rglob("*.parquet")):
        if pq_file.name.endswith(".tmp") or pq_file.name.endswith(".tmp.parquet"):
            continue
        with contextlib.suppress(Exception):
            tbl = pq.read_table(str(pq_file))
            d = tbl.to_pydict()
            n = tbl.num_rows
            for i in range(n):
                jid = (d.get("slurm_job_id", [None] * n)[i] or "") or (
                    d.get("myxcel_job_id", [None] * n)[i] or ""
                )
                rows.append(
                    {
                        "slurm_job_id": jid,
                        "submit_env_blob_sha256": d.get("submit_env_blob_sha256", [None] * n)[i],
                        "submit_env_blob_inline": d.get("submit_env_blob_inline", [None] * n)[i],
                        "submitted_at": str(d.get("submitted_at", [""] * n)[i] or ""),
                    }
                )
    return rows


def compare_submitted_job_env(
    catalog_dir: Path,
    slurm_job_id: str,
    *,
    store_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[SubmitRunEnvComparison]:
    """Compare a submitted job's submit-time env snapshot against synced runs with *slurm_job_id*."""
    from bathos.catalog import read_runs

    if not slurm_job_id:
        return []
    submits = [
        r
        for r in _lookup_submit_records(catalog_dir)
        if r.get("slurm_job_id") == slurm_job_id
        and (r.get("submit_env_blob_sha256") or r.get("submit_env_blob_inline"))
    ]
    if not submits:
        return []
    submits.sort(key=lambda r: str(r.get("submitted_at") or ""))
    sub = submits[-1]
    submit_sha = sub.get("submit_env_blob_sha256")
    submit_blob = _load_blob_json(
        inline_json=sub.get("submit_env_blob_inline"),
        blob_sha256=submit_sha,
        store_root=store_root,
        environ=environ,
    )
    runs = [r for r in read_runs(catalog_dir) if r.slurm_job_id == slurm_job_id]
    results: list[SubmitRunEnvComparison] = []
    for run in runs:
        run_blob = _load_blob_json(
            inline_json=run.env_blob_inline,
            blob_sha256=run.env_blob_sha256,
            store_root=store_root,
            environ=environ,
        )
        results.append(
            compare_submit_run_env(
                submit_blob,
                run_blob,
                run_id=run.id,
                slurm_job_id=slurm_job_id,
                submit_sha256=submit_sha,
                run_sha256=run.env_blob_sha256,
            )
        )
    return results


def compare_synced_runs_env(
    catalog_dir: Path,
    *,
    slurm_job_ids: Sequence[str] | None = None,
    store_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[SubmitRunEnvComparison]:
    """Inspect synced runs with ``slurm_job_id`` against their submit-time env snapshots."""
    from bathos.catalog import read_runs

    target_ids = set(slurm_job_ids) if slurm_job_ids is not None else None
    submits_by_job = {
        str(r["slurm_job_id"]): r
        for r in _lookup_submit_records(catalog_dir)
        if r.get("slurm_job_id")
        and (r.get("submit_env_blob_sha256") or r.get("submit_env_blob_inline"))
    }
    if not submits_by_job:
        return []
    comparisons: list[SubmitRunEnvComparison] = []
    for run in read_runs(catalog_dir):
        jid = run.slurm_job_id
        if not jid or jid not in submits_by_job:
            continue
        if target_ids is not None and jid not in target_ids:
            continue
        sub = submits_by_job[jid]
        submit_sha = sub.get("submit_env_blob_sha256")
        submit_blob = _load_blob_json(
            inline_json=sub.get("submit_env_blob_inline"),
            blob_sha256=submit_sha,
            store_root=store_root,
            environ=environ,
        )
        run_blob = _load_blob_json(
            inline_json=run.env_blob_inline,
            blob_sha256=run.env_blob_sha256,
            store_root=store_root,
            environ=environ,
        )
        comparisons.append(
            compare_submit_run_env(
                submit_blob,
                run_blob,
                run_id=run.id,
                slurm_job_id=jid,
                submit_sha256=submit_sha,
                run_sha256=run.env_blob_sha256,
            )
        )
    return comparisons
