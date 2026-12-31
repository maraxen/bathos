"""Option D: Remote launch registration & push-back (`bth run --bth-on-remote <remote>`).

Implements spec 261125 (§7, AC-12, NC-7, NC-10):
- Resolves `[remotes.<name>]` (`host`, `remote_root`) from `.bth.toml`.
- Enforces Option E declared outputs locally BEFORE any SSH subprocess call.
- Mints `run_id = str(uuid7())` locally and emits `run.remote_dispatched` (log mode
  or legacy cool fragment) so `bth show`/`bth list` show `status="running"`,
  `hostname=host`, and `bth reap` protects it via `remote_host_skipped`.
- Runs remote preflight over SSH (`ssh -o BatchMode=yes`), discovering remote `bth`,
  checking remote `~/.bth/catalog/cutover.json` (never setting `BTH_LOG_MODE=1` on
  non-SLURM remote hosts), resolving `remote_worktree`, and optionally pushing local
  HEAD via `git bundle`.
- Executes remote `bth run` with `BTH_REMOTE_LAUNCH=1`, `BTH_RUN_ID=<run_id>`, and
  `BTH_PROJECT_SLUG=<slug>`.
- On remote exit (0 or non-zero), exports `~/.bth/tmp/<run_id>.bthbundle`, pulls via
  `bathos.cluster.pull_path()`, cleans remote tmp best-effort, and imports via
  `import_run_bundle(..., import_method="remote_launch")` + `run_ingest(cat_dir)`.
- On dropped SSH or push-back failure, leaves the local `run.remote_dispatched` stub
  intact and raises `RemoteLaunchError` naming `bth sync --pull --remote-name <remote> --run <run_id>`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from bathos.catalog import write_run
from bathos.cluster import pull_path
from bathos.config import default_catalog_dir, find_project_config, load_project_config
from bathos.errors import RemoteLaunchError, RemoteOutputsUndeclaredError, UnpushedRunCodeError
from bathos.git import capture_run_git_state
from bathos.prereg import SidecarBundle, resolve_sidecar
from bathos.remote_exec import (
    LOGIN_NODE_EXIT,
    REMOTE_TIMEOUT_EXIT,
    remote_command,
    run_bounded,
)
from bathos.run_bundle import import_run_bundle
from bathos.runlog.emit import (
    RunNotLaunchedError,
    current_mode,
    emit_or_legacy,
    run_event_data,
    unit_of_work,
)
from bathos.runlog.envelope import uuid7
from bathos.runlog.fold_runs import fold_run
from bathos.runlog.ingest import run_ingest
from bathos.runlog.mode import is_log_mode
from bathos.runlog.resolve import UnaffiliatedProjectError, require_affiliated
from bathos.runner import _find_script_path, _portable_sidecar_path
from bathos.schema import Run
from bathos.sidecar import Sidecar, SidecarError, parse_sidecar
from bathos.workspace import resolve_workspace

_RUN_TIMEOUT_S = 86400
_RUN_SAVE_S = 120  # `bth run` records the run as killed in this time
_RUN_LIMIT_S = _RUN_TIMEOUT_S - _RUN_SAVE_S - 30
_SSH_BASE = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]

_REMOTE_PREFLIGHT_PY = r"""
import json, os, shlex, shutil, sys
from pathlib import Path

cfg = json.loads(sys.argv[1])
remote_bth = (cfg.get("remote_bth") or "").strip()
raw_wt = (cfg.get("remote_worktree") or "").strip()
push_bundle = bool(cfg.get("push_bundle"))

bth_cmd = None
if remote_bth:
    tokens = shlex.split(remote_bth)
    if not tokens:
        print(json.dumps({"ok": False, "error": "Empty remote_bth override"}))
        sys.exit(0)
    exe = tokens[0]
    if exe.startswith("~/"):
        exe = str(Path.home() / exe[2:])
    resolved_exe = shutil.which(exe)
    if resolved_exe is None and Path(exe).is_file():
        resolved_exe = str(Path(exe))
    if resolved_exe is None:
        print(json.dumps({"ok": False, "error": f"remote_bth executable not found: {tokens[0]}"}))
        sys.exit(0)
    bth_cmd = [resolved_exe, *tokens[1:]]
else:
    found_bth = shutil.which("bth")
    if found_bth:
        bth_cmd = [found_bth]
    else:
        local_bth = Path.home() / ".local" / "bin" / "bth"
        if local_bth.is_file() and os.access(local_bth, os.X_OK):
            bth_cmd = [str(local_bth)]
        else:
            uv_bin = shutil.which("uv")
            if not uv_bin:
                local_uv = Path.home() / ".local" / "bin" / "uv"
                if local_uv.is_file() and os.access(local_uv, os.X_OK):
                    uv_bin = str(local_uv)
            if uv_bin:
                bth_cmd = [uv_bin, "run", "bth"]

if not bth_cmd:
    print(json.dumps({"ok": False, "error": "Could not locate bth on remote host (checked PATH, ~/.local/bin/bth, and uv run bth)"}))
    sys.exit(0)

cat_env = (os.environ.get("BTH_CATALOG_DIR") or "").strip()
cat_dir = Path(cat_env).expanduser() if cat_env else (Path.home() / ".bth" / "catalog")
remote_log_mode = (cat_dir / "cutover.json").is_file()

wt_path = Path(raw_wt).expanduser()
wt_exists = wt_path.is_dir()
if not wt_exists and not push_bundle:
    print(json.dumps({"ok": False, "error": f"Remote worktree does not exist: {wt_path}"}))
    sys.exit(0)

is_git = (wt_path / ".git").exists() if wt_exists else False
print(json.dumps({
    "ok": True,
    "bth_cmd": bth_cmd,
    "remote_log_mode": remote_log_mode,
    "remote_worktree": str(wt_path),
    "worktree_exists": wt_exists,
    "is_git": is_git,
}))
""".strip()


def _validate_no_control_chars(value: str, label: str) -> str:
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise RemoteLaunchError(f"Invalid control character in {label}: {value!r}")
    return value


def _recovery_hint(remote_name: str, run_id: str) -> str:
    return f"bth sync --pull --remote-name {remote_name} --run {run_id}"


def _resolve_remote_config(remote_name: str, cwd: Path) -> tuple[str, str, str]:
    """Return ``(host, remote_root, config_slug)`` for ``remote_name`` or raise ``RemoteLaunchError``."""
    cfg_path = find_project_config(cwd)
    if cfg_path is None:
        raise RemoteLaunchError(
            f"Could not find .bth.toml from {cwd}; cannot resolve remote {remote_name!r}"
        )
    try:
        config = load_project_config(cfg_path)
    except Exception as exc:
        raise RemoteLaunchError(f"Failed to load {cfg_path}: {exc}") from exc

    if remote_name not in config.remotes:
        configured = ", ".join(sorted(config.remotes)) or "(none)"
        raise RemoteLaunchError(
            f"Remote {remote_name!r} is not configured in {cfg_path} (configured: {configured})"
        )
    rcfg = config.remotes[remote_name]
    host = str(rcfg.get("host") or "").strip()
    remote_root = str(rcfg.get("remote_root") or "").strip()
    if not host or not remote_root:
        raise RemoteLaunchError(
            f"Remote {remote_name!r} in {cfg_path} must define both 'host' and 'remote_root'"
        )
    _validate_no_control_chars(host, "host")
    _validate_no_control_chars(remote_root, "remote_root")
    return host, remote_root, config.slug


def _portable_script_token(script_path: str, cwd: Path) -> str:
    p = Path(script_path)
    if not p.is_absolute():
        return script_path
    try:
        ws = resolve_workspace(cwd)
        return p.resolve().relative_to(ws.fs_root.resolve()).as_posix()
    except Exception:
        return script_path


def _resolve_local_sidecar(
    *,
    local_script_path: Path | None,
    sidecar_path: str | Path | None,
    no_sidecar: bool,
    cwd: Path,
) -> tuple[SidecarBundle | None, Sidecar | None]:
    if no_sidecar and sidecar_path:
        raise RemoteLaunchError("Cannot specify both --sidecar and --no-sidecar")
    if sidecar_path:
        explicit = Path(sidecar_path)
        if not explicit.is_absolute():
            explicit = cwd / explicit
        if not explicit.is_file():
            raise RemoteLaunchError(f"Sidecar not found: {explicit}")
        resolved = explicit.resolve()
        sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
        bundle = SidecarBundle(path=resolved, sha256=sha, found=True)
        try:
            sidecar = parse_sidecar(resolved)
        except SidecarError as exc:
            raise RemoteLaunchError(f"Invalid sidecar {resolved}: {exc}") from exc
        return bundle, sidecar

    if local_script_path is not None and not no_sidecar:
        bundle = resolve_sidecar(local_script_path)
        if bundle.found and bundle.path is not None:
            try:
                sidecar = parse_sidecar(bundle.path)
            except SidecarError as exc:
                raise RemoteLaunchError(f"Invalid sidecar {bundle.path}: {exc}") from exc
            return bundle, sidecar
        return bundle, None

    return None, None


def _emit_remote_dispatched_stub(
    *,
    run: Run,
    remote_name: str,
    host: str,
    target_worktree_hint: str,
    catalog_dir: Path,
    cwd: Path,
) -> None:
    data = {
        **run_event_data(run),
        "remote_name": remote_name,
        "remote_host": host,
        "remote_worktree": target_worktree_hint,
    }
    try:
        with unit_of_work(catalog_dir):
            if run.project_slug and current_mode():
                require_affiliated(run.project_slug, cwd)
            emit_or_legacy(
                kind="run.remote_dispatched",
                entity=[run.id],
                data=data,
                legacy_write=lambda: write_run(run, catalog_dir),
                cwd=cwd,
                hard_fail=True,
            )
    except (RunNotLaunchedError, UnaffiliatedProjectError) as exc:
        raise RemoteLaunchError(f"Failed to record local remote_dispatched stub: {exc}") from exc


def _refuse_login_node(host: str, remote_name: str) -> None:
    """Before the local stub is written, so a refusal leaves no run behind."""
    try:
        proc = run_bounded(
            [*_SSH_BASE, host, remote_command("true", limit_s=20)],
            timeout=30,
            what=f"connecting to {host}",
            hint="No run was started.",
            error=RemoteLaunchError,
        )
    except OSError as exc:
        raise RemoteLaunchError(f"cannot start ssh for {host}: {exc}. No run was started.") from exc
    if proc.returncode == LOGIN_NODE_EXIT:
        raise RemoteLaunchError(
            f"{host} is a login node, where bth must not run. No run was started. "
            f"Use `bth submit` with remote {remote_name!r} to run it as a job."
        )


def _run_remote_preflight(
    *,
    host: str,
    remote_name: str,
    run_id: str,
    target_worktree: str,
    remote_bth: str | None,
    push_bundle: bool,
) -> dict[str, Any]:
    cfg = {
        "remote_bth": remote_bth or "",
        "remote_worktree": target_worktree,
        "push_bundle": push_bundle,
    }
    cmd = remote_command(
        f"python3 -c {shlex.quote(_REMOTE_PREFLIGHT_PY)} "
        f"{shlex.quote(json.dumps(cfg))}",
        limit_s=50,
    )
    try:
        proc = run_bounded(
            [*_SSH_BASE, host, cmd],
            timeout=60,
            what=f"checking {host} before the run",
            hint=f"Recover via: {_recovery_hint(remote_name, run_id)}",
            error=RemoteLaunchError,
        )
    except OSError as exc:
        raise RemoteLaunchError(
            f"Remote preflight SSH failed on {host}: {exc}. Recover via: {_recovery_hint(remote_name, run_id)}"
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"ssh exit {proc.returncode}").strip()
        raise RemoteLaunchError(
            f"Remote preflight failed on {host}: {detail}. Recover via: {_recovery_hint(remote_name, run_id)}"
        )

    try:
        info = json.loads((proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError as exc:
        raise RemoteLaunchError(
            f"Remote preflight returned invalid JSON on {host}: {(proc.stdout or '')[:200]}"
        ) from exc

    if not isinstance(info, dict) or not info.get("ok"):
        raise RemoteLaunchError(
            f"Remote preflight refused on {host}: {info.get('error') or 'unknown preflight error'}"
        )
    return info


def _push_head_git_bundle(
    *,
    host: str,
    remote_name: str,
    run_id: str,
    local_root: Path,
    remote_worktree: str,
    worktree_exists: bool,
    git_hash: str,
) -> None:
    if not git_hash or git_hash == "unknown":
        raise RemoteLaunchError(
            f"Cannot push git bundle: no git commit resolved at {local_root}"
        )
    remote_bundle = f"$HOME/.bth/tmp/{run_id}.git.bundle"
    with tempfile.TemporaryDirectory(prefix="bth-push-bundle-") as tmpdir:
        bundle_path = Path(tmpdir) / f"{run_id}.git.bundle"
        try:
            proc = subprocess.run(
                ["git", "bundle", "create", str(bundle_path), "HEAD"],
                cwd=local_root,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteLaunchError(f"git bundle create failed: {exc}") from exc
        if proc.returncode != 0 or not bundle_path.is_file():
            raise RemoteLaunchError(
                f"git bundle create failed in {local_root}: {(proc.stderr or proc.stdout).strip()}"
            )

        bundle_bytes = bundle_path.read_bytes()
        try:
            store = f"mkdir -p \"$HOME/.bth/tmp\" && cat > \"{remote_bundle}\""
            upload = run_bounded(
                [*_SSH_BASE, host, remote_command(store, limit_s=170)],
                input=bundle_bytes,
                text=False,
                timeout=180,
                what=f"copying the code to {host}",
                hint=f"Recover via: {_recovery_hint(remote_name, run_id)}",
                error=RemoteLaunchError,
            )
        except OSError as exc:
            raise RemoteLaunchError(
                f"Failed to transfer git bundle to {host}: {exc}. "
                f"Recover via: {_recovery_hint(remote_name, run_id)}"
            ) from exc
        if upload.returncode != 0:
            err = upload.stderr.decode("utf-8", errors="replace").strip() if upload.stderr else ""
            raise RemoteLaunchError(
                f"Failed to upload git bundle to {host}: {err or f'exit {upload.returncode}'}"
            )

        quoted_wt = shlex.quote(remote_worktree)
        if worktree_exists:
            apply_cmd = (
                f"cd {quoted_wt} && "
                f"git fetch \"{remote_bundle}\" HEAD && "
                f"git checkout --detach FETCH_HEAD && "
                f"rm -f \"{remote_bundle}\""
            )
        else:
            quoted_parent = shlex.quote(str(Path(remote_worktree).parent))
            apply_cmd = (
                f"mkdir -p {quoted_parent} && "
                f"git clone \"{remote_bundle}\" {quoted_wt} && "
                f"cd {quoted_wt} && "
                f"git checkout --detach HEAD && "
                f"rm -f \"{remote_bundle}\""
            )
        try:
            applied = run_bounded(
                [*_SSH_BASE, host, remote_command(apply_cmd, limit_s=110)],
                timeout=120,
                what=f"checking out the code on {host}:{remote_worktree}",
                hint=f"Recover via: {_recovery_hint(remote_name, run_id)}",
                error=RemoteLaunchError,
            )
        except OSError as exc:
            raise RemoteLaunchError(
                f"Failed to apply git bundle on {host}:{remote_worktree}: {exc}"
            ) from exc
        if applied.returncode != 0:
            raise RemoteLaunchError(
                f"Failed to apply git bundle on {host}:{remote_worktree}: "
                f"{(applied.stderr or applied.stdout or '').strip()}"
            )


def _build_remote_bth_run_shell(
    *,
    bth_cmd: list[str],
    remote_worktree: str,
    run_id: str,
    project_slug: str,
    remote_script_argv: list[str],
    output_paths: list[str],
    tags: list[str],
    agent_mode: str | None,
    no_sidecar: bool,
    portable_sidecar: str,
    allow_stale: bool,
    derived_from: str | None,
    campaign_id: str | None,
    component_id: str | None,
    component_sidecar_sha256: str | None,
    seed: int | None,
    from_observation: str | None,
    allow_unbound_outputs: bool,
    deciding_check_for: str = "",
    allow_unpushed_reason: str = "",
    pushed_attestation: str = "",
) -> str:
    # NEVER export BTH_LOG_MODE=1 on non-SLURM remote hosts (spec 261125 §7).
    cmd_parts = [*bth_cmd, "run", "--project-slug", project_slug]
    for op in output_paths:
        cmd_parts.extend(["--output-paths", op])
    for t in tags:
        cmd_parts.extend(["--tags", t])
    if agent_mode:
        cmd_parts.extend(["--agent-mode", agent_mode])
    if derived_from:
        cmd_parts.extend(["--derived-from", derived_from])
    if campaign_id:
        cmd_parts.extend(["--campaign-id", campaign_id])
    if no_sidecar:
        cmd_parts.append("--no-sidecar")
    elif portable_sidecar:
        cmd_parts.extend(["--sidecar", portable_sidecar])
    if allow_stale:
        cmd_parts.append("--allow-stale")
    if component_id:
        cmd_parts.extend(["--component-id", component_id])
    if component_sidecar_sha256:
        cmd_parts.extend(["--component-sidecar-sha256", component_sidecar_sha256])
    if seed is not None:
        cmd_parts.extend(["--bth-seed", str(seed)])
    if from_observation:
        cmd_parts.extend(["--from-observation", from_observation])
    if allow_unbound_outputs:
        cmd_parts.append("--bth-allow-unbound-outputs")
    if deciding_check_for:
        cmd_parts.extend(["--deciding-check-for", deciding_check_for])
    if allow_unpushed_reason:
        cmd_parts.extend(["--bth-allow-unpushed-reason", allow_unpushed_reason])
    cmd_parts.append("--")
    cmd_parts.extend(remote_script_argv)

    env_items = [
        "BTH_REMOTE_LAUNCH=1",
        f"BTH_RUN_ID={shlex.quote(run_id)}",
        f"BTH_PROJECT_SLUG={shlex.quote(project_slug)}",
    ]
    if pushed_attestation:
        env_items.append(f"BTH_PUSHED_ATTESTATION={shlex.quote(pushed_attestation)}")
    env_prefix = " ".join(env_items)
    return f"cd {shlex.quote(remote_worktree)} && {env_prefix} {shlex.join(cmd_parts)}"


def launch_remote_run(
    *,
    script_path: str,
    args: list[str] | None = None,
    remote_name: str,
    project_slug: str = "",
    catalog_dir: Path | None = None,
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    cwd: Path | None = None,
    agent_mode: str | None = None,
    no_sidecar: bool = False,
    sidecar_path: str | Path | None = None,
    allow_stale: bool = False,
    derived_from: str | None = None,
    campaign_id: str | None = None,
    component_id: str | None = None,
    component_sidecar_sha256: str | None = None,
    seed: int | None = None,
    from_observation: str | None = None,
    allow_unbound_outputs: bool = False,
    remote_worktree: str | None = None,
    push_bundle: bool = False,
    remote_bth: str | None = None,
    deciding_check_for: str = "",
    allow_unpushed_reason: str = "",
) -> dict[str, Any]:
    """Execute `bth run` on ``remote_name`` via SSH, preserving local stub + bundle push-back.

    The pushed-branch gate (#4272, FR-8) is checked here, once, before the stub and any SSH call.
    A refusal raises `UnpushedRunCodeError`; a sidecar that does not parse raises it too.
    """
    if not script_path:
        raise RemoteLaunchError("script_path is required for remote run")

    effective_cwd = (cwd or Path.cwd()).resolve()
    cat_dir = Path(catalog_dir) if catalog_dir is not None else default_catalog_dir()
    arg_list = list(args or [])
    out_list = list(output_paths or [])
    tag_list = list(tags or [])

    if remote_worktree:
        _validate_no_control_chars(remote_worktree, "remote_worktree")
    if remote_bth:
        _validate_no_control_chars(remote_bth, "remote_bth")

    # 1. Resolve [remotes.<name>]
    host, remote_root, cfg_slug = _resolve_remote_config(remote_name, effective_cwd)
    slug = project_slug or cfg_slug

    # 2. Local script/sidecar resolution + Option E check BEFORE any SSH call
    raw_argv = [script_path, *arg_list]
    local_script_path = _find_script_path(raw_argv, effective_cwd)
    bundle, sidecar = _resolve_local_sidecar(
        local_script_path=local_script_path,
        sidecar_path=sidecar_path,
        no_sidecar=no_sidecar,
        cwd=effective_cwd,
    )

    declared_sidecar_roots = list(sidecar.outputs.roots) if sidecar and sidecar.outputs else []
    caller_bth_output_dir = bool(os.environ.get("BTH_OUTPUT_DIR", "").strip())
    if not allow_unbound_outputs and not (declared_sidecar_roots or out_list or caller_bth_output_dir):
        raise RemoteOutputsUndeclaredError(
            "Remote launch requires declared outputs ([outputs] roots in sidecar, --output-paths, "
            "or BTH_OUTPUT_DIR); pass --bth-allow-unbound-outputs to override."
        )

    # 2b. Pushed-branch gate (#4272, FR-8): the local check, once per launch. The adjacent sidecar
    # is read here even under --no-sidecar, because the local sidecar resolution returns none then.
    from bathos.pushed_gate import (
        adjacent_sidecar,
        decide_invocation,
        encode_attestation,
        entry_files,
        load_config,
        refusal_payload,
    )

    gate_entries = entry_files([script_path, *arg_list], effective_cwd)
    if sidecar_path:
        gate_sidecar: Path | None = Path(sidecar_path)
        if not gate_sidecar.is_absolute():
            gate_sidecar = effective_cwd / gate_sidecar
    else:
        gate_sidecar = adjacent_sidecar(gate_entries[0].path) if gate_entries else None
    gate_parsed: Sidecar | None = None
    if gate_sidecar is not None and gate_sidecar.is_file():
        try:
            gate_parsed = parse_sidecar(gate_sidecar)
        except Exception as exc:  # noqa: BLE001 - any parse failure blocks the launch
            raise UnpushedRunCodeError(
                f"sidecar {gate_sidecar} does not parse: {exc}",
                payload={
                    "error_code": "sidecar_invalid",
                    "error": f"sidecar {gate_sidecar} does not parse: {exc}",
                    "resolution_hint": "Fix the sidecar TOML syntax, or pass --sidecar with a valid file.",
                },
            ) from exc
    gate_config = load_config(gate_entries[0].path if gate_entries else effective_cwd)
    gate = decide_invocation(
        [dataclasses.replace(e, sidecar=gate_sidecar) for e in gate_entries],
        cwd=effective_cwd,
        config=gate_config,
        sidecar_file=gate_sidecar if gate_sidecar is not None and gate_sidecar.is_file() else None,
        sidecar=gate_parsed,
        campaign=campaign_id or "",
        deciding_check_for=deciding_check_for,
        override_reason=allow_unpushed_reason,
    )
    advisories: list[dict[str, str]] = []
    for line in gate.lines:
        print(line, file=sys.stderr)
        advisories.append({"code": "pushed_gate", "message": line})
    if gate.refused:
        payload = refusal_payload(gate.record or {})
        raise UnpushedRunCodeError(payload["error"], payload=payload)
    attestation = encode_attestation(gate.attested, gate.files) if gate.attested else ""

    _refuse_login_node(host, remote_name)

    # 3. Mint run_id locally and emit run.remote_dispatched stub
    run_id = str(uuid7())
    portable_script = _portable_script_token(script_path, effective_cwd)
    remote_script_argv = [portable_script, *arg_list]
    portable_sidecar = (
        _portable_sidecar_path(bundle.path, effective_cwd)
        if bundle and bundle.found and bundle.path
        else ""
    )
    if sidecar_path and not portable_sidecar:
        portable_sidecar = _portable_script_token(str(sidecar_path), effective_cwd)

    git = capture_run_git_state(local_script_path, effective_cwd)
    script_sha256_val = ""
    if local_script_path is not None and local_script_path.is_file():
        with contextlib.suppress(OSError):
            script_sha256_val = hashlib.sha256(local_script_path.read_bytes()).hexdigest()

    target_worktree_cfg = remote_worktree or remote_root
    stub_run = Run(
        id=run_id,
        project_slug=slug,
        command=" ".join(remote_script_argv),
        argv=remote_script_argv,
        git_hash=git.hash,
        git_branch=git.branch,
        git_dirty=git.dirty,
        output_paths=out_list,
        tags=tag_list,
        status="running",
        hostname=host,
        sidecar_sha256=bundle.sha256 if bundle and bundle.found else "",
        sidecar_path=portable_sidecar,
        parent_run_id=derived_from or "",
        agent_mode=agent_mode or "",
        sidecar_mode=(
            "bypassed"
            if no_sidecar
            else ("declared" if bundle and bundle.found else "")
        ),
        campaign_id=campaign_id or "",
        script_sha256=script_sha256_val,
        seed=seed,
        # WP19: the remote host records its own prereg status; this local stub cannot check it.
        prereg_status="unverifiable",
        metadata=json.dumps(
            {
                "prereg_anchor": {"status": "unverifiable", "reason": "remote_launch"},
                **({"pushed_gate": gate.record} if gate.record is not None else {}),
            }
        ),
    )
    _emit_remote_dispatched_stub(
        run=stub_run,
        remote_name=remote_name,
        host=host,
        target_worktree_hint=target_worktree_cfg,
        catalog_dir=cat_dir,
        cwd=effective_cwd,
    )

    # 4. Remote preflight over SSH (+ optional git bundle push)
    preflight = _run_remote_preflight(
        host=host,
        remote_name=remote_name,
        run_id=run_id,
        target_worktree=target_worktree_cfg,
        remote_bth=remote_bth,
        push_bundle=push_bundle,
    )
    bth_cmd: list[str] = [str(t) for t in preflight["bth_cmd"]]
    resolved_remote_worktree = str(preflight["remote_worktree"])
    remote_log_mode = bool(preflight.get("remote_log_mode"))
    worktree_exists = bool(preflight.get("worktree_exists", True))

    if push_bundle:
        local_ws_root = resolve_workspace(
            local_script_path.parent if local_script_path is not None else effective_cwd
        ).fs_root
        _push_head_git_bundle(
            host=host,
            remote_name=remote_name,
            run_id=run_id,
            local_root=local_ws_root,
            remote_worktree=resolved_remote_worktree,
            worktree_exists=worktree_exists,
            git_hash=git.hash,
        )

    # 5. Execute remote `bth run`
    remote_shell = _build_remote_bth_run_shell(
        bth_cmd=bth_cmd,
        remote_worktree=resolved_remote_worktree,
        run_id=run_id,
        project_slug=slug,
        remote_script_argv=remote_script_argv,
        output_paths=out_list,
        tags=tag_list,
        agent_mode=agent_mode,
        no_sidecar=no_sidecar,
        portable_sidecar=portable_sidecar if sidecar_path else "",
        allow_stale=allow_stale,
        derived_from=derived_from,
        campaign_id=campaign_id,
        component_id=component_id,
        component_sidecar_sha256=component_sidecar_sha256,
        seed=seed,
        from_observation=from_observation,
        allow_unbound_outputs=allow_unbound_outputs,
        deciding_check_for=deciding_check_for,
        allow_unpushed_reason=allow_unpushed_reason,
        pushed_attestation=attestation,
    )
    started = time.monotonic()
    try:
        run_proc = subprocess.run(
            [
                *_SSH_BASE,
                host,
                remote_command(remote_shell, limit_s=_RUN_LIMIT_S, save_s=_RUN_SAVE_S),
            ],
            capture_output=True,
            text=True,
            timeout=_RUN_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        # `TimeoutExpired` prints the whole remote command.
        why = exc if isinstance(exc, OSError) else f"timed out after {_RUN_TIMEOUT_S // 3600} h"
        raise RemoteLaunchError(
            f"SSH execution failed for run {run_id} on {host}: {why}. "
            f"Recover via: {_recovery_hint(remote_name, run_id)}"
        ) from exc

    # 255: a run that had to be killed takes `timeout` with it, and ssh reports that as a lost
    # connection. A script can exit with any of these, so the time decides too.
    if (
        run_proc.returncode in (REMOTE_TIMEOUT_EXIT, 137, 255)
        and time.monotonic() - started >= _RUN_LIMIT_S
    ):
        print(
            f"bathos: run {run_id} was stopped on {host} at the limit of "
            f"{_RUN_TIMEOUT_S // 3600} h for --bth-on-remote.",
            file=sys.stderr,
        )
    if run_proc.returncode == 255:
        err = (run_proc.stderr or run_proc.stdout or "SSH connection dropped (exit 255)").strip()
        raise RemoteLaunchError(
            f"SSH dropped during remote run {run_id} on {host}: {err}. "
            f"Recover via: {_recovery_hint(remote_name, run_id)}"
        )

    remote_exit_code = int(run_proc.returncode)

    # 6. Export bundle on remote, pull via pull_path, clean tmp, and import locally
    remote_bundle_rel = f"~/.bth/tmp/{run_id}.bthbundle"
    export_cmd = (
        f"mkdir -p \"$HOME/.bth/tmp\" && "
        f"{shlex.join([*bth_cmd, 'bundle', 'export', run_id, '-o'])} "
        f"\"$HOME/.bth/tmp/{run_id}.bthbundle\""
    )
    try:
        exp_proc = run_bounded(
            [*_SSH_BASE, host, remote_command(export_cmd, limit_s=290)],
            timeout=300,
            what=f"bundling run {run_id} on {host}",
            hint=f"Recover via: {_recovery_hint(remote_name, run_id)}",
            error=RemoteLaunchError,
        )
    except OSError as exc:
        raise RemoteLaunchError(
            f"Remote bundle export SSH failed for {run_id} on {host}: {exc}. "
            f"Recover via: {_recovery_hint(remote_name, run_id)}"
        ) from exc

    if exp_proc.returncode != 0:
        err = (exp_proc.stderr or exp_proc.stdout or f"exit {exp_proc.returncode}").strip()
        raise RemoteLaunchError(
            f"Remote bundle export failed for {run_id} on {host}: {err}. "
            f"Recover via: {_recovery_hint(remote_name, run_id)}"
        )

    import_result: dict[str, Any]
    with tempfile.TemporaryDirectory(prefix="bth-remote-launch-") as local_tmp_str:
        local_tmp = Path(local_tmp_str)
        try:
            pull_path(host, remote_bundle_rel, str(local_tmp) + "/")
        except Exception as exc:
            raise RemoteLaunchError(
                f"Failed to pull bundle for {run_id} from {host}:{remote_bundle_rel}: {exc}. "
                f"Recover via: {_recovery_hint(remote_name, run_id)}"
            ) from exc
        finally:
            with contextlib.suppress(Exception):
                cleanup = f"rm -f \"$HOME/.bth/tmp/{run_id}.bthbundle\""
                run_bounded(
                    [*_SSH_BASE, host, remote_command(cleanup, limit_s=25)],
                    timeout=30,
                    what=f"removing the bundle on {host}",
                )

        local_bundle = local_tmp / f"{run_id}.bthbundle"
        if not local_bundle.is_file():
            candidates = sorted(local_tmp.glob("*.bthbundle"))
            if not candidates:
                raise RemoteLaunchError(
                    f"Pulled bundle missing for {run_id} from {host}. "
                    f"Recover via: {_recovery_hint(remote_name, run_id)}"
                )
            local_bundle = candidates[0]

        import_result = import_run_bundle(
            local_bundle,
            worktree_root=effective_cwd,
            catalog_dir=cat_dir,
            import_method="remote_launch",
            remote_name=remote_name,
        )
        if is_log_mode(cat_dir):
            run_ingest(cat_dir)
        else:
            # Legacy local catalog: refresh cool fragment from imported bundle events so local reads see completion
            with contextlib.suppress(Exception):
                from bathos.run_bundle import _verify_bundle_in_memory

                vb = _verify_bundle_in_memory(
                    local_bundle, worktree_root=effective_cwd, catalog_dir=cat_dir
                )
                folded = fold_run(vb.events)
                if folded:
                    from bathos.query import _run_from_index_row

                    write_run(_run_from_index_row(folded), cat_dir)

    outcome: str | None = None
    with contextlib.suppress(Exception):
        from bathos.query import get_run

        imported_run = get_run(run_id, cat_dir, allow_cool_fallback=True, include_superseded=True)
        if imported_run is not None:
            outcome = imported_run.outcome or None

    return {
        "run_id": run_id,
        "exit_code": remote_exit_code,
        "remote": remote_name,
        "host": host,
        "remote_worktree": resolved_remote_worktree,
        "remote_log_mode": remote_log_mode,
        "import_method": "remote_launch",
        "import_status": import_result.get("status"),
        "bundle_sha256": import_result.get("bundle_sha256"),
        "local_sidecar_path": import_result.get("local_sidecar_path"),
        "local_worktree_root": import_result.get("local_worktree_root"),
        "outcome": outcome,
        "advisories": advisories,
    }


__all__ = ["launch_remote_run"]
