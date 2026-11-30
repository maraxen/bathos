"""Runtime-environment capture for ``bth run`` (WP12a, spec 261123 §6).

Each run gets one canonical-JSON **env blob** describing the static environment it ran in:
host, python, installed packages, lockfile, git state, scheduler, the thread/precision
variables, accelerator versions and the output of any ``bathos.env_capture`` plugin. The
blob's sha256 goes in the run row (``env_blob_sha256``). The blob itself goes to the parity
store when one is configured, and is carried inline in the run row otherwise.

Rules this module keeps (spec §6.3, §6.4):

- Capture never fails a run. Every failure becomes a ``failed:<reason>`` status.
- A field that cannot be read is recorded by name, never as a silent "unknown".
- ``env_completeness`` is ``complete`` when every static pool-critical field is ``captured``
  or ``not_applicable``, and ``partial`` otherwise. The blob states its scope is ``static``:
  the runtime fields (WP12c) are not yet part of completeness.
- Environment VALUES are recorded only for an explicit allowlist (the thread/precision set of
  §6.2), and never when the name looks secret. Names of all variables are recorded, sorted.
- Python facts come from a child process in the script's own interpreter (``envcap_probe.py``),
  so they describe the environment the script runs in, not bathos's.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import platform
import re
import signal
import socket
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.dependency_provenance import _load_toml, _nearest, probe_command

logger = logging.getLogger(__name__)

BLOB_SCHEMA = "bathos.env_blob/1"
COMPLETENESS_SCOPE = "static"
PLUGIN_GROUP = "bathos.env_capture"

#: Total time bound for the child probe (spec §6.1), configurable via
#: ``[provenance] probe_timeout_s``. A cold ``uv run`` may need longer; that is a known limit.
DEFAULT_PROBE_TIMEOUT_S = 60.0
#: Bound for the ``nvidia-smi`` query, which runs in the parent and can hang on a bad driver.
NVIDIA_SMI_TIMEOUT_S = 10.0

#: Environment variables whose VALUES are recorded (spec §6.2 "Threads and precision env").
_VALUE_ALLOWLIST_PATTERNS = (
    "OMP_NUM_THREADS",
    "MKL_*",
    "OPENBLAS_*",
    "XLA_FLAGS",
    "XLA_PYTHON_CLIENT_*",
    "CUDA_VISIBLE_DEVICES",
    "TF_*",
    "CUBLAS_WORKSPACE_CONFIG",
)
_SECRET_NAME_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY|API_KEY|PRIVATE|AUTH|COOKIE|SESSION)",
    re.IGNORECASE,
)
#: Values that look like credentials whatever their name (spec §6.2: "never values matching
#: secret patterns"). A match drops the value and records ``failed:secret_pattern``.
_SECRET_VALUE_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]+|github_pat_\w+|sk-[A-Za-z0-9_-]{8,}|xox[abprs]-[A-Za-z0-9-]+"
    r"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|eyJ[\w-]+\.[\w-]+\.[\w-]+"
    r"|://[^/\s:@]+:[^/\s@]+@)"
)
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


@dataclass(frozen=True)
class EnvCaptureSettings:
    enabled: bool
    timeout_s: float
    #: Which layer decided: "default" or "<path> [provenance]".
    source: str
    config_error: str | None = None


def resolve_env_capture_settings(sidecar_path: Path | None, start: Path) -> EnvCaptureSettings:
    """``env_capture`` and ``probe_timeout_s`` from the sidecar's ``[provenance]`` table, then
    the nearest ``.bth.toml`` ``[provenance]`` table; the sidecar outranks ``.bth.toml`` per key.

    A malformed value falls back to the default and is recorded in ``config_error``, because
    capture must never fail the run.
    """
    enabled, timeout_s, source, error = True, DEFAULT_PROBE_TIMEOUT_S, "default", None
    candidates: list[Path] = []
    if sidecar_path is not None and sidecar_path.is_file():
        candidates.append(sidecar_path)
    bth_toml = _nearest(start, ".bth.toml")
    if bth_toml is not None:
        candidates.append(bth_toml)
    seen_enabled = seen_timeout = False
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
                error = f'{path} [provenance] env_capture must be "on" or "off", got {value!r}'
        if "probe_timeout_s" in section and not seen_timeout:
            seen_timeout = True
            value = section["probe_timeout_s"]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                timeout_s, source = float(value), f"{path} [provenance]"
            else:
                error = f"{path} [provenance] probe_timeout_s must be a positive number"
    return EnvCaptureSettings(enabled, timeout_s, source, error)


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
        elif _SECRET_VALUE_RE.search(environ[name]):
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


def _nvidia_smi_driver() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=NVIDIA_SMI_TIMEOUT_S,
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


def _run_probe(
    argv: list[str], cwd: Path, environ: Mapping[str, str], timeout_s: float
) -> tuple[dict[str, Any] | None, str]:
    """Run ``envcap_probe.py`` in the script's interpreter. Returns (state, probe_status).

    The child leads its own process group, so a plugin that spawns children cannot keep the
    bound open. The child's stderr goes to a file, not a pipe, for the same reason. On timeout
    the group is killed and the partial state file is still read.
    """
    cmd = probe_command(argv, cwd)
    if cmd is None:
        return None, "failed:no_python_interpreter"
    command, path0 = cmd
    source = (Path(__file__).parent / "envcap_probe.py").read_text(encoding="utf-8")
    env = dict(environ)
    with tempfile.TemporaryDirectory(prefix="bth-envcap-") as tmp:
        out_path = Path(tmp) / "probe.json"
        env["BTH_PROBE_OUT"] = str(out_path)
        env["BTH_PROBE_PLUGIN_GROUP"] = PLUGIN_GROUP
        if path0:
            env["BTH_PROBE_PATH0"] = path0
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
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                status = "failed:timeout"
        if not out_path.is_file():
            return None, status if status != "captured" else "failed:no_output"
        try:
            state = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, "failed:unreadable_output"
        if status == "failed:timeout" and state.get("running"):
            # The plugin that was running when the bound hit is the one that ran past it.
            state.setdefault("plugins", {})[state["running"]] = {"status": "failed:timeout"}
        return state, status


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
    plugins: dict[str, Any] = {"status": "captured", "plugins": state.get("plugins") or {}}
    if probe_status != "captured":
        plugins["probe_status"] = probe_status
    return (
        {
            "status": "captured",
            "version": _field("captured", facts.get("version")),
            "facts": facts,
        },
        packages_group,
        plugins,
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
            return "partial"
    return "complete"


@dataclass
class EnvCapture:
    """One capture. ``blob_bytes`` is the canonical JSON whose sha256 is ``blob_sha256``."""

    blob: dict[str, Any]
    blob_bytes: bytes
    blob_sha256: str
    completeness: str
    #: "parity_store" or "inline".
    storage: str
    #: ``failed:<reason>`` when the parity store was configured but could not take the blob.
    store_error: str | None

    @property
    def inline_json(self) -> str | None:
        return self.blob_bytes.decode("ascii") if self.storage == "inline" else None


def capture_env(
    *,
    argv: list[str],
    cwd: Path,
    git: Any,
    lock_sha256: str | None,
    sidecar_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    settings: EnvCaptureSettings | None = None,
) -> EnvCapture | None:
    """Capture, build and store the env blob for one run. Never raises.

    Returns None only when capture is turned off by configuration (``[provenance]
    env_capture = "off"``); the caller records that. ``environ`` (default ``os.environ``)
    is what the child sees and also selects the parity store, through the same layers as
    ``resolve_parity_store``.
    """
    env = dict(os.environ if environ is None else environ)
    try:
        settings = settings or resolve_env_capture_settings(sidecar_path, cwd)
        if not settings.enabled:
            return None
        state, probe_status = _run_probe(argv, cwd, env, settings.timeout_s)
        py, packages_group, plugins_group = _python_groups(state, probe_status)
        scanned = packages_group["status"] == "captured"
        raw_packages = packages_group["packages"] if scanned else None
        unknown_status = str(packages_group["status"])
        blob: dict[str, Any] = {
            "schema": BLOB_SCHEMA,
            "completeness_scope": COMPLETENESS_SCOPE,
            "capture_settings": {
                "probe_timeout_s": settings.timeout_s,
                "source": settings.source,
                "config_error": settings.config_error,
            },
            "host": _host_group(),
            "python": py,
            "packages": packages_group,
            "accelerators": _accelerator_group(raw_packages, unknown_status, _nvidia_smi_driver()),
            "lock": {
                "status": "captured" if lock_sha256 else "absent",
                "sha256": lock_sha256,
            },
            "git": _git_group(git),
            "scheduler": _scheduler_group(env),
            "env": _env_group(env),
            "plugins": plugins_group,
        }
        blob["env_completeness"] = _completeness(blob)
        blob_bytes = canonical_json(blob)
    except Exception as exc:  # noqa: BLE001 - capture must never fail the run
        logger.warning("env capture failed: %s", exc)
        blob = {
            "schema": BLOB_SCHEMA,
            "completeness_scope": COMPLETENESS_SCOPE,
            "capture_error": f"failed:{type(exc).__name__}",
            "env_completeness": "partial",
        }
        blob_bytes = canonical_json(blob)
    digest = hashlib.sha256(blob_bytes).hexdigest()
    storage, store_error = _store_blob(blob_bytes, digest, cwd, env)
    return EnvCapture(
        blob=blob,
        blob_bytes=blob_bytes,
        blob_sha256=digest,
        completeness=str(blob["env_completeness"]),
        storage=storage,
        store_error=store_error,
    )


def _store_blob(
    blob_bytes: bytes, digest: str, cwd: Path, environ: Mapping[str, str]
) -> tuple[str, str | None]:
    """Write the blob to the configured parity store. Returns (storage, store_error)."""
    from bathos.parity.store import ParityStore, ParityStoreConfigError, resolve_parity_store

    try:
        resolution = resolve_parity_store(start_dir=cwd, env=environ)
    except ParityStoreConfigError as exc:
        logger.warning("parity store config is malformed (%s); env blob stored inline", exc)
        return "inline", "failed:parity_store_config"
    if resolution.path is None:
        return "inline", None
    try:
        store = ParityStore(
            resolution.path, max_files=resolution.max_files, max_bytes=resolution.max_bytes
        )
        if store.put_bytes(blob_bytes) != digest:
            raise RuntimeError("store digest differs from the canonical blob digest")
    except Exception as exc:  # noqa: BLE001 - fall back to inline, never fail the run
        logger.warning("env blob not stored in the parity store (%s); storing inline", exc)
        return "inline", f"failed:{type(exc).__name__}"
    return "parity_store", None
