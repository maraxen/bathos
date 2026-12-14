"""Canonical .npy and .npz writer using only Python stdlib and cisternal-core."""

from __future__ import annotations

import io
import json
import os
import struct
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cisternal_core.compare.protocol import (
    STRING_DTYPE,
    StringArray,
    canonical_array_digest,
    canonical_array_digest_from_npy,
    decode_npy_raw,
    encode_string_npz,
)

_NPY_MAGIC = b"\x93NUMPY"
_DTYPE_STRUCT: dict[str, str] = {
    "|b1": "?",
    "<i1": "b",
    "<i2": "h",
    "<i4": "i",
    "<i8": "q",
    "<u1": "B",
    "<u2": "H",
    "<u4": "I",
    "<u8": "Q",
    "<f4": "f",
    "<f8": "d",
}
_DTYPE_ALIASES: dict[str, str] = {
    "bool": "|b1",
    "b1": "|b1",
    "|b1": "|b1",
    "int8": "<i1",
    "i1": "<i1",
    "<i1": "<i1",
    "int16": "<i2",
    "i2": "<i2",
    "<i2": "<i2",
    "int32": "<i4",
    "i4": "<i4",
    "<i4": "<i4",
    "int64": "<i8",
    "i8": "<i8",
    "<i8": "<i8",
    "uint8": "<u1",
    "u1": "<u1",
    "<u1": "<u1",
    "uint16": "<u2",
    "u2": "<u2",
    "<u2": "<u2",
    "uint32": "<u4",
    "u4": "<u4",
    "<u4": "<u4",
    "uint64": "<u8",
    "u8": "<u8",
    "<u8": "<u8",
    "float32": "<f4",
    "f4": "<f4",
    "<f4": "<f4",
    "float64": "<f8",
    "f8": "<f8",
    "<f8": "<f8",
}


@dataclass(frozen=True)
class StdlibArray:
    """Zero-numpy implementation of cisternal-core's ArrayPayload protocol."""

    shape: tuple[int, ...]
    dtype: str
    raw_bytes: bytes


def _normalize_dtype(dtype: str) -> str:
    norm = _DTYPE_ALIASES.get(dtype)
    if norm is None:
        raise ValueError(f"Unsupported canonical dtype {dtype!r}")
    return norm


def _infer_shape_and_flat(value: Any) -> tuple[tuple[int, ...], list[Any]]:
    if not isinstance(value, (list, tuple)):
        return (), [value]
    if len(value) == 0:
        return (0,), []
    first_shape, _ = _infer_shape_and_flat(value[0])
    flat: list[Any] = []
    for item in value:
        sub_shape, sub_flat = _infer_shape_and_flat(item)
        if sub_shape != first_shape:
            raise ValueError(f"Ragged array is not dense rectangular: {sub_shape} != {first_shape}")
        flat.extend(sub_flat)
    return (len(value), *first_shape), flat


def _infer_dtype(flat: Sequence[Any]) -> str:
    if not flat:
        return "<f8"
    if all(isinstance(v, str) for v in flat):
        return STRING_DTYPE
    if all(isinstance(v, bool) for v in flat):
        return "|b1"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in flat):
        return "<i8"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in flat):
        return "<f8"
    raise TypeError(f"Cannot infer homogeneous numeric/bool/string dtype from elements: {flat[:4]!r}")


def to_payload(value: Any, *, dtype: str | None = None) -> StdlibArray | StringArray:
    """Convert a Python scalar, nested list, ArrayPayload, or StringArray into a cisternal-core payload."""
    if isinstance(value, StringArray):
        return value
    if isinstance(value, StdlibArray):
        return value
    if hasattr(value, "shape") and hasattr(value, "dtype") and hasattr(value, "raw_bytes"):
        return StdlibArray(
            shape=tuple(int(d) for d in value.shape),
            dtype=str(value.dtype),
            raw_bytes=bytes(value.raw_bytes),
        )
    shape, flat = _infer_shape_and_flat(value)
    inferred = _infer_dtype(flat)
    if inferred == STRING_DTYPE:
        if dtype is not None and dtype != STRING_DTYPE:
            raise ValueError(f"String payload cannot use dtype {dtype!r}")
        return StringArray(shape=shape, values=tuple(str(v) for v in flat))
    target_dtype = _normalize_dtype(dtype) if dtype is not None else inferred
    fmt = _DTYPE_STRUCT[target_dtype]
    if target_dtype == "|b1":
        coerced: list[Any] = [bool(v) for v in flat]
    elif target_dtype.startswith(("<i", "<u")):
        coerced = [int(v) for v in flat]
    else:
        coerced = [float(v) for v in flat]
    raw = struct.pack(f"<{len(coerced)}{fmt}", *coerced) if coerced else b""
    return StdlibArray(shape=shape, dtype=target_dtype, raw_bytes=raw)


def encode_npy(value: Any, *, dtype: str | None = None) -> bytes:
    """Encode a numeric/bool scalar, dense list, or ArrayPayload as canonical .npy bytes."""
    payload = to_payload(value, dtype=dtype)
    if isinstance(payload, StringArray):
        raise TypeError("StringArray must be encoded via encode_npz / encode_string_npz")
    descr = _normalize_dtype(payload.dtype)
    shape_repr = repr(payload.shape) if len(payload.shape) != 1 else f"({payload.shape[0]},)"
    header_dict = f"{{'descr': {descr!r}, 'fortran_order': False, 'shape': {shape_repr}, }}"
    header_bytes = header_dict.encode("latin1")
    # Pad total pre-payload length (magic + version + hdr_len + header + newline) to a 64-byte boundary.
    total_v1 = 10 + len(header_bytes) + 1
    if total_v1 <= 65535 + 10:
        pad = (-total_v1) % 64
        padded = header_bytes + (b" " * pad) + b"\n"
        prefix = _NPY_MAGIC + struct.pack("<BBH", 1, 0, len(padded))
    else:
        total_v2 = 12 + len(header_bytes) + 1
        pad = (-total_v2) % 64
        padded = header_bytes + (b" " * pad) + b"\n"
        prefix = _NPY_MAGIC + struct.pack("<BBI", 2, 0, len(padded))
    return prefix + padded + payload.raw_bytes


def encode_npz(arrays: Mapping[str, Any]) -> bytes:
    """Encode a mapping of array name -> value into deterministic compressed .npz bytes."""
    buf = io.BytesIO()
    string_arrays: dict[str, StringArray] = {}
    numeric_entries: list[tuple[str, bytes]] = []
    for name in sorted(arrays):
        payload = to_payload(arrays[name])
        if isinstance(payload, StringArray):
            string_arrays[name] = payload
        else:
            numeric_entries.append((name, encode_npy(payload)))

    if len(string_arrays) == 1 and not numeric_entries:
        sname, sarr = next(iter(string_arrays.items()))
        return encode_string_npz(sname, sarr)

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, npy_bytes in numeric_entries:
            info = zipfile.ZipInfo(f"{name}.npy", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, npy_bytes)
        for sname, sarr in string_arrays.items():
            str_npz = encode_string_npz(sname, sarr)
            with zipfile.ZipFile(io.BytesIO(str_npz), "r") as str_zf:
                for member in sorted(str_zf.namelist()):
                    info = zipfile.ZipInfo(member, date_time=(1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    zf.writestr(info, str_zf.read(member))
    return buf.getvalue()


def canonical_digest_for_value(value: Any, *, dtype: str | None = None) -> str:
    """Compute canonical cisternal-core array digest without numpy."""
    payload = to_payload(value, dtype=dtype)
    if isinstance(payload, StringArray):
        raw_str = json.dumps(list(payload.values), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return canonical_array_digest(STRING_DTYPE, payload.shape, raw_str)
    return canonical_array_digest_from_npy(encode_npy(payload))


def atomic_write_bytes(path: os.PathLike[str] | str, data: bytes) -> None:
    target = os.fspath(path)
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{target}.tmp.{os.getpid()}"
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


def decode_npy_canonical_digest(npy_bytes: bytes) -> str:
    """Decode raw .npy bytes via cisternal-core and return canonical sha256 hex digest."""
    dtype, shape, raw_bytes = decode_npy_raw(npy_bytes)
    return canonical_array_digest(dtype, shape, raw_bytes)
