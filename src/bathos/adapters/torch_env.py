"""PyTorch environment-capture entry points for bathos static and compared-call hooks (WP13).

Exposes two entry points registered in ``pyproject.toml``:

- ``bathos.env_capture`` -> :func:`capture_env` (static pre-run capture: bounded
  well under 10s, never raises, and never imports ``torch`` or initializes CUDA).
- ``bathos.compared_call_env`` -> :func:`capture_compared_call_env` (in-process
  ``compared_call`` capture when ``torch`` is already loaded in ``sys.modules``:
  records torch runtime flags, CUDA/cuDNN versions, device names, and
  ``normalize_device_kind`` for visible CUDA devices).

Every returned mapping follows ``bathos.envcap_probe``'s plugin shape:
``dict[str, {"status": "captured" | "absent" | "not_applicable" | "failed:...", "value": <JSON>}]``.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
import warnings
from collections.abc import Callable
from typing import Any

from cisternal_core.probe.record import normalize_device_kind

_MAX_REASON_CHARS = 240


def _safe_reason(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:_MAX_REASON_CHARS]}"


def _dist_version_entry(dist_name: str, *, fallback: str | None = None) -> dict[str, Any]:
    """Read package version from ``importlib.metadata`` without importing the package."""
    try:
        ver = importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        if fallback is not None:
            return {"status": "captured", "value": str(fallback)}
        return {"status": "absent", "value": None, "reason": f"{dist_name}_not_installed"}
    except Exception as exc:  # noqa: BLE001 - capture must never raise
        return {
            "status": f"failed:{type(exc).__name__}",
            "value": None,
            "reason": _safe_reason(exc),
        }
    return {"status": "captured", "value": str(ver)}


def _prefix_dist_version(prefix: str) -> str | None:
    """Return version of first installed distribution matching *prefix* without importing."""
    try:
        matches: list[tuple[str, str]] = []
        for dist in importlib.metadata.distributions():
            try:
                raw_name = dist.metadata["Name"]
                ver = dist.version
            except Exception:  # noqa: BLE001
                continue
            if not raw_name:
                continue
            norm = raw_name.lower().replace("_", "-").replace(".", "-")
            if norm.startswith(prefix):
                matches.append((norm, str(ver)))
        if matches:
            matches.sort()
            return matches[0][1]
    except Exception:  # noqa: BLE001
        return None
    return None


def _torch_install_state() -> tuple[Any | None, bool]:
    """Return ``(loaded_torch_module_or_None, is_installed)`` without importing ``torch``."""
    if "torch" in sys.modules:
        mod = sys.modules["torch"]
        if mod is None:
            return None, False
        return mod, True
    try:
        importlib.metadata.version("torch")
    except importlib.metadata.PackageNotFoundError:
        return None, False
    except Exception:  # noqa: BLE001
        return None, False
    return None, True


def _torch_cuda_initialized(torch_mod: Any) -> bool:
    """True only when ``torch`` is loaded and CUDA is already initialized."""
    if torch_mod is None:
        return False
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None:
        return False
    is_init = getattr(cuda, "is_initialized", None)
    if not callable(is_init):
        return False
    try:
        return bool(is_init())
    except Exception:  # noqa: BLE001 - treat unreadable CUDA state as uninitialized
        return False


def _read_tf32_matmul(torch_mod: Any) -> bool:
    matmul = torch_mod.backends.cuda.matmul
    prec = getattr(matmul, "fp32_precision", None)
    if isinstance(prec, str):
        norm = prec.strip().lower()
        if norm == "tf32":
            return True
        if norm in {"ieee", "highest"}:
            return False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return bool(matmul.allow_tf32)


def _read_tf32_cudnn(torch_mod: Any) -> bool:
    cudnn = torch_mod.backends.cudnn
    prec = getattr(cudnn, "fp32_precision", None)
    if not isinstance(prec, str):
        conv = getattr(cudnn, "conv", None)
        prec = getattr(conv, "fp32_precision", None) if conv is not None else None
    if isinstance(prec, str):
        norm = prec.strip().lower()
        if norm == "tf32":
            return True
        if norm in {"ieee", "highest"}:
            return False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return bool(cudnn.allow_tf32)


def _capture_loaded_torch(torch_mod: Any, *, static_probe: bool) -> dict[str, dict[str, Any]]:
    """Read runtime fields and (if CUDA is already initialized) normalized GPU devices."""
    out: dict[str, dict[str, Any]] = {}

    def _cap(name: str, reader: Callable[[], Any]) -> None:
        try:
            val = reader()
        except AttributeError:
            out[name] = {"status": "not_applicable", "value": None, "reason": "attr_unavailable"}
        except Exception as exc:  # noqa: BLE001 - capture must never raise
            out[name] = {
                "status": f"failed:{type(exc).__name__}",
                "value": None,
                "reason": _safe_reason(exc),
            }
        else:
            out[name] = {"status": "captured", "value": val}

    raw_ver = getattr(torch_mod, "__version__", None)
    if raw_ver is not None:
        torch_ver_entry = {"status": "captured", "value": str(raw_ver)}
    else:
        try:
            ver = importlib.metadata.version("torch")
        except importlib.metadata.PackageNotFoundError:
            torch_ver_entry = {
                "status": "not_applicable",
                "value": None,
                "reason": "torch_version_unavailable",
            }
        except Exception as exc:  # noqa: BLE001 - capture must never raise
            torch_ver_entry = {
                "status": f"failed:{type(exc).__name__}",
                "value": None,
                "reason": _safe_reason(exc),
            }
        else:
            torch_ver_entry = {"status": "captured", "value": str(ver)}
    out["torch_version"] = torch_ver_entry
    _cap("cuda_version", lambda: getattr(torch_mod.version, "cuda", None))
    _cap("cudnn_version", lambda: torch_mod.backends.cudnn.version())
    _cap("deterministic_algorithms", lambda: bool(torch_mod.are_deterministic_algorithms_enabled()))
    _cap(
        "deterministic_algorithms_warn_only",
        lambda: bool(torch_mod.is_deterministic_algorithms_warn_only_enabled()),
    )
    _cap("tf32_matmul", lambda: _read_tf32_matmul(torch_mod))
    _cap("tf32_cudnn", lambda: _read_tf32_cudnn(torch_mod))
    _cap("default_dtype", lambda: str(torch_mod.get_default_dtype()))
    _cap("cudnn_deterministic", lambda: bool(torch_mod.backends.cudnn.deterministic))
    _cap("cudnn_benchmark", lambda: bool(torch_mod.backends.cudnn.benchmark))
    _cap("num_threads", lambda: int(torch_mod.get_num_threads()))
    _cap("cublas_workspace_config", lambda: os.environ.get("CUBLAS_WORKSPACE_CONFIG"))
    _cap("cuda_initialized", lambda: bool(torch_mod.cuda.is_initialized()))

    cuda_init_entry = out["cuda_initialized"]
    cuda_init = cuda_init_entry.get("status") == "captured" and cuda_init_entry.get("value") is True

    if not cuda_init:
        reason = (
            "cuda_not_initialised"
            if cuda_init_entry.get("status") == "captured"
            else str(cuda_init_entry.get("reason") or "cuda_unavailable")
        )
        out["device_kind"] = {"status": "not_applicable", "value": None, "reason": reason}
        out["device_kinds"] = {"status": "not_applicable", "value": None, "reason": reason}
        out["device_names"] = {"status": "not_applicable", "value": None, "reason": reason}
        out["torch_backend"] = {
            "status": "not_applicable" if static_probe else "captured",
            "value": {
                "status": "not_initialised",
                "cuda_initialized": False,
                "default_dtype": out["default_dtype"]["value"],
                "deterministic_algorithms": out["deterministic_algorithms"]["value"],
                "deterministic_algorithms_warn_only": out["deterministic_algorithms_warn_only"][
                    "value"
                ],
                "tf32_matmul": out["tf32_matmul"]["value"],
                "tf32_cudnn": out["tf32_cudnn"]["value"],
                "torch_version": out["torch_version"]["value"],
                "cuda_version": out["cuda_version"]["value"],
                "cudnn_version": out["cudnn_version"]["value"],
            },
            **({"reason": reason} if static_probe else {}),
        }
        return out

    try:
        try:
            cur_idx = int(torch_mod.cuda.current_device())
        except AttributeError:
            cur_idx = 0
        try:
            count = int(torch_mod.cuda.device_count())
            indices = list(range(count)) if count > 0 else [cur_idx]
        except AttributeError:
            indices = [cur_idx]

        raw_names: list[str] = []
        norm_kinds: list[str] = []
        device_details: list[dict[str, Any]] = []
        current_raw_name: str | None = None
        current_norm_kind: str | None = None

        for idx in indices:
            raw_name = str(torch_mod.cuda.get_device_name(idx) or "unknown")
            norm_kind = normalize_device_kind(raw_name)
            raw_names.append(raw_name)
            norm_kinds.append(norm_kind)
            device_details.append(
                {
                    "id": idx,
                    "platform": "cuda",
                    "raw_device_kind": raw_name,
                    "device_kind": norm_kind,
                }
            )
            if idx == cur_idx:
                current_raw_name = raw_name
                current_norm_kind = norm_kind

        if current_norm_kind is None and norm_kinds:
            current_raw_name = raw_names[0]
            current_norm_kind = norm_kinds[0]
    except Exception as exc:  # noqa: BLE001 - capture must never raise
        reason = _safe_reason(exc)
        status = f"failed:{type(exc).__name__}"
        out["torch_backend"] = {"status": status, "value": None, "reason": reason}
        out["device_kind"] = {"status": status, "value": None, "reason": reason}
        out["device_kinds"] = {"status": status, "value": None, "reason": reason}
        out["device_names"] = {"status": status, "value": None, "reason": reason}
        return out

    out["device_names"] = {"status": "captured", "value": raw_names}
    out["device_kinds"] = {"status": "captured", "value": norm_kinds}
    out["devices"] = {"status": "captured", "value": device_details}
    if current_norm_kind is not None:
        out["device_kind"] = {"status": "captured", "value": current_norm_kind}
        out["raw_device_kind"] = {"status": "captured", "value": current_raw_name}
    else:
        out["device_kind"] = {"status": "absent", "value": None, "reason": "no_devices"}
        out["raw_device_kind"] = {"status": "absent", "value": None, "reason": "no_devices"}

    out["torch_backend"] = {
        "status": "captured",
        "value": {
            "status": "initialised",
            "cuda_initialized": True,
            "default_dtype": out["default_dtype"]["value"],
            "deterministic_algorithms": out["deterministic_algorithms"]["value"],
            "deterministic_algorithms_warn_only": out["deterministic_algorithms_warn_only"][
                "value"
            ],
            "tf32_matmul": out["tf32_matmul"]["value"],
            "tf32_cudnn": out["tf32_cudnn"]["value"],
            "torch_version": out["torch_version"]["value"],
            "cuda_version": out["cuda_version"]["value"],
            "cudnn_version": out["cudnn_version"]["value"],
            "device_count": len(device_details),
        },
    }
    return out


def capture_env() -> dict[str, dict[str, Any]]:
    """Static ``bathos.env_capture`` entry point (spec 261123 §8.2 contract 1, WP13).

    Never raises, never imports ``torch``, and never initializes CUDA devices:
    - If ``torch`` is not installed: returns ``not_applicable`` with ``reason="torch_absent"``.
    - If ``torch`` is installed but not loaded: reads package metadata via
      ``importlib.metadata`` and returns ``not_applicable`` with ``reason="not_initialised"``.
    - If ``torch`` is already loaded in ``sys.modules``: reads runtime flags without
      initializing CUDA if uninitialized, or full CUDA device details if already initialized.
    """
    try:
        torch_mod, torch_installed = _torch_install_state()
        if not torch_installed:
            return {
                "torch_version": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_absent",
                },
                "cuda_version": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_absent",
                },
                "cudnn_version": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_absent",
                },
                "torch_backend": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_absent",
                },
                "device_kinds": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_absent",
                },
            }

        if torch_mod is not None:
            return _capture_loaded_torch(torch_mod, static_probe=True)

        torch_ver_entry = _dist_version_entry("torch")
        cuda_ver = _prefix_dist_version("nvidia-cuda-runtime")
        cudnn_ver = _prefix_dist_version("nvidia-cudnn")
        return {
            "torch_version": torch_ver_entry,
            "cuda_version": (
                {"status": "captured", "value": cuda_ver}
                if cuda_ver is not None
                else {"status": "not_applicable", "value": None, "reason": "not_initialised"}
            ),
            "cudnn_version": (
                {"status": "captured", "value": cudnn_ver}
                if cudnn_ver is not None
                else {"status": "not_applicable", "value": None, "reason": "not_initialised"}
            ),
            "torch_backend": {
                "status": "not_applicable",
                "value": {
                    "status": "not_initialised",
                    "torch_version": torch_ver_entry["value"],
                    "cuda_version": cuda_ver,
                    "cudnn_version": cudnn_ver,
                },
                "reason": "not_initialised",
            },
            "device_kinds": {
                "status": "not_applicable",
                "value": None,
                "reason": "not_initialised",
            },
        }
    except Exception as exc:  # noqa: BLE001 - §8.2 contract 1: must never raise
        reason = _safe_reason(exc)
        status = f"failed:{type(exc).__name__}"
        return {
            "torch_backend": {"status": status, "value": None, "reason": reason},
            "device_kinds": {"status": status, "value": None, "reason": reason},
        }


def capture_compared_call_env() -> dict[str, dict[str, Any]]:
    """In-process ``bathos.compared_call_env`` hook for a loaded PyTorch runtime (WP13).

    Reads from ``sys.modules["torch"]`` only (never imports ``torch`` and never
    initializes CUDA) and never raises.
    """
    try:
        torch_mod = sys.modules.get("torch")
        if torch_mod is None:
            return {
                "torch_backend": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_not_loaded",
                },
                "device_kind": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_not_loaded",
                },
                "device_kinds": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_not_loaded",
                },
                "device_names": {
                    "status": "not_applicable",
                    "value": None,
                    "reason": "torch_not_loaded",
                },
            }
        return _capture_loaded_torch(torch_mod, static_probe=False)
    except Exception as exc:  # noqa: BLE001 - compared_call must never fail the wrapped call
        reason = _safe_reason(exc)
        status = f"failed:{type(exc).__name__}"
        return {
            "torch_backend": {"status": status, "value": None, "reason": reason},
            "device_kind": {"status": status, "value": None, "reason": reason},
            "device_kinds": {"status": status, "value": None, "reason": reason},
        }
