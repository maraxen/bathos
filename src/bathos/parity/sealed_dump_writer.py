"""Pure-stdlib ``sealed_dump.v1`` producer writer and IEEE-754 quantization contract (WP49).

CRITICAL: this module MUST NEVER import ``numpy``, ``jax``, ``torch``, ``pyarrow``,
``pydantic``, ``duckdb``, or ``cisternal`` (Spec 261203 §0, §1).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import struct
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.parity.code_origin import reference_code
from bathos.parity.compared_call import (
    DECLARABLE_FRAMEWORKS,
    RUNTIME_FRAMEWORKS,
    _runtime_complete,
    runtime_snapshot,
)
from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    DTYPE_SPECS,
    STRING_DTYPE,
    RawArray,
    StringArray,
    canonical_array_digest,
    coerce_to_raw_array,
    encode_npz,
)
from bathos.parity.pathdisplay import path_for_record
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    atomic_write_json,
    validate_safe_store_segment,
)

SEALED_DUMP_SCHEMA = "sealed_dump.v1"
SINGLE_CASE_BUNDLE_FILENAME = "arrays.npz"
INPUT_QUANTIZATION_MODES = frozenset(
    {"quantized_to_lower_arm", "unquantized_distinct", "single_arm"}
)
VALID_WIDENING_PAIRS = frozenset({("<f4", "<f8"), ("<f2", "<f8"), ("<f2", "<f4")})

_HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}\Z")
_HEX_ANY_RE = re.compile(r"^[0-9a-f]{4,}\Z")
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{8,}\Z")
_HEX_SEQ_ASC = "0123456789abcdef" * 2
_HEX_SEQ_DESC = "fedcba9876543210" * 2
_SENTINEL_TOKEN_RE = re.compile(
    r"(?:^|[:/@._-])(pending|todo|tbd|fixme|changeme|placeholder|unknown)(?:$|[:/@._-])",
    re.IGNORECASE,
)
_ANGLE_PLACEHOLDER_RE = re.compile(r"<[^>]+>")
_RUN_ID_ZERO_RE = re.compile(r"^run_0+\Z", re.IGNORECASE)
_SCAFFOLD_URL_RE = re.compile(
    r"(?:^|[:/@.])(?:github\.com/example|example\.com|example\.org)(?:$|[:/?#\s])",
    re.IGNORECASE,
)
_ARM_ALIASES: dict[str, str] = {
    "f64": "float64",
    "float64": "float64",
    "fp64": "float64",
    "f32": "float32",
    "float32": "float32",
    "fp32": "float32",
    "f16": "float16",
    "float16": "float16",
    "fp16": "float16",
}
_NUMPY_STR_DESCR_RE = re.compile(r"^[<>|=]?([UST])(\d*)\Z")


class SealedDumpError(RuntimeError):
    """Raised on missing manifest, missing stem, sha mismatch, missing array key, or corrupt dump."""


@dataclass(frozen=True)
class SealedDumpWriteResult:
    """Result returned by :func:`write_sealed_dump`."""

    dump_sha256: str
    manifest: dict[str, Any]
    manifest_path: Path
    case_bundle_sha256s: dict[str, str]
    out_dir: Path | None
    input_quantization: dict[str, Any]


def _validate_sha256_hex(sha: Any, *, label: str = "dump_sha256") -> str:
    if not isinstance(sha, str):
        raise SealedDumpError(f"Invalid {label}: expected 64-hex string, got {type(sha).__name__}")
    norm = sha.strip().lower()
    if not _HEX64_LOWER_RE.match(norm):
        raise SealedDumpError(f"Invalid {label}: expected 64 lowercase hex chars, got {sha!r}")
    return norm


def _is_low_entropy_hex(raw: str) -> bool:
    h = raw.strip().lower()
    if _HEX_ANY_RE.match(h) and len(set(h)) == 1:
        return True
    if not _HEX_DIGEST_RE.match(h):
        return False
    if h.startswith("00000000") or h.endswith("00000000"):
        return True
    for unit_len in (2, 4, 8):
        if (
            len(h) >= unit_len * 2
            and len(h) % unit_len == 0
            and h == h[:unit_len] * (len(h) // unit_len)
        ):
            return True
    return any(
        h[i : i + 8] in _HEX_SEQ_ASC or h[i : i + 8] in _HEX_SEQ_DESC for i in range(len(h) - 7)
    )


def _has_sentinel_token(raw: str, *, is_run_id: bool = False) -> bool:
    s = raw.strip()
    if not s:
        return True
    if _SENTINEL_TOKEN_RE.search(s):
        return True
    if "@deadbeef" in s.lower():
        return True
    if _ANGLE_PLACEHOLDER_RE.search(s):
        return True
    if _SCAFFOLD_URL_RE.search(s):
        return True
    return bool(
        is_run_id
        and (
            s.lower().startswith("pending")
            or _RUN_ID_ZERO_RE.match(s) is not None
            or s.lower() == "synthetic"
        )
    )


def _validate_strict_sha256_no_placeholder(sha: Any, *, label: str) -> str:
    if not isinstance(sha, str) or not _HEX64_LOWER_RE.match(sha):
        raise SealedDumpError(
            f"Invalid {label}: expected 64 lowercase hex chars without whitespace, got {sha!r}"
        )
    if _is_low_entropy_hex(sha):
        raise SealedDumpError(f"Placeholder or low-entropy {label} refused: {sha!r}")
    return sha


def _sealed_dump_manifest_path(store: ParityStore, norm_sha: str) -> Path:
    sealed_root = (store.root / "sealed_dumps").resolve()
    target = (sealed_root / f"{norm_sha}.json").resolve()
    if sealed_root not in target.parents:
        raise SealedDumpError(f"Sealed dump manifest path escapes store root: {norm_sha!r}")
    return target


def _validate_safe_key(value: Any, field_name: str) -> str:
    try:
        seg = validate_safe_store_segment(value, field_name)
    except ValueError as exc:
        raise SealedDumpError(str(exc)) from exc
    if any(ch.isspace() for ch in seg):
        raise SealedDumpError(f"Invalid {field_name}: whitespace not allowed ({value!r})")
    return seg


def _normalize_array_key(raw_key: Any) -> str:
    if not isinstance(raw_key, str) or not raw_key or any(ch.isspace() for ch in raw_key):
        raise SealedDumpError(f"Invalid array_key: {raw_key!r}")
    norm = raw_key[:-4] if raw_key.endswith(".npy") else raw_key
    return _validate_safe_key(norm, "array_key")


def _validate_frameworks(frameworks: Sequence[str] | None) -> tuple[str, ...] | None:
    if frameworks is None:
        return None
    if isinstance(frameworks, (str, bytes)):
        raise SealedDumpError("frameworks must be a sequence of framework names, not str/bytes")
    names = tuple(str(f) for f in frameworks)
    unknown = sorted(set(names) - DECLARABLE_FRAMEWORKS)
    if unknown:
        raise SealedDumpError(
            f"Unsupported framework(s) {unknown}; expected subset of {sorted(DECLARABLE_FRAMEWORKS)}"
        )
    return names


def _unwrap_runtime_entry(entry: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    if any(fw in entry for fw in RUNTIME_FRAMEWORKS):
        return dict(entry)
    rt = entry.get("runtime")
    if isinstance(rt, Mapping):
        return dict(rt)
    raise SealedDumpError(
        f"Invalid runtime snapshot for {label}: missing framework or 'runtime' key"
    )


def compute_producer_digest(
    *,
    upstream_repo: str,
    upstream_commit: str,
    producer_script_sha256: str,
    weights_sha256: str | None,
    cases: Mapping[str, Mapping[str, Any]],
    input_quantization_mode: str,
    runtime: Mapping[str, Any] | None,
    arm_runtimes: Mapping[str, Mapping[str, Any]],
) -> str:
    """Compute canonical SHA-256 ``producer_digest`` for a ``sealed_dump.v1`` manifest."""
    digest_payload = {
        "upstream_repo": upstream_repo,
        "upstream_commit": upstream_commit,
        "producer_script_sha256": producer_script_sha256,
        "weights_sha256": weights_sha256,
        "sorted_case_bundle_digests": [
            [case_key, str(cases[case_key]["bundle_sha256"])] for case_key in sorted(cases)
        ],
        "input_quantization_mode": input_quantization_mode,
        "runtime_snapshot_fields": {
            "runtime": runtime,
            "arm_runtimes": {k: arm_runtimes[k] for k in sorted(arm_runtimes)},
        },
    }
    raw = json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def sealed_dump_arm(
    arm_name: str, *, frameworks: Sequence[str] | None = None
) -> Iterator[dict[str, Any]]:
    """Capture ``runtime_snapshot(frameworks)`` immediately before exiting for one reference arm.

    Outer-wrapper invariant: any dtype/precision/device guard (e.g.
    ``torch.set_default_dtype(torch.float64)``, ``torch_default_dtype_guard``,
    ``jax.default_matmul_precision(...)``, ``jax.default_device(...)``) MUST wrap
    **outside** ``with sealed_dump_arm(...)`` so the guard is still active when
    ``runtime_snapshot()`` executes at context exit.
    """
    if not isinstance(arm_name, str) or not arm_name.strip():
        raise SealedDumpError(f"arm_name must be a non-empty string, got {arm_name!r}")
    validated_fws = _validate_frameworks(frameworks)
    payload: dict[str, Any] = {"arm": arm_name.strip()}
    try:
        yield payload
    finally:
        snap = runtime_snapshot(validated_fws)
        payload["runtime"] = snap
        payload["runtime_complete"] = _runtime_complete(snap)


def verify_exact_ieee754_widening(low: Any, high: Any, *, label: str = "") -> None:
    """Verify *high* is a bit-exact IEEE-754 widening of *low* in C-order (pure stdlib).

    Supports ``(<f4, <f8)``, ``(<f2, <f8)``, and ``(<f2, <f4)``. Preserves ``-0.0`` vs ``+0.0``
    and requires matching ``NaN`` positions. Refuses empty arrays, shape mismatches, and
    unsupported dtypes (including ``bfloat16``).
    """
    tag = f" ({label})" if label else ""
    try:
        low_raw = coerce_to_raw_array(low)
        high_raw = coerce_to_raw_array(high)
    except (TypeError, ValueError) as exc:
        raise SealedDumpError(f"Unsupported array for IEEE-754 widening check{tag}: {exc}") from exc

    if low_raw.shape != high_raw.shape:
        raise SealedDumpError(
            f"Shape mismatch in IEEE-754 widening check{tag}: {low_raw.shape} != {high_raw.shape}"
        )
    if math.prod(low_raw.shape) == 0:
        raise SealedDumpError(f"Empty array not allowed in IEEE-754 widening check{tag}")

    if low_raw.dtype == BF16_DTYPE or high_raw.dtype == BF16_DTYPE:
        raise SealedDumpError(
            f"Unsupported dtype {BF16_DTYPE!r} for IEEE-754 widening check{tag}; "
            "use verify_exact_bfloat16_widening() for explicit bfloat16 bit-shift widening"
        )

    if (low_raw.dtype, high_raw.dtype) not in VALID_WIDENING_PAIRS:
        raise SealedDumpError(
            f"Invalid widening dtype pair{tag}: ({low_raw.dtype!r}, {high_raw.dtype!r}); "
            f"expected one of {sorted(VALID_WIDENING_PAIRS)}"
        )

    _low_size, low_fmt = DTYPE_SPECS[low_raw.dtype]
    _high_size, high_fmt = DTYPE_SPECS[high_raw.dtype]
    low_iter = struct.iter_unpack(f"<{low_fmt}", low_raw.data)
    high_iter = struct.iter_unpack(f"<{high_fmt}", high_raw.data)
    for idx, ((low_val,), (high_val,)) in enumerate(zip(low_iter, high_iter, strict=True)):
        if math.isnan(low_val):
            if not math.isnan(high_val):
                raise SealedDumpError(
                    f"IEEE-754 widening mismatch{tag} at index {idx}: ({low_val!r}, {high_val!r})"
                )
        elif high_val != low_val or math.copysign(1.0, high_val) != math.copysign(1.0, low_val):
            raise SealedDumpError(
                f"IEEE-754 widening mismatch{tag} at index {idx}: ({low_val!r}, {high_val!r})"
            )


def verify_exact_bfloat16_widening(low: Any, high: Any, *, label: str = "") -> None:
    """Verify *high* (``<f4``) is a bit-exact ``u16 << 16`` widening of *low* (``bfloat16``)."""
    tag = f" ({label})" if label else ""
    try:
        low_raw = coerce_to_raw_array(low)
        high_raw = coerce_to_raw_array(high)
    except (TypeError, ValueError) as exc:
        raise SealedDumpError(f"Unsupported array for bfloat16 widening check{tag}: {exc}") from exc

    if low_raw.shape != high_raw.shape:
        raise SealedDumpError(
            f"Shape mismatch in bfloat16 widening check{tag}: {low_raw.shape} != {high_raw.shape}"
        )
    if math.prod(low_raw.shape) == 0:
        raise SealedDumpError(f"Empty array not allowed in bfloat16 widening check{tag}")
    if low_raw.dtype != BF16_DTYPE or high_raw.dtype != "<f4":
        raise SealedDumpError(
            f"Invalid bfloat16 widening dtype pair{tag}: ({low_raw.dtype!r}, {high_raw.dtype!r}); "
            f"expected ('{BF16_DTYPE}', '<f4')"
        )
    low_iter = struct.iter_unpack("<H", low_raw.data)
    high_iter = struct.iter_unpack("<I", high_raw.data)
    for idx, ((u16,), (u32,)) in enumerate(zip(low_iter, high_iter, strict=True)):
        if (u32 & 0xFFFF) != 0 or (u32 >> 16) != u16:
            raise SealedDumpError(
                f"bfloat16 widening mismatch{tag} at index {idx}: (0x{u16:04x}, 0x{u32:08x})"
            )


def _flatten_nested(obj: Any) -> list[Any]:
    if not isinstance(obj, (list, tuple)):
        return [obj]
    out: list[Any] = []
    for item in obj:
        out.extend(_flatten_nested(item))
    return out


def _coerce_dump_array(arr: Any) -> RawArray | StringArray:
    """Coerce a numeric/bool or string array (``StringArray``, NumPy ``<U``/``|S``) without importing NumPy."""
    if isinstance(arr, StringArray):
        return arr

    dtype_obj = getattr(arr, "dtype", None)
    shape_obj = getattr(arr, "shape", None)
    tolist_fn = getattr(arr, "tolist", None)
    if dtype_obj is not None and shape_obj is not None and callable(tolist_fn):
        kind = getattr(dtype_obj, "kind", None)
        raw_descr = str(getattr(dtype_obj, "str", None) or dtype_obj)
        m = _NUMPY_STR_DESCR_RE.match(raw_descr)
        str_kind = kind if kind in ("U", "S", "T") else (m.group(1) if m is not None else None)
        if str_kind in ("U", "S", "T"):
            shape_dims: list[int] = []
            for d in shape_obj:
                if isinstance(d, bool) or not isinstance(d, int) or d < 0:
                    raise ValueError(f"Invalid dimension in shape {shape_obj!r}: {d!r}")
                shape_dims.append(d)
            shape = tuple(shape_dims)
            if math.prod(shape) == 0:
                return StringArray(shape=shape, values=())
            if shape == ():
                raw_items = [tolist_fn()]
            else:
                reshape_fn = getattr(arr, "reshape", None)
                raw_items = (
                    list(reshape_fn(-1).tolist())
                    if callable(reshape_fn)
                    else _flatten_nested(tolist_fn())
                )
            if str_kind == "S":
                decoded_items: list[str] = []
                for item in raw_items:
                    if not isinstance(item, bytes):
                        raise ValueError(
                            f"Expected bytes elements for byte-string dtype {raw_descr!r}, got {type(item).__name__}"
                        )
                    try:
                        decoded_items.append(item.decode("utf-8", errors="strict"))
                    except UnicodeDecodeError as exc:
                        raise ValueError(
                            f"Invalid UTF-8 bytes in {raw_descr!r} array element: {exc}"
                        ) from exc
                return StringArray(shape=shape, values=tuple(decoded_items))
            return StringArray(shape=shape, values=tuple(raw_items))

    return coerce_to_raw_array(arr)


def _coerce_case_arrays(
    raw_map: Mapping[str, Any], *, context_label: str
) -> dict[str, RawArray | StringArray]:
    if not isinstance(raw_map, Mapping) or not raw_map:
        raise SealedDumpError(f"{context_label} must be a non-empty mapping of array_key -> array")
    coerced: dict[str, RawArray | StringArray] = {}
    str_keys: set[str] = set()
    for raw_key, arr in raw_map.items():
        norm_key = _normalize_array_key(raw_key)
        if norm_key in coerced:
            raise SealedDumpError(
                f"Duplicate array key after .npy normalization in {context_label}: "
                f"{raw_key!r} collides with {norm_key!r}"
            )
        try:
            val = _coerce_dump_array(arr)
        except (TypeError, ValueError) as exc:
            raise SealedDumpError(f"Cannot encode {context_label}[{norm_key!r}]: {exc}") from exc
        if isinstance(val, StringArray):
            if norm_key.endswith(".offsets") or norm_key.endswith(".utf8"):
                raise SealedDumpError(
                    f"str.utf8 array key {norm_key!r} in {context_label} must not end with '.offsets' or '.utf8'"
                )
            str_keys.add(norm_key)
        coerced[norm_key] = val
    for sk in sorted(str_keys):
        for suffix in (".offsets", ".utf8"):
            coll = f"{sk}{suffix}"
            if coll in coerced:
                raise SealedDumpError(
                    f"{context_label}: array key {coll!r} collides with str.utf8 2-member key {sk!r}"
                )
    return coerced


def _resolve_producer_run_id(producer_run_id: str | None) -> str | None:
    if producer_run_id is None:
        env_val = (
            os.environ.get("BTH_CHILD_RUN_ID", "").strip()
            or os.environ.get("BTH_RUN_ID", "").strip()
        )
        eff: str | None = env_val or None
    else:
        if not isinstance(producer_run_id, str) or not producer_run_id.strip():
            raise SealedDumpError(f"Invalid producer_run_id: {producer_run_id!r}")
        eff = producer_run_id
    if eff is not None:
        _validate_safe_key(eff, "producer_run_id")
        if _has_sentinel_token(eff, is_run_id=True):
            raise SealedDumpError(f"Sentinel producer_run_id refused: {eff!r}")
    return eff


def _normalize_arm_runtimes(
    arm_runtimes: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    if arm_runtimes is None:
        return {}
    if not isinstance(arm_runtimes, Mapping):
        raise SealedDumpError("arm_runtimes must be a mapping")
    out: dict[str, dict[str, Any]] = {}
    for raw_arm, entry in arm_runtimes.items():
        if not isinstance(raw_arm, str) or not raw_arm.strip():
            raise SealedDumpError(f"Invalid arm_runtimes key: {raw_arm!r}")
        if not isinstance(entry, Mapping):
            raise SealedDumpError(f"arm_runtimes[{raw_arm!r}] must be a mapping")
        key_low = raw_arm.strip().lower()
        norm_arm = _ARM_ALIASES.get(key_low, key_low)
        if norm_arm in out:
            raise SealedDumpError(
                f"Duplicate arm_runtimes entry after normalization: {raw_arm!r} -> {norm_arm!r}"
            )
        out[norm_arm] = _unwrap_runtime_entry(entry, label=f"arm_runtimes[{raw_arm!r}]")
    return out


def _enforce_write_time_float64_torch_guard(arm_runtimes: Mapping[str, Mapping[str, Any]]) -> None:
    f64_rt = arm_runtimes.get("float64")
    if not isinstance(f64_rt, Mapping):
        return
    torch_block = f64_rt.get("torch")
    if not isinstance(torch_block, Mapping) or torch_block.get("status") != "captured":
        return
    fields = torch_block.get("fields")
    dt_field = fields.get("default_dtype") if isinstance(fields, Mapping) else None
    if not isinstance(dt_field, Mapping) or dt_field != {
        "status": "captured",
        "value": "torch.float64",
    }:
        raise SealedDumpError(
            "Write-time #6925 guard: float64 arm captured torch without "
            "default_dtype == {'status': 'captured', 'value': 'torch.float64'} "
            f"(got {dt_field!r}); wrap execution with torch.set_default_dtype(torch.float64) "
            "outside sealed_dump_arm(...)"
        )


def _verify_input_quantization(
    *,
    case_mode: str,
    coerced_by_case: Mapping[str, Mapping[str, RawArray | StringArray]],
    input_quantization: str | None,
    input_pairs: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    if input_quantization is not None and input_quantization not in INPUT_QUANTIZATION_MODES:
        raise SealedDumpError(
            f"Invalid input_quantization {input_quantization!r}; expected one of {sorted(INPUT_QUANTIZATION_MODES)}"
        )

    pairs_list = list(input_pairs) if input_pairs is not None else []
    if pairs_list:
        eff_mode = input_quantization or "quantized_to_lower_arm"
        if eff_mode == "single_arm":
            raise SealedDumpError(
                "input_quantization='single_arm' is incompatible with non-empty input_pairs"
            )
        recorded_pairs: list[dict[str, Any]] = []
        for idx, pair in enumerate(pairs_list):
            if not isinstance(pair, Mapping):
                raise SealedDumpError(f"input_pairs[{idx}] must be a mapping")
            raw_case = pair.get("case")
            if case_mode == "multi":
                if not isinstance(raw_case, str) or not raw_case.strip():
                    raise SealedDumpError(f"input_pairs[{idx}]['case'] is required in cases mode")
                case_key = _validate_safe_key(raw_case, f"input_pairs[{idx}].case")
                if case_key not in coerced_by_case:
                    raise SealedDumpError(
                        f"input_pairs[{idx}].case {case_key!r} not found in cases"
                    )
            else:
                if raw_case is not None:
                    raise SealedDumpError(f"input_pairs[{idx}]['case'] is forbidden in arrays mode")
                case_key = "arrays"

            low_key = _normalize_array_key(pair.get("lower_key"))
            high_key = _normalize_array_key(pair.get("higher_key"))
            if low_key == high_key:
                raise SealedDumpError(
                    f"input_pairs[{idx}] lower_key and higher_key must be distinct ({low_key!r})"
                )
            case_arrays = coerced_by_case[case_key]
            if low_key not in case_arrays:
                raise SealedDumpError(
                    f"input_pairs[{idx}].lower_key {low_key!r} missing from {case_key!r}"
                )
            if high_key not in case_arrays:
                raise SealedDumpError(
                    f"input_pairs[{idx}].higher_key {high_key!r} missing from {case_key!r}"
                )
            low_raw = case_arrays[low_key]
            high_raw = case_arrays[high_key]
            pair_label = (
                f"{case_key}:{low_key}->{high_key}"
                if case_mode == "multi"
                else f"{low_key}->{high_key}"
            )
            if eff_mode == "quantized_to_lower_arm":
                verify_exact_ieee754_widening(low_raw, high_raw, label=pair_label)
            recorded_pairs.append(
                {
                    "case": case_key if case_mode == "multi" else None,
                    "lower_key": low_key,
                    "higher_key": high_key,
                    "lower_dtype": low_raw.dtype,
                    "higher_dtype": high_raw.dtype,
                    "lower_shape": list(low_raw.shape),
                    "higher_shape": list(high_raw.shape),
                }
            )
        return {
            "mode": eff_mode,
            "verified": eff_mode == "quantized_to_lower_arm",
            "floor_eligible": eff_mode == "quantized_to_lower_arm",
            "pairs": recorded_pairs,
        }

    eff_mode = input_quantization or "single_arm"
    if eff_mode == "quantized_to_lower_arm":
        raise SealedDumpError(
            "input_quantization='quantized_to_lower_arm' requires non-empty input_pairs"
        )
    return {
        "mode": eff_mode,
        "verified": False,
        "floor_eligible": False,
        "pairs": [],
    }


def write_sealed_dump(
    *,
    store: ParityStore | Path | str,
    upstream_repo: str,
    upstream_commit: str,
    producer_script: Path | str,
    arrays: Mapping[str, Any] | None = None,
    cases: Mapping[str, Mapping[str, Any]] | None = None,
    producer_run_id: str | None = None,
    weights_sha256: str | None = None,
    env_blob_sha256: str | None = None,
    frameworks: Sequence[str] | None = None,
    runtime: Mapping[str, Any] | None = None,
    arm_runtimes: Mapping[str, Mapping[str, Any]] | None = None,
    input_quantization: str | None = None,
    input_pairs: Sequence[Mapping[str, str]] | None = None,
    out_dir: Path | str | None = None,
    metadata: Mapping[str, Any] | None = None,
    compared_calls: Sequence[Mapping[str, Any]] = (),
) -> SealedDumpWriteResult:
    """Write a canonical ``sealed_dump.v1`` archive and manifest using pure Python stdlib.

    The manifest records the sha256 of the reference's files that this process has loaded, so that a
    copy of them is recognised in the port's calls. *compared_calls* takes the records of
    ``compared_call(side="reference")``; they also tell which code ran as the reference.
    Without them the grade says that a copy of the reference could not be checked for.
    """
    if isinstance(compared_calls, Mapping) or not all(
        isinstance(c, Mapping) and c.get("side") == "reference" for c in compared_calls
    ):
        raise SealedDumpError(
            'compared_calls takes the records of compared_call(side="reference"): pass cr.records'
        )
    if arrays is not None and cases is not None:
        raise SealedDumpError("Pass exactly one of 'arrays' or 'cases', not both")
    if arrays is None and cases is None:
        raise SealedDumpError("Exactly one of 'arrays' or 'cases' must be provided")

    if (
        not isinstance(upstream_repo, str)
        or not upstream_repo.strip()
        or _has_sentinel_token(upstream_repo)
    ):
        raise SealedDumpError(f"Invalid or placeholder upstream_repo: {upstream_repo!r}")
    if (
        not isinstance(upstream_commit, str)
        or not upstream_commit.strip()
        or _has_sentinel_token(upstream_commit)
        or _is_low_entropy_hex(upstream_commit)
    ):
        raise SealedDumpError(f"Invalid or placeholder upstream_commit: {upstream_commit!r}")
    norm_repo = upstream_repo.strip()
    norm_commit = upstream_commit.strip()

    script_p = Path(producer_script)
    if not script_p.is_file():
        raise SealedDumpError(f"producer_script does not exist: {script_p}")
    producer_script_sha256 = hashlib.sha256(script_p.read_bytes()).hexdigest()
    producer_script_display = path_for_record(str(script_p.resolve()))

    norm_weights_sha = (
        _validate_strict_sha256_no_placeholder(weights_sha256, label="weights_sha256")
        if weights_sha256 is not None
        else None
    )
    norm_env_sha = (
        _validate_strict_sha256_no_placeholder(env_blob_sha256, label="env_blob_sha256")
        if env_blob_sha256 is not None
        else None
    )
    eff_run_id = _resolve_producer_run_id(producer_run_id)

    validated_fws = _validate_frameworks(frameworks)
    norm_arm_runtimes = _normalize_arm_runtimes(arm_runtimes)
    _enforce_write_time_float64_torch_guard(norm_arm_runtimes)

    if runtime is not None:
        if not isinstance(runtime, Mapping):
            raise SealedDumpError("runtime must be a mapping")
        norm_runtime: dict[str, Any] | None = _unwrap_runtime_entry(runtime, label="runtime")
    elif validated_fws is not None:
        norm_runtime = runtime_snapshot(validated_fws)
    else:
        norm_runtime = None

    if metadata is not None and not isinstance(metadata, Mapping):
        raise SealedDumpError("metadata must be a mapping when provided")

    coerced_by_case: dict[str, dict[str, RawArray | StringArray]] = {}
    if arrays is not None:
        case_mode = "single"
        coerced_by_case["arrays"] = _coerce_case_arrays(arrays, context_label="arrays")
    else:
        case_mode = "multi"
        if not isinstance(cases, Mapping) or not cases:
            raise SealedDumpError("cases must be a non-empty mapping of case_name -> arrays")
        for raw_case, case_map in cases.items():
            case_key = _validate_safe_key(raw_case, "case_name")
            if case_key in coerced_by_case:
                raise SealedDumpError(f"Duplicate case_name: {case_key!r}")
            coerced_by_case[case_key] = _coerce_case_arrays(
                case_map, context_label=f"cases[{case_key!r}]"
            )

    iq_record = _verify_input_quantization(
        case_mode=case_mode,
        coerced_by_case=coerced_by_case,
        input_quantization=input_quantization,
        input_pairs=input_pairs,
    )

    # Encode all bundles in memory before writing anything to the store or out_dir.
    bundles_to_write: dict[str, tuple[str, bytes, str, dict[str, dict[str, Any]]]] = {}
    for case_key in sorted(coerced_by_case):
        case_arrays = coerced_by_case[case_key]
        bundle_bytes = encode_npz(case_arrays)
        bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
        bundle_filename = (
            SINGLE_CASE_BUNDLE_FILENAME if case_mode == "single" else f"{case_key}.npz"
        )
        members_meta: dict[str, dict[str, Any]] = {}
        for arr_key in sorted(case_arrays):
            arr_val = case_arrays[arr_key]
            if isinstance(arr_val, StringArray):
                members_meta[arr_key] = {
                    "member_names": [f"{arr_key}.offsets.npy", f"{arr_key}.utf8.npy"],
                    "dtype": STRING_DTYPE,
                    "shape": list(arr_val.shape),
                    "canonical_digest": arr_val.canonical_digest(),
                }
            else:
                members_meta[arr_key] = {
                    "member_name": f"{arr_key}.npy",
                    "dtype": arr_val.dtype,
                    "shape": list(arr_val.shape),
                    "canonical_digest": canonical_array_digest(
                        arr_val.dtype, arr_val.shape, arr_val.data
                    ),
                }
        bundles_to_write[case_key] = (bundle_filename, bundle_bytes, bundle_sha, members_meta)

    cases_manifest: dict[str, dict[str, Any]] = {
        case_key: {
            "bundle_filename": bundle_filename,
            "bundle_sha256": bundle_sha,
            "members": members_meta,
        }
        for case_key, (
            bundle_filename,
            _bytes,
            bundle_sha,
            members_meta,
        ) in bundles_to_write.items()
    }

    producer_digest = compute_producer_digest(
        upstream_repo=norm_repo,
        upstream_commit=norm_commit,
        producer_script_sha256=producer_script_sha256,
        weights_sha256=norm_weights_sha,
        cases=cases_manifest,
        input_quantization_mode=iq_record["mode"],
        runtime=norm_runtime,
        arm_runtimes=norm_arm_runtimes,
    )

    producer_block: dict[str, Any] = {
        "upstream_repo": norm_repo,
        "upstream_commit": norm_commit,
        "producer_script": producer_script_display,
        "producer_script_sha256": producer_script_sha256,
        "producer_digest": producer_digest,
    }
    if eff_run_id is not None:
        producer_block["producer_run_id"] = eff_run_id
    producer_block["reference_code"] = reference_code(
        norm_repo, norm_commit, compared_calls, producer_script=str(script_p)
    )
    if norm_weights_sha is not None:
        producer_block["weights_sha256"] = norm_weights_sha
    if norm_env_sha is not None:
        producer_block["env_blob_sha256"] = norm_env_sha
    if norm_runtime is not None:
        producer_block["runtime"] = norm_runtime

    manifest: dict[str, Any] = {
        "schema_version": SEALED_DUMP_SCHEMA,
        "case_mode": case_mode,
        "producer": producer_block,
        "arm_runtimes": {k: norm_arm_runtimes[k] for k in sorted(norm_arm_runtimes)},
        "input_quantization": iq_record,
        "cases": cases_manifest,
    }
    if metadata is not None:
        manifest["metadata"] = dict(metadata)

    try:
        manifest_bytes = (
            json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SealedDumpError(f"Failed to serialize sealed_dump.v1 manifest: {exc}") from exc

    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    case_bundle_sha256s: dict[str, str] = {}
    for case_key, (
        _bundle_filename,
        bundle_bytes,
        bundle_sha,
        _members,
    ) in bundles_to_write.items():
        stored_sha = parity_store.put_bytes(bundle_bytes)
        if stored_sha != bundle_sha:
            raise SealedDumpError(f"Internal bundle digest mismatch for case {case_key!r}")
        case_bundle_sha256s[case_key] = stored_sha

    dump_sha256 = parity_store.put_bytes(manifest_bytes)
    manifest_path = _sealed_dump_manifest_path(parity_store, dump_sha256)
    atomic_write_json(manifest_path, {"dump_sha256": dump_sha256, "manifest": manifest})

    resolved_out_dir: Path | None = None
    if out_dir is not None:
        out_path = Path(out_dir).resolve()
        out_path.mkdir(parents=True, exist_ok=True)
        exported_hashes: dict[str, str] = {"sealed_dump.manifest.json": dump_sha256}
        for bundle_filename, bundle_bytes, bundle_sha, _members in bundles_to_write.values():
            atomic_write_bytes(out_path / bundle_filename, bundle_bytes)
            exported_hashes[bundle_filename] = bundle_sha
        atomic_write_bytes(out_path / "sealed_dump.manifest.json", manifest_bytes)
        sha_lines = [f"{sha}  {fname}" for fname, sha in sorted(exported_hashes.items())]
        atomic_write_bytes(
            out_path / "MANIFEST.sha256",
            ("\n".join(sha_lines) + "\n").encode("utf-8"),
        )
        resolved_out_dir = out_path

    return SealedDumpWriteResult(
        dump_sha256=dump_sha256,
        manifest=manifest,
        manifest_path=manifest_path,
        case_bundle_sha256s=case_bundle_sha256s,
        out_dir=resolved_out_dir,
        input_quantization=iq_record,
    )
