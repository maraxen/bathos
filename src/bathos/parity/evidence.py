"""Cell-evidence contract (`cell_evidence.v1`) and stdlib writer `write_cell_evidence()` (WP49).

CRITICAL: like ``npy_stdlib.py``, this module MUST NEVER import `numpy`, `jax`, or `torch`.

Compared-call records (WP12c) are checked here for PRESENCE AND SHAPE ONLY:
- the key ``compared_calls`` is present (absent means the evidence predates the records: refused);
- every record has the fields and types the rules in ``_record_shape_errors`` name; a digest is 64
  lowercase hex, or a ``failed:<reason>`` the recorder wrote;
- each side that runs has at least one ``returned`` or ``raised`` record (a rejection is an
  invocation, §3.11.1). A side with none gives ``inconclusive`` with ``side_not_invoked`` (G25 row).

Ingest does NOT check that a record's digests equal the stored arrays (G25, ``digest_mismatch``),
nor that a record is bound to this run or to the declared entry callable (G25, WP05c).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.compared_call import COMPARED_CALL_SCHEMA
from bathos.parity.npy_stdlib import (
    RawArray,
    canonical_array_digest,
    coerce_to_raw_array,
    decode_npz,
    encode_npz,
    normalize_dtype_str,
)
from bathos.parity.store import ParityStore, atomic_write_json, validate_safe_store_segment

CELL_EVIDENCE_SCHEMA_VERSION = "cell_evidence.v1"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")


VALID_EVIDENCE_LEVELS = frozenset({"self_reported", "reexecuted"})
COMPARED_CALL_SIDES = ("ours", "reference")


class CellEvidenceError(ValueError):
    """Raised when ``cell_evidence.v1`` writing or ingest validation fails."""


def _normalize_array_key(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise CellEvidenceError(f"Array name must be a non-empty string, got {name!r}")
    norm = name[:-4] if name.endswith(".npy") else name
    if not norm or not norm.strip():
        raise CellEvidenceError(f"Array name {name!r} is empty after stripping '.npy'")
    return norm


def _store_array_bundle(
    store: ParityStore,
    arrays: Mapping[str, Any],
) -> tuple[str, dict[str, dict[str, Any]]]:
    if not arrays:
        raise CellEvidenceError("At least one array is required to build a cell-evidence bundle")
    coerced: dict[str, RawArray] = {}
    descriptors: dict[str, dict[str, Any]] = {}
    for raw_name in sorted(arrays):
        norm_name = _normalize_array_key(raw_name)
        if norm_name in coerced:
            raise CellEvidenceError(
                f"Duplicate array key after .npy normalization: {raw_name!r} collides with {norm_name!r}"
            )
        raw = coerce_to_raw_array(arrays[raw_name])
        coerced[norm_name] = raw
        descriptors[norm_name] = {
            "member_name": f"{norm_name}.npy",
            "dtype": raw.dtype,
            "shape": list(raw.shape),
            "canonical_digest": canonical_array_digest(raw.dtype, raw.shape, raw.data),
        }
    npz_bytes = encode_npz(coerced)
    bundle_sha = store.put_bytes(npz_bytes)
    return bundle_sha, descriptors


def _safe_evidence_dir(store: ParityStore, record_id: str) -> Path:
    rec_seg = validate_safe_store_segment(record_id, "record_id")
    ev_root = (store.root / "evidence").resolve()
    rec_dir = (ev_root / rec_seg).resolve()
    if ev_root not in rec_dir.parents:
        raise CellEvidenceError(f"record_id escapes evidence directory: {record_id!r}")
    return rec_dir


def _safe_evidence_index_path(store: ParityStore, record_id: str, run_id: str, cell_id: str) -> Path:
    rec_dir = _safe_evidence_dir(store, record_id)
    run_seg = validate_safe_store_segment(run_id, "run_id")
    cell_seg = validate_safe_store_segment(cell_id, "cell_id")
    target = (rec_dir / run_seg / f"{cell_seg}.json").resolve()
    if rec_dir not in target.parents:
        raise CellEvidenceError(f"Evidence path escapes record directory: {record_id!r}/{run_id!r}/{cell_id!r}")
    return target


def write_cell_evidence(
    *,
    store: ParityStore | Path | str,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours_arrays: Mapping[str, Any],
    input_sha256: Mapping[str, Sequence[str]],
    reference_arrays: Mapping[str, Any] | None = None,
    reference_dump_sha256: str | None = None,
    reference_dump_keys: Mapping[str, str] | None = None,
    adapter: Mapping[str, str] | None = None,
    compared_calls: list[dict[str, Any]] | None = None,
    witnesses: dict[str, Any] | None = None,
    ref_env_blob_sha256: str | None = None,
    input_transforms: list[dict[str, Any]] | None = None,
    evidence_level: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Write cell arrays (`.npz`) and a validated ``cell_evidence.v1`` manifest to *store*.

    Runs purely on Python's standard library (no NumPy required).
    Returns ``(manifest_sha256, manifest_dict)``.
    """
    if compared_calls is None:
        raise CellEvidenceError(
            "compared_calls is required: a list of compared-call records for each side that runs"
        )
    parity_store = store if isinstance(store, ParityStore) else ParityStore(store)
    safe_record_id = validate_safe_store_segment(record_id, "record_id")
    safe_cell_id = validate_safe_store_segment(cell_id, "cell_id")
    safe_run_id = validate_safe_store_segment(run_id, "run_id")
    index_target = _safe_evidence_index_path(parity_store, safe_record_id, safe_run_id, safe_cell_id)

    ours_bundle_sha, ours_desc = _store_array_bundle(parity_store, ours_arrays)

    ref_bundle_sha: str | None = None
    ref_desc: dict[str, dict[str, Any]] | None = None
    if reference_arrays is not None:
        ref_bundle_sha, ref_desc = _store_array_bundle(parity_store, reference_arrays)

    norm_inputs = {
        "ours": [str(x) for x in input_sha256.get("ours", [])],
        "reference": [str(x) for x in input_sha256.get("reference", [])],
    }

    manifest: dict[str, Any] = {
        "schema_version": CELL_EVIDENCE_SCHEMA_VERSION,
        "record_id": safe_record_id,
        "cell_id": safe_cell_id,
        "run_id": safe_run_id,
        "input_sha256": norm_inputs,
        "ours_bundle_sha256": ours_bundle_sha,
        "ours_arrays": ours_desc,
        "adapter": dict(adapter) if adapter is not None else {"name": "bathos.stdlib", "version": "1.0.0"},
        "created_at": datetime.now(UTC).isoformat(),
    }
    if ref_bundle_sha is not None:
        manifest["reference_bundle_sha256"] = ref_bundle_sha
    if ref_desc is not None:
        manifest["reference_arrays"] = ref_desc
    if reference_dump_sha256 is not None:
        manifest["reference_dump_sha256"] = str(reference_dump_sha256)
    if reference_dump_keys is not None:
        manifest["reference_dump_keys"] = {str(k): str(v) for k, v in reference_dump_keys.items()}
    if input_transforms is not None:
        manifest["input_transforms"] = list(input_transforms)
    if compared_calls is not None:
        manifest["compared_calls"] = list(compared_calls)
    if witnesses is not None:
        manifest["witnesses"] = dict(witnesses)
    if ref_env_blob_sha256 is not None:
        manifest["ref_env_blob_sha256"] = str(ref_env_blob_sha256)
    if evidence_level is not None:
        manifest["evidence_level"] = str(evidence_level)

    errors = validate_cell_evidence(manifest, store=parity_store)
    if errors:
        raise CellEvidenceError("Invalid cell_evidence.v1 manifest: " + "; ".join(errors))

    manifest_bytes = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode("utf-8")
    manifest_sha = parity_store.put_bytes(manifest_bytes)

    atomic_write_json(index_target, {"manifest_sha256": manifest_sha, **manifest})
    return manifest_sha, manifest


def _validate_array_descriptors(
    arrays_map: Any,
    *,
    field_label: str,
    bundle_sha: Any,
    store: ParityStore | None,
    errors: list[str],
) -> None:
    if not isinstance(arrays_map, Mapping) or not arrays_map:
        errors.append(f"missing or empty '{field_label}'")
        return
    for arr_name, meta in arrays_map.items():
        if not isinstance(arr_name, str) or not arr_name.strip():
            errors.append(f"{field_label} contains empty array name {arr_name!r}")
            continue
        if not isinstance(meta, Mapping):
            errors.append(f"{field_label}.{arr_name} must be a mapping")
            continue
        mname = meta.get("member_name")
        if not isinstance(mname, str) or not mname.strip():
            errors.append(f"{field_label}.{arr_name}.member_name must be a non-empty string")
        elif mname != f"{arr_name}.npy":
            errors.append(
                f"{field_label}.{arr_name}.member_name mismatch: expected {f'{arr_name}.npy'!r}, got {mname!r}"
            )
        cdig = meta.get("canonical_digest")
        if not isinstance(cdig, str) or not _HEX64_RE.match(cdig):
            errors.append(f"{field_label}.{arr_name}.canonical_digest must be a 64-hex string")
        dtype_val = meta.get("dtype")
        if not isinstance(dtype_val, str) or not dtype_val.strip():
            errors.append(f"{field_label}.{arr_name}.dtype must be a non-empty string")
        else:
            try:
                normalize_dtype_str(dtype_val)
            except ValueError as exc:
                errors.append(f"{field_label}.{arr_name}.dtype invalid: {exc}")
        shape_val = meta.get("shape")
        if (
            not isinstance(shape_val, Sequence)
            or isinstance(shape_val, (str, bytes))
            or any(isinstance(d, bool) or not isinstance(d, int) or d < 0 for d in shape_val)
        ):
            errors.append(f"{field_label}.{arr_name}.shape must be a list of non-negative integers")

    if store is not None and isinstance(bundle_sha, str) and _HEX64_RE.match(bundle_sha):
        try:
            npz_bytes = store.get_bytes(bundle_sha)
            decoded = decode_npz(npz_bytes)
        except Exception as exc:
            errors.append(f"failed to load {field_label} bundle {bundle_sha}: {exc}")
            return
        extra_members = sorted(set(decoded.keys()) - {str(k) for k in arrays_map})
        if extra_members:
            errors.append(
                f"{field_label} bundle {bundle_sha} contains undeclared member(s): {extra_members}"
            )
        for arr_name, meta in arrays_map.items():
            if not isinstance(meta, Mapping):
                continue
            if arr_name not in decoded:
                errors.append(f"{field_label}.{arr_name} missing from .npz bundle")
                continue
            raw = decoded[arr_name]
            recomputed = canonical_array_digest(raw.dtype, raw.shape, raw.data)
            if recomputed != meta.get("canonical_digest"):
                errors.append(
                    f"{field_label}.{arr_name} digest mismatch: manifest={meta.get('canonical_digest')}, computed={recomputed}"
                )
            dtype_val = meta.get("dtype")
            if isinstance(dtype_val, str):
                try:
                    if normalize_dtype_str(dtype_val) != raw.dtype:
                        errors.append(
                            f"{field_label}.{arr_name} dtype mismatch: manifest={dtype_val!r}, bundle={raw.dtype!r}"
                        )
                except ValueError:
                    pass
            shape_val = meta.get("shape")
            if (
                isinstance(shape_val, Sequence)
                and not isinstance(shape_val, (str, bytes))
                and list(raw.shape) != list(shape_val)
            ):
                errors.append(
                    f"{field_label}.{arr_name} shape mismatch: manifest={list(shape_val)}, bundle={list(raw.shape)}"
                )


def validate_cell_evidence(
    manifest: Mapping[str, Any],
    *,
    store: ParityStore | None = None,
) -> list[str]:
    """Validate a ``cell_evidence.v1`` manifest and optionally recompute stored digests."""
    errors: list[str] = []
    if manifest.get("schema_version") != CELL_EVIDENCE_SCHEMA_VERSION:
        errors.append(f"schema_version must be {CELL_EVIDENCE_SCHEMA_VERSION!r}")
    for key in ("record_id", "cell_id", "run_id"):
        val = manifest.get(key)
        try:
            validate_safe_store_segment(val, key)
        except ValueError as exc:
            errors.append(str(exc))

    inp = manifest.get("input_sha256")
    if not isinstance(inp, Mapping):
        errors.append("missing required field 'input_sha256'")
    else:
        for side in ("ours", "reference"):
            digests = inp.get(side)
            if not isinstance(digests, Sequence) or isinstance(digests, (str, bytes)) or not digests:
                errors.append(f"input_sha256.{side} must be a non-empty list of sha256 digests")
            else:
                for d in digests:
                    if not isinstance(d, str) or not _HEX64_RE.match(d):
                        errors.append(f"invalid sha256 digest in input_sha256.{side}: {d!r}")

    ours_bundle = manifest.get("ours_bundle_sha256")
    if not isinstance(ours_bundle, str) or not _HEX64_RE.match(ours_bundle):
        errors.append("missing or invalid 'ours_bundle_sha256'")

    ours_arrays = manifest.get("ours_arrays")
    _validate_array_descriptors(
        ours_arrays,
        field_label="ours_arrays",
        bundle_sha=ours_bundle,
        store=store,
        errors=errors,
    )

    ref_bundle = manifest.get("reference_bundle_sha256")
    ref_arrays = manifest.get("reference_arrays")
    if ref_bundle is not None:
        if not isinstance(ref_bundle, str) or not _HEX64_RE.match(ref_bundle):
            errors.append("invalid 'reference_bundle_sha256': must be 64-hex string or null")
        if ref_arrays is None:
            errors.append("reference_arrays is required when reference_bundle_sha256 is set")
        else:
            _validate_array_descriptors(
                ref_arrays,
                field_label="reference_arrays",
                bundle_sha=ref_bundle,
                store=store,
                errors=errors,
            )
    elif ref_arrays is not None:
        errors.append("reference_bundle_sha256 is required when reference_arrays is set")

    for opt_hex_key in ("reference_dump_sha256", "ref_env_blob_sha256"):
        opt_val = manifest.get(opt_hex_key)
        if opt_val is not None and (not isinstance(opt_val, str) or not _HEX64_RE.match(opt_val)):
            errors.append(f"invalid '{opt_hex_key}': must be 64-hex string or null")

    adapter = manifest.get("adapter")
    if not isinstance(adapter, Mapping):
        errors.append("missing required field 'adapter'")
    else:
        if not isinstance(adapter.get("name"), str) or not str(adapter["name"]).strip():
            errors.append("missing adapter.name")
        if not isinstance(adapter.get("version"), str) or not str(adapter["version"]).strip():
            errors.append("missing adapter.version")

    ev_level = manifest.get("evidence_level")
    if ev_level is not None and (not isinstance(ev_level, str) or ev_level not in VALID_EVIDENCE_LEVELS):
        errors.append(
            f"invalid 'evidence_level': {ev_level!r} (expected one of {sorted(VALID_EVIDENCE_LEVELS)})"
        )

    _validate_compared_calls(manifest, errors)
    _validate_witnesses(manifest, errors)
    return errors


def _validate_witnesses(manifest: Mapping[str, Any], errors: list[str]) -> None:
    """Validate optional ``witnesses`` (reference_checkout / reference_release) when present."""
    if "witnesses" not in manifest or manifest["witnesses"] is None:
        return
    witnesses = manifest["witnesses"]
    if not isinstance(witnesses, Mapping):
        errors.append("witnesses must be a mapping")
        return
    rc = witnesses.get("reference_checkout")
    if rc is not None:
        if not isinstance(rc, Mapping):
            errors.append("witnesses.reference_checkout must be a mapping")
        else:
            commit = rc.get("commit")
            if commit is not None and (not isinstance(commit, str) or not commit.strip()):
                errors.append("witnesses.reference_checkout.commit must be a non-empty string or null")
            dirty = rc.get("dirty")
            if dirty is not None and not isinstance(dirty, bool):
                errors.append("witnesses.reference_checkout.dirty must be a boolean or null")
    rr = witnesses.get("reference_release")
    if rr is not None:
        if not isinstance(rr, Mapping):
            errors.append("witnesses.reference_release must be a mapping")
        else:
            kind = rr.get("kind")
            if kind not in ("wheel", "executable"):
                errors.append("witnesses.reference_release.kind must be 'wheel' or 'executable'")
            for sha_key in ("wheel_sha256", "entry_file_sha256", "record_entry_sha256", "executable_sha256"):
                val = rr.get(sha_key)
                if val is not None and (not isinstance(val, str) or not _HEX64_RE.match(val)):
                    errors.append(f"witnesses.reference_release.{sha_key} must be 64 lowercase hex or null")


#: Reason strings for a compared-call problem (spec 261123 §3.11.1; the G25 row in §5).
COMPARED_CALL_NOT_INVOKED = "side_not_invoked"
COMPARED_CALL_MALFORMED = "compared_call_malformed"
#: Stated refusal for evidence stored before compared-call records existed (owner ruling 2026-11-30).
PREDATES_COMPARED_CALLS = "this evidence predates compared-call records; regenerate it"
#: Outcomes that count as an invocation of the side: a return, a raise that is a rejection
#: ("a side that rejects still has a compared-call record, which counts as an invocation for G25",
#: §3.11.1), and a deferred generator or coroutine, whose call did happen.
_INVOKING_OUTCOMES = ("returned", "raised", "deferred")
_OUTCOMES = ("returned", "raised", "deferred")


def _is_failed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("failed:")


def _record_shape_errors(index: int, rec: Any) -> list[str]:
    """Shape of one compared-call record. Digest equality with the stored arrays is G25's check.

    Digests are 64 lowercase hex, or a ``failed:<reason>`` the recorder wrote. A ``returned`` record
    must carry an output digest. ``raised`` and ``deferred`` carry none.
    """
    where = f"compared_calls[{index}]"
    if not isinstance(rec, Mapping):
        return [f"{where} must be a mapping"]
    problems: list[str] = []
    if rec.get("schema") != COMPARED_CALL_SCHEMA:
        problems.append(f"{where}.schema must be {COMPARED_CALL_SCHEMA!r}")
    if rec.get("side") not in COMPARED_CALL_SIDES:
        problems.append(f"{where}.side must be one of {list(COMPARED_CALL_SIDES)}")
    entry = rec.get("entry")
    if not isinstance(entry, Mapping):
        problems.append(f"{where}.entry must be a mapping")
    else:
        if not isinstance(entry.get("qualname"), str) or not entry.get("qualname"):
            problems.append(f"{where}.entry.qualname must be a non-empty string")
        fsha = entry.get("file_sha256")
        if not (isinstance(fsha, str) and (_HEX64_RE.match(fsha) or _is_failed(fsha))):
            problems.append(f"{where}.entry.file_sha256 must be 64 lowercase hex or failed:<reason>")
    inp = rec.get("input_sha256")
    if not (isinstance(inp, str) and (_HEX64_RE.match(inp) or _is_failed(inp))):
        problems.append(f"{where}.input_sha256 must be 64 lowercase hex or failed:<reason>")
    outcome = rec.get("outcome")
    if outcome not in _OUTCOMES and not _is_failed(outcome):
        problems.append(f"{where}.outcome must be one of {list(_OUTCOMES)} or failed:<reason>")
    out_sha = rec.get("output_sha256")
    if outcome == "returned":
        if not (isinstance(out_sha, str) and (_HEX64_RE.match(out_sha) or _is_failed(out_sha))):
            problems.append(f"{where}.output_sha256 must be 64 lowercase hex or failed:<reason> when returned")
    elif out_sha is not None and not _is_failed(out_sha):
        problems.append(f"{where}.output_sha256 must be null unless the recorder failed")
    count = rec.get("call_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        problems.append(f"{where}.call_count must be an integer >= 1")
    pid = rec.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        problems.append(f"{where}.pid must be a positive integer")
    return problems


def _running_sides(manifest: Mapping[str, Any]) -> list[str]:
    running = ["ours"]
    if manifest.get("reference_arrays") is not None:
        running.append("reference")
    return running


def compared_call_findings(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """What the compared-call records say about this manifest. Presence and shape only.

    - ``predates``: the manifest has no ``compared_calls`` key at all (evidence stored before the
      records existed). The grader refuses it.
    - ``malformed``: a record that fails the shape rules, or a non-list value.
    - ``not_invoked``: a side that runs has no ``returned`` or ``raised`` record (G25 row, §5:
      "a missing call record is inconclusive (side_not_invoked)"). The sealed-dump reference has
      no record because it is not called (§3.11.1).
    """
    if "compared_calls" not in manifest:
        return {"predates": True, "malformed": [], "not_invoked": []}
    records = manifest.get("compared_calls")
    if not isinstance(records, list):
        return {"predates": False, "malformed": ["compared_calls must be a list of records"], "not_invoked": []}
    malformed: list[str] = []
    for index, rec in enumerate(records):
        malformed.extend(_record_shape_errors(index, rec))
    not_invoked = [
        side
        for side in _running_sides(manifest)
        if not any(
            isinstance(r, Mapping) and r.get("side") == side and r.get("outcome") in _INVOKING_OUTCOMES
            for r in records
        )
    ]
    return {"predates": False, "malformed": malformed, "not_invoked": not_invoked}


def compared_call_messages(manifest: Mapping[str, Any]) -> list[str]:
    """The error strings :func:`validate_cell_evidence` adds for compared-call problems."""
    findings = compared_call_findings(manifest)
    messages: list[str] = []
    if findings["predates"]:
        messages.append(PREDATES_COMPARED_CALLS)
    messages.extend(findings["malformed"])
    for side in findings["not_invoked"]:
        messages.append(
            f"compared_calls has no returned or rejected record for side {side!r}, "
            f"which runs ({COMPARED_CALL_NOT_INVOKED})"
        )
    return messages


def _validate_compared_calls(manifest: Mapping[str, Any], errors: list[str]) -> None:
    """Required for every side that runs (spec 261123 §3.11.1, WP12c). Presence and shape only.

    Ingest does not check that a record's digests equal the stored arrays, nor that a record is
    bound to this run. Both are left to the gate (G25, WP05c).
    """
    errors.extend(compared_call_messages(manifest))


def load_cell_evidence_for_record(store: ParityStore, record_id: str) -> list[dict[str, Any]]:
    """Load and verify all indexed ``cell_evidence.v1`` manifests for *record_id*."""
    safe_record_id = validate_safe_store_segment(record_id, "record_id")
    ev_dir = _safe_evidence_dir(store, safe_record_id)
    if not ev_dir.is_dir():
        return []
    manifests: list[dict[str, Any]] = []
    for json_file in sorted(ev_dir.glob("*/*.json")):
        if json_file.name.startswith("."):
            continue
        resolved = json_file.resolve()
        if ev_dir not in resolved.parents:
            raise CellEvidenceError(f"Evidence index file escapes record directory: {json_file}")
        try:
            idx_obj = json.loads(json_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CellEvidenceError(f"Malformed evidence index JSON {json_file}: {exc}") from exc
        if not isinstance(idx_obj, dict):
            raise CellEvidenceError(f"Evidence index {json_file} must be a JSON object")
        m_sha = idx_obj.get("manifest_sha256")
        if not isinstance(m_sha, str) or not _HEX64_RE.match(m_sha):
            raise CellEvidenceError(f"Evidence index {json_file} missing valid manifest_sha256")
        try:
            blob_bytes = store.get_bytes(m_sha)
            blob_obj = json.loads(blob_bytes.decode("utf-8"))
        except Exception as exc:
            raise CellEvidenceError(
                f"Evidence manifest blob {m_sha} for {json_file} missing or corrupt: {exc}"
            ) from exc
        idx_body = {k: v for k, v in idx_obj.items() if k != "manifest_sha256"}
        if blob_obj != idx_body:
            raise CellEvidenceError(
                f"Evidence index {json_file} does not match content-addressed manifest {m_sha}"
            )
        expected_run_id = json_file.parent.name
        expected_cell_id = json_file.stem
        if idx_obj.get("record_id") != safe_record_id:
            raise CellEvidenceError(
                f"Evidence index {json_file} record_id {idx_obj.get('record_id')!r} does not match {safe_record_id!r}"
            )
        if idx_obj.get("run_id") != expected_run_id:
            raise CellEvidenceError(
                f"Evidence index {json_file} run_id {idx_obj.get('run_id')!r} does not match directory {expected_run_id!r}"
            )
        if idx_obj.get("cell_id") != expected_cell_id:
            raise CellEvidenceError(
                f"Evidence index {json_file} cell_id {idx_obj.get('cell_id')!r} does not match filename {expected_cell_id!r}"
            )
        manifests.append(idx_obj)
    manifests.sort(key=lambda m: (str(m.get("created_at", "")), str(m.get("run_id", "")), str(m.get("cell_id", ""))))
    return manifests
