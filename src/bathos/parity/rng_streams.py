"""Sealed RNG stream bundles, NumPy/Torch recorders, cursors, and transforms (WP09b; spec 261123 §3.8).

Implements:
- Transform registry (``identity``, ``abs_argsort_order``, ``inverse_cdf_categorical``) with a
  self-verifying toy test suite so mutated transforms or toy tests fail loudly.
- Reference-side draw recorders (:class:`NumpyDrawRecorder`, :class:`TorchDrawRecorder`) capturing
  ``site_id``, ``distribution``, ``shape``, ``dtype``, and ``call_order``.
- Sealed stream bundle writer & reader (:func:`write_stream_bundle`, :func:`load_stream_bundle`)
  with deterministic little-endian ``.npz`` archives and SHA-256 pin files (``pins.json``),
  raising :class:`~bathos.errors.StreamBundleError` on missing stems or pin mismatches.
- Bathos-native stream-injector protocol (:class:`StreamInjectorProtocol`, :class:`StreamInjector`)
  with per-site cursor tracking, raising :class:`~bathos.errors.StreamUnusedError`
  (``STREAM_UNUSED``) on unconsumed/partial sites at finalization and
  :class:`~bathos.errors.StreamExhaustedError` (``STREAM_EXHAUSTED``) on reads past the end.

CRITICAL: This module NEVER imports ``torch``, ``jax``, or ``xtrax`` at top level. ``torch`` is
imported lazily only inside :class:`TorchDrawRecorder` when a caller constructs one without an
explicit ``torch_mod``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np

from bathos.errors import (
    RngCheckError,
    StreamBundleError,
    StreamExhaustedError,
    StreamUnusedError,
    TorchAdapterError,
)
from bathos.parity.npy_stdlib import (
    RawArray,
    canonical_array_digest,
    coerce_to_raw_array,
    decode_npz,
    encode_npz,
    normalize_dtype_str,
)
from bathos.parity.rng import DrawSite, DrawSiteTracker, RngCheckResult, RngViolation, SchemeMapping
from bathos.parity.schema import RNG_TRANSFORMS
from bathos.parity.store import validate_safe_store_segment

STREAM_BUNDLE_SCHEMA = "stream_bundle.v1"
STREAM_PINS_SCHEMA = "stream_pins.v1"

_ARCHIVE_FILENAME = "streams.npz"
_MANIFEST_FILENAME = "manifest.json"
_PINS_FILENAME = "pins.json"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return (
        json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        + "\n"
    ).encode("utf-8")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _to_le_contiguous_array(value: Any) -> np.ndarray:
    arr = np.asarray(value)
    if arr.dtype.kind in ("U", "S", "O", "V"):
        raise StreamBundleError(f"Unsupported RNG stream array dtype {arr.dtype!r}")
    # Ensure canonical little-endian C-contiguous layout
    if arr.dtype.byteorder == ">":
        arr = arr.astype(arr.dtype.newbyteorder("<"), copy=True)
    else:
        arr = np.ascontiguousarray(arr)
    return arr


def _raw_to_numpy(raw: RawArray) -> np.ndarray:
    return np.frombuffer(raw.data, dtype=np.dtype(raw.dtype)).reshape(raw.shape).copy()


def _normalize_dtype_name(dtype: Any) -> str:
    if isinstance(dtype, np.dtype):
        return normalize_dtype_str(dtype.str)
    s = str(dtype).strip()
    if s.startswith("torch."):
        s = s.removeprefix("torch.")
    return normalize_dtype_str(s)


# ── Transform Registry & Self-Verifying Toy Suite ─────────────────────────────


def transform_identity(values: Any) -> np.ndarray:
    """Identity RNG transform: copy values unchanged."""
    return np.array(values, copy=True)


def transform_abs_argsort_order(values: Any, *, axis: int = -1) -> np.ndarray:
    """Return stable indices ordering ``abs(values)`` ascending along *axis*."""
    arr = np.asarray(values)
    if arr.ndim == 0:
        raise RngCheckError("abs_argsort_order requires an array with ndim >= 1")
    return np.argsort(np.abs(arr), axis=axis, kind="stable").astype(np.int64, copy=False)


def transform_inverse_cdf_categorical(
    u: Any,
    *,
    probs: Any,
    axis: int = -1,
) -> np.ndarray:
    """Map uniform draws *u* in ``[0, 1)`` to categorical indices via inverse CDF of *probs*."""
    u_arr = np.asarray(u, dtype=np.float64)
    p_arr = np.asarray(probs, dtype=np.float64)
    if p_arr.ndim == 0:
        raise RngCheckError("inverse_cdf_categorical requires non-empty probs with ndim >= 1")
    if not np.all(np.isfinite(p_arr)) or np.any(p_arr < 0.0):
        raise RngCheckError("inverse_cdf_categorical requires finite non-negative probs")
    if not np.all(np.isfinite(u_arr)) or np.any(u_arr < 0.0) or np.any(u_arr >= 1.0):
        raise RngCheckError("inverse_cdf_categorical requires uniform draws u in [0, 1)")

    if p_arr.ndim == 1:
        k = p_arr.shape[0]
        if k == 0:
            raise RngCheckError("inverse_cdf_categorical requires non-empty probs with ndim >= 1")
        out_ndim = u_arr.ndim + 1
        norm_axis = axis if axis >= 0 else out_ndim + axis
        if not (0 <= norm_axis < out_ndim):
            raise RngCheckError(
                f"inverse_cdf_categorical axis {axis} out of bounds for u.ndim={u_arr.ndim}"
            )
        total = float(np.sum(p_arr))
        if not (total > 0.0):
            raise RngCheckError(
                "inverse_cdf_categorical requires strictly positive probability sum"
            )
        norm_p = p_arr / total
        cdf_1d = np.cumsum(norm_p)
        last_pos_idx = int(np.flatnonzero(p_arr > 0.0)[-1])
        # Clamp the last positive-probability bin (and any trailing zero bins) to 1.0 so u near 1.0
        # can never spill into a trailing zero-probability bin due to float rounding.
        cdf_1d[last_pos_idx:] = 1.0
        cdf_shape = [1] * out_ndim
        cdf_shape[norm_axis] = k
        cdf = cdf_1d.reshape(cdf_shape)
        u_exp = np.expand_dims(u_arr, axis=norm_axis)
        idx = np.argmax(u_exp < cdf, axis=norm_axis).astype(np.int64, copy=False)
        return np.minimum(idx, last_pos_idx).astype(np.int64, copy=False)

    if axis < -p_arr.ndim or axis >= p_arr.ndim:
        raise RngCheckError(
            f"inverse_cdf_categorical axis {axis} out of bounds for probs.ndim={p_arr.ndim}"
        )
    norm_axis = axis if axis >= 0 else p_arr.ndim + axis
    k = p_arr.shape[norm_axis]
    if k == 0:
        raise RngCheckError("inverse_cdf_categorical requires non-empty probs with ndim >= 1")

    totals = np.sum(p_arr, axis=norm_axis, keepdims=True)
    if not np.all(totals > 0.0):
        raise RngCheckError("inverse_cdf_categorical requires strictly positive probability sum")
    norm_p = p_arr / totals
    cdf = np.cumsum(norm_p, axis=norm_axis)
    pos = p_arr > 0.0
    rev_pos_count = np.flip(np.cumsum(np.flip(pos, axis=norm_axis), axis=norm_axis), axis=norm_axis)
    at_or_after_last_pos = (rev_pos_count == 0) | ((rev_pos_count == 1) & pos)
    cdf = np.where(at_or_after_last_pos, 1.0, cdf)

    u_exp = np.expand_dims(u_arr, axis=norm_axis)
    idx = np.argmax(u_exp < cdf, axis=norm_axis).astype(np.int64, copy=False)
    last_pos_idx = (k - 1) - np.argmax(np.flip(pos, axis=norm_axis), axis=norm_axis)
    return np.minimum(idx, last_pos_idx).astype(np.int64, copy=False)


def _toy_test_identity(fn: Callable[..., np.ndarray]) -> None:
    toy = np.array([-1.5, 0.0, 2.25, -0.0], dtype=np.float32)
    out = np.asarray(fn(toy))
    assert out.shape == toy.shape and out.dtype == toy.dtype, (
        f"identity toy test failed shape/dtype: expected ({toy.shape}, {toy.dtype}), got ({out.shape}, {out.dtype})"
    )
    assert np.array_equal(out.view(np.uint32), toy.view(np.uint32)), (
        "identity toy test failed bitwise equality"
    )


def _toy_test_abs_argsort_order(fn: Callable[..., np.ndarray]) -> None:
    toy = np.array([-3.0, 0.5, -1.2, 2.0], dtype=np.float32)
    expected = np.array([1, 2, 3, 0], dtype=np.int64)
    out = np.asarray(fn(toy))
    assert out.shape == expected.shape and np.array_equal(out, expected), (
        f"abs_argsort_order toy test failed: expected {expected.tolist()}, got {out.tolist()}"
    )
    # Tie-stability check: equal magnitudes preserve input order
    tie_toy = np.array([-1.0, 1.0, -0.5, 0.5], dtype=np.float32)
    tie_expected = np.array([2, 3, 0, 1], dtype=np.int64)
    tie_out = np.asarray(fn(tie_toy))
    assert np.array_equal(tie_out, tie_expected), (
        f"abs_argsort_order tie-stability toy test failed: expected {tie_expected.tolist()}, got {tie_out.tolist()}"
    )


def _toy_test_inverse_cdf_categorical(fn: Callable[..., np.ndarray]) -> None:
    probs = np.array([0.2, 0.0, 0.5, 0.3], dtype=np.float64)
    u = np.array([0.0, 0.19, 0.20, 0.69, 0.70, 0.99], dtype=np.float64)
    expected = np.array([0, 0, 2, 2, 3, 3], dtype=np.int64)
    out = np.asarray(fn(u, probs=probs))
    assert out.shape == expected.shape and np.array_equal(out, expected), (
        f"inverse_cdf_categorical toy test failed: expected {expected.tolist()}, got {out.tolist()}"
    )
    probs_trail = np.array([0.3, 0.7 - 1e-15, 0.0], dtype=np.float64)
    u_edge = np.array([1.0 - 1.1102230246251565e-16], dtype=np.float64)
    out_trail = np.asarray(fn(u_edge, probs=probs_trail))
    assert out_trail.tolist() == [1], (
        f"inverse_cdf_categorical trailing-zero toy test failed: expected [1], got {out_trail.tolist()}"
    )


@dataclass(frozen=True)
class TransformSpec:
    """Registered RNG scheme-mapping transform paired with its self-verifying toy test."""

    name: str
    fn: Callable[..., np.ndarray]
    toy_test: Callable[[Callable[..., np.ndarray]], None]


RNG_TRANSFORM_REGISTRY: dict[str, TransformSpec] = {
    "identity": TransformSpec("identity", transform_identity, _toy_test_identity),
    "abs_argsort_order": TransformSpec(
        "abs_argsort_order", transform_abs_argsort_order, _toy_test_abs_argsort_order
    ),
    "inverse_cdf_categorical": TransformSpec(
        "inverse_cdf_categorical",
        transform_inverse_cdf_categorical,
        _toy_test_inverse_cdf_categorical,
    ),
}

if frozenset(RNG_TRANSFORM_REGISTRY) != RNG_TRANSFORMS:  # pragma: no cover - invariant guard
    raise RuntimeError(
        f"RNG_TRANSFORM_REGISTRY keys {sorted(RNG_TRANSFORM_REGISTRY)} != schema RNG_TRANSFORMS {sorted(RNG_TRANSFORMS)}"
    )


def get_transform(name: str) -> TransformSpec:
    """Return the :class:`TransformSpec` for *name* or raise :class:`RngCheckError`."""
    spec = RNG_TRANSFORM_REGISTRY.get(name)
    if spec is None:
        raise RngCheckError(
            f"Unknown RNG transform {name!r}; expected one of {sorted(RNG_TRANSFORM_REGISTRY)}"
        )
    return spec


def apply_transform(name: str, values: Any, **params: Any) -> np.ndarray:
    """Apply registered transform *name* to *values*."""
    spec = get_transform(name)
    return np.asarray(spec.fn(values, **params))


def verify_transform_toy_test(
    name: str,
    *,
    transform_fn: Callable[..., np.ndarray] | None = None,
) -> None:
    """Run the self-verifying toy test for *name* (or a candidate *transform_fn*)."""
    spec = get_transform(name)
    target = spec.fn if transform_fn is None else transform_fn
    spec.toy_test(target)


def run_transform_toy_tests(
    registry: Mapping[str, TransformSpec] | None = None,
) -> dict[str, bool]:
    """Run every transform's toy test and return ``{name: True}``, raising loudly on any failure."""
    reg = RNG_TRANSFORM_REGISTRY if registry is None else registry
    results: dict[str, bool] = {}
    for name in sorted(reg):
        spec = reg[name]
        spec.toy_test(spec.fn)
        results[name] = True
    return results


# ── Sealed Stream Bundle Writer & Reader ──────────────────────────────────────


@dataclass(frozen=True)
class SealedStreamBundle:
    """Verified in-memory representation of a sealed RNG stream bundle."""

    bundle_dir: Path | None
    bundle_sha256: str
    archive_sha256: str
    manifest: dict[str, Any]
    pins: dict[str, Any]
    streams: dict[str, np.ndarray]


def write_stream_bundle(
    bundle_dir: Path | str,
    streams: Mapping[str, Any],
    *,
    site_metadata: Mapping[str, Mapping[str, Any]] | None = None,
    call_log: Sequence[Mapping[str, Any]] | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
) -> SealedStreamBundle:
    """Write a sealed RNG stream bundle (``streams.npz``, ``manifest.json``, ``pins.json``).

    Each array in *streams* must have leading axis ``n_draws >= 1`` (shape ``(n_draws, *draw_shape)``).
    """
    if not isinstance(streams, Mapping) or not streams:
        raise StreamBundleError("streams must be a non-empty mapping of site_id -> array")

    out_dir = Path(bundle_dir)
    coerced_raw: dict[str, RawArray] = {}
    norm_arrays: dict[str, np.ndarray] = {}
    sites_manifest: dict[str, dict[str, Any]] = {}
    stem_pins: dict[str, str] = {}

    for raw_site_id in sorted(streams):
        site_id = validate_safe_store_segment(raw_site_id, "site_id")
        if site_id.endswith(".npy"):
            raise StreamBundleError(f"site_id {site_id!r} must not end with '.npy'")
        arr = _to_le_contiguous_array(streams[raw_site_id])
        if arr.ndim < 1 or arr.shape[0] < 1:
            raise StreamBundleError(
                f"Stream array for site {site_id!r} must have shape (n_draws, *draw_shape) with n_draws >= 1, got {arr.shape}"
            )
        raw = coerce_to_raw_array(arr)
        digest = canonical_array_digest(raw.dtype, raw.shape, raw.data)
        meta_in = dict((site_metadata or {}).get(site_id, {}))
        n_draws = int(arr.shape[0])
        draw_shape = [int(d) for d in meta_in.get("draw_shape", arr.shape[1:])]
        coerced_raw[site_id] = raw
        norm_arrays[site_id] = arr
        stem_pins[site_id] = digest
        sites_manifest[site_id] = {
            "stem": site_id,
            "member_name": f"{site_id}.npy",
            "distribution": str(meta_in.get("distribution", "unknown")),
            "draw_shape": draw_shape,
            "stream_shape": [int(d) for d in raw.shape],
            "n_draws": n_draws,
            "dtype": raw.dtype,
            "canonical_digest": digest,
        }
        if "call_orders" in meta_in:
            sites_manifest[site_id]["call_orders"] = [int(x) for x in meta_in["call_orders"]]

    archive_bytes = encode_npz(coerced_raw)
    archive_sha = _sha256_bytes(archive_bytes)

    manifest: dict[str, Any] = {
        "schema_version": STREAM_BUNDLE_SCHEMA,
        "archive_filename": _ARCHIVE_FILENAME,
        "archive_sha256": archive_sha,
        "sites": sites_manifest,
        "call_order": [dict(entry) for entry in (call_log or ())],
    }
    if extra_metadata:
        manifest["metadata"] = dict(extra_metadata)

    manifest_bytes = _canonical_json_bytes(manifest)
    manifest_sha = _sha256_bytes(manifest_bytes)

    pins: dict[str, Any] = {
        "schema_version": STREAM_PINS_SCHEMA,
        "bundle_sha256": manifest_sha,
        "files": {
            _MANIFEST_FILENAME: manifest_sha,
            _ARCHIVE_FILENAME: archive_sha,
        },
        "stems": stem_pins,
    }
    pins_bytes = _canonical_json_bytes(pins)

    _atomic_write_bytes(out_dir / _ARCHIVE_FILENAME, archive_bytes)
    _atomic_write_bytes(out_dir / _MANIFEST_FILENAME, manifest_bytes)
    _atomic_write_bytes(out_dir / _PINS_FILENAME, pins_bytes)

    return SealedStreamBundle(
        bundle_dir=out_dir,
        bundle_sha256=manifest_sha,
        archive_sha256=archive_sha,
        manifest=manifest,
        pins=pins,
        streams=norm_arrays,
    )


def load_stream_bundle(
    bundle_dir: Path | str,
    *,
    expected_bundle_sha256: str | None = None,
    required_sites: Sequence[str] | None = None,
) -> SealedStreamBundle:
    """Load and cryptographically verify a sealed stream bundle against its SHA-256 pin file.

    Raises :class:`StreamBundleError` loudly when any file or pin stem is missing or fails
    SHA-256 / canonical-digest verification.
    """
    bdir = Path(bundle_dir)
    if not bdir.is_dir():
        raise StreamBundleError(f"Stream bundle directory does not exist: {bdir}")

    pins_path = bdir / _PINS_FILENAME
    manifest_path = bdir / _MANIFEST_FILENAME
    archive_path = bdir / _ARCHIVE_FILENAME
    for req_path in (pins_path, manifest_path, archive_path):
        if req_path.is_symlink() or not req_path.is_file():
            raise StreamBundleError(
                f"Stream bundle missing required file {req_path.name!r} in {bdir}"
            )

    try:
        pins = json.loads(pins_path.read_text(encoding="utf-8"))
        manifest_bytes = manifest_path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        archive_bytes = archive_path.read_bytes()
    except Exception as exc:
        raise StreamBundleError(f"Failed to read stream bundle in {bdir}: {exc}") from exc

    if not isinstance(pins, dict) or pins.get("schema_version") != STREAM_PINS_SCHEMA:
        raise StreamBundleError(f"Invalid pin file schema in {pins_path}")
    if not isinstance(manifest, dict) or manifest.get("schema_version") != STREAM_BUNDLE_SCHEMA:
        raise StreamBundleError(f"Invalid manifest schema in {manifest_path}")

    files_pins = pins.get("files")
    if not isinstance(files_pins, dict):
        raise StreamBundleError("Pin file missing 'files' mapping")

    manifest_sha = _sha256_bytes(manifest_bytes)
    archive_sha = _sha256_bytes(archive_bytes)

    if files_pins.get(_MANIFEST_FILENAME) != manifest_sha:
        raise StreamBundleError(
            f"Pin mismatch for {_MANIFEST_FILENAME}: pin={files_pins.get(_MANIFEST_FILENAME)!r}, actual={manifest_sha!r}"
        )
    if files_pins.get(_ARCHIVE_FILENAME) != archive_sha:
        raise StreamBundleError(
            f"Pin mismatch for {_ARCHIVE_FILENAME}: pin={files_pins.get(_ARCHIVE_FILENAME)!r}, actual={archive_sha!r}"
        )
    if pins.get("bundle_sha256") != manifest_sha:
        raise StreamBundleError(
            f"Pin bundle_sha256 mismatch: pin={pins.get('bundle_sha256')!r}, actual={manifest_sha!r}"
        )
    if manifest.get("archive_sha256") != archive_sha:
        raise StreamBundleError(
            f"Manifest archive_sha256 mismatch: manifest={manifest.get('archive_sha256')!r}, actual={archive_sha!r}"
        )
    if (
        expected_bundle_sha256 is not None
        and manifest_sha != expected_bundle_sha256.strip().lower()
    ):
        raise StreamBundleError(
            f"Expected stream_bundle_sha256 {expected_bundle_sha256!r}, got {manifest_sha!r}"
        )

    pin_stems = pins.get("stems")
    sites_map = manifest.get("sites")
    if not isinstance(pin_stems, dict) or not isinstance(sites_map, dict):
        raise StreamBundleError("Stream bundle missing 'stems' or 'sites' mapping")

    try:
        decoded = decode_npz(archive_bytes)
    except Exception as exc:
        raise StreamBundleError(f"Corrupt stream archive {_ARCHIVE_FILENAME}: {exc}") from exc

    manifest_stem_set = set(sites_map.keys())
    archive_stem_set = set(decoded.keys())
    pin_stem_set = set(pin_stems.keys())

    missing_in_pins = sorted((manifest_stem_set | archive_stem_set) - pin_stem_set)
    if missing_in_pins:
        raise StreamBundleError(
            f"Pin file missing required stem(s): {missing_in_pins}",
            missing_stems=tuple(missing_in_pins),
        )
    missing_in_archive = sorted((pin_stem_set | manifest_stem_set) - archive_stem_set)
    if missing_in_archive:
        raise StreamBundleError(
            f"Stream archive missing pinned stem(s): {missing_in_archive}",
            missing_stems=tuple(missing_in_archive),
        )
    missing_in_manifest = sorted((pin_stem_set | archive_stem_set) - manifest_stem_set)
    if missing_in_manifest:
        raise StreamBundleError(
            f"Stream manifest missing pinned stem(s): {missing_in_manifest}",
            missing_stems=tuple(missing_in_manifest),
        )

    if required_sites is not None:
        missing_req = sorted(set(required_sites) - pin_stem_set)
        if missing_req:
            raise StreamBundleError(
                f"Stream bundle missing required site(s): {missing_req}",
                missing_stems=tuple(missing_req),
            )

    loaded_streams: dict[str, np.ndarray] = {}
    for stem in sorted(pin_stem_set):
        raw = decoded[stem]
        actual_digest = canonical_array_digest(raw.dtype, raw.shape, raw.data)
        pinned_digest = pin_stems[stem]
        site_meta = sites_map[stem]
        if actual_digest != pinned_digest:
            raise StreamBundleError(
                f"Stream digest mismatch for stem {stem!r}: pin={pinned_digest!r}, actual={actual_digest!r}"
            )
        if not isinstance(site_meta, dict) or site_meta.get("canonical_digest") != actual_digest:
            raise StreamBundleError(f"Manifest canonical_digest mismatch for stem {stem!r}")
        if list(raw.shape) != site_meta.get("stream_shape"):
            raise StreamBundleError(
                f"Stream shape mismatch for stem {stem!r}: manifest={site_meta.get('stream_shape')}, actual={list(raw.shape)}"
            )
        if raw.dtype != site_meta.get("dtype"):
            raise StreamBundleError(
                f"Stream dtype mismatch for stem {stem!r}: manifest={site_meta.get('dtype')!r}, actual={raw.dtype!r}"
            )
        loaded_streams[stem] = _raw_to_numpy(raw)

    return SealedStreamBundle(
        bundle_dir=bdir,
        bundle_sha256=manifest_sha,
        archive_sha256=archive_sha,
        manifest=manifest,
        pins=pins,
        streams=loaded_streams,
    )


# ── Reference-Side Draw Recorders (NumPy & Lazy Torch) ────────────────────────


@dataclass(frozen=True)
class RecordedDraw:
    """Single captured reference RNG draw."""

    call_order: int
    site_id: str
    distribution: str
    draw_shape: tuple[int, ...]
    dtype: str
    array: np.ndarray


class _BaseDrawRecorder:
    """Common draw-site recording state, C-RNG0 tracker binding, and bundle writer."""

    def __init__(
        self,
        *,
        draw_sites: Sequence[DrawSite | Mapping[str, Any]] = (),
        tracker: DrawSiteTracker | None = None,
    ) -> None:
        self._declared_sites: dict[str, DrawSite] = {}
        for item in draw_sites:
            site = (
                item
                if isinstance(item, DrawSite)
                else DrawSite(
                    id=str(item["id"]),
                    distribution=str(item["distribution"]),
                    shape=tuple(int(d) for d in item["shape"]),
                    dtype=str(item["dtype"]),
                    side=item.get("side"),
                )
            )
            self._declared_sites[site.id] = site
        if tracker is not None:
            self._tracker: DrawSiteTracker | None = tracker
        elif self._declared_sites:
            self._tracker = DrawSiteTracker(list(self._declared_sites.values()))
        else:
            self._tracker = None

        self._draws_by_site: dict[str, list[np.ndarray]] = {}
        self._orders_by_site: dict[str, list[int]] = {}
        self._distributions: dict[str, str] = {}
        self._call_log: list[dict[str, Any]] = []
        self._call_counter = 0

    @property
    def tracker(self) -> DrawSiteTracker | None:
        """Return the underlying C-RNG0 :class:`DrawSiteTracker` if configured."""
        return self._tracker

    def _check_outside_rng_advance(self) -> None:
        """Hook for subclasses to report unrecorded RNG state advances."""
        return

    def _refresh_rng_snapshot(self) -> None:
        """Hook for subclasses to refresh expected generator state after a recorded draw."""
        return

    def record_draw(
        self,
        site_id: str,
        value: Any,
        *,
        distribution: str | None = None,
    ) -> np.ndarray:
        """Record one draw array at *site_id* in call order and update C-RNG0 recording count."""
        safe_site = validate_safe_store_segment(site_id, "site_id")
        arr = _to_le_contiguous_array(value)
        declared = self._declared_sites.get(safe_site)
        if self._tracker is not None:
            self._tracker.record_draw(
                safe_site,
                shape=arr.shape,
                dtype=declared.dtype
                if declared is not None
                and _normalize_dtype_name(declared.dtype) == _normalize_dtype_name(arr.dtype)
                else arr.dtype.name,
            )

        existing = self._draws_by_site.get(safe_site)
        if existing:
            prev = existing[0]
            if arr.shape != prev.shape:
                raise RngCheckError(
                    f"draw_site {safe_site!r} shape changed across draws: {prev.shape} -> {arr.shape}"
                )
            if arr.dtype != prev.dtype:
                raise RngCheckError(
                    f"draw_site {safe_site!r} dtype changed across draws: {prev.dtype} -> {arr.dtype}"
                )

        dist_name = distribution or (declared.distribution if declared is not None else "unknown")
        idx = self._call_counter
        self._call_counter += 1
        draw_idx_in_site = len(self._draws_by_site.get(safe_site, ()))

        self._draws_by_site.setdefault(safe_site, []).append(arr.copy())
        self._orders_by_site.setdefault(safe_site, []).append(idx)
        self._distributions.setdefault(safe_site, dist_name)
        self._call_log.append(
            {
                "order": idx,
                "site_id": safe_site,
                "draw_index": draw_idx_in_site,
                "distribution": dist_name,
                "shape": list(arr.shape),
                "dtype": normalize_dtype_str(arr.dtype.str),
            }
        )
        return arr

    def site_arrays(self) -> dict[str, np.ndarray]:
        """Return stacked ``(n_draws, *draw_shape)`` arrays keyed by ``site_id``."""
        return {sid: np.stack(draws, axis=0) for sid, draws in sorted(self._draws_by_site.items())}

    def site_metadata(self) -> dict[str, dict[str, Any]]:
        """Return per-site distribution, draw_shape, and call-order metadata."""
        return {
            sid: {
                "distribution": self._distributions[sid],
                "draw_shape": list(draws[0].shape),
                "call_orders": list(self._orders_by_site[sid]),
            }
            for sid, draws in sorted(self._draws_by_site.items())
        }

    def call_log(self) -> list[dict[str, Any]]:
        """Return a copy of the ordered draw call log."""
        return [dict(entry) for entry in self._call_log]

    def verify_c_rng0(self) -> RngCheckResult:
        """Verify reference-recording C-RNG0 (``recorded == consumed`` per declared draw site, no unrecorded draws)."""
        if self._tracker is None:
            raise RngCheckError("verify_c_rng0 requires declared draw_sites or a DrawSiteTracker")
        self._check_outside_rng_advance()
        res = self._tracker.verify_reference_recording()
        extra_violations: list[RngViolation] = []
        for sid in sorted(self._declared_sites):
            if not self._draws_by_site.get(sid):
                extra_violations.append(
                    RngViolation(
                        code="STREAM_UNUSED",
                        site_id=sid,
                        detail=f"declared draw_site {sid!r} recorded 0 draws",
                    )
                )
        if extra_violations:
            all_v = res.violations + tuple(extra_violations)
            return RngCheckResult(
                strategy=res.strategy,
                passed=False,
                c_rng0_passed=False,
                violations=all_v,
                intercepted_constructions=res.intercepted_constructions,
                discovered_generators=res.discovered_generators,
                uncovered_paths=res.uncovered_paths,
                site_counts=res.site_counts,
            )
        return res

    def write_bundle(
        self,
        bundle_dir: Path | str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SealedStreamBundle:
        """Seal all recorded streams into *bundle_dir* with SHA-256 pin verification."""
        return write_stream_bundle(
            bundle_dir,
            self.site_arrays(),
            site_metadata=self.site_metadata(),
            call_log=self._call_log,
            extra_metadata=metadata,
        )


class NumpyDrawRecorder(_BaseDrawRecorder):
    """NumPy RNG draw recorder wrapping a :class:`numpy.random.Generator`."""

    def __init__(
        self,
        rng: np.random.Generator | None = None,
        *,
        seed: int | None = None,
        draw_sites: Sequence[DrawSite | Mapping[str, Any]] = (),
        tracker: DrawSiteTracker | None = None,
    ) -> None:
        super().__init__(draw_sites=draw_sites, tracker=tracker)
        self.rng = rng if rng is not None else np.random.default_rng(seed)
        self._expected_rng_hash: str | None = self._rng_state_hash()

    def _rng_state_hash(self) -> str | None:
        bg = getattr(self.rng, "bit_generator", None)
        state = getattr(bg, "state", None)
        if state is None:
            return None
        return _sha256_bytes(
            json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )

    def _check_outside_rng_advance(self) -> None:
        if self._tracker is None or self._expected_rng_hash is None:
            return
        cur_hash = self._rng_state_hash()
        if cur_hash is not None and cur_hash != self._expected_rng_hash:
            self._tracker.note_outside_site_advance(
                "numpy.random.Generator state advanced outside recorder.draw()"
            )
            self._expected_rng_hash = cur_hash

    def _refresh_rng_snapshot(self) -> None:
        self._expected_rng_hash = self._rng_state_hash()

    def draw(
        self,
        site_id: str,
        op: str | Callable[..., Any],
        *args: Any,
        distribution: str | None = None,
        **kwargs: Any,
    ) -> np.ndarray:
        """Invoke a generator method or callable, record its draw at *site_id*, and return it."""
        self._check_outside_rng_advance()
        if isinstance(op, str):
            fn = getattr(self.rng, op)
            dist = distribution or op
        else:
            fn = op
            dist = distribution or getattr(op, "__name__", "callable")
        val = fn(*args, **kwargs)
        self._refresh_rng_snapshot()
        return self.record_draw(site_id, val, distribution=dist)

    def uniform(
        self,
        site_id: str,
        low: float = 0.0,
        high: float = 1.0,
        size: int | Sequence[int] | None = None,
        dtype: Any = None,
    ) -> np.ndarray:
        if dtype is None:
            return self.draw(site_id, "uniform", low, high, size=size, distribution="uniform")
        return self.draw(
            site_id,
            lambda: np.asarray(self.rng.uniform(low, high, size=size)).astype(dtype),
            distribution="uniform",
        )

    def normal(
        self,
        site_id: str,
        loc: float = 0.0,
        scale: float = 1.0,
        size: int | Sequence[int] | None = None,
        dtype: Any = None,
    ) -> np.ndarray:
        if dtype is None:
            return self.draw(site_id, "normal", loc, scale, size=size, distribution="normal")
        return self.draw(
            site_id,
            lambda: np.asarray(self.rng.normal(loc, scale, size=size)).astype(dtype),
            distribution="normal",
        )

    def integers(
        self,
        site_id: str,
        low: int,
        high: int | None = None,
        size: int | Sequence[int] | None = None,
        dtype: Any = np.int64,
    ) -> np.ndarray:
        return self.draw(
            site_id,
            "integers",
            low,
            high,
            size=size,
            dtype=dtype,
            distribution="integers",
        )

    def bernoulli(
        self,
        site_id: str,
        p: float | np.ndarray,
        size: int | Sequence[int] | None = None,
        dtype: Any = np.float32,
    ) -> np.ndarray:
        def _bern() -> np.ndarray:
            p_arr = np.asarray(p)
            shp = (
                p_arr.shape
                if size is None
                else (int(size),)
                if isinstance(size, int)
                else tuple(size)
            )
            return (self.rng.random(shp) < p_arr).astype(dtype)

        return self.draw(site_id, _bern, distribution="bernoulli")


_TORCH_GENERATOR_OPS = frozenset(
    {
        "rand",
        "randn",
        "randint",
        "randperm",
        "bernoulli",
        "normal",
        "multinomial",
        "poisson",
        "rand_like",
        "randn_like",
        "randint_like",
    }
)


class TorchDrawRecorder(_BaseDrawRecorder):
    """PyTorch RNG draw recorder importing ``torch`` lazily (never at module top level)."""

    def __init__(
        self,
        generator: Any = None,
        *,
        torch_mod: Any = None,
        draw_sites: Sequence[DrawSite | Mapping[str, Any]] = (),
        tracker: DrawSiteTracker | None = None,
    ) -> None:
        super().__init__(draw_sites=draw_sites, tracker=tracker)
        if torch_mod is None:
            from bathos.parity.torch_adapter import _get_torch

            torch_mod = _get_torch()
        self._torch = torch_mod
        self.generator = generator
        self._expected_gen_hash: str | None = self._gen_state_hash()

    def _gen_state_hash(self) -> str | None:
        if self.generator is None:
            return None
        get_state = getattr(self.generator, "get_state", None)
        if not callable(get_state):
            return None
        try:
            state_np = self._tensor_to_numpy(get_state())
        except Exception:  # noqa: BLE001
            return None
        return _sha256_bytes(state_np.tobytes())

    def _check_outside_rng_advance(self) -> None:
        if self._tracker is None or self._expected_gen_hash is None:
            return
        cur_hash = self._gen_state_hash()
        if cur_hash is not None and cur_hash != self._expected_gen_hash:
            self._tracker.note_outside_site_advance(
                "torch.Generator state advanced outside recorder.draw()"
            )
            self._expected_gen_hash = cur_hash

    def _refresh_rng_snapshot(self) -> None:
        self._expected_gen_hash = self._gen_state_hash()

    @staticmethod
    def _tensor_to_numpy(tensor: Any) -> np.ndarray:
        obj = tensor.detach() if hasattr(tensor, "detach") else tensor
        obj = obj.cpu() if hasattr(obj, "cpu") else obj
        if hasattr(obj, "numpy"):
            return np.asarray(obj.numpy())
        if hasattr(obj, "tolist"):
            return np.asarray(obj.tolist())
        return np.asarray(obj)

    def record_draw(
        self,
        site_id: str,
        value: Any,
        *,
        distribution: str | None = None,
    ) -> Any:
        """Record a torch tensor (or array) at *site_id* and return the original tensor unchanged."""
        np_val = self._tensor_to_numpy(value)
        super().record_draw(site_id, np_val, distribution=distribution)
        return value

    def _supports_generator_kw(self, fn: Any) -> bool | None:
        """Return ``True`` if *fn* accepts ``generator=``, ``False`` if known not to, or ``None`` for unknown builtins."""
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            name = getattr(fn, "__name__", None)
            if isinstance(name, str) and name in _TORCH_GENERATOR_OPS:
                return True
            return None
        return "generator" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )

    def draw(
        self,
        site_id: str,
        op: str | Callable[..., Any],
        *args: Any,
        distribution: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run a torch draw op (injecting ``self.generator`` and failing closed if refused) and record it."""
        self._check_outside_rng_advance()
        if isinstance(op, str):
            fn = getattr(self._torch, op)
            dist = distribution or op
        else:
            fn = op
            dist = distribution or getattr(op, "__name__", "callable")
        call_kwargs = dict(kwargs)
        if self.generator is not None and "generator" not in call_kwargs:
            supports = self._supports_generator_kw(fn)
            if supports is False:
                raise TorchAdapterError(
                    f"Stochastic op {dist!r} does not accept generator=; refusing to pull global RNG"
                )
            call_kwargs["generator"] = self.generator
            try:
                tensor = fn(*args, **call_kwargs)
            except TypeError as exc:
                raise TorchAdapterError(
                    f"Stochastic op {dist!r} refused generator= argument ({exc}); refusing to fall back to global RNG"
                ) from exc
        else:
            tensor = fn(*args, **call_kwargs)
        self._refresh_rng_snapshot()
        return self.record_draw(site_id, tensor, distribution=dist)

    def rand(self, site_id: str, *size: Any, **kwargs: Any) -> Any:
        return self.draw(site_id, "rand", *size, distribution="uniform", **kwargs)

    def randn(self, site_id: str, *size: Any, **kwargs: Any) -> Any:
        return self.draw(site_id, "randn", *size, distribution="normal", **kwargs)

    def randint(
        self, site_id: str, low: int, high: int, size: tuple[int, ...], **kwargs: Any
    ) -> Any:
        return self.draw(site_id, "randint", low, high, size, distribution="integers", **kwargs)

    def bernoulli(self, site_id: str, probs: Any, **kwargs: Any) -> Any:
        return self.draw(site_id, "bernoulli", probs, distribution="bernoulli", **kwargs)


# ── Bathos-Native Stream-Injector Protocol & Cursor Tracking ──────────────────


@runtime_checkable
class StreamInjectorProtocol(Protocol):
    """Bathos-native RNG stream-injector protocol with per-site cursor accounting (§3.8)."""

    def next_draw(
        self,
        site_id: str,
        *,
        shape: tuple[int, ...] | None = None,
        dtype: str | None = None,
    ) -> np.ndarray:
        """Return the next draw for *site_id*, raising ``StreamExhaustedError`` past the end."""
        ...

    def cursor(self, site_id: str) -> int:
        """Return the current 0-based draw cursor for *site_id*."""
        ...

    def length(self, site_id: str) -> int:
        """Return the total number of recorded draws available for *site_id*."""
        ...

    def finalize(self) -> dict[str, dict[str, int | bool]]:
        """Assert ``cursor == length`` for every site, raising ``StreamUnusedError`` otherwise."""
        ...


def verify_stream_cursors(
    cursors: Mapping[str, int],
    lengths: Mapping[str, int],
) -> dict[str, dict[str, int | bool]]:
    """Host-side ``cursor == length`` check shared across NumPy, Torch, and JAX adapters (§3.8).

    Raises :class:`StreamExhaustedError` if any ``cursor > length`` and
    :class:`StreamUnusedError` if any ``cursor < length``.
    """
    if set(cursors) != set(lengths):
        missing = sorted(set(lengths) - set(cursors))
        extra = sorted(set(cursors) - set(lengths))
        raise StreamBundleError(
            f"Stream cursor keys mismatch: missing={missing}, extra={extra}",
            missing_stems=tuple(missing),
        )

    exhausted: list[tuple[str, int, int]] = []
    unused: dict[str, dict[str, int]] = {}
    report: dict[str, dict[str, int | bool]] = {}

    for sid in sorted(lengths):
        cur = int(cursors[sid])
        total = int(lengths[sid])
        if cur > total:
            exhausted.append((sid, cur, total))
        elif cur < total:
            unused[sid] = {"cursor": cur, "length": total}
        else:
            report[sid] = {"cursor": cur, "length": total, "consumed": True}

    if exhausted:
        sid, cur, total = exhausted[0]
        raise StreamExhaustedError(
            f"STREAM_EXHAUSTED: draw site {sid!r} consumed {cur} draw(s) > stream length {total}",
            site_id=sid,
            cursor=cur,
            length=total,
        )
    if unused:
        summary = ", ".join(
            f"{sid} ({info['cursor']}/{info['length']})" for sid, info in unused.items()
        )
        first_sid, first_info = next(iter(unused.items()))
        raise StreamUnusedError(
            f"STREAM_UNUSED: unconsumed or partially consumed draw site(s): {summary}",
            site_id=first_sid,
            cursor=first_info["cursor"],
            length=first_info["length"],
            unused_sites=unused,
        )
    return report


class StreamInjector:
    """Concrete Python-cursor implementation of :class:`StreamInjectorProtocol`."""

    def __init__(
        self,
        streams: Mapping[str, Any],
        *,
        scheme_mapping: Sequence[SchemeMapping | Mapping[str, Any]] = (),
        transform_params: Mapping[str, Mapping[str, Any]] | None = None,
        allow_shared_reference_sites: Sequence[str] = (),
        tracker: DrawSiteTracker | None = None,
    ) -> None:
        if not isinstance(streams, Mapping) or not streams:
            raise StreamBundleError("StreamInjector requires a non-empty streams mapping")

        raw_streams: dict[str, np.ndarray] = {}
        for sid, arr in streams.items():
            norm_arr = _to_le_contiguous_array(arr)
            if norm_arr.ndim < 1 or norm_arr.shape[0] < 1:
                raise StreamBundleError(
                    f"Injected stream {sid!r} must have shape (n_draws, *draw_shape) with n_draws >= 1, got {norm_arr.shape}"
                )
            raw_streams[str(sid)] = norm_arr

        self._raw_lengths: dict[str, int] = {
            sid: int(arr.shape[0]) for sid, arr in raw_streams.items()
        }
        self._tracker: DrawSiteTracker | None = tracker
        self._streams: dict[str, np.ndarray] = {}
        self._transforms: dict[str, str] = {}
        self._site_to_ref_site: dict[str, str] = {}
        self._shared_ref_sites: set[str] = {str(s) for s in allow_shared_reference_sites}
        self._ref_consumed_indices: dict[str, set[int]] = {}
        self._transform_params: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (transform_params or {}).items()
        }

        mapped_ref_sites: set[str] = set()
        if scheme_mapping:
            for item in scheme_mapping:
                if isinstance(item, SchemeMapping):
                    ref_site, our_site, tf = item.reference_site, item.our_site, item.transform
                    item_shared = bool(getattr(item, "shared", False))
                else:
                    ref_site = str(item["reference_site"])
                    our_site = str(item["our_site"])
                    tf = str(item["transform"])
                    item_shared = bool(item.get("shared", False))
                if ref_site not in raw_streams:
                    raise StreamBundleError(
                        f"scheme_mapping references missing stream site {ref_site!r}",
                        missing_stems=(ref_site,),
                    )
                _ = get_transform(tf)
                if our_site in self._streams:
                    raise StreamBundleError(f"Duplicate our_site {our_site!r} in scheme_mapping")
                if item_shared:
                    self._shared_ref_sites.add(ref_site)
                if ref_site in mapped_ref_sites and ref_site not in self._shared_ref_sites:
                    raise StreamBundleError(
                        f"Duplicate reference_site {ref_site!r} in scheme_mapping "
                        "(declare shared=True or allow_shared_reference_sites if intentional)"
                    )
                mapped_ref_sites.add(ref_site)
                self._streams[our_site] = raw_streams[ref_site]
                self._transforms[our_site] = tf
                self._site_to_ref_site[our_site] = ref_site
            self._unmapped_raw_sites: list[str] = sorted(set(raw_streams) - mapped_ref_sites)
        else:
            for sid, arr in raw_streams.items():
                self._streams[sid] = arr
                self._transforms[sid] = "identity"
                self._site_to_ref_site[sid] = sid
            self._unmapped_raw_sites = []

        self._cursors: dict[str, int] = {sid: 0 for sid in self._streams}
        self._lengths: dict[str, int] = {
            sid: int(arr.shape[0]) for sid, arr in self._streams.items()
        }

    @classmethod
    def from_bundle(
        cls,
        bundle: SealedStreamBundle | Path | str,
        *,
        expected_bundle_sha256: str | None = None,
        scheme_mapping: Sequence[SchemeMapping | Mapping[str, Any]] = (),
        transform_params: Mapping[str, Mapping[str, Any]] | None = None,
        allow_shared_reference_sites: Sequence[str] = (),
        tracker: DrawSiteTracker | None = None,
    ) -> StreamInjector:
        """Construct a :class:`StreamInjector` from a verified :class:`SealedStreamBundle` or path."""
        loaded = (
            bundle
            if isinstance(bundle, SealedStreamBundle)
            else load_stream_bundle(bundle, expected_bundle_sha256=expected_bundle_sha256)
        )
        return cls(
            loaded.streams,
            scheme_mapping=scheme_mapping,
            transform_params=transform_params,
            allow_shared_reference_sites=allow_shared_reference_sites,
            tracker=tracker,
        )

    def cursor(self, site_id: str) -> int:
        if site_id not in self._cursors:
            raise StreamBundleError(
                f"Unknown injected draw site {site_id!r}", missing_stems=(site_id,)
            )
        return self._cursors[site_id]

    def length(self, site_id: str) -> int:
        if site_id not in self._lengths:
            raise StreamBundleError(
                f"Unknown injected draw site {site_id!r}", missing_stems=(site_id,)
            )
        return self._lengths[site_id]

    def remaining(self, site_id: str) -> int:
        return self.length(site_id) - self.cursor(site_id)

    def next_draw(
        self,
        site_id: str,
        *,
        shape: tuple[int, ...] | None = None,
        dtype: str | None = None,
        **transform_kwargs: Any,
    ) -> np.ndarray:
        """Consume and return the next transformed draw for *site_id*.

        Never clamps silently: reading at ``cursor >= length`` raises :class:`StreamExhaustedError`.
        """
        if site_id not in self._streams:
            raise StreamBundleError(
                f"Unknown injected draw site {site_id!r}", missing_stems=(site_id,)
            )
        idx = self._cursors[site_id]
        total = self._lengths[site_id]
        if idx >= total:
            raise StreamExhaustedError(
                f"STREAM_EXHAUSTED: draw site {site_id!r} read past end of stream (index={idx}, length={total})",
                site_id=site_id,
                cursor=idx + 1,
                length=total,
            )

        raw_slice = self._streams[site_id][idx]
        tf_name = self._transforms[site_id]
        merged_params = dict(self._transform_params.get(site_id, {}))
        merged_params.update(transform_kwargs)

        transformed = (
            apply_transform(tf_name, raw_slice, **merged_params)
            if (tf_name != "identity" or merged_params)
            else np.array(raw_slice, copy=True)
        )

        if shape is not None and tuple(transformed.shape) != tuple(shape):
            raise RngCheckError(
                f"Injected draw at {site_id!r} has shape {transformed.shape}, expected {tuple(shape)}"
            )
        if dtype is not None and _normalize_dtype_name(transformed.dtype) != _normalize_dtype_name(
            dtype
        ):
            raise RngCheckError(
                f"Injected draw at {site_id!r} has dtype {transformed.dtype!r}, expected {dtype!r}"
            )

        if self._tracker is not None:
            ref_site = self._site_to_ref_site[site_id]
            tracker_sites = getattr(self._tracker, "_sites", {})
            site_decl = tracker_sites.get(ref_site)
            cons_dtype = (
                site_decl.dtype
                if site_decl is not None
                and _normalize_dtype_name(site_decl.dtype) == _normalize_dtype_name(raw_slice.dtype)
                else raw_slice.dtype.name
            )
            if ref_site in self._shared_ref_sites:
                seen_idxs = self._ref_consumed_indices.setdefault(ref_site, set())
                if idx not in seen_idxs:
                    self._tracker.consume_draw(ref_site, shape=raw_slice.shape, dtype=cons_dtype)
                    seen_idxs.add(idx)
            else:
                self._tracker.consume_draw(ref_site, shape=raw_slice.shape, dtype=cons_dtype)

        self._cursors[site_id] = idx + 1
        return np.array(transformed, copy=True)

    def finalize(self) -> dict[str, dict[str, int | bool]]:
        """Verify every injected draw site AND every raw bundle stream has ``cursor == length`` (no ``STREAM_UNUSED``)."""
        report = verify_stream_cursors(self._cursors, self._lengths)
        if self._unmapped_raw_sites:
            unused = {
                sid: {"cursor": 0, "length": self._raw_lengths[sid]}
                for sid in self._unmapped_raw_sites
            }
            summary = ", ".join(
                f"{sid} (0/{self._raw_lengths[sid]})" for sid in self._unmapped_raw_sites
            )
            first_sid = self._unmapped_raw_sites[0]
            raise StreamUnusedError(
                f"STREAM_UNUSED: unmapped raw stream site(s) in bundle: {summary}",
                site_id=first_sid,
                cursor=0,
                length=self._raw_lengths[first_sid],
                unused_sites=unused,
            )
        return report

    def __enter__(self) -> StreamInjector:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type is None:
            self.finalize()
