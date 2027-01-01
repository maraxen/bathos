"""Sealed oracle dump verification, ingest, digest manifest, loading, and floor checks (WP49b)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    RAW_VOID_BF16_DTYPE,
    STRING_DTYPE,
    RawArray,
    StringArray,
    canonical_array_digest,
    decode_npz,
    decode_string_from_members,
)
from bathos.parity.sealed_dump_writer import (
    SEALED_DUMP_SCHEMA,
    SINGLE_CASE_BUNDLE_FILENAME,
    SealedDumpError,
    _sealed_dump_manifest_path,
    _validate_sha256_hex,
    compute_producer_digest,
    verify_exact_ieee754_widening,
)
from bathos.parity.store import ParityStore, atomic_write_json, validate_safe_store_segment

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SHA_MANIFEST_LINE_RE = re.compile(r"^([0-9a-f]{64})  (\S+)\Z")
_WIDENING_EPS_LOW: dict[tuple[str, str], float] = {
    ("<f4", "<f8"): 2.0**-23,
    ("<f2", "<f8"): 2.0**-10,
    ("<f2", "<f4"): 2.0**-10,
}
_ARM_PREFIXES: tuple[tuple[str, str], ...] = (
    ("float64_", "float64"),
    ("fp64_", "float64"),
    ("f64_", "float64"),
    ("float32_", "float32"),
    ("fp32_", "float32"),
    ("f32_", "float32"),
    ("float16_", "float16"),
    ("fp16_", "float16"),
    ("f16_", "float16"),
)
_ARM_RANK = {"float16": 0, "float32": 1, "float64": 2}


@dataclass(frozen=True)
class SealedDumpRecord:
    """Verified sealed-dump descriptor and per-member canonical array digest manifest."""

    stem: str
    path: Path | None
    dump_sha256: str
    member_digests: dict[str, str]
    member_shapes: dict[str, tuple[int, ...]]
    member_dtypes: dict[str, str]

    def to_manifest_dict(self) -> dict[str, Any]:
        return {
            "stem": self.stem,
            "dump_sha256": self.dump_sha256,
            "members": {
                k: {
                    "canonical_digest": self.member_digests[k],
                    "dtype": self.member_dtypes[k],
                    "shape": list(self.member_shapes[k]),
                }
                for k in sorted(self.member_digests)
            },
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _raw_to_ndarray(raw: RawArray) -> np.ndarray:
    if raw.dtype == BF16_DTYPE:
        u16 = np.frombuffer(raw.data, dtype=np.uint16).reshape(raw.shape)
        return (np.asarray(u16, dtype=np.uint32) << 16).view(np.dtype(np.float32)).copy()
    if raw.dtype == RAW_VOID_BF16_DTYPE:
        raise SealedDumpError(
            f"Unannotated raw {RAW_VOID_BF16_DTYPE!r} array refused without '{BF16_DTYPE}' manifest"
        )
    return np.frombuffer(raw.data, dtype=np.dtype(raw.dtype)).reshape(raw.shape).copy()


def _assert_no_duplicate_zip_members(npz_bytes: bytes) -> None:
    seen_names: set[str] = set()
    seen_keys: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(npz_bytes), mode="r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name in seen_names:
                raise SealedDumpError(f"Duplicate ZIP member name in .npz archive: {name!r}")
            seen_names.add(name)
            key = name[:-4] if name.endswith(".npy") else name
            if key in seen_keys:
                raise SealedDumpError(f"Duplicate array member key in .npz archive: {key!r}")
            seen_keys.add(key)


def _validate_segment_no_ws(value: Any, field_name: str) -> str:
    try:
        seg = validate_safe_store_segment(value, field_name)
    except ValueError as exc:
        raise SealedDumpError(str(exc)) from exc
    if any(ch.isspace() for ch in seg):
        raise SealedDumpError(f"Invalid {field_name}: whitespace not allowed ({value!r})")
    return seg


def _verify_case_bundle_bytes(
    *,
    case_key: str,
    case_entry: Mapping[str, Any],
    bundle_bytes: bytes,
    case_mode: str,
) -> tuple[dict[str, RawArray | StringArray], dict[str, dict[str, Any]]]:
    expected_bundle_sha = _validate_sha256_hex(
        case_entry.get("bundle_sha256"), label=f"cases.{case_key}.bundle_sha256"
    )
    actual_bundle_sha = _sha256_bytes(bundle_bytes)
    if actual_bundle_sha != expected_bundle_sha:
        raise SealedDumpError(
            f"Bundle sha256 mismatch for case {case_key!r}: "
            f"computed {actual_bundle_sha} != manifest {expected_bundle_sha}"
        )
    try:
        decoded = decode_npz(bundle_bytes)
    except (zipfile.BadZipFile, ValueError, EOFError, OSError) as exc:
        raise SealedDumpError(f"Corrupt sealed dump bundle for case {case_key!r}: {exc}") from exc

    members_meta = case_entry.get("members")
    if not isinstance(members_meta, Mapping) or not members_meta:
        raise SealedDumpError(f"cases.{case_key}.members must be a non-empty mapping")

    norm_members = {_validate_segment_no_ws(k, "array_key"): v for k, v in members_meta.items()}
    expected_npz_keys: set[str] = set()
    str_keys: set[str] = set()
    logical_decoded: dict[str, RawArray | StringArray] = {}
    flat_entries: dict[str, dict[str, Any]] = {}

    for arr_key in sorted(norm_members):
        meta = norm_members[arr_key]
        if not isinstance(meta, Mapping):
            raise SealedDumpError(f"cases.{case_key}.members.{arr_key} must be a mapping")
        logical_key = arr_key if case_mode == "single" else f"{case_key}/{arr_key}"
        if meta.get("dtype") == STRING_DTYPE:
            if arr_key.endswith(".offsets") or arr_key.endswith(".utf8"):
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key}: str.utf8 key must not end with '.offsets' or '.utf8'"
                )
            expected_mnames = [f"{arr_key}.offsets.npy", f"{arr_key}.utf8.npy"]
            mnames = meta.get("member_names")
            if (
                not isinstance(mnames, Sequence)
                or isinstance(mnames, (str, bytes))
                or list(mnames) != expected_mnames
            ):
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} member_names mismatch: "
                    f"expected {expected_mnames!r}, got {mnames!r}"
                )
            shape_val = meta.get("shape")
            if (
                not isinstance(shape_val, Sequence)
                or isinstance(shape_val, (str, bytes))
                or any(isinstance(d, bool) or not isinstance(d, int) or d < 0 for d in shape_val)
            ):
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} invalid str.utf8 shape: {shape_val!r}"
                )
            shape_seq = [int(d) for d in shape_val]
            off_k = f"{arr_key}.offsets"
            utf_k = f"{arr_key}.utf8"
            expected_npz_keys.add(off_k)
            expected_npz_keys.add(utf_k)
            str_keys.add(arr_key)
            if off_k not in decoded or utf_k not in decoded:
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} missing .offsets/.utf8 member in bundle"
                )
            try:
                str_arr = decode_string_from_members(decoded, arr_key, shape=shape_seq)
            except (ValueError, KeyError) as exc:
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} str.utf8 decode failed: {exc}"
                ) from exc
            actual_digest = str_arr.canonical_digest()
            if actual_digest != meta.get("canonical_digest"):
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} canonical_digest mismatch: "
                    f"computed {actual_digest} != manifest {meta.get('canonical_digest')}"
                )
            logical_decoded[arr_key] = str_arr
            flat_entries[logical_key] = {
                "canonical_digest": actual_digest,
                "dtype": STRING_DTYPE,
                "shape": list(str_arr.shape),
                "bundle_sha256": actual_bundle_sha,
                "case": None if case_mode == "single" else case_key,
                "member_names": expected_mnames,
            }
            continue

        expected_npz_keys.add(arr_key)
        if arr_key not in decoded:
            raise SealedDumpError(f"Member {case_key}/{arr_key} missing from bundle")
        raw = decoded[arr_key]
        meta_dtype = meta.get("dtype")
        if meta_dtype == BF16_DTYPE:
            if raw.dtype != RAW_VOID_BF16_DTYPE:
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} dtype mismatch: {raw.dtype!r} != {RAW_VOID_BF16_DTYPE!r} for {BF16_DTYPE!r}"
                )
            raw_logical = RawArray(dtype=BF16_DTYPE, shape=raw.shape, data=raw.data)
            actual_digest = canonical_array_digest(BF16_DTYPE, raw.shape, raw.data)
        elif raw.dtype == RAW_VOID_BF16_DTYPE:
            raise SealedDumpError(
                f"Member {case_key}/{arr_key} dtype mismatch: {raw.dtype!r} != {meta_dtype!r} "
                f"(raw {RAW_VOID_BF16_DTYPE!r} only permitted for {BF16_DTYPE!r})"
            )
        else:
            raw_logical = raw
            actual_digest = canonical_array_digest(raw.dtype, raw.shape, raw.data)
            if raw.dtype != meta_dtype:
                raise SealedDumpError(
                    f"Member {case_key}/{arr_key} dtype mismatch: {raw.dtype!r} != {meta_dtype!r}"
                )
        if actual_digest != meta.get("canonical_digest"):
            raise SealedDumpError(
                f"Member {case_key}/{arr_key} canonical_digest mismatch: "
                f"computed {actual_digest} != manifest {meta.get('canonical_digest')}"
            )
        if list(raw_logical.shape) != list(meta.get("shape", [])):
            raise SealedDumpError(
                f"Member {case_key}/{arr_key} shape mismatch: {list(raw_logical.shape)} != {meta.get('shape')!r}"
            )
        logical_decoded[arr_key] = raw_logical
        flat_entries[logical_key] = {
            "canonical_digest": actual_digest,
            "dtype": raw_logical.dtype,
            "shape": list(raw_logical.shape),
            "bundle_sha256": actual_bundle_sha,
            "case": None if case_mode == "single" else case_key,
            "member_name": f"{arr_key}.npy",
        }

    for sk in sorted(str_keys):
        for suffix in (".offsets", ".utf8"):
            coll = f"{sk}{suffix}"
            if coll in norm_members:
                raise SealedDumpError(
                    f"Case {case_key!r}: array key {coll!r} collides with str.utf8 2-member key {sk!r}"
                )

    if set(decoded.keys()) != expected_npz_keys:
        missing = sorted(expected_npz_keys - set(decoded.keys()))
        extra = sorted(set(decoded.keys()) - expected_npz_keys)
        raise SealedDumpError(
            f"Case {case_key!r} bundle member mismatch: missing={missing}, extra={extra}"
        )
    return logical_decoded, flat_entries


def _verify_v1_manifest_structure(
    manifest: Any, *, label: str = "sealed_dump.v1"
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    if not isinstance(manifest, dict):
        raise SealedDumpError(f"{label} manifest must be a JSON object")
    if manifest.get("schema_version") != SEALED_DUMP_SCHEMA:
        raise SealedDumpError(
            f"{label} schema_version must be {SEALED_DUMP_SCHEMA!r}, got {manifest.get('schema_version')!r}"
        )
    case_mode = manifest.get("case_mode")
    if case_mode not in ("single", "multi"):
        raise SealedDumpError(f"{label} invalid case_mode: {case_mode!r}")
    cases = manifest.get("cases")
    if not isinstance(cases, dict) or not cases:
        raise SealedDumpError(f"{label} cases must be a non-empty mapping")

    for raw_case, case_entry in cases.items():
        case_key = _validate_segment_no_ws(raw_case, "case_name")
        if not isinstance(case_entry, Mapping):
            raise SealedDumpError(f"{label} cases.{case_key} must be a mapping")
        bname = _validate_segment_no_ws(case_entry.get("bundle_filename"), "bundle_filename")
        expected_bname = SINGLE_CASE_BUNDLE_FILENAME if case_mode == "single" else f"{case_key}.npz"
        if bname != expected_bname:
            raise SealedDumpError(
                f"{label} cases.{case_key}.bundle_filename must be {expected_bname!r}, got {bname!r}"
            )

    producer = manifest.get("producer")
    if isinstance(producer, Mapping) and "producer_digest" in producer:
        iq = manifest.get("input_quantization")
        iq_mode = str(iq.get("mode", "")) if isinstance(iq, Mapping) else ""
        arm_rts = manifest.get("arm_runtimes")
        expected_pd = compute_producer_digest(
            upstream_repo=str(producer.get("upstream_repo", "")),
            upstream_commit=str(producer.get("upstream_commit", "")),
            producer_script_sha256=str(producer.get("producer_script_sha256", "")),
            weights_sha256=producer.get("weights_sha256"),
            cases=cases,
            input_quantization_mode=iq_mode,
            runtime=producer.get("runtime"),
            arm_runtimes=arm_rts if isinstance(arm_rts, Mapping) else {},
        )
        recorded_pd = _validate_sha256_hex(producer.get("producer_digest"), label="producer_digest")
        if recorded_pd != expected_pd:
            raise SealedDumpError(
                f"{label} producer_digest mismatch: computed {expected_pd} != recorded {recorded_pd}"
            )
    return manifest, case_mode, cases


def _verify_and_decode_v1_from_store(
    store: ParityStore, blob: bytes, norm_sha: str
) -> tuple[dict[str, Any], dict[str, RawArray | StringArray], dict[str, dict[str, Any]]]:
    try:
        parsed = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SealedDumpError(f"Malformed sealed_dump.v1 manifest {norm_sha}: {exc}") from exc
    manifest, case_mode, cases = _verify_v1_manifest_structure(parsed, label=norm_sha[:12])

    logical_arrays: dict[str, RawArray | StringArray] = {}
    flat_members: dict[str, dict[str, Any]] = {}
    for case_key in sorted(cases):
        case_entry = cases[case_key]
        bundle_sha = _validate_sha256_hex(
            case_entry.get("bundle_sha256"), label=f"cases.{case_key}.bundle_sha256"
        )
        try:
            bundle_bytes = store.get_bytes(bundle_sha)
        except Exception as exc:
            raise SealedDumpError(
                f"Failed to load bundle {bundle_sha} for case {case_key!r}: {exc}"
            ) from exc
        decoded, flat_entries = _verify_case_bundle_bytes(
            case_key=case_key,
            case_entry=case_entry,
            bundle_bytes=bundle_bytes,
            case_mode=case_mode,
        )
        for arr_key, raw in decoded.items():
            logical_key = arr_key if case_mode == "single" else f"{case_key}/{arr_key}"
            if logical_key in logical_arrays:
                raise SealedDumpError(
                    f"Duplicate logical member key in sealed_dump.v1: {logical_key!r}"
                )
            logical_arrays[logical_key] = raw
        flat_members.update(flat_entries)

    return manifest, logical_arrays, flat_members


def _verify_and_decode_v1_from_dir(
    dump_dir: Path, expected_sha256: str
) -> tuple[
    bytes,
    dict[str, Any],
    dict[str, bytes],
    dict[str, RawArray | StringArray],
    dict[str, dict[str, Any]],
]:
    if not dump_dir.is_dir():
        raise SealedDumpError(f"Sealed dump directory not found: {dump_dir}")
    manifest_file = dump_dir / "sealed_dump.manifest.json"
    if not manifest_file.is_file():
        raise SealedDumpError(f"sealed_dump.manifest.json not found in {dump_dir}")
    manifest_bytes = manifest_file.read_bytes()
    actual_sha = _sha256_bytes(manifest_bytes)
    if actual_sha != expected_sha256:
        raise SealedDumpError(
            f"Sealed dump manifest sha256 mismatch ({manifest_file}): "
            f"computed {actual_sha} != pinned {expected_sha256}"
        )
    try:
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SealedDumpError(f"Malformed sealed_dump.manifest.json in {dump_dir}: {exc}") from exc

    manifest, case_mode, cases = _verify_v1_manifest_structure(parsed, label=str(dump_dir))

    manifest_sha_map: dict[str, str] | None = None
    manifest_sha_path = dump_dir / "MANIFEST.sha256"
    if manifest_sha_path.is_file():
        manifest_sha_map = {}
        for lineno, raw_line in enumerate(
            manifest_sha_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw_line.strip()
            if not line:
                continue
            m = _SHA_MANIFEST_LINE_RE.match(raw_line)
            if m is None:
                raise SealedDumpError(
                    f"Malformed line {lineno} in {manifest_sha_path}: {raw_line!r}"
                )
            digest, fname = m.group(1), m.group(2)
            if fname in manifest_sha_map:
                raise SealedDumpError(f"Duplicate filename {fname!r} in {manifest_sha_path}")
            manifest_sha_map[fname] = digest
        if manifest_sha_map.get("sealed_dump.manifest.json") != actual_sha:
            raise SealedDumpError(
                f"MANIFEST.sha256 entry for 'sealed_dump.manifest.json' missing or mismatched in {dump_dir}"
            )

    bundle_bytes_by_sha: dict[str, bytes] = {}
    logical_arrays: dict[str, RawArray | StringArray] = {}
    flat_members: dict[str, dict[str, Any]] = {}
    for case_key in sorted(cases):
        case_entry = cases[case_key]
        bundle_filename = str(case_entry["bundle_filename"])
        expected_bundle_sha = _validate_sha256_hex(
            case_entry.get("bundle_sha256"), label=f"cases.{case_key}.bundle_sha256"
        )
        if (
            manifest_sha_map is not None
            and manifest_sha_map.get(bundle_filename) != expected_bundle_sha
        ):
            raise SealedDumpError(
                f"MANIFEST.sha256 entry for {bundle_filename!r} missing or mismatched in {dump_dir}"
            )
        bundle_path = (dump_dir / bundle_filename).resolve()
        if dump_dir.resolve() not in bundle_path.parents or not bundle_path.is_file():
            raise SealedDumpError(
                f"Missing or unsafe bundle file {bundle_filename!r} in {dump_dir}"
            )
        bundle_bytes = bundle_path.read_bytes()
        decoded, flat_entries = _verify_case_bundle_bytes(
            case_key=case_key,
            case_entry=case_entry,
            bundle_bytes=bundle_bytes,
            case_mode=case_mode,
        )
        bundle_bytes_by_sha[expected_bundle_sha] = bundle_bytes
        for arr_key, raw in decoded.items():
            logical_key = arr_key if case_mode == "single" else f"{case_key}/{arr_key}"
            if logical_key in logical_arrays:
                raise SealedDumpError(
                    f"Duplicate logical member key in sealed_dump.v1: {logical_key!r}"
                )
            logical_arrays[logical_key] = raw
        flat_members.update(flat_entries)

    return manifest_bytes, manifest, bundle_bytes_by_sha, logical_arrays, flat_members


def build_dump_digest_manifest(
    npz_bytes: bytes, *, expected_sha256: str, stem: str = "", path: Path | None = None
) -> SealedDumpRecord:
    """Verify *npz_bytes* matches *expected_sha256* and build its canonical array digest manifest."""
    norm_expected = _validate_sha256_hex(expected_sha256, label="expected_sha256")
    actual = _sha256_bytes(npz_bytes)
    if actual != norm_expected:
        raise SealedDumpError(
            f"Sealed dump sha256 mismatch{f' ({path})' if path else ''}: "
            f"computed {actual} != pinned {norm_expected}"
        )
    try:
        decoded = decode_npz(npz_bytes)
    except Exception as exc:
        raise SealedDumpError(
            f"Corrupt sealed dump archive ({expected_sha256[:12]}): {exc}"
        ) from exc

    member_digests: dict[str, str] = {}
    member_shapes: dict[str, tuple[int, ...]] = {}
    member_dtypes: dict[str, str] = {}
    for key in sorted(decoded):
        raw = decoded[key]
        if raw.dtype == RAW_VOID_BF16_DTYPE:
            raise SealedDumpError(
                f"Legacy sealed dump {expected_sha256[:12]} member {key!r} has raw {RAW_VOID_BF16_DTYPE!r} without bfloat16 manifest"
            )
        member_digests[key] = canonical_array_digest(raw.dtype, raw.shape, raw.data)
        member_shapes[key] = raw.shape
        member_dtypes[key] = raw.dtype
    return SealedDumpRecord(
        stem=stem,
        path=path,
        dump_sha256=actual,
        member_digests=member_digests,
        member_shapes=member_shapes,
        member_dtypes=member_dtypes,
    )


def _record_from_flat_members(
    *,
    stem: str,
    path: Path | None,
    dump_sha256: str,
    flat_members: Mapping[str, Mapping[str, Any]],
) -> SealedDumpRecord:
    return SealedDumpRecord(
        stem=stem,
        path=path,
        dump_sha256=dump_sha256,
        member_digests={k: str(v["canonical_digest"]) for k, v in sorted(flat_members.items())},
        member_shapes={
            k: tuple(int(d) for d in v["shape"]) for k, v in sorted(flat_members.items())
        },
        member_dtypes={k: str(v["dtype"]) for k, v in sorted(flat_members.items())},
    )


def verify_pinned_dump(
    dump_path: Path | str,
    pinned_manifest_path: Path | str,
    stem: str,
) -> SealedDumpRecord:
    """Verify *dump_path* against *pinned_manifest_path* for *stem* and compute member digests.

    Supports both Ring 0 raw ``.npz`` files and ``sealed_dump.v1`` directories / manifests.
    Fails loudly if the pinned manifest is absent, *stem* is absent from the manifest,
    the dump file does not exist, or its SHA-256 differs from the pinned value.
    """
    manifest_p = Path(pinned_manifest_path)
    if not manifest_p.is_file():
        raise SealedDumpError(f"Pinned dumps manifest not found: {manifest_p}")
    try:
        pinned = json.loads(manifest_p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SealedDumpError(f"Malformed pinned dumps manifest {manifest_p}: {exc}") from exc
    if not isinstance(pinned, dict):
        raise SealedDumpError(f"Pinned dumps manifest {manifest_p} must be a JSON object")

    expected_sha = pinned.get(stem) or pinned.get(f"{stem}.npz") or pinned.get(f"{stem}.json")
    if not isinstance(expected_sha, str) or not expected_sha.strip():
        raise SealedDumpError(
            f"Sealed dump stem {stem!r} is missing from pinned manifest {manifest_p}"
        )
    norm_expected = _validate_sha256_hex(expected_sha, label="expected_sha256")

    dump_p = Path(dump_path)
    if dump_p.is_dir():
        _mbytes, _manifest, _bundles, _arrays, flat_members = _verify_and_decode_v1_from_dir(
            dump_p, norm_expected
        )
        return _record_from_flat_members(
            stem=stem,
            path=dump_p / "sealed_dump.manifest.json",
            dump_sha256=norm_expected,
            flat_members=flat_members,
        )
    if not dump_p.is_file():
        raise SealedDumpError(f"Sealed dump file not found: {dump_p}")
    raw_bytes = dump_p.read_bytes()
    if raw_bytes.startswith(b"{"):
        _mbytes, _manifest, _bundles, _arrays, flat_members = _verify_and_decode_v1_from_dir(
            dump_p.parent, norm_expected
        )
        return _record_from_flat_members(
            stem=stem,
            path=dump_p,
            dump_sha256=norm_expected,
            flat_members=flat_members,
        )
    return build_dump_digest_manifest(
        raw_bytes,
        expected_sha256=norm_expected,
        stem=stem,
        path=dump_p,
    )


def ingest_sealed_dump_dir(
    dump_dir: Path | str,
    *,
    expected_sha256: str,
    store: ParityStore | Path | str,
) -> dict[str, Any]:
    """Verify and ingest a ``sealed_dump.v1`` export directory into *store*."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    norm_expected = _validate_sha256_hex(expected_sha256, label="expected_sha256")
    dir_p = Path(dump_dir)
    manifest_bytes, manifest, bundle_bytes_by_sha, _arrays, _flat = _verify_and_decode_v1_from_dir(
        dir_p, norm_expected
    )
    for expected_bsha, bbytes in bundle_bytes_by_sha.items():
        stored_bsha = parity_store.put_bytes(bbytes)
        if stored_bsha != expected_bsha:
            raise SealedDumpError(
                f"Bundle digest mismatch during ingest: {stored_bsha} != {expected_bsha}"
            )
    stored_msha = parity_store.put_bytes(manifest_bytes)
    if stored_msha != norm_expected:
        raise SealedDumpError(
            f"Manifest digest mismatch during ingest: {stored_msha} != {norm_expected}"
        )
    manifest_path = _sealed_dump_manifest_path(parity_store, norm_expected)
    atomic_write_json(manifest_path, {"dump_sha256": norm_expected, "manifest": manifest})
    return load_sealed_dump_manifest(parity_store, norm_expected)


def ingest_sealed_dump(
    dump_path: Path | str,
    *,
    expected_sha256: str,
    store: ParityStore | Path | str,
    stem: str = "",
) -> SealedDumpRecord:
    """Verify *dump_path* against *expected_sha256*, store its bytes and member digest manifest."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    norm_expected = _validate_sha256_hex(expected_sha256, label="expected_sha256")
    dump_p = Path(dump_path)
    if dump_p.is_dir():
        loaded = ingest_sealed_dump_dir(dump_p, expected_sha256=norm_expected, store=parity_store)
        return _record_from_flat_members(
            stem=stem or dump_p.name,
            path=dump_p / "sealed_dump.manifest.json",
            dump_sha256=norm_expected,
            flat_members=loaded["members"],
        )
    if not dump_p.is_file():
        raise SealedDumpError(f"Sealed dump file not found: {dump_p}")
    raw_bytes = dump_p.read_bytes()
    if dump_p.name == "sealed_dump.manifest.json" or raw_bytes.startswith(b"{"):
        loaded = ingest_sealed_dump_dir(
            dump_p.parent, expected_sha256=norm_expected, store=parity_store
        )
        return _record_from_flat_members(
            stem=stem or dump_p.parent.name,
            path=dump_p,
            dump_sha256=norm_expected,
            flat_members=loaded["members"],
        )
    rec = build_dump_digest_manifest(
        raw_bytes, expected_sha256=norm_expected, stem=stem or dump_p.stem, path=dump_p
    )
    parity_store.put_bytes(raw_bytes)
    manifest_path = _sealed_dump_manifest_path(parity_store, rec.dump_sha256)
    atomic_write_json(manifest_path, rec.to_manifest_dict())
    return rec


def load_sealed_dump_manifest(store: ParityStore, dump_sha256: str) -> dict[str, Any]:
    """Load and verify the member canonical-digest manifest for *dump_sha256*."""
    norm_sha = _validate_sha256_hex(dump_sha256)
    manifest_path = _sealed_dump_manifest_path(store, norm_sha)
    try:
        blob = store.get_bytes(norm_sha)
    except Exception as exc:
        raise SealedDumpError(f"Failed to load sealed dump {norm_sha}: {exc}") from exc
    if _sha256_bytes(blob) != norm_sha:
        raise SealedDumpError(f"Sealed dump sha256 mismatch for {norm_sha}")

    if blob.startswith(b"PK\x03\x04"):
        rec = build_dump_digest_manifest(blob, expected_sha256=norm_sha)
        expected_payload = rec.to_manifest_dict()
        if manifest_path.is_file():
            try:
                cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise SealedDumpError(
                    f"Malformed sealed dump manifest {manifest_path}: {exc}"
                ) from exc
            if (
                not isinstance(cached, dict)
                or str(cached.get("dump_sha256", "")).lower() != norm_sha
            ):
                raise SealedDumpError(f"Sealed dump manifest {manifest_path} dump_sha256 mismatch")
            if cached.get("members") != expected_payload["members"]:
                raise SealedDumpError(
                    f"Sealed dump manifest {manifest_path} members do not match verified blob {norm_sha}"
                )
            return cached
        atomic_write_json(manifest_path, expected_payload)
        return expected_payload

    if blob.startswith(b"{"):
        manifest, _logical_arrays, flat_members = _verify_and_decode_v1_from_store(
            store, blob, norm_sha
        )
        if manifest_path.is_file():
            try:
                cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise SealedDumpError(
                    f"Malformed sealed dump manifest {manifest_path}: {exc}"
                ) from exc
            if (
                not isinstance(cached, dict)
                or str(cached.get("dump_sha256", "")).lower() != norm_sha
                or cached.get("manifest") != manifest
            ):
                raise SealedDumpError(
                    f"Sealed dump manifest {manifest_path} does not match verified blob {norm_sha}"
                )
        else:
            atomic_write_json(manifest_path, {"dump_sha256": norm_sha, "manifest": manifest})
        return {**manifest, "dump_sha256": norm_sha, "members": flat_members}

    raise SealedDumpError(f"Unrecognized sealed dump format for {norm_sha}")


def declared_dump(store: ParityStore, reference: Mapping[str, Any]) -> dict[str, Any]:
    """The manifest of the sealed dump that *reference* declares, or {} when there is none here."""
    if reference.get("kind") != "sealed_dump":
        return {}
    try:
        return load_sealed_dump_manifest(store, str(reference["identity"]["dump_sha256"]))
    except (SealedDumpError, KeyError, TypeError):
        return {}


def dump_commit_lines(store: ParityStore, reference: Mapping[str, Any]) -> list[str]:
    """That the dump names another upstream commit than *reference*, as a "cannot establish" line."""
    producer = declared_dump(store, reference).get("producer")
    held = str((producer if isinstance(producer, Mapping) else {}).get("upstream_commit") or "")
    declared = str((reference.get("identity") or {}).get("upstream_commit") or "")
    held, declared = held.strip().lower(), declared.strip().lower()
    # A tag cannot be compared with a commit. A short name that starts like a date, such as
    # 20240101, is a tag.
    if not all(
        re.fullmatch(r"(?!(19|20)\d{5,12}[a-f]{0,3}$)[0-9a-f]{7,64}", c) for c in (held, declared)
    ):
        return []
    if held.startswith(declared) or declared.startswith(held):
        return []
    return [
        f"that the reference is the declared commit: the declaration names {declared}, and the "
        f"sealed dump says that it was written from {held}. The result is about the values in the "
        "dump. If the declaration is wrong, make a new record that names the dump's commit; if the "
        "dump is wrong, write a new one from the declared commit and make a new record for it."
    ]


def load_sealed_dump_arrays(
    store: ParityStore, dump_sha256: str
) -> dict[str, np.ndarray | StringArray]:
    """Verify and load all arrays from sealed dump *dump_sha256* stored in *store*."""
    norm_sha = _validate_sha256_hex(dump_sha256)
    try:
        blob = store.get_bytes(norm_sha)
    except Exception as exc:
        raise SealedDumpError(f"Sealed dump {norm_sha} unavailable/corrupt: {exc}") from exc
    if _sha256_bytes(blob) != norm_sha:
        raise SealedDumpError(f"Sealed dump sha256 mismatch for {norm_sha}")

    if blob.startswith(b"PK\x03\x04"):
        _assert_no_duplicate_zip_members(blob)
        try:
            decoded = decode_npz(blob)
        except ValueError as exc:
            if "Unsupported or unknown numeric dtype descriptor" not in str(exc):
                raise SealedDumpError(f"Corrupt sealed dump archive {norm_sha}: {exc}") from exc
            try:
                with np.load(io.BytesIO(blob), allow_pickle=False) as z:
                    return {k: np.asarray(z[k]) for k in sorted(z.files)}
            except (zipfile.BadZipFile, ValueError, EOFError, OSError) as np_exc:
                raise SealedDumpError(
                    f"Corrupt sealed dump archive {norm_sha}: {np_exc}"
                ) from np_exc
        except (zipfile.BadZipFile, EOFError, OSError) as exc:
            raise SealedDumpError(f"Corrupt sealed dump archive {norm_sha}: {exc}") from exc
        return {k: _raw_to_ndarray(raw) for k, raw in sorted(decoded.items())}

    if blob.startswith(b"{"):
        _manifest, logical_arrays, _flat = _verify_and_decode_v1_from_store(store, blob, norm_sha)
        return {
            k: val if isinstance(val, StringArray) else _raw_to_ndarray(val)
            for k, val in sorted(logical_arrays.items())
        }

    raise SealedDumpError(f"Corrupt sealed dump archive {norm_sha}: unrecognized magic bytes")


def load_sealed_dump_array(
    store: ParityStore, dump_sha256: str, key: str
) -> np.ndarray | StringArray:
    """Verify and load one named array *key* from sealed dump *dump_sha256*."""
    norm_sha = _validate_sha256_hex(dump_sha256)
    arrays = load_sealed_dump_arrays(store, norm_sha)
    if key not in arrays:
        raise SealedDumpError(f"Key {key!r} missing from sealed dump {norm_sha[:12]}")
    return arrays[key]


def _split_arm_prefix(leaf_key: str) -> tuple[str, str] | None:
    low = leaf_key.lower()
    for prefix, arm in _ARM_PREFIXES:
        if low.startswith(prefix) and len(leaf_key) > len(prefix):
            return arm, leaf_key[len(prefix) :]
    return None


def _resolve_floor_pairs(
    *,
    manifest: Mapping[str, Any],
    logical_arrays: Mapping[str, RawArray | StringArray],
    case: str | None,
    stem_pairs: Sequence[tuple[str, str]] | None,
) -> list[tuple[str, RawArray | StringArray, RawArray | StringArray]]:
    case_mode = str(manifest["case_mode"])
    cases = manifest["cases"]
    if case is not None and case not in cases:
        raise SealedDumpError(f"Requested case {case!r} not found in sealed dump")

    iq = manifest["input_quantization"]
    input_keys_full: set[str] = set()
    for pair in iq.get("pairs", []):
        pair_case = pair.get("case")
        low_k = str(pair["lower_key"])
        high_k = str(pair["higher_key"])
        if case_mode == "multi":
            input_keys_full.add(f"{pair_case}/{low_k}")
            input_keys_full.add(f"{pair_case}/{high_k}")
        else:
            input_keys_full.add(low_k)
            input_keys_full.add(high_k)

    resolved: list[tuple[str, RawArray | StringArray, RawArray | StringArray]] = []
    if stem_pairs is not None:
        if not stem_pairs:
            raise SealedDumpError("stem_pairs must be non-empty when provided")
        for low_k, high_k in stem_pairs:
            full_low = (
                f"{case}/{low_k}"
                if (case_mode == "multi" and case is not None and "/" not in low_k)
                else low_k
            )
            full_high = (
                f"{case}/{high_k}"
                if (case_mode == "multi" and case is not None and "/" not in high_k)
                else high_k
            )
            if full_low not in logical_arrays:
                raise SealedDumpError(
                    f"Floor lower array key {full_low!r} missing from sealed dump"
                )
            if full_high not in logical_arrays:
                raise SealedDumpError(
                    f"Floor higher array key {full_high!r} missing from sealed dump"
                )
            resolved.append(
                (f"{full_low}->{full_high}", logical_arrays[full_low], logical_arrays[full_high])
            )
        return resolved

    target_cases = [case] if case is not None else sorted(cases.keys())
    for ckey in target_cases:
        by_stem: dict[str, dict[str, RawArray | StringArray]] = {}
        for arr_key in sorted(cases[ckey]["members"]):
            full_key = arr_key if case_mode == "single" else f"{ckey}/{arr_key}"
            if full_key in input_keys_full:
                continue
            parsed = _split_arm_prefix(arr_key)
            if parsed is None:
                continue
            arm, stem_name = parsed
            bucket = by_stem.setdefault(stem_name, {})
            if arm in bucket:
                raise SealedDumpError(
                    f"Duplicate arm {arm!r} for stem {stem_name!r} in case {ckey!r}"
                )
            bucket[arm] = logical_arrays[full_key]
        for stem_name, arms_map in sorted(by_stem.items()):
            if len(arms_map) != 2:
                raise SealedDumpError(
                    f"Unpaired arm output for stem {stem_name!r} in case {ckey!r}: arms={sorted(arms_map)}"
                )
            ordered_arms = sorted(arms_map.keys(), key=lambda a: _ARM_RANK[a])
            low_raw = arms_map[ordered_arms[0]]
            high_raw = arms_map[ordered_arms[1]]
            pair_name = stem_name if case_mode == "single" else f"{ckey}/{stem_name}"
            resolved.append((pair_name, low_raw, high_raw))

    if not resolved:
        raise SealedDumpError("No paired output tensors found to compute sealed_dump floor")
    return resolved


def compute_sealed_dump_floor(
    store: ParityStore | Path | str,
    dump_sha256: str,
    *,
    case: str | None = None,
    stem_pairs: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Compute the empirical arithmetic floor from a ``quantized_to_lower_arm`` ``sealed_dump.v1``.

    Fails closed on legacy raw ``.npz`` dumps (``legacy_npz_unverified_input_quantization``)
    and on unverified/unquantized dumps (``input_quantization_confounded``).
    """
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    norm_sha = _validate_sha256_hex(dump_sha256)
    try:
        blob = parity_store.get_bytes(norm_sha)
    except Exception as exc:
        raise SealedDumpError(f"Failed to load sealed dump {norm_sha}: {exc}") from exc
    if _sha256_bytes(blob) != norm_sha:
        raise SealedDumpError(f"Sealed dump sha256 mismatch for {norm_sha}")

    if blob.startswith(b"PK\x03\x04"):
        raise SealedDumpError(
            f"legacy_npz_unverified_input_quantization: dump {norm_sha[:12]} is a legacy raw .npz "
            "without sealed_dump.v1 input_quantization proof"
        )
    if not blob.startswith(b"{"):
        raise SealedDumpError(
            f"input_quantization_confounded: dump {norm_sha[:12]} is not a sealed_dump.v1 manifest"
        )

    manifest, logical_arrays, _flat = _verify_and_decode_v1_from_store(parity_store, blob, norm_sha)
    iq = manifest.get("input_quantization")
    if (
        manifest.get("schema_version") != SEALED_DUMP_SCHEMA
        or not isinstance(iq, Mapping)
        or iq.get("mode") != "quantized_to_lower_arm"
        or iq.get("verified") is not True
        or iq.get("floor_eligible") is not True
    ):
        raise SealedDumpError(
            f"input_quantization_confounded: dump {norm_sha[:12]} lacks verified quantized_to_lower_arm proof"
        )

    iq_pairs = iq.get("pairs")
    if not isinstance(iq_pairs, list) or not iq_pairs:
        raise SealedDumpError(
            f"input_quantization_confounded: dump {norm_sha[:12]} claims quantized_to_lower_arm with no pairs"
        )
    case_mode = str(manifest["case_mode"])
    for idx, pair in enumerate(iq_pairs):
        if not isinstance(pair, Mapping):
            raise SealedDumpError(f"input_quantization_confounded: malformed pair at index {idx}")
        p_case = pair.get("case")
        low_k = str(pair.get("lower_key", ""))
        high_k = str(pair.get("higher_key", ""))
        full_low = low_k if case_mode == "single" else f"{p_case}/{low_k}"
        full_high = high_k if case_mode == "single" else f"{p_case}/{high_k}"
        if full_low not in logical_arrays or full_high not in logical_arrays:
            raise SealedDumpError(
                f"input_quantization_confounded: missing declared input pair {full_low!r}/{full_high!r}"
            )
        try:
            verify_exact_ieee754_widening(
                logical_arrays[full_low],
                logical_arrays[full_high],
                label=f"{full_low}->{full_high}",
            )
        except SealedDumpError as exc:
            raise SealedDumpError(f"input_quantization_confounded: {exc}") from exc

    output_pairs = _resolve_floor_pairs(
        manifest=manifest,
        logical_arrays=logical_arrays,
        case=case,
        stem_pairs=stem_pairs,
    )

    per_tensor: dict[str, dict[str, Any]] = {}
    for pair_name, low_raw, high_raw in output_pairs:
        if low_raw.shape != high_raw.shape:
            raise SealedDumpError(
                f"Floor output shape mismatch for {pair_name!r}: {low_raw.shape} != {high_raw.shape}"
            )
        if 0 in low_raw.shape:
            raise SealedDumpError(f"Empty output tensor not allowed for floor {pair_name!r}")
        eps_low = _WIDENING_EPS_LOW.get((low_raw.dtype, high_raw.dtype))
        if (
            eps_low is None
            or not isinstance(low_raw, RawArray)
            or not isinstance(high_raw, RawArray)
        ):
            raise SealedDumpError(
                f"Invalid output widening dtype pair for {pair_name!r}: ({low_raw.dtype!r}, {high_raw.dtype!r})"
            )
        a_low = _raw_to_ndarray(low_raw).astype(np.float64)
        a_high = _raw_to_ndarray(high_raw).astype(np.float64)
        if not (np.all(np.isfinite(a_low)) and np.all(np.isfinite(a_high))):
            raise SealedDumpError(f"Non-finite elements found in floor output tensor {pair_name!r}")
        abs_diff = np.abs(a_low - a_high)
        floor_atol = float(np.max(abs_diff))
        abs_high = np.abs(a_high)
        sig_threshold = max(floor_atol, eps_low)
        sig_mask = abs_high >= sig_threshold
        if np.any(sig_mask):
            floor_rtol = float(np.max(abs_diff[sig_mask] / abs_high[sig_mask]))
        else:
            floor_rtol = 0.0
        per_tensor[pair_name] = {
            "floor_atol": floor_atol,
            "floor_rtol": floor_rtol,
            "eps_low": eps_low,
            "lower_dtype": low_raw.dtype,
            "higher_dtype": high_raw.dtype,
            "shape": list(low_raw.shape),
            "significant_elements": int(np.count_nonzero(sig_mask)),
            "total_elements": int(a_high.size),
        }

    overall_atol = max(t["floor_atol"] for t in per_tensor.values())
    overall_rtol = max(t["floor_rtol"] for t in per_tensor.values())
    return {
        "dump_sha256": norm_sha,
        "case": case,
        "floor_atol": overall_atol,
        "floor_rtol": overall_rtol,
        "per_tensor": per_tensor,
        "input_quantization": dict(iq),
    }


def resolve_sealed_reference_sha256(
    recorded_dump_sha256: str,
    *,
    manifest_dump_sha256: str | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> str:
    """Resolve the authoritative ``dump_sha256`` for a sealed reference and refuse manifest mismatches.

    The sealed reference's recorded ``dump_sha256`` always overrides any self-reported
    manifest ``reference_bundle_sha256``, and if the manifest self-reports a conflicting
    ``reference_dump_sha256`` / ``dump_sha256``, raises :class:`SealedDumpError`.
    """
    authoritative = _validate_sha256_hex(recorded_dump_sha256, label="recorded_dump_sha256")
    candidates: list[tuple[str, Any]] = []
    if manifest_dump_sha256 is not None:
        candidates.append(("manifest_dump_sha256", manifest_dump_sha256))
    if manifest is not None:
        if not isinstance(manifest, Mapping):
            raise SealedDumpError("manifest must be a mapping when provided")
        for key in ("reference_dump_sha256", "dump_sha256"):
            if key in manifest and manifest[key] is not None:
                candidates.append((f"manifest.{key}", manifest[key]))
    for label, raw_val in candidates:
        reported = _validate_sha256_hex(raw_val, label=label)
        if reported != authoritative:
            raise SealedDumpError(
                f"Sealed reference digest mismatch ({label}): self-reported {reported} "
                f"!= recorded authoritative {authoritative}"
            )
    return authoritative


def load_sealed_reference_arrays(
    store: ParityStore | Path | str,
    *,
    recorded_dump_sha256: str,
    manifest_dump_sha256: str | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> dict[str, np.ndarray | StringArray]:
    """Verify sealed reference digest against any manifest hash and load arrays from *store*."""
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    authoritative = resolve_sealed_reference_sha256(
        recorded_dump_sha256,
        manifest_dump_sha256=manifest_dump_sha256,
        manifest=manifest,
    )
    return load_sealed_dump_arrays(parity_store, authoritative)


def load_sealed_reference_array(
    store: ParityStore | Path | str,
    key: str,
    *,
    recorded_dump_sha256: str,
    manifest_dump_sha256: str | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> np.ndarray | StringArray:
    """Verify sealed reference digest and load one array *key* from *store*."""
    arrays = load_sealed_reference_arrays(
        store,
        recorded_dump_sha256=recorded_dump_sha256,
        manifest_dump_sha256=manifest_dump_sha256,
        manifest=manifest,
    )
    if key not in arrays:
        raise SealedDumpError(f"Key {key!r} missing from sealed dump {recorded_dump_sha256[:12]}")
    return arrays[key]


__all__ = [
    "SEALED_DUMP_SCHEMA",
    "SINGLE_CASE_BUNDLE_FILENAME",
    "SealedDumpError",
    "SealedDumpRecord",
    "build_dump_digest_manifest",
    "compute_sealed_dump_floor",
    "ingest_sealed_dump",
    "ingest_sealed_dump_dir",
    "load_sealed_dump_array",
    "load_sealed_dump_arrays",
    "load_sealed_dump_manifest",
    "load_sealed_reference_array",
    "load_sealed_reference_arrays",
    "resolve_sealed_reference_sha256",
    "verify_pinned_dump",
]
