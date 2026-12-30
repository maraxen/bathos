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

import contextlib
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.compared_call import COMPARED_CALL_SCHEMA
from bathos.parity.corpus import PER_INPUT_STATUSES, CorpusError, load_corpus_list
from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    RAW_VOID_BF16_DTYPE,
    STRING_DTYPE,
    RawArray,
    StringArray,
    canonical_array_digest,
    coerce_to_raw_array,
    decode_npz,
    decode_string_from_members,
    encode_npz,
    normalize_dtype_str,
)
from bathos.parity.pathdisplay import path_for_record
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
    if "\x00" in norm or "/" in norm or "\\" in norm or ".." in norm:
        raise CellEvidenceError(f"Array name contains forbidden path characters: {name!r}")
    return norm


def _check_string_key_collisions(
    keys: Sequence[str], str_keys: set[str], *, context: str = ""
) -> None:
    key_set = set(keys)
    prefix = f"{context}: " if context else ""
    for sk in sorted(str_keys):
        if sk.endswith(".offsets") or sk.endswith(".utf8"):
            raise CellEvidenceError(
                f"{prefix}str.utf8 array key {sk!r} must not end with '.offsets' or '.utf8'"
            )
        for suffix in (".offsets", ".utf8"):
            coll = f"{sk}{suffix}"
            if coll in key_set:
                raise CellEvidenceError(
                    f"{prefix}array key {coll!r} collides with str.utf8 2-member key {sk!r}"
                )


def _build_array_descriptor(
    norm_name: str, value: Any, *, member_prefix: str = ""
) -> tuple[Any, dict[str, Any]]:
    pref = f"{member_prefix}/" if member_prefix else ""
    if isinstance(value, StringArray):
        if norm_name.endswith(".offsets") or norm_name.endswith(".utf8"):
            raise CellEvidenceError(
                f"str.utf8 array key {norm_name!r} must not end with '.offsets' or '.utf8'"
            )
        return value, {
            "member_names": [f"{pref}{norm_name}.offsets.npy", f"{pref}{norm_name}.utf8.npy"],
            "dtype": STRING_DTYPE,
            "shape": list(value.shape),
            "canonical_digest": value.canonical_digest(),
        }
    raw = coerce_to_raw_array(value)
    return raw, {
        "member_name": f"{pref}{norm_name}.npy",
        "dtype": raw.dtype,
        "shape": list(raw.shape),
        "canonical_digest": canonical_array_digest(raw.dtype, raw.shape, raw.data),
    }


def _prepare_array_bundle(
    arrays: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if not arrays:
        raise CellEvidenceError("At least one array is required to build a cell-evidence bundle")
    coerced: dict[str, Any] = {}
    descriptors: dict[str, dict[str, Any]] = {}
    str_keys: set[str] = set()
    for raw_name in sorted(arrays):
        norm_name = _normalize_array_key(raw_name)
        if norm_name in coerced:
            raise CellEvidenceError(
                f"Duplicate array key after .npy normalization: {raw_name!r} collides with {norm_name!r}"
            )
        val_obj, desc = _build_array_descriptor(norm_name, arrays[raw_name])
        if isinstance(val_obj, StringArray):
            str_keys.add(norm_name)
        coerced[norm_name] = val_obj
        descriptors[norm_name] = desc
    _check_string_key_collisions(list(coerced.keys()), str_keys)
    return coerced, descriptors


def _store_array_bundle(
    store: ParityStore,
    arrays: Mapping[str, Any],
) -> tuple[str, dict[str, dict[str, Any]]]:
    coerced, descriptors = _prepare_array_bundle(arrays)
    npz_bytes = encode_npz(coerced)
    bundle_sha = store.put_bytes(npz_bytes)
    return bundle_sha, descriptors


def _array_tag_digest(canonical_digest: str) -> str:
    tag = ["array", canonical_digest]
    raw = json.dumps(tag, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _expected_output_digests_from_descriptors(
    descriptors: Mapping[str, Mapping[str, Any]],
) -> set[str]:
    """Pure-stdlib counterpart of ``grader_kinds.expected_output_digests`` over descriptors."""
    if not descriptors:
        return set()
    items = sorted(
        (
            (str(k), _array_tag_digest(str(meta["canonical_digest"])))
            for k, meta in descriptors.items()
        ),
        key=lambda kv: kv[0],
    )
    map_bytes = json.dumps(
        ["map", items],
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    map_digest = hashlib.sha256(map_bytes).hexdigest()
    if len(descriptors) == 1:
        only_cdig = str(next(iter(descriptors.values()))["canonical_digest"])
        return {only_cdig, _array_tag_digest(only_cdig), map_digest}
    return {map_digest}


def _check_shape_against_descriptors(
    rec_shape: Any,
    descriptors: Mapping[str, Mapping[str, Any]],
    *,
    label: str,
) -> None:
    expected_shapes = {str(k): [int(d) for d in meta["shape"]] for k, meta in descriptors.items()}
    if isinstance(rec_shape, list):
        if len(descriptors) != 1:
            raise CellEvidenceError(
                f"{label}: output shape {rec_shape} does not match stored multi-array keys "
                f"{sorted(descriptors)} (shape mismatch)"
            )
        stored_shape = next(iter(expected_shapes.values()))
        if [int(d) for d in rec_shape] != stored_shape:
            raise CellEvidenceError(
                f"{label}: output shape mismatch (compared_call shape={rec_shape} != "
                f"stored cell array shape={stored_shape})"
            )
    elif isinstance(rec_shape, Mapping):
        rec_map = {str(k): v for k, v in rec_shape.items()}
        if set(rec_map.keys()) != set(expected_shapes.keys()):
            raise CellEvidenceError(
                f"{label}: output shape mismatch (compared_call keys={sorted(rec_map)} != "
                f"stored cell array keys={sorted(expected_shapes)})"
            )
        for k, exp_s in expected_shapes.items():
            got_s = rec_map.get(k)
            if not isinstance(got_s, list) or [int(d) for d in got_s] != exp_s:
                raise CellEvidenceError(
                    f"{label}: output shape mismatch for {k!r} "
                    f"(compared_call shape={got_s} != stored cell array shape={exp_s})"
                )


def _validate_compared_call_runtime_g25(
    *,
    compared_calls: Sequence[Mapping[str, Any]],
    ours_desc: Mapping[str, Mapping[str, Any]] | None,
    ref_desc: Mapping[str, Mapping[str, Any]] | None,
    norm_per_input: Mapping[str, Mapping[str, Any]] | None,
) -> None:
    """Enforce run-time G25 digest/shape consistency before storing cell evidence (#4123)."""
    if norm_per_input is None:
        for side, desc_map in (("ours", ours_desc), ("reference", ref_desc)):
            if desc_map is None:
                continue
            expected_digests = _expected_output_digests_from_descriptors(desc_map)
            exp_shapes = {str(k): list(m["shape"]) for k, m in desc_map.items()}
            for idx, rec in enumerate(compared_calls):
                if not isinstance(rec, Mapping) or rec.get("side") != side:
                    continue
                if rec.get("outcome") != "returned":
                    continue
                label = f"Run-time G25 check failed for side {side!r} (compared_calls[{idx}])"
                if rec.get("output_shape") is not None:
                    _check_shape_against_descriptors(rec.get("output_shape"), desc_map, label=label)
                out_sha = str(rec.get("output_sha256") or "").strip()
                if out_sha not in expected_digests:
                    raise CellEvidenceError(
                        f"{label}: output digest mismatch ({out_sha!r} not in expected stored cell array "
                        f"digests {sorted(expected_digests)}; stored shapes={exp_shapes})"
                    )
        return

    for side in ("ours", "reference"):
        side_seen = any(side in entry for entry in norm_per_input.values())
        if not side_seen:
            continue
        accepted_by_input: dict[str, Mapping[str, Mapping[str, Any]]] = {}
        rejected_inputs: set[str] = set()
        all_accepted_digests: set[str] = set()
        digest_to_descs: dict[str, list[Mapping[str, Mapping[str, Any]]]] = {}
        for inp_sha, entry in norm_per_input.items():
            side_obj = entry.get(side)
            if not isinstance(side_obj, Mapping):
                continue
            if side_obj.get("status") == "accepted" and isinstance(side_obj.get("arrays"), Mapping):
                desc_map = side_obj["arrays"]
                accepted_by_input[inp_sha] = desc_map
                for exp_digest in _expected_output_digests_from_descriptors(desc_map):
                    all_accepted_digests.add(exp_digest)
                    digest_to_descs.setdefault(exp_digest, []).append(desc_map)
            else:
                rejected_inputs.add(inp_sha)

        for idx, rec in enumerate(compared_calls):
            if not isinstance(rec, Mapping) or rec.get("side") != side:
                continue
            if rec.get("outcome") != "returned":
                continue
            label = f"Run-time G25 check failed for side {side!r} (compared_calls[{idx}])"
            rec_inp = str(rec.get("input_sha256") or "").strip()
            if rec_inp in rejected_inputs:
                raise CellEvidenceError(
                    f"{label}: returned record for non-accepted input {rec_inp!r} (digest mismatch)"
                )
            if rec_inp in accepted_by_input:
                desc_map = accepted_by_input[rec_inp]
                if rec.get("output_shape") is not None:
                    _check_shape_against_descriptors(rec.get("output_shape"), desc_map, label=label)
                expected_digests = _expected_output_digests_from_descriptors(desc_map)
                out_sha = str(rec.get("output_sha256") or "").strip()
                if out_sha not in expected_digests:
                    exp_shapes = {str(k): list(m["shape"]) for k, m in desc_map.items()}
                    raise CellEvidenceError(
                        f"{label}: output digest mismatch for input {rec_inp!r} ({out_sha!r} not in "
                        f"expected {sorted(expected_digests)}; stored shapes={exp_shapes})"
                    )
            else:
                if not accepted_by_input:
                    raise CellEvidenceError(
                        f"{label}: returned record present when no per_input.{side} entries are accepted "
                        "(digest mismatch)"
                    )
                out_sha = str(rec.get("output_sha256") or "").strip()
                if out_sha not in all_accepted_digests:
                    raise CellEvidenceError(
                        f"{label}: output digest mismatch ({out_sha!r} does not match any stored "
                        f"per_input.{side} array digest)"
                    )
                if rec.get("output_shape") is not None:
                    matching_descs = digest_to_descs.get(out_sha, [])
                    last_shape_err: CellEvidenceError | None = None
                    matched_shape = False
                    for candidate_desc in matching_descs:
                        try:
                            _check_shape_against_descriptors(
                                rec.get("output_shape"), candidate_desc, label=label
                            )
                            matched_shape = True
                            break
                        except CellEvidenceError as exc:
                            last_shape_err = exc
                    if matching_descs and not matched_shape and last_shape_err is not None:
                        raise last_shape_err


def _safe_evidence_dir(store: ParityStore, record_id: str) -> Path:
    rec_seg = validate_safe_store_segment(record_id, "record_id")
    ev_root = (store.root / "evidence").resolve()
    rec_dir = (ev_root / rec_seg).resolve()
    if ev_root not in rec_dir.parents:
        raise CellEvidenceError(f"record_id escapes evidence directory: {record_id!r}")
    return rec_dir


def _safe_evidence_index_path(
    store: ParityStore, record_id: str, run_id: str, cell_id: str
) -> Path:
    rec_dir = _safe_evidence_dir(store, record_id)
    run_seg = validate_safe_store_segment(run_id, "run_id")
    cell_seg = validate_safe_store_segment(cell_id, "cell_id")
    target = (rec_dir / run_seg / f"{cell_seg}.json").resolve()
    if rec_dir not in target.parents:
        raise CellEvidenceError(
            f"Evidence path escapes record directory: {record_id!r}/{run_id!r}/{cell_id!r}"
        )
    return target


def _normalize_per_input_side(
    inp_sha: str,
    side: str,
    raw_entry: Any,
    packed_arrays: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(raw_entry, Mapping):
        raise CellEvidenceError(f"per_input[{inp_sha}].{side} must be a mapping")
    raw_status = raw_entry.get("status")
    raw_accepted = raw_entry.get("accepted")
    raw_crashed = raw_entry.get("crashed")
    if raw_status is not None:
        if raw_status not in PER_INPUT_STATUSES:
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side}.status must be one of {sorted(PER_INPUT_STATUSES)}, got {raw_status!r}"
            )
        status = str(raw_status)
        if raw_accepted is not None and bool(raw_accepted) != (status == "accepted"):
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side} accepted conflicts with status={status!r}"
            )
        if raw_crashed is not None and bool(raw_crashed) != (status == "crashed"):
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side} crashed conflicts with status={status!r}"
            )
    else:
        if not isinstance(raw_accepted, bool):
            raise CellEvidenceError(f"per_input[{inp_sha}].{side}.accepted must be a bool")
        if raw_crashed is not None and not isinstance(raw_crashed, bool):
            raise CellEvidenceError(f"per_input[{inp_sha}].{side}.crashed must be a bool")
        if raw_accepted:
            if raw_crashed:
                raise CellEvidenceError(
                    f"per_input[{inp_sha}].{side} cannot be both accepted and crashed"
                )
            status = "accepted"
        else:
            status = "crashed" if raw_crashed else "rejected"

    arrays_in = raw_entry.get("arrays")
    reason_in = raw_entry.get("reason")
    if status == "accepted":
        if raw_entry.get("refusal_code") is not None:
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side} with status='accepted' must not store 'refusal_code'"
            )
        if not isinstance(arrays_in, Mapping) or not arrays_in:
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side} with status='accepted' requires non-empty 'arrays'"
            )
        desc_map: dict[str, dict[str, Any]] = {}
        str_keys: set[str] = set()
        seen_norm: set[str] = set()
        for raw_name in sorted(arrays_in):
            norm_name = _normalize_array_key(raw_name)
            if norm_name in seen_norm:
                raise CellEvidenceError(
                    f"per_input[{inp_sha}].{side}: duplicate array key {raw_name!r} after normalization"
                )
            seen_norm.add(norm_name)
            val_obj, desc = _build_array_descriptor(
                norm_name, arrays_in[raw_name], member_prefix=inp_sha
            )
            if isinstance(val_obj, StringArray):
                str_keys.add(norm_name)
            desc_map[norm_name] = desc
            packed_arrays[f"{inp_sha}/{norm_name}"] = val_obj
        _check_string_key_collisions(
            list(desc_map.keys()), str_keys, context=f"per_input[{inp_sha}].{side}"
        )
        return {
            "status": "accepted",
            "accepted": True,
            "crashed": False,
            "arrays": desc_map,
        }

    if arrays_in is not None and (not isinstance(arrays_in, Mapping) or len(arrays_in) > 0):
        raise CellEvidenceError(
            f"per_input[{inp_sha}].{side} with status={status!r} must not store output arrays"
        )
    if not isinstance(reason_in, str) or not reason_in.strip():
        raise CellEvidenceError(
            f"per_input[{inp_sha}].{side} with status={status!r} requires a non-empty 'reason'"
        )
    out: dict[str, Any] = {
        "status": status,
        "accepted": False,
        "crashed": status == "crashed",
        "reason": reason_in.strip(),
    }
    if "refusal_code" in raw_entry and raw_entry["refusal_code"] is not None:
        rc = raw_entry["refusal_code"]
        if not isinstance(rc, str) or not rc.strip():
            raise CellEvidenceError(
                f"per_input[{inp_sha}].{side}.refusal_code must be a non-empty string"
            )
        out["refusal_code"] = rc.strip()
    return out


def write_cell_evidence(
    *,
    store: ParityStore | Path | str,
    record_id: str,
    cell_id: str,
    run_id: str,
    ours_arrays: Mapping[str, Any] | None = None,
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
    per_input: Mapping[str, Mapping[str, Any]] | None = None,
    corpus_sha256: str | None = None,
    input_shapes: Mapping[str, int] | None = None,
    weights_path: Path | str | None = None,
    _index_target_override: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Write cell arrays (`.npz`) and a validated ``cell_evidence.v1`` manifest to *store*.

    Runs purely on Python's standard library (no NumPy required). *weights_path* is the weights file
    that the port loaded: its sha256 is stored and compared with ``[implementation.weights]``.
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
    index_target = (
        _index_target_override
        if _index_target_override is not None
        else _safe_evidence_index_path(parity_store, safe_record_id, safe_run_id, safe_cell_id)
    )

    weights: dict[str, str] = {}
    if weights_path is not None:
        try:
            with open(weights_path, "rb") as fh:
                weights["weights_sha256"] = hashlib.file_digest(fh, "sha256").hexdigest()
        except OSError as exc:
            raise CellEvidenceError(f"weights_path cannot be read: {exc}") from exc
        weights["weights_path"] = path_for_record(str(weights_path))

    ours_bundle_sha: str | None = None
    ours_desc: dict[str, dict[str, Any]] | None = None
    ref_bundle_sha: str | None = None
    ref_desc: dict[str, dict[str, Any]] | None = None
    norm_per_input: dict[str, dict[str, Any]] | None = None
    packed_ours: dict[str, Any] = {}
    packed_ref: dict[str, Any] = {}
    coerced_ours: dict[str, Any] | None = None
    coerced_ref: dict[str, Any] | None = None

    if per_input is not None:
        if ours_arrays is not None or reference_arrays is not None:
            raise CellEvidenceError(
                "Cannot pass both per_input and top-level ours_arrays/reference_arrays"
            )
        if not isinstance(per_input, Mapping) or not per_input:
            raise CellEvidenceError("per_input must be a non-empty mapping keyed by input sha256")
        norm_per_input = {}
        has_ref_side: bool | None = None
        for inp_sha in sorted(per_input):
            if not isinstance(inp_sha, str) or not _HEX64_RE.match(inp_sha):
                raise CellEvidenceError(
                    f"Invalid per_input key {inp_sha!r}: must be 64 lowercase hex"
                )
            entry = per_input[inp_sha]
            if not isinstance(entry, Mapping):
                raise CellEvidenceError(f"per_input[{inp_sha}] must be a mapping")
            if "ours" not in entry:
                raise CellEvidenceError(f"per_input[{inp_sha}] missing required 'ours' side")
            norm_entry: dict[str, Any] = {
                "ours": _normalize_per_input_side(inp_sha, "ours", entry["ours"], packed_ours)
            }
            ref_present = entry.get("reference") is not None
            if has_ref_side is None:
                has_ref_side = ref_present
            elif has_ref_side != ref_present:
                raise CellEvidenceError(
                    "per_input entries must consistently include or omit 'reference' across all inputs"
                )
            if ref_present:
                norm_entry["reference"] = _normalize_per_input_side(
                    inp_sha, "reference", entry["reference"], packed_ref
                )
            if "input_shapes" in entry and entry["input_shapes"] is not None:
                norm_entry["input_shapes"] = _normalize_input_shapes(
                    entry["input_shapes"],
                    field_label=f"per_input[{inp_sha}].input_shapes",
                )
            norm_per_input[inp_sha] = norm_entry
    else:
        if ours_arrays is None:
            raise CellEvidenceError("ours_arrays is required when per_input is not provided")
        coerced_ours, ours_desc = _prepare_array_bundle(ours_arrays)
        if reference_arrays is not None:
            coerced_ref, ref_desc = _prepare_array_bundle(reference_arrays)

    # Validate compared-call presence, shape, corpus/input_shapes, and run-time G25 BEFORE any store writes (#4123).
    if not isinstance(compared_calls, list):
        raise CellEvidenceError("compared_calls must be a list of compared-call records")
    pre_manifest: dict[str, Any] = {
        "ours_arrays": ours_desc,
        "compared_calls": list(compared_calls),
    }
    if ref_desc is not None:
        pre_manifest["reference_arrays"] = ref_desc
    if norm_per_input is not None:
        pre_manifest["per_input"] = norm_per_input
    if reference_dump_sha256 is not None:
        pre_manifest["reference_dump_sha256"] = str(reference_dump_sha256)
    pre_cc_errors = compared_call_messages(pre_manifest)
    if pre_cc_errors:
        raise CellEvidenceError("Invalid cell_evidence.v1 manifest: " + "; ".join(pre_cc_errors))
    norm_top_input_shapes: dict[str, int] | None = None
    if input_shapes is not None:
        norm_top_input_shapes = _normalize_input_shapes(input_shapes, field_label="input_shapes")
    if corpus_sha256 is not None and norm_per_input is not None:
        if not _HEX64_RE.match(corpus_sha256):
            raise CellEvidenceError(
                f"Invalid cell_evidence.v1 manifest: invalid corpus_sha256: {corpus_sha256!r}"
            )
        try:
            corpus_set = set(load_corpus_list(parity_store, corpus_sha256))
        except CorpusError as exc:
            raise CellEvidenceError(
                f"Invalid cell_evidence.v1 manifest: failed to load corpus_sha256 {corpus_sha256}: {exc}"
            ) from exc
        bad_corpus_inputs = [inp for inp in norm_per_input if inp not in corpus_set]
        if bad_corpus_inputs:
            raise CellEvidenceError(
                "Invalid cell_evidence.v1 manifest: "
                + "; ".join(
                    f"per_input contains input {inp} outside declared corpus_sha256 {corpus_sha256}"
                    for inp in bad_corpus_inputs
                )
            )
    _validate_compared_call_runtime_g25(
        compared_calls=compared_calls,
        ours_desc=ours_desc,
        ref_desc=ref_desc,
        norm_per_input=norm_per_input,
    )

    if per_input is not None:
        if packed_ours:
            ours_bundle_sha = parity_store.put_bytes(encode_npz(packed_ours))
        if packed_ref:
            ref_bundle_sha = parity_store.put_bytes(encode_npz(packed_ref))
    else:
        if coerced_ours is not None:
            ours_bundle_sha = parity_store.put_bytes(encode_npz(coerced_ours))
        if coerced_ref is not None:
            ref_bundle_sha = parity_store.put_bytes(encode_npz(coerced_ref))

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
        "adapter": dict(adapter)
        if adapter is not None
        else {"name": "bathos.stdlib", "version": "1.0.0"},
        "created_at": datetime.now(UTC).isoformat(),
    }
    if norm_per_input is not None:
        manifest["per_input"] = norm_per_input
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
    if norm_top_input_shapes is not None:
        manifest["input_shapes"] = norm_top_input_shapes
    manifest.update(weights)

    errors = validate_cell_evidence(manifest, store=parity_store, corpus_sha256=corpus_sha256)
    if errors:
        raise CellEvidenceError("Invalid cell_evidence.v1 manifest: " + "; ".join(errors))

    manifest_bytes = (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode("utf-8")
    manifest_sha = parity_store.put_bytes(manifest_bytes)

    atomic_write_json(index_target, {"manifest_sha256": manifest_sha, **manifest})
    ev_stores_log = os.environ.get("BTH_EVIDENCE_STORES_PATH", "").strip()
    if ev_stores_log:
        with contextlib.suppress(OSError), open(ev_stores_log, "a", encoding="utf-8") as fh:
            fh.write(f"{parity_store.root.resolve()}\n")
    return manifest_sha, manifest


def _validate_single_descriptor(
    arr_name: str,
    meta: Any,
    *,
    field_label: str,
    member_prefix: str = "",
    errors: list[str],
) -> tuple[str | None, list[str]]:
    """Validate one array descriptor and return ``(dtype_norm, expected_npz_keys_without_npy)``."""
    pref = f"{member_prefix}/" if member_prefix else ""
    if not isinstance(arr_name, str) or not arr_name.strip():
        errors.append(f"{field_label} contains empty array name {arr_name!r}")
        return None, []
    if "\x00" in arr_name or "/" in arr_name or "\\" in arr_name or ".." in arr_name:
        errors.append(f"{field_label}.{arr_name} contains forbidden path characters")
    if not isinstance(meta, Mapping):
        errors.append(f"{field_label}.{arr_name} must be a mapping")
        return None, []

    cdig = meta.get("canonical_digest")
    if not isinstance(cdig, str) or not _HEX64_RE.match(cdig):
        errors.append(f"{field_label}.{arr_name}.canonical_digest must be a 64-hex string")

    dtype_val = meta.get("dtype")
    norm_dt: str | None = None
    if not isinstance(dtype_val, str) or not dtype_val.strip():
        errors.append(f"{field_label}.{arr_name}.dtype must be a non-empty string")
    elif dtype_val == STRING_DTYPE:
        norm_dt = STRING_DTYPE
    else:
        try:
            norm_dt = normalize_dtype_str(dtype_val)
        except ValueError as exc:
            errors.append(f"{field_label}.{arr_name}.dtype invalid: {exc}")

    shape_val = meta.get("shape")
    if (
        not isinstance(shape_val, Sequence)
        or isinstance(shape_val, (str, bytes))
        or any(isinstance(d, bool) or not isinstance(d, int) or d < 0 for d in shape_val)
    ):
        errors.append(f"{field_label}.{arr_name}.shape must be a list of non-negative integers")

    if norm_dt == STRING_DTYPE:
        if arr_name.endswith(".offsets") or arr_name.endswith(".utf8"):
            errors.append(
                f"{field_label}.{arr_name}: str.utf8 key must not end with '.offsets' or '.utf8'"
            )
        expected_mnames = [f"{pref}{arr_name}.offsets.npy", f"{pref}{arr_name}.utf8.npy"]
        mnames = meta.get("member_names")
        if (
            not isinstance(mnames, Sequence)
            or isinstance(mnames, (str, bytes))
            or list(mnames) != expected_mnames
        ):
            errors.append(
                f"{field_label}.{arr_name}.member_names mismatch: expected {expected_mnames!r}, got {mnames!r}"
            )
        return STRING_DTYPE, [f"{pref}{arr_name}.offsets", f"{pref}{arr_name}.utf8"]

    mname = meta.get("member_name")
    expected_mname = f"{pref}{arr_name}.npy"
    if not isinstance(mname, str) or not mname.strip():
        errors.append(f"{field_label}.{arr_name}.member_name must be a non-empty string")
    elif mname != expected_mname:
        errors.append(
            f"{field_label}.{arr_name}.member_name mismatch: expected {expected_mname!r}, got {mname!r}"
        )
    return norm_dt, [f"{pref}{arr_name}"]


def _verify_descriptor_against_decoded(
    arr_name: str,
    meta: Mapping[str, Any],
    decoded: Mapping[str, RawArray],
    *,
    field_label: str,
    member_prefix: str = "",
    errors: list[str],
) -> None:
    pref = f"{member_prefix}/" if member_prefix else ""
    dtype_val = meta.get("dtype")
    shape_val = meta.get("shape")
    shape_seq = (
        [int(d) for d in shape_val]
        if isinstance(shape_val, Sequence) and not isinstance(shape_val, (str, bytes))
        else None
    )
    if dtype_val == STRING_DTYPE:
        off_k = f"{pref}{arr_name}.offsets"
        utf_k = f"{pref}{arr_name}.utf8"
        if off_k not in decoded or utf_k not in decoded:
            errors.append(f"{field_label}.{arr_name} missing .offsets/.utf8 member in .npz bundle")
            return
        try:
            str_arr = decode_string_from_members(decoded, f"{pref}{arr_name}", shape=shape_seq)
        except Exception as exc:
            errors.append(f"{field_label}.{arr_name} str.utf8 decode failed: {exc}")
            return
        recomputed = str_arr.canonical_digest()
        if recomputed != meta.get("canonical_digest"):
            errors.append(
                f"{field_label}.{arr_name} digest mismatch: manifest={meta.get('canonical_digest')}, computed={recomputed}"
            )
        return

    member_key = f"{pref}{arr_name}"
    if member_key not in decoded:
        errors.append(f"{field_label}.{arr_name} missing from .npz bundle")
        return
    raw = decoded[member_key]
    norm_meta_dt: str | None = None
    if isinstance(dtype_val, str):
        try:
            norm_meta_dt = normalize_dtype_str(dtype_val)
        except ValueError:
            norm_meta_dt = None

    if norm_meta_dt == BF16_DTYPE:
        if raw.dtype != RAW_VOID_BF16_DTYPE:
            errors.append(
                f"{field_label}.{arr_name} dtype mismatch: manifest={dtype_val!r}, "
                f"bundle={raw.dtype!r} (expected {RAW_VOID_BF16_DTYPE!r})"
            )
            return
        recomputed = canonical_array_digest(BF16_DTYPE, raw.shape, raw.data)
    elif raw.dtype == RAW_VOID_BF16_DTYPE:
        errors.append(
            f"{field_label}.{arr_name} dtype mismatch: manifest={dtype_val!r}, "
            f"bundle={raw.dtype!r} (raw {RAW_VOID_BF16_DTYPE!r} only permitted for {BF16_DTYPE!r})"
        )
        return
    else:
        recomputed = canonical_array_digest(raw.dtype, raw.shape, raw.data)
        if norm_meta_dt is not None and norm_meta_dt != raw.dtype:
            errors.append(
                f"{field_label}.{arr_name} dtype mismatch: manifest={dtype_val!r}, bundle={raw.dtype!r}"
            )
    if recomputed != meta.get("canonical_digest"):
        errors.append(
            f"{field_label}.{arr_name} digest mismatch: manifest={meta.get('canonical_digest')}, computed={recomputed}"
        )
    if shape_seq is not None and list(raw.shape) != shape_seq:
        errors.append(
            f"{field_label}.{arr_name} shape mismatch: manifest={shape_seq}, bundle={list(raw.shape)}"
        )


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
    expected_npz_keys: set[str] = set()
    str_keys: set[str] = set()
    for arr_name, meta in arrays_map.items():
        norm_dt, npz_keys = _validate_single_descriptor(
            str(arr_name) if isinstance(arr_name, str) else "",
            meta,
            field_label=field_label,
            errors=errors,
        )
        if norm_dt == STRING_DTYPE and isinstance(arr_name, str):
            str_keys.add(arr_name)
        for k in npz_keys:
            expected_npz_keys.add(k)
    try:
        _check_string_key_collisions([str(k) for k in arrays_map], str_keys, context=field_label)
    except CellEvidenceError as exc:
        errors.append(str(exc))

    if store is not None and isinstance(bundle_sha, str) and _HEX64_RE.match(bundle_sha):
        try:
            npz_bytes = store.get_bytes(bundle_sha)
            decoded = decode_npz(npz_bytes)
        except Exception as exc:
            errors.append(f"failed to load {field_label} bundle {bundle_sha}: {exc}")
            return
        extra_members = sorted(set(decoded.keys()) - expected_npz_keys)
        if extra_members:
            errors.append(
                f"{field_label} bundle {bundle_sha} contains undeclared member(s): {extra_members}"
            )
        for arr_name, meta in arrays_map.items():
            if not isinstance(meta, Mapping) or not isinstance(arr_name, str):
                continue
            _verify_descriptor_against_decoded(
                arr_name,
                meta,
                decoded,
                field_label=field_label,
                errors=errors,
            )


def _validate_per_input_records(
    per_input: Any,
    *,
    ours_bundle: Any,
    ref_bundle: Any,
    store: ParityStore | None,
    corpus_sha256: str | None,
    errors: list[str],
) -> None:
    if not isinstance(per_input, Mapping) or not per_input:
        errors.append("per_input must be a non-empty mapping when present")
        return

    corpus_set: set[str] | None = None
    if corpus_sha256 is not None:
        if not _HEX64_RE.match(corpus_sha256):
            errors.append(f"invalid corpus_sha256: {corpus_sha256!r}")
        elif store is not None:
            try:
                corpus_set = set(load_corpus_list(store, corpus_sha256))
            except CorpusError as exc:
                errors.append(f"failed to load corpus_sha256 {corpus_sha256}: {exc}")

    expected_keys_by_side: dict[str, set[str]] = {"ours": set(), "reference": set()}
    accepted_descriptors: dict[str, list[tuple[str, str, Mapping[str, Any]]]] = {
        "ours": [],
        "reference": [],
    }
    saw_ref_values: list[bool] = []

    for inp_sha, entry in per_input.items():
        if not isinstance(inp_sha, str) or not _HEX64_RE.match(inp_sha):
            errors.append(f"per_input key {inp_sha!r} must be a 64-hex sha256 string")
            continue
        if corpus_set is not None and inp_sha not in corpus_set:
            errors.append(
                f"per_input contains input {inp_sha} outside declared corpus_sha256 {corpus_sha256}"
            )
        if not isinstance(entry, Mapping):
            errors.append(f"per_input[{inp_sha}] must be a mapping")
            continue
        if "ours" not in entry:
            errors.append(f"per_input[{inp_sha}] missing 'ours'")
        if "input_shapes" in entry:
            _validate_input_shapes_mapping(
                entry["input_shapes"],
                field_label=f"per_input[{inp_sha}].input_shapes",
                errors=errors,
            )
        has_ref = entry.get("reference") is not None
        saw_ref_values.append(has_ref)

        for side in ("ours", "reference"):
            side_obj = entry.get(side)
            if side_obj is None:
                continue
            label = f"per_input[{inp_sha}].{side}"
            if not isinstance(side_obj, Mapping):
                errors.append(f"{label} must be a mapping")
                continue
            status = side_obj.get("status")
            accepted = side_obj.get("accepted")
            crashed = side_obj.get("crashed")
            if status not in PER_INPUT_STATUSES:
                errors.append(
                    f"{label}.status must be one of {sorted(PER_INPUT_STATUSES)}, got {status!r}"
                )
                continue
            if not isinstance(accepted, bool) or accepted != (status == "accepted"):
                errors.append(f"{label}.accepted conflicts with status={status!r}")
            if not isinstance(crashed, bool) or crashed != (status == "crashed"):
                errors.append(f"{label}.crashed conflicts with status={status!r}")
            arrays_map = side_obj.get("arrays")
            if status == "accepted":
                if side_obj.get("refusal_code") is not None:
                    errors.append(f"{label}.refusal_code must be absent when status='accepted'")
                if not isinstance(arrays_map, Mapping) or not arrays_map:
                    errors.append(f"{label}.arrays must be a non-empty mapping when accepted")
                    continue
                str_keys: set[str] = set()
                for arr_name, meta in arrays_map.items():
                    if not isinstance(arr_name, str):
                        errors.append(f"{label}.arrays keys must be strings")
                        continue
                    norm_dt, npz_keys = _validate_single_descriptor(
                        arr_name,
                        meta,
                        field_label=f"{label}.arrays",
                        member_prefix=inp_sha,
                        errors=errors,
                    )
                    if norm_dt == STRING_DTYPE:
                        str_keys.add(arr_name)
                    expected_keys_by_side[side].update(npz_keys)
                    if isinstance(meta, Mapping):
                        accepted_descriptors[side].append((inp_sha, arr_name, meta))
                try:
                    _check_string_key_collisions(
                        [str(k) for k in arrays_map], str_keys, context=label
                    )
                except CellEvidenceError as exc:
                    errors.append(str(exc))
            else:
                if arrays_map is not None:
                    errors.append(f"{label}.arrays must be absent when status={status!r}")
                reason = side_obj.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    errors.append(
                        f"{label}.reason must be a non-empty string when status={status!r}"
                    )
                if "refusal_code" in side_obj and side_obj["refusal_code"] is not None:
                    rc = side_obj["refusal_code"]
                    if not isinstance(rc, str) or not rc.strip():
                        errors.append(
                            f"{label}.refusal_code must be a non-empty string when present"
                        )

    if len(set(saw_ref_values)) > 1:
        errors.append("per_input entries must consistently include or omit 'reference'")

    for side, bundle_sha in (("ours", ours_bundle), ("reference", ref_bundle)):
        exp_keys = expected_keys_by_side[side]
        bundle_label = "ours_bundle_sha256" if side == "ours" else "reference_bundle_sha256"
        if not exp_keys:
            if bundle_sha is not None:
                errors.append(
                    f"{bundle_label} must be null when all {side} per_input entries failed/rejected"
                )
            continue
        if not isinstance(bundle_sha, str) or not _HEX64_RE.match(bundle_sha):
            errors.append(
                f"missing or invalid '{bundle_label}' for accepted {side} per_input arrays"
            )
            continue
        if store is not None:
            try:
                decoded = decode_npz(store.get_bytes(bundle_sha))
            except Exception as exc:
                errors.append(f"failed to load {side} per_input bundle {bundle_sha}: {exc}")
                continue
            extra = sorted(set(decoded.keys()) - exp_keys)
            if extra:
                errors.append(
                    f"{side} per_input bundle {bundle_sha} has undeclared member(s): {extra}"
                )
            for inp_sha, arr_name, meta in accepted_descriptors[side]:
                _verify_descriptor_against_decoded(
                    arr_name,
                    meta,
                    decoded,
                    field_label=f"per_input[{inp_sha}].{side}.arrays",
                    member_prefix=inp_sha,
                    errors=errors,
                )


def validate_cell_evidence(
    manifest: Mapping[str, Any],
    *,
    store: ParityStore | None = None,
    corpus_sha256: str | None = None,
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
            if (
                not isinstance(digests, Sequence)
                or isinstance(digests, (str, bytes))
                or not digests
            ):
                errors.append(f"input_sha256.{side} must be a non-empty list of sha256 digests")
            else:
                for d in digests:
                    if not isinstance(d, str) or not _HEX64_RE.match(d):
                        errors.append(f"invalid sha256 digest in input_sha256.{side}: {d!r}")

    ours_bundle = manifest.get("ours_bundle_sha256")
    ours_arrays = manifest.get("ours_arrays")
    ref_bundle = manifest.get("reference_bundle_sha256")
    ref_arrays = manifest.get("reference_arrays")
    per_input = manifest.get("per_input")

    if per_input is not None:
        if ours_arrays is not None or ref_arrays is not None:
            errors.append("ours_arrays/reference_arrays must be null when per_input is present")
        _validate_per_input_records(
            per_input,
            ours_bundle=ours_bundle,
            ref_bundle=ref_bundle,
            store=store,
            corpus_sha256=corpus_sha256,
            errors=errors,
        )
    else:
        if not isinstance(ours_bundle, str) or not _HEX64_RE.match(ours_bundle):
            errors.append("missing or invalid 'ours_bundle_sha256'")
        _validate_array_descriptors(
            ours_arrays,
            field_label="ours_arrays",
            bundle_sha=ours_bundle,
            store=store,
            errors=errors,
        )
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
    if ev_level is not None and (
        not isinstance(ev_level, str) or ev_level not in VALID_EVIDENCE_LEVELS
    ):
        errors.append(
            f"invalid 'evidence_level': {ev_level!r} (expected one of {sorted(VALID_EVIDENCE_LEVELS)})"
        )

    if "input_shapes" in manifest:
        _validate_input_shapes_mapping(
            manifest["input_shapes"],
            field_label="input_shapes",
            errors=errors,
        )

    _validate_compared_calls(manifest, errors)
    _validate_witnesses(manifest, errors)
    return errors


def _validate_input_shapes_mapping(
    raw_shapes: Any,
    *,
    field_label: str,
    errors: list[str],
) -> dict[str, int] | None:
    if not isinstance(raw_shapes, Mapping) or not raw_shapes:
        errors.append(
            f"{field_label} must be a non-empty mapping of dimension name to non-negative int"
        )
        return None
    norm: dict[str, int] = {}
    ok = True
    for raw_dim, raw_val in raw_shapes.items():
        if not isinstance(raw_dim, str) or not raw_dim.strip():
            errors.append(f"{field_label} contains empty dimension name {raw_dim!r}")
            ok = False
            continue
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 0:
            errors.append(
                f"{field_label}[{raw_dim!r}] must be a non-negative int (not bool), got {raw_val!r}"
            )
            ok = False
            continue
        norm[raw_dim] = raw_val
    return dict(sorted(norm.items())) if ok else None


def _normalize_input_shapes(raw_shapes: Any, *, field_label: str) -> dict[str, int]:
    errors: list[str] = []
    norm = _validate_input_shapes_mapping(raw_shapes, field_label=field_label, errors=errors)
    if errors or norm is None:
        raise CellEvidenceError("; ".join(errors))
    return norm


def _validate_witnesses(manifest: Mapping[str, Any], errors: list[str]) -> None:
    """Validate optional ``witnesses`` (reference_checkout, reference_release, c_np, rng_streams, g24_dispatch) when present."""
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
                errors.append(
                    "witnesses.reference_checkout.commit must be a non-empty string or null"
                )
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
            for sha_key in (
                "wheel_sha256",
                "entry_file_sha256",
                "record_entry_sha256",
                "executable_sha256",
            ):
                val = rr.get(sha_key)
                if val is not None and (not isinstance(val, str) or not _HEX64_RE.match(val)):
                    errors.append(
                        f"witnesses.reference_release.{sha_key} must be 64 lowercase hex or null"
                    )

    c_np = witnesses.get("c_np")
    if c_np is not None:
        if not isinstance(c_np, Mapping):
            errors.append("witnesses.c_np must be a mapping")
        else:
            status = c_np.get("status")
            if status not in ("passed", "c_np_within_repro_floor", "inconclusive", "failed"):
                errors.append(
                    "witnesses.c_np.status must be one of 'passed', 'c_np_within_repro_floor', 'inconclusive', 'failed'"
                )
            if not isinstance(c_np.get("passed"), bool):
                errors.append("witnesses.c_np.passed must be a boolean")
            for sha_key in (
                "off_1_sha256",
                "off_2_sha256",
                "on_sha256",
                "capture_off_1_sha256",
                "capture_off_2_sha256",
                "capture_on_sha256",
            ):
                val = c_np.get(sha_key)
                if val is not None and (not isinstance(val, str) or not _HEX64_RE.match(val)):
                    errors.append(f"witnesses.c_np.{sha_key} must be 64 lowercase hex or null")
            for bool_key in (
                "off_bitwise_equal",
                "on_matches_off",
                "bitwise_reproducible",
                "c_np_within_repro_floor",
                "has_repro_floor",
            ):
                if bool_key in c_np and not isinstance(c_np[bool_key], bool):
                    errors.append(f"witnesses.c_np.{bool_key} must be a boolean")
            for str_key in ("repro_floor_status", "reason"):
                if (
                    str_key in c_np
                    and c_np[str_key] is not None
                    and not isinstance(c_np[str_key], str)
                ):
                    errors.append(f"witnesses.c_np.{str_key} must be a string or null")
            if "missing_components" in c_np and c_np["missing_components"] is not None:
                mc = c_np["missing_components"]
                if (
                    not isinstance(mc, Sequence)
                    or isinstance(mc, (str, bytes))
                    or any(not isinstance(item, str) for item in mc)
                ):
                    errors.append("witnesses.c_np.missing_components must be a list of strings")

    rng_s = witnesses.get("rng_streams")
    if rng_s is not None:
        if not isinstance(rng_s, Mapping):
            errors.append("witnesses.rng_streams must be a mapping")
        else:
            if not isinstance(rng_s.get("passed"), bool):
                errors.append("witnesses.rng_streams.passed must be a boolean")
            if rng_s.get("status") not in ("pass", "fail"):
                errors.append("witnesses.rng_streams.status must be 'pass' or 'fail'")
            if (
                "reason" in rng_s
                and rng_s["reason"] is not None
                and not isinstance(rng_s["reason"], str)
            ):
                errors.append("witnesses.rng_streams.reason must be a string or null")
            sites = rng_s.get("sites")
            if sites is not None:
                if not isinstance(sites, Sequence) or isinstance(sites, (str, bytes)):
                    errors.append("witnesses.rng_streams.sites must be a list")
                else:
                    for idx, site in enumerate(sites):
                        if not isinstance(site, Mapping):
                            errors.append(f"witnesses.rng_streams.sites[{idx}] must be a mapping")
                            continue
                        sid = site.get("site_id")
                        if not isinstance(sid, str) or not sid.strip():
                            errors.append(
                                f"witnesses.rng_streams.sites[{idx}].site_id must be a non-empty string"
                            )
                        for int_k in ("cursor", "length"):
                            iv = site.get(int_k)
                            if isinstance(iv, bool) or not isinstance(iv, int) or iv < 0:
                                errors.append(
                                    f"witnesses.rng_streams.sites[{idx}].{int_k} must be a non-negative integer"
                                )
                        if "overflow" in site and not isinstance(site["overflow"], bool):
                            errors.append(
                                f"witnesses.rng_streams.sites[{idx}].overflow must be a boolean"
                            )
                        if "status" in site and site["status"] not in ("ok", "unused", "exhausted"):
                            errors.append(
                                f"witnesses.rng_streams.sites[{idx}].status must be 'ok', 'unused', or 'exhausted'"
                            )
            crng = rng_s.get("c_rng0")
            if crng is not None:
                if not isinstance(crng, Mapping):
                    errors.append("witnesses.rng_streams.c_rng0 must be a mapping")
                else:
                    if not isinstance(crng.get("passed"), bool):
                        errors.append("witnesses.rng_streams.c_rng0.passed must be a boolean")
                    if (
                        "reason" in crng
                        and crng["reason"] is not None
                        and not isinstance(crng["reason"], str)
                    ):
                        errors.append(
                            "witnesses.rng_streams.c_rng0.reason must be a string or null"
                        )
                    for list_k in ("random_primitives", "generator_constructions"):
                        if list_k in crng and crng[list_k] is not None:
                            lv = crng[list_k]
                            if (
                                not isinstance(lv, Sequence)
                                or isinstance(lv, (str, bytes))
                                or any(not isinstance(item, str) for item in lv)
                            ):
                                errors.append(
                                    f"witnesses.rng_streams.c_rng0.{list_k} must be a list of strings"
                                )

    g24 = witnesses.get("g24_dispatch")
    if g24 is not None:
        if not isinstance(g24, Mapping):
            errors.append("witnesses.g24_dispatch must be a mapping")
        else:
            for int_k in ("dispatch_count", "raw_entry_calls", "reference_calls_during_ours"):
                if int_k in g24 or int_k == "dispatch_count":
                    iv = g24.get(int_k)
                    if isinstance(iv, bool) or not isinstance(iv, int) or iv < 0:
                        errors.append(
                            f"witnesses.g24_dispatch.{int_k} must be a non-negative integer"
                        )
            for bool_k in ("delegated_to_reference", "passed"):
                if (bool_k in g24 or bool_k == "passed") and not isinstance(g24.get(bool_k), bool):
                    errors.append(f"witnesses.g24_dispatch.{bool_k} must be a boolean")
            for str_k in ("reason", "declared_impl", "kind"):
                if str_k in g24 and g24[str_k] is not None and not isinstance(g24[str_k], str):
                    errors.append(f"witnesses.g24_dispatch.{str_k} must be a string or null")
            for opt_bool in ("marker_present_in_lowering", "code_keys_differ"):
                if (
                    opt_bool in g24
                    and g24[opt_bool] is not None
                    and not isinstance(g24[opt_bool], bool)
                ):
                    errors.append(f"witnesses.g24_dispatch.{opt_bool} must be a boolean or null")
            for ck_k in ("ours_code_key", "reference_code_key"):
                if (
                    ck_k in g24
                    and g24[ck_k] is not None
                    and not isinstance(g24[ck_k], (Mapping, str))
                ):
                    errors.append(
                        f"witnesses.g24_dispatch.{ck_k} must be a mapping, string, or null"
                    )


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
            problems.append(
                f"{where}.entry.file_sha256 must be 64 lowercase hex or failed:<reason>"
            )
    inp = rec.get("input_sha256")
    if not (isinstance(inp, str) and (_HEX64_RE.match(inp) or _is_failed(inp))):
        problems.append(f"{where}.input_sha256 must be 64 lowercase hex or failed:<reason>")
    outcome = rec.get("outcome")
    if outcome not in _OUTCOMES and not _is_failed(outcome):
        problems.append(f"{where}.outcome must be one of {list(_OUTCOMES)} or failed:<reason>")
    out_sha = rec.get("output_sha256")
    if outcome == "returned":
        if not (isinstance(out_sha, str) and (_HEX64_RE.match(out_sha) or _is_failed(out_sha))):
            problems.append(
                f"{where}.output_sha256 must be 64 lowercase hex or failed:<reason> when returned"
            )
    elif out_sha is not None and not _is_failed(out_sha):
        problems.append(f"{where}.output_sha256 must be null unless the recorder failed")
    if "exit_status" in rec and rec["exit_status"] is not None:
        es = rec["exit_status"]
        if isinstance(es, bool) or not isinstance(es, int):
            problems.append(f"{where}.exit_status must be an integer or null")
        elif outcome == "returned" and es != 0:
            problems.append(f"{where}.exit_status must be 0 when outcome=='returned'")
        elif outcome == "raised" and es == 0:
            problems.append(f"{where}.exit_status must be non-zero when outcome=='raised'")
    count = rec.get("call_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        problems.append(f"{where}.call_count must be an integer >= 1")
    pid = rec.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        problems.append(f"{where}.pid must be a positive integer")
    return problems


def _running_sides(manifest: Mapping[str, Any]) -> list[str]:
    running = ["ours"]
    if (
        manifest.get("reference_arrays") is not None
        or manifest.get("reference_bundle_sha256") is not None
    ):
        running.append("reference")
    else:
        per_input = manifest.get("per_input")
        if isinstance(per_input, Mapping) and any(
            isinstance(entry, Mapping) and entry.get("reference") is not None
            for entry in per_input.values()
        ):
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
        return {
            "predates": False,
            "malformed": ["compared_calls must be a list of records"],
            "not_invoked": [],
        }
    malformed: list[str] = []
    for index, rec in enumerate(records):
        malformed.extend(_record_shape_errors(index, rec))
    not_invoked = [
        side
        for side in _running_sides(manifest)
        if not any(
            isinstance(r, Mapping)
            and r.get("side") == side
            and r.get("outcome") in _INVOKING_OUTCOMES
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
    manifests.sort(
        key=lambda m: (
            str(m.get("created_at", "")),
            str(m.get("run_id", "")),
            str(m.get("cell_id", "")),
        )
    )
    return manifests
