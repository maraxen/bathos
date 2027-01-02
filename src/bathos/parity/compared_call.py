"""Compared-call records and the in-process runtime snapshot (WP12c; spec 261123 §3.11.1, §6.1).

``compared_call(side=...)`` wraps each call a parity comparison makes. Every call appends a
compared-call record: the entry callable with the content hash of its defining file, canonical
input and output digests, a per-entry call count, the process id, the code key, and a runtime
snapshot of the frameworks the declaration names. The code key is ``deferred`` with a pointer to
the run's loaded-files record when the exit shim is active (WP56, file-hash provider); the key
itself is computed after the child exits. Otherwise it is ``absent``.

Standard library only. This module never imports numpy, jax or torch. A framework is read from
``sys.modules`` only when it is already loaded, and backends are never initialised to read them.

Recording never fails or hangs the wrapped call. The entry's own return value or exception passes
through unchanged. A failure while recording becomes a ``failed:<reason>`` value in the record.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import importlib.metadata
import inspect
import itertools
import json
import logging
import os
import re
import sys
import sysconfig
import warnings
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from bathos.parity.code_origin import CodeWatch, FileWatch, compiled_file, source_origin
from bathos.parity.npy_stdlib import (
    DTYPE_SPECS,
    RawArray,
    StringArray,
    canonical_array_digest,
    coerce_to_raw_array,
    coerce_to_stored_array,
)
from bathos.parity.pathdisplay import path_for_record

logger = logging.getLogger(__name__)

COMPARED_CALL_SCHEMA = "bathos.compared_call/1"
#: Frameworks whose runtime fields are read. ``other`` and ``none`` are declarable but have none.
RUNTIME_FRAMEWORKS = ("jax", "torch", "numpy")
DECLARABLE_FRAMEWORKS = frozenset({*RUNTIME_FRAMEWORKS, "other", "none"})
#: A defining file larger than this is not hashed in-line (recorded as ``failed:file_too_large``).
MAX_HASHED_FILE_BYTES = 64 * 1024 * 1024
#: Top-level packages of the entries this process has called (WP56). The exit shim reads it at exit.
ENTRY_PACKAGES: set[str] = set()
#: Env var the exit shim sets in the child (``exit_shim.prepare_shim``) and reads in its exit handler.
_SHIM_DIR_ENV = "BTH_SHIM_DIR"
#: Entry-point group for canonical graph/code-key providers (Decision D6; spec §8.2).
CODE_KEY_ENTRY_POINT_GROUP = "bathos.code_key"
#: Entry-point group for in-process compared-call environment plugins (WP13; spec §8.2).
COMPARED_CALL_ENV_ENTRY_POINT_GROUP = "bathos.compared_call_env"
_VALID_PLUGIN_FIELD_STATUSES = frozenset({"captured", "absent", "not_applicable"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")

_RUNTIME_FIELDS: dict[str, tuple[str, ...]] = {
    "jax": (
        "x64_enabled",
        "default_matmul_precision",
        "xla_flags",
        "platform",
        "device_kind",
        "default_device",
    ),
    "torch": (
        "deterministic_algorithms",
        "deterministic_algorithms_warn_only",
        "tf32_matmul",
        "tf32_cudnn",
        "default_dtype",
        "cuda_initialized",
        "device_kind",
    ),
    "numpy": (),
}


def _scrub(text: str, field: str) -> str:
    """Return *text*, or ``failed:secret_in_<field>`` when it matches a secret pattern.

    Reuses the env-capture value scan. If that scan cannot be loaded, the string is refused
    (fail closed) rather than stored unchecked.
    """
    try:
        from bathos.env_capture import _SECRET_VALUE_RE
    except Exception as exc:  # noqa: BLE001 - recording must not fail the run
        logger.warning("secret scan unavailable (%s); refusing to store %s", exc, field)
        return "failed:secret_scan_unavailable"
    if _SECRET_VALUE_RE.search(text):
        return f"failed:secret_in_{field}"
    return text


def _secret_name_status(field: str) -> str | None:
    """Fail-closed check whether *field* looks like a secret variable name."""
    try:
        from bathos.env_capture import _SECRET_NAME_RE
    except Exception as exc:  # noqa: BLE001 - recording must not fail the run
        logger.warning("secret name scan unavailable (%s); refusing to store %s", exc, field)
        return "failed:secret_scan_unavailable"
    if _SECRET_NAME_RE.search(field):
        return f"failed:secret_in_{field}"
    return None


def _canonical_bytes(tag: Any) -> bytes:
    return json.dumps(tag, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def digest_value(value: Any) -> str:
    """Canonical sha256 of a call input or output.

    Array-likes (NumPy, JAX, anything with ``dtype``, ``shape`` and ``tobytes``) use the cell-evidence
    array digest of ``npy_stdlib``. Mappings and lists or tuples recurse. Scalars are tagged by type,
    and floats by their exact hex form, so NaN and -0.0 digest deterministically.
    """
    if value is None:
        tag: Any = ["none"]
    elif isinstance(value, bool):
        tag = ["bool", value]
    elif isinstance(value, int):
        tag = ["int", str(value)]
    elif isinstance(value, float):
        tag = ["float", value.hex()]
    elif isinstance(value, str):
        tag = ["str", value]
    elif isinstance(value, bytes):
        tag = ["bytes", value.hex()]
    elif isinstance(value, Mapping):
        items = sorted(((str(k), digest_value(v)) for k, v in value.items()), key=lambda kv: kv[0])
        tag = ["map", items]
    elif isinstance(value, (list, tuple)):
        tag = ["seq", [digest_value(v) for v in value]]
    elif isinstance(value, StringArray):
        tag = ["array", value.canonical_digest()]
    else:
        tag = ["array", _array_digest(value)]
    return hashlib.sha256(_canonical_bytes(tag)).hexdigest()


#: Message of the TypeError raised for an array that is not a host buffer. ``_safe`` maps it to
#: ``failed:not_host_array``. A builtin type is used so the error-registration test has nothing to add.
NOT_HOST = "not_host_array"


def _array_digest(value: Any) -> str:
    """The cell-evidence array digest, computed over the host buffer without copying it.

    A device array is refused (``NOT_HOST``), never moved to the host. A big-endian array takes the
    copying path, because the canonical bytes are little-endian. A non-contiguous host array is copied
    once, through ``tobytes``.
    """
    if isinstance(value, StringArray):
        return value.canonical_digest()
    if isinstance(value, RawArray):
        return canonical_array_digest(value.dtype, value.shape, value.data)
    dtype = getattr(value, "dtype", None)
    shape = getattr(value, "shape", None)
    if dtype is None or shape is None:
        raise TypeError(f"unsupported type {type(value).__qualname__}")
    dtype_str = str(getattr(dtype, "str", None) or dtype)
    device = getattr(value, "device", None)
    # A device that is not CPU-like is refused before the buffer is touched. A CPU-like device falls
    # through to memoryview, which refuses an object with no host buffer.
    if device is not None and "cpu" not in str(device).lower():
        raise TypeError(NOT_HOST)
    if dtype_str.startswith(">"):
        raw = coerce_to_raw_array(value)
        return canonical_array_digest(raw.dtype, raw.shape, raw.data)
    try:
        view = memoryview(value)
    except TypeError as exc:
        raise TypeError(NOT_HOST) from exc
    if not view.c_contiguous:
        view = memoryview(value.tobytes(order="C"))
    # memoryview cannot cast a view with a zero in its shape.
    data = view.cast("B") if view.nbytes else b""
    return canonical_array_digest(dtype_str, [int(d) for d in shape], data)


#: Arrays of one returned value whose digests a record of the reference keeps.
MAX_OUTPUT_ARRAYS = 1024
#: Values looked at inside one returned value.
_MAX_OUTPUT_VALUES = 16 * MAX_OUTPUT_ARRAYS
#: Texts of one list that are also kept one by one.
_MAX_LIST_TEXTS = 64
#: A list of more scalars is not kept as one array.
_MAX_LIST_ITEMS = 1 << 20
_SCALARS = {float: "<f8", int: "<i8", bool: "|b1"}


def _stored_digest(value: Any) -> str:
    """The canonical digest that a sealed dump gives to the array *value*. Never moves a device array."""
    device = getattr(value, "device", None)
    if device is not None and "cpu" not in str(device).lower():
        raise TypeError(NOT_HOST)
    if str(getattr(value, "dtype", "")).startswith("torch.") and "bfloat16" not in str(value.dtype):
        # The host array of a CPU tensor, which is what can be stored.
        value = value.detach().numpy()
    if str(getattr(getattr(value, "dtype", None), "str", "")) in DTYPE_SPECS:
        try:
            return _array_digest(value)  # makes no copy
        except (TypeError, ValueError, BufferError):
            pass
    raw = coerce_to_stored_array(value)
    if isinstance(raw, StringArray):
        return raw.canonical_digest()
    return canonical_array_digest(raw.dtype, raw.shape, raw.data)


def _list_scalars(value: Any) -> tuple[Any, int]:
    """``(type, count)`` of the scalars in a list or tuple that holds nothing else; else ``(None, 0)``."""
    kinds: set[Any] = set()
    count = 0
    stack = [value]
    while stack:
        for item in stack.pop():
            if isinstance(item, (list, tuple)):
                if len(stack) > _MAX_OUTPUT_VALUES:
                    return None, 0
                stack.append(item)
                continue
            count += 1
            kinds.add(next((k for k in (bool, int, float, str) if isinstance(item, k)), None))
            if len(kinds) > 1 or None in kinds or count > _MAX_LIST_ITEMS:
                return None, 0
    return (kinds.pop() if kinds else float), count


def _scalars_digest(value: Any, kind: Any) -> str:
    """The digest of a scalar, or of a rectangular list of scalars, as ``numpy.asarray`` stores it."""
    if kind is str:
        return StringArray.from_sequence(value).canonical_digest()
    raw = RawArray.from_sequence(value, _SCALARS[kind])
    return canonical_array_digest(raw.dtype, raw.shape, raw.data)


def _is_row(value: Any) -> bool:
    """Whether an item of a list is a number or a row of numbers: a part of that list, no output."""
    if isinstance(value, (list, tuple)):
        return _list_scalars(value)[0] is not None
    if isinstance(value, str):
        return False
    return isinstance(value, (bool, int, float)) or getattr(value, "shape", None) == ()


def output_arrays(result: Any, inputs: Collection[str] = ()) -> dict[str, Any]:
    """The digest of each array inside *result*, as a sealed dump would store that array.

    ``output_sha256`` is one digest for the whole value, so it cannot tell whether an array of a
    returned tuple, mapping or dataclass is the one that a dump holds. A list counts as one array.
    Below a list only arrays and text count, not numbers and rows, whatever holds them. Outer values
    come first. ``partial`` means that something was left out: an unknown type, a device array or a
    long value; ``truncated`` that there were too many. ``inputs`` lists those of the digests in
    *inputs*, which the call was given.
    """
    found: dict[str, None] = {}
    whole = True
    truncated = False
    queue: deque[tuple[Any, bool]] = deque([(result, False)])  # with whether it is below a list
    seen: set[int] = set()
    left = _MAX_OUTPUT_VALUES
    while queue:
        value, listed = queue.popleft()
        if len(found) >= MAX_OUTPUT_ARRAYS or left <= 0:
            whole, truncated = False, True
            break
        left -= 1
        inner: Any = ()
        try:
            if value is None:
                continue
            if isinstance(value, (list, tuple, Mapping)) or dataclasses.is_dataclass(value):
                if id(value) in seen:
                    whole = False
                    continue
                seen.add(id(value))
            if listed and _is_row(value):
                whole = False
            elif isinstance(value, (StringArray, RawArray)) or hasattr(value, "dtype"):
                found[_stored_digest(value)] = None
            elif isinstance(value, (bool, int, float, str)):
                kind = next(k for k in (bool, int, float, str) if isinstance(value, k))
                found[_scalars_digest(value, kind)] = None
            elif isinstance(value, Mapping):
                inner = value.values()
            elif isinstance(value, (list, tuple)):
                kind, count = _list_scalars(value)
                inner = value
                if isinstance(value, list):
                    listed = True
                    inner = [v for v in value if not _is_row(v)]
                    whole = whole and (kind is not None or len(inner) == len(value))
                if kind is not None:
                    try:
                        found[_scalars_digest(value, kind)] = None
                    except ValueError:  # not rectangular
                        whole = False
                    if count > _MAX_LIST_TEXTS:
                        inner, whole = (), whole and kind is not str
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                inner = [getattr(value, f.name) for f in dataclasses.fields(value)]
            else:
                whole = False
            room = _MAX_OUTPUT_VALUES - len(queue)
            if len(inner) > room:
                whole, truncated = False, True
            queue.extend((v, listed) for v in itertools.islice(inner, max(room, 0)))
        except Exception:  # noqa: BLE001 - recording never fails the wrapped call
            whole = False
    given = [sha for sha in found if sha in inputs]
    return {
        "status": "measured" if whole else "partial",
        "sha256s": list(found),
        **({"truncated": True} if truncated else {}),
        **({"inputs": given} if given else {}),
    }


def _extract_output_shape(value: Any) -> list[int] | dict[str, Any] | None:
    """Extract pure-Python shape(s) for array or array-mapping call outputs."""
    if isinstance(value, StringArray):
        return [int(d) for d in value.shape]
    dtype = getattr(value, "dtype", None)
    shape = getattr(value, "shape", None)
    if dtype is not None and shape is not None:
        return [int(d) for d in shape]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            sub = _extract_output_shape(v)
            if sub is not None:
                out[str(k)] = sub
        return out if out else None
    return None


def _is_deferred(result: Any) -> bool:
    """A generator or coroutine: its work happens later, so there is no output to digest yet."""
    return inspect.isgenerator(result) or inspect.isasyncgen(result) or inspect.isawaitable(result)


def _safe(fn: Callable[[], Any]) -> Any:
    """Run a recording step. Any exception becomes ``failed:<ExceptionName>``."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
        if isinstance(exc, TypeError) and str(exc) == NOT_HOST:
            return f"failed:{NOT_HOST}"
        return f"failed:{type(exc).__name__}"


def _captured(value: Any) -> dict[str, Any]:
    return {"status": "captured", "value": value}


def _read_jax() -> dict[str, Any]:
    mod = sys.modules["jax"]
    fields: dict[str, Any] = {}

    def attr_field(name: str, getter: Callable[[], Any]) -> None:
        try:
            value = getter()
        except AttributeError:
            fields[name] = {"status": "absent"}
        except Exception as exc:  # noqa: BLE001
            fields[name] = {"status": f"failed:{type(exc).__name__}"}
        else:
            if isinstance(value, str) and value.startswith("failed:"):
                fields[name] = {"status": value}
            else:
                fields[name] = _captured(value)

    # Attribute names verified against jax 0.9.2 (jax.config.jax_enable_x64, jax_default_matmul_precision).
    attr_field("x64_enabled", lambda: bool(mod.config.jax_enable_x64))
    attr_field("default_matmul_precision", lambda: mod.config.jax_default_matmul_precision)
    attr_field("xla_flags", lambda: _scrub_or_value(os.environ.get("XLA_FLAGS"), "xla_flags"))

    try:
        default_dev = getattr(mod.config, "jax_default_device", None)
    except AttributeError:
        fields["default_device"] = {"status": "absent"}
    except Exception as exc:  # noqa: BLE001
        fields["default_device"] = {"status": f"failed:{type(exc).__name__}"}
    else:
        if default_dev is None:
            fields["default_device"] = {"status": "not_applicable", "reason": "unset"}
        else:
            attr_field("default_device", lambda: _scrub(str(getattr(default_dev, "platform", default_dev)), "default_device"))

    # Device fields only once a backend exists: reading them must not initialise one.
    xla_bridge = sys.modules.get("jax._src.xla_bridge")
    backends = getattr(xla_bridge, "_backends", None)
    if not backends:
        fields["platform"] = {"status": "absent", "reason": "backend_not_initialised"}
        fields["device_kind"] = {"status": "absent", "reason": "backend_not_initialised"}
    else:
        attr_field("platform", lambda: _scrub(str(mod.default_backend()), "platform"))
        attr_field("device_kind", lambda: _scrub(str(mod.devices()[0].device_kind), "device_kind"))
    return fields


def _scrub_or_value(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    return _scrub(value, field)


def _read_torch() -> dict[str, Any]:
    mod = sys.modules["torch"]
    fields: dict[str, Any] = {}

    def _capture_field(name: str, reader: Callable[[], Any]) -> None:
        try:
            value = reader()
        except AttributeError:
            fields[name] = {"status": "absent"}
        except Exception as exc:  # noqa: BLE001
            fields[name] = {"status": f"failed:{type(exc).__name__}"}
        else:
            if isinstance(value, str) and value.startswith("failed:"):
                fields[name] = {"status": value}
            else:
                fields[name] = _captured(value)

    def _read_tf32_matmul() -> bool:
        matmul = mod.backends.cuda.matmul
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

    def _read_tf32_cudnn() -> bool:
        cudnn = mod.backends.cudnn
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

    _capture_field("deterministic_algorithms", lambda: bool(mod.are_deterministic_algorithms_enabled()))
    try:
        warn_only = bool(mod.is_deterministic_algorithms_warn_only_enabled())
    except AttributeError:
        fields["deterministic_algorithms_warn_only"] = {"status": "not_applicable", "reason": "attr_unavailable"}
    except Exception as exc:  # noqa: BLE001
        fields["deterministic_algorithms_warn_only"] = {"status": f"failed:{type(exc).__name__}"}
    else:
        fields["deterministic_algorithms_warn_only"] = _captured(warn_only)

    _capture_field("tf32_matmul", _read_tf32_matmul)
    _capture_field("tf32_cudnn", _read_tf32_cudnn)
    _capture_field("default_dtype", lambda: _scrub(str(mod.get_default_dtype()), "default_dtype"))
    _capture_field("cuda_initialized", lambda: bool(mod.cuda.is_initialized()))

    cuda_init_field = fields["cuda_initialized"]
    if cuda_init_field.get("status") == "captured":
        if cuda_init_field.get("value") is True:
            _capture_field(
                "device_kind",
                lambda: _scrub(str(mod.cuda.get_device_name(mod.cuda.current_device())), "device_kind"),
            )
        else:
            fields["device_kind"] = {"status": "not_applicable", "reason": "cuda_not_initialised"}
    else:
        fields["device_kind"] = {"status": "absent"}
    return fields


_READERS: dict[str, Callable[[], dict[str, Any]]] = {"jax": _read_jax, "torch": _read_torch}


def discover_compared_call_env_plugins() -> list[Any]:
    """Return installed ``bathos.compared_call_env`` entry points sorted deterministically. Never raises."""
    try:
        eps = importlib.metadata.entry_points(group=COMPARED_CALL_ENV_ENTRY_POINT_GROUP)
        return sorted(eps, key=lambda ep: (str(getattr(ep, "name", "")), str(getattr(ep, "value", ""))))
    except Exception as exc:  # noqa: BLE001 - discovery must never fail compared_call
        logger.warning("bathos.compared_call_env entry-point discovery failed: %s", exc)
        return []


def _string_leaves(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _string_leaves(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _string_leaves(v)


def _sanitize_compared_call_env_result(raw: Any, ep_name: str) -> dict[str, Any]:
    """Validate and secret-scrub one ``bathos.compared_call_env`` plugin return mapping."""
    if not isinstance(raw, Mapping):
        return {
            "status": "failed:plugin_bad_return",
            "plugin": ep_name,
            "fields": {"plugin": {"status": "failed:plugin_bad_return"}},
        }

    sanitized_fields: dict[str, Any] = {}
    kept_values: list[Any] = []
    for raw_key, entry in raw.items():
        if not isinstance(raw_key, str) or not isinstance(entry, Mapping) or "value" not in entry:
            return {
                "status": "failed:plugin_bad_shape",
                "plugin": ep_name,
                "fields": {"plugin": {"status": "failed:plugin_bad_shape"}},
            }
        status = entry.get("status")
        if not isinstance(status, str) or not (
            status in _VALID_PLUGIN_FIELD_STATUSES or status.startswith("failed:")
        ):
            return {
                "status": "failed:plugin_bad_shape",
                "plugin": ep_name,
                "fields": {"plugin": {"status": "failed:plugin_bad_shape"}},
            }
        try:
            json.dumps(entry["value"], allow_nan=False)
        except (TypeError, ValueError):
            return {
                "status": "failed:plugin_bad_shape",
                "plugin": ep_name,
                "fields": {"plugin": {"status": "failed:plugin_bad_shape"}},
            }

        bad_name = _secret_name_status(raw_key)
        if bad_name is not None:
            sanitized_fields[raw_key] = {"status": bad_name}
            continue

        val = _sanitize_runtime_field_value(entry["value"], raw_key)
        if isinstance(val, str) and val.startswith("failed:"):
            sanitized_fields[raw_key] = {"status": val}
            continue

        cleaned_entry: dict[str, Any] = {"status": status, "value": val}
        if isinstance(entry.get("reason"), str):
            reason = _scrub(entry["reason"], "reason")
            if reason.startswith("failed:"):
                sanitized_fields[raw_key] = {"status": reason}
                continue
            cleaned_entry["reason"] = reason
        sanitized_fields[raw_key] = cleaned_entry
        kept_values.append(val)

    leaves = list(_string_leaves(kept_values))
    if leaves:
        joined_check = _scrub("".join(leaves), "plugin")
        if joined_check.startswith("failed:"):
            return {
                "status": "failed:secret_pattern",
                "plugin": ep_name,
                "fields": {"plugin": {"status": joined_check}},
            }

    return {"status": "captured", "plugin": ep_name, "fields": sanitized_fields}


def _merge_compared_call_env_plugins(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Invoke ``bathos.compared_call_env`` plugins safely without masking core runtime blocks."""
    eps = discover_compared_call_env_plugins()
    if not eps:
        return snapshot

    out = dict(snapshot)
    for ep in eps:
        ep_name = str(getattr(ep, "name", "") or "plugin")
        block_key = f"plugin:{ep_name}"
        if block_key in out:
            suffix = 2
            while f"{block_key}#{suffix}" in out:
                suffix += 1
            block_key = f"{block_key}#{suffix}"
        try:
            plugin_fn = ep.load()
            raw_res = plugin_fn()
            out[block_key] = _sanitize_compared_call_env_result(raw_res, ep_name)
        except Exception as exc:  # noqa: BLE001 - plugin failure must never fail compared_call or mask core
            logger.warning("bathos.compared_call_env plugin %r failed: %s", ep_name, exc)
            out[block_key] = {
                "status": f"failed:plugin_raised:{type(exc).__name__}",
                "plugin": ep_name,
                "fields": {
                    "plugin": {
                        "status": f"failed:plugin_raised:{type(exc).__name__}",
                    }
                },
            }
    return out


def runtime_snapshot(declared: Sequence[str] | None) -> dict[str, Any]:
    """Runtime pool-critical fields for each framework, read now from loaded modules.

    A declared framework that is not loaded gives ``absent`` for each of its fields. An undeclared
    framework (or ``declared is None``) gives ``not_applicable``. Only ``sys.modules`` is read.
    """
    out: dict[str, Any] = {}
    for fw in RUNTIME_FRAMEWORKS:
        if declared is None or fw not in declared:
            out[fw] = {"status": "not_applicable"}
        elif fw not in sys.modules:
            out[fw] = {
                "status": "absent",
                "fields": {f: {"status": "absent"} for f in _RUNTIME_FIELDS[fw]},
            }
        else:
            reader = _READERS.get(fw)
            fields: dict[str, Any] = reader() if reader is not None else {}
            out[fw] = {"status": "captured", "fields": fields}
            if fw == "torch":
                out[fw]["attribute_names"] = "verified_against_real_torch"
    return _merge_compared_call_env_plugins(out)


def _runtime_complete(snapshot: Mapping[str, Any]) -> bool:
    """True when no declared framework is ``absent`` and no field failed."""
    for block_name, fw_block in snapshot.items():
        is_plugin = str(block_name).startswith("plugin:")
        b_status = str(fw_block.get("status", ""))
        if b_status.startswith("failed:"):
            return False
        if b_status == "absent" and not is_plugin:
            return False
        for field in (fw_block.get("fields") or {}).values():
            f_status = str(field.get("status", ""))
            if f_status.startswith("failed:"):
                return False
            if f_status == "absent" and not is_plugin:
                return False
    return True


def _position(code: Any) -> str:
    """Line and column of a function's code: all lambdas of a file have one name."""
    # The first instructions carry no column.
    column = next((c for *_lines, c, _end in code.co_positions() if c), 0)
    return f"{code.co_firstlineno}:{column}"


def _entry_identity(entry: Any) -> dict[str, Any]:
    """Qualified name, stored defining path and its content hash. Never raises.

    The whole body is guarded, so nothing can raise before the wrapped call.
    """
    try:
        try:
            module = getattr(entry, "__module__", None) or "<unknown>"
            qualname = getattr(entry, "__qualname__", None) or type(entry).__qualname__
            name = _scrub(f"{module}.{qualname}", "entry_name")
        except Exception as exc:  # noqa: BLE001
            name = f"failed:{type(exc).__name__}"
        source = compiled_file(entry)
        candidates = (entry, type(entry)) if not isinstance(entry, type) else (entry,)
        if source is not None:  # inspect does not know a compiled function
            candidates = ()
        for target in candidates:
            try:
                source = inspect.getsourcefile(target) or inspect.getfile(target)
                if source:
                    break
            except (TypeError, OSError):
                continue
        if not source:
            return {"qualname": name, "file": "failed:no_source_file", "file_sha256": "failed:no_source_file"}
        path = path_for_record(str(source))
        code = getattr(entry, "__code__", None)
        return {
            "qualname": name,
            **({"at": _position(code)} if code is not None and "<lambda>" in name else {}),
            "file": path,
            "file_sha256": _safe(lambda: _file_sha256(Path(source))),
            "origin": source_origin(str(source)),
        }
    except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
        return {"qualname": f"failed:{type(exc).__name__}", "file": "failed:identity", "file_sha256": "failed:identity"}


#: Bound on the unwrapping loop, so a pathological wrapper chain cannot spin.
_MAX_UNWRAP_STEPS = 64


def _wrapped_by_library(obj: Any) -> Any:
    """What ``torch.compile(module)`` or ``numpy.vectorize(fn)`` wraps: they set no ``__wrapped__``."""
    own = getattr(obj, "__dict__", None)
    if not isinstance(own, dict):
        return None
    if type(obj).__module__.partition(".")[0] == "numpy":
        return own.get("pyfunc")
    modules = own.get("_modules")
    return modules.get("_orig_mod") if isinstance(modules, dict) else None


def resolve_callable(entry: Any) -> Any:
    """The callable that *entry* really runs: partial ``.func``, bound method ``__func__``, wrapped
    ``__wrapped__`` (``inspect.unwrap``), repeated. Returns *entry* itself if resolution fails. Never raises.
    """
    obj = entry
    try:
        # One step at a time, so a wrapper of a partial (functools.wraps(partial_obj)) keeps going.
        # The step bound stops a self-referential __wrapped__ cycle.
        for _ in range(_MAX_UNWRAP_STEPS):
            if isinstance(obj, functools.partial):
                obj = obj.func
            elif inspect.ismethod(obj):
                obj = obj.__func__
            elif isinstance(partial_method := getattr(obj, "__partialmethod__", None), functools.partialmethod):
                obj = partial_method.func
            elif hasattr(obj, "__wrapped__"):
                obj = obj.__wrapped__
            elif (inner := _wrapped_by_library(obj)) is not None:
                obj = inner
            else:
                break
        return obj
    except Exception:  # noqa: BLE001 - a raising __wrapped__ or getattr resolves to the furthest object
        return obj


@functools.lru_cache(maxsize=1)
def _stdlib_dir() -> str | None:
    """The real path of the standard-library directory, or None when sysconfig cannot say."""
    try:
        return os.path.realpath(sysconfig.get_paths()["stdlib"])
    except Exception:  # noqa: BLE001
        return None


def _is_stdlib_top(top: str) -> bool:
    """True when the loaded top-level module *top* is the standard library, judged by where it lives.

    ``builtins`` and built-in or frozen modules (``spec.origin``) are stdlib. A module with a file is
    stdlib only when that file is under the stdlib directory and not under ``site-packages`` or
    ``dist-packages``. So a user's ``profile`` or ``test`` package is not mistaken for the stdlib one
    by name. A loaded module with no file and no built-in origin (a user namespace package) is not
    stdlib. Never raises; a failure is "not stdlib".
    """
    try:
        if top == "builtins":
            return True
        mod = sys.modules.get(top)
        origin = getattr(getattr(mod, "__spec__", None), "origin", None)
        if origin in ("built-in", "frozen"):
            return True
        file = getattr(mod, "__file__", None)
        stdlib = _stdlib_dir()
        if not isinstance(file, str) or not file or stdlib is None:
            return False
        path = os.path.realpath(file)
        if any(part in ("site-packages", "dist-packages") for part in Path(path).parts):
            return False
        return path == stdlib or path.startswith(stdlib + os.sep)
    except Exception:  # noqa: BLE001 - classification failure is "not stdlib"
        return False


def _entry_package(entry: Any) -> str | None:
    """The top-level package of the callable *entry* runs (``aminx.models.x`` gives ``aminx``), or None.

    The callable is resolved first (:func:`resolve_callable`), so a ``functools.partial`` or a wrapped
    function is attributed to its real package, not to ``functools``. ``__main__`` stays ``__main__``.
    Standard-library and builtin callables give None, as does a module that is not loaded in this
    process, or a missing or non-string module name. Never raises.
    """
    try:
        module = getattr(resolve_callable(entry), "__module__", None)
        if not isinstance(module, str) or not module:
            return None
        top = module.partition(".")[0]
        if top not in sys.modules or _is_stdlib_top(top):
            return None
        return top
    except Exception:  # noqa: BLE001 - recording never fails the wrapped call
        return None


def _register_entry_package(entry: Any) -> str | None:
    """Add *entry*'s package to :data:`ENTRY_PACKAGES`. Returns the package or None. Never raises."""
    try:
        package = _entry_package(entry)
        if package is not None:
            ENTRY_PACKAGES.add(package)
        return package
    except Exception:  # noqa: BLE001 - registering never fails the wrapped call
        return None


def _shim_active() -> bool:
    """True when this process was started with the exit shim's directory (``prepare_shim`` sets it).

    The env var is necessary, not sufficient: ``-I`` or ``-S`` keep it without loading the shim.
    Then the code key stays a deferred pointer whose record is never stored, and reads as absent.
    """
    return bool(os.environ.get(_SHIM_DIR_ENV))


def discover_code_key_providers() -> list[Any]:
    """Return installed ``bathos.code_key`` entry points sorted deterministically by name. Never raises."""
    try:
        eps = importlib.metadata.entry_points(group=CODE_KEY_ENTRY_POINT_GROUP)
        return sorted(eps, key=lambda ep: (str(getattr(ep, "name", "")), str(getattr(ep, "value", ""))))
    except Exception as exc:  # noqa: BLE001 - discovery must never fail compared_call
        logger.warning("bathos.code_key entry-point discovery failed: %s", exc)
        return []


def _describe_shape_arg(value: Any) -> Any:
    """Pure stdlib shape/dtype descriptor for ``bathos.code_key(entrypoint, shapes)``."""
    if isinstance(value, (list, tuple)):
        return [_describe_shape_arg(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _describe_shape_arg(v) for k, v in value.items()}
    shape = getattr(value, "shape", None)
    dtype = getattr(value, "dtype", None)
    if shape is not None and dtype is not None:
        try:
            return {"shape": [int(d) for d in shape], "dtype": str(dtype)}
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not describe shape arg %s: %s", type(value).__qualname__, exc)
    return {"type": type(value).__qualname__}


def _provider_applicable(ep: Any, frameworks: tuple[str, ...] | None) -> bool:
    """True when a ``bathos.code_key`` provider applies to this worker's frameworks.

    Prevents PyTorch/NumPy/non-JAX workers from unconditionally invoking JAX graph-key
    providers (such as ``xtrax.telemetry.ir:code_key_provider``) that import/initialize JAX/CUDA.
    """
    ep_fws = getattr(ep, "frameworks", None)
    if ep_fws is not None:
        fw_set = {str(f) for f in ep_fws}
        return bool((set(frameworks or ()) & fw_set) or (fw_set & sys.modules.keys()))
    return ("jax" in (frameworks or ())) or ("jax" in sys.modules)


def _invoke_code_key_provider(
    provider_fn: Callable[..., Any],
    entry: Any,
    shapes: dict[str, Any],
) -> Mapping[str, Any] | None:
    """Call *provider_fn* with pure stdlib shape/dtype descriptors only (never live tensors)."""
    res = provider_fn(entry, shapes)
    return res if isinstance(res, Mapping) else None


def _code_key_from_providers(
    entry: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    package: str | None,
    *,
    frameworks: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Discover ``bathos.code_key`` providers when applicable and pair with WP56 ``file_hash``. Never raises."""
    file_hash_ptr = _code_key_pointer(package)
    eps = discover_code_key_providers()
    applicable_eps = [ep for ep in eps if _provider_applicable(ep, frameworks)]
    if applicable_eps:
        shapes = {
            "args": [_describe_shape_arg(a) for a in args],
            "kwargs": {str(k): _describe_shape_arg(v) for k, v in kwargs.items()},
        }
        for ep in applicable_eps:
            try:
                provider_fn = ep.load()
                res = _invoke_code_key_provider(provider_fn, entry, shapes)
            except Exception as exc:  # noqa: BLE001 - provider failure falls back to file_hash
                logger.warning("bathos.code_key provider %r failed: %s", getattr(ep, "name", ep), exc)
                continue
            if not isinstance(res, Mapping):
                continue
            if res.get("status") in ("not_applicable", "absent", "failed"):
                continue
            raw_digest = (
                res.get("graph_key")
                or res.get("code_digest")
                or res.get("key")
                or res.get("implementation_sha256")
            )
            if not isinstance(raw_digest, str):
                continue
            norm_digest = raw_digest.strip().lower()
            if not _HEX64_RE.fullmatch(norm_digest):
                continue
            ep_name = str(getattr(ep, "name", "") or "code_key")
            raw_code_digest = res.get("code_digest")
            norm_code_digest = (
                raw_code_digest.strip().lower()
                if isinstance(raw_code_digest, str) and _HEX64_RE.fullmatch(raw_code_digest.strip().lower())
                else norm_digest
            )
            payload: dict[str, Any] = {
                "status": "ok",
                "provider": str(res.get("provider") or ep_name),
                "entry_point": ep_name,
                "graph_key": norm_digest,
                "code_digest": norm_code_digest,
                "scope": res.get("scope", "graph"),
                "coverage": str(res.get("coverage") or "graph_key"),
                "file_hash": file_hash_ptr,
            }
            if res.get("render_path") is not None:
                payload["render_path"] = res["render_path"]
            if res.get("constants_digest") is not None:
                payload["constants_digest"] = str(res["constants_digest"]).strip().lower()
            if isinstance(res.get("external_bodies"), list):
                payload["external_bodies"] = [dict(b) for b in res["external_bodies"] if isinstance(b, Mapping)]
            if package is not None:
                payload["package"] = package
            return payload
    return file_hash_ptr


def _code_key_pointer(package: str | None) -> dict[str, Any]:
    """The ``code_key`` value written into a compared-call record. Never raises.

    With the shim active it points at the run's loaded-files record (WP56, ``exit_shim.code_key_for``).
    The key is computed after the child exits, so the record can only point at it. With the shim
    inactive the value is the ``absent`` marker it always had.
    """
    try:
        if not _shim_active():
            return {"status": "absent", "reason": "no_provider"}
        if package is None:
            return {"status": "absent", "reason": "no_entry_package"}
        return {"status": "deferred", "provider": "file_hash", "source": "loaded_files", "package": package}
    except Exception:  # noqa: BLE001 - recording never fails the wrapped call
        return {"status": "absent", "reason": "no_provider"}


def _hash_file(path: Path) -> str:
    """Streamed sha256 of a defining file, with the size cap checked first."""
    if path.stat().st_size > MAX_HASHED_FILE_BYTES:
        return "failed:file_too_large"
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


#: Per-process cache of defining-file hashes, keyed by (resolved path, st_mtime_ns, st_size).
_FILE_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _file_sha256(path: Path) -> str:
    """:func:`_hash_file` through the cache. A changed file (new mtime or size) is hashed again."""
    st = path.stat()
    key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    cached = _FILE_HASH_CACHE.get(key)
    if cached is None:
        cached = _hash_file(path)
        _FILE_HASH_CACHE[key] = cached
    return cached


_RESERVED_RUNTIME_BLOCKS = frozenset(_RUNTIME_FIELDS.keys())
_EXE_DIGEST_KEYS: tuple[str, ...] = (
    "code_digest",
    "executable_sha256",
    "binary_sha256",
    "key",
    "implementation_sha256",
)


def _normalize_executable_code_key(
    raw: Any,
    *,
    file_sha: str,
) -> dict[str, Any]:
    if raw is None:
        return _code_key_pointer(None)
    if not (isinstance(file_sha, str) and _HEX64_RE.fullmatch(file_sha)):
        reason = file_sha if isinstance(file_sha, str) and file_sha.startswith("failed:") else "no_source_file"
        return {"status": "absent", "reason": reason}
    if raw is True or (
        isinstance(raw, str) and raw.strip().lower() in ("auto", "binary_hash", "executable_sha256")
    ):
        return {
            "status": "ok",
            "provider": "executable_sha256",
            "code_digest": file_sha,
            "executable_sha256": file_sha,
            "scope": "executable",
            "coverage": "binary_hash",
        }
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if _HEX64_RE.fullmatch(norm):
            if norm != file_sha:
                return {"status": "absent", "reason": "executable_digest_mismatch"}
            return {
                "status": "ok",
                "provider": "executable_sha256",
                "code_digest": norm,
                "executable_sha256": norm,
                "scope": "executable",
                "coverage": "binary_hash",
            }
        return {"status": "absent", "reason": "invalid_code_key"}
    if isinstance(raw, Mapping):
        payload = dict(raw)
        if payload.get("status") == "ok":
            if str(payload.get("provider") or "").strip() == "file_hash":
                return {"status": "absent", "reason": "invalid_code_key"}
            provided_digests: list[str] = []
            for dkey in _EXE_DIGEST_KEYS:
                if dkey in payload and payload[dkey] is not None:
                    dval = payload[dkey]
                    if not isinstance(dval, str) or not _HEX64_RE.fullmatch(dval.strip().lower()):
                        return {"status": "absent", "reason": "invalid_code_key"}
                    provided_digests.append(dval.strip().lower())
            if not provided_digests:
                return {"status": "absent", "reason": "invalid_code_key"}
            unique_digests = set(provided_digests)
            if len(unique_digests) != 1 or next(iter(unique_digests)) != file_sha:
                return {"status": "absent", "reason": "executable_digest_mismatch"}
            norm_digest = file_sha
            payload.setdefault("provider", "executable_sha256")
            payload.setdefault("scope", "executable")
            payload.setdefault("coverage", "binary_hash")
            payload["code_digest"] = norm_digest
            payload["executable_sha256"] = norm_digest
            return payload
        return payload
    return {"status": "absent", "reason": "invalid_code_key"}


def _build_executable_code_key(
    exe_path: Path,
    file_sha: str,
    code_key: Any,
) -> dict[str, Any]:
    try:
        if callable(code_key):
            resolved = code_key(exe_path, file_sha)
            return _normalize_executable_code_key(resolved, file_sha=file_sha)
        return _normalize_executable_code_key(code_key, file_sha=file_sha)
    except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
        return {"status": "absent", "reason": f"provider_error:{type(exc).__name__}"}


def _sanitize_runtime_field_value(value: Any, field: str) -> Any:
    bad_name = _secret_name_status(field)
    if bad_name is not None:
        return bad_name
    if isinstance(value, str):
        return _scrub(value, field)
    if isinstance(value, Mapping):
        clean_map: dict[Any, Any] = {}
        for sub_k, sub_v in value.items():
            sub_field = str(sub_k)
            sanitized = _sanitize_runtime_field_value(sub_v, sub_field)
            if isinstance(sanitized, str) and sanitized.startswith("failed:"):
                return sanitized
            clean_map[sub_k] = sanitized
        return clean_map
    if isinstance(value, (list, tuple)):
        clean_items: list[Any] = []
        for item in value:
            sanitized = _sanitize_runtime_field_value(item, field)
            if isinstance(sanitized, str) and sanitized.startswith("failed:"):
                return sanitized
            clean_items.append(sanitized)
        return tuple(clean_items) if isinstance(value, tuple) else clean_items
    return value


def _normalize_runtime_witness_block(block: Mapping[str, Any]) -> dict[str, Any]:
    if "status" in block and "fields" in block and isinstance(block["fields"], Mapping):
        fields: dict[str, Any] = {}
        for k, entry in sorted(block["fields"].items()):
            key = str(k)
            if isinstance(entry, Mapping) and "status" in entry:
                cleaned = dict(entry)
                if "value" in cleaned:
                    val = _sanitize_runtime_field_value(cleaned["value"], key)
                    if isinstance(val, str) and val.startswith("failed:"):
                        cleaned = {"status": val}
                    else:
                        cleaned["value"] = val
                fields[key] = cleaned
            else:
                val = _sanitize_runtime_field_value(entry, key)
                fields[key] = {"status": val} if isinstance(val, str) and val.startswith("failed:") else _captured(val)
        return {"status": str(block["status"]), "fields": fields}
    fields = {}
    for k, raw_val in sorted(block.items()):
        key = str(k)
        val = _sanitize_runtime_field_value(raw_val, key)
        fields[key] = {"status": val} if isinstance(val, str) and val.startswith("failed:") else _captured(val)
    return {"status": "captured", "fields": fields}


def _merge_runtime_witness(snapshot: dict[str, Any], witness: Any) -> dict[str, Any]:
    if witness is None:
        return snapshot
    try:
        resolved = witness() if callable(witness) else witness
    except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
        out = dict(snapshot)
        out["rust_kernel"] = {
            "status": "captured",
            "fields": {"witness": {"status": f"failed:{type(exc).__name__}"}},
        }
        return out
    if not isinstance(resolved, Mapping) or not resolved:
        return snapshot
    out = dict(snapshot)
    if all(isinstance(v, Mapping) for v in resolved.values()):
        for block_name, block_val in sorted(resolved.items()):
            bname = str(block_name)
            if bname.strip().lower() in _RESERVED_RUNTIME_BLOCKS:
                coll = out.setdefault("witness_collision", {"status": "captured", "fields": {}})
                coll["fields"][bname] = {"status": "failed:reserved_runtime_block"}
                continue
            out[bname] = _normalize_runtime_witness_block(block_val)
    else:
        out["rust_kernel"] = _normalize_runtime_witness_block(resolved)
    return out


class CompareCallSession:
    """One side's compared calls. Use :func:`compared_call` rather than constructing this."""

    def __init__(
        self,
        side: str,
        frameworks: tuple[str, ...] | None,
        *,
        rng_strategy: str | None = None,
        declared_draw_sites: Sequence[Any] = (),
        runtime_witness: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.side = side
        self.frameworks = frameworks
        self.rng_strategy = rng_strategy
        self.declared_draw_sites = tuple(declared_draw_sites)
        self.runtime_witness = runtime_witness
        self._records: list[dict[str, Any]] = []
        self._counts: dict[str, int] = {}

    @property
    def records(self) -> list[dict[str, Any]]:
        """A copy of every compared-call record written so far, in call order."""
        return [dict(r) for r in self._records]

    def call(self, entry: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Call *entry* with the given inputs and append its compared-call record.

        The return value, or the exception raised by *entry*, passes through unchanged.

        Outer-wrapper invariant: context guards such as ``torch.set_default_dtype`` /
        :func:`torch_default_dtype_guard`, ``jax.default_matmul_precision``, and
        ``jax.default_device`` MUST wrap **outside** ``cc.call(...)`` so they remain active when
        :func:`runtime_snapshot` captures the runtime state immediately after *entry* returns.
        """
        identity = _entry_identity(resolve_callable(entry))
        key = str(identity["qualname"])
        self._counts[key] = self._counts.get(key, 0) + 1
        package = _register_entry_package(entry)
        base: dict[str, Any] = {
            "schema": COMPARED_CALL_SCHEMA,
            "side": self.side,
            "entry": identity,
            "input_sha256": _safe(lambda: digest_value({"args": list(args), "kwargs": dict(kwargs)})),
            "call_count": self._counts[key],
            "pid": os.getpid(),
            **_run_stamp(),
            "code_key": _code_key_from_providers(entry, args, kwargs, package, frameworks=self.frameworks),
        }
        rng_session: Any = None
        if self.rng_strategy is not None:
            try:
                from bathos.parity.rng import rng_monitor

                rng_cm: Any = rng_monitor(
                    entry,
                    strategy=self.rng_strategy,
                    declared_sites=self.declared_draw_sites,
                )
            except Exception as exc:  # noqa: BLE001 - recording must not fail the wrapped call
                logger.warning("rng_monitor setup failed (%s)", exc)
                rng_cm = nullcontext(None)
        else:
            rng_cm = nullcontext(None)

        reference = self.side == "reference"
        given = output_arrays((args, kwargs))["sha256s"] if reference else ()
        watch = CodeWatch(changes=reference)
        files = FileWatch() if self.side == "ours" else None
        try:
            with rng_cm as rng_session, files or nullcontext(), watch:
                result = entry(*args, **kwargs)
        except BaseException as exc:
            base["code_run"] = watch.result()
            if files is not None:
                base["files_read"] = files.result()
            rng_payload = (
                rng_session.result.to_dict()
                if rng_session is not None and getattr(rng_session, "result", None) is not None
                else None
            )
            self._append(base, outcome="raised", output_sha256=None, exc=exc, rng_check=rng_payload)
            raise
        rng_payload = (
            rng_session.result.to_dict()
            if rng_session is not None and getattr(rng_session, "result", None) is not None
            else None
        )
        base["code_run"] = watch.result(deferred=_is_deferred(result))
        if files is not None:
            base["files_read"] = files.result()
        if _is_deferred(result):
            # A generator or coroutine has no output yet. Documented: outcome "deferred", no digest.
            self._append(base, outcome="deferred", output_sha256=None, rng_check=rng_payload)
        else:
            out_shape_raw = _safe(lambda: _extract_output_shape(result))
            out_shape = (
                None
                if isinstance(out_shape_raw, str) and out_shape_raw.startswith("failed:")
                else out_shape_raw
            )
            self._append(
                base,
                outcome="returned",
                output_sha256=_safe(lambda: digest_value(result)),
                output_shape=out_shape,
                rng_check=rng_payload,
                arrays=output_arrays(result, given) if reference else None,
            )
        return result

    def record_executable(
        self,
        executable: Path | str,
        *,
        input_sha256: str,
        exit_status: int,
        output_sha256: str | None = None,
        code_key: Mapping[str, Any] | Callable[[Path, str], Mapping[str, Any] | str | None] | str | bool | None = None,
        runtime_witness: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        """Append a compared-call record for an external executable invocation (§3.11.1)."""
        if isinstance(exit_status, bool) or not isinstance(exit_status, int):
            raise ValueError(f"exit_status must be an int, got {exit_status!r}")
        exe_path = Path(executable)
        exe_str = str(executable)
        try:
            name = _scrub(exe_path.name or exe_str, "entry_name")
        except Exception as exc:  # noqa: BLE001
            name = f"failed:{type(exc).__name__}"
        file_sha = _safe(lambda: _file_sha256(exe_path)) if exe_path.is_file() else "failed:no_source_file"
        identity = {
            "qualname": name,
            "file": path_for_record(exe_str),
            "file_sha256": file_sha,
        }
        self._counts[name] = self._counts.get(name, 0) + 1
        base: dict[str, Any] = {
            "schema": COMPARED_CALL_SCHEMA,
            "side": self.side,
            "entry": identity,
            "input_sha256": input_sha256,
            "call_count": self._counts[name],
            "pid": os.getpid(),
            **_run_stamp(),
            "code_key": _build_executable_code_key(exe_path, file_sha, code_key),
        }
        if exit_status == 0:
            self._append(
                base,
                outcome="returned",
                output_sha256=output_sha256,
                exit_status=0,
                runtime_witness=runtime_witness,
            )
        else:
            self._append(
                base,
                outcome="raised",
                output_sha256=None,
                exit_status=exit_status,
                runtime_witness=runtime_witness,
            )

    def _append(
        self,
        base: dict[str, Any],
        *,
        outcome: str,
        output_sha256: Any,
        output_shape: list[int] | dict[str, Any] | None = None,
        arrays: dict[str, Any] | None = None,
        exc: BaseException | None = None,
        exit_status: int | None = None,
        rng_check: dict[str, Any] | None = None,
        runtime_witness: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        try:
            record = dict(base)
            record["outcome"] = outcome
            record["output_sha256"] = output_sha256
            if output_shape is not None:
                record["output_shape"] = output_shape
            if arrays is not None:
                record["output_arrays"] = arrays
            if exc is not None:
                record["exception"] = _scrub(type(exc).__qualname__, "exception")
            if exit_status is not None:
                record["exit_status"] = exit_status
            if rng_check is not None:
                record["rng_check"] = rng_check
            snapshot = runtime_snapshot(self.frameworks)
            eff_witness = runtime_witness if runtime_witness is not None else self.runtime_witness
            snapshot = _merge_runtime_witness(snapshot, eff_witness)
            record["runtime"] = snapshot
            record["runtime_complete"] = _runtime_complete(snapshot)
            self._records.append(record)
        except Exception as recording_error:  # noqa: BLE001 - never fail the wrapped call
            logger.warning("compared-call record not written: %s", recording_error)
            self._records.append(
                {
                    "schema": COMPARED_CALL_SCHEMA,
                    "side": self.side,
                    "outcome": f"failed:{type(recording_error).__name__}",
                    **_run_stamp(),
                }
            )


def _run_stamp() -> dict[str, str]:
    """The ``bth run`` this call was made in. Absent outside one. The caller can write anything here."""
    run_id = os.environ.get("BTH_CHILD_RUN_ID", "").strip()
    return {"bth_run_id": run_id} if run_id else {}


def _validate_declaration(side: str, frameworks: Sequence[str] | None) -> tuple[str, tuple[str, ...] | None]:
    if not isinstance(side, str) or not side.strip():
        raise ValueError(f"compared_call side must be a non-empty string, got {side!r}")
    if frameworks is None:
        return side, None
    names = tuple(frameworks)
    unknown = sorted(set(names) - DECLARABLE_FRAMEWORKS)
    if unknown:
        raise ValueError(f"compared_call frameworks must be among {sorted(DECLARABLE_FRAMEWORKS)}, got {unknown}")
    return side, names


@contextmanager
def torch_default_dtype_guard(torch_mod: Any, dtype: Any) -> Iterator[None]:
    """Temporarily set *torch_mod*'s default dtype and restore the previous dtype on exit.

    Outer-wrapper invariant: wrap ``torch_default_dtype_guard`` (and
    ``jax.default_matmul_precision`` / ``jax.default_device``) **outside** ``compared_call(...)`` /
    ``cc.call(...)`` so the active dtype is still in effect when ``runtime_snapshot()`` captures
    ``default_dtype`` immediately after the call.
    """
    prev = torch_mod.get_default_dtype()
    torch_mod.set_default_dtype(dtype)
    try:
        yield
    finally:
        torch_mod.set_default_dtype(prev)


@contextmanager
def compared_call(
    *,
    side: str,
    frameworks: Sequence[str] | None = None,
    rng_strategy: str | None = None,
    declared_draw_sites: Sequence[Any] = (),
    runtime_witness: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
) -> Iterator[CompareCallSession]:
    """Wrap one side's compared calls.

    ``frameworks`` is the side's declared list (``[environment] frameworks``). Pass ``None`` when no
    declaration is available. Then every framework reports ``not_applicable``.

    Outer-wrapper invariant: wrap dtype/precision/device context managers (e.g.
    :func:`torch_default_dtype_guard`, ``torch.set_default_dtype``,
    ``jax.default_matmul_precision``, ``jax.default_device``) **outside** ``compared_call(...)``
    and ``cc.call(...)`` so the snapshot captured at call exit reflects the guarded environment.
    """
    side_name, declared = _validate_declaration(side, frameworks)
    yield CompareCallSession(
        side_name,
        declared,
        rng_strategy=rng_strategy,
        declared_draw_sites=declared_draw_sites,
        runtime_witness=runtime_witness,
    )
