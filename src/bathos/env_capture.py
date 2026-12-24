"""Runtime-environment capture for ``bth run`` (WP12a, spec 261123 §6).

Each run gets one canonical-JSON **env blob** describing the static environment it ran in:
host, python, installed packages, lockfile, git state, scheduler, the thread/precision
variables, accelerator versions, the launcher, and the output of any ``bathos.env_capture``
plugin. The blob's sha256 goes in the run row (``env_blob_sha256``). The blob itself goes to the
parity store when one is configured, and is carried inline in the run row otherwise.

Rules this module keeps (spec §6.3, §6.4):

- Capture never raises into the run. Every failure becomes a ``failed:<reason>`` status, and
  the failure is recorded in the blob (``storage.status``, ``capture_error``).
- The capture (child probe including tracked package provenance #2946/#3701, plugins,
  nvidia-smi) shares one time budget (``[provenance] probe_timeout_s``, default 60 s).
  The child probe, the plugins (each bounded at 10 s) and ``nvidia-smi`` all draw from it.
  Standalone ``capture_dependency_provenance`` (used when ``env_capture = "off"`` or called
  directly) keeps its own ``PROBE_TIMEOUT_S`` (300 s).
- A field that cannot be read is recorded by name, never as a silent "unknown".
- ``env_completeness`` is ``complete`` when every static pool-critical field is ``captured``
  or ``not_applicable``, and ``partial`` otherwise. The blob states its scope is ``static``:
  the runtime fields (WP12c) are not yet part of completeness.
- ``[provenance] env_capture = "off"`` is honoured only for exploratory runs, and that is
  recorded as ``env_completeness = "off"``. For any other run capture stays on.
- Environment VALUES are recorded only for an explicit allowlist (the thread/precision set of
  §6.2), and never when the name or the value looks secret. Names of all variables are
  recorded, sorted.
- Plugin output is shape-checked and secret-scanned. A bad plugin result is ``failed:`` for
  that plugin only.

Limits (documented, not worked around without privileges):

- The probe and its plugins run in their own process group, which is killed at the bound. A
  descendant that leaves the group (``setsid``/``setpgrp``) survives that kill. Without
  namespaces or prctl, this module cannot reach it.
- A process that survives SIGKILL and does not reap within ``REAP_TIMEOUT_S`` is recorded as
  ``failed:timeout_unreaped``, and the run continues.
- Secret detection is pattern based. It catches the shapes listed in ``_SECRET_VALUE_RE``, not
  every possible credential.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fnmatch
import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.dependency_provenance import (
    _load_toml,
    _nearest,
    _python_shebang_interpreter,
    build_dependency_provenance,
    probe_command,
)
from bathos.runtime_info import get_bathos_identity

logger = logging.getLogger(__name__)

BLOB_SCHEMA = "bathos.env_blob/1"
COMPLETENESS_SCOPE = "static"
PLUGIN_GROUP = "bathos.env_capture"

#: Total time budget for one capture (spec §6.1), configurable via ``[provenance] probe_timeout_s``.
DEFAULT_CAPTURE_BUDGET_S = 60.0
#: Bound for one ``bathos.env_capture`` plugin (spec WP13: "bounded at 10 s").
PLUGIN_TIMEOUT_S = 10.0
#: Upper bound for the ``nvidia-smi`` query, which can hang on a bad driver.
NVIDIA_SMI_TIMEOUT_S = 10.0

#: The three values of ``env_completeness``. ``OFF`` is ours: the spec defines only the first two.
COMPLETE = "complete"
PARTIAL = "partial"
OFF = "off"

#: Environment variables whose VALUES are recorded (spec §6.2 "Threads and precision env").
#: The spec names ``TF_*``, which would also match Terraform's ``TF_CLI_ARGS*`` and ``TF_VAR_*``.
#: The allowlist therefore names the TensorFlow thread, determinism and precision variables
#: explicitly. Anything else under ``TF_`` is not recorded.
_TENSORFLOW_ALLOWED = (
    "TF_NUM_INTEROP_THREADS",
    "TF_NUM_INTRAOP_THREADS",
    "TF_ENABLE_ONEDNN_OPTS",
    "TF_CPP_MIN_LOG_LEVEL",
    "TF_DETERMINISTIC_OPS",
    "TF_CUDNN_DETERMINISTIC",
    "TF_FORCE_GPU_ALLOW_GROWTH",
    "TF_ENABLE_AUTO_MIXED_PRECISION",
    "TF_GPU_THREAD_MODE",
    "TF_XLA_FLAGS",
)
_VALUE_ALLOWLIST_PATTERNS = (
    "OMP_NUM_THREADS",
    "MKL_*",
    "OPENBLAS_*",
    "XLA_FLAGS",
    "XLA_PYTHON_CLIENT_*",
    "CUDA_VISIBLE_DEVICES",
    *_TENSORFLOW_ALLOWED,
    "CUBLAS_WORKSPACE_CONFIG",
)
_SECRET_NAME_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY|API_KEY|PRIVATE|AUTH|COOKIE|SESSION)",
    re.IGNORECASE,
)
#: Values that look like credentials whatever their name (spec §6.2: "never values matching
#: secret patterns"). Used for allowlisted env values and for plugin output.
_SECRET_VALUE_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]+"  # GitHub tokens
    r"|github_pat_\w+"
    r"|glpat-[A-Za-z0-9_\-]{8,}"  # GitLab personal access tokens
    r"|sk-[A-Za-z0-9_-]{8,}"  # OpenAI-style keys
    r"|xox[abcdeprs]-[A-Za-z0-9-]+"  # Slack tokens (incl. xoxc-, xoxd-)
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"  # AWS access key ids (long-term and temporary)
    r"|aws_secret_access_key\s*[=:]\s*[A-Za-z0-9/+=]{40}"  # AWS secret key, by its name
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----"  # PEM/PGP/OpenSSH private key blocks
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"  # JWT
    r"|://[^/\s:@]+:[^/\s@]+@"  # scheme://user:password@host
    r"|Bearer\s+[A-Za-z0-9._\-]{16,}"  # HTTP bearer credentials
    # credential assignments inside a larger string (flags, query strings, URLs)
    r"|(?i:token|password|passwd|secret|api[_-]?key|access[_-]?key)=[^\s&;'\"]{4,})"
)
_REDACTED = "redacted:secret_pattern"


def _is_secret(text: str) -> bool:
    return _SECRET_VALUE_RE.search(text) is not None


def _string_leaves(obj: Any):
    """Every string value in a nested dict/list structure (keys are not values)."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _string_leaves(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _string_leaves(value)


def _any_secret_in(leaves: list[str]) -> bool:
    """True when a leaf matches, or when the leaves matches once concatenated with no separator
    (so a token split across two fields is caught)."""
    return any(_is_secret(s) for s in leaves) or _is_secret("".join(leaves))


def _redact_tree(obj: Any) -> Any:
    """A copy of ``obj`` in which every string that matches a secret pattern is replaced by the
    ``redacted:secret_pattern`` status. Applied to every stored group, not only plugin output."""
    if isinstance(obj, str):
        return _REDACTED if _is_secret(obj) else obj
    if isinstance(obj, dict):
        return {k: _redact_tree(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_tree(v) for v in obj]
    if isinstance(obj, tuple):
        return [_redact_tree(v) for v in obj]
    return obj
_SCHEDULER_VARS = (
    "SLURM_JOB_ID",
    "SLURM_ARRAY_JOB_ID",
    "SLURM_ARRAY_TASK_ID",
    "SLURM_JOB_PARTITION",
    "SLURM_JOB_NODELIST",
    "SLURM_JOB_GPUS",
    "SLURM_GPUS_ON_NODE",
)
#: Pool-critical static fields that feed ``env_completeness`` (spec §6.4, static subset).
POOL_CRITICAL_STATIC = (
    "python.version",
    "accelerators.jax",
    "accelerators.jaxlib",
    "accelerators.torch",
    "accelerators.cuda",
    "accelerators.cudnn",
    "accelerators.driver",
    "git.commit",
)
_COMPLETE_STATUSES = ("captured", "not_applicable")
_ALLOWED_OFF_EPISTEMIC_CLASS = "exploratory"


@dataclass(frozen=True)
class EnvCaptureSettings:
    #: What the configuration asks for. ``False`` means ``env_capture = "off"``.
    enabled: bool
    timeout_s: float
    #: Which layer decided: "default" or "<path> [provenance]".
    source: str
    config_error: str | None = None
    #: Total budget for the parent's hashing of the exit shim's loaded files (WP12c). Read from
    #: ``[provenance] shim_hash_budget_s`` (``0`` reads records and skips hashing); the child never hashes.
    shim_hash_budget_s: float = 10.0


def pool_complete(env_completeness: str | None) -> bool:
    """The one answer to "may this run be pooled on its environment?".

    Callers ask this instead of comparing the string. ``off`` and a missing value are both
    not complete, so an uncaptured run cannot pool as if it were.
    """
    return env_completeness == COMPLETE


def resolve_env_capture_settings(sidecar_path: Path | None, start: Path) -> EnvCaptureSettings:
    """``env_capture`` and ``probe_timeout_s`` from the sidecar's ``[provenance]`` table, then
    the nearest ``.bth.toml`` ``[provenance]`` table; the sidecar outranks ``.bth.toml`` per key.

    A malformed value falls back to the default and is recorded in ``config_error``, because
    capture must never fail the run.
    """
    enabled, timeout_s, source = True, DEFAULT_CAPTURE_BUDGET_S, "default"
    errors: list[str] = []
    candidates: list[Path] = []
    if sidecar_path is not None and sidecar_path.is_file():
        candidates.append(sidecar_path)
    bth_toml = _nearest(start, ".bth.toml")
    if bth_toml is not None:
        candidates.append(bth_toml)
    seen_enabled = seen_timeout = seen_budget = False
    shim_budget = 10.0
    for path in candidates:
        section = _load_toml(path).get("provenance", {})
        if not isinstance(section, dict):
            continue
        if "env_capture" in section and not seen_enabled:
            seen_enabled = True
            value = section["env_capture"]
            if value in ("on", "off"):
                enabled, source = value == "on", f"{path} [provenance]"
            else:
                errors.append(
                    f'{path} [provenance] env_capture must be "on" or "off", got {value!r}'
                )
        if "probe_timeout_s" in section and not seen_timeout:
            seen_timeout = True
            value = section["probe_timeout_s"]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                timeout_s, source = float(value), f"{path} [provenance]"
            else:
                errors.append(f"{path} [provenance] probe_timeout_s must be a positive number")
        if "shim_hash_budget_s" in section and not seen_budget:
            seen_budget = True
            value = section["shim_hash_budget_s"]
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and value >= 0
            ):
                shim_budget = float(value)
            else:
                errors.append(f"{path} [provenance] shim_hash_budget_s must be a non-negative number")
    # Every malformed key is reported, not just the last one seen.
    error = "; ".join(errors) if errors else None
    return EnvCaptureSettings(enabled, timeout_s, source, error, shim_budget)


def _field(status: str, value: Any = None) -> dict[str, Any]:
    return {"status": status, "value": value}


def canonical_json(blob: Mapping[str, Any]) -> bytes:
    return json.dumps(
        blob, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    ).encode("ascii")


def _is_allowlisted(name: str) -> bool:
    # TF_VAR_* is Terraform's input channel and routinely carries credentials: never recorded,
    # even though TF_* is in the thread/precision set.
    if name.startswith("TF_VAR_"):
        return False
    return any(fnmatch.fnmatchcase(name, pat) for pat in _VALUE_ALLOWLIST_PATTERNS)


def _env_group(environ: Mapping[str, str]) -> dict[str, Any]:
    values: dict[str, str] = {}
    redacted: dict[str, str] = {}
    for name in sorted(environ):
        if not _is_allowlisted(name):
            continue
        if _SECRET_NAME_RE.search(name):
            redacted[name] = "failed:secret_name"
        elif _is_secret(environ[name]):
            redacted[name] = "failed:secret_pattern"
        else:
            values[name] = environ[name]
    return {
        "status": "captured",
        "names": sorted(environ),
        "values": values,
        "redacted": redacted,
    }


def _scheduler_group(environ: Mapping[str, str]) -> dict[str, Any]:
    found = {k: environ[k] for k in _SCHEDULER_VARS if k in environ}
    if not found:
        return {"status": "not_applicable", "fields": {}}
    return {"status": "captured", "fields": dict(sorted(found.items()))}


def _host_group() -> dict[str, Any]:
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^model name\s*:\s*(.+)$", text, re.MULTILINE)
        cpu_model = _field("captured", match.group(1).strip()) if match else _field("absent")
    except OSError:
        cpu_model = _field("failed:unreadable_cpuinfo")
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^MemTotal:\s+(\d+)\s+kB", text, re.MULTILINE)
        mem = _field("captured", int(match.group(1)) * 1024) if match else _field("absent")
    except OSError:
        mem = _field("failed:unreadable_meminfo")
    return {
        "hostname": _field("captured", socket.gethostname()),
        "os_name": _field("captured", platform.system()),
        "os_version": _field("captured", platform.version()),
        "kernel": _field("captured", platform.release()),
        "arch": _field("captured", platform.machine()),
        "cpu_model": cpu_model,
        "logical_cpus": _field("captured", os.cpu_count()),
        "memory_total_bytes": mem,
    }


def _git_group(git: Any) -> dict[str, Any]:
    """``git`` is a ``cisternal.provenance.channels.GitState`` (see ``bathos.git``)."""
    if git is None:
        return {"status": "failed:not_computed", "commit": _field("failed:not_computed")}
    sha = getattr(git, "sha", None)
    if sha is None:
        # cisternal reports provenance_source "none" (hash "unknown") outside any work tree.
        no_repo = git.provenance_source == "none"
        status = "failed:not_a_repo" if no_repo else "failed:no_verified_sha"
        return {
            "status": status,
            "commit": _field(status),
            "branch": _field(status),
            "dirty": _field(status),
            "source": git.provenance_source,
        }
    return {
        "status": "captured",
        "commit": _field("captured", sha),
        "branch": _field("captured", git.branch),
        "dirty": _field("captured", bool(git.dirty)),
        "dirty_content_id": _field("captured", git.dirty_content_id),
        "source": git.provenance_source,
    }


def _nvidia_smi_driver(timeout_s: float) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return _field("not_applicable")
    except subprocess.TimeoutExpired:
        return _field("failed:timeout")
    except OSError as exc:
        return _field(f"failed:{type(exc).__name__}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode != 0 or not lines:
        return _field(f"failed:nvidia_smi_exit_{proc.returncode}")
    return _field("captured", lines[0])


def _versions_from_packages(packages: Mapping[str, str]) -> dict[str, str | None]:
    """jax, jaxlib, torch from metadata; CUDA and cuDNN from the nvidia runtime packages."""

    def exact(name: str) -> str | None:
        return packages.get(name)

    def prefix(text: str) -> str | None:
        for name in sorted(packages):
            if name.startswith(text):
                return packages[name]
        return None

    return {
        "jax": exact("jax"),
        "jaxlib": exact("jaxlib"),
        "torch": exact("torch"),
        "cuda": prefix("nvidia-cuda-runtime"),
        "cudnn": prefix("nvidia-cudnn"),
    }


def _launch_command(argv: list[str], cwd: Path) -> tuple[list[str], str | None] | None:
    """Interpreter prefix and ``sys.path[0]`` for the probe, or None when no Python runs.

    The existing ``probe_command`` handles ``python``, ``uv run``, wrappers and ``*.py`` files
    with a shebang. This adds the extensionless case: a file (or a PATH entry) whose first line
    is a ``#!`` naming a python interpreter. Its shebang interpreter runs the probe, and the
    script itself never runs.
    """
    cmd = probe_command(argv, cwd)
    if cmd is not None or not argv:
        return cmd
    exe = argv[0]
    script = Path(exe) if os.sep in exe else None
    if script is None:
        found = shutil.which(exe)
        script = Path(found) if found else None
    if script is None:
        return None
    if not script.is_absolute():
        script = cwd / script
    interp = _python_shebang_interpreter(script)
    if interp is None:
        return None
    return [interp], str(script.resolve().parent)


#: How long the parent waits for a killed probe to be reaped before it gives up and records
#: ``failed:timeout_unreaped``. Bounded so a process stuck in uninterruptible I/O cannot hold
#: the run past its capture budget.
REAP_TIMEOUT_S = 5.0


def _bounded_wait(proc: subprocess.Popen, timeout_s: float) -> int:
    """Wait for ``proc``. Raises ``subprocess.TimeoutExpired`` when it has not exited in time."""
    return proc.wait(timeout=timeout_s)


def _kill_and_reap(proc: subprocess.Popen) -> bool:
    """SIGKILL the probe's process group, then reap it within ``REAP_TIMEOUT_S``.

    Returns False when the probe is still not reaped at the bound; the caller then records
    ``failed:timeout_unreaped`` and the run continues. Never raises.

    LIMIT: the kill reaches the probe's process group only. A descendant that calls ``setsid``
    or ``setpgrp`` leaves that group and survives the kill. This module does not use namespaces
    or prctl, so it cannot reach such a descendant without privileges. Plugins that daemonise
    are a known gap, bounded only by the probe's own exit.
    """
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    try:
        _bounded_wait(proc, REAP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return False
    return True


def _run_probe(
    argv: list[str],
    cwd: Path,
    environ: Mapping[str, str],
    timeout_s: float,
    plugin_timeout_s: float,
    tracked_packages: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Run ``envcap_probe.py`` in the script's interpreter. Returns (state, probe_status).

    The child leads its own process group, and the whole group is killed when the probe ends
    or the bound hits, so a plugin's grandchildren cannot outlive the capture. The child's
    stderr goes to a file, not a pipe, so an open descendant cannot hold a read open.
    """
    cmd = _launch_command(argv, cwd)
    if cmd is None:
        return None, "failed:no_python_interpreter"
    command, path0 = cmd
    source = (Path(__file__).parent / "envcap_probe.py").read_text(encoding="utf-8")
    env = dict(environ)
    with tempfile.TemporaryDirectory(prefix="bth-envcap-") as tmp:
        out_path = Path(tmp) / "probe.json"
        env["BTH_PROBE_OUT"] = str(out_path)
        env["BTH_PROBE_MODE"] = "all"
        env["BTH_PROBE_PLUGIN_GROUP"] = PLUGIN_GROUP
        env["BTH_PROBE_PLUGIN_TIMEOUT_S"] = repr(float(plugin_timeout_s))
        if tracked_packages:
            env["BTH_PROBE_PACKAGES"] = json.dumps(tracked_packages)
        else:
            env.pop("BTH_PROBE_PACKAGES", None)
        if path0:
            env["BTH_PROBE_PATH0"] = path0
        else:
            env.pop("BTH_PROBE_PATH0", None)
        status = "captured"
        with open(Path(tmp) / "probe.stderr", "wb") as err:
            try:
                proc = subprocess.Popen(
                    [*command, "-c", source],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=err,
                    start_new_session=True,
                )
            except OSError as exc:
                return None, f"failed:launch_{type(exc).__name__}"
            try:
                returncode = proc.wait(timeout=timeout_s)
                if returncode != 0:
                    status = f"failed:probe_exit_{returncode}"
            except subprocess.TimeoutExpired:
                status = "failed:timeout"
            # Whatever the outcome, nothing the probe started may outlive it. A process stuck in
            # uninterruptible I/O can survive SIGKILL, so the reap is bounded too.
            if not _kill_and_reap(proc):
                status = "failed:timeout_unreaped"
        if not out_path.is_file():
            return None, status if status != "captured" else "failed:no_output"
        try:
            state = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, "failed:unreadable_output"
        if status.startswith("failed:timeout") and state.get("running"):
            # The plugin that was running when the bound hit is the one that ran past it.
            state.setdefault("plugins", {})[state["running"]] = {"status": "failed:timeout"}
        return state, status


def _screen_plugins(plugins: Mapping[str, Any]) -> dict[str, Any]:
    """Re-check each plugin's shape and secret-scan its output. One plugin's failure is its own."""
    screened: dict[str, Any] = {}
    for name, result in sorted(plugins.items()):
        if not isinstance(result, dict) or not isinstance(result.get("status"), str):
            screened[name] = {"status": "failed:plugin_bad_shape"}
            continue
        if result["status"] != "captured":
            # Store the status only: whatever else the plugin put in the object is not kept.
            screened[name] = {"status": result["status"]}
            continue
        fields = result.get("fields")
        if not isinstance(fields, dict):
            screened[name] = {"status": "failed:plugin_bad_shape"}
            continue
        text = json.dumps(fields, sort_keys=True, default=str)
        # The leaves are the field VALUES. Status words are not part of the payload, and would
        # otherwise sit between two fragments of a split token.
        values = [entry.get("value") for entry in fields.values() if isinstance(entry, dict)]
        if _any_secret_in(list(_string_leaves(values))) or _is_secret(text):
            # One plugin fails; the value is not stored anywhere.
            screened[name] = {"status": "failed:secret_pattern"}
            continue
        screened[name] = {"status": "captured", "fields": fields}
    return screened


def _python_groups(
    state: dict[str, Any] | None, probe_status: str
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return (python, packages, plugins) groups from the probe state."""
    if state is None or not state.get("python"):
        failed = probe_status if probe_status.startswith("failed:") else "failed:no_probe_output"
        return (
            {"status": failed, "version": _field(failed), "facts": {}},
            {"status": failed, "packages": {}},
            {"status": failed, "plugins": {}},
        )
    facts = dict(state["python"])
    # Only a scan the probe FINISHED counts. A probe killed or failing mid-scan leaves
    # packages_done unset, and an empty package set then means "not scanned", not "none".
    if state.get("packages_done") is True:
        packages_group = {
            "status": "captured",
            "packages": dict(state.get("packages") or {}),
            "skipped": int(state.get("packages_skipped") or 0),
        }
    else:
        reason = (
            probe_status if probe_status.startswith("failed:") else "failed:packages_not_scanned"
        )
        packages_group = {"status": reason, "packages": {}}
    plugins_state = state.get("plugins")
    plugins = _screen_plugins(plugins_state if isinstance(plugins_state, dict) else {})
    # A probe that did not reach its end may have skipped plugins: say so, rather than let
    # their absence read as "no plugin registered".
    if state.get("done") is True:
        plugins_group: dict[str, Any] = {"status": "captured", "plugins": plugins}
    else:
        plugins_group = {
            "status": "failed:probe_incomplete",
            "plugins": plugins,
            "probe_error": state.get("error"),
        }
    if probe_status != "captured":
        plugins_group["probe_status"] = probe_status
    return (
        {
            "status": "captured",
            "version": _field("captured", facts.get("version")),
            "facts": facts,
        },
        packages_group,
        plugins_group,
    )


def _accelerator_group(
    packages: Mapping[str, str] | None, unknown_status: str, driver: dict[str, Any]
) -> dict[str, Any]:
    """Accelerator versions. Without a finished package scan they are unknown, not absent."""
    if packages is None:
        versions = {k: _field(unknown_status) for k in ("jax", "jaxlib", "torch", "cuda", "cudnn")}
    else:
        versions = {
            key: _field("captured", value) if value else _field("not_applicable")
            for key, value in _versions_from_packages(packages).items()
        }
    versions["driver"] = driver
    return versions


def _completeness(blob: Mapping[str, Any]) -> str:
    for dotted in POOL_CRITICAL_STATIC:
        group, _, key = dotted.partition(".")
        entry = blob.get(group, {}).get(key)
        status = entry.get("status") if isinstance(entry, dict) else None
        if status not in _COMPLETE_STATUSES:
            return PARTIAL
    editable_siblings = blob.get("editable_siblings")
    if isinstance(editable_siblings, Mapping):
        es_status = editable_siblings.get("status")
        if es_status not in (*_COMPLETE_STATUSES, None):
            return PARTIAL
        for sib in editable_siblings.get("siblings") or ():
            if not isinstance(sib, Mapping):
                return PARTIAL
            if sib.get("dirty") is None or not sib.get("commit"):
                return PARTIAL
            if sib.get("dirty") is True and sib.get("patch_status") != "stored":
                return PARTIAL
    return COMPLETE


@dataclass
class EnvCapture:
    """One capture. ``blob_bytes`` is the canonical JSON whose sha256 is ``blob_sha256``."""

    blob: dict[str, Any]
    blob_bytes: bytes
    blob_sha256: str
    completeness: str
    #: "parity_store" or "inline".
    storage: str
    #: ``failed:<reason>`` when the parity store was configured but could not take the blob,
    #: or the store configuration could not be read. The same string is in ``blob.storage``.
    store_error: str | None
    #: Flat dependency provenance dict (#2946 / #3701) when ``tracked_packages`` was non-empty.
    dependency_provenance: dict[str, object] | None = None

    @property
    def inline_json(self) -> str | None:
        return self.blob_bytes.decode("ascii") if self.storage == "inline" else None


@dataclass(frozen=True)
class _StorePlan:
    #: "parity_store" (a store is configured), "inline" (none), or "failed:<reason>".
    status: str
    path: Path | None = None
    max_files: int | None = None
    max_bytes: int | None = None


_UNSET = object()


def _plan_store(cwd: Path, environ: Mapping[str, str], store_override: Any = _UNSET) -> _StorePlan:
    """Resolve the parity store. Never raises: an unreadable configuration is a status."""
    from bathos.parity.store import ParityStore, ParityStoreConfigError, resolve_parity_store

    if store_override is not _UNSET:
        if store_override is None:
            return _StorePlan("inline")
        if isinstance(store_override, ParityStore):
            return _StorePlan(
                "parity_store",
                store_override.root,
                store_override.max_files,
                store_override.max_bytes,
            )
        return _StorePlan("parity_store", Path(store_override).resolve())

    try:
        resolution = resolve_parity_store(start_dir=cwd, env=environ)
    except ParityStoreConfigError as exc:
        logger.warning("parity store config is malformed (%s); env blob stored inline", exc)
        return _StorePlan("failed:parity_store_config")
    except Exception as exc:  # noqa: BLE001 - capture must not fail the run
        logger.warning("parity store could not be resolved (%s); env blob stored inline", exc)
        return _StorePlan(f"failed:{type(exc).__name__}")
    if resolution.path is None:
        return _StorePlan("inline")
    return _StorePlan("parity_store", resolution.path, resolution.max_files, resolution.max_bytes)


def _resolve_main_git_root(cwd: Path) -> Path | None:
    if not cwd.exists():
        return None
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", "-c", "core.useReplaceRefs=false", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            env=scrubbed,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return Path(proc.stdout.strip()).resolve()
    except OSError:
        return None


def _run_git_bytes(
    repo_root: Path, args: list[str], *, env: Mapping[str, str], timeout_s: float
) -> tuple[int, bytes] | None:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.useReplaceRefs=false", *args],
            cwd=str(repo_root),
            env=dict(env),
            capture_output=True,
            timeout=max(0.5, min(10.0, timeout_s)),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.returncode, proc.stdout


def _git_dirty_diff_bytes(repo_root: Path, timeout_s: float) -> tuple[bytes | None, str]:
    """Return ``(unified_diff_bytes, status)`` for *repo_root* without mutating its index."""
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    st = _run_git_bytes(
        repo_root,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        env=scrubbed,
        timeout_s=timeout_s,
    )
    if st is None:
        return None, "failed:git_status"
    rc, status_bytes = st
    if rc != 0:
        return None, f"failed:git_status_exit_{rc}"
    if not status_bytes:
        return b"", "clean"

    untracked: list[str] = []
    tokens = status_bytes.split(b"\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        if entry.startswith(b"?? "):
            untracked.append(entry[3:].decode("utf-8", errors="surrogateescape"))
        elif entry[:1] in (b"R", b"C") or entry[1:2] in (b"R", b"C"):
            idx += 1  # rename/copy carries an extra NUL-terminated original path

    if not untracked:
        diff_res = _run_git_bytes(repo_root, ["diff", "--binary", "HEAD"], env=scrubbed, timeout_s=timeout_s)
        if diff_res is None:
            return None, "failed:git_diff"
        if diff_res[0] != 0:
            return None, f"failed:git_diff_exit_{diff_res[0]}"
        return diff_res[1], "ok"

    # Include untracked files in the unified diff using a throwaway copy of the git index.
    idx_res = _run_git_bytes(repo_root, ["rev-parse", "--git-path", "index"], env=scrubbed, timeout_s=timeout_s)
    if idx_res is None or idx_res[0] != 0:
        return None, "failed:git_index_path"
    rel_idx = idx_res[1].decode("utf-8", errors="surrogateescape").strip()
    orig_index = Path(rel_idx) if Path(rel_idx).is_absolute() else repo_root / rel_idx
    with tempfile.TemporaryDirectory(prefix="bth-sibidx-") as tmp:
        tmp_index = Path(tmp) / "index"
        if orig_index.is_file():
            shutil.copy2(orig_index, tmp_index)
        idx_env = {**scrubbed, "GIT_INDEX_FILE": str(tmp_index)}
        add_res = _run_git_bytes(
            repo_root, ["add", "-N", "--", *untracked], env=idx_env, timeout_s=timeout_s
        )
        if add_res is None or add_res[0] != 0:
            return None, "failed:git_add_intent"
        diff_res = _run_git_bytes(
            repo_root, ["diff", "--binary", "HEAD"], env=idx_env, timeout_s=timeout_s
        )
        if diff_res is None:
            return None, "failed:git_diff"
        if diff_res[0] != 0:
            return None, f"failed:git_diff_exit_{diff_res[0]}"
        return diff_res[1], "ok"


def _checkout_facts(directory: Path | None) -> dict[str, Any]:
    """Root, commit and dirty flag of the git checkout holding *directory*."""
    root = None if directory is None else _resolve_main_git_root(directory)
    if root is None:
        return {"status": "not_applicable"}
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    head = _run_git_bytes(root, ["rev-parse", "HEAD"], env=scrubbed, timeout_s=2.0)
    tree = _run_git_bytes(root, ["status", "--porcelain"], env=scrubbed, timeout_s=2.0)
    commit = head[1].decode("ascii", "replace").strip() if head and head[0] == 0 else None
    dirty = bool(tree[1].strip()) if tree and tree[0] == 0 else None
    return {
        "status": "captured" if commit and dirty is not None else "failed:git_unverified",
        "git_root": str(root),
        "commit": commit,
        "dirty": dirty,
    }


def _editable_siblings_group(
    state: dict[str, Any] | None,
    probe_status: str,
    cwd: Path,
    plan: _StorePlan,
    deadline: float,
) -> dict[str, Any]:
    """Build ``editable_siblings`` group and store secret-free patches for dirty siblings."""
    if state is None:
        reason = probe_status if probe_status.startswith("failed:") else "failed:no_probe_output"
        return {"status": reason, "siblings": []}
    if state.get("editable_packages_done") is not True and state.get("done") is not True:
        reason = (
            probe_status
            if probe_status.startswith("failed:")
            else "failed:editable_packages_not_scanned"
        )
        return {"status": reason, "siblings": []}

    raw_editables = state.get("editable_packages") or []
    main_git_root = _resolve_main_git_root(cwd)
    cwd_resolved = cwd.resolve()

    # Cache diff/scan/store outcome per git_root in case multiple editable dists share one repo.
    repo_outcomes: dict[str, tuple[str, str | None]] = {}
    siblings: list[dict[str, Any]] = []
    has_unverified = False
    for item in raw_editables:
        if not isinstance(item, Mapping):
            continue
        ed_path_raw = item.get("path")
        git_root_raw = item.get("git_root")
        sib_root: Path | None = None
        if isinstance(git_root_raw, str) and git_root_raw.strip():
            with contextlib.suppress(OSError):
                sib_root = Path(git_root_raw).resolve()
        if sib_root is None:
            ed_resolved: Path | None = None
            if isinstance(ed_path_raw, str) and ed_path_raw.strip():
                with contextlib.suppress(OSError):
                    ed_resolved = Path(ed_path_raw).resolve()
            if main_git_root is None and ed_resolved is not None and ed_resolved == cwd_resolved:
                continue
            has_unverified = True
            siblings.append(
                {
                    "package": str(item.get("package") or ""),
                    "version": item.get("version"),
                    "path": ed_path_raw,
                    "git_root": None,
                    "commit": None,
                    "dirty": None,
                    "status": "failed:git_unverified",
                    "patch_status": "failed:git_unverified",
                    "patch_sha256": None,
                }
            )
            continue
        if main_git_root is not None and sib_root == main_git_root:
            continue
        if main_git_root is None and sib_root == cwd_resolved:
            continue

        commit = item.get("commit")
        dirty = item.get("dirty")
        root_key = str(sib_root)

        if commit is None or dirty is None:
            patch_status, patch_sha = "failed:git_unverified", None
        elif dirty is False:
            patch_status, patch_sha = "not_applicable", None
        elif plan.status == "inline":
            patch_status, patch_sha = "store_off", None
        elif plan.status != "parity_store":
            patch_status, patch_sha = plan.status, None
        elif root_key in repo_outcomes:
            patch_status, patch_sha = repo_outcomes[root_key]
        else:
            remaining = max(0.5, deadline - time.monotonic())
            diff_bytes, diff_status = _git_dirty_diff_bytes(sib_root, remaining)
            if diff_bytes is None:
                patch_status, patch_sha = diff_status, None
            elif diff_status == "clean" or not diff_bytes:
                patch_status, patch_sha = "failed:empty_dirty_diff", None
            elif _is_secret(diff_bytes.decode("utf-8", errors="replace")):
                # Security invariant: omit patch from the parity store when any secret matches.
                patch_status, patch_sha = "failed:secret_in_patch", None
            else:
                patch_digest = hashlib.sha256(diff_bytes).hexdigest()
                outcome = _put_bounded(plan, diff_bytes, patch_digest, deadline)
                if outcome is None:
                    patch_status, patch_sha = "stored", patch_digest
                else:
                    patch_status, patch_sha = outcome, None
            repo_outcomes[root_key] = (patch_status, patch_sha)

        if patch_status == "failed:git_unverified":
            has_unverified = True
        siblings.append(
            {
                "package": str(item.get("package") or ""),
                "version": item.get("version"),
                "path": ed_path_raw,
                "git_root": root_key,
                "commit": commit,
                "dirty": dirty,
                "checkout_import": item.get("checkout_import"),
                "patch_status": patch_status,
                "patch_sha256": patch_sha,
            }
        )

    return {
        "status": "failed:git_unverified" if has_unverified else ("captured" if siblings else "not_applicable"),
        "siblings": siblings,
    }


def _editable_in_checkout_group(state: dict[str, Any] | None, cwd: Path) -> dict[str, Any]:
    """Editable packages installed from the working folder's own repository.

    ``editable_siblings`` leaves these out, being about other repositories. A port run from its own
    checkout, the usual layout, is one of them, so their import check is recorded here.
    """
    raw = (state or {}).get("editable_packages")
    main_git_root = _resolve_main_git_root(cwd)
    packages: list[dict[str, Any]] = []
    for item in raw or ():
        if main_git_root is None or not isinstance(item, Mapping):
            continue
        git_root = item.get("git_root")
        if not isinstance(git_root, str) or not git_root.strip():
            continue
        if Path(git_root).resolve() != main_git_root:
            continue
        packages.append(
            {
                "package": str(item.get("package") or ""),
                "git_root": str(main_git_root),
                "commit": item.get("commit"),
                "dirty": item.get("dirty"),
                "checkout_import": item.get("checkout_import"),
            }
        )
    return {"status": "captured" if packages else "not_applicable", "packages": packages}


def _build(parts: dict[str, Any], storage_status: str) -> tuple[dict[str, Any], bytes, str]:
    blob: dict[str, Any] = {
        "schema": BLOB_SCHEMA,
        "completeness_scope": COMPLETENESS_SCOPE,
        "storage": {"status": storage_status},
        **parts,
    }
    blob["env_completeness"] = _completeness(blob)
    blob_bytes = canonical_json(blob)
    return blob, blob_bytes, hashlib.sha256(blob_bytes).hexdigest()


def _put_bounded(plan: _StorePlan, blob_bytes: bytes, digest: str, deadline: float) -> str | None:
    """Write the blob to the parity store, but never past the capture deadline.

    Returns None on success, else the failure status. A write that has not finished by the
    deadline gives ``failed:deadline``; the caller keeps the blob inline. An expired deadline
    skips the write entirely. The write runs on a daemon thread, so a hung filesystem cannot
    hold the run; a write that is still in progress after the run returns can only add a
    content-addressed blob that the row does not reference.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "failed:deadline"
    outcome: list[str | None] = []

    def write() -> None:
        try:
            from bathos.parity.store import ParityStore

            if plan.path is None:
                raise RuntimeError("parity_store plan without a path")
            store = ParityStore(plan.path, max_files=plan.max_files, max_bytes=plan.max_bytes)
            if store.put_bytes(blob_bytes) != digest:
                raise RuntimeError("store digest differs from the canonical blob digest")
            outcome.append(None)
        except Exception as exc:  # noqa: BLE001 - fall back to inline, never fail the run
            logger.warning("env blob not stored in the parity store (%s); inline", exc)
            outcome.append(f"failed:{type(exc).__name__}")

    worker = threading.Thread(target=write, name="bth-envcap-store", daemon=True)
    worker.start()
    worker.join(remaining)
    if worker.is_alive():
        return "failed:deadline"
    return outcome[0] if outcome else "failed:deadline"


def _extract_dependency_provenance(
    tracked_packages: list[str] | None,
    cwd: Path,
    state: dict[str, Any] | None,
    probe_status: str,
) -> dict[str, object] | None:
    """Build the flat dependency provenance dict from the unified probe state."""
    if not tracked_packages:
        return None
    if probe_status == "failed:no_python_interpreter":
        return build_dependency_provenance(
            tracked_packages,
            cwd,
            probe_python=None,
            packages_facts=None,
            probe_status="no_python_interpreter_in_command",
        )
    probe_python = (
        str((state.get("python") or {}).get("executable") or "") or None
        if isinstance(state, dict)
        else None
    )
    if (
        isinstance(state, dict)
        and state.get("dependency_provenance_done") is True
        and isinstance(state.get("dependency_provenance"), list)
    ):
        return build_dependency_provenance(
            tracked_packages,
            cwd,
            probe_python=probe_python,
            packages_facts=state["dependency_provenance"],
            probe_status="ok",
        )
    dep_status = (
        probe_status
        if probe_status.startswith("failed:")
        else "failed:dependency_provenance_not_scanned"
    )
    return build_dependency_provenance(
        tracked_packages,
        cwd,
        probe_python=probe_python,
        packages_facts=None,
        probe_status=dep_status,
    )


def _fallback(
    error: BaseException,
    tracked_packages: list[str] | None = None,
    cwd: Path | None = None,
) -> EnvCapture:
    """The blob recording that capture itself failed. Built without any call that can fail."""
    blob: dict[str, Any] = {
        "schema": BLOB_SCHEMA,
        "completeness_scope": COMPLETENESS_SCOPE,
        "capture_error": f"failed:{type(error).__name__}",
        "storage": {"status": "inline"},
        "env_completeness": PARTIAL,
    }
    blob_bytes = canonical_json(blob)
    dep_prov = (
        build_dependency_provenance(
            tracked_packages,
            cwd or Path("."),
            probe_python=None,
            packages_facts=None,
            probe_status=f"error: {type(error).__name__}: {error}",
        )
        if tracked_packages
        else None
    )
    return EnvCapture(
        blob=blob,
        blob_bytes=blob_bytes,
        blob_sha256=hashlib.sha256(blob_bytes).hexdigest(),
        completeness=PARTIAL,
        storage="inline",
        store_error=None,
        dependency_provenance=dep_prov,
    )


def capture_env(
    *,
    argv: list[str],
    cwd: Path,
    git: Any,
    lock_sha256: str | None,
    sidecar_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    settings: EnvCaptureSettings | None = None,
    deadline: float | None = None,
    allow_off: bool = False,
    plugin_timeout_s: float | None = None,
    tracked_packages: list[str] | None = None,
    store: Any = _UNSET,
    script_path: Path | None = None,
) -> EnvCapture | None:
    """Capture, build and store the env blob for one run. Never raises.

    Returns None only when the run asked for ``env_capture = "off"`` AND ``allow_off`` is set
    (the caller passes ``True`` for exploratory runs). Otherwise an "off" request is refused and
    recorded in the blob. ``deadline`` is a ``time.monotonic()`` instant; by default the budget
    starts now. ``environ`` (default ``os.environ``) is what the child sees and selects the
    parity store, through the same layers as ``resolve_parity_store``.
    """
    env = dict(os.environ if environ is None else environ)
    try:
        settings = settings or resolve_env_capture_settings(sidecar_path, cwd)
        if not settings.enabled:
            if allow_off:
                return None
            refusal = (
                '[provenance] env_capture = "off" is allowed only for exploratory runs '
                "(spec 261123 §6.1); capture stays on for this run"
            )
            settings = dataclasses.replace(settings, enabled=True, config_error=refusal)
        budget = settings.timeout_s
        if deadline is None:
            deadline = time.monotonic() + budget
        remaining = max(0.0, deadline - time.monotonic())
        # Keep a slice of the budget for nvidia-smi, so the total stays within the budget.
        reserve = min(NVIDIA_SMI_TIMEOUT_S, 0.2 * remaining)
        plugin_bound = (
            min(PLUGIN_TIMEOUT_S, budget) if plugin_timeout_s is None else plugin_timeout_s
        )
        state, probe_status = _run_probe(
            argv,
            cwd,
            env,
            max(0.5, remaining - reserve),
            plugin_bound,
            tracked_packages=tracked_packages,
        )
        dep_prov = _extract_dependency_provenance(tracked_packages, cwd, state, probe_status)
        driver = _nvidia_smi_driver(
            max(0.5, min(NVIDIA_SMI_TIMEOUT_S, deadline - time.monotonic()))
        )
        py, packages_group, plugins_group = _python_groups(state, probe_status)
        scanned = packages_group["status"] == "captured"
        no_python = probe_status == "failed:no_python_interpreter"
        argv0 = Path(argv[0]).name if argv else ""
        child_bathos = (
            state.get("bathos")
            if isinstance(state, dict) and "bathos" in state
            else {"status": probe_status}
        )
        plan = _plan_store(cwd, env, store_override=store)
        editable_siblings = _editable_siblings_group(state, probe_status, cwd, plan, deadline)
        parts: dict[str, Any] = {
            "capture_settings": {
                "budget_s": budget,
                "source": settings.source,
                "config_error": settings.config_error,
            },
            "host": _host_group(),
            "python": py,
            "packages": packages_group,
            "editable_siblings": editable_siblings,
            "editable_in_checkout": _editable_in_checkout_group(state, cwd),
            "accelerators": _accelerator_group(
                packages_group["packages"] if scanned else None,
                str(packages_group["status"]),
                driver,
            ),
            "bathos": {
                "status": "captured",
                "launcher": get_bathos_identity().to_dict(),
                "child": child_bathos,
            },
            "launcher": {"status": "captured", "argv0": argv0, "python": not no_python},
            "foreign_runtime": (
                {"status": "captured", "engine": argv0, "version": _field("failed:not_probed")}
                if no_python
                else {"status": "not_applicable"}
            ),
            "lock": {
                "status": "captured" if lock_sha256 else "absent",
                "sha256": lock_sha256,
            },
            "git": _git_group(git),
            # The run script's repository and the working folder's, which can differ.
            "checkouts": {
                "script": _checkout_facts(None if script_path is None else script_path.parent),
                "working_dir": _checkout_facts(cwd),
            },
            "scheduler": _scheduler_group(env),
            "env": _env_group(env),
            "plugins": plugins_group,
        }
        # Every stored string is scanned, not only plugin output and allowlisted values: paths
        # (import_path, executable, venv), launcher and foreign-runtime fields, git and host text.
        parts = _redact_tree(parts)
        blob, blob_bytes, digest = _build(parts, plan.status)
        storage, storage_status = "inline", plan.status
        if plan.status == "parity_store":
            outcome = _put_bounded(plan, blob_bytes, digest, deadline)
            if outcome is None:
                storage, storage_status = "parity_store", "parity_store"
            else:
                # Inline fallback. The status is recorded in the blob and in store_error.
                storage_status = outcome
                blob, blob_bytes, digest = _build(parts, storage_status)
        return EnvCapture(
            blob=blob,
            blob_bytes=blob_bytes,
            blob_sha256=digest,
            completeness=str(blob["env_completeness"]),
            storage=storage,
            store_error=storage_status if storage_status.startswith("failed:") else None,
            dependency_provenance=dep_prov,
        )
    except Exception as exc:  # noqa: BLE001 - capture must never fail the run
        logger.warning("env capture failed: %s", exc)
        return _fallback(exc, tracked_packages=tracked_packages, cwd=cwd)
