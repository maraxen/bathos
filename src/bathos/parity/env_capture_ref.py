"""Cross-interpreter reference environment-blob capture helper (WP12b, spec 261123 §6.4).

Stdlib-friendly helper to probe a separate reference Python interpreter/venv via
``envcap_probe.py``, store the resulting canonical ``bathos.env_blob/1`` into a parity
store, and return its 64-hex sha256 for ``write_cell_evidence(..., ref_env_blob_sha256=...)``.

Never imports ``numpy``, ``jax``, or ``torch``.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.env_capture import (
    DEFAULT_CAPTURE_BUDGET_S,
    EnvCaptureSettings,
    capture_env,
    pool_complete,
)
from bathos.git import _inside_git_work_tree, capture_run_git_state
from bathos.parity.store import (
    ParityStore,
    ParityStoreUnavailableError,
    resolve_parity_store,
)


class ReferenceEnvCaptureError(RuntimeError):
    """Raised when probing or storing a reference interpreter's env_blob fails."""


def _resolve_executable(python_executable: str | Path) -> str:
    raw = str(python_executable).strip()
    if not raw:
        raise ReferenceEnvCaptureError("python_executable must be a non-empty path or command name")
    candidate = Path(raw)
    if candidate.is_absolute() or os.sep in raw:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise ReferenceEnvCaptureError(
                f"Reference Python interpreter is missing or not executable: {raw!r}"
            )
        return str(candidate)
    found = shutil.which(raw)
    if not found:
        raise ReferenceEnvCaptureError(
            f"Reference Python interpreter could not be found on PATH: {raw!r}"
        )
    return found


def _resolve_target_cwd(py_path: Path, cwd: Path | None) -> Path:
    if cwd is not None:
        return Path(cwd)
    # Check the interpreter's own directory (without resolving symlinks out of a venv)
    # before falling back to the current working directory.
    parent = py_path.parent
    for cand in (parent, *parent.parents):
        if _inside_git_work_tree(cand):
            return cand
    return Path.cwd()


def capture_reference_env_blob(
    python_executable: str | Path,
    store: ParityStore | Path | str | None = None,
    *,
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    git: Any | None = None,
    lock_sha256: str | None = None,
    timeout_s: float = DEFAULT_CAPTURE_BUDGET_S,
    require_complete: bool = False,
) -> str:
    """Probe *python_executable* via ``envcap_probe.py``, store its ``env_blob/1``, and return sha256.

    Usable directly from Python before ``write_cell_evidence(..., ref_env_blob_sha256=...)``,
    or via ``bth parity capture-ref-env``.
    """
    exe_str = _resolve_executable(python_executable)
    py_path = Path(exe_str)
    eff_cwd = _resolve_target_cwd(py_path, cwd)
    base_env = dict(os.environ if environ is None else environ)

    if store is None:
        resolution = resolve_parity_store(start_dir=eff_cwd, env=base_env)
        if resolution.path is None:
            raise ParityStoreUnavailableError(resolution)
        parity_store = ParityStore(
            resolution.path,
            max_files=resolution.max_files,
            max_bytes=resolution.max_bytes,
        )
    elif isinstance(store, ParityStore):
        parity_store = store
    else:
        parity_store = ParityStore(Path(store).resolve())

    probe_env = dict(base_env)
    if environ is None:
        venv_root = py_path.parent.parent
        if (venv_root / "pyvenv.cfg").is_file():
            probe_env["VIRTUAL_ENV"] = str(venv_root)
        else:
            probe_env.pop("VIRTUAL_ENV", None)
    probe_env["BTH_PARITY_STORE"] = str(parity_store.root)

    eff_git = git if git is not None else capture_run_git_state(None, eff_cwd)
    cap = capture_env(
        argv=[exe_str, "-m", "site"],
        cwd=eff_cwd,
        git=eff_git,
        lock_sha256=lock_sha256,
        environ=probe_env,
        settings=EnvCaptureSettings(
            enabled=True,
            timeout_s=float(timeout_s),
            source="reference_env",
        ),
        allow_off=False,
        store=parity_store,
    )
    if cap is None:
        raise ReferenceEnvCaptureError(f"Env capture returned None for {exe_str!r}")
    py_status = (cap.blob.get("python") or {}).get("status")
    if py_status != "captured" or cap.blob.get("capture_error"):
        raise ReferenceEnvCaptureError(
            f"Reference interpreter probe failed for {exe_str!r}: "
            f"python={py_status!r}, error={cap.blob.get('capture_error')!r}"
        )
    if cap.storage != "parity_store":
        raise ReferenceEnvCaptureError(
            f"Reference env_blob was not written to parity store {parity_store.root}: "
            f"{cap.store_error or cap.storage}"
        )
    if require_complete and not pool_complete(cap.completeness):
        raise ReferenceEnvCaptureError(
            f"Reference env_blob {cap.blob_sha256} has env_completeness={cap.completeness!r}"
        )
    return cap.blob_sha256


__all__ = ["ReferenceEnvCaptureError", "capture_reference_env_blob"]
