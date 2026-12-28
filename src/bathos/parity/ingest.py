"""Ingest standalone cisternal-core parity bundles into a bathos ParityStore (WP32)."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import tomllib
import zipfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import tomlkit
from cisternal_core.pack import UnitPackRefused, read_unit_member, verify_unit_pack

from bathos.parity.code_origin import CODE_RUN_SCHEMA
from bathos.parity.evidence import (
    load_cell_evidence_for_record,
    write_cell_evidence,
)
from bathos.parity.grader_kinds import expected_output_digests
from bathos.parity.judgement import (
    append_judgement,
    parse_judgement,
    read_judgements,
)
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    append_entry,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
)
from bathos.parity.npy_stdlib import (
    StringArray,
    canonical_array_digest,
    decode_npy,
    decode_npz,
)
from bathos.parity.receipts import (
    RECEIPTS_DIR,
    read_receipts,
    receipt_run_ids,
    receipts_by_run,
)
from bathos.parity.schema import (
    canonical_json,
    compute_cell_id,
    validate_cell_evidence_schema_layer,
    validate_declaration_schema_layer,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    atomic_write_json,
    require_parity_store,
    validate_safe_store_segment,
)

logger = logging.getLogger(__name__)

FORBIDDEN_BUNDLE_RESULT_KEYS = frozenset(
    {
        "achieved_kinds",
        "achieved_kind",
        "cell_verdicts",
        "verdicts",
        "metric_values",
        "metric_value",
        "result",
        "badge",
    }
)


class ParityIngestError(ValueError):
    """Raised when ingesting a standalone parity bundle fails verification."""


class ParitySchemaDisagreementError(ParityIngestError):
    """Raised when runner and bathos schema-layer validators produce different verdicts."""


def _aware_dt(raw: str | datetime) -> datetime:
    dt = (
        raw
        if isinstance(raw, datetime)
        else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    )
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _strip_none_for_toml(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _strip_none_for_toml(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_strip_none_for_toml(v) for v in value if v is not None]
    return value


def _locate_bundle_dir(bundle_path: Path | str) -> Path:
    root = Path(bundle_path).resolve()
    if (root / "unit.json").is_file() or (root / "members.idx.json").is_file():
        return root
    sub = root / "bundle"
    if (sub / "unit.json").is_file() or (sub / "members.idx.json").is_file():
        return sub
    raise ParityIngestError(f"Not a packed cisternal-core bundle directory: {root}")


def _check_no_forbidden_bundle_keys(obj: Any, path: str = "$") -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k in FORBIDDEN_BUNDLE_RESULT_KEYS:
                raise ParityIngestError(
                    f"Bundle contains forbidden computed result field {k!r} at {path}.{k}"
                )
            _check_no_forbidden_bundle_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_no_forbidden_bundle_keys(item, f"{path}[{idx}]")


def _verify_schema_layer_agreement(
    *,
    label: str,
    runner_verdict: Mapping[str, Any] | None,
    bathos_issues: list[Any],
) -> None:
    if not isinstance(runner_verdict, Mapping) or "valid" not in runner_verdict:
        raise ParityIngestError(f"Bundle schema_validation missing runner verdict for {label!r}")
    runner_valid = bool(runner_verdict["valid"])
    runner_errs = runner_verdict.get("errors") or []
    bathos_valid = len(bathos_issues) == 0

    r_text = (
        "valid"
        if runner_valid
        else f"invalid ({'; '.join(str(e.get('message', e)) for e in runner_errs[:3]) or 'unspecified'})"
    )
    b_text = (
        "valid"
        if bathos_valid
        else f"invalid ({'; '.join(f'{i.path}: {i.message}' for i in bathos_issues[:3])})"
    )

    if runner_valid != bathos_valid:
        raise ParitySchemaDisagreementError(
            f"Schema-layer validator disagreement on {label}: "
            f"runner verdict={r_text}; bathos verdict={b_text}"
        )
    if not bathos_valid:
        raise ParityIngestError(
            f"Schema-layer validation failed for {label} (runner={r_text}; bathos={b_text})"
        )


def _decoded_to_evidence_value(arr: Any) -> Any:
    if (
        hasattr(arr, "data")
        and hasattr(arr, "dtype")
        and hasattr(arr, "shape")
        and isinstance(arr.dtype, str)
    ):
        return np.frombuffer(arr.data, dtype=np.dtype(arr.dtype)).reshape(arr.shape).copy()
    return arr


def _recomputed_array_digest(arr: Any) -> str:
    if isinstance(arr, StringArray):
        return arr.canonical_digest()
    if (
        hasattr(arr, "data")
        and hasattr(arr, "dtype")
        and hasattr(arr, "shape")
        and isinstance(arr.dtype, str)
    ):
        return canonical_array_digest(arr.dtype, arr.shape, arr.data)
    if hasattr(arr, "raw_bytes") and hasattr(arr, "dtype") and hasattr(arr, "shape"):
        return canonical_array_digest(str(arr.dtype), arr.shape, arr.raw_bytes)
    return canonical_array_digest(arr.dtype.str, arr.shape, arr.tobytes())


def _decode_and_verify_side_containers(
    *,
    bundle_dir: Path,
    side_prefix: str,
    expected_bundle_sha: str | None,
    expected_arrays_meta: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not expected_arrays_meta:
        return {}
    npz_rel = f"{side_prefix}/outputs.npz"
    npz_bytes = read_unit_member(bundle_dir, npz_rel)
    actual_npz_sha = hashlib.sha256(npz_bytes).hexdigest()
    if expected_bundle_sha and actual_npz_sha != expected_bundle_sha:
        raise ParityIngestError(
            f"{npz_rel} sha256 mismatch: expected {expected_bundle_sha}, got {actual_npz_sha}"
        )
    npz_arrays = decode_npz(npz_bytes)

    # Also verify member .npy files directly inside the zip archive.
    with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
        zip_members = set(zf.namelist())

    verified_arrays: dict[str, Any] = {}
    for name, meta in expected_arrays_meta.items():
        claimed = str(meta.get("canonical_digest") or "")
        if name in npz_arrays:
            arr = npz_arrays[name]
        elif f"{name}.offsets" in npz_arrays and f"{name}.utf8" in npz_arrays:
            off_raw = npz_arrays[f"{name}.offsets"]
            utf_raw = npz_arrays[f"{name}.utf8"]
            arr = StringArray.from_parts(
                (off_raw.dtype, off_raw.shape, off_raw.data),
                (utf_raw.dtype, utf_raw.shape, utf_raw.data),
                shape=meta.get("shape"),
            )
        else:
            raise ParityIngestError(f"Array {name!r} missing from {npz_rel}")

        recomputed = _recomputed_array_digest(arr)
        if recomputed != claimed:
            raise ParityIngestError(
                f"Canonical digest mismatch for {side_prefix}/{name}: "
                f"bundle claimed {claimed}, recomputed {recomputed}"
            )
        npy_member = f"{name}.npy"
        if npy_member in zip_members and not isinstance(arr, StringArray):
            npy_rel = f"{side_prefix}/{npy_member}"
            npy_bytes = read_unit_member(bundle_dir, npy_rel)
            npy_arr = decode_npy(npy_bytes)
            npy_recomputed = _recomputed_array_digest(npy_arr)
            if npy_recomputed != claimed:
                raise ParityIngestError(
                    f"Canonical digest mismatch between {npy_rel} ({npy_recomputed}) "
                    f"and {npz_rel} ({claimed})"
                )
        verified_arrays[name] = arr
    return verified_arrays


def _declaration_entries_by_sha(store_root: Path, record_id: str) -> dict[str, ParityLedgerEntry]:
    out: dict[str, ParityLedgerEntry] = {}
    for entry in read_entries(store_root):
        if (
            entry.kind == KIND_DECLARATION
            and entry.record_id == record_id
            and entry.declaration_sha256
            and entry.declaration_sha256 not in out
        ):
            out[entry.declaration_sha256] = entry
    return out


def _match_pre_anchored_entry(
    store: ParityStore,
    *,
    record_id: str,
    decl_canon_sha: str,
    decl_raw_sha: str,
    anchored_at: datetime,
    run_started_at: datetime,
) -> tuple[bool, str | None]:
    entries_by_sha = _declaration_entries_by_sha(store.root, record_id)
    for cand_sha in (decl_raw_sha, decl_canon_sha):
        if not cand_sha:
            continue
        entry = entries_by_sha.get(cand_sha)
        if entry is not None and entry.record_id == record_id:
            appended = _aware_dt(entry.appended_at)
            if appended <= anchored_at and appended <= run_started_at:
                return True, entry.declaration_sha256

    for sha, entry in entries_by_sha.items():
        if entry.record_id != record_id:
            continue
        appended = _aware_dt(entry.appended_at)
        if appended > anchored_at or appended > run_started_at:
            continue
        try:
            blob = store.get_bytes(sha).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        parsed: Any = None
        try:
            parsed = json.loads(blob)
        except ValueError:
            try:
                parsed = tomllib.loads(blob)
            except tomllib.TOMLDecodeError:
                parsed = None
        if isinstance(parsed, Mapping) and _canonical_sha256(parsed) == decl_canon_sha:
            return True, sha
    return False, None


def standalone_receipt_path(store: ParityStore, record_id: str, run_id: str) -> Path:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    safe_run = validate_safe_store_segment(run_id, "run_id")
    return store.root / RECEIPTS_DIR / safe_rid / f"{safe_run}.json"


#: What parity-run can say of the code its programs ran.
_CODE_RUN_NOT_MEASURED = {
    "schema": CODE_RUN_SCHEMA,
    "status": "not_measured",
    "reason": "parity-run starts it as a separate program",
}
#: Members the runner adds to a cell's inputs; they are not input arrays.
_INPUT_LABELS = frozenset({"cell_id", "axis_value", "input_id", "input_slice", "precision"})


def _nested_shape(value: Any) -> tuple[int, ...] | None:
    """The shape of a nested list, or None when it is ragged."""
    if not isinstance(value, list):
        return ()
    inner = {_nested_shape(v) for v in value} or {()}
    first = inner.pop()
    return None if inner or first is None else (len(value), *first)


def _runner_sha256(obj: Any) -> str:
    """The digest parity-run gives a JSON value."""
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _inputs_match_digest(
    inputs_obj: Mapping[str, Any], evidence: Mapping[str, Any], manifest: Mapping[str, Any]
) -> bool:
    """Whether the bundled inputs are the ones the evidence's ``input_sha256`` was made from."""
    runner = manifest.get("runner") or {}
    ref_sha = ""
    if not runner.get("ref_adapter_manifest_sha256") and evidence.get("reference_arrays"):
        ref_sha = _runner_sha256(
            {k: v.get("canonical_digest") for k, v in evidence["reference_arrays"].items()}
        )
    digest = _runner_sha256(
        {
            "cell_id": inputs_obj.get("cell_id"),
            "inputs": inputs_obj.get("inputs"),
            "knobs": inputs_obj.get("knobs"),
            "adapter_sha256": runner.get("adapter_manifest_sha256"),
            "ref_adapter_sha256": runner.get("ref_adapter_manifest_sha256") or "",
            "declaration_sha256": manifest.get("declaration_sha256"),
            "ref_arrays_sha256": ref_sha,
        }
    )
    return (evidence.get("input_sha256") or {}).get("ours") == [digest]


def _measured_input_shapes(
    inputs_obj: Any, adapter_manifest: Any, *, cell_id: str
) -> dict[str, int] | None:
    """Axis lengths of the bundled input arrays, as ``<input>.<axis>``.

    ``[io.input_dims]`` of the adapter manifest gives an axis its registry name. It holds names only:
    the length is always the measured one.
    """
    inputs = inputs_obj.get("inputs") if isinstance(inputs_obj, Mapping) else None
    shapes: dict[str, int] = {}
    for name, value in (inputs if isinstance(inputs, Mapping) else {}).items():
        if name not in _INPUT_LABELS:
            for axis, length in enumerate(_nested_shape(value) or ()):
                shapes[f"{name}.{axis}"] = length
    io_spec = adapter_manifest.get("io") if isinstance(adapter_manifest, Mapping) else None
    dims = io_spec.get("input_dims") if isinstance(io_spec, Mapping) else None
    for dim, axis in (dims if isinstance(dims, Mapping) else {}).items():
        if axis in shapes:
            shapes[str(dim)] = shapes[axis]
        else:
            logger.warning(
                "cell %s: [io.input_dims] %s = %r is no measured input axis (%s)",
                cell_id,
                dim,
                axis,
                ", ".join(sorted(shapes)) or "none",
            )
    return shapes or None


def _per_input_cell_ids(declaration: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for cell in declaration.get("cell_plan", ()) or ():
        if isinstance(cell, Mapping) and cell.get("pooling_rule") == "per_input":
            out.add(
                compute_cell_id(
                    str(cell.get("component_id")),
                    str(cell.get("use_id")),
                    cell.get("knob_setting"),
                    cell.get("axis_value"),
                    str(cell.get("data_tier")),
                    str(cell.get("pairing")),
                )
            )
    return out


def _array_digests(arrays: Any) -> dict[str, str]:
    if not isinstance(arrays, Mapping):
        return {}
    return {str(k): str((v or {}).get("canonical_digest")) for k, v in arrays.items()}


def _already_ingested(
    store: ParityStore,
    *,
    record_id: str,
    run_ids: list[str],
    fingerprint: str,
    anchor: Mapping[str, Any],
    decl_canon_sha: str,
    run_git_hashes: Mapping[str, str],
    cell_payloads: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """The receipt of an identical earlier ingest, or ``None`` if these runs are new.

    Raises :class:`ParityIngestError` when a run id is already held with other content. Nothing
    has been written when this is called.
    """
    held = receipts_by_run(read_receipts(store.root, record_id))
    known = [r for r in run_ids if r in held]
    if not known:
        return None
    receipt = held[known[0]]
    refusal = ParityIngestError(
        f"run {known[0]!r} of record {record_id!r} is already ingested with other content; "
        "a run id names one run. Nothing was written."
    )
    if set(run_ids) != set(receipt_run_ids(receipt)):
        raise refusal
    if receipt.get("bundle_content_sha256"):
        if receipt["bundle_content_sha256"] != fingerprint:
            raise refusal
        return receipt
    # A receipt of an earlier version keeps no digest: compare what it and the evidence record.
    if dict(receipt.get("bundle_anchor") or {}) != dict(anchor):
        raise refusal
    if receipt.get("canonical_declaration_sha256") != decl_canon_sha:
        raise refusal
    for row in receipt.get("runs") or ():
        if str(row.get("git_hash") or "") != run_git_hashes.get(str(row.get("id")), ""):
            raise refusal
    stored = {
        str(m.get("cell_id")): m
        for m in load_cell_evidence_for_record(store, record_id)
        if m.get("run_id") == run_ids[0]
    }
    if set(stored) != set(cell_payloads):
        raise refusal
    for cell_id, ev_obj in cell_payloads.items():
        for key in ("ours_arrays", "reference_arrays"):
            if _array_digests(stored[cell_id].get(key)) != _array_digests(ev_obj.get(key)):
                raise refusal
    return receipt


def ingest_parity_bundle(
    bundle_path: Path | str,
    *,
    parity_store: Path | str | None = None,
    start_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify and ingest a standalone cisternal-core parity bundle into a ParityStore."""
    bundle_dir = _locate_bundle_dir(bundle_path)
    try:
        verify_unit_pack(bundle_dir)
    except (UnitPackRefused, FileNotFoundError, ValueError, OSError) as exc:
        raise ParityIngestError(f"Bundle pack verification failed for {bundle_dir}: {exc}") from exc

    try:
        decl_dict = json.loads(read_unit_member(bundle_dir, "declaration.json").decode("utf-8"))
        anchor = json.loads(read_unit_member(bundle_dir, "bundle_anchor.json").decode("utf-8"))
        manifest = json.loads(read_unit_member(bundle_dir, "bundle_manifest.json").decode("utf-8"))
        judgements_raw = read_unit_member(bundle_dir, "judgements.jsonl").decode("utf-8")
        ours_env_bytes = read_unit_member(bundle_dir, "env/ours_env.json")
    except (KeyError, FileNotFoundError, UnicodeDecodeError, ValueError, UnitPackRefused) as exc:
        raise ParityIngestError(f"Missing or corrupt bundle member in {bundle_dir}: {exc}") from exc

    ref_env_bytes: bytes | None = None
    try:
        ref_env_bytes = read_unit_member(bundle_dir, "env/ref_env.json")
    except (KeyError, FileNotFoundError, UnitPackRefused):
        ref_env_bytes = None

    _check_no_forbidden_bundle_keys(manifest, "$.bundle_manifest")

    decl_canon_sha = _canonical_sha256(decl_dict)
    if (
        manifest.get("declaration_sha256") != decl_canon_sha
        or anchor.get("declaration_sha256") != decl_canon_sha
    ):
        raise ParityIngestError(
            "Bundle declaration SHA-256 mismatch across declaration.json, bundle_anchor.json, and bundle_manifest.json"
        )

    record_id = str(decl_dict.get("parity", {}).get("record_id") or "").strip()
    if (
        not record_id
        or manifest.get("record_id") != record_id
        or anchor.get("record_id") != record_id
    ):
        raise ParityIngestError(
            "Bundle record_id mismatch across declaration, anchor, and manifest"
        )

    anchored_dt = _aware_dt(anchor["anchored_at"])
    started_dt = _aware_dt(anchor["run_started_at"])
    if anchored_dt > started_dt:
        raise ParityIngestError(
            f"Bundle own-anchor invalid: anchored_at ({anchor['anchored_at']}) > run_started_at ({anchor['run_started_at']})"
        )

    # 1. Two-validator schema-layer agreement on declaration + cell_evidence.
    schema_val = manifest.get("schema_validation")
    if not isinstance(schema_val, Mapping):
        raise ParityIngestError("bundle_manifest.json missing schema_validation section")

    bathos_decl_issues = validate_declaration_schema_layer(decl_dict)
    _verify_schema_layer_agreement(
        label="declaration",
        runner_verdict=schema_val.get("declaration"),
        bathos_issues=bathos_decl_issues,
    )

    cells_map = manifest.get("cells")
    if not isinstance(cells_map, Mapping):
        raise ParityIngestError("bundle_manifest.json cells must be a mapping")
    ev_validations = schema_val.get("cell_evidence")
    if not isinstance(ev_validations, Mapping):
        raise ParityIngestError(
            "bundle_manifest.json schema_validation.cell_evidence must be a mapping"
        )

    cell_payloads: dict[str, dict[str, Any]] = {}
    for cell_id, unit_id in cells_map.items():
        ev_rel = f"cells/{unit_id}/cell_evidence.json"
        try:
            ev_obj = json.loads(read_unit_member(bundle_dir, ev_rel).decode("utf-8"))
        except (
            KeyError,
            FileNotFoundError,
            UnicodeDecodeError,
            ValueError,
            UnitPackRefused,
        ) as exc:
            raise ParityIngestError(f"Failed reading {ev_rel}: {exc}") from exc
        _check_no_forbidden_bundle_keys(ev_obj, f"$.cells[{cell_id}]")
        bathos_ev_issues = validate_cell_evidence_schema_layer(ev_obj)
        _verify_schema_layer_agreement(
            label=f"cell_evidence[{cell_id}]",
            runner_verdict=ev_validations.get(cell_id),
            bathos_issues=bathos_ev_issues,
        )
        cell_payloads[str(cell_id)] = ev_obj

    # Verify packed adapter manifest and per-unit inputs.json when present (§9.4).
    try:
        adapter_manifest_bytes = read_unit_member(bundle_dir, "adapter_manifest.json")
        adapter_manifest = json.loads(adapter_manifest_bytes.decode("utf-8"))
    except (KeyError, FileNotFoundError, UnicodeDecodeError, ValueError, UnitPackRefused) as exc:
        raise ParityIngestError(
            f"Missing or invalid adapter_manifest.json in {bundle_dir}: {exc}"
        ) from exc

    # A per-input cell is graded from a table of per-input outcomes, which neither the runner nor
    # this ingest carries. Stored as a pooled cell it would lose which inputs were refused.
    per_input_ids = _per_input_cell_ids(decl_dict)
    per_input_cells = sorted(
        str(cid)
        for cid, ev in cell_payloads.items()
        if cid in per_input_ids or ev.get("per_input") is not None
    )
    if per_input_cells:
        raise ParityIngestError(
            f"cell(s) {per_input_cells} use pooling_rule='per_input', and a parity-run bundle "
            "carries no per-input table. Write this evidence with write_cell_evidence "
            "(per_input=...) instead. Nothing was written."
        )

    # 2. Verify and decode all container arrays, recomputing canonical digests.
    input_shapes_by_cell: dict[str, dict[str, int] | None] = {}
    decoded_cells: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = {}
    for cell_id, unit_id in cells_map.items():
        ev_obj = cell_payloads[str(cell_id)]
        inputs_rel = f"cells/{unit_id}/inputs.json"
        try:
            inputs_obj = json.loads(read_unit_member(bundle_dir, inputs_rel).decode("utf-8"))
        except (
            KeyError,
            FileNotFoundError,
            UnicodeDecodeError,
            ValueError,
            UnitPackRefused,
        ) as exc:
            raise ParityIngestError(
                f"Missing or invalid {inputs_rel} in {bundle_dir}: {exc}"
            ) from exc
        ours_arrays = _decode_and_verify_side_containers(
            bundle_dir=bundle_dir,
            side_prefix=f"cells/{unit_id}/ours",
            expected_bundle_sha=ev_obj.get("ours_bundle_sha256"),
            expected_arrays_meta=ev_obj.get("ours_arrays"),
        )
        ref_arrays = _decode_and_verify_side_containers(
            bundle_dir=bundle_dir,
            side_prefix=f"cells/{unit_id}/reference",
            expected_bundle_sha=ev_obj.get("reference_bundle_sha256"),
            expected_arrays_meta=ev_obj.get("reference_arrays"),
        )
        decoded_cells[str(cell_id)] = (ev_obj, ours_arrays, ref_arrays)
        input_shapes_by_cell[str(cell_id)] = (
            _measured_input_shapes(inputs_obj, adapter_manifest, cell_id=str(cell_id))
            if _inputs_match_digest(inputs_obj, ev_obj, manifest)
            else None
        )

    # 3. Resolve store and determine ordering status BEFORE mutating the declaration ledger.
    start_path = Path(start_dir) if start_dir is not None else None
    store, _ = require_parity_store(explicit=parity_store, start_dir=start_path)
    decl_raw_sha = str(anchor.get("declaration_raw_sha256") or "")
    pre_anchored, matched_decl_sha = _match_pre_anchored_entry(
        store,
        record_id=record_id,
        decl_canon_sha=decl_canon_sha,
        decl_raw_sha=decl_raw_sha,
        anchored_at=anchored_dt,
        run_started_at=started_dt,
    )
    self_attested_ordering = not pre_anchored

    ours_run_id = str(manifest["ours_run"]["run_id"])
    ref_meta = manifest.get("ref_run")
    ref_run_id = (
        str(ref_meta["run_id"]) if isinstance(ref_meta, Mapping) and ref_meta.get("run_id") else None
    )
    fingerprint = _canonical_sha256(
        {
            "anchor": anchor,
            "manifest": manifest,
            "cells": cell_payloads,
            "ours_env": hashlib.sha256(ours_env_bytes).hexdigest(),
            "ref_env": hashlib.sha256(ref_env_bytes).hexdigest() if ref_env_bytes else None,
        }
    )
    run_git_hashes = {ours_run_id: str(manifest["ours_run"].get("git_hash") or "")}
    if ref_run_id:
        run_git_hashes[ref_run_id] = str(ref_meta.get("git_hash") or "")
    earlier = _already_ingested(
        store,
        record_id=record_id,
        run_ids=list(run_git_hashes),
        fingerprint=fingerprint,
        anchor=anchor,
        decl_canon_sha=decl_canon_sha,
        run_git_hashes=run_git_hashes,
        cell_payloads=cell_payloads,
    )
    if earlier is not None:
        return {
            "record_id": record_id,
            "declaration_sha256": str(earlier.get("declaration_sha256") or ""),
            "canonical_declaration_sha256": decl_canon_sha,
            "declaration_path": str(
                store.root / RECEIPTS_DIR / f"{record_id}.declaration.toml"
            ),
            "ours_run_id": ours_run_id,
            "ref_run_id": ref_run_id,
            "ingested_cells": sorted(str(c) for c in cells_map),
            "not_exposed_cells": sorted(str(c) for c in earlier.get("not_exposed_cells") or ()),
            "judgements_imported": 0,
            "self_attested_ordering": bool(earlier.get("self_attested_ordering")),
            "pre_anchored": bool(earlier.get("pre_anchored")),
            "anchor": anchor,
            "what_this_run_can_and_cannot_establish": dict(
                earlier.get("what_this_run_can_and_cannot_establish") or {}
            ),
            "store_root": str(store.root),
            "already_ingested": True,
        }

    # 4. Import judgements.jsonl into WP14 judgement ledger (idempotent on exact match).
    existing_judgements = {r.id: r for r in read_judgements(store.root)}
    imported_jdg_count = 0
    for line_no, raw_line in enumerate(judgements_raw.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            rec_obj = json.loads(stripped)
        except ValueError as exc:
            raise ParityIngestError(
                f"judgements.jsonl line {line_no} is invalid JSON: {exc}"
            ) from exc
        parsed_rec = parse_judgement(rec_obj)
        existing_rec = existing_judgements.get(parsed_rec.id)
        if existing_rec is not None:
            if canonical_json(existing_rec.to_dict()) != canonical_json(parsed_rec.to_dict()):
                raise ParityIngestError(
                    f"Judgement {parsed_rec.id} conflicts with an existing record in {store.root}"
                )
            continue
        append_judgement(store.root, parsed_rec)
        existing_judgements[parsed_rec.id] = parsed_rec
        imported_jdg_count += 1

    # Double-check reference use_restriction owner confirmation against imported judgements.
    for idx, ref in enumerate(decl_dict.get("reference", []) or []):
        if not isinstance(ref, Mapping):
            continue
        restr = str(ref.get("use_restriction") or "").strip().lower()
        if restr and restr not in {"none", "unrestricted", "public"}:
            basis_id = str(ref.get("permitted_use_basis") or "").strip()
            jdg = existing_judgements.get(basis_id)
            if jdg is None or jdg.actor.kind != "person":
                raise ParityIngestError(
                    f"reference[{idx}] has use_restriction={restr!r} without owner-confirmed "
                    f"(actor.kind='person') judgement {basis_id!r}"
                )

    # 5. Anchor declaration in store if not already pre-anchored, keeping audit ledger gap-free.
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    toml_doc_bytes = tomlkit.dumps(_strip_none_for_toml(decl_dict)).encode("utf-8")
    decl_dir = store.root / "declarations" / safe_rid
    decl_dir.mkdir(parents=True, exist_ok=True)
    standalone_decl_path = store.root / "standalone_runs" / f"{safe_rid}.declaration.toml"

    if pre_anchored and matched_decl_sha is not None:
        stored_decl_sha = matched_decl_sha
        stored_bytes = store.get_bytes(stored_decl_sha)
        atomic_write_bytes(standalone_decl_path, stored_bytes)
    else:
        stored_decl_sha = store.put_bytes(toml_doc_bytes)
        atomic_write_bytes(standalone_decl_path, toml_doc_bytes)
        first_meta_path = decl_dir / "first.json"
        version_meta_path = decl_dir / f"{stored_decl_sha}.json"
        now_ts = datetime.now(UTC).isoformat()
        meta_payload = {
            "record_id": record_id,
            "declaration_sha256": stored_decl_sha,
            "canonical_sha256": decl_canon_sha,
            "head_commit": "0" * 40,
            "declared_at": now_ts,
            "source_path": str(standalone_decl_path),
            "revision": 1 if not first_meta_path.is_file() else 2,
            "ingested_standalone": True,
            "self_attested_ordering": True,
        }
        if not first_meta_path.is_file():
            atomic_write_json(first_meta_path, meta_payload)
        if not version_meta_path.is_file():
            atomic_write_json(version_meta_path, meta_payload)
        existing_entries = _declaration_entries_by_sha(store.root, record_id)
        if stored_decl_sha not in existing_entries:
            append_entry(
                store.root,
                kind=KIND_DECLARATION,
                record_id=record_id,
                declaration_sha256=stored_decl_sha,
                pair_key=pair_key_string(pair_identity_key(decl_dict)),
                payload={
                    "declaration_sha256": stored_decl_sha,
                    "canonical_sha256": decl_canon_sha,
                    "ingested_standalone": True,
                    "bundle_anchor": anchor,
                },
            )
        refresh_index(store.root, persist=True)

    # 6. Store env blobs + cell evidence in store.root.
    try:
        ours_env_obj = json.loads(ours_env_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ParityIngestError(f"Invalid env/ours_env.json in {bundle_dir}: {exc}") from exc
    if not isinstance(ours_env_obj, dict):
        raise ParityIngestError(f"env/ours_env.json in {bundle_dir} must be a JSON object")

    ref_env_obj: dict[str, Any] = {}
    if ref_env_bytes is not None:
        try:
            parsed_ref_env = json.loads(ref_env_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ParityIngestError(f"Invalid env/ref_env.json in {bundle_dir}: {exc}") from exc
        if not isinstance(parsed_ref_env, dict):
            raise ParityIngestError(f"env/ref_env.json in {bundle_dir} must be a JSON object")
        ref_env_obj = parsed_ref_env

    ours_env_sha = store.put_bytes(ours_env_bytes)
    ref_env_sha = store.put_bytes(ref_env_bytes) if ref_env_bytes is not None else None

    ingested_cells: list[str] = []
    for cell_id, (ev_obj, ours_arrays, ref_arrays) in decoded_cells.items():
        ev_ours_arrays = {k: _decoded_to_evidence_value(v) for k, v in ours_arrays.items()}
        ev_ref_arrays = {k: _decoded_to_evidence_value(v) for k, v in ref_arrays.items()}
        calls = [dict(c) for c in (ev_obj.get("compared_calls") or []) if isinstance(c, Mapping)]
        if ev_ours_arrays:
            expected_ours = expected_output_digests(ev_ours_arrays)
            for c in calls:
                if (
                    c.get("outcome") != "raised"
                    and c.get("side") == "ours"
                    and c.get("output_sha256") not in expected_ours
                ):
                    if len(ev_ours_arrays) == 1:
                        raise ParityIngestError(
                            f"cell {cell_id!r} ours compared_calls output_sha256 {c.get('output_sha256')!r} "
                            f"does not match container digest {sorted(expected_ours)}"
                        )
                    c["output_sha256"] = sorted(expected_ours)[0]
        if ev_ref_arrays:
            expected_ref = expected_output_digests(ev_ref_arrays)
            for c in calls:
                if (
                    c.get("outcome") != "raised"
                    and c.get("side") == "reference"
                    and c.get("output_sha256") not in expected_ref
                ):
                    if len(ev_ref_arrays) == 1:
                        raise ParityIngestError(
                            f"cell {cell_id!r} reference compared_calls output_sha256 {c.get('output_sha256')!r} "
                            f"does not match container digest {sorted(expected_ref)}"
                        )
                    c["output_sha256"] = sorted(expected_ref)[0]

        for c in calls:
            c.setdefault("code_run", dict(_CODE_RUN_NOT_MEASURED))
        witnesses = dict(ev_obj.get("witnesses") or {})

        adapter_map = {str(k): str(v) for k, v in (ev_obj.get("adapter") or {}).items()}
        write_cell_evidence(
            store=store,
            record_id=record_id,
            cell_id=cell_id,
            run_id=str(ev_obj["run_id"]),
            ours_arrays=ev_ours_arrays,
            input_sha256=ev_obj["input_sha256"],
            reference_arrays=ev_ref_arrays or None,
            adapter=adapter_map,
            compared_calls=calls,
            witnesses=witnesses,
            ref_env_blob_sha256=ref_env_sha,
            evidence_level=str(ev_obj.get("evidence_level") or "self_reported"),
            input_shapes=input_shapes_by_cell[cell_id],
        )
        ingested_cells.append(cell_id)

    # 7. Persist standalone Run provenance receipt so grader sees complete standalone runs without catalog.
    ours_run_meta = dict(manifest["ours_run"])
    runs_records: list[dict[str, Any]] = [
        {
            "id": str(ours_run_meta["run_id"]),
            "project_slug": str(decl_dict.get("implementation", {}).get("name") or "standalone"),
            "command": f"parity-run {manifest['runner'].get('adapter_kind', 'cli')}",
            "argv": ["parity-run"],
            "git_hash": str(ours_run_meta.get("git_hash") or ""),
            "git_branch": "standalone",
            "git_dirty": False,
            "git_provenance_source": "standalone",
            "timestamp": str(ours_run_meta.get("timestamp") or anchor["run_started_at"]),
            "status": "completed",
            "exit_code": 0,
            "stage_name": "validation",
            "epistemic_class": "confirmatory",
            "parity_run_type": "comparison",
            "declaration_blob_sha256": stored_decl_sha,
            "env_blob_sha256": ours_env_sha,
            "env_completeness": str(
                ours_run_meta.get("env_completeness")
                or ours_env_obj.get("env_completeness")
                or "complete"
            ),
            "provenance": "standalone",
        }
    ]
    ref_run_meta = manifest.get("ref_run")
    if isinstance(ref_run_meta, Mapping) and ref_run_meta.get("run_id"):
        runs_records.append(
            {
                "id": str(ref_run_meta["run_id"]),
                "project_slug": str(
                    decl_dict.get("implementation", {}).get("name") or "standalone"
                ),
                "command": f"parity-run {manifest['runner'].get('ref_adapter_kind') or 'reference'}",
                "argv": ["parity-run", "--reference-adapter"],
                "git_hash": str(ref_run_meta.get("git_hash") or ""),
                "git_branch": "standalone",
                "git_dirty": False,
                "git_provenance_source": "standalone",
                "timestamp": str(ref_run_meta.get("timestamp") or anchor["run_started_at"]),
                "status": "completed",
                "exit_code": 0,
                "stage_name": "validation",
                "epistemic_class": "confirmatory",
                "parity_run_type": "comparison",
                "declaration_blob_sha256": stored_decl_sha,
                "env_blob_sha256": ref_env_sha or ours_env_sha,
                "env_completeness": str(
                    ref_run_meta.get("env_completeness")
                    or ref_env_obj.get("env_completeness")
                    or "complete"
                ),
                "provenance": "standalone",
            }
        )

    not_exposed_list = [
        str(c.get("cell_id"))
        for c in (manifest.get("not_exposed_cells") or [])
        if isinstance(c, Mapping) and c.get("cell_id")
    ]
    establish = dict(manifest.get("what_this_run_can_and_cannot_establish") or {})

    receipt = {
        "schema_version": 1,
        "record_id": record_id,
        "declaration_sha256": stored_decl_sha,
        "canonical_declaration_sha256": decl_canon_sha,
        "self_attested_ordering": self_attested_ordering,
        "pre_anchored": pre_anchored,
        "bundle_anchor": anchor,
        "not_exposed_cells": not_exposed_list,
        "what_this_run_can_and_cannot_establish": establish,
        "runs": runs_records,
        "ingested_cells": sorted(ingested_cells),
        "bundle_content_sha256": fingerprint,
    }
    # Written last: an ingest cut short leaves no receipt, and ingesting again completes it.
    receipt_path = standalone_receipt_path(store, record_id, ours_run_id)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(receipt_path, receipt)

    return {
        "record_id": record_id,
        "declaration_sha256": stored_decl_sha,
        "canonical_declaration_sha256": decl_canon_sha,
        "declaration_path": str(standalone_decl_path),
        "ours_run_id": str(ours_run_meta["run_id"]),
        "ref_run_id": str(ref_run_meta["run_id"])
        if isinstance(ref_run_meta, Mapping) and ref_run_meta.get("run_id")
        else None,
        "ingested_cells": sorted(ingested_cells),
        "not_exposed_cells": sorted(not_exposed_list),
        "judgements_imported": imported_jdg_count,
        "self_attested_ordering": self_attested_ordering,
        "pre_anchored": pre_anchored,
        "anchor": anchor,
        "what_this_run_can_and_cannot_establish": establish,
        "store_root": str(store.root),
    }
