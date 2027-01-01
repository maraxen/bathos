"""Minimal Ring 0 grader (`bth parity grade`, WP05d).

Implements Spec 261123 §3.2, §3.4, §3.11, §3.17.1-§3.17.3, §9.3.1-§9.3.2, and §12.2 WP05d:
- Active checks in Ring 0: G01, G02, G04 (stage = `shadow`)
- Partial checks executed in Ring 0 (kept in X until owning packages land):
  - planned-cell half of G09
  - elementwise/bitwise half of G10
- Per-cell overlay hook interface for WP05a/c/e/21b/44/45/55
- Dual display (`as first declared:`) whenever declaration sha differs from baseline
- Deterministic JSON output and `--verify` byte-for-byte replay check
- Tracked `bth` run recording in catalog when `track_run=True`
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import functools
import hashlib
import io
import json
import logging
import math
import os
import re
import shlex
import tomllib
import zipfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from bathos.archived_items import read_archived_item_fragments
from bathos.catalog import record_run
from bathos.config import default_catalog_dir
from bathos.errors import (
    ParityEvidenceChangedError,
    ParityInputLostError,
    ParityRecordConfigError,
    ParityReexecuteError,
    ParityRunsMissingError,
    ParityVerifyError,
)
from bathos.git import capture_git_state
from bathos.index import connect_read
from bathos.parity.amendments_g26 import evaluate_g26_record
from bathos.parity.axes import (
    ACTIVE_G_CODES,
    cell_is_counted,
    compute_axes_and_clauses,
    extract_chained_base_axes,
)
from bathos.parity.base_gaps import with_base_gaps
from bathos.parity.control_choice import (
    OnUnknown,
    controls_instead_of_active,
    controls_instead_of_active_in_import,
    stored_controls,
)
from bathos.parity.corpus import (
    CorpusError,
    check_corpus_disjointness,
    compare_per_input_refusal_codes,
    compare_per_input_statuses,
    is_typed_refusal_in_rejects_with,
    load_corpus_list,
)
from bathos.parity.declare import (
    ParityDeclareError,
    load_declaration_baseline,
    load_declaration_version_meta,
    load_parsed_declaration,
    parse_declaration_bytes,
)
from bathos.parity.discrepancy import (
    collect_discrepancy_run_ids,
    discover_discrepancies_path,
    load_discrepancy_snapshots,
    parse_discrepancies_toml,
)
from bathos.parity.evidence import (
    COMPARED_CALL_MALFORMED,
    COMPARED_CALL_NOT_INVOKED,
    PREDATES_COMPARED_CALLS,
    VALID_EVIDENCE_LEVELS,
    CellEvidenceError,
    compared_call_findings,
    compared_call_messages,
    load_cell_evidence_for_record,
    validate_cell_evidence,
)
from bathos.parity.evidence_pins import (
    BUNDLE_ADVICE,
    CONTROL_ADVICE,
    IMPORT_ADVICE,
    PINS_FIELD,
    RECEIPT_ADVICE,
    UNORDERED_FIELD,
    NewerControl,
    control_problems,
    declared_control_stems,
    evidence_file_pins,
    newer_controls,
    not_pinned_lines,
    pins_problem,
    receipt_problems,
)
from bathos.parity.exit_shim import ExitShimError, load_loaded_files
from bathos.parity.g21 import (
    _run_script_fingerprints,
    evaluate_g21_record,
    is_bug_compatible_cell,
)
from bathos.parity.gate_ladder import (
    load_parity_gate_stages,
    local_mode_state_dir,
    mode_state_source,
    weaker_than_shipped,
)
from bathos.parity.graded_by import BUILD_FIELDS, BUILD_KEY, current_build
from bathos.parity.grader_checks import (
    apply_default_supplementary_checks,
    apply_manifest_checks_to_eval,
    apply_record_c_np_propagation,
    evaluate_batches_nondegeneracy,
    evaluate_g17_components,
    evaluate_g18_precedents,
    evaluate_manifest_checks,
    find_component_seam,
    is_kind_mismatch_only_reason,
    run_reexecution,
)
from bathos.parity.grader_core import (
    FLAG_BEFORE_ANCHOR,
    FLAG_JUDGEMENT_MISSING,
    FLAG_OTHER_VERSION,
    GradeContext,
    RunOrdering,
    _aware,
    build_grade_context,
    classify_run,
    declaration_entries_by_sha,
    first_result_start,
    g20_overlays,
    judgement_ids_upto,
    missing_judgements,
    prior_records_from_ledger,
    registered_declaration_sha,
    unprobed_assumption_ids,
)
from bathos.parity.grader_env import (
    PARTIALLY_APPLIED,
    _manifest_raw_dtypes,
    resolve_chained_base_result,
)
from bathos.parity.grader_env import check_cell as check_cell_env
from bathos.parity.grader_env import select_tolerance as _select_tolerance
from bathos.parity.grader_kinds import (
    STORED_MASK_FLAG,
    _is_custom_metric_use,
    _is_nc_snapshot_path,
    _mask_keys_from_use,
    _metric_id_and_impl,
    apply_holm_multiplicity_to_cells,
    check_fallback_declared_after_results,
    check_g23_use_discrimination,
    check_g25_manifest,
    check_nonfinite_arrays,
    check_stored_metric_mismatch,
    clopper_pearson_ci,
    collect_nc_run_ids,
    collect_nc_run_ids_by_use,
    decisions_equal,
    evaluate_g11_cell_tolerances,
    evaluate_non_exact_kind,
    has_valid_input_transform,
    held_back_by_holm,
    is_agreement_approximate_use,
    pool_arrays_for_use,
    resolve_decision_fn,
    resolve_precision_amplification,
    stored_mask_keys,
    stored_mask_text,
    validate_arrays_for_kind,
    validate_kind_declaration_rules,
    verify_entry_point_metric_installed,
)
from bathos.parity.grader_registry import (
    FLAG_NOT_EXPOSED,
    FLAG_REGISTRY_UNVERIFIED,
    RegistryDriftCheckResult,
    check_cell_tier_bounds,
    evaluate_knob_coverage,
    evaluate_registry_drift,
    waiver_matches_cell,
)
from bathos.parity.headline import headline_counts
from bathos.parity.input_store import (
    PRESENCE_FIELDS,
    held_in,
    input_record,
    lost_inputs,
    named_inputs,
    not_held_note,
    presence_problem,
)
from bathos.parity.judgement import (
    SAME_AGENT_RULES,
    active_same_agent_rule,
    judgement_root,
    same_agent_rule_scope,
)
from bathos.parity.ledger import (
    KIND_DECLARATION,
    KIND_REGISTRATION,
    ParityLedgerError,
    PriorDeclarationBlobError,
    high_water_mark,
    indexed_prior_count,
    pair_identity_key,
    pair_key_string,
    prior_blob_error_message,
    read_entries,
    readable_entries,
    verify_chain,
)
from bathos.parity.metrics import (
    BitwiseComparisonResult,
    ElementwiseComparisonResult,
    compare_bitwise,
    compare_within_tolerance,
    get_backend_identity,
)
from bathos.parity.nc_checks import load_sealed_reference
from bathos.parity.npy_stdlib import (
    BF16_DTYPE,
    RAW_VOID_BF16_DTYPE,
    STRING_DTYPE,
    RawArray,
    StringArray,
    normalize_dtype_str,
)
from bathos.parity.output_form import (
    SHAPE_MISMATCH_FLAG,
    merge_output_forms,
    output_form_lines,
)
from bathos.parity.own_path import (
    MIXED_READ_FLAG,
    OTHER_WEIGHTS_FLAG,
    OWN_PATH_RULE,
    OwnPath,
    judge_own_path,
    judge_weights,
    own_path_lines,
    stored_cell_notes,
)
from bathos.parity.pathdisplay import display_path
from bathos.parity.pins import evaluate_g22_record, populate_record_pin_sets
from bathos.parity.raised_calls import (
    agreed_only_details,
    listed_rejections,
    port_refused_inputs,
    raise_details,
    refusal_details,
    unagreed_raises,
    unlisted_status_details,
)
from bathos.parity.receipts import establish_block, read_receipts, receipts_by_run
from bathos.parity.record_config import (
    discover_record_results,
    load_same_agent_rule,
    next_versioned_paths,
)
from bathos.parity.result_keys import missing_keys, name_some
from bathos.parity.run_order import (
    AFTER,
    BEFORE,
    UNKNOWN,
    add_stored_notes,
    apply_order_problems,
    as_registered_scope,
    basis_run_ids,
    collecting_order_notes,
    entry_registered_before,
    note_control_order,
    note_stays,
    order_check,
    order_notes,
    order_pinned,
    order_problems,
    pin_replay,
    recorded_run_ids,
    result_known_before,
    run_vs_entry,
    set_cell_runs,
    started_after_stored,
    strictly_later,
)
from bathos.parity.schema import (
    DATA_TIER_RANK,
    ENVIRONMENT_BACKEND_KEYS,
    FLOATING_WIDTH_RANK,
    PARITY_KINDS_ORDER,
    STANDARD_VERSION,
    WEIGHTS_CHECKPOINT_STATUSES_GRADABLE,
    ParityValidationError,
    SchemaVersionError,
    ValidationIssue,
    canonical_json,
    check_schema_version,
    compute_cell_id,
    evidence_run_counts_as_dirty,
    get_probe_contract_version,
    implementation_revision_record,
    is_sha256_hex,
    parse_decision_function_spec,
    parse_use_metric_spec,
    resolve_authoritative_reference,
    revision11_missing_fields,
    split_store_environment,
    upgrade_declaration,
    validate_declaration,
)
from bathos.parity.sealed_dump import (
    SealedDumpError,
    compute_sealed_dump_floor,
    declared_dump,
    dump_commit_lines,
    load_sealed_dump_arrays,
    load_sealed_dump_manifest,
)
from bathos.parity.store import (
    ParityStore,
    ParityStoreResolution,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.query import AmbiguousRunId, _fold_once, _resolve_backend, get_run, list_runs
from bathos.schema import Run
from bathos.validity import ValidityResult, resolve_validity
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)

CellOverlayHook = Callable[[dict[str, Any], Mapping[str, Any]], Sequence[str]]
#: A hook that also receives the read-only :class:`GradeContext` (WP05a). Old hooks keep the
#: two-argument signature; a context hook is registered separately and never called with the context
#: positionally in place of an old hook.
ContextCellHook = Callable[[dict[str, Any], Mapping[str, Any], GradeContext], Sequence[str]]

_REGISTERED_OVERLAY_HOOKS: list[CellOverlayHook] = []
_REGISTERED_CONTEXT_HOOKS: list[ContextCellHook] = []


def register_overlay_hook(hook: CellOverlayHook) -> None:
    """Register a module-level per-cell overlay hook for downstream WPs."""
    if hook not in _REGISTERED_OVERLAY_HOOKS:
        _REGISTERED_OVERLAY_HOOKS.append(hook)


def register_context_hook(hook: ContextCellHook) -> None:
    """Register a module-level per-cell hook that receives the read-only grade context (WP05a)."""
    if hook not in _REGISTERED_CONTEXT_HOOKS:
        _REGISTERED_CONTEXT_HOOKS.append(hook)


class ParityGradeError(RuntimeError):
    """Raised when parity grading fails a mandatory precondition (e.g., weights artifact check)."""


def _resolve_weights_artifact_path(decl_path: Path, raw_artifact_path: str) -> Path:
    art = Path(raw_artifact_path)
    if art.is_absolute():
        return art.resolve()
    ws = resolve_workspace(decl_path.parent)
    return (ws.fs_root / art).resolve()


def _verify_implementation_weights(
    *,
    declaration: Mapping[str, Any],
    decl_path: Path,
    manifests: Sequence[Mapping[str, Any]],
    portable_context: PortableReplayContext | None = None,
) -> dict[str, Any] | None:
    impl = declaration.get("implementation")
    if not isinstance(impl, Mapping):
        raise ParityGradeError("Declaration missing [implementation] table")
    loads_trained = impl.get("loads_trained_parameters") is True
    manifest_reports_weights = any(
        (m.get("weights_path") is not None) or (m.get("weights_sha256") is not None)
        for m in manifests
    )
    weights_sec = impl.get("weights")
    if weights_sec is None:
        if loads_trained:
            raise ParityGradeError(
                "Declaration has implementation.loads_trained_parameters=true but is missing [implementation.weights]"
            )
        if manifest_reports_weights:
            raise ParityGradeError(
                "Graded cell evidence manifest reports weights_path or weights_sha256, requiring [implementation.weights]"
            )
        return None
    if not isinstance(weights_sec, Mapping):
        raise ParityGradeError("[implementation.weights] must be a table")

    status = weights_sec.get("source_checkpoint_status")
    if status == "pending_conversion":
        raise ParityGradeError(
            "[implementation.weights].source_checkpoint_status is 'pending_conversion'; "
            "complete weight conversion and run 'bth parity amend' before grading"
        )
    if not isinstance(status, str) or status not in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE:
        raise ParityGradeError(
            f"[implementation.weights].source_checkpoint_status invalid: {status!r} "
            f"(expected one of {sorted(WEIGHTS_CHECKPOINT_STATUSES_GRADABLE)})"
        )
    raw_art_path = weights_sec.get("artifact_path")
    if not isinstance(raw_art_path, str) or not raw_art_path.strip():
        raise ParityGradeError("[implementation.weights].artifact_path must be a non-empty string")
    expected_sha = weights_sec.get("artifact_sha256")
    if not is_sha256_hex(expected_sha):
        raise ParityGradeError(
            "[implementation.weights].artifact_sha256 must be a 64-char lowercase hex sha256"
        )
    for opt_field in ("hf_repo", "hf_revision"):
        if opt_field in weights_sec and weights_sec[opt_field] is not None:
            opt_val = weights_sec[opt_field]
            if not isinstance(opt_val, str) or not opt_val.strip():
                raise ParityGradeError(
                    f"[implementation.weights].{opt_field} must be a non-empty string"
                )

    if portable_context is not None and not portable_context.weights_included:
        # Portable export omits weight binaries by default (spec §9.4.1); digests are verified
        # against the portable manifest metadata while the unrepeatable file check is reported.
        w_meta = portable_context.weights_metadata
        if isinstance(w_meta, Mapping):
            meta_sha = w_meta.get("artifact_sha256")
            if (
                meta_sha is not None
                and str(meta_sha).strip().lower() != str(expected_sha).strip().lower()
            ):
                raise ParityGradeError(
                    f"[implementation.weights] artifact_sha256 mismatch against portable manifest: "
                    f"expected {expected_sha}, manifest has {meta_sha}"
                )
    else:
        art_p = (
            portable_context.weights_local_path
            if portable_context is not None and portable_context.weights_local_path is not None
            else _resolve_weights_artifact_path(decl_path, raw_art_path)
        )
        if not art_p.is_file():
            raise ParityGradeError(
                f"[implementation.weights] artifact_path does not exist: {art_p} (declared {raw_art_path!r})"
            )
        h = hashlib.sha256()
        try:
            with art_p.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    h.update(chunk)
        except OSError as exc:
            raise ParityGradeError(
                f"[implementation.weights] failed to read {art_p}: {exc}"
            ) from exc
        actual_sha = h.hexdigest()
        if actual_sha != expected_sha:
            raise ParityGradeError(
                f"[implementation.weights] artifact_sha256 mismatch for {art_p}: "
                f"expected {expected_sha}, got {actual_sha}"
            )

    verified: dict[str, Any] = {
        "artifact_path": raw_art_path,
        "artifact_sha256": expected_sha,
        "source_checkpoint_status": status,
    }
    if weights_sec.get("hf_repo") is not None:
        verified["hf_repo"] = str(weights_sec["hf_repo"])
    if weights_sec.get("hf_revision") is not None:
        verified["hf_revision"] = str(weights_sec["hf_revision"])
    return verified


@dataclass(frozen=True)
class PortableReplayContext:
    """Clean-shell replay context supplied by an imported portable record (WP58)."""

    project_slug: str
    runs_by_id: Mapping[str, Run] = dc_field(default_factory=dict)
    validity_by_id: Mapping[str, ValidityResult] = dc_field(default_factory=dict)
    run_supersession_edges: tuple[tuple[str, str, str], ...] = ()
    withheld_shas: frozenset[str] = frozenset()
    withheld_reasons: Mapping[str, str] = dc_field(default_factory=dict)
    weights_included: bool = False
    weights_local_path: Path | None = None
    weights_metadata: Mapping[str, Any] | None = None
    #: Which control counts, per control, as the exporter states it; ``None``: it does not say.
    controls: Mapping[str, tuple[str, frozenset[str]]] | None = None


@dataclass(frozen=True)
class GradeResult:
    """Return payload from :func:`grade_parity_record`."""

    record_id: str
    result_path: Path
    result: dict[str, Any]
    grade_run_id: str | None
    verified: bool
    #: Set by ``--verify`` when the content matches and only environment fields differ
    #: (``VERIFIED (environment differs: ...)``, spec §3.11 and §9.3.3). Never rewrites the result.
    environment_note: str | None = None
    #: The same differences as structured ``{field, replay, recorded}`` entries (spec §9.3.3).
    environment_differs: list[dict[str, Any]] = dc_field(default_factory=list)
    #: On ``--verify``, the stored result parsed from the same bytes that were verified (read once).
    stored_result: dict[str, Any] | None = None
    #: Cells whose array replay was skipped because a referenced member was marked ``withheld``.
    skipped_cells: tuple[str, ...] = ()
    # A fresh grade whose gate stages came from a folder other than the shipped one.
    gate_stage_folder: str | None = None
    #: Lines about inputs the store does not hold, for the person who ran the grade or verify.
    input_notes: tuple[str, ...] = ()
    #: Set by ``--verify`` when this declaration has a registered result and this is not it.
    registration_note: str | None = None


def _held_before(store: ParityStore, dpath: Path, record_id: str, out_p: Path) -> set[str]:
    """The inputs that any result of this record, as far as this store knows, says it held.

    Read from the file graded into, those beside the declaration, the one in ``results/``, and
    the bytes of each registered one.
    """
    from bathos.parity.history import brought_by_import  # history imports this module's users

    paths = {out_p, *(p for _, p in discover_record_results(dpath, record_id))}
    stored = store.root / "results" / f"{validate_safe_store_segment(record_id, 'record_id')}.json"
    if stored.is_file() and not brought_by_import(store.root)(stored):
        paths.add(stored)
    held: set[str] = set()
    for path in paths:
        with contextlib.suppress(OSError, ValueError):
            obj = json.loads(path.read_bytes())
            if isinstance(obj, Mapping) and obj.get("record_id") == record_id:
                held |= held_in(obj)
    for entry in readable_entries(store.root):
        if entry.kind == KIND_REGISTRATION and entry.record_id == record_id:
            with contextlib.suppress(OSError, RuntimeError, ValueError, AttributeError):
                sha = str(json.loads(entry.payload).get("result_sha256") or "")
                held |= held_in(json.loads(store.get_bytes(sha)))
    return held


def _withheld_note(result_path: Path, store_root: Path) -> str:
    """For a failed verify of an import: name what the exporter withheld."""
    from bathos.parity.portable import imported_withheld_line

    line = imported_withheld_line(result_path, store_root)
    return f"\n{line}" if line else ""


def _package_version() -> str:
    import bathos

    ver = str(bathos.__version__).strip()
    if not ver:
        raise RuntimeError("bathos.__version__ is empty")
    return ver


def _grader_build_fields(replay: bool, stored_result: Any) -> dict[str, Any]:
    """``grader_build`` for a payload. A replay carries the stored value over and computes none."""
    if not replay:
        build = current_build()
        return {BUILD_KEY: build} if build is not None else {}
    if not isinstance(stored_result, Mapping) or BUILD_KEY not in stored_result:
        return {}
    stored = stored_result[BUILD_KEY]
    if not isinstance(stored, Mapping) or set(stored) != BUILD_FIELDS:
        raise ParityVerifyError(
            f"Result JSON has an invalid {BUILD_KEY}: it must be an object with "
            f"{', '.join(sorted(BUILD_FIELDS))}. Grade again with `bth parity grade <declaration>`"
        )
    return {BUILD_KEY: dict(stored)}


def _refuse_edited_stamp(
    store: ParityStore,
    *,
    record_id: str,
    decl_sha: str,
    stored: Mapping[str, Any],
    stored_bytes: bytes,
    stored_path: Path,
) -> None:
    """Refuse a result that differs from a registered one only in who graded it.

    A replay carries ``grader_build`` over, so it cannot see that value edited. The ledger names
    the registered result's sha256 and the store holds its bytes. A real regrade after a
    registration records a later ledger mark, so it differs in more than these two fields.
    """
    registered: list[str] = []
    # Registrations come after the grade's ledger mark, so this reads past it: an entry
    # that cannot be read must not fail the replay.
    for entry in readable_entries(store.root):
        if (
            entry.kind != KIND_REGISTRATION
            or entry.record_id != record_id
            or entry.declaration_sha256 != decl_sha
        ):
            continue
        try:
            sha = str(json.loads(entry.payload).get("result_sha256") or "")
        except (ValueError, AttributeError):
            continue
        registered.append(sha)
    if hashlib.sha256(stored_bytes).hexdigest() in registered:
        return
    stamp_keys = ("grader_version", BUILD_KEY)

    def _rest(obj: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in obj.items() if k not in stamp_keys}

    for sha in registered:
        if not is_sha256_hex(sha) or not store.has(sha):
            continue
        try:
            original = json.loads(store.get_bytes(sha).decode("utf-8"))
            same_rest = _rest(original) == _rest(stored)
        except Exception:  # noqa: BLE001 - a damaged older result cannot fail this replay
            continue
        # The stored values are compared, not the line shown: that shortens the commit.
        was = {k: original.get(k) for k in stamp_keys}
        now = {k: stored.get(k) for k in stamp_keys}
        if same_rest and was != now:
            raise ParityVerifyError(
                f"Result JSON at {stored_path} was edited after registration: it records "
                f"{json.dumps(now, sort_keys=True)}, the registered result (sha256 {sha[:12]}) "
                f"records {json.dumps(was, sort_keys=True)}"
            )


def _run_can_carry_control(run: Any, expected_project_slug: str, validity: Any) -> bool:
    """A negative control may cite a completed run of this project that is not archived."""
    return (
        run is not None
        and run.status == "completed"
        and run.project_slug.strip().lower() == expected_project_slug.strip().lower()
        and (validity is None or validity.state != "archived")
    )


def _resolve_record_project_slug(
    dpath: Path,
    declaration: Mapping[str, Any],
    *,
    portable_context: PortableReplayContext | None = None,
    parity_store: ParityStore | None = None,
    record_id: str | None = None,
) -> str:
    """Resolve the owning bathos project slug from ``.bth.toml``, ``BTH_PROJECT_SLUG``, or ``portable_context``."""
    from bathos.config import find_project_config

    _ = declaration
    # An imported result belongs to its exporter's project, whatever folder it is replayed in.
    if portable_context is not None and portable_context.project_slug.strip():
        return portable_context.project_slug.strip()
    cfg_path = find_project_config(dpath.parent)
    if cfg_path is not None:
        if not cfg_path.is_file():
            raise ParityDeclareError(f"Project config {cfg_path} is not a readable file")
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ParityDeclareError(f"Failed to read project config {cfg_path}: {exc}") from exc
        proj = cfg.get("project")
        if not isinstance(proj, Mapping):
            raise ParityDeclareError(f"Project config {cfg_path} missing [project] table")
        slug = str(proj.get("slug", "")).strip()
        if not slug:
            raise ParityDeclareError(f"Project config {cfg_path} missing non-empty [project].slug")
        return slug

    env_slug = os.environ.get("BTH_PROJECT_SLUG", "").strip()
    if env_slug:
        return env_slug
    if parity_store is not None and record_id is not None:
        _, sr_receipts = _load_standalone_runs(parity_store, record_id=record_id)
        for sr_receipt in sr_receipts[:1]:
            sr_runs = sr_receipt.get("runs") or ()
            if sr_runs and isinstance(sr_runs[0], Mapping):
                sr_slug = str(sr_runs[0].get("project_slug") or "").strip()
                if sr_slug:
                    return sr_slug
    raise ParityDeclareError(
        f"Cannot resolve project slug for {dpath}: no .bth.toml found and BTH_PROJECT_SLUG is unset"
    )


def _derive_cell_evidence_level(
    per_run_evals: Sequence[Mapping[str, Any]],
    *,
    overlays: Sequence[str] = (),
    flags: Sequence[str] = (),
    reexecuted: bool = False,
) -> str:
    if not per_run_evals:
        return "none"
    if (
        reexecuted
        or "reexecuted" in overlays
        or "reexecuted" in flags
        or all(ev.get("evidence_level") == "reexecuted" for ev in per_run_evals)
    ):
        return "reexecuted"
    return "self_reported"


def _resolve_decl_revision(
    store: ParityStore,
    record_id: str,
    decl_sha: str,
    first_meta: dict[str, Any] | None,
) -> str:
    ver_meta = load_declaration_version_meta(store, record_id, decl_sha)
    if ver_meta and ver_meta.get("head_commit"):
        return str(ver_meta["head_commit"])
    if first_meta and first_meta.get("head_commit"):
        return str(first_meta["head_commit"])
    raise ParityDeclareError(
        f"Record {record_id!r} (sha {decl_sha[:12]}) is missing declared head_commit in store {store.root}; "
        "run 'bth parity declare' first"
    )


def _hook_identity(hook: CellOverlayHook | ContextCellHook) -> str:
    mod = getattr(hook, "__module__", "") or ""
    qual = getattr(hook, "__qualname__", None) or getattr(hook, "__name__", None) or repr(hook)
    return f"{mod}:{qual}" if mod else str(qual)


def _load_standalone_runs(
    parity_store: ParityStore | None,
    record_id: str,
) -> tuple[dict[str, Run], list[dict[str, Any]]]:
    """Load synthetic standalone Run objects persisted by ``bth parity ingest``."""
    if parity_store is None:
        return {}, []
    receipts = read_receipts(parity_store.root, record_id)
    runs_out: dict[str, Run] = {}
    for rec in receipts:
        for row in rec.get("runs") or ():
            if not isinstance(row, Mapping):
                continue
            rid = str(row.get("id") or "")
            if not rid:
                continue
            ts_raw = row.get("timestamp")
            ts = _parse_iso_utc(ts_raw) if ts_raw else datetime.now(UTC)
            runs_out[rid] = Run(
                id=rid,
                project_slug=str(row.get("project_slug") or "standalone"),
                command=str(row.get("command") or "parity-run"),
                argv=[str(x) for x in (row.get("argv") or ["parity-run"])],
                git_hash=str(row.get("git_hash") or ""),
                git_branch=str(row.get("git_branch") or "standalone"),
                git_dirty=bool(row.get("git_dirty", False)),
                git_provenance_source=str(row.get("git_provenance_source") or "standalone"),
                timestamp=ts,
                exit_code=int(row.get("exit_code", 0)),
                status=str(row.get("status") or "completed"),
                stage_name=str(row.get("stage_name") or "validation"),
                epistemic_class=str(row.get("epistemic_class") or "confirmatory"),
                parity_run_type=str(row.get("parity_run_type") or "comparison"),
                declaration_blob_sha256=(
                    str(row["declaration_blob_sha256"])
                    if row.get("declaration_blob_sha256")
                    else None
                ),
                env_blob_sha256=(
                    str(row["env_blob_sha256"]) if row.get("env_blob_sha256") else None
                ),
                env_completeness=str(row.get("env_completeness") or "complete"),
            )
    return runs_out, receipts


def _snapshot_precedes_results(
    snapshot: Mapping[str, Any], context: GradeContext, results_start: datetime
) -> bool:
    """Whether a discrepancy snapshot existed before results (by its ledger entries)."""
    ledger = {e.entry_id: e for e in context.ledger_entries}
    created = snapshot.get("created_by_id")
    ids = list(created.values()) if isinstance(created, Mapping) else []
    entries = [ledger.get(str(i)) for i in ids]
    found = [e for e in entries if e is not None]
    if not found or len(found) != len(entries) or not context.results_runs:
        return _aware(snapshot["appended_at"]) < results_start
    # The snapshot is as old as its newest entry: every one of them must precede the results.
    return all(
        [
            entry_registered_before(e, context.results_runs, ledger, context.store_root)
            for e in found
        ]
    )


def _classify_run_with_standalone(
    run: Run,
    entries_by_sha: Mapping[str, Any],
    *,
    standalone_run_ids: set[str],
    standalone_anchor: Mapping[str, Any] | None,
    standalone_canon_sha: str | None,
    graded_decl_canon_sha: str,
    graded_decl_sha: str,
    ledger: Mapping[str, Any] | None = None,
    store_root: Path | str | None = None,
) -> RunOrdering:
    ordering = classify_run(run, entries_by_sha, ledger, store_root)
    if run.id not in standalone_run_ids:
        return ordering
    flags = list(ordering.flags)
    if (
        FLAG_BEFORE_ANCHOR in flags
        and standalone_anchor is not None
        and standalone_anchor.get("anchored_at")
    ):
        try:
            anchor_dt = _parse_iso_utc(str(standalone_anchor["anchored_at"]))
            run_dt = _parse_iso_utc(run.timestamp)
            if run_dt >= anchor_dt:
                flags = [f for f in flags if f != FLAG_BEFORE_ANCHOR]
        except ValueError:
            pass
    cited = ordering.cited_sha
    if (
        cited is not None
        and cited != graded_decl_sha
        and standalone_canon_sha is not None
        and standalone_canon_sha == graded_decl_canon_sha
    ):
        cited = graded_decl_sha
    return RunOrdering(run_id=ordering.run_id, cited_sha=cited, flags=tuple(flags))


def _load_runs_by_id(
    catalog_dir: Path | None,
    run_ids: Sequence[str],
    *,
    portable_context: PortableReplayContext | None = None,
) -> dict[str, Run]:
    if portable_context is not None:
        return {
            rid: portable_context.runs_by_id[rid]
            for rid in dict.fromkeys(str(r) for r in run_ids if r)
            if rid in portable_context.runs_by_id
        }
    if catalog_dir is None or not catalog_dir.exists() or not run_ids:
        return {}
    by_id: dict[str, Run] = {}
    ingest_state: dict[str, Any] = {}
    backend = _resolve_backend(catalog_dir)
    for rid in dict.fromkeys(str(r) for r in run_ids if r):
        try:
            run = get_run(rid, catalog_dir, allow_cool_fallback=True, include_superseded=True)
        except AmbiguousRunId:
            run = None
        if run is None and backend == "index" and _fold_once(catalog_dir, ingest_state):
            try:
                run = get_run(rid, catalog_dir, allow_cool_fallback=True, include_superseded=True)
            except AmbiguousRunId:
                run = None
        if run is not None and run.id == rid:
            by_id[rid] = run
    return by_id


def _parse_iso_utc(raw_ts: datetime | str) -> datetime:
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    else:
        dt = datetime.fromisoformat(str(raw_ts).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _is_strictly_later(later_run: Run, earlier_run: Run) -> bool:
    try:
        return strictly_later(later_run, earlier_run)
    except ValueError:
        return False


def _load_run_supersession_edges(
    catalog_dir: Path | None,
    *,
    portable_context: PortableReplayContext | None = None,
) -> list[tuple[str, str, str]]:
    """Return all ``(entity_id, superseded_by_id, reason)`` run->run supersession edges from catalog."""
    if portable_context is not None:
        return list(portable_context.run_supersession_edges)
    if catalog_dir is None or not catalog_dir.exists():
        return []
    backend = _resolve_backend(catalog_dir)
    if backend == "index":
        _fold_once(catalog_dir, {})
    con = connect_read(catalog_dir, missing="empty")
    try:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "supersession_edges" not in tables:
            return []
        cols = [c[1] for c in con.execute("PRAGMA table_info('supersession_edges')").fetchall()]
        if "entity_type" in cols:
            rows = con.execute(
                "SELECT entity_id, superseded_by_id, COALESCE(reason, '') "
                "FROM supersession_edges "
                "WHERE entity_type = 'run' AND superseded_by_type = 'run'"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT from_id, to_id, COALESCE(reason, '') "
                "FROM supersession_edges "
                "WHERE from_type = 'run' AND to_type = 'run'"
            ).fetchall()
        return [(str(eid), str(sid), str(reason)) for eid, sid, reason in rows]
    finally:
        con.close()


def _qualifying_superseded_runs_for_cell(
    *,
    cell_all_run_ids: set[str],
    run_supersession_edges: Sequence[tuple[str, str, str]],
    runs_by_id: Mapping[str, Run],
    validity_by_id: Mapping[str, ValidityResult],
    expected_slug_norm: str,
    evidence_stored_at: Mapping[str, str],
) -> set[str]:
    """Identify runs of *this cell* superseded by a strictly later run of *this cell* with a non-empty reason.

    A superseded run that cannot be found (the cell's evidence cites it, nothing holds its record)
    has no start to compare. Its replacement must have started after the run's evidence was stored
    (:func:`started_after_stored`): an earlier run does not replace a later result.
    """
    if not cell_all_run_ids or not run_supersession_edges:
        return set()
    adj: dict[str, list[str]] = {}
    for entity_id, superseded_by_id, reason in run_supersession_edges:
        if not reason.strip():
            continue
        if entity_id not in cell_all_run_ids or superseded_by_id not in cell_all_run_ids:
            continue
        if entity_id == superseded_by_id:
            continue
        old_run = runs_by_id.get(entity_id)
        new_run = runs_by_id.get(superseded_by_id)
        if new_run is None:
            continue
        if old_run is not None and old_run.project_slug.strip().lower() != expected_slug_norm:
            continue
        if new_run.project_slug.strip().lower() != expected_slug_norm:
            continue
        new_val = validity_by_id.get(superseded_by_id)
        if new_val is not None and new_val.is_hidden and new_val.state != "superseded":
            continue
        if old_run is not None:
            if not _is_strictly_later(new_run, old_run):
                continue
        elif started_after_stored(new_run, evidence_stored_at.get(entity_id, "")) != AFTER:
            continue
        adj.setdefault(entity_id, []).append(superseded_by_id)

    return set(adj.keys())


def _evidence_stored_at(manifests: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """run id -> when the last of its cell evidence was stored; "" when that is not recorded."""
    stamps: dict[str, list[str]] = {}
    for m in manifests:
        stamps.setdefault(str(m.get("run_id", "")), []).append(str(m.get("created_at") or ""))
    return {rid: "" if "" in found else max(found) for rid, found in stamps.items()}


PRECISION_BLOCKING_FLAGS = frozenset(
    {
        "tensor_dtype_missing_key",
        "tensor_dtype_undeclared_key",
        "tensor_dtype_mismatch",
        "tensor_dtype_upcast_mismatch",
        "precision_partition_unqualified",
        "precision_qualification_missing",
        "precision_qualification_failed",
    }
)


def _canonical_wire_dtype(dt: str) -> str:
    if dt == STRING_DTYPE:
        return STRING_DTYPE
    try:
        return normalize_dtype_str(dt)
    except ValueError:
        return dt


def _decode_bf16_void_array(arr: np.ndarray) -> np.ndarray:
    raw_u16 = np.ascontiguousarray(arr).view(np.uint16)
    return (np.asarray(raw_u16, dtype=np.uint32) << 16).view(np.dtype(np.float32))


def _load_bundle_arrays(store: ParityStore, bundle_sha: str) -> dict[str, np.ndarray]:
    npz_bytes = store.get_bytes(bundle_sha)
    with np.load(io.BytesIO(npz_bytes), allow_pickle=False) as z:
        return {k: np.asarray(z[k]) for k in sorted(z.files)}


def _is_exact_only_value(val: np.ndarray | StringArray) -> bool:
    if isinstance(val, StringArray):
        return True
    return val.dtype.kind == "b" or val.dtype == np.int64 or val.dtype.kind in ("U", "S", "T")


def _array_dtype_str(val: np.ndarray | StringArray) -> str:
    return STRING_DTYPE if isinstance(val, StringArray) else val.dtype.str


def _array_le_dtype(val: np.ndarray | StringArray) -> Any:
    return STRING_DTYPE if isinstance(val, StringArray) else val.dtype.newbyteorder("<")


def _extract_entries_with_dtypes(
    raw_npz: Mapping[str, np.ndarray],
    descriptors: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[dict[str, np.ndarray | StringArray], dict[str, str]]:
    if descriptors is None:
        out: dict[str, np.ndarray | StringArray] = {}
        dtypes_out: dict[str, str] = {}
        for k, arr in raw_npz.items():
            if arr.dtype == np.dtype(RAW_VOID_BF16_DTYPE):
                raise ValueError(
                    f"Raw {RAW_VOID_BF16_DTYPE} array {k!r} without bfloat16 descriptor"
                )
            if arr.dtype == np.bool_:
                RawArray("|b1", arr.shape, arr.tobytes("C"))
            out[k] = arr
            dtypes_out[k] = _array_dtype_str(arr)
        return out, dtypes_out
    out = {}
    dtypes_out = {}
    for arr_name in sorted(descriptors):
        meta = descriptors[arr_name]
        if meta.get("dtype") == STRING_DTYPE:
            mnames = meta["member_names"]
            off_key = str(mnames[0])[:-4]
            utf_key = str(mnames[1])[:-4]
            off_arr = raw_npz[off_key]
            utf_arr = raw_npz[utf_key]
            out[arr_name] = StringArray.from_parts(
                RawArray("<i8", off_arr.shape, off_arr.tobytes("C")),
                RawArray("|u1", utf_arr.shape, utf_arr.tobytes("C")),
                shape=meta["shape"],
            )
            dtypes_out[arr_name] = STRING_DTYPE
        else:
            mkey = str(meta["member_name"])[:-4]
            arr = raw_npz[mkey]
            norm_meta_dt = _canonical_wire_dtype(str(meta.get("dtype", "")))
            if norm_meta_dt == BF16_DTYPE:
                if arr.dtype != np.dtype(RAW_VOID_BF16_DTYPE):
                    raise ValueError(
                        f"Expected {RAW_VOID_BF16_DTYPE} for bfloat16 array {arr_name!r}, got {arr.dtype}"
                    )
                out[arr_name] = _decode_bf16_void_array(arr)
                dtypes_out[arr_name] = BF16_DTYPE
            else:
                if arr.dtype == np.dtype(RAW_VOID_BF16_DTYPE):
                    raise ValueError(
                        f"Raw {RAW_VOID_BF16_DTYPE} array {arr_name!r} without bfloat16 descriptor"
                    )
                if arr.dtype == np.bool_:
                    RawArray("|b1", arr.shape, arr.tobytes("C"))
                out[arr_name] = arr
                dtypes_out[arr_name] = _array_dtype_str(arr)
    return out, dtypes_out


def _extract_entries_from_npz(
    raw_npz: Mapping[str, np.ndarray],
    descriptors: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, np.ndarray | StringArray]:
    return _extract_entries_with_dtypes(raw_npz, descriptors)[0]


def _load_bundle_entries_with_dtypes(
    store: ParityStore,
    bundle_sha: str,
    descriptors: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[dict[str, np.ndarray | StringArray], dict[str, str]]:
    raw_npz = _load_bundle_arrays(store, bundle_sha)
    return _extract_entries_with_dtypes(raw_npz, descriptors)


def _load_bundle_entries(
    store: ParityStore,
    bundle_sha: str,
    descriptors: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, np.ndarray | StringArray]:
    return _load_bundle_entries_with_dtypes(store, bundle_sha, descriptors)[0]


def _compare_bitwise_with_dtypes(
    ours_a: np.ndarray | StringArray,
    ref_a: np.ndarray | StringArray,
    ours_dt: str,
    ref_dt: str,
    *,
    allow_all_nonfinite_matching_masks: bool = False,
) -> BitwiseComparisonResult:
    bw = compare_bitwise(
        ours_a, ref_a, allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks
    )
    c_ours = _canonical_wire_dtype(ours_dt)
    c_ref = _canonical_wire_dtype(ref_dt)
    if c_ours != c_ref:
        return BitwiseComparisonResult(
            equal=False,
            dtype_ours=c_ours,
            dtype_ref=c_ref,
            shape_ours=bw.shape_ours,
            shape_ref=bw.shape_ref,
            n_differing_bytes=bw.n_differing_bytes,
            n_bytes=bw.n_bytes,
            degenerate=bw.degenerate,
            reason=bw.reason or f"dtype mismatch: ours={c_ours} vs ref={c_ref}",
        )
    return bw


def _compare_within_tolerance_with_dtypes(
    ours_a: np.ndarray | StringArray,
    ref_a: np.ndarray | StringArray,
    ours_dt: str,
    ref_dt: str,
    *,
    atol: float,
    rtol: float,
    allow_all_nonfinite_matching_masks: bool = False,
) -> ElementwiseComparisonResult:
    ew = compare_within_tolerance(
        ours_a,
        ref_a,
        atol=atol,
        rtol=rtol,
        allow_all_nonfinite_matching_masks=allow_all_nonfinite_matching_masks,
    )
    c_ours = _canonical_wire_dtype(ours_dt)
    c_ref = _canonical_wire_dtype(ref_dt)
    if c_ours != c_ref:
        return ElementwiseComparisonResult(
            within_tolerance=False,
            max_abs_diff=None,
            max_rel_diff=None,
            mean_abs_diff=None,
            n_exceeding=ew.n_elements,
            n_elements=ew.n_elements,
            atol=atol,
            rtol=rtol,
            dtype_ours=c_ours,
            dtype_ref=c_ref,
            shape_ours=ew.shape_ours,
            shape_ref=ew.shape_ref,
            nonfinite_mismatch=ew.nonfinite_mismatch,
            degenerate=ew.degenerate,
            dtype_mismatch=True,
            reason=ew.reason or f"dtype mismatch: ours={c_ours} vs ref={c_ref}",
        )
    return ew


def _find_component(declaration: Mapping[str, Any], component_id: str) -> Mapping[str, Any] | None:
    for comp in declaration.get("component", ()) or ():
        if isinstance(comp, Mapping) and str(comp.get("id", "")) == component_id:
            return comp
    return None


def evaluate_tensor_dtypes(
    ours_actual_dtypes: Mapping[str, str],
    *,
    effective_use: Mapping[str, Any] | None,
    component: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce ``[[use]].tensor_dtypes`` and ``[[component]].precision_partition.preserve_dtypes``."""
    use_td = effective_use.get("tensor_dtypes") if isinstance(effective_use, Mapping) else None
    pp = (
        component.get("precision_partition")
        if isinstance(component, Mapping)
        and isinstance(component.get("precision_partition"), Mapping)
        else None
    )
    pres_td = (
        pp.get("preserve_dtypes")
        if pp is not None and isinstance(pp.get("preserve_dtypes"), Mapping)
        else None
    )
    if not isinstance(use_td, Mapping) and not isinstance(pres_td, Mapping):
        return {"flags": [], "upcast_keys": []}

    expected: dict[str, str] = {}
    if isinstance(pres_td, Mapping):
        for k, v in pres_td.items():
            expected[str(k)] = _canonical_wire_dtype(str(v))
    if isinstance(use_td, Mapping):
        for k, v in use_td.items():
            expected[str(k)] = _canonical_wire_dtype(str(v))

    allow_upcast = (
        bool(effective_use.get("allow_higher_precision_cast", False))
        if isinstance(effective_use, Mapping)
        else False
    )
    has_use_td = isinstance(use_td, Mapping)
    strict_keys = (
        bool(effective_use["strict_tensor_keys"])
        if isinstance(effective_use, Mapping)
        and effective_use.get("strict_tensor_keys") is not None
        else has_use_td
    )

    norm_actual = {str(k): _canonical_wire_dtype(str(v)) for k, v in ours_actual_dtypes.items()}
    flags: list[str] = []
    upcast_keys: list[str] = []

    if any(k not in norm_actual for k in expected):
        flags.append("tensor_dtype_missing_key")
    if strict_keys and any(k not in expected for k in norm_actual):
        flags.append("tensor_dtype_undeclared_key")

    for k in sorted(set(expected) & set(norm_actual)):
        exp_dt = expected[k]
        act_dt = norm_actual[k]
        if act_dt == exp_dt:
            continue
        if (
            act_dt in FLOATING_WIDTH_RANK
            and exp_dt in FLOATING_WIDTH_RANK
            and FLOATING_WIDTH_RANK[act_dt] > FLOATING_WIDTH_RANK[exp_dt]
        ):
            if allow_upcast:
                upcast_keys.append(k)
            elif "tensor_dtype_upcast_mismatch" not in flags:
                flags.append("tensor_dtype_upcast_mismatch")
        elif "tensor_dtype_mismatch" not in flags:
            flags.append("tensor_dtype_mismatch")

    return {"flags": flags, "upcast_keys": upcast_keys}


def _allowed_mask_keys(declared_kind: str, use: Mapping[str, Any]) -> tuple[str, ...]:
    """``mask_key`` of a declared metric; also of a built-in one that refuses stored masks."""
    if _is_custom_metric_use(use) or declared_kind in ("distributional", "association"):
        return _mask_keys_from_use(use)
    return ()


def _reject_non_float_for_kind(
    declared_kind: str,
    use_id: str,
    arrays_map: Mapping[str, np.ndarray | StringArray],
    *,
    allow_mask_keys: Sequence[str] = (),
    allow_categorical: bool = False,
) -> None:
    if declared_kind in ("bitwise", "behavioural"):
        return
    if allow_categorical and declared_kind == "approximate":
        return
    mask_set = {str(k) for k in allow_mask_keys if str(k)}
    for arr_name, val in sorted(arrays_map.items()):
        if isinstance(val, StringArray) or getattr(val, "dtype", None) == STRING_DTYPE:
            raise ParityValidationError(
                [
                    ValidationIssue(
                        f"use[{use_id}]",
                        "G10_NON_FLOAT_KIND",
                        f"string/bool/int64 array {arr_name!r} ({_array_dtype_str(val)}) is forbidden under "
                        f"parity_kind={declared_kind!r}; only bitwise or behavioural apply (§3.4)",
                    )
                ]
            )
        if _is_exact_only_value(val):
            if arr_name in mask_set or arr_name == "mask" or arr_name.endswith("_mask"):
                continue
            raise ParityValidationError(
                [
                    ValidationIssue(
                        f"use[{use_id}]",
                        "G10_NON_FLOAT_KIND",
                        f"string/bool/int64 array {arr_name!r} ({_array_dtype_str(val)}) is forbidden under "
                        f"parity_kind={declared_kind!r}; only bitwise or behavioural apply (§3.4)",
                    )
                ]
            )


def _get_scipy_version() -> str:
    try:
        import importlib

        scipy_mod = importlib.import_module("scipy")
        return str(getattr(scipy_mod, "__version__", ""))
    except ImportError:
        pass
    try:
        import importlib.metadata

        return str(importlib.metadata.version("scipy"))
    except Exception:
        return "unavailable"


def extract_declared_metrics(declaration: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract canonical ``declared_metrics`` metadata keyed by ``use_id`` for non-builtin metrics."""
    parity_sec = declaration.get("parity")
    parity_mode = (
        str(parity_sec.get("mode", "confirmatory")).strip()
        if isinstance(parity_sec, Mapping)
        else "confirmatory"
    )
    uses: list[tuple[str, Mapping[str, Any]]] = []
    for u in declaration.get("use", ()) or ():
        if isinstance(u, Mapping) and u.get("id"):
            uses.append((str(u["id"]), u))
            pa = u.get("precision_amplification")
            if isinstance(pa, Mapping) and isinstance(pa.get("fallback_use"), Mapping):
                fb = pa["fallback_use"]
                uses.append((str(fb.get("id") or u["id"]), fb))
    for cell in declaration.get("cell_plan", ()) or ():
        if isinstance(cell, Mapping):
            inc = cell.get("incompatibility")
            if isinstance(inc, Mapping) and isinstance(inc.get("fallback_use"), Mapping):
                fb = inc["fallback_use"]
                fb_id = str(fb.get("id") or cell.get("use_id") or "")
                if fb_id:
                    uses.append((fb_id, fb))

    out: dict[str, dict[str, Any]] = {}
    for uid, u in sorted(uses, key=lambda item: item[0]):
        m = u.get("metric")
        if not isinstance(m, Mapping):
            continue
        parsed = parse_use_metric_spec(m, parity_mode=parity_mode, prefix=f"use[{uid}].metric")
        if parsed["source"] == "builtin":
            continue
        entry: dict[str, Any] = {
            "use_id": uid,
            "metric_id": parsed["id"],
            "source": parsed["source"],
            "impl": parsed["impl"],
            "sha256": parsed["sha256"],
            "requires_scipy": bool(parsed["requires_scipy"]),
            "stochastic": bool(parsed["stochastic"]),
            "pooling_layout": parsed["pooling_layout"],
            "kwargs": dict(parsed["kwargs"]),
            "kwargs_sha256": parsed["kwargs_sha256"],
        }
        if parsed["source"] == "entry_point":
            if parsed["package"]:
                entry["package"] = parsed["package"]
            if parsed["version"]:
                entry["version"] = parsed["version"]
            if parsed["entry_point"]:
                entry["entry_point"] = parsed["entry_point"]
            if parsed["wheel_sha256"]:
                entry["wheel_sha256"] = parsed["wheel_sha256"]
        else:
            entry["file"] = parsed["file"]
            entry["attr"] = parsed["attr"]
        out[uid] = entry
    for uid, u in sorted(uses, key=lambda item: item[0]):
        df = u.get("decision_function")
        if not isinstance(df, str) or not df.strip():
            continue
        parsed_df, df_issues = parse_decision_function_spec(df)
        if df_issues or parsed_df.get("source") != "file_pinned":
            continue
        sha = str(parsed_df["sha256"]).lower()
        key = uid if uid not in out else f"{uid}::decision_function"
        out[key] = {
            "use_id": uid,
            "metric_id": "decision_function",
            "source": "file_pinned",
            "impl": parsed_df["impl"],
            "sha256": sha,
            "file": parsed_df["file"],
            "attr": parsed_df["attr"],
            "requires_scipy": False,
            "stochastic": False,
            "pooling_layout": "concat_axis0",
            "kwargs": {},
            "kwargs_sha256": hashlib.sha256(b"{}").hexdigest(),
        }
    return out


def _collect_repo_roots_for_isolation(
    declaration: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    target_roots: list[str] = []
    impl_sec = declaration.get("implementation")
    if isinstance(impl_sec, Mapping):
        repo_val = impl_sec.get("repo")
        if isinstance(repo_val, str) and repo_val.strip():
            target_roots.append(repo_val.strip())
    ref_roots: list[str] = []
    for ref in declaration.get("reference", ()) or ():
        if isinstance(ref, Mapping):
            ident = ref.get("identity")
            if isinstance(ident, Mapping):
                r_val = ident.get("repo")
                if isinstance(r_val, str) and r_val.strip():
                    ref_roots.append(r_val.strip())
    return target_roots, ref_roots


def _check_metric_env_blobs_corroboration(
    store: ParityStore,
    declared_metrics: Mapping[str, Mapping[str, Any]],
    evidence_runs_summary: Sequence[Mapping[str, Any]],
    manifests: Sequence[Mapping[str, Any]],
    *,
    replay: bool,
) -> None:
    """If an evidence run's env_blob captured a plugin package, verify its version matches."""
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version

    ep_metrics = [
        m
        for m in declared_metrics.values()
        if m.get("source") == "entry_point" and m.get("package") and m.get("version")
    ]
    if not ep_metrics:
        return

    env_shas: set[str] = set()
    for er in evidence_runs_summary:
        eb = er.get("env_blob_sha256")
        if isinstance(eb, str) and is_sha256_hex(eb.strip().lower()):
            env_shas.add(eb.strip().lower())
    for m in manifests:
        reb = m.get("ref_env_blob_sha256")
        if isinstance(reb, str) and is_sha256_hex(reb.strip().lower()):
            env_shas.add(reb.strip().lower())

    for sha in sorted(env_shas):
        if not store.has(sha):
            continue
        try:
            blob = json.loads(store.get_bytes(sha).decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        pkgs = blob.get("packages") if isinstance(blob, Mapping) else None
        if not isinstance(pkgs, Mapping):
            continue
        norm_pkgs = {
            canonicalize_name(str(k)): str(v) for k, v in pkgs.items() if isinstance(k, str)
        }
        for m in ep_metrics:
            pkg_norm = canonicalize_name(str(m["package"]).partition("[")[0])
            if pkg_norm not in norm_pkgs:
                continue
            env_ver = norm_pkgs[pkg_norm]
            decl_ver = str(m["version"])
            mismatch = False
            try:
                mismatch = Version(env_ver) != Version(decl_ver)
            except InvalidVersion:
                mismatch = env_ver.strip() != decl_ver.strip()
            if mismatch:
                msg = (
                    f"METRIC_ENV_DRIFT: evidence run env_blob {sha[:12]} recorded "
                    f"{pkg_norm}=={env_ver}, expected declared {decl_ver}"
                )
                if replay:
                    raise ParityVerifyError(msg)
                raise ParityGradeError(msg)


def _finite_or_none(val: float | None) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return float(val)


#: What the registered declaration's "results exist" clock reads (§3.17.1, §3.17.3). Evidence runs (a
#: manifest or a declared cell run names them) only: pilot runs are not enumerated, because the catalogue
#: has no keyed query for the runs that name a record. A run row carries ``declaration_blob_sha256``, but
#: finding pilots by version sha would need a full scan of the runs table (``run_sql``, index backend only,
#: not the cool tier) and would still miss a pilot whose anchoring failed. That scan is not done here. A
#: prospective reading is therefore only as strong as the evidence runs enumerated.
REGISTRATION_BASIS = "evidence_runs_only"


def _prior_records_count(
    store: ParityStore, declaration: Mapping[str, Any], record_id: str, *, up_to: str | None = None
) -> int:
    """``prior_records_on_pair`` (§3.17.1): read from the store index, or the scan if it cannot answer.

    The index answers only when every declaration version on disk has a ledger entry. Otherwise the
    scan decides, so a store declared before WP02 is never silently undercounted.

    ``up_to`` is the mark of a replay: the integrity check then reads the ledger only to that entry, and
    never falls back to the unbounded scan, so an entry appended after the grade cannot fail the replay.
    """
    try:
        indexed = indexed_prior_count(store.root, declaration, record_id, up_to=up_to)
    except PriorDeclarationBlobError as exc:
        raise ParityDeclareError(str(exc)) from exc
    if indexed is not None:
        return indexed
    return _count_prior_records_on_pair(store, declaration, record_id)


def _count_prior_records_on_pair(
    store: ParityStore,
    declaration: Mapping[str, Any],
    current_record_id: str,
) -> int:
    """Count distinct other record_ids in store sharing (implementation.repo, comparator identity) (§3.17.1)."""
    decl_root = store.root / "declarations"
    if not decl_root.is_dir():
        return 0
    target_key = pair_identity_key(declaration)
    if not target_key[0]:
        return 0
    target_pk = pair_key_string(target_key)
    # When the parity ledger chain is intact, skip reading blobs that a ledger entry already
    # classifies under a different comparator pair (#3699). Blobs of counted records (matching
    # pair) and unledgered blobs are still opened and verified loudly.
    ledger_pairs: dict[tuple[str, str], str] = {}
    try:
        if verify_chain(store.root).ok:
            for entry in read_entries(store.root):
                if entry.kind == KIND_DECLARATION:
                    ledger_pairs[(entry.record_id, entry.declaration_sha256)] = entry.pair_key
    except ParityLedgerError:
        ledger_pairs = {}
    count = 0
    for rec_dir in sorted(decl_root.iterdir()):
        if not rec_dir.is_dir() or rec_dir.name == current_record_id:
            continue
        meta_files: list[Path] = []
        first_file = rec_dir / "first.json"
        if first_file.is_file():
            meta_files.append(first_file)
        for jf in sorted(rec_dir.glob("*.json")):
            if jf != first_file:
                meta_files.append(jf)
        matched = False
        for mf in meta_files:
            try:
                meta = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ParityDeclareError(
                    f"Failed to read prior declaration metadata {mf}: {exc}"
                ) from exc
            if not isinstance(meta, Mapping):
                raise ParityDeclareError(f"Prior declaration metadata {mf} must be a JSON object")
            decl_sha = meta.get("declaration_sha256")
            if not isinstance(decl_sha, str) or not decl_sha.strip():
                raise ParityDeclareError(
                    f"Prior declaration metadata {mf} missing valid declaration_sha256"
                )
            ledger_pk = ledger_pairs.get((rec_dir.name, decl_sha))
            if ledger_pk is not None and ledger_pk != target_pk:
                continue
            try:
                other_decl = tomllib.loads(store.get_bytes(decl_sha).decode("utf-8"))
            except (
                FileNotFoundError,
                ValueError,
                UnicodeDecodeError,
                tomllib.TOMLDecodeError,
            ) as exc:
                raise ParityDeclareError(prior_blob_error_message(decl_sha, mf, exc)) from exc
            if pair_identity_key(other_decl) == target_key:
                matched = True
                break
        if matched:
            count += 1
    return count


def _target_revisions_from_decl(declaration: Mapping[str, Any], impl_rev: str) -> dict[str, Any]:
    ref_entry = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    return {
        "implementation": impl_rev,
        "reference": {
            "id": ref_entry.get("id"),
            "kind": ref_entry.get("kind"),
            "identity": ref_entry.get("identity", {}),
        },
        "registry_id": declaration.get("registry", {}).get("registry_id"),
    }


def _resolve_basis_evidence_dump_sha(
    tol: Mapping[str, Any],
    declaration: Mapping[str, Any],
    ref_kind: str,
    ref_entry: Mapping[str, Any],
) -> tuple[bool, str | None]:
    be = tol.get("basis_evidence")
    if not isinstance(be, Mapping):
        return False, None
    raw_sha = be.get("dump_sha256")
    if isinstance(raw_sha, str) and raw_sha.strip():
        return True, raw_sha.strip().lower()
    if raw_sha is not None:
        return True, str(raw_sha)
    ref_id = be.get("reference_id") or be.get("ref_id")
    if isinstance(ref_id, str) and ref_id.strip():
        for ref in declaration.get("reference", ()):
            if isinstance(ref, Mapping) and ref.get("id") == ref_id:
                if ref.get("kind") == "sealed_dump":
                    ident = ref.get("identity", {})
                    dsha = ident.get("dump_sha256") if isinstance(ident, Mapping) else None
                    return True, str(dsha).strip().lower() if isinstance(
                        dsha, str
                    ) and dsha.strip() else None
                return False, None
    if (
        be.get("kind") == "sealed_dump"
        or be.get("ref_kind") == "sealed_dump"
        or be.get("reference_kind") == "sealed_dump"
    ):
        if ref_kind == "sealed_dump":
            ident = ref_entry.get("identity", {})
            dsha = ident.get("dump_sha256") if isinstance(ident, Mapping) else None
            return True, str(dsha).strip().lower() if isinstance(
                dsha, str
            ) and dsha.strip() else None
        return True, None
    return False, None


def _load_loaded_files_for_run(
    store: ParityStore,
    run_id: str,
    cache: dict[str, Mapping[str, Any] | None] | None = None,
) -> Mapping[str, Any] | None:
    if not run_id:
        return None
    if cache is not None and run_id in cache:
        return cache[run_id]
    try:
        lf = load_loaded_files(store.root, run_id)
    except (ExitShimError, ValueError, OSError):
        lf = None
    if cache is not None:
        cache[run_id] = lf
    return lf


def _extract_evidence_script_refs(
    manifest: Mapping[str, Any] | None = None,
    run: Run | None = None,
    loaded_files: Mapping[str, Any] | None = None,
) -> tuple[list[Path], list[str]]:
    import shlex

    paths: list[Path] = []
    seen_paths: set[str] = set()
    shas: list[str] = []
    seen_shas: set[str] = set()

    def _add_path(raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        cand = Path(raw.strip())
        if cand.suffix != ".py" and "/" not in raw and "\\" not in raw:
            return
        if cand.exists() and cand.is_file():
            res = cand.resolve()
            key = str(res)
            if key not in seen_paths:
                seen_paths.add(key)
                paths.append(res)
                digest = hashlib.sha256(res.read_bytes()).hexdigest()
                if digest not in seen_shas:
                    seen_shas.add(digest)
                    shas.append(digest)

    if isinstance(manifest, Mapping):
        for k in ("evidence_script_path", "script_path"):
            _add_path(manifest.get(k))
        rsha = manifest.get("evidence_script_sha256")
        if isinstance(rsha, str) and is_sha256_hex(rsha.strip().lower()):
            s = rsha.strip().lower()
            if s not in seen_shas:
                seen_shas.add(s)
                shas.append(s)
    if isinstance(loaded_files, Mapping):
        _add_path(loaded_files.get("evidence_script_path"))
        _add_path(loaded_files.get("script_path"))
    if run is not None:
        for tok in getattr(run, "argv", ()) or ():
            _add_path(tok)
        cmd = getattr(run, "command", None)
        if isinstance(cmd, str) and cmd.strip():
            try:
                for tok in shlex.split(cmd):
                    _add_path(tok)
            except ValueError:
                pass
    return paths, shas


def _resolve_first_nc_run_ids_by_use(
    store: ParityStore,
    *,
    record_id: str,
    nc_run_ids_by_use: Mapping[str, list[str]],
    stored_result: Mapping[str, Any] | None,
    recorded_first: Mapping[str, Sequence[str]] | None,
    replay: bool,
    effective_baseline_sha: str | None,
    decl_sha: str,
    effective_baseline_decl: Mapping[str, Any] | None,
    ledger_entries: Sequence[Any],
    catalog_dir: Path | None,
    standalone_runs: Mapping[str, Run],
) -> dict[str, list[str]]:
    if replay and recorded_first is not None:
        return {str(k): [str(r) for r in v] for k, v in recorded_first.items()}
    before, unknown_uses = _controls_before_amendment(
        store,
        record_id=record_id,
        effective_baseline_sha=effective_baseline_sha,
        decl_sha=decl_sha,
        ledger_entries=ledger_entries,
        catalog_dir=catalog_dir,
        standalone_runs=standalone_runs,
    )

    def _chosen(found: dict[str, list[str]]) -> dict[str, list[str]]:
        # No other control takes the place of one whose order is unknown.
        return {**found, **{uid: [] for uid in unknown_uses}}

    if isinstance(stored_result, Mapping):
        gi = stored_result.get("grade_inputs")
        if isinstance(gi, Mapping):
            prev_first = gi.get("first_nc_run_ids_by_use")
            if isinstance(prev_first, Mapping) and prev_first:
                return _chosen(
                    {
                        str(k): [str(r) for r in v]
                        for k, v in prev_first.items()
                        if isinstance(v, Sequence)
                    }
                )
            prev_curr = gi.get("nc_run_ids_by_use")
            if isinstance(prev_curr, Mapping) and prev_curr:
                return _chosen(
                    {
                        str(k): [str(r) for r in v]
                        for k, v in prev_curr.items()
                        if isinstance(v, Sequence)
                    }
                )

    if before:
        base_use_ids = {
            str(u["id"])
            for u in (effective_baseline_decl or {}).get("use", ())
            if isinstance(u, Mapping) and u.get("id")
        }
        out: dict[str, list[str]] = {}
        for uid in sorted(base_use_ids or set(before)):
            if uid in before:
                out[uid] = before[uid]
            elif uid in nc_run_ids_by_use:
                out[uid] = list(nc_run_ids_by_use[uid])
        if out:
            return _chosen(out)
    return _chosen({k: list(v) for k, v in nc_run_ids_by_use.items()})


def _controls_before_amendment(
    store: ParityStore,
    *,
    record_id: str,
    effective_baseline_sha: str | None,
    decl_sha: str,
    ledger_entries: Sequence[Any],
    catalog_dir: Path | None,
    standalone_runs: Mapping[str, Run],
) -> tuple[dict[str, list[str]], set[str]]:
    """The control of each use recorded before the first amendment, and the uses with none knowable."""

    out: dict[str, list[str]] = {}
    unknown_uses: set[str] = set()
    if effective_baseline_sha and decl_sha != effective_baseline_sha:
        am_ts: datetime | None = None
        am_entry: Any = None
        after_base = False
        for ent in ledger_entries:
            if ent.kind == KIND_DECLARATION and ent.record_id == record_id:
                if ent.declaration_sha256 == effective_baseline_sha:
                    after_base = True
                    continue
                if after_base and ent.appended_at:
                    am_ts = _aware(ent.appended_at)
                    am_entry = ent
                    break
        safe_rid = validate_safe_store_segment(record_id, "record_id")
        nc_dir = store.root / "negative_controls" / safe_rid
        if am_ts is not None and nc_dir.is_dir():
            snaps_by_use: dict[str, list[tuple[datetime, str]]] = {}
            cand_rids: list[str] = []
            snap_payloads: list[tuple[str, str]] = []
            for p in sorted(nc_dir.glob("*.json")):
                try:
                    pl = json.loads(p.read_text(encoding="utf-8"))
                except (ValueError, UnicodeDecodeError, OSError):
                    continue
                if not isinstance(pl, Mapping) or not _is_nc_snapshot_path(p, pl):
                    continue
                uid = str(pl.get("use_id") or "").strip()
                nc_rid = str(pl.get("nc_run_id") or pl.get("run_id") or "").strip()
                if uid and nc_rid:
                    snap_payloads.append((uid, nc_rid))
                    if nc_rid not in cand_rids:
                        cand_rids.append(nc_rid)
            if cand_rids:
                snap_runs = (
                    _load_runs_by_id(catalog_dir, cand_rids) if catalog_dir is not None else {}
                )
                for uid, nc_rid in snap_payloads:
                    r_obj = snap_runs.get(nc_rid) or standalone_runs.get(nc_rid)
                    if r_obj is None:
                        continue
                    r_dt = _aware(r_obj.timestamp)
                    ledger = {e.entry_id: e for e in ledger_entries}
                    order = run_vs_entry(r_obj, am_entry, ledger, store.root)
                    if order.value == UNKNOWN:
                        unknown_uses.add(uid)
                        note_stays(nc_rid, am_entry, order)
                    if order.value == BEFORE:
                        snaps_by_use.setdefault(uid, []).append((r_dt, nc_rid))
                for uid, found in snaps_by_use.items():
                    out[uid] = [sorted(found, key=lambda x: x[0])[-1][1]]
    return out, unknown_uses


def _resolve_decision_fn(
    spec: str,
    *,
    record_root: Path | None = None,
    store: ParityStore | None = None,
    prefer_cas_metrics: bool = False,
) -> Callable[[Any], Any] | None:
    return resolve_decision_fn(
        spec, record_root=record_root, store=store, prefer_cas_metrics=prefer_cas_metrics
    )


def _has_unknown_input_prefix(raw_map: Mapping[str, Any], corpus_set: set[str]) -> bool:
    if any(isinstance(v, Mapping) for v in raw_map.values()):
        return any(not is_sha256_hex(str(k)) or str(k) not in corpus_set for k in raw_map)
    for raw_k in raw_map:
        key_s = str(raw_k)
        if "/" in key_s:
            prefix = key_s.split("/", 1)[0]
            if is_sha256_hex(prefix) and prefix not in corpus_set:
                return True
    return False


def _expand_per_input_member_map(
    raw_map: Mapping[str, Any],
    inp_sha: str,
) -> tuple[dict[str, str], bool]:
    has_nested = any(isinstance(v, Mapping) for v in raw_map.values())
    if has_nested:
        for k, v in raw_map.items():
            if not is_sha256_hex(str(k)) or not isinstance(v, Mapping):
                return {}, False
        sub = raw_map.get(inp_sha)
        if sub is None:
            return {}, True
        out: dict[str, str] = {}
        for ok, rk in sub.items():
            if not isinstance(ok, str) or not isinstance(rk, str):
                return {}, False
            out[ok] = rk.replace("{input_sha256}", inp_sha)
        return out, True

    sha_prefixed: list[tuple[str, str]] = []
    unscoped: list[tuple[str, str]] = []
    for raw_k, raw_v in raw_map.items():
        ks = str(raw_k)
        vs = str(raw_v).replace("{input_sha256}", inp_sha)
        if "/" in ks and is_sha256_hex(ks.split("/", 1)[0]):
            sha_prefixed.append((ks, vs))
        else:
            unscoped.append((ks, vs))
    if sha_prefixed:
        out = dict(unscoped)
        prefix = f"{inp_sha}/"
        for ks, vs in sha_prefixed:
            if ks.startswith(prefix):
                out[ks[len(prefix) :]] = vs
        return out, True
    return dict(unscoped), True


def _resolve_per_input_sealed_dump_members(
    *,
    inp_sha: str,
    dump_all: Mapping[str, Any],
    decl_ref_members: Any,
    manifest_map_raw: Any,
) -> tuple[dict[str, str], bool]:
    if isinstance(decl_ref_members, Mapping) and decl_ref_members:
        required_map, ok_decl = _expand_per_input_member_map(decl_ref_members, inp_sha)
        if not ok_decl:
            return {}, False
    else:
        has_sha_prefixed_dump = any(
            "/" in k and is_sha256_hex(k.split("/", 1)[0]) for k in dump_all
        )
        if has_sha_prefixed_dump:
            prefix = f"{inp_sha}/"
            required_map = {k[len(prefix) :]: k for k in sorted(dump_all) if k.startswith(prefix)}
        else:
            required_map = {k: k for k in sorted(dump_all)}

    if manifest_map_raw is not None:
        if not isinstance(manifest_map_raw, Mapping):
            return {}, False
        manifest_map, ok_man = _expand_per_input_member_map(manifest_map_raw, inp_sha)
        if not ok_man or manifest_map != required_map:
            return {}, False
    return required_map, True


def _compared_dump_members(
    manifest: Mapping[str, Any], plan_cell: Mapping[str, Any], dump: Mapping[str, Any]
) -> set[str] | None:
    """The arrays of the sealed dump that this cell compares, paired as the grade pairs them.

    None, which is judged as all of them, when they cannot be told.
    """
    members = dump.get("members") or {}
    declared = plan_cell.get("reference_members")
    per_input = manifest.get("per_input")
    if not members:
        return None
    if not isinstance(per_input, Mapping) or not per_input:
        return {str(k) for k in declared.values()} if declared else set(members)
    found: set[str] = set()
    for inp_sha in per_input:
        pairs, ok = _resolve_per_input_sealed_dump_members(
            inp_sha=str(inp_sha),
            dump_all=members,
            decl_ref_members=declared,
            manifest_map_raw=None,
        )
        if not ok:
            return None
        found |= set(pairs.values())
    return found & set(members)


def _stored_dump_array(
    store: ParityStore,
    ref_entry: Mapping[str, Any],
    cache: dict[str, dict[str, np.ndarray | StringArray]],
    key: str,
) -> np.ndarray | StringArray | None:
    """One array of the declared sealed dump, or None when the dump cannot be read."""
    sha = str((ref_entry.get("identity") or {}).get("dump_sha256") or "").strip().lower()
    if sha not in cache:
        try:
            cache[sha] = load_sealed_dump_arrays(store, sha)
        except Exception:  # noqa: BLE001 - the cell's own evaluation reports what is wrong
            return None
    return cache[sha].get(key)


def _evaluate_per_input_manifest(
    *,
    manifest: Mapping[str, Any],
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    declared_kind: str,
    ref_kind: str,
    ref_entry: Mapping[str, Any],
    store: ParityStore,
    sealed_dump_cache: dict[str, dict[str, np.ndarray | StringArray]],
    sealed_dump_dtypes_cache: dict[str, dict[str, str]] | None = None,
    rid: str,
    m_sha: Any,
    input_key: tuple[tuple[str, ...], tuple[str, ...]],
    inp: Mapping[str, Any],
    ref_source: str | None,
    manifest_ev_level: str,
    bug_compatible: bool = False,
    effective_use: Mapping[str, Any] | None = None,
    g11_floor_cache: dict[str, dict[str, Any]] | None = None,
    loaded_files: Mapping[str, Any] | None = None,
    runs_by_id: Mapping[str, Run] | None = None,
    catalog_dir: Path | None = None,
    cell_earliest_ts: str | None = None,
    record_root: Path | None = None,
    prefer_cas_metrics: bool = False,
    own_path: OwnPath | None = None,
) -> dict[str, Any]:
    use_id = str(plan_cell["use_id"])
    use_obj = effective_use or next(
        (u for u in declaration.get("use", []) if u.get("id") == use_id), {}
    )
    if isinstance(inp, Mapping):
        in_o = list(inp.get("ours") or [])
        in_r = list(inp.get("reference") or [])
        if (
            in_o
            and in_r
            and in_o != in_r
            and not has_valid_input_transform(manifest, use_obj, ours_inputs=in_o, ref_inputs=in_r)
        ):
            return {
                "run_id": rid,
                "manifest_sha256": m_sha,
                "verdict": "inconclusive",
                "flags": ["input_mismatch"],
                "achieved_kinds": [],
                "max_abs_diff": None,
                "max_rel_diff": None,
                "saw_nonfinite_abs": True,
                "saw_nonfinite_rel": True,
                "per_array_metrics": {},
                "tolerance_ref": plan_cell.get("tolerance_id"),
                "n": 0,
                "nondegeneracy": {"status": "not_checked"},
                "input_key": input_key,
                "input_sha256": inp,
                "reference_source": ref_source,
                "evidence_level": manifest_ev_level,
            }
    csha = str(plan_cell.get("corpus_sha256", "")).strip()
    try:
        corpus_list = load_corpus_list(store, csha)
    except CorpusError:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "inconclusive",
            "flags": ["input_mismatch"],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    ours_npz: dict[str, np.ndarray] = {}
    ref_npz: dict[str, np.ndarray] = {}
    load_flag: str | None = None
    if manifest.get("ours_bundle_sha256"):
        try:
            ours_npz = _load_bundle_arrays(store, str(manifest["ours_bundle_sha256"]))
        except (FileNotFoundError, ValueError, KeyError, zipfile.BadZipFile, EOFError, OSError):
            load_flag = "digest_mismatch"
    if load_flag is None and manifest.get("reference_bundle_sha256"):
        try:
            ref_npz = _load_bundle_arrays(store, str(manifest["reference_bundle_sha256"]))
        except (FileNotFoundError, ValueError, KeyError, zipfile.BadZipFile, EOFError, OSError):
            load_flag = "digest_mismatch"

    if load_flag is not None:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "fail",
            "flags": [load_flag],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    per_input_map: Mapping[str, Any] = manifest.get("per_input", {})
    extra_inputs = set(per_input_map.keys()) - set(corpus_list)
    if extra_inputs:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "fail",
            "flags": ["fixture_mismatch"],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    corpus_set = set(corpus_list)
    decl_ref_members = plan_cell.get("reference_members")
    manifest_map_raw = manifest.get("reference_dump_keys")
    dump_all_pi: dict[str, Any] | None = None
    if ref_kind == "sealed_dump":
        authoritative_dump_sha = (
            str(ref_entry.get("identity", {}).get("dump_sha256", "")).strip().lower()
        )
        manifest_dump_sha = manifest.get("reference_dump_sha256")
        if not authoritative_dump_sha or (
            manifest_dump_sha is not None
            and str(manifest_dump_sha).strip().lower() != authoritative_dump_sha
        ):
            return {
                "run_id": rid,
                "manifest_sha256": m_sha,
                "verdict": "fail",
                "flags": ["fixture_mismatch"],
                "achieved_kinds": [],
                "max_abs_diff": None,
                "max_rel_diff": None,
                "saw_nonfinite_abs": True,
                "saw_nonfinite_rel": True,
                "per_array_metrics": {},
                "tolerance_ref": plan_cell.get("tolerance_id"),
                "n": 0,
                "nondegeneracy": {"status": "not_checked"},
                "input_key": input_key,
                "input_sha256": inp,
                "reference_source": ref_source,
                "evidence_level": manifest_ev_level,
            }
        try:
            if authoritative_dump_sha not in sealed_dump_cache:
                sealed_dump_cache[authoritative_dump_sha] = load_sealed_dump_arrays(
                    store, authoritative_dump_sha
                )
            if (
                sealed_dump_dtypes_cache is not None
                and authoritative_dump_sha not in sealed_dump_dtypes_cache
            ):
                sd_man = load_sealed_dump_manifest(store, authoritative_dump_sha)
                sealed_dump_dtypes_cache[authoritative_dump_sha] = {
                    str(k): str(v.get("dtype", ""))
                    for k, v in (sd_man.get("members") or {}).items()
                    if isinstance(v, Mapping)
                }
            dump_all_pi = sealed_dump_cache[authoritative_dump_sha]
            dump_dtypes_pi = (
                sealed_dump_dtypes_cache.get(authoritative_dump_sha, {})
                if sealed_dump_dtypes_cache is not None
                else {}
            )
        except (
            SealedDumpError,
            FileNotFoundError,
            ValueError,
            zipfile.BadZipFile,
            EOFError,
            OSError,
        ):
            return {
                "run_id": rid,
                "manifest_sha256": m_sha,
                "verdict": "fail",
                "flags": ["digest_mismatch"],
                "achieved_kinds": [],
                "max_abs_diff": None,
                "max_rel_diff": None,
                "saw_nonfinite_abs": True,
                "saw_nonfinite_rel": True,
                "per_array_metrics": {},
                "tolerance_ref": plan_cell.get("tolerance_id"),
                "n": 0,
                "nondegeneracy": {"status": "not_checked"},
                "input_key": input_key,
                "input_sha256": inp,
                "reference_source": ref_source,
                "evidence_level": manifest_ev_level,
            }
        bad_decl_prefix = (
            isinstance(decl_ref_members, Mapping)
            and bool(decl_ref_members)
            and _has_unknown_input_prefix(decl_ref_members, corpus_set)
        )
        bad_man_map = manifest_map_raw is not None and (
            not isinstance(manifest_map_raw, Mapping)
            or _has_unknown_input_prefix(manifest_map_raw, corpus_set)
        )
        if bad_decl_prefix or bad_man_map:
            return {
                "run_id": rid,
                "manifest_sha256": m_sha,
                "verdict": "fail",
                "flags": ["fixture_mismatch"],
                "achieved_kinds": [],
                "max_abs_diff": None,
                "max_rel_diff": None,
                "saw_nonfinite_abs": True,
                "saw_nonfinite_rel": True,
                "per_array_metrics": {},
                "tolerance_ref": plan_cell.get("tolerance_id"),
                "n": 0,
                "nondegeneracy": {"status": "not_checked"},
                "input_key": input_key,
                "input_sha256": inp,
                "reference_source": ref_source,
                "evidence_level": manifest_ev_level,
            }
    else:
        dump_dtypes_pi = {}
    comp_obj = _find_component(declaration, str(plan_cell.get("component_id", "")))
    decision_fn = (
        resolve_decision_fn(
            use_obj.get("decision_function"),
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
        )
        if declared_kind == "behavioural"
        else None
    )

    report_in_scope_refused = (
        bool(plan_cell["report_in_scope_refused"])
        if plan_cell.get("report_in_scope_refused") is not None
        else bool(use_obj.get("report_in_scope_refused", False))
    )
    compare_refusal_codes = (
        bool(plan_cell["compare_refusal_codes"])
        if plan_cell.get("compare_refusal_codes") is not None
        else bool(use_obj.get("compare_refusal_codes", False))
    )

    per_input_results: dict[str, dict[str, Any]] = {}
    n_agree = 0
    n_fail = 0
    n_missing = 0
    n_crashed = 0
    n_both_rejected = 0
    n_in_scope_refused = 0
    all_bitwise = True
    all_within_tol = True
    saw_degenerate = False
    saw_missing_tol = False
    g11_fail_flags: set[str] = set()
    tensor_dtype_fail_flags: set[str] = set()
    upcast_keys_pi: set[str] = set()
    saw_fixture_mismatch = False
    saw_input_mismatch = False
    saw_digest_mismatch = False
    saw_side_not_invoked = False
    saw_decision_undefined = False
    worst_abs: float | None = None
    worst_rel: float | None = None
    saw_nonfinite_abs = False
    saw_nonfinite_rel = False
    total_elems = 0
    degenerate_reasons: list[str] = []
    ours_batches_nd: list[dict[str, Any]] = []
    ref_batches_nd: list[dict[str, Any]] = []
    ours_dtypes_nd: list[Mapping[str, str]] = []
    ref_dtypes_nd: list[Mapping[str, str]] = []
    input_keys_nd: list[str] = []
    last_tol_nd: Mapping[str, Any] | None = None

    for inp_sha in corpus_list:
        entry = per_input_map.get(inp_sha)
        if not isinstance(entry, Mapping):
            n_missing += 1
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": "missing"}
            continue
        ours_side = entry["ours"]
        ref_side = entry.get("reference")
        ours_st = str(ours_side["status"])
        ref_st = str(ref_side["status"]) if isinstance(ref_side, Mapping) else "accepted"
        if ref_kind == "sealed_dump" and isinstance(ref_side, Mapping):
            assert dump_all_pi is not None
            req_map_st, map_ok_st = _resolve_per_input_sealed_dump_members(
                inp_sha=inp_sha,
                dump_all=dump_all_pi,
                decl_ref_members=decl_ref_members,
                manifest_map_raw=manifest_map_raw,
            )
            has_dump_outputs = bool(req_map_st) and all(
                rk in dump_all_pi for rk in req_map_st.values()
            )
            if not map_ok_st or (ref_st != "accepted" and has_dump_outputs):
                saw_fixture_mismatch = True
                n_fail += 1
                all_bitwise = False
                all_within_tol = False
                per_input_results[inp_sha] = {"agreed": False, "status": "fixture_mismatch"}
                continue
        # Without a `rejects_with` list nothing is a declared refusal: a stored "rejected" is a
        # crash, whoever wrote it.
        if "rejected" in (ours_st, ref_st) and not listed_rejections(use_obj):
            n_crashed += 1
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": "crashed"}
            continue
        status_ok, status_reason = compare_per_input_statuses(ours_st, ref_st)
        if ours_st == "rejected" or ref_st == "rejected":
            rej_sides = {
                side for side, st in (("ours", ours_st), ("reference", ref_st)) if st == "rejected"
            }
            g25_rej = check_g25_manifest(
                manifest,
                ours_arrays={},
                ref_arrays={},
                dump_arrays=None,
                ref_dump_keys={},
                use=use_obj,
                input_sha=inp_sha,
                rejection_mode=True,
                rejection_sides=rej_sides,
                is_sealed_ref=(ref_kind == "sealed_dump"),
                loaded_files=loaded_files,
            )
            rej_flags = list(g25_rej.get("flags") or [])
            if g25_rej.get("crashed"):
                n_crashed += 1
                n_fail += 1
                all_bitwise = False
                all_within_tol = False
                per_input_results[inp_sha] = {"agreed": False, "status": "crashed"}
                continue
            if "digest_mismatch" in rej_flags:
                saw_digest_mismatch = True
                n_fail += 1
                all_bitwise = False
                all_within_tol = False
                per_input_results[inp_sha] = {"agreed": False, "status": "digest_mismatch"}
                continue
            if g25_rej.get("verdict") == "inconclusive" or "side_not_invoked" in rej_flags:
                saw_side_not_invoked = True
                n_fail += 1
                all_bitwise = False
                all_within_tol = False
                per_input_results[inp_sha] = {"agreed": False, "status": "side_not_invoked"}
                continue
        if not status_ok:
            if (
                report_in_scope_refused
                and status_reason == "rejection_mismatch"
                and ours_st == "rejected"
                and ref_st == "accepted"
                and is_typed_refusal_in_rejects_with(ours_side, use_obj.get("rejects_with"))
            ):
                n_in_scope_refused += 1
                all_bitwise = False
                all_within_tol = False
                rc_raw = ours_side.get("refusal_code")
                entry_res: dict[str, Any] = {"agreed": False, "status": "in_scope_refused"}
                if isinstance(rc_raw, str) and rc_raw.strip():
                    entry_res["refusal_code"] = rc_raw.strip()
                per_input_results[inp_sha] = entry_res
                continue
            n_fail += 1
            if status_reason == "crashed":
                n_crashed += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": status_reason}
            continue
        if status_reason == "both_rejected":
            if compare_refusal_codes:
                codes_match, ours_rc, ref_rc = compare_per_input_refusal_codes(ours_side, ref_side)
                if codes_match:
                    n_agree += 1
                    n_both_rejected += 1
                    per_input_results[inp_sha] = {
                        "agreed": True,
                        "status": "both_rejected",
                        "refusal_code": ours_rc,
                    }
                else:
                    n_fail += 1
                    all_bitwise = False
                    all_within_tol = False
                    per_input_results[inp_sha] = {
                        "agreed": False,
                        "status": "refusal_code_mismatch",
                        "ours_refusal_code": ours_rc,
                        "reference_refusal_code": ref_rc,
                    }
                continue
            n_agree += 1
            n_both_rejected += 1
            per_input_results[inp_sha] = {"agreed": True, "status": "both_rejected"}
            continue

        # both_accepted
        try:
            ours_entries, ours_actual_dtypes = _extract_entries_with_dtypes(
                ours_npz, ours_side.get("arrays")
            )
            if ref_kind != "sealed_dump" and isinstance(ref_side, Mapping):
                ref_entries_bundle, ref_actual_dtypes_bundle = _extract_entries_with_dtypes(
                    ref_npz, ref_side.get("arrays")
                )
            else:
                ref_entries_bundle, ref_actual_dtypes_bundle = {}, {}
        except (ValueError, KeyError):
            saw_fixture_mismatch = True
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": "digest_mismatch"}
            continue

        dt_res_pi = evaluate_tensor_dtypes(
            ours_actual_dtypes, effective_use=use_obj, component=comp_obj
        )
        if dt_res_pi["flags"]:
            tensor_dtype_fail_flags.update(dt_res_pi["flags"])
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {
                "agreed": False,
                "status": dt_res_pi["flags"][0],
                "flags": list(dt_res_pi["flags"]),
            }
            continue
        if dt_res_pi["upcast_keys"]:
            upcast_keys_pi.update(dt_res_pi["upcast_keys"])

        ref_dump_keys_pi: dict[str, str] = {}
        if ref_kind == "sealed_dump":
            assert dump_all_pi is not None
            required_map, map_ok = _resolve_per_input_sealed_dump_members(
                inp_sha=inp_sha,
                dump_all=dump_all_pi,
                decl_ref_members=decl_ref_members,
                manifest_map_raw=manifest_map_raw,
            )
            missing_dump_members = [rk for rk in required_map.values() if rk not in dump_all_pi]
            if (
                not map_ok
                or not required_map
                or missing_dump_members
                or set(ours_entries.keys()) != set(required_map.keys())
            ):
                saw_fixture_mismatch = True
                n_fail += 1
                all_bitwise = False
                all_within_tol = False
                per_input_results[inp_sha] = {"agreed": False, "status": "fixture_mismatch"}
                continue
            ref_entries = {
                out_name: dump_all_pi[ref_key] for out_name, ref_key in required_map.items()
            }
            ref_actual_dtypes = {
                out_name: dump_dtypes_pi.get(ref_key) or _array_dtype_str(dump_all_pi[ref_key])
                for out_name, ref_key in required_map.items()
            }
            ref_dump_keys_pi = required_map
        else:
            ref_entries = ref_entries_bundle
            ref_actual_dtypes = ref_actual_dtypes_bundle

        if set(ours_entries.keys()) != set(ref_entries.keys()):
            saw_fixture_mismatch = True
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": "fixture_mismatch"}
            continue

        mask_keys_pi = _allowed_mask_keys(declared_kind, use_obj)
        allow_cat_pi = declared_kind == "approximate" and is_agreement_approximate_use(use_obj)
        _reject_non_float_for_kind(
            declared_kind,
            use_id,
            ours_entries,
            allow_mask_keys=mask_keys_pi,
            allow_categorical=allow_cat_pi,
        )
        _reject_non_float_for_kind(
            declared_kind,
            use_id,
            ref_entries,
            allow_mask_keys=mask_keys_pi,
            allow_categorical=allow_cat_pi,
        )
        validate_arrays_for_kind(
            declared_kind,
            [ours_entries, ref_entries],
            allow_mask_keys=mask_keys_pi,
            allow_complex=_is_custom_metric_use(use_obj),
            allow_categorical=allow_cat_pi,
        )
        ours_batches_nd.append(dict(ours_entries))
        ref_batches_nd.append(dict(ref_entries))
        ours_dtypes_nd.append(ours_actual_dtypes)
        ref_dtypes_nd.append(ref_actual_dtypes)
        input_keys_nd.append(inp_sha)

        g25_inp = check_g25_manifest(
            {**manifest, "input_sha256": {"ours": [inp_sha], "reference": [inp_sha]}},
            ours_arrays=ours_entries,
            ref_arrays=ref_entries,
            dump_arrays=dump_all_pi,
            ref_dump_keys=ref_dump_keys_pi,
            use=use_obj,
            input_sha=inp_sha,
            is_sealed_ref=(ref_kind == "sealed_dump"),
            loaded_files=loaded_files,
        )
        if g25_inp.get("verdict") is not None:
            g25_flags = list(g25_inp.get("flags") or [])
            if "fixture_mismatch" in g25_flags:
                saw_fixture_mismatch = True
                g25_status = "fixture_mismatch"
            elif "input_mismatch" in g25_flags:
                saw_input_mismatch = True
                g25_status = "input_mismatch"
            elif "digest_mismatch" in g25_flags:
                saw_digest_mismatch = True
                g25_status = "digest_mismatch"
            elif g25_inp.get("crashed"):
                n_crashed += 1
                g25_status = "crashed"
            else:
                saw_side_not_invoked = True
                g25_status = g25_flags[0] if g25_flags else "side_not_invoked"
            n_fail += 1
            all_bitwise = False
            all_within_tol = False
            per_input_results[inp_sha] = {"agreed": False, "status": g25_status}
            continue

        if declared_kind == "behavioural":
            if decision_fn is None:
                saw_decision_undefined = True
                n_fail += 1
                per_input_results[inp_sha] = {"agreed": None, "status": "decision_undefined"}
            else:
                arg_o = (
                    next(iter(ours_entries.values())) if len(ours_entries) == 1 else ours_entries
                )
                arg_r = next(iter(ref_entries.values())) if len(ref_entries) == 1 else ref_entries
                try:
                    dec_o = decision_fn(arg_o)
                    dec_r = decision_fn(arg_r)
                except Exception:
                    n_crashed += 1
                    n_fail += 1
                    all_bitwise = False
                    all_within_tol = False
                    per_input_results[inp_sha] = {"agreed": False, "status": "crashed"}
                    continue
                ok = decisions_equal(dec_o, dec_r)
                if ok:
                    n_agree += 1
                else:
                    n_fail += 1
                per_input_results[inp_sha] = {
                    "agreed": ok,
                    "status": "agree" if ok else "disagree",
                }
            continue

        inp_bw_ok = True
        inp_tol_ok = True
        inp_deg = False
        for arr_name in sorted(ours_entries):
            ours_a = ours_entries[arr_name]
            ref_a = ref_entries[arr_name]
            ours_dt = ours_actual_dtypes.get(arr_name, _array_dtype_str(ours_a))
            ref_dt = ref_actual_dtypes.get(arr_name, _array_dtype_str(ref_a))
            bw = _compare_bitwise_with_dtypes(
                ours_a,
                ref_a,
                ours_dt,
                ref_dt,
                allow_all_nonfinite_matching_masks=bug_compatible,
            )
            if not bw.equal:
                inp_bw_ok = False
                all_bitwise = False
            if bw.degenerate or ours_a.size == 0 or ref_a.size == 0:
                inp_deg = True
                saw_degenerate = True
                reason_txt = (
                    f"{inp_sha[:8]}/{arr_name}: {bw.reason or 'degenerate 0-element array'}"
                )
                if reason_txt not in degenerate_reasons:
                    degenerate_reasons.append(reason_txt)
            total_elems += int(ours_a.size)
            if _is_exact_only_value(ours_a) or _is_exact_only_value(ref_a):
                inp_tol_ok = False
                all_within_tol = False
                continue
            tol = _select_tolerance(declaration, plan_cell, ref_dt)
            if tol is not None:
                last_tol_nd = tol
            if tol is not None:
                g11_pi = evaluate_g11_cell_tolerances(
                    store,
                    use=use_obj,
                    tol=tol,
                    cell=plan_cell,
                    ours_arrays=ours_entries,
                    floor_cache=g11_floor_cache,
                    runs_by_id=runs_by_id,
                    catalog_dir=catalog_dir,
                    cell_earliest_ts=cell_earliest_ts,
                    actual_dtypes=ours_actual_dtypes,
                    array_key=arr_name,
                )
                if g11_pi.get("verdict") == "fail":
                    saw_missing_tol = True
                    g11_fail_flags.update(g11_pi.get("flags") or ["basis_insufficient"])
                    inp_tol_ok = False
                    all_within_tol = False
                    continue
                ew = _compare_within_tolerance_with_dtypes(
                    ours_a,
                    ref_a,
                    ours_dt,
                    ref_dt,
                    atol=float(tol["atol"]),
                    rtol=float(tol["rtol"]),
                    allow_all_nonfinite_matching_masks=bug_compatible,
                )
                if not ew.within_tolerance:
                    inp_tol_ok = False
                    all_within_tol = False
                if ew.degenerate:
                    inp_deg = True
                    saw_degenerate = True
                fin_abs = _finite_or_none(ew.max_abs_diff)
                fin_rel = _finite_or_none(ew.max_rel_diff)
                if fin_abs is None:
                    saw_nonfinite_abs = True
                elif not saw_nonfinite_abs:
                    worst_abs = fin_abs if worst_abs is None else max(worst_abs, fin_abs)
                if fin_rel is None:
                    saw_nonfinite_rel = True
                elif not saw_nonfinite_rel:
                    worst_rel = fin_rel if worst_rel is None else max(worst_rel, fin_rel)
            elif declared_kind == "within_tolerance":
                saw_missing_tol = True
                g11_fail_flags.add("basis_insufficient")
                inp_tol_ok = False
                all_within_tol = False
            else:
                inp_tol_ok = inp_bw_ok

        inp_ok = (not inp_deg) and (inp_bw_ok if declared_kind == "bitwise" else inp_tol_ok)
        if inp_ok:
            n_agree += 1
            per_input_results[inp_sha] = {"agreed": True, "status": "agree"}
        else:
            n_fail += 1
            per_input_results[inp_sha] = {"agreed": False, "status": "disagree"}

    input_counts = {
        "total": len(corpus_list),
        "agreeing": n_agree,
        "failing": n_fail,
        "missing": n_missing,
        "crashed": n_crashed,
        "both_rejected": n_both_rejected,
    }
    if report_in_scope_refused:
        input_counts["in_scope_refused"] = n_in_scope_refused
    min_n = int(use_obj.get("min_n", 1))
    achieved: list[str] = []
    metric_values_out: dict[str, Any] = {}
    if declared_kind == "behavioural":
        raw_thr = use_obj.get("threshold", 1.0)
        if isinstance(raw_thr, Mapping):
            raw_thr = raw_thr.get("value", 1.0)
        thr = float(raw_thr)
        alpha_beh = float(use_obj.get("alpha", 0.05))
        metric_values_out = {
            "threshold": thr,
            "rate": n_agree / max(1, len(corpus_list)),
            "n": len(corpus_list),
            "agreeing": n_agree,
        }
        if saw_digest_mismatch:
            verdict = "fail"
            flags = ["digest_mismatch"]
        elif tensor_dtype_fail_flags:
            verdict = "fail"
            flags = sorted(tensor_dtype_fail_flags)
            achieved = []
        elif saw_fixture_mismatch:
            verdict = "fail"
            flags = ["fixture_mismatch"]
        elif saw_input_mismatch:
            verdict = "inconclusive"
            flags = ["input_mismatch"]
        elif saw_side_not_invoked:
            verdict = "inconclusive"
            flags = ["side_not_invoked"]
        elif saw_decision_undefined or len(corpus_list) < min_n:
            verdict = "inconclusive"
            flags = ["statistic_undefined"]
        elif thr >= 1.0:
            if n_agree == len(corpus_list) and n_missing == 0 and n_crashed == 0:
                verdict = "pass"
                flags = []
                achieved = ["behavioural"]
            else:
                verdict = "fail"
                flags = ["kind_shortfall"]
        else:
            ci_lo, ci_hi = clopper_pearson_ci(n_agree, len(corpus_list), alpha=alpha_beh)
            metric_values_out.update(
                {"ci_low": ci_lo, "ci_high": ci_hi, "alpha": alpha_beh, "alpha_adjusted": alpha_beh}
            )
            if n_crashed > 0:
                verdict = "fail"
                flags = ["kind_shortfall"]
            elif ci_lo >= thr:
                verdict = "pass"
                flags = []
                achieved = ["behavioural"]
            elif ci_hi < thr:
                verdict = "fail"
                flags = ["kind_shortfall"]
            else:
                verdict = "inconclusive"
                flags = []
    else:
        if not saw_degenerate and n_agree == len(corpus_list) and n_missing == 0 and n_crashed == 0:
            if all_bitwise:
                achieved.append("bitwise")
            if all_within_tol and not saw_missing_tol:
                achieved.append("within_tolerance")
        if saw_digest_mismatch:
            verdict = "fail"
            flags = ["digest_mismatch"]
        elif tensor_dtype_fail_flags:
            verdict = "fail"
            flags = sorted(tensor_dtype_fail_flags)
            achieved = []
        elif saw_fixture_mismatch:
            verdict = "fail"
            flags = ["fixture_mismatch"]
        elif saw_input_mismatch:
            verdict = "inconclusive"
            flags = ["input_mismatch"]
        elif saw_side_not_invoked:
            verdict = "inconclusive"
            flags = ["side_not_invoked"]
        elif len(corpus_list) < min_n:
            verdict = "inconclusive"
            flags = ["statistic_undefined"]
        elif saw_degenerate:
            verdict = "inconclusive"
            flags = ["degenerate_capture"]
        elif saw_missing_tol:
            verdict = "fail"
            flags = sorted(g11_fail_flags or {"basis_insufficient"})
        elif declared_kind in achieved:
            verdict = "pass"
            flags = []
        else:
            verdict = "fail"
            flags = ["kind_shortfall"]

    out_eval = {
        "run_id": rid,
        "manifest_sha256": m_sha,
        "verdict": verdict,
        "flags": flags,
        "achieved_kinds": achieved,
        "max_abs_diff": None if saw_nonfinite_abs else worst_abs,
        "max_rel_diff": None if saw_nonfinite_rel else worst_rel,
        "saw_nonfinite_abs": saw_nonfinite_abs,
        "saw_nonfinite_rel": saw_nonfinite_rel,
        "per_array_metrics": {},
        "tolerance_ref": plan_cell.get("tolerance_id"),
        "n": total_elems,
        "nondegeneracy": (
            {"status": "degenerate", "reasons": degenerate_reasons}
            if degenerate_reasons
            else {"status": "not_checked"}
        ),
        "input_key": input_key,
        "input_sha256": inp,
        "reference_source": ref_source,
        "evidence_level": manifest_ev_level,
        "per_input_results": per_input_results,
        "input_counts": input_counts,
    }
    if upcast_keys_pi:
        out_eval["_precision_evidence"] = {"upcast_keys": sorted(upcast_keys_pi)}
    if metric_values_out:
        out_eval["_metric_values_extra"] = metric_values_out
    checks_pi = evaluate_manifest_checks(
        manifest=manifest,
        declaration=declaration,
        plan_cell=plan_cell,
        use_obj=use_obj,
        ref_kind=ref_kind,
        ours_batches=ours_batches_nd,
        ref_batches=ref_batches_nd,
        ours_dtypes=ours_dtypes_nd,
        ref_dtypes=ref_dtypes_nd,
        input_keys=input_keys_nd or None,
        tol=last_tol_nd,
        allow_all_nonfinite_matching_masks=bug_compatible,
        own_path=own_path,
    )
    apply_manifest_checks_to_eval(out_eval, checks_pi)
    return out_eval


def _evaluate_single_manifest(
    *,
    manifest: Mapping[str, Any],
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    declared_kind: str,
    ref_kind: str,
    ref_entry: Mapping[str, Any],
    store: ParityStore,
    sealed_dump_cache: dict[str, dict[str, np.ndarray | StringArray]],
    sealed_dump_dtypes_cache: dict[str, dict[str, str]] | None = None,
    floor_cache: dict[tuple[str, str | None], bool] | None = None,
    bug_compatible: bool = False,
    effective_use: Mapping[str, Any] | None = None,
    orig_use: Mapping[str, Any] | None = None,
    pa_triggered: bool = False,
    g11_floor_cache: dict[str, dict[str, Any]] | None = None,
    runs_by_id: Mapping[str, Run] | None = None,
    catalog_dir: Path | None = None,
    cell_earliest_ts: str | None = None,
    loaded_files_cache: dict[str, Mapping[str, Any] | None] | None = None,
    record_root: Path | None = None,
    prefer_cas_metrics: bool = False,
    own_path: OwnPath | None = None,
) -> dict[str, Any]:
    rid = str(manifest["run_id"])
    m_sha = manifest.get("manifest_sha256")
    raw_ev_level = manifest.get("evidence_level")
    if raw_ev_level is None:
        manifest_ev_level = "self_reported"
    else:
        manifest_ev_level = str(raw_ev_level).strip()
        if manifest_ev_level not in VALID_EVIDENCE_LEVELS:
            raise CellEvidenceError(
                f"Evidence manifest {m_sha or rid} has invalid evidence_level {raw_ev_level!r}"
            )
    inp = manifest.get("input_sha256", {"ours": [], "reference": []})
    input_key = (
        tuple(sorted(str(x) for x in inp.get("ours", []))),
        tuple(sorted(str(x) for x in inp.get("reference", []))),
    )
    if ref_kind == "sealed_dump":
        ref_source: str | None = "sealed_dump"
    elif manifest.get("reference_bundle_sha256"):
        ref_source = "evidence_bundle"
    else:
        ref_source = None
    # Owner ruling (2026-11-30): evidence without compared-call records is refused, first and by name.
    if "compared_calls" not in manifest:
        raise CellEvidenceError(f"{PREDATES_COMPARED_CALLS} (manifest {m_sha})")
    corpus_sha = (
        str(plan_cell["corpus_sha256"]).strip()
        if plan_cell.get("pooling_rule") == "per_input" and plan_cell.get("corpus_sha256")
        else None
    )
    ingest_errors = validate_cell_evidence(manifest, store=store, corpus_sha256=corpus_sha)
    if ingest_errors:
        # Compared-call problems go to the spec's verdict and reason (G25 row, §3.11.1); any other
        # ingest error keeps the existing `fail` with `digest_mismatch`.
        compared_messages = set(compared_call_messages(manifest))
        other_errors = [e for e in ingest_errors if e not in compared_messages]
        if other_errors:
            verdict, flags = "fail", ["digest_mismatch"]
        elif compared_call_findings(manifest)["not_invoked"]:
            verdict, flags = "inconclusive", [COMPARED_CALL_NOT_INVOKED]
        else:
            verdict, flags = "inconclusive", [COMPARED_CALL_MALFORMED]
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": verdict,
            "flags": flags,
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    loaded_files = _load_loaded_files_for_run(store, rid, loaded_files_cache)
    ev_paths, ev_shas = _extract_evidence_script_refs(
        manifest,
        runs_by_id.get(rid) if isinstance(runs_by_id, Mapping) else None,
        loaded_files,
    )

    if manifest.get("per_input") is not None:
        return _evaluate_per_input_manifest(
            manifest=manifest,
            declaration=declaration,
            plan_cell=plan_cell,
            declared_kind=declared_kind,
            ref_kind=ref_kind,
            ref_entry=ref_entry,
            store=store,
            sealed_dump_cache=sealed_dump_cache,
            sealed_dump_dtypes_cache=sealed_dump_dtypes_cache,
            rid=rid,
            m_sha=m_sha,
            input_key=input_key,
            inp=inp,
            ref_source=ref_source,
            manifest_ev_level=manifest_ev_level,
            bug_compatible=bug_compatible,
            effective_use=effective_use,
            g11_floor_cache=g11_floor_cache,
            loaded_files=loaded_files,
            runs_by_id=runs_by_id,
            catalog_dir=catalog_dir,
            cell_earliest_ts=cell_earliest_ts,
            record_root=record_root,
            prefer_cas_metrics=prefer_cas_metrics,
            own_path=own_path,
        )

    ours_arrays: dict[str, np.ndarray | StringArray] = {}
    ours_actual_dtypes: dict[str, str] = {}
    ref_arrays: dict[str, np.ndarray | StringArray] = {}
    ref_actual_dtypes: dict[str, str] = {}
    missing_ours: list[str] = []
    load_flag: str | None = None

    try:
        ours_arrays, ours_actual_dtypes = _load_bundle_entries_with_dtypes(
            store, str(manifest["ours_bundle_sha256"]), manifest.get("ours_arrays")
        )
    except (FileNotFoundError, ValueError, KeyError, zipfile.BadZipFile, EOFError, OSError):
        load_flag = "digest_mismatch"

    if load_flag is None:
        if ref_kind == "sealed_dump":
            # NEVER load reference_bundle_sha256 for sealed_dump; require authoritative identity.dump_sha256.
            authoritative_dump_sha = (
                str(ref_entry.get("identity", {}).get("dump_sha256", "")).strip().lower()
            )
            manifest_dump_sha = manifest.get("reference_dump_sha256")
            if not authoritative_dump_sha or (
                manifest_dump_sha is not None
                and str(manifest_dump_sha).strip().lower() != authoritative_dump_sha
            ):
                load_flag = "fixture_mismatch"
            else:
                try:
                    if authoritative_dump_sha not in sealed_dump_cache:
                        sealed_dump_cache[authoritative_dump_sha] = load_sealed_dump_arrays(
                            store, authoritative_dump_sha
                        )
                    if (
                        sealed_dump_dtypes_cache is not None
                        and authoritative_dump_sha not in sealed_dump_dtypes_cache
                    ):
                        sd_man = load_sealed_dump_manifest(store, authoritative_dump_sha)
                        sealed_dump_dtypes_cache[authoritative_dump_sha] = {
                            str(k): str(v.get("dtype", ""))
                            for k, v in (sd_man.get("members") or {}).items()
                            if isinstance(v, Mapping)
                        }
                    dump_all = sealed_dump_cache[authoritative_dump_sha]
                    dump_dtypes = (
                        sealed_dump_dtypes_cache.get(authoritative_dump_sha, {})
                        if sealed_dump_dtypes_cache is not None
                        else {}
                    )
                except (
                    SealedDumpError,
                    FileNotFoundError,
                    ValueError,
                    zipfile.BadZipFile,
                    EOFError,
                    OSError,
                ):
                    load_flag = "digest_mismatch"
                else:
                    decl_ref_members = plan_cell.get("reference_members")
                    if isinstance(decl_ref_members, Mapping) and decl_ref_members:
                        required_map = {str(k): str(v) for k, v in decl_ref_members.items()}
                    else:
                        required_map = {k: k for k in sorted(dump_all)}
                    manifest_map_raw = manifest.get("reference_dump_keys")
                    manifest_map_mismatch = False
                    if manifest_map_raw is not None:
                        if not isinstance(manifest_map_raw, Mapping):
                            manifest_map_mismatch = True
                        else:
                            manifest_map = {str(k): str(v) for k, v in manifest_map_raw.items()}
                            if manifest_map != required_map:
                                manifest_map_mismatch = True
                    missing_dump_members = [
                        ref_key for ref_key in required_map.values() if ref_key not in dump_all
                    ]
                    if (
                        manifest_map_mismatch
                        or missing_dump_members
                        or set(ours_arrays.keys()) != set(required_map.keys())
                    ):
                        load_flag = "fixture_mismatch"
                    else:
                        ref_arrays = {
                            out_name: dump_all[ref_key]
                            for out_name, ref_key in required_map.items()
                        }
                        ref_actual_dtypes = {
                            out_name: dump_dtypes.get(ref_key)
                            or _array_dtype_str(dump_all[ref_key])
                            for out_name, ref_key in required_map.items()
                        }
                        missing_ours = []
        elif manifest.get("reference_bundle_sha256"):
            try:
                ref_arrays, ref_actual_dtypes = _load_bundle_entries_with_dtypes(
                    store,
                    str(manifest["reference_bundle_sha256"]),
                    manifest.get("reference_arrays"),
                )
            except (FileNotFoundError, ValueError, KeyError, zipfile.BadZipFile, EOFError, OSError):
                load_flag = "digest_mismatch"
            else:
                missing_ours = [k for k in ref_arrays if k not in ours_arrays]

    if load_flag is not None:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "fail",
            "flags": [load_flag],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    missing_ref = [k for k in ours_arrays if k not in ref_arrays]
    if missing_ref or missing_ours:
        refused = {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "fail",
            "flags": ["fixture_mismatch"],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }
        masks = stored_mask_keys(declared_kind, effective_use or {}, [ours_arrays, ref_arrays])
        if not missing_ours and masks and set(missing_ref) <= set(masks):
            # The port's side stores a mask and the reference does not: same refusal as both sides.
            refused |= {
                "verdict": "inconclusive",
                "flags": [STORED_MASK_FLAG],
                "_raw_pair": (dict(ours_arrays), dict(ref_arrays)),
            }
        return refused

    use_id = str(plan_cell["use_id"])
    use_obj = effective_use or next(
        (u for u in declaration.get("use", []) if u.get("id") == use_id), {}
    )
    g11_use_obj = orig_use or use_obj
    dump_all_for_g25 = (
        sealed_dump_cache.get(
            str(ref_entry.get("identity", {}).get("dump_sha256", "")).strip().lower()
        )
        if ref_kind == "sealed_dump"
        else None
    )
    ref_dump_keys = dict(
        manifest.get("reference_dump_keys") or plan_cell.get("reference_members") or {}
    )
    g25_res = check_g25_manifest(
        manifest,
        ours_arrays=ours_arrays,
        ref_arrays=ref_arrays,
        dump_arrays=dump_all_for_g25,
        ref_dump_keys=ref_dump_keys,
        use=use_obj,
        is_sealed_ref=(ref_kind == "sealed_dump"),
        loaded_files=loaded_files,
    )
    if g25_res.get("verdict") is not None:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": str(g25_res["verdict"]),
            "flags": list(g25_res["flags"]),
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    comp_obj = _find_component(declaration, str(plan_cell.get("component_id", "")))
    dt_check = evaluate_tensor_dtypes(ours_actual_dtypes, effective_use=use_obj, component=comp_obj)
    if dt_check["flags"]:
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "fail",
            "flags": list(dt_check["flags"]),
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": sum(
                0 if isinstance(a, StringArray) else int(np.asarray(a).size)
                for a in ours_arrays.values()
            ),
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }
    prec_ev_single: dict[str, Any] | None = (
        {"upcast_keys": list(dt_check["upcast_keys"])} if dt_check["upcast_keys"] else None
    )

    mask_keys_sm = _allowed_mask_keys(declared_kind, use_obj)
    allow_cat_sm = declared_kind == "approximate" and is_agreement_approximate_use(use_obj)
    _reject_non_float_for_kind(
        declared_kind,
        use_id,
        ours_arrays,
        allow_mask_keys=mask_keys_sm,
        allow_categorical=allow_cat_sm,
    )
    _reject_non_float_for_kind(
        declared_kind,
        use_id,
        ref_arrays,
        allow_mask_keys=mask_keys_sm,
        allow_categorical=allow_cat_sm,
    )
    validate_arrays_for_kind(
        declared_kind,
        [ours_arrays, ref_arrays],
        allow_mask_keys=mask_keys_sm,
        allow_complex=_is_custom_metric_use(use_obj),
        allow_categorical=allow_cat_sm,
    )

    # Run G11 tolerance validation on declared tolerance even when precision_amplification triggers
    # or when declared_kind == "approximate" with a referenced tolerance.
    tol_for_cell: Mapping[str, Any] | None = None
    tol_by_key: dict[str, Mapping[str, Any]] = {}
    for arr_name in sorted(ref_arrays):
        ref_a = ref_arrays[arr_name]
        if (
            _is_exact_only_value(ref_a)
            or arr_name in mask_keys_sm
            or arr_name == "mask"
            or arr_name.endswith("_mask")
        ):
            continue
        ref_dt = ref_actual_dtypes.get(arr_name, _array_dtype_str(ref_a))
        t_k = _select_tolerance(declaration, plan_cell, ref_dt)
        if t_k is not None:
            tol_by_key[arr_name] = t_k
            if tol_for_cell is None:
                tol_for_cell = t_k
    if tol_for_cell is None and plan_cell.get("tolerance_id"):
        tid = str(plan_cell["tolerance_id"])
        tol_for_cell = next(
            (
                t
                for t in declaration.get("tolerance", ())
                if isinstance(t, Mapping) and str(t.get("id", "")) == tid
            ),
            None,
        )
    if pa_triggered or declared_kind == "approximate":
        g11_checks: list[tuple[str | None, Mapping[str, Any]]] = (
            list(tol_by_key.items())
            if tol_by_key
            else ([(None, tol_for_cell)] if tol_for_cell is not None else [])
        )
        for arr_key_chk, tol_chk in g11_checks:
            g11_decl_res = evaluate_g11_cell_tolerances(
                store,
                use=g11_use_obj,
                tol=tol_chk,
                cell=plan_cell,
                ours_arrays=ours_arrays,
                floor_cache=g11_floor_cache,
                runs_by_id=runs_by_id,
                catalog_dir=catalog_dir,
                cell_earliest_ts=cell_earliest_ts,
                actual_dtypes=ours_actual_dtypes,
                array_key=arr_key_chk,
            )
            if g11_decl_res.get("verdict") == "fail":
                return {
                    "run_id": rid,
                    "manifest_sha256": m_sha,
                    "verdict": "fail",
                    "flags": list(g11_decl_res.get("flags") or ["basis_insufficient"]),
                    "achieved_kinds": [],
                    "max_abs_diff": None,
                    "max_rel_diff": None,
                    "saw_nonfinite_abs": True,
                    "saw_nonfinite_rel": True,
                    "per_array_metrics": {},
                    "tolerance_ref": plan_cell.get("tolerance_id"),
                    "n": sum(int(np.asarray(a).size) for a in ours_arrays.values()),
                    "nondegeneracy": {"status": "not_checked"},
                    "input_key": input_key,
                    "input_sha256": inp,
                    "reference_source": ref_source,
                    "evidence_level": manifest_ev_level,
                }

    if declared_kind in ("association", "distributional", "approximate"):
        ev_res: dict[str, Any]
        if _is_custom_metric_use(use_obj):
            nf_reason = check_nonfinite_arrays(
                ours_arrays,
                ref_arrays,
                allow_all_nonfinite_matching_masks=bug_compatible,
            )
            if nf_reason is not None:
                ev_res = {
                    "verdict": "inconclusive",
                    "flags": ["degenerate_capture"],
                    "metric_values": {"reason": nf_reason},
                    "p_value": 1.0,
                }
            else:
                ev_res = {
                    "verdict": "pass",
                    "flags": [],
                    "metric_values": {},
                    "p_value": None,
                }
        else:
            ev_res = evaluate_non_exact_kind(
                parity_kind=declared_kind,
                use=use_obj,
                ours_arrays=ours_arrays,
                ref_arrays=ref_arrays,
                tol=tol_for_cell,
                evidence_script_paths=ev_paths,
                evidence_script_shas=ev_shas,
                allow_all_nonfinite_matching_masks=bug_compatible,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
            )
        ev_flags = list(ev_res["flags"])
        if (
            not _is_custom_metric_use(use_obj)
            and check_stored_metric_mismatch(manifest.get("witnesses"), ev_res["metric_values"])
            and "metric_mismatch" not in ev_flags
        ):
            ev_flags.append("metric_mismatch")
        raw_mv = ev_res.get("metric_values")
        ev_mv: dict[str, Any] = dict(raw_mv) if isinstance(raw_mv, Mapping) else {}
        ev_abs = _finite_or_none(ev_mv.get("max_abs_diff"))
        ev_rel = _finite_or_none(ev_mv.get("max_rel_diff"))
        out_non_exact = {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": ev_res["verdict"],
            "flags": ev_flags,
            "achieved_kinds": [declared_kind] if ev_res["verdict"] == "pass" else [],
            "max_abs_diff": ev_abs,
            "max_rel_diff": ev_rel,
            "saw_nonfinite_abs": ev_abs is None,
            "saw_nonfinite_rel": ev_rel is None,
            "per_array_metrics": {},
            "tolerance_ref": str(tol_for_cell["id"])
            if tol_for_cell is not None
            else plan_cell.get("tolerance_id"),
            "n": sum(int(np.asarray(a).size) for a in ours_arrays.values()),
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
            "_metric_values_extra": ev_mv,
            "_raw_pair": (dict(ours_arrays), dict(ref_arrays)),
            "_p_value": ev_res.get("p_value"),
            "_evidence_script_paths": ev_paths,
            "_evidence_script_shas": ev_shas,
            "_loaded_files": loaded_files,
            "_witnesses": manifest.get("witnesses"),
        }
        if prec_ev_single is not None:
            out_non_exact["_precision_evidence"] = prec_ev_single
        checks_ne = evaluate_manifest_checks(
            manifest=manifest,
            declaration=declaration,
            plan_cell=plan_cell,
            use_obj=use_obj,
            ref_kind=ref_kind,
            ours_batches=[ours_arrays],
            ref_batches=[ref_arrays],
            tol=tol_for_cell,
            allow_all_nonfinite_matching_masks=bug_compatible,
            own_path=own_path,
            ours_dtypes=[ours_actual_dtypes],
            ref_dtypes=[ref_actual_dtypes],
        )
        return apply_manifest_checks_to_eval(out_non_exact, checks_ne)

    if declared_kind == "behavioural":
        common = sorted(set(ours_arrays) & set(ref_arrays))
        fn_spec = use_obj.get("decision_function")
        beh_flags: list[str] = []
        beh_achieved: list[str] = []
        agreed = False
        crashed = False
        dec_undef = False
        if fn_spec is not None:
            dec_fn = resolve_decision_fn(
                fn_spec,
                record_root=record_root,
                store=store,
                prefer_cas_metrics=prefer_cas_metrics,
            )
            if dec_fn is None:
                dec_undef = True
            else:
                arg_o = (
                    ours_arrays[common[0]]
                    if len(common) == 1
                    else {k: ours_arrays[k] for k in common}
                )
                arg_r = (
                    ref_arrays[common[0]]
                    if len(common) == 1
                    else {k: ref_arrays[k] for k in common}
                )
                try:
                    agreed = decisions_equal(dec_fn(arg_o), dec_fn(arg_r))
                except Exception:
                    crashed = True
        else:
            agreed = bool(common) and all(
                _compare_bitwise_with_dtypes(
                    ours_arrays[k],
                    ref_arrays[k],
                    ours_actual_dtypes.get(k, _array_dtype_str(ours_arrays[k])),
                    ref_actual_dtypes.get(k, _array_dtype_str(ref_arrays[k])),
                    allow_all_nonfinite_matching_masks=bug_compatible,
                ).equal
                for k in common
            )
        raw_thr = use_obj.get("threshold", 1.0)
        if isinstance(raw_thr, Mapping):
            raw_thr = raw_thr.get("value", 1.0)
        thr = float(raw_thr)
        alpha_beh = float(use_obj.get("alpha", 0.05))
        mv_beh: dict[str, Any] = {
            "threshold": thr,
            "rate": 1.0 if agreed else 0.0,
            "n": 1,
            "agreeing": 1 if agreed else 0,
        }
        if crashed:
            beh_verdict = "fail"
            beh_flags = ["crashed"]
        elif dec_undef:
            beh_verdict = "inconclusive"
            beh_flags = ["statistic_undefined"]
        elif thr >= 1.0:
            if agreed:
                beh_verdict = "pass"
                beh_achieved = ["behavioural"]
            else:
                beh_verdict = "fail"
                beh_flags = ["kind_shortfall"]
        else:
            ci_lo, ci_hi = clopper_pearson_ci(1 if agreed else 0, 1, alpha=alpha_beh)
            mv_beh.update(
                {"ci_low": ci_lo, "ci_high": ci_hi, "alpha": alpha_beh, "alpha_adjusted": alpha_beh}
            )
            if ci_lo >= thr:
                beh_verdict = "pass"
                beh_achieved = ["behavioural"]
            elif ci_hi < thr:
                beh_verdict = "fail"
                beh_flags = ["kind_shortfall"]
            else:
                beh_verdict = "inconclusive"
        out_beh = {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": beh_verdict,
            "flags": beh_flags,
            "achieved_kinds": beh_achieved,
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": sum(int(np.asarray(a).size) for a in ours_arrays.values()),
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
            "_metric_values_extra": mv_beh,
            "_raw_pair": (dict(ours_arrays), dict(ref_arrays)),
            "input_counts": {
                "total": 1,
                "agreeing": 1 if agreed else 0,
                "failing": 0 if agreed else 1,
                "missing": 0,
                "crashed": 1 if crashed else 0,
                "both_rejected": 0,
            },
        }
        if prec_ev_single is not None:
            out_beh["_precision_evidence"] = prec_ev_single
        checks_beh = evaluate_manifest_checks(
            manifest=manifest,
            declaration=declaration,
            plan_cell=plan_cell,
            use_obj=use_obj,
            ref_kind=ref_kind,
            ours_batches=[ours_arrays],
            ref_batches=[ref_arrays],
            tol=tol_for_cell,
            allow_all_nonfinite_matching_masks=bug_compatible,
            own_path=own_path,
            ours_dtypes=[ours_actual_dtypes],
            ref_dtypes=[ref_actual_dtypes],
        )
        return apply_manifest_checks_to_eval(out_beh, checks_beh)

    if declared_kind not in ("bitwise", "within_tolerance"):
        return {
            "run_id": rid,
            "manifest_sha256": m_sha,
            "verdict": "inconclusive",
            "flags": ["kind_grader_not_active_ring0"],
            "achieved_kinds": [],
            "max_abs_diff": None,
            "max_rel_diff": None,
            "saw_nonfinite_abs": True,
            "saw_nonfinite_rel": True,
            "per_array_metrics": {},
            "tolerance_ref": plan_cell.get("tolerance_id"),
            "n": 0,
            "nondegeneracy": {"status": "not_checked"},
            "input_key": input_key,
            "input_sha256": inp,
            "reference_source": ref_source,
            "evidence_level": manifest_ev_level,
        }

    all_bitwise = True
    all_within_tol = True
    saw_exact_only = False
    missing_tolerance = False
    floor_confounded = False
    g11_basis_insufficient = False
    g11_extra_flags: set[str] = set()
    saw_degenerate = False
    degenerate_reasons: list[str] = []
    worst_abs: float | None = None
    worst_rel: float | None = None
    saw_nonfinite_abs = False
    saw_nonfinite_rel = False
    per_array_metrics: dict[str, Any] = {}
    tol_used: str | None = None
    total_elems = 0

    for arr_name in sorted(ours_arrays):
        ours_a = ours_arrays[arr_name]
        ref_a = ref_arrays[arr_name]
        ours_dt = ours_actual_dtypes.get(arr_name, _array_dtype_str(ours_a))
        ref_dt = ref_actual_dtypes.get(arr_name, _array_dtype_str(ref_a))
        dt_mismatch_actual = _canonical_wire_dtype(ours_dt) != _canonical_wire_dtype(ref_dt)
        bw = _compare_bitwise_with_dtypes(
            ours_a,
            ref_a,
            ours_dt,
            ref_dt,
            allow_all_nonfinite_matching_masks=bug_compatible,
        )
        if not bw.equal:
            all_bitwise = False
        if bw.degenerate or ours_a.size == 0 or ref_a.size == 0:
            saw_degenerate = True
            reason_txt = f"{arr_name}: {bw.reason or 'degenerate 0-element array'}"
            if reason_txt not in degenerate_reasons:
                degenerate_reasons.append(reason_txt)

        tol = _select_tolerance(declaration, plan_cell, ref_dt)
        exact_only = _is_exact_only_value(ours_a) or _is_exact_only_value(ref_a)
        if exact_only:
            saw_exact_only = True
            all_within_tol = False
            total_elems += int(ours_a.size)
            per_array_metrics[arr_name] = {
                "bitwise_equal": bw.equal,
                "dtype_mismatch": dt_mismatch_actual
                or (_array_le_dtype(ours_a) != _array_le_dtype(ref_a)),
                "degenerate": bw.degenerate,
            }
        elif tol is not None:
            tol_used = str(tol["id"])
            g11_res = evaluate_g11_cell_tolerances(
                store,
                use=use_obj,
                tol=tol,
                cell=plan_cell,
                ours_arrays=ours_arrays,
                floor_cache=g11_floor_cache,
                runs_by_id=runs_by_id,
                catalog_dir=catalog_dir,
                cell_earliest_ts=cell_earliest_ts,
                actual_dtypes=ours_actual_dtypes,
                array_key=arr_name,
            )
            if g11_res.get("verdict") == "fail":
                g11_basis_insufficient = True
                g11_extra_flags.update(g11_res.get("flags") or ["basis_insufficient"])
            if tol.get("basis") == "decomposition_floor":
                cites_dump, floor_dump_sha = _resolve_basis_evidence_dump_sha(
                    tol, declaration, ref_kind, ref_entry
                )
                if cites_dump:
                    be = tol.get("basis_evidence", {})
                    case_arg = (
                        str(be["case"]).strip()
                        if isinstance(be, Mapping)
                        and isinstance(be.get("case"), str)
                        and be["case"].strip()
                        else None
                    )
                    if not floor_dump_sha:
                        floor_confounded = True
                    else:
                        fcache_key = (floor_dump_sha, case_arg)
                        if floor_cache is not None and fcache_key in floor_cache:
                            ok_floor = floor_cache[fcache_key]
                        else:
                            raw_sp = be.get("stem_pairs") if isinstance(be, Mapping) else None
                            stem_pairs_arg = (
                                [
                                    (str(p[0]), str(p[1]))
                                    for p in raw_sp
                                    if isinstance(p, Sequence) and len(p) == 2
                                ]
                                if isinstance(raw_sp, Sequence)
                                and not isinstance(raw_sp, (str, bytes))
                                else None
                            )
                            try:
                                compute_sealed_dump_floor(
                                    store,
                                    floor_dump_sha,
                                    case=case_arg,
                                    stem_pairs=stem_pairs_arg,
                                )
                                ok_floor = True
                            except SealedDumpError:
                                ok_floor = False
                            if floor_cache is not None:
                                floor_cache[fcache_key] = ok_floor
                        if not ok_floor:
                            floor_confounded = True
            ew = _compare_within_tolerance_with_dtypes(
                ours_a,
                ref_a,
                ours_dt,
                ref_dt,
                atol=float(tol["atol"]),
                rtol=float(tol["rtol"]),
                allow_all_nonfinite_matching_masks=bug_compatible,
            )
            if not ew.within_tolerance:
                all_within_tol = False
            if ew.degenerate:
                saw_degenerate = True
                ew_reason = f"{arr_name}: {ew.reason}"
                if ew_reason not in degenerate_reasons:
                    degenerate_reasons.append(ew_reason)
            fin_abs = _finite_or_none(ew.max_abs_diff)
            fin_rel = _finite_or_none(ew.max_rel_diff)
            fin_mean = _finite_or_none(ew.mean_abs_diff)
            if fin_abs is None:
                saw_nonfinite_abs = True
            elif not saw_nonfinite_abs:
                worst_abs = fin_abs if worst_abs is None else max(worst_abs, fin_abs)
            if fin_rel is None:
                saw_nonfinite_rel = True
            elif not saw_nonfinite_rel:
                worst_rel = fin_rel if worst_rel is None else max(worst_rel, fin_rel)
            total_elems += ew.n_elements
            per_array_metrics[arr_name] = {
                "bitwise_equal": bw.equal,
                "within_tolerance": ew.within_tolerance,
                "dtype_mismatch": dt_mismatch_actual or ew.dtype_mismatch,
                "degenerate": ew.degenerate or bw.degenerate,
                "max_abs_diff": fin_abs,
                "max_rel_diff": fin_rel,
                "mean_abs_diff": fin_mean,
                "n_exceeding": ew.n_exceeding,
                "atol": float(tol["atol"]),
                "rtol": float(tol["rtol"]),
            }
        elif declared_kind == "within_tolerance":
            missing_tolerance = True
            all_within_tol = False
            saw_nonfinite_abs = True
            saw_nonfinite_rel = True
            total_elems += int(ours_a.size)
            per_array_metrics[arr_name] = {
                "bitwise_equal": bw.equal,
                "dtype_mismatch": dt_mismatch_actual
                or (_array_le_dtype(ours_a) != _array_le_dtype(ref_a)),
                "degenerate": bw.degenerate,
                "tolerance_missing": True,
            }
        else:
            all_within_tol = all_bitwise
            total_elems += int(ours_a.size)
            per_array_metrics[arr_name] = {
                "bitwise_equal": bw.equal,
                "dtype_mismatch": dt_mismatch_actual
                or (_array_le_dtype(ours_a) != _array_le_dtype(ref_a)),
                "degenerate": bw.degenerate,
            }

    achieved: list[str] = []
    if not saw_degenerate:
        if all_bitwise:
            achieved.append("bitwise")
        if (
            not saw_exact_only
            and not floor_confounded
            and not g11_basis_insufficient
            and (all_bitwise or (all_within_tol and not missing_tolerance))
        ):
            achieved.append("within_tolerance")

    if floor_confounded:
        verdict = "fail"
        flags = ["basis_insufficient", "input_quantization_confounded"]
        nondeg: dict[str, Any] = {"status": "not_checked"}
    elif g11_basis_insufficient:
        verdict = "fail"
        flags = sorted(g11_extra_flags or {"basis_insufficient"})
        nondeg = {"status": "not_checked"}
    elif saw_degenerate:
        verdict = "inconclusive"
        flags = ["degenerate_capture"]
        nondeg = {"status": "degenerate", "reasons": degenerate_reasons}
    elif missing_tolerance:
        verdict = "fail"
        flags = ["basis_insufficient"]
        nondeg = {"status": "not_checked"}
    elif declared_kind in achieved:
        verdict = "pass"
        flags = []
        nondeg = {"status": "not_checked"}
    else:
        verdict = "fail"
        flags = ["kind_shortfall"]
        nondeg = {"status": "not_checked"}

    if (
        check_stored_metric_mismatch(
            manifest.get("witnesses"),
            {
                "max_abs_diff": None if saw_nonfinite_abs else worst_abs,
                "max_rel_diff": None if saw_nonfinite_rel else worst_rel,
            },
        )
        and "metric_mismatch" not in flags
    ):
        flags.append("metric_mismatch")

    out_exact = {
        "run_id": rid,
        "manifest_sha256": m_sha,
        "verdict": verdict,
        "flags": flags,
        "achieved_kinds": achieved,
        "max_abs_diff": None if saw_nonfinite_abs else worst_abs,
        "max_rel_diff": None if saw_nonfinite_rel else worst_rel,
        "saw_nonfinite_abs": saw_nonfinite_abs,
        "saw_nonfinite_rel": saw_nonfinite_rel,
        "per_array_metrics": per_array_metrics,
        "tolerance_ref": tol_used if tol_used is not None else plan_cell.get("tolerance_id"),
        "n": total_elems,
        "nondegeneracy": nondeg,
        "input_key": input_key,
        "input_sha256": inp,
        "reference_source": ref_source,
        "evidence_level": manifest_ev_level,
        "_raw_pair": (dict(ours_arrays), dict(ref_arrays)),
    }
    if prec_ev_single is not None:
        out_exact["_precision_evidence"] = prec_ev_single
    checks_ex = evaluate_manifest_checks(
        manifest=manifest,
        declaration=declaration,
        plan_cell=plan_cell,
        use_obj=use_obj,
        ref_kind=ref_kind,
        ours_batches=[ours_arrays],
        ref_batches=[ref_arrays],
        ours_dtypes=[ours_actual_dtypes],
        ref_dtypes=[ref_actual_dtypes],
        tol=tol_for_cell,
        allow_all_nonfinite_matching_masks=bug_compatible,
        own_path=own_path,
    )
    return apply_manifest_checks_to_eval(out_exact, checks_ex)


# Numbers a built-in metric computed; meaningless once a mask was among the values.
_MASK_POLLUTED_VALUES = ("value", "ci_low", "ci_high", "mde", "p_value", "n_ours", "n_ref", "n")


def _aggregate_evals(evals: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    verdicts = [str(ev["verdict"]) for ev in evals]
    agg_flags: list[str] = []
    for ev in evals:
        for fl in ev["flags"]:
            if fl not in agg_flags:
                agg_flags.append(fl)

    has_prec_blocking = any(fl in PRECISION_BLOCKING_FLAGS for fl in agg_flags)
    if "fail" in verdicts or has_prec_blocking:
        agg_verdict = "fail"
    elif "inconclusive" in verdicts:
        agg_verdict = "inconclusive"
    else:
        agg_verdict = "pass"

    kind_sets = [set(ev["achieved_kinds"]) for ev in evals]
    common_kinds = set.intersection(*kind_sets) if kind_sets else set()
    agg_kinds = [] if has_prec_blocking else [k for k in PARITY_KINDS_ORDER if k in common_kinds]

    saw_nf_abs = any(bool(ev["saw_nonfinite_abs"]) or ev["max_abs_diff"] is None for ev in evals)
    saw_nf_rel = any(bool(ev["saw_nonfinite_rel"]) or ev["max_rel_diff"] is None for ev in evals)
    agg_abs: float | None = None
    agg_rel: float | None = None
    if not saw_nf_abs:
        abs_vals = [float(ev["max_abs_diff"]) for ev in evals if ev["max_abs_diff"] is not None]
        agg_abs = max(abs_vals) if abs_vals else None
    if not saw_nf_rel:
        rel_vals = [float(ev["max_rel_diff"]) for ev in evals if ev["max_rel_diff"] is not None]
        agg_rel = max(rel_vals) if rel_vals else None

    deg_reasons: list[str] = []
    for ev in evals:
        nd = ev.get("nondegeneracy", {})
        if nd.get("status") == "degenerate":
            for r in nd.get("reasons", []):
                if r not in deg_reasons:
                    deg_reasons.append(r)

    nd_statuses = [str(ev.get("nondegeneracy", {}).get("status", "")) for ev in evals]
    if deg_reasons:
        agg_nondeg: dict[str, Any] = {"status": "degenerate", "reasons": deg_reasons}
    elif nd_statuses and all(s == "nondegenerate" for s in nd_statuses):
        agg_nondeg = {"status": "nondegenerate", "reasons": []}
    else:
        agg_nondeg = {"status": "not_checked"}

    return {
        "verdict": agg_verdict,
        "achieved_kinds": agg_kinds,
        "max_abs_diff": agg_abs,
        "max_rel_diff": agg_rel,
        "saw_nonfinite_abs": saw_nf_abs,
        "saw_nonfinite_rel": saw_nf_rel,
        "flags": agg_flags,
        "nondegeneracy": agg_nondeg,
    }


NOTHING_COMPARED = (
    "every input this cell counted was refused by both sides, and no counted cell of its use "
    "compared an output, so it cannot pass; add an input both sides accept, or waive the cell"
)


def _refusals_only(row: Mapping[str, Any]) -> bool:
    """Whether a passing cell's inputs were all refused (or missing, or tolerated refusals)."""
    results = row.get("per_input_results")
    if row.get("verdict") != "pass" or not isinstance(results, Mapping):
        return False
    statuses = {r.get("status") for r in results.values()}
    return "both_rejected" in statuses and statuses <= {
        "both_rejected",
        "missing",
        "in_scope_refused",
    }


def _compared_outputs(row: Mapping[str, Any]) -> bool:
    """Whether the cell set two outputs against each other, whatever it then concluded."""
    if row.get("verdict") in ("waived", "not_covered", "not_run"):
        return False
    results = row.get("per_input_results")
    if results:
        return any(r.get("status") in ("agree", "disagree") for r in results.values())
    values = row.get("metric_values") or {}
    return row.get("verdict") == "pass" or any(
        values.get(key) is not None for key in ("value", "rate", "max_abs_diff")
    )


def _uses_that_compared(
    rows: Sequence[Mapping[str, Any]], declaration: Mapping[str, Any]
) -> set[str]:
    """The uses with a counted cell that compared outputs."""
    tier = str(declaration.get("parity", {}).get("badge_min_tier", "production_shape"))
    return {
        str(row.get("use_id"))
        for row in rows
        if _compared_outputs(row)
        and cell_is_counted(
            row, badge_min_tier=tier, registered_exploratory=None, has_registered_declaration=False
        )
    }


def _apply_nothing_compared(
    rows: Sequence[dict[str, Any]],
    declaration: Mapping[str, Any],
    raised_calls_out: list[dict[str, str]] | None = None,
    *,
    skipped: Collection[str] = (),
) -> None:
    """Refusals that agree are not outputs that agree.

    A cell of refusals alone keeps its pass beside a cell of the same use that compared outputs
    (a cell of malformed inputs is an ordinary thing to plan). A use that compared none cannot pass.
    """
    compared = _uses_that_compared(rows, declaration)
    for row in rows:
        if str(row.get("cell_id")) in skipped or not _refusals_only(row):
            continue
        if str(row.get("use_id")) in compared:
            continue
        row["verdict"] = "inconclusive"
        row["achieved_kinds"] = []
        row["flags"] = [*row["flags"], "statistic_undefined"]
        for run_verdict in row["run_verdicts"]:
            if run_verdict["verdict"] == "pass":
                run_verdict["verdict"] = "inconclusive"
                run_verdict["flags"] = [*run_verdict["flags"], "statistic_undefined"]
        if raised_calls_out is not None:
            raised_calls_out.append({"cell_id": str(row["cell_id"]), "detail": NOTHING_COMPARED})


def _new_refusal_rules(stored: Mapping[str, Any], replayed: Mapping[str, Any]) -> list[str]:
    """Name the refusal rules of 0.24.1 that changed an old result's cells."""
    old = {c.get("cell_id"): c for c in stored.get("cells") or ()}
    reasons: dict[str, None] = {}
    for cell in replayed.get("cells") or ():
        before = old.get(cell.get("cell_id"))
        if before is None:
            continue
        rows = before.get("per_input_results") or {}
        for sha, row in (cell.get("per_input_results") or {}).items():
            was = (rows.get(sha) or {}).get("status")
            if row.get("status") == "crashed" and was in (
                "both_rejected",
                "rejection_mismatch",
                "in_scope_refused",
            ):
                reasons["a rejection with no `rejects_with` list now counts as a crash"] = None
        if (
            before.get("verdict") == "pass"
            and cell.get("verdict") == "inconclusive"
            and _refusals_only(before)
        ):
            reasons["a use whose inputs were all refused by both sides can no longer pass"] = None
    return list(reasons)


def _with_weak_gates(counts: dict[str, Any], stages: Mapping[str, str]) -> dict[str, Any]:
    """*counts* naming the gates graded weaker than shipped, so no headline reads bare."""
    weak = weaker_than_shipped(stages)
    return {**counts, "relaxed_gates": weak} if weak else counts


def _named_differences(
    replayed: Mapping[str, Any], stored: Mapping[str, Any], stage_source: Callable[[], str]
) -> list[str]:
    """Why a regenerated result can differ although no evidence did: what was read around it."""
    named: list[str] = []
    old = {g.get("code"): g.get("stage") for g in stored.get("gates") or ()}
    changed = [
        f"{g.get('code')} {old.get(g.get('code'))} stored, {g.get('stage')} now"
        for g in replayed.get("gates") or ()
        if old.get(g.get("code")) != g.get("stage")
    ]
    if changed:
        named.append(f"gate stages differ ({'; '.join(changed)}), read from {stage_source()}")
    named.extend(_new_refusal_rules(stored, replayed))
    weak = (replayed.get("headline_counts") or {}).get("relaxed_gates")
    if weak != (stored.get("headline_counts") or {}).get("relaxed_gates"):
        named.append(
            f"the gates graded weaker than shipped ({', '.join(weak or []) or 'none'}) are not the "
            "ones the result names; regrade the record"
        )
    base_now = (replayed.get("grade_inputs") or {}).get("chained_base")
    if base_now != (stored.get("grade_inputs") or {}).get("chained_base"):
        named.append(
            "what the store shows of the chained base changed since this result was graded "
            "(a result removed or added); regrade the record"
        )
    return named


def _evaluate_cell(
    *,
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    use_obj: Mapping[str, Any],
    store: ParityStore,
    manifests_by_cell: Mapping[str, list[dict[str, Any]]],
    runs_by_id: Mapping[str, Run],
    validity_by_id: Mapping[str, ValidityResult],
    run_supersession_edges: Sequence[tuple[str, str, str]],
    declared_cell_runs: Mapping[str, Sequence[str]],
    expected_project_slug: str,
    sealed_dump_cache: dict[str, dict[str, np.ndarray | StringArray]],
    sealed_dump_dtypes_cache: dict[str, dict[str, str]] | None = None,
    hooks: Sequence[CellOverlayHook],
    context: GradeContext | None = None,
    context_hooks: Sequence[ContextCellHook] = (),
    static_overlays: Sequence[str] = (),
    version_sha: str | None = None,
    run_orderings: Mapping[str, RunOrdering] | None = None,
    missing_judgement_keys: frozenset[tuple[str, str]] = frozenset(),
    env_cache: dict[Any, Any] | None = None,
    floor_cache: dict[tuple[str, str | None], bool] | None = None,
    registry_check: RegistryDriftCheckResult | None = None,
    g11_floor_cache: dict[str, dict[str, Any]] | None = None,
    raw_pairs_out: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
    p_values_out: dict[str, float] | None = None,
    effective_uses_out: dict[str, Mapping[str, Any]] | None = None,
    all_runs_by_id: Mapping[str, Run] | None = None,
    catalog_dir: Path | None = None,
    loaded_files_cache: dict[str, Mapping[str, Any] | None] | None = None,
    evidence_script_refs_out: dict[str, tuple[list[Path], list[str]]] | None = None,
    cell_ev_levels_out: dict[str, tuple[str, ...]] | None = None,
    run_hooks: bool = True,
    decl_path: Path | None = None,
    prefer_cas_metrics: bool = False,
    record_id: str = "",
    target_repo_roots: Sequence[str | Path] = (),
    reference_repo_roots: Sequence[str | Path] = (),
    parity_mode: str = "confirmatory",
    raised_calls_out: list[dict[str, str]] | None = None,
    own_paths_out: list[tuple[str, OwnPath]] | None = None,
    tier_notes_out: list[str] | None = None,
) -> dict[str, Any]:
    comp_id = str(plan_cell["component_id"])
    use_id = str(plan_cell["use_id"])
    data_tier = str(plan_cell["data_tier"])
    pairing = str(plan_cell["pairing"])
    pooling_rule = str(plan_cell["pooling_rule"])
    cell_id = compute_cell_id(
        comp_id,
        use_id,
        plan_cell["knob_setting"],
        plan_cell["axis_value"],
        data_tier,
        pairing,
    )

    incompat = plan_cell.get("incompatibility")
    effective_use: Mapping[str, Any] = use_obj
    if isinstance(incompat, Mapping) and isinstance(incompat.get("fallback_use"), Mapping):
        fb_use = incompat["fallback_use"]
        effective_use = fb_use
        declared_kind = str(fb_use["parity_kind"])
        fallback_from: str | None = str(use_obj["parity_kind"])
        incompat_cls: str | None = str(incompat["class"])
    else:
        declared_kind = str(use_obj["parity_kind"])
        fallback_from = None
        incompat_cls = (
            str(incompat["class"])
            if isinstance(incompat, Mapping)
            and isinstance(incompat.get("class"), str)
            and incompat["class"].strip()
            else None
        )
    if effective_uses_out is not None:
        effective_uses_out[cell_id] = effective_use
    bug_compatible = is_bug_compatible_cell(plan_cell)

    ref_entry = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    ref_kind = str(ref_entry.get("kind", ""))

    cell_manifests = list(manifests_by_cell.get(cell_id, []))
    explicit_runs = list(declared_cell_runs.get(cell_id, ()))

    # Filter/inspect runs via G04: catalog existence (B1), project ownership, validity, terminal status, invariant_fail
    usable_manifests: list[dict[str, Any]] = []
    saw_non_terminal = False
    saw_invariant_fail = False
    saw_failed_run_status = False
    saw_terminal_without_evidence = False
    saw_unknown_run = False
    lost_runs: list[str] = []  # cell evidence whose run is in neither the catalog nor a receipt
    saw_wrong_project = False
    evidence_run_ids: list[str] = []

    expected_slug_norm = expected_project_slug.strip().lower()
    if not expected_slug_norm:
        raise ValueError("expected_project_slug must be non-empty")

    # G03 and G05 (confirmatory mode): a run that is not evidence for this version is dropped before
    # pooling. A run that failed a check names it in the cell's flags.
    ordering_flags: set[str] = set()

    def _excluded_by_ordering(rid: str) -> bool:
        ordering = run_orderings.get(rid) if run_orderings else None
        if ordering is None or version_sha is None:
            return False
        if ordering.flags:
            ordering_flags.update(ordering.flags)
            return True
        if ordering.cited_sha != version_sha:
            # Evidence for the version it cites, not this one: dropped here, and named (diagnostic only).
            ordering_flags.add(FLAG_OTHER_VERSION)
            return True
        return False

    manifest_run_ids = [str(m["run_id"]) for m in cell_manifests]
    cell_all_run_ids = set(manifest_run_ids) | {str(r) for r in explicit_runs}
    qualifying_superseded = _qualifying_superseded_runs_for_cell(
        cell_all_run_ids=cell_all_run_ids,
        run_supersession_edges=run_supersession_edges,
        runs_by_id=runs_by_id,
        validity_by_id=validity_by_id,
        expected_slug_norm=expected_slug_norm,
        evidence_stored_at=_evidence_stored_at(cell_manifests),
    )
    for m in cell_manifests:
        rid = str(m["run_id"])
        evidence_run_ids.append(rid)
        if rid in qualifying_superseded:
            continue
        run = runs_by_id.get(rid)
        val = validity_by_id.get(rid)
        if val is not None and val.is_hidden and val.state != "superseded":
            continue
        if run is None:
            saw_unknown_run = True
            lost_runs.append(rid)
            continue
        if run.project_slug.strip().lower() != expected_slug_norm:
            saw_wrong_project = True
            continue
        if _excluded_by_ordering(rid):
            continue
        if run.outcome == "invariant_fail":
            saw_invariant_fail = True
            usable_manifests.append(m)
            continue
        if run.status == "failed":
            saw_failed_run_status = True
            continue
        if run.status != "completed":
            saw_non_terminal = True
            continue
        usable_manifests.append(m)

    for rid in explicit_runs:
        if rid not in evidence_run_ids:
            evidence_run_ids.append(rid)
        if rid in qualifying_superseded:
            continue
        val = validity_by_id.get(rid)
        if val is not None and val.is_hidden and val.state != "superseded":
            continue
        run = runs_by_id.get(rid)
        if run is None:
            saw_unknown_run = True
            continue
        if run.project_slug.strip().lower() != expected_slug_norm:
            saw_wrong_project = True
            continue
        if _excluded_by_ordering(rid):
            continue
        if run.outcome == "invariant_fail":
            saw_invariant_fail = True
            continue
        if run.status == "failed":
            saw_failed_run_status = True
            continue
        if run.status != "completed":
            saw_non_terminal = True
            continue
        if rid not in manifest_run_ids:
            saw_terminal_without_evidence = True

    extra_flags: list[str] = []
    if saw_unknown_run:
        extra_flags.append("unknown_evidence_run")
    if saw_wrong_project:
        extra_flags.append("wrong_project_run")
    extra_flags.extend(sorted(ordering_flags))

    if plan_cell.get("tolerance_id"):
        tol_for_pa = next(
            (
                t
                for t in declaration.get("tolerance", ())
                if isinstance(t, Mapping)
                and str(t.get("id", "")) == str(plan_cell.get("tolerance_id", ""))
            ),
            None,
        )
    else:
        raw_dtypes = _manifest_raw_dtypes(usable_manifests, prefer_reference=True)
        ref_dt_pa = raw_dtypes[0] if raw_dtypes else ""
        tol_for_pa = _select_tolerance(declaration, plan_cell, ref_dt_pa)
    orig_use_obj = use_obj
    pa_info = resolve_precision_amplification(
        store,
        use=effective_use,
        tol=tol_for_pa,
        manifests=usable_manifests,
        floor_cache=g11_floor_cache,
    )
    pa_triggered = bool(pa_info.get("triggered"))
    pa_confounded_flag = (
        str(pa_info.get("confound_flag") or "input_quantization_confounded")
        if pa_info.get("confounded")
        else None
    )
    if pa_triggered:
        effective_use = pa_info["effective_use"]
        declared_kind = str(effective_use["parity_kind"])
        fallback_from = str(pa_info.get("fallback_from") or "within_tolerance")
        incompat_cls = str(pa_info.get("incompatibility_class") or "precision_amplification")
        if effective_uses_out is not None:
            effective_uses_out[cell_id] = effective_use

    base_row: dict[str, Any] = {
        "cell_id": cell_id,
        "component_id": comp_id,
        "use_id": use_id,
        "knob_setting": plan_cell["knob_setting"],
        "axis_value": plan_cell["axis_value"],
        "data_tier": data_tier,
        "pairing": pairing,
        "pooling_rule": pooling_rule,
        "exploratory": bool(plan_cell.get("exploratory", False)),
        "declared_kind": declared_kind,
        "fallback_from": fallback_from,
        "incompatibility_class": incompat_cls,
        "achieved_kinds": [],
        "metric_values": {},
        "n": 0,
        "tolerance_ref": plan_cell.get("tolerance_id"),
        "evidence_run_ids": evidence_run_ids,
        "cell_evidence_sha256": None,
        "cell_evidence_sha256s": [],
        "run_verdicts": [],
        "input_sha256": {"ours": [], "reference": []},
        "pin_set": {},
        "nondegeneracy": {"status": "not_checked"},
        "evidence_level": _derive_cell_evidence_level(()),
        "reference_source": "sealed_dump" if ref_kind == "sealed_dump" else None,
        "overlays": list(static_overlays),
        "flags": [],
        "verdict": "not_run",
    }
    if use_obj.get("precision_amplification"):
        base_row["precision_amplification"] = {
            "triggered": bool(pa_info.get("triggered", False)),
            "unused_fallback": bool(pa_info.get("unused_fallback", False)),
            "no_f64_arm": bool(pa_info.get("no_f64_arm", False)),
        }
    if qualifying_superseded:
        base_row["superseded_run_ids"] = sorted(qualifying_superseded)
        if not_found := sorted(r for r in qualifying_superseded if r not in runs_by_id):
            base_row["superseded_runs_not_found"] = not_found

    per_run_evals: list[dict[str, Any]] = []
    instrumentation = str(declaration.get("parity", {}).get("instrumentation", "instrumented"))
    is_waived = any(
        waiver_matches_cell(w, base_row, instrumentation=instrumentation)
        for w in (declaration.get("waiver", ()) or ())
        if isinstance(w, Mapping)
    )
    if is_waived:
        base_row["verdict"] = "waived"
        base_row["flags"] = list(extra_flags)
    elif bool(plan_cell.get("not_exposed", False)) and not lost_runs:
        base_row["verdict"] = "not_covered"
        if instrumentation == "black_box":
            base_row["flags"] = [FLAG_NOT_EXPOSED, *extra_flags]
        else:
            base_row["flags"] = ["not_exposed_forbidden", *extra_flags]
    # G04 evidence-absence, terminal-status, and invariant rules take precedence before G10
    elif saw_invariant_fail:
        base_row["verdict"] = "fail"
        base_row["flags"] = ["invariant_fail", *extra_flags]
    elif saw_failed_run_status:
        base_row["verdict"] = "inconclusive"
        base_row["flags"] = ["run_failed", *extra_flags]
    elif saw_non_terminal:
        base_row["verdict"] = "not_run"
        base_row["flags"] = list(extra_flags)
    elif saw_terminal_without_evidence:
        base_row["verdict"] = "inconclusive"
        base_row["flags"] = ["run_failed", *extra_flags]
    elif not usable_manifests:
        base_row["verdict"] = "not_run"
        base_row["flags"] = list(extra_flags)
    elif pa_confounded_flag is not None:
        usable_manifests.sort(
            key=lambda m: (
                str(runs_by_id[str(m["run_id"])].timestamp),
                str(m["run_id"]),
                str(m.get("manifest_sha256", "")),
            )
        )
        latest_manifest = usable_manifests[-1]
        base_row["cell_evidence_sha256"] = latest_manifest.get("manifest_sha256")
        base_row["cell_evidence_sha256s"] = [m.get("manifest_sha256") for m in usable_manifests]
        base_row["input_sha256"] = latest_manifest.get(
            "input_sha256", {"ours": [], "reference": []}
        )
        base_row["verdict"] = "fail"
        base_row["flags"] = sorted({"basis_insufficient", pa_confounded_flag, *extra_flags})
        base_row["achieved_kinds"] = []
    else:
        # Sort deterministically by catalog run order (never writer-set created_at) (S2)
        usable_manifests.sort(
            key=lambda m: (
                str(runs_by_id[str(m["run_id"])].timestamp),
                str(m["run_id"]),
                str(m.get("manifest_sha256", "")),
            )
        )
        run_ts_vals = [
            str(runs_by_id[str(m["run_id"])].timestamp)
            for m in usable_manifests
            if str(m["run_id"]) in runs_by_id
            and getattr(runs_by_id[str(m["run_id"])], "timestamp", None)
        ]
        cell_earliest_ts = min(run_ts_vals) if run_ts_vals else None
        # Only a confirmatory grade reports an unknown order, so only it may leave one to that
        # report; other modes keep the timestamp comparison.
        set_cell_runs(
            runs_by_id[str(m["run_id"])]
            for m in usable_manifests
            if str(m["run_id"]) in runs_by_id
            and declaration.get("parity", {}).get("mode") == "confirmatory"
        )
        g11_lookup_runs = all_runs_by_id if all_runs_by_id is not None else runs_by_id
        dump = declared_dump(store, ref_entry)
        own_paths = [
            judge_own_path(
                m,
                declaration=declaration,
                reference=ref_entry,
                dump=dump,
                run_commit=str(getattr(runs_by_id[str(m["run_id"])], "git_hash", "") or ""),
                compared=_compared_dump_members(m, plan_cell, dump),
                stored=lambda key: _stored_dump_array(store, ref_entry, sealed_dump_cache, key),
            )
            for m in usable_manifests
        ]
        per_run_evals = [
            _evaluate_single_manifest(
                manifest=m,
                declaration=declaration,
                plan_cell=plan_cell,
                declared_kind=declared_kind,
                ref_kind=ref_kind,
                ref_entry=ref_entry,
                store=store,
                sealed_dump_cache=sealed_dump_cache,
                sealed_dump_dtypes_cache=sealed_dump_dtypes_cache,
                floor_cache=floor_cache,
                bug_compatible=bug_compatible,
                effective_use=effective_use,
                orig_use=orig_use_obj,
                pa_triggered=pa_triggered,
                g11_floor_cache=g11_floor_cache,
                runs_by_id=g11_lookup_runs,
                catalog_dir=catalog_dir,
                cell_earliest_ts=cell_earliest_ts,
                loaded_files_cache=loaded_files_cache,
                record_root=(decl_path.parent if decl_path is not None else None),
                prefer_cas_metrics=prefer_cas_metrics,
                own_path=own,
            )
            for m, own in zip(usable_manifests, own_paths, strict=True)
        ]
        if own_paths_out is not None:
            own_paths_out.extend((cell_id, own) for own in own_paths)
            own_paths_out.extend(
                (cell_id, weights)
                for m in usable_manifests
                if (weights := judge_weights(m, declaration)) is not None
            )
        latest_manifest = usable_manifests[-1]
        latest_eval = per_run_evals[-1]

        if pooling_rule == "per_input":
            groups: dict[tuple[tuple[str, ...], tuple[str, ...]], list[dict[str, Any]]] = {}
            for ev in per_run_evals:
                groups.setdefault(ev["input_key"], []).append(ev)
            group_aggs = [_aggregate_evals(groups[k]) for k in sorted(groups)]
            agg = _aggregate_evals(group_aggs)
        else:
            agg = _aggregate_evals(per_run_evals)

        flags = list(agg["flags"])
        if len(per_run_evals) > 1:
            verdict_seq = [str(ev["verdict"]) for ev in per_run_evals]
            saw_mixed = len(set(verdict_seq)) > 1
            saw_fail_then_pass = False
            seen_bad = False
            for v in verdict_seq:
                if v in ("fail", "inconclusive"):
                    seen_bad = True
                elif v == "pass" and seen_bad:
                    saw_fail_then_pass = True
                    break
            if (saw_mixed or saw_fail_then_pass) and "pooled_run_failure" not in flags:
                flags.append("pooled_run_failure")
        for ef in extra_flags:
            if ef not in flags:
                flags.append(ef)

        verdict = str(agg["verdict"])
        achieved_kinds = list(agg["achieved_kinds"])

        ev_paths_cell: list[Path] = []
        ev_shas_cell: list[str] = []
        seen_ev_p: set[Path] = set()
        seen_ev_s: set[str] = set()
        for ev in per_run_evals:
            for ep in ev.get("_evidence_script_paths") or ():
                if ep not in seen_ev_p:
                    seen_ev_p.add(ep)
                    ev_paths_cell.append(ep)
            for es in ev.get("_evidence_script_shas") or ():
                if es not in seen_ev_s:
                    seen_ev_s.add(es)
                    ev_shas_cell.append(es)
        if evidence_script_refs_out is not None and (ev_paths_cell or ev_shas_cell):
            evidence_script_refs_out[cell_id] = (ev_paths_cell, ev_shas_cell)

        ref_sources = [
            ev.get("reference_source") for ev in per_run_evals if ev.get("reference_source")
        ]
        if "evidence_bundle" in ref_sources:
            base_row["reference_source"] = "evidence_bundle"
        elif ref_sources:
            base_row["reference_source"] = ref_sources[-1]

        base_row["cell_evidence_sha256"] = latest_manifest.get("manifest_sha256")
        base_row["cell_evidence_sha256s"] = [m.get("manifest_sha256") for m in usable_manifests]
        agg_upcast_keys: set[str] = set()
        for ev in per_run_evals:
            pe_ev = ev.get("_precision_evidence")
            if isinstance(pe_ev, Mapping):
                for uk in pe_ev.get("upcast_keys") or ():
                    agg_upcast_keys.add(str(uk))
        if agg_upcast_keys:
            base_row["precision_evidence"] = {"upcast_keys": sorted(agg_upcast_keys)}
        if form := merge_output_forms([ev.get("_output_form") for ev in per_run_evals]):
            base_row["output_form"] = form
        base_row["run_verdicts"] = [
            {
                "run_id": ev["run_id"],
                "manifest_sha256": ev["manifest_sha256"],
                "verdict": ev["verdict"],
                "flags": list(ev["flags"]),
                "max_abs_diff": ev["max_abs_diff"],
            }
            for ev in per_run_evals
        ]
        base_row["input_sha256"] = latest_manifest.get(
            "input_sha256", {"ours": [], "reference": []}
        )
        base_row["tolerance_ref"] = latest_eval["tolerance_ref"]
        base_row["n"] = sum(int(ev["n"]) for ev in per_run_evals)
        base_row["nondegeneracy"] = agg["nondegeneracy"]
        base_row["metric_values"] = {
            "max_abs_diff": agg["max_abs_diff"],
            "max_rel_diff": agg["max_rel_diff"],
            "arrays": latest_eval["per_array_metrics"],
        }

        # Pool _raw_pair across ALL per_run_evals for non-exact kinds (P1-6 + #4109 uniform ND pooling)
        raw_evals = [ev for ev in per_run_evals if isinstance(ev.get("_raw_pair"), tuple)]
        is_custom_use = _is_custom_metric_use(effective_use)
        if is_custom_use and raw_evals:
            blocking_pool = {
                "digest_mismatch",
                "fixture_mismatch",
                "side_not_invoked",
                "input_mismatch",
                "basis_insufficient",
                "input_quantization_confounded",
                "legacy_npz_unverified_input_quantization",
                "metric_mismatch",
                "degenerate_capture",
                "crashed",
                "c_np_failed",
                "rng_check_failed",
                "own_path_not_shown",
                SHAPE_MISMATCH_FLAG,
                OTHER_WEIGHTS_FLAG,
                *PRECISION_BLOCKING_FLAGS,
            }
            metric_tbl = effective_use.get("metric")
            layout = (
                str(metric_tbl.get("pooling_layout") or "concat_axis0")
                if isinstance(metric_tbl, Mapping)
                else "concat_axis0"
            )
            if not any(f in blocking_pool for f in flags) and declared_kind in (
                "association",
                "distributional",
                "approximate",
            ):
                try:
                    pooled_ours, pooled_ref = pool_arrays_for_use(
                        [ev["_raw_pair"] for ev in raw_evals],
                        pooling_layout=layout,
                    )
                except ValueError:
                    verdict = "inconclusive"
                    achieved_kinds = []
                    if "input_mismatch" not in flags:
                        flags = sorted(set(flags) | {"input_mismatch"})
                else:
                    if raw_pairs_out is not None and pooled_ours and pooled_ref:
                        raw_pairs_out[cell_id] = (pooled_ours, pooled_ref)
                    cell_loaded = [
                        ev["_loaded_files"]
                        for ev in raw_evals
                        if isinstance(ev.get("_loaded_files"), Mapping)
                    ]
                    pooled_ev = evaluate_non_exact_kind(
                        parity_kind=declared_kind,
                        use=effective_use,
                        ours_arrays=pooled_ours,
                        ref_arrays=pooled_ref,
                        tol=tol_for_pa,
                        evidence_script_paths=ev_paths_cell,
                        evidence_script_shas=ev_shas_cell,
                        allow_all_nonfinite_matching_masks=bug_compatible,
                        record_root=(decl_path.parent if decl_path is not None else None),
                        store=store,
                        prefer_cas_metrics=prefer_cas_metrics,
                        target_repo_roots=target_repo_roots,
                        reference_repo_roots=reference_repo_roots,
                        loaded_files=cell_loaded,
                        record_id=record_id,
                        cell_id=cell_id,
                        parity_mode=parity_mode,
                    )
                    base_row["metric_values"].update(dict(pooled_ev["metric_values"]))
                    if p_values_out is not None and pooled_ev.get("p_value") is not None:
                        p_values_out[cell_id] = float(pooled_ev["p_value"])
                    verdict = str(pooled_ev["verdict"])
                    achieved_kinds = [declared_kind] if verdict == "pass" else []
                    non_ks = [f for f in flags if f != "kind_shortfall"]
                    flags = sorted(set(non_ks) | set(pooled_ev["flags"]))
                    for ev_item in raw_evals:
                        if (
                            check_stored_metric_mismatch(
                                ev_item.get("_witnesses"), pooled_ev["metric_values"]
                            )
                            and "metric_mismatch" not in flags
                        ):
                            flags = sorted(set(flags) | {"metric_mismatch"})
                    if len(base_row["run_verdicts"]) == 1:
                        base_row["run_verdicts"][0]["verdict"] = verdict
                        base_row["run_verdicts"][0]["flags"] = list(flags)
            elif isinstance(latest_eval.get("_metric_values_extra"), Mapping):
                base_row["metric_values"].update(dict(latest_eval["_metric_values_extra"]))
                if p_values_out is not None and latest_eval.get("_p_value") is not None:
                    p_values_out[cell_id] = float(latest_eval["_p_value"])
        elif len(raw_evals) == 1:
            r0 = raw_evals[0]
            if isinstance(r0.get("_metric_values_extra"), Mapping):
                base_row["metric_values"].update(dict(r0["_metric_values_extra"]))
            if raw_pairs_out is not None:
                raw_pairs_out[cell_id] = r0["_raw_pair"]
            if p_values_out is not None and r0.get("_p_value") is not None:
                p_values_out[cell_id] = float(r0["_p_value"])
        elif len(raw_evals) > 1:
            common_keys = sorted(
                set.intersection(
                    *(
                        set(ev["_raw_pair"][0].keys()) & set(ev["_raw_pair"][1].keys())
                        for ev in raw_evals
                    )
                )
            )
            pooled_ours = {}
            pooled_ref = {}
            for k in common_keys:
                o_parts = [ev["_raw_pair"][0][k] for ev in raw_evals]
                r_parts = [ev["_raw_pair"][1][k] for ev in raw_evals]
                if all(isinstance(p, StringArray) for p in o_parts):
                    seq_o = [s for p in o_parts for s in p.to_list()]
                    pooled_ours[k] = StringArray.from_sequence(seq_o)
                else:
                    pooled_ours[k] = np.concatenate([np.asarray(p).ravel() for p in o_parts])
                if all(isinstance(p, StringArray) for p in r_parts):
                    seq_r = [s for p in r_parts for s in p.to_list()]
                    pooled_ref[k] = StringArray.from_sequence(seq_r)
                else:
                    pooled_ref[k] = np.concatenate([np.asarray(p).ravel() for p in r_parts])
            if raw_pairs_out is not None and pooled_ours and pooled_ref:
                raw_pairs_out[cell_id] = (pooled_ours, pooled_ref)
            blocking_pool = {
                "digest_mismatch",
                "fixture_mismatch",
                "side_not_invoked",
                "input_mismatch",
                "basis_insufficient",
                "input_quantization_confounded",
                "legacy_npz_unverified_input_quantization",
                "metric_mismatch",
                "degenerate_capture",
                "crashed",
                "c_np_failed",
                "rng_check_failed",
                "own_path_not_shown",
                SHAPE_MISMATCH_FLAG,
                OTHER_WEIGHTS_FLAG,
                *PRECISION_BLOCKING_FLAGS,
            }
            if (
                pooled_ours
                and pooled_ref
                and declared_kind in ("association", "distributional", "approximate")
                and not any(f in blocking_pool for f in flags)
            ):
                pooled_ev = evaluate_non_exact_kind(
                    parity_kind=declared_kind,
                    use=effective_use,
                    ours_arrays=pooled_ours,
                    ref_arrays=pooled_ref,
                    tol=tol_for_pa,
                    evidence_script_paths=ev_paths_cell,
                    evidence_script_shas=ev_shas_cell,
                    allow_all_nonfinite_matching_masks=bug_compatible,
                    record_root=(decl_path.parent if decl_path is not None else None),
                    store=store,
                    prefer_cas_metrics=prefer_cas_metrics,
                )
                base_row["metric_values"].update(dict(pooled_ev["metric_values"]))
                if p_values_out is not None and pooled_ev.get("p_value") is not None:
                    p_values_out[cell_id] = float(pooled_ev["p_value"])
                verdict = str(pooled_ev["verdict"])
                achieved_kinds = [declared_kind] if verdict == "pass" else []
                non_ks = [f for f in flags if f != "kind_shortfall"]
                flags = sorted(set(non_ks) | set(pooled_ev["flags"]))
            elif isinstance(latest_eval.get("_metric_values_extra"), Mapping):
                base_row["metric_values"].update(dict(latest_eval["_metric_values_extra"]))
                if p_values_out is not None and latest_eval.get("_p_value") is not None:
                    p_values_out[cell_id] = float(latest_eval["_p_value"])

        # Pool per_input_results & input_counts across ALL per_run_evals (P1-6)
        pi_evals = [ev for ev in per_run_evals if isinstance(ev.get("per_input_results"), Mapping)]
        if len(pi_evals) == 1:
            p0 = pi_evals[0]
            if isinstance(p0.get("_metric_values_extra"), Mapping) and not raw_evals:
                base_row["metric_values"].update(dict(p0["_metric_values_extra"]))
            if "input_counts" in p0:
                base_row["input_counts"] = dict(p0["input_counts"])
            base_row["per_input_results"] = dict(p0["per_input_results"])
        elif len(pi_evals) > 1:
            all_inp_keys: list[str] = []
            seen_inp: set[str] = set()
            for ev in pi_evals:
                for ik in ev["per_input_results"]:
                    if ik not in seen_inp:
                        seen_inp.add(ik)
                        all_inp_keys.append(ik)
            _pi_bad_order = {
                "digest_mismatch": 0,
                "fixture_mismatch": 1,
                "side_not_invoked": 2,
                "crashed": 3,
                "input_mismatch": 4,
                "rejection_mismatch": 5,
                "refusal_code_mismatch": 6,
                "decision_undefined": 7,
                "disagree": 8,
                "in_scope_refused": 9,
            }
            pooled_pi: dict[str, dict[str, Any]] = {}
            for ik in all_inp_keys:
                non_missing = [
                    dict(ev["per_input_results"][ik])
                    for ev in pi_evals
                    if ik in ev["per_input_results"]
                    and ev["per_input_results"][ik].get("status") != "missing"
                ]
                if not non_missing:
                    pooled_pi[ik] = {"agreed": False, "status": "missing"}
                    continue
                failed_entries = [e for e in non_missing if e.get("agreed") is not True]
                if failed_entries:
                    failed_entries.sort(
                        key=lambda e: _pi_bad_order.get(str(e.get("status", "")), 99)
                    )
                    pooled_pi[ik] = failed_entries[0]
                else:
                    pooled_pi[ik] = non_missing[-1]
            report_in_scope_refused_pooled = (
                bool(plan_cell["report_in_scope_refused"])
                if plan_cell.get("report_in_scope_refused") is not None
                else bool(effective_use.get("report_in_scope_refused", False))
            )
            p_total = len(pooled_pi)
            p_agree = sum(1 for v in pooled_pi.values() if v.get("agreed") is True)
            p_missing = sum(1 for v in pooled_pi.values() if v.get("status") == "missing")
            p_crashed = sum(1 for v in pooled_pi.values() if v.get("status") == "crashed")
            p_both_rej = sum(1 for v in pooled_pi.values() if v.get("status") == "both_rejected")
            p_in_scope_refused = sum(
                1 for v in pooled_pi.values() if v.get("status") == "in_scope_refused"
            )
            p_fail = (
                p_total - p_agree - p_in_scope_refused
                if report_in_scope_refused_pooled
                else p_total - p_agree
            )
            pooled_counts = {
                "total": p_total,
                "agreeing": p_agree,
                "failing": p_fail,
                "missing": p_missing,
                "crashed": p_crashed,
                "both_rejected": p_both_rej,
            }
            if report_in_scope_refused_pooled:
                pooled_counts["in_scope_refused"] = p_in_scope_refused
            base_row["input_counts"] = pooled_counts
            base_row["per_input_results"] = pooled_pi
            blocking_pi = {
                "digest_mismatch",
                "fixture_mismatch",
                "side_not_invoked",
                "input_mismatch",
                "statistic_undefined",
                "basis_insufficient",
                "input_quantization_confounded",
                "degenerate_capture",
                "c_np_failed",
                "rng_check_failed",
                "own_path_not_shown",
                SHAPE_MISMATCH_FLAG,
                OTHER_WEIGHTS_FLAG,
                *PRECISION_BLOCKING_FLAGS,
            }
            if declared_kind == "behavioural" and not any(f in blocking_pi for f in flags):
                raw_thr = effective_use.get("threshold", 1.0)
                if isinstance(raw_thr, Mapping):
                    raw_thr = raw_thr.get("value", 1.0)
                thr = float(raw_thr)
                alpha_beh = float(effective_use.get("alpha", 0.05))
                min_n = int(effective_use.get("min_n", 1))
                mv_p: dict[str, Any] = {
                    "threshold": thr,
                    "rate": p_agree / max(1, p_total),
                    "n": p_total,
                    "agreeing": p_agree,
                }
                non_ks = [f for f in flags if f != "kind_shortfall"]
                if p_total < min_n:
                    verdict = "inconclusive"
                    achieved_kinds = []
                    flags = sorted(set(non_ks) | {"statistic_undefined"})
                elif thr >= 1.0:
                    if p_agree == p_total and p_missing == 0 and p_crashed == 0:
                        verdict = "pass"
                        achieved_kinds = ["behavioural"]
                        flags = non_ks
                    else:
                        verdict = "fail"
                        achieved_kinds = []
                        flags = sorted(set(non_ks) | {"kind_shortfall"})
                else:
                    ci_lo, ci_hi = clopper_pearson_ci(p_agree, p_total, alpha=alpha_beh)
                    mv_p.update(
                        {
                            "ci_low": ci_lo,
                            "ci_high": ci_hi,
                            "alpha": alpha_beh,
                            "alpha_adjusted": alpha_beh,
                        }
                    )
                    if p_crashed > 0:
                        verdict = "fail"
                        achieved_kinds = []
                        flags = sorted(set(non_ks) | {"kind_shortfall"})
                    elif ci_lo >= thr:
                        verdict = "pass"
                        achieved_kinds = ["behavioural"]
                        flags = non_ks
                    elif ci_hi < thr:
                        verdict = "fail"
                        achieved_kinds = []
                        flags = sorted(set(non_ks) | {"kind_shortfall"})
                    else:
                        verdict = "inconclusive"
                        achieved_kinds = []
                        flags = non_ks
                base_row["metric_values"].update(mv_p)
            elif isinstance(latest_eval.get("_metric_values_extra"), Mapping) and not raw_evals:
                base_row["metric_values"].update(dict(latest_eval["_metric_values_extra"]))
        elif "input_counts" in latest_eval:
            base_row["input_counts"] = latest_eval["input_counts"]

        if len(raw_evals) > 1:
            batch_nd = evaluate_batches_nondegeneracy(
                [ev["_raw_pair"][0] for ev in raw_evals],
                [ev["_raw_pair"][1] for ev in raw_evals],
                input_keys=[ev["input_key"] for ev in raw_evals],
                seam=find_component_seam(declaration, comp_id),
                tol=tol_for_pa,
                allow_all_nonfinite_matching_masks=bug_compatible,
            )
            if batch_nd["status"] == "degenerate":
                cur_nd = base_row.get("nondegeneracy")
                prev_reasons = cur_nd.get("reasons", []) if isinstance(cur_nd, Mapping) else []
                base_row["nondegeneracy"] = {
                    "status": "degenerate",
                    "reasons": list(dict.fromkeys([*prev_reasons, *batch_nd["reasons"]])),
                }
                if not all(is_kind_mismatch_only_reason(r) for r in batch_nd["reasons"]):
                    if "degenerate_capture" not in flags:
                        flags.append("degenerate_capture")
                    if verdict == "pass":
                        verdict = "inconclusive"
                        achieved_kinds = []

        if (saw_unknown_run or saw_wrong_project) and verdict == "pass":
            verdict = "inconclusive"
        if MIXED_READ_FLAG in flags and verdict == "pass":  # pooled anew above
            verdict = "inconclusive"
            achieved_kinds = []

        masks = stored_mask_keys(
            declared_kind,
            effective_use,
            [side for ev in raw_evals for side in ev["_raw_pair"]],
        )
        # A failure that is not the metric's own (digest, fixture, ...) stays a failure.
        if masks and (
            verdict != "fail"
            or set(flags) <= {"kind_shortfall", "pooled_run_failure", STORED_MASK_FLAG}
        ):
            verdict = "inconclusive"
            achieved_kinds = []
            flags = sorted(
                (set(flags) - {"kind_shortfall", "pooled_run_failure"}) | {STORED_MASK_FLAG}
            )
            for key in _MASK_POLLUTED_VALUES:
                base_row["metric_values"].pop(key, None)
            for out in (raw_pairs_out, p_values_out):
                if out is not None:
                    out.pop(cell_id, None)

        # Every flagged cell says why, also one that a different fault keeps at fail.
        if STORED_MASK_FLAG in flags:
            base_row["metric_values"]["reason"] = f"`{cell_id}` {stored_mask_text(masks)}"

        base_row["achieved_kinds"] = achieved_kinds
        base_row["verdict"] = verdict
        base_row["flags"] = flags

    if base_row.get("per_input_results"):
        refused = port_refused_inputs(usable_manifests, base_row["per_input_results"])
        if refused is not None:
            base_row["port_refused_inputs"] = refused

    # A recorded call that raised never disappears, whatever the other calls and runs returned.
    if base_row["verdict"] not in ("waived", "not_covered"):
        raised_by_manifest = [
            unagreed_raises(m, effective_use, sealed=ref_kind == "sealed_dump")
            for m in usable_manifests
        ]
        raised_items = [item for items in raised_by_manifest for item in items]
        if raised_items and (base_row["verdict"] != "fail" or _holm_could_pass(base_row)):
            base_row["verdict"] = "fail"
            base_row["achieved_kinds"] = []
            base_row["flags"] = [*base_row["flags"], "crashed"]
            bad = {
                m.get("manifest_sha256")
                for m, items in zip(usable_manifests, raised_by_manifest, strict=True)
                if items
            }
            for run_verdict in base_row["run_verdicts"]:
                if run_verdict["manifest_sha256"] in bad and run_verdict["verdict"] != "fail":
                    run_verdict["verdict"] = "fail"
                    run_verdict["flags"] = [*run_verdict["flags"], "crashed"]
        if raised_calls_out is not None:
            details = raise_details(raised_items)
            for m, items in zip(usable_manifests, raised_by_manifest, strict=True):
                if not items:
                    details += agreed_only_details(m)
            if pooling_rule == "per_input":
                details += refusal_details(
                    usable_manifests, base_row.get("per_input_results") or {}
                )
            details += unlisted_status_details(usable_manifests, effective_use)
            raised_calls_out.extend({"cell_id": cell_id, "detail": d} for d in details)

    # G06 and G07 (§3.11.2, §6.4): our code key, environment, runtime and git state of the runs that
    # survived G03/G05. Confirmatory records only. Only a pass becomes inconclusive; any other verdict
    # keeps itself and gains the flags.
    if (
        str(declaration.get("parity", {}).get("mode", "")) == "confirmatory"
        and not plan_cell.get("exploratory", False)
        and base_row["verdict"] not in ("waived", "not_covered")
        and usable_manifests
    ):
        dump_sha256 = (
            str(ref_entry.get("identity", {}).get("dump_sha256", "")).strip().lower() or None
            if ref_kind == "sealed_dump"
            else None
        )
        env_findings = check_cell_env(
            usable_manifests=usable_manifests,
            runs_by_id=runs_by_id,
            store_root=store.root,
            declaration=declaration,
            ref_kind=ref_kind,
            pairing=str(plan_cell.get("pairing") or ""),
            cache=env_cache,
            plan_cell=plan_cell,
            declared_kind=declared_kind,
            dump_sha256=dump_sha256,
            ref_entry=ref_entry,
            decl_path=decl_path,
        )
        base_row["env_evidence"] = env_findings.evidence
        for fl in env_findings.flags:
            if fl not in base_row["flags"]:
                base_row["flags"].append(fl)
        if env_findings.reasons and base_row["verdict"] == "pass":
            base_row["verdict"] = "inconclusive"
        if env_findings.snapshot_commits:
            base_row["snapshot_commits"] = env_findings.snapshot_commits

    # G16 (§3.11.2): a cell that rests on a judgement-bearing block with no judgement record is
    # inconclusive, reason judgement_missing (a passing cell only; see the rule below).
    tolerance_key = plan_cell.get("tolerance_id")
    if ("use", use_id) in missing_judgement_keys or (
        tolerance_key is not None and ("tolerance", str(tolerance_key)) in missing_judgement_keys
    ):
        # Rule: only a pass becomes inconclusive. A not_run cell has no evidence to be inconclusive about
        # (it stays not_run and still carries the flag). A fail stays a fail, and an inconclusive stays so.
        if base_row["verdict"] == "pass":
            base_row["verdict"] = "inconclusive"
        if FLAG_JUDGEMENT_MISSING not in base_row["flags"]:
            base_row["flags"].append(FLAG_JUDGEMENT_MISSING)

    # G08 (§3.11.2, §4.4): unverified registry or drift flips pass -> inconclusive and marks registry_unverified.
    if registry_check is not None and not registry_check.verified:
        if base_row["verdict"] == "pass":
            base_row["verdict"] = "inconclusive"
        if FLAG_REGISTRY_UNVERIFIED not in base_row["flags"]:
            base_row["flags"].append(FLAG_REGISTRY_UNVERIFIED)

    # G19 (§3.15.6): production_shape cells must satisfy registry AxisBounds across all pooled manifests.
    if base_row["verdict"] not in ("waived", "not_covered", "not_run") and usable_manifests:
        tier_verdict, tier_flags = check_cell_tier_bounds(
            plan_cell,
            usable_manifests,
            registry_check.snapshot if registry_check is not None else None,
            notes_out=tier_notes_out,
            cell_id=cell_id,
        )
        if tier_verdict is not None:
            if base_row["verdict"] in ("pass", "inconclusive"):
                base_row["verdict"] = tier_verdict
            for fl in tier_flags:
                if fl not in base_row["flags"]:
                    base_row["flags"].append(fl)

    # A cell with evidence that cannot be read is not one without evidence: the lost result may have
    # failed. Neither leaving it out nor passing on the rest is known to be right.
    if lost_runs and base_row["verdict"] != "waived":
        if base_row["verdict"] in ("pass", "not_run", "not_covered"):
            base_row["verdict"] = "inconclusive"
        named = ", ".join(sorted(set(lost_runs)))
        base_row["reason"] = (
            f"evidence of run {named} is in the store but the run is in neither the catalog nor "
            "a readable receipt: ingest its bundle again (bth parity ingest), or, for a run from "
            "a catalog, grade with the catalog that holds it. If it cannot be had again, supersede "
            "it by a run of this cell made after its evidence was stored (run the cell again and "
            "use the new run): bth parity supersede --record "
            f"{declaration.get('parity', {}).get('record_id', '<record>')} --from-run "
            f"{sorted(set(lost_runs))[0]} --to-run <run id> --reason <why>"
        )

    if cell_ev_levels_out is not None:
        cell_ev_levels_out[cell_id] = tuple(str(ev["evidence_level"]) for ev in per_run_evals)

    if run_hooks:
        for hook in hooks:
            extra_overlays = hook(base_row, declaration)
            for ov in extra_overlays:
                if ov not in base_row["overlays"]:
                    base_row["overlays"].append(ov)
        if context_hooks:
            if context is None:
                raise ValueError("context_hooks require a GradeContext")
            for ctx_hook in context_hooks:
                for ov in ctx_hook(base_row, declaration, context):
                    if ov not in base_row["overlays"]:
                        base_row["overlays"].append(ov)

    base_row["evidence_level"] = _derive_cell_evidence_level(
        per_run_evals,
        overlays=base_row["overlays"],
        flags=base_row["flags"],
    )
    return base_row


def _apply_post_cell_hooks(
    cells: list[dict[str, Any]],
    *,
    declaration: Mapping[str, Any],
    hooks: Sequence[CellOverlayHook],
    context: GradeContext | None,
    context_hooks: Sequence[ContextCellHook],
    cell_ev_levels: Mapping[str, tuple[str, ...]],
) -> None:
    for cell_row in cells:
        cid = str(cell_row["cell_id"])
        if cid not in cell_ev_levels:
            # Withheld replay cells kept verbatim from stored_result; do not mutate them.
            continue
        for hook in hooks:
            extra_overlays = hook(cell_row, declaration)
            for ov in extra_overlays:
                if ov not in cell_row["overlays"]:
                    cell_row["overlays"].append(ov)
        if context_hooks:
            if context is None:
                raise ValueError("context_hooks require a GradeContext")
            for ctx_hook in context_hooks:
                for ov in ctx_hook(cell_row, declaration, context):
                    if ov not in cell_row["overlays"]:
                        cell_row["overlays"].append(ov)
        ev_levels = cell_ev_levels[cid]
        cell_row["evidence_level"] = _derive_cell_evidence_level(
            [{"evidence_level": lvl} for lvl in ev_levels],
            overlays=cell_row["overlays"],
            flags=cell_row["flags"],
        )


def _cell_referenced_shas(
    *,
    cell_id: str,
    plan_cell: Mapping[str, Any],
    declaration: Mapping[str, Any],
    manifests_by_cell: Mapping[str, list[dict[str, Any]]],
    runs_by_id: Mapping[str, Run],
    declared_cell_runs: Mapping[str, Sequence[str]],
    stored_cell: Mapping[str, Any] | None = None,
) -> set[str]:
    """Return all lowercase SHA-256 digests referenced by *cell_id* across manifests, runs, and dumps."""
    shas: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            norm = val.strip().lower()
            if len(norm) == 64 and all(c in "0123456789abcdef" for c in norm):
                shas.add(norm)

    for m in manifests_by_cell.get(cell_id, ()):
        _add(m.get("manifest_sha256"))
        _add(m.get("ours_bundle_sha256"))
        _add(m.get("reference_bundle_sha256"))
        _add(m.get("reference_dump_sha256"))
        _add(m.get("ref_env_blob_sha256"))
        inp = m.get("input_sha256")
        if isinstance(inp, Mapping):
            for side in ("ours", "reference"):
                for s in inp.get(side, ()) or ():
                    _add(s)
        for arr_key in ("ours_arrays", "reference_arrays"):
            amap = m.get(arr_key)
            if isinstance(amap, Mapping):
                for meta in amap.values():
                    if isinstance(meta, Mapping):
                        _add(meta.get("canonical_digest"))
        rid = str(m.get("run_id", ""))
        run = runs_by_id.get(rid)
        if run is not None:
            _add(getattr(run, "env_blob_sha256", None))

    for rid in declared_cell_runs.get(cell_id, ()):
        run = runs_by_id.get(str(rid))
        if run is not None:
            _add(getattr(run, "env_blob_sha256", None))

    if isinstance(stored_cell, Mapping):
        _add(stored_cell.get("cell_evidence_sha256"))
        for s in stored_cell.get("cell_evidence_sha256s", ()) or ():
            _add(s)
        inp = stored_cell.get("input_sha256")
        if isinstance(inp, Mapping):
            for side in ("ours", "reference"):
                for s in inp.get(side, ()) or ():
                    _add(s)

    for ref in declaration.get("reference", ()) or ():
        if isinstance(ref, Mapping) and ref.get("kind") == "sealed_dump":
            ident = ref.get("identity")
            if isinstance(ident, Mapping):
                _add(ident.get("dump_sha256"))

    tol_id = plan_cell.get("tolerance_id")
    for tol in declaration.get("tolerance", ()) or ():
        if isinstance(tol, Mapping) and (tol_id is None or tol.get("id") == tol_id):
            be = tol.get("basis_evidence")
            if isinstance(be, Mapping):
                _add(be.get("dump_sha256"))

    return shas


def _extract_cell_ours_arrays_by_key(
    cell_row: Mapping[str, Any],
    *,
    store: ParityStore,
    manifests_by_sha: Mapping[str, Mapping[str, Any]],
    bundle_npz_cache: dict[str, dict[str, np.ndarray]],
) -> tuple[list[str], dict[Any, list[dict[str, np.ndarray | StringArray]]], bool]:
    """Load all unique ``cell_evidence_sha256s`` manifests' ``ours`` arrays keyed by input."""
    raw_shas = cell_row.get("cell_evidence_sha256s")
    candidates: list[str] = []
    if isinstance(raw_shas, Sequence) and not isinstance(raw_shas, (str, bytes)):
        for s in raw_shas:
            if isinstance(s, str) and s.strip() and s.strip() not in candidates:
                candidates.append(s.strip())
    single_sha = cell_row.get("cell_evidence_sha256")
    if isinstance(single_sha, str) and single_sha.strip() and single_sha.strip() not in candidates:
        candidates.append(single_sha.strip())
    if not candidates:
        return [], {}, True

    by_key: dict[Any, list[dict[str, np.ndarray | StringArray]]] = {}
    for m_sha in candidates:
        man: Mapping[str, Any] | None = manifests_by_sha.get(m_sha)
        if man is None:
            try:
                man = json.loads(store.get_bytes(m_sha).decode("utf-8"))
            except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
                return candidates, {}, True
        if not isinstance(man, Mapping):
            return candidates, {}, True
        bsha = man.get("ours_bundle_sha256")
        if man.get("per_input") is not None:
            pi_map = man["per_input"]
            if not isinstance(pi_map, Mapping):
                return candidates, {}, True
            raw_npz: dict[str, np.ndarray] | None = None
            if isinstance(bsha, str) and bsha.strip():
                try:
                    if bsha not in bundle_npz_cache:
                        bundle_npz_cache[bsha] = _load_bundle_arrays(store, bsha)
                    raw_npz = bundle_npz_cache[bsha]
                except (
                    FileNotFoundError,
                    ValueError,
                    KeyError,
                    zipfile.BadZipFile,
                    EOFError,
                    OSError,
                ):
                    return candidates, {}, True
            for inp_sha, pi_entry in pi_map.items():
                if not isinstance(pi_entry, Mapping):
                    continue
                ours_side = pi_entry.get("ours")
                if not isinstance(ours_side, Mapping) or ours_side.get("status") != "accepted":
                    continue
                if raw_npz is None:
                    return candidates, {}, True
                try:
                    arrs, _ = _extract_entries_with_dtypes(raw_npz, ours_side.get("arrays"))
                except (ValueError, KeyError):
                    return candidates, {}, True
                by_key.setdefault(str(inp_sha), []).append(arrs)
        else:
            if not isinstance(bsha, str) or not bsha.strip():
                return candidates, {}, True
            try:
                if bsha not in bundle_npz_cache:
                    bundle_npz_cache[bsha] = _load_bundle_arrays(store, bsha)
                raw_npz = bundle_npz_cache[bsha]
                arrs, _ = _extract_entries_with_dtypes(raw_npz, man.get("ours_arrays"))
            except (
                FileNotFoundError,
                ValueError,
                KeyError,
                zipfile.BadZipFile,
                EOFError,
                OSError,
            ):
                return candidates, {}, True
            inp = man.get("input_sha256")
            inp_ours = (
                tuple(sorted(str(x) for x in inp.get("ours", [])))
                if isinstance(inp, Mapping)
                else ()
            )
            by_key.setdefault(inp_ours, []).append(arrs)
    return candidates, by_key, False


def _apply_precision_qualification(
    *,
    evaluated_cells: list[dict[str, Any]],
    declaration: Mapping[str, Any],
    store: ParityStore,
    manifests: Sequence[Mapping[str, Any]],
    parity_mode: str,
    skipped_cids: set[str],
) -> None:
    """Enforce component-level ``precision_partition`` and ``precision_qualification`` gates (§4.4)."""
    components_by_id = {
        str(c["id"]): c
        for c in declaration.get("component", ()) or ()
        if isinstance(c, Mapping) and c.get("id")
    }
    if not components_by_id:
        return

    plan_by_cid: dict[str, Mapping[str, Any]] = {}
    for pc in declaration.get("cell_plan", ()) or ():
        if not isinstance(pc, Mapping):
            continue
        cid = compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        plan_by_cid[cid] = pc

    cells_by_cid = {str(c["cell_id"]): c for c in evaluated_cells}
    manifests_by_sha = {
        str(m["manifest_sha256"]): m
        for m in manifests
        if isinstance(m, Mapping) and m.get("manifest_sha256")
    }
    bundle_npz_cache: dict[str, dict[str, np.ndarray]] = {}

    def _cell_match_sig(row: Mapping[str, Any]) -> tuple[str, str, str, str, str, str]:
        return (
            str(row.get("component_id", "")),
            canonical_json(row.get("knob_setting")),
            canonical_json(row.get("axis_value")),
            str(row.get("data_tier", "")),
            str(row.get("pairing", "")),
            str(row.get("pooling_rule", "")),
        )

    for cell_row in evaluated_cells:
        cid = str(cell_row.get("cell_id", ""))
        if cid in skipped_cids:
            continue
        if str(cell_row.get("verdict", "")) in ("waived", "not_covered", "not_run"):
            continue
        comp_id = str(cell_row.get("component_id", ""))
        comp = components_by_id.get(comp_id)
        if comp is None:
            continue
        pp = (
            comp.get("precision_partition")
            if isinstance(comp.get("precision_partition"), Mapping)
            else None
        )
        pq = (
            comp.get("precision_qualification")
            if isinstance(comp.get("precision_qualification"), Mapping)
            else None
        )
        if pp is None and pq is None:
            continue
        use_id = str(cell_row.get("use_id", ""))
        if pq is not None and use_id == str(pq.get("baseline_use_id", "")):
            continue

        qual_status = (
            str(pq.get("qualification_status", "unqualified")) if pq is not None else "unqualified"
        )
        pe = dict(cell_row.get("precision_evidence") or {})
        if qual_status != "qualified":
            pe["qualification_status"] = qual_status
            if parity_mode == "confirmatory":
                cell_row["verdict"] = "fail"
                cell_row["achieved_kinds"] = []
                if "precision_partition_unqualified" not in cell_row["flags"]:
                    cell_row["flags"].append("precision_partition_unqualified")
            cell_row["precision_evidence"] = pe
            continue

        assert pq is not None
        baseline_use_id = str(pq.get("baseline_use_id", ""))
        deg_rtol = float(pq.get("max_output_degradation_rtol", 0.0))
        deg_atol = float(
            pq["max_output_degradation_atol"]
            if pq.get("max_output_degradation_atol") is not None
            else 1e-12
        )

        target_sig = _cell_match_sig(cell_row)
        matching_baselines = [
            cand
            for cand in evaluated_cells
            if str(cand.get("use_id", "")) == baseline_use_id
            and _cell_match_sig(cand) == target_sig
        ]
        # Also verify plan_cell pooling_rule matches (already in signature)
        _ = plan_by_cid, cells_by_cid
        if not matching_baselines or any(
            str(b.get("verdict", "")) != "pass" for b in matching_baselines
        ):
            cell_row["verdict"] = "fail"
            cell_row["achieved_kinds"] = []
            if "precision_qualification_missing" not in cell_row["flags"]:
                cell_row["flags"].append("precision_qualification_missing")
            pe["qualification_status"] = "qualified"
            pe["baseline_use_id"] = baseline_use_id
            pe["passed"] = False
            cell_row["precision_evidence"] = pe
            continue

        low_shas, low_by_key, low_err = _extract_cell_ours_arrays_by_key(
            cell_row,
            store=store,
            manifests_by_sha=manifests_by_sha,
            bundle_npz_cache=bundle_npz_cache,
        )
        base_row = matching_baselines[0]
        base_shas, base_by_key, base_err = _extract_cell_ours_arrays_by_key(
            base_row,
            store=store,
            manifests_by_sha=manifests_by_sha,
            bundle_npz_cache=bundle_npz_cache,
        )
        if low_err or base_err or not low_by_key or not base_by_key:
            cell_row["verdict"] = "fail"
            cell_row["achieved_kinds"] = []
            if "precision_qualification_missing" not in cell_row["flags"]:
                cell_row["flags"].append("precision_qualification_missing")
            pe["qualification_status"] = "qualified"
            pe["baseline_use_id"] = baseline_use_id
            pe["baseline_cell_id"] = str(base_row.get("cell_id", ""))
            pe["passed"] = False
            cell_row["precision_evidence"] = pe
            continue

        missing_baseline_key = False
        qual_failed = False
        compared_pairs = 0
        max_abs_deg = 0.0
        max_rel_deg = 0.0

        for ikey, low_list in low_by_key.items():
            base_list = base_by_key.get(ikey)
            if not base_list:
                missing_baseline_key = True
                continue
            for low_arrs in low_list:
                for base_arrs in base_list:
                    common_keys = sorted(set(low_arrs) & set(base_arrs))
                    for ak in common_keys:
                        lv = low_arrs[ak]
                        bv = base_arrs[ak]
                        if isinstance(lv, StringArray) or isinstance(bv, StringArray):
                            continue
                        la = np.asarray(lv)
                        ba = np.asarray(bv)
                        l_fc = np.issubdtype(la.dtype, np.floating) or np.issubdtype(
                            la.dtype, np.complexfloating
                        )
                        b_fc = np.issubdtype(ba.dtype, np.floating) or np.issubdtype(
                            ba.dtype, np.complexfloating
                        )
                        if not l_fc and not b_fc:
                            continue
                        compared_pairs += 1
                        if l_fc != b_fc or la.shape != ba.shape or la.size == 0:
                            qual_failed = True
                            continue
                        fin_l = np.isfinite(la)
                        fin_b = np.isfinite(ba)
                        if not np.array_equal(fin_l, fin_b) or not np.any(fin_b):
                            qual_failed = True
                            continue
                        work_dt = (
                            np.complex128
                            if (np.iscomplexobj(la) or np.iscomplexobj(ba))
                            else np.float64
                        )
                        la_f = la[fin_b].astype(work_dt)
                        ba_f = ba[fin_b].astype(work_dt)
                        diff = np.abs(la_f - ba_f)
                        base_abs = np.abs(ba_f)
                        bound = deg_atol + deg_rtol * base_abs
                        if bool(np.any(diff > bound)):
                            qual_failed = True
                        cur_abs = float(np.max(diff))
                        max_abs_deg = max(max_abs_deg, cur_abs)
                        nz = base_abs > 0.0
                        if bool(np.any(nz)):
                            cur_rel = float(np.max(diff[nz] / base_abs[nz]))
                            max_rel_deg = max(max_rel_deg, cur_rel)

        if compared_pairs == 0 and not qual_failed:
            missing_baseline_key = True

        pe.update(
            {
                "qualification_status": "qualified",
                "baseline_use_id": baseline_use_id,
                "baseline_cell_id": str(base_row.get("cell_id", "")),
                "checked_manifests": len(low_shas),
                "checked_baseline_manifests": len(base_shas),
                "max_output_degradation_atol": deg_atol,
                "max_output_degradation_rtol": deg_rtol,
                "observed_max_abs_degradation": max_abs_deg if compared_pairs > 0 else None,
                "observed_max_rel_degradation": max_rel_deg if compared_pairs > 0 else None,
                "passed": (not missing_baseline_key and not qual_failed),
            }
        )
        cell_row["precision_evidence"] = pe

        if missing_baseline_key:
            cell_row["verdict"] = "fail"
            cell_row["achieved_kinds"] = []
            if "precision_qualification_missing" not in cell_row["flags"]:
                cell_row["flags"].append("precision_qualification_missing")
        if qual_failed:
            cell_row["verdict"] = "fail"
            cell_row["achieved_kinds"] = []
            if "precision_qualification_failed" not in cell_row["flags"]:
                cell_row["flags"].append("precision_qualification_failed")


_PRECISION_QUAL_FLAGS = frozenset(
    {
        "precision_partition_unqualified",
        "precision_qualification_missing",
        "precision_qualification_failed",
    }
)


def _snapshot_holm_cells(
    cells: Sequence[Mapping[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[str, list[str], list[str], dict[str, Any]]]:
    snap: dict[str, tuple[str, list[str], list[str], dict[str, Any]]] = {}
    for cell in cells:
        cid = str(cell.get("cell_id", ""))
        uid = str(cell.get("use_id", ""))
        use = effective_uses_by_cell_id.get(cid) or uses_by_id.get(uid)
        if not isinstance(use, Mapping) or str(use.get("multiplicity", "")) != "holm":
            continue
        snap[cid] = (
            str(cell.get("verdict", "")),
            list(cell.get("flags") or []),
            list(cell.get("achieved_kinds") or []),
            copy.deepcopy(dict(cell.get("metric_values") or {})),
        )
    return snap


def _apply_precision_qualification_and_reconcile_holm(
    *,
    evaluated_cells: list[dict[str, Any]],
    declaration: Mapping[str, Any],
    store: ParityStore,
    manifests: Sequence[Mapping[str, Any]],
    parity_mode: str,
    skipped_cids: set[str],
    pre_holm_snapshot: Mapping[str, tuple[str, list[str], list[str], dict[str, Any]]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    raw_pairs_by_cell_id: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
    p_values_by_cell_id: Mapping[str, float],
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]],
    evidence_script_paths: Sequence[Path],
    evidence_script_shas: Sequence[str],
    record_root: Path | None,
    prefer_cas_metrics: bool,
    target_repo_roots: Sequence[str | Path],
    reference_repo_roots: Sequence[str | Path],
    loaded_files: Sequence[Mapping[str, Any]],
    record_id: str,
    stored_levels: Mapping[str, Any] | None = None,
) -> None:
    """Run precision qualification after G06/G07/G21/G23/G26 and recompute Holm siblings if needed."""
    pre_qual_flags = {
        str(c.get("cell_id", "")): {f for f in (c.get("flags") or []) if f in _PRECISION_QUAL_FLAGS}
        for c in evaluated_cells
    }
    _apply_precision_qualification(
        evaluated_cells=evaluated_cells,
        declaration=declaration,
        store=store,
        manifests=manifests,
        parity_mode=parity_mode,
        skipped_cids=skipped_cids,
    )

    def _effective_uid(c: Mapping[str, Any]) -> str:
        cid = str(c.get("cell_id", ""))
        uid = str(c.get("use_id", ""))
        use = effective_uses_by_cell_id.get(cid) or uses_by_id.get(uid)
        if isinstance(use, Mapping):
            return str(use.get("id") or uid)
        return uid

    affected_holm_uids: set[str] = set()
    for cell in evaluated_cells:
        cid = str(cell.get("cell_id", ""))
        uid = str(cell.get("use_id", ""))
        use = effective_uses_by_cell_id.get(cid) or uses_by_id.get(uid)
        if not isinstance(use, Mapping) or str(use.get("multiplicity", "")) != "holm":
            continue
        now_qual_flags = {f for f in (cell.get("flags") or []) if f in _PRECISION_QUAL_FLAGS}
        if now_qual_flags - pre_qual_flags.get(cid, set()):
            affected_holm_uids.add(_effective_uid(cell))

    if not affected_holm_uids:
        return

    recompute_cells: list[dict[str, Any]] = []
    for cell in evaluated_cells:
        if _effective_uid(cell) not in affected_holm_uids:
            continue
        cid = str(cell.get("cell_id", ""))
        if cid not in pre_holm_snapshot:
            continue
        verdict, flags, achieved, mv = pre_holm_snapshot[cid]
        if set(cell.get("flags") or ()) - {"kind_shortfall"} == set(flags) - {"kind_shortfall"}:
            cell["verdict"] = verdict
            cell["flags"] = list(flags)
            cell["achieved_kinds"] = list(achieved)
            cell["metric_values"] = copy.deepcopy(mv)
            recompute_cells.append(cell)
        elif cell.get("verdict") == "pass":
            # A later rule only flagged it: its level is set again too.
            recompute_cells.append(cell)
        else:
            # A later rule changed it. It still counts for the level of the others, and a copy
            # does, as its own result stays.
            recompute_cells.append({**cell, "metric_values": copy.deepcopy(mv)})

    if recompute_cells:
        apply_holm_multiplicity_to_cells(
            recompute_cells,
            uses_by_id,
            raw_pairs_by_cell_id,
            p_values_by_cell_id=p_values_by_cell_id,
            effective_uses_by_cell_id=effective_uses_by_cell_id,
            evidence_script_paths=evidence_script_paths,
            evidence_script_shas=evidence_script_shas,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=prefer_cas_metrics,
            target_repo_roots=target_repo_roots,
            reference_repo_roots=reference_repo_roots,
            loaded_files=loaded_files,
            record_id=record_id,
            parity_mode=parity_mode,
            stored_levels=stored_levels,
            kept_cell_ids=skipped_cids,
        )


@collecting_order_notes
def _build_result_payload(
    *,
    declaration: Mapping[str, Any],
    decl_path: Path,
    decl_sha: str,
    impl_rev: str,
    baseline_sha: str | None,
    first_decl: Mapping[str, Any] | None,
    store: ParityStore,
    store_res: ParityStoreResolution,
    catalog_dir: Path | None,
    evidence_run_ids: Sequence[str] | None,
    declared_cell_runs: Mapping[str, Sequence[str]],
    expected_project_slug: str,
    as_of: str,
    gate_stages: Mapping[str, str],
    comparison_backend: Mapping[str, Any],
    overlay_hooks: Sequence[CellOverlayHook],
    context_hooks: Sequence[ContextCellHook] = (),
    ledger_mark: str | None = None,
    judgement_mark: str | None = None,
    replay: bool = False,
    recorded_mark_hash: str | None = None,
    recorded_judgement_hash: str | None = None,
    portable_context: PortableReplayContext | None = None,
    withheld_shas: frozenset[str] = frozenset(),
    stored_result: Mapping[str, Any] | None = None,
    named_inputs_out: set[str] | None = None,
    control_notes_out: list[str] | None = None,
    skipped_cells_out: list[str] | None = None,
    recorded_drift_run_id: str | None = None,
    recorded_drift_sha256: str | None = None,
    recorded_proving_run_id: str | None = None,
    recorded_proving_sha256: str | None = None,
    recorded_first_drift_run_id: str | None = None,
    recorded_first_drift_sha256: str | None = None,
    recorded_first_proving_run_id: str | None = None,
    recorded_first_proving_sha256: str | None = None,
    recorded_discrepancies_sha256: str | None = None,
    recorded_registered_discrepancies_sha256: str | None = None,
    has_recorded_registered_discrepancies_key: bool = False,
    recorded_nc_run_ids_by_use: Mapping[str, Sequence[str]] | None = None,
    recorded_first_nc_run_ids_by_use: Mapping[str, Sequence[str]] | None = None,
    reexec_meta_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record_id = str(declaration["parity"]["record_id"])
    disc_sha: str | None = None
    discrepancy_doc: dict[str, Any] | None = None
    if replay:
        if recorded_discrepancies_sha256 is not None:
            if not store.has(recorded_discrepancies_sha256):
                raise ParityVerifyError(
                    f"Missing discrepancies CAS blob {recorded_discrepancies_sha256!r} in store {store.root}"
                )
            disc_sha = recorded_discrepancies_sha256
            discrepancy_doc = parse_discrepancies_toml(store.get_bytes(disc_sha))
    else:
        disc_path = discover_discrepancies_path(decl_path)
        if disc_path is not None:
            raw_disc_bytes = disc_path.read_bytes()
            disc_sha = hashlib.sha256(raw_disc_bytes).hexdigest()
            if not store.has(disc_sha):
                store.put_bytes(raw_disc_bytes)
            discrepancy_doc = parse_discrepancies_toml(raw_disc_bytes)
    if replay and isinstance(stored_result, Mapping):
        pin_replay(stored_result)
    uses_by_id = {str(u["id"]): u for u in declaration.get("use", [])}
    tols_by_id = {
        str(t["id"]): t
        for t in declaration.get("tolerance", ())
        if isinstance(t, Mapping) and t.get("id") is not None
    }
    for u_obj in uses_by_id.values():
        validate_kind_declaration_rules(declaration, u_obj, None)
    for pc in declaration.get("cell_plan", ()):
        u_obj = uses_by_id.get(str(pc.get("use_id", "")))
        t_obj = tols_by_id.get(str(pc.get("tolerance_id", ""))) if pc.get("tolerance_id") else None
        if u_obj is not None and t_obj is not None:
            validate_kind_declaration_rules(declaration, u_obj, t_obj)
    allowed_cell_ids = {
        compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        for pc in declaration.get("cell_plan", [])
    }
    if first_decl is not None:
        for pc in first_decl.get("cell_plan", []):
            allowed_cell_ids.add(
                compute_cell_id(
                    str(pc["component_id"]),
                    str(pc["use_id"]),
                    pc["knob_setting"],
                    pc["axis_value"],
                    str(pc["data_tier"]),
                    str(pc["pairing"]),
                )
            )
    manifests = load_cell_evidence_for_record(store, record_id)
    for m in manifests:
        if m.get("record_id") != record_id:
            raise CellEvidenceError(
                f"Evidence manifest record_id {m.get('record_id')!r} does not match {record_id!r}"
            )
        if str(m.get("cell_id", "")) not in allowed_cell_ids:
            raise CellEvidenceError(
                f"Evidence manifest cell_id {m.get('cell_id')!r} is not in declared cell_plan for {record_id!r}"
            )
    # The results clock (§3.17.1) reads every run the record's manifests and declared cell runs name, before
    # any evidence_run_ids filter: naming only later runs must not hide an earlier result.
    results_clock_run_ids: list[str] = []
    for m in manifests:
        rid = str(m["run_id"])
        if rid not in results_clock_run_ids:
            results_clock_run_ids.append(rid)
    unfiltered_manifest_run_ids = frozenset(str(m["run_id"]) for m in manifests if m.get("run_id"))
    all_manifests = manifests
    if evidence_run_ids is not None:
        allowed_runs = set(evidence_run_ids)
        manifests = [m for m in manifests if m.get("run_id") in allowed_runs]

    manifests_by_cell: dict[str, list[dict[str, Any]]] = {}
    referenced_run_ids: list[str] = []
    for m in manifests:
        cid = str(m["cell_id"])
        manifests_by_cell.setdefault(cid, []).append(m)
        rid = str(m["run_id"])
        if rid not in referenced_run_ids:
            referenced_run_ids.append(rid)
    for rids in declared_cell_runs.values():
        for rid in rids:
            if rid not in referenced_run_ids:
                referenced_run_ids.append(rid)

    for rids in declared_cell_runs.values():
        for rid in rids:
            if str(rid) not in results_clock_run_ids:
                results_clock_run_ids.append(str(rid))
    standalone_runs, standalone_receipts = _load_standalone_runs(store, record_id=record_id)
    standalone_by_run = receipts_by_run(standalone_receipts)
    standalone_run_ids: set[str] = set(standalone_by_run)
    graded_decl_canon_sha = hashlib.sha256(
        json.dumps(
            dict(declaration), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()

    # A cell is not exposed only if nothing in the store is evidence for it. With several ingests, one
    # made for another version of the declaration says nothing about this one.
    standalone_not_exposed: set[str] = {
        str(cid)
        for receipt in standalone_receipts
        if len(standalone_receipts) == 1
        or receipt.get("canonical_declaration_sha256") == graded_decl_canon_sha
        for cid in receipt.get("not_exposed_cells") or ()
    } - {str(m["cell_id"]) for m in all_manifests}

    clock_runs_by_id = (
        _load_runs_by_id(
            catalog_dir,
            [*referenced_run_ids, *results_clock_run_ids],
            portable_context=portable_context,
        )
        if portable_context is not None
        else _load_runs_by_id(catalog_dir, [*referenced_run_ids, *results_clock_run_ids])
    )
    for rid in [*referenced_run_ids, *results_clock_run_ids]:
        if rid not in clock_runs_by_id and rid in standalone_runs:
            clock_runs_by_id[rid] = standalone_runs[rid]
    runs_by_id = {
        rid: clock_runs_by_id[rid] for rid in referenced_run_ids if rid in clock_runs_by_id
    }
    aux_run_ids = list(collect_discrepancy_run_ids(discrepancy_doc))
    for tol in declaration.get("tolerance", ()) or ():
        if isinstance(tol, Mapping) and isinstance(tol.get("basis_evidence"), Mapping):
            b_rid = tol["basis_evidence"].get("run_id")
            if isinstance(b_rid, str) and b_rid.strip():
                b_rid_clean = b_rid.strip()
                try:
                    safe_brid = validate_safe_store_segment(b_rid_clean, "basis_run_id")
                except ValueError:
                    safe_brid = ""
                if (
                    safe_brid
                    and (store.root / "basis_evidence" / f"{safe_brid}.json").is_file()
                    and b_rid_clean not in aux_run_ids
                ):
                    aux_run_ids.append(b_rid_clean)
    for ref_item in declaration.get("reference", []) or []:
        if isinstance(ref_item, Mapping) and ref_item.get("kind") == "published_values":
            ident = ref_item.get("identity")
            if isinstance(ident, Mapping) and isinstance(ident.get("transcription_run_id"), str):
                trid = ident["transcription_run_id"].strip()
                if trid and trid not in aux_run_ids:
                    aux_run_ids.append(trid)
    if aux_run_ids:
        aux_runs_by_id = (
            _load_runs_by_id(catalog_dir, aux_run_ids, portable_context=portable_context)
            if portable_context is not None
            else _load_runs_by_id(catalog_dir, aux_run_ids)
        )
        for rid in aux_run_ids:
            if rid not in aux_runs_by_id and rid in standalone_runs:
                aux_runs_by_id[rid] = standalone_runs[rid]
    else:
        aux_runs_by_id = {}
    # A grade finds other runs of an arm's script in the catalog. A replay adds none, except those
    # its grade recorded that it ordered (debt 4439): their unknown order may have decided it.
    ordered_ids: list[str] = []
    if replay and isinstance(stored_result, Mapping):
        check = (stored_result.get("grade_inputs") or {}).get("order_check") or {}
        ordered_ids = [str(r) for r in check.get("run_ids") or ()]
    if (
        ordered_ids or (not replay and catalog_dir is not None and portable_context is None)
    ) and isinstance(discrepancy_doc, Mapping):
        arm_script_fps: set[str] = set()
        for attr in discrepancy_doc.get("attribution") or ():
            if not isinstance(attr, Mapping):
                continue
            for arm in attr.get("arms") or ():
                if isinstance(arm, Mapping) and arm.get("run_id"):
                    r_arm = aux_runs_by_id.get(str(arm["run_id"]).strip())
                    arm_script_fps.update(_run_script_fingerprints(r_arm))
        for disc_e in discrepancy_doc.get("discrepancy") or ():
            if not isinstance(disc_e, Mapping):
                continue
            for rk in ("our_test_run_id", "reproduction_run_id"):
                rv = disc_e.get(rk)
                if isinstance(rv, str) and rv.strip():
                    r_disc = aux_runs_by_id.get(rv.strip())
                    arm_script_fps.update(_run_script_fingerprints(r_disc))
        found: Sequence[Run] = ()
        if arm_script_fps and replay:
            found = [
                r
                for r in _load_runs_by_id(
                    catalog_dir, ordered_ids, portable_context=portable_context
                ).values()
                if r.status == "completed" and r.project_slug == expected_project_slug
            ]
        elif arm_script_fps and catalog_dir is not None and catalog_dir.is_dir():
            found = list_runs(
                catalog_dir,
                project=expected_project_slug,
                status="completed",
                limit=1000,
                include_superseded=True,
            )
        for cand in found:
            if _run_script_fingerprints(cand) & arm_script_fps:
                aux_runs_by_id.setdefault(cand.id, cand)
    nc_run_ids = collect_nc_run_ids(store, record_id)

    def controls_among(sha: str, by_use: Mapping[str, Sequence[str]]) -> dict[str, str]:
        return controls_that_count_instead(
            store, record_id, sha, catalog_dir, portable_context, among=by_use
        )

    unordered_controls: list[tuple[str, str, str, str]] = []
    counted_instead: Mapping[str, str] = {}

    def hold_for_order(stem: str, chosen: str, other: str, why: str) -> None:
        unordered_controls.append((stem, chosen, other, why))

    if replay and recorded_nc_run_ids_by_use is not None:
        nc_run_ids_by_use = {
            str(k): [str(r) for r in v] for k, v in sorted(recorded_nc_run_ids_by_use.items())
        }
        first_ids = recorded_first_nc_run_ids_by_use or {}
        if not all(nc_run_ids_by_use.values()) or any(
            len(set(rids)) != len(rids) for rids in (*nc_run_ids_by_use.values(), *first_ids.values())
        ):
            raise ParityVerifyError(
                "Result JSON names no control run, or one twice, for a use in "
                "grade_inputs.nc_run_ids_by_use, which no grader writes. Grade again with "
                "`bth parity grade <declaration>`"
            )
        pinned_nc_for_main: dict[str, list[str]] | None = nc_run_ids_by_use
        by_control = ((stored_result or {}).get("grade_inputs") or {}).get("nc_run_ids_by_control")
        nc_by_control = (
            {str(k): str(v) for k, v in by_control.items()}
            if isinstance(by_control, Mapping)
            else controls_among(decl_sha, nc_run_ids_by_use)
        )
        for rids in nc_run_ids_by_use.values():
            for rid in rids:
                if rid not in nc_run_ids:
                    nc_run_ids.append(rid)
    else:
        instead = controls_that_count_instead(
            store, record_id, decl_sha, catalog_dir, portable_context, on_unknown=hold_for_order
        )
        nc_run_ids_by_use = collect_nc_run_ids_by_use(store, record_id, instead)
        pinned_nc_for_main = None
        nc_by_control = {stem: rid for stem, rid in instead.items() if rid}
        counted_instead = instead
        nc_run_ids += [rid for rid in instead.values() if rid and rid not in nc_run_ids]
    if replay and recorded_first_nc_run_ids_by_use is not None:
        for rids in recorded_first_nc_run_ids_by_use.values():
            for rid in rids:
                s_rid = str(rid)
                if s_rid not in nc_run_ids:
                    nc_run_ids.append(s_rid)
    elif isinstance(stored_result, Mapping):
        prev_first_nc = (stored_result.get("grade_inputs") or {}).get("first_nc_run_ids_by_use")
        if isinstance(prev_first_nc, Mapping):
            for rids in prev_first_nc.values():
                if isinstance(rids, Sequence) and not isinstance(rids, (str, bytes)):
                    for rid in rids:
                        s_rid = str(rid)
                        if s_rid not in nc_run_ids:
                            nc_run_ids.append(s_rid)
    nc_runs_by_id = (
        _load_runs_by_id(catalog_dir, nc_run_ids, portable_context=portable_context)
        if nc_run_ids and portable_context is not None
        else (
            _load_runs_by_id(catalog_dir, nc_run_ids)
            if nc_run_ids and catalog_dir is not None
            else {}
        )
    )
    for rid in nc_run_ids:
        if rid not in nc_runs_by_id and rid in standalone_runs:
            nc_runs_by_id[rid] = standalone_runs[rid]
    all_runs_by_id = {**aux_runs_by_id, **nc_runs_by_id, **runs_by_id}
    known_run_ids: list[str] = []
    for rid in [*referenced_run_ids, *nc_run_ids]:
        if (rid in runs_by_id or rid in nc_runs_by_id) and rid not in known_run_ids:
            known_run_ids.append(rid)
    validity_by_id: dict[str, ValidityResult] = {}
    if portable_context is not None:
        validity_by_id = {
            rid: portable_context.validity_by_id[rid]
            for rid in known_run_ids
            if rid in portable_context.validity_by_id
        }
    elif known_run_ids and catalog_dir is not None:
        validity_by_id = resolve_validity(known_run_ids, catalog_dir=catalog_dir)
        if not (catalog_dir / "bathos.db").is_file() and (catalog_dir / "archived_items").is_dir():
            # Cool-tier archived_items fallback before `bth compact` creates bathos.db (S5: never swallow errors)
            latest_arch: dict[str, Any] = {}
            for rec in sorted(
                read_archived_item_fragments(catalog_dir), key=lambda r: r.recorded_at
            ):
                latest_arch[rec.id] = rec
            archived_rids = {
                rid
                for rec in latest_arch.values()
                if rec.event == "archived"
                for rid in rec.run_ids
            }
            for rid in known_run_ids:
                if rid in archived_rids and (
                    rid not in validity_by_id or not validity_by_id[rid].is_hidden
                ):
                    cur = validity_by_id.get(rid)
                    validity_by_id[rid] = ValidityResult(
                        run_id=rid,
                        state="archived",
                        reason="cool-tier archived_items",
                        replacement_id=None,
                        version_source=cur.version_source if cur else "unknown",
                        evidence_tier=cur.evidence_tier if cur else "undeclared",
                        is_hidden=True,
                    )

    run_supersession_edges = _load_run_supersession_edges(
        catalog_dir, portable_context=portable_context
    )

    all_hooks = [*_REGISTERED_OVERLAY_HOOKS, *overlay_hooks]
    all_context_hooks = [*_REGISTERED_CONTEXT_HOOKS, *context_hooks]
    evaluation_cell_ids = [
        compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        for pc in declaration.get("cell_plan", [])
    ]
    grade_context = build_grade_context(
        record_id=record_id,
        store_root=store.root,
        ledger_high_water_mark=ledger_mark,
        runs_by_id=runs_by_id,
        catalog_dir=catalog_dir,
        portable_context=portable_context,
        validity_by_id=validity_by_id,
        nc_run_ids_by_use=nc_run_ids_by_use,
        evaluation_cell_ids=evaluation_cell_ids,
        nc_run_ids_by_control=nc_by_control,
    )
    # The mark must name an entry the ledger still holds, and (on a replay) with the hash recorded beside
    # it. A string compare in read_entries would otherwise accept a truncated ledger or another store.
    ledger_mark_hash: str | None = None
    if ledger_mark is not None:
        held = {e.entry_id: e for e in grade_context.ledger_entries}.get(ledger_mark)
        if held is None:
            raise ParityVerifyError(
                f"grade_inputs.ledger_high_water_mark {ledger_mark!r} is not an entry of the parity ledger "
                f"in {store.root}; the ledger was truncated or this is another store"
            )
        ledger_mark_hash = held.entry_hash
        if replay and recorded_mark_hash != ledger_mark_hash:
            raise ParityVerifyError(
                f"ledger entry {ledger_mark!r} has hash {ledger_mark_hash!r}, but the result recorded "
                f"{recorded_mark_hash!r}; the ledger entry was replaced"
            )
    # The judgement mark gets the same treatment: it must name a held entry, with its hash recorded.
    judgement_mark_hash: str | None = None
    if judgement_mark is not None:
        held_j = {
            e.entry_id: e for e in read_entries(judgement_root(store.root), up_to=judgement_mark)
        }.get(judgement_mark)
        if held_j is None:
            raise ParityVerifyError(
                f"grade_inputs.judgement_high_water_mark {judgement_mark!r} is not an entry of the judgement "
                f"chain in {store.root}; the chain was truncated or this is another store"
            )
        judgement_mark_hash = held_j.entry_hash
        if replay and recorded_judgement_hash != judgement_mark_hash:
            raise ParityVerifyError(
                f"judgement entry {judgement_mark!r} has hash {judgement_mark_hash!r}, but the result "
                f"recorded {recorded_judgement_hash!r}; the judgement entry was replaced"
            )
    # One cache for this grade: stored code keys and pin copies are read once per run, the dual-display
    # pass included.
    env_cache: dict[Any, Any] = {}
    # G20 (spec §3.16): a load-bearing unprobed assumption is carried by every citing cell.
    g20_cell_overlays = g20_overlays(declaration)
    # G03 and G05 apply to confirmatory records only (§3.17.2). An exploratory record amends freely.
    mode_str = str(declaration.get("parity", {}).get("mode", ""))
    entries_by_sha = declaration_entries_by_sha(grade_context)
    ordering_by_run: dict[str, RunOrdering] = {}
    if mode_str == "confirmatory":
        ordering_by_run = {
            rid: _classify_run_with_standalone(
                run,
                entries_by_sha,
                standalone_run_ids=standalone_run_ids,
                standalone_anchor=standalone_by_run.get(rid, {}).get("bundle_anchor"),
                standalone_canon_sha=standalone_by_run.get(rid, {}).get(
                    "canonical_declaration_sha256"
                ),
                graded_decl_canon_sha=graded_decl_canon_sha,
                graded_decl_sha=decl_sha,
                ledger={e.entry_id: e for e in grade_context.ledger_entries},
                store_root=grade_context.store_root,
            )
            for rid, run in runs_by_id.items()
        }
    # G16: judgement records are read up to the recorded judgement mark, so a judgement appended after
    # the grade does not change what --verify reproduces.
    missing_keys = missing_judgements(declaration, judgement_ids_upto(store.root, judgement_mark))
    # Registered declaration (§3.17.3): the latest version anchored before the first result. Results
    # start with the earliest run any manifest or declared cell run of the record names, before the
    # evidence_run_ids filter. Pilot runs are NOT enumerated (see REGISTRATION_BASIS).
    results_start = first_result_start(
        [clock_runs_by_id[rid] for rid in results_clock_run_ids if rid in clock_runs_by_id]
    )
    grade_context = dataclasses.replace(
        grade_context,
        results_runs=tuple(
            clock_runs_by_id[rid] for rid in results_clock_run_ids if rid in clock_runs_by_id
        ),
    )
    # Bounded at the grade's mark: an entry appended after it must not be read.
    marked_ledger = {e.entry_id: e for e in grade_context.ledger_entries}
    check_fallback_declared_after_results(
        store,
        declaration,
        record_id=record_id,
        first_result_ts=results_start.isoformat() if results_start is not None else None,
        stamped_after_results=lambda entry: result_known_before(
            entry, grade_context.results_runs, marked_ledger, grade_context.store_root
        ),
        result_decl_shas=[
            str(r.declaration_blob_sha256)
            for r in clock_runs_by_id.values()
            if r is not None and r.declaration_blob_sha256
        ],
    )
    first_has_prior_runs = bool((first_decl or {}).get("parity", {}).get("prior_runs"))
    am_sec = declaration.get("amendment")
    if (
        mode_str == "confirmatory"
        and isinstance(am_sec, Mapping)
        and am_sec.get("phase") == "pre_results"
    ):
        graded_decl_entry = entries_by_sha.get(decl_sha)
        decl_has_prior_runs = bool(declaration.get("parity", {}).get("prior_runs"))
        if (
            first_has_prior_runs
            or decl_has_prior_runs
            or graded_decl_entry is None
            or result_known_before(
                graded_decl_entry,
                grade_context.results_runs,
                {e.entry_id: e for e in grade_context.ledger_entries},
                grade_context.store_root,
            )
        ):
            raise ParityGradeError("pre_results amendment cannot apply after results exist")
    registered_sha = registered_declaration_sha(
        grade_context,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
        runs=[clock_runs_by_id[rid] for rid in results_clock_run_ids if rid in clock_runs_by_id],
    )
    # Nobody can show when a run that cannot be found took place, so no declaration version can be
    # shown to precede it.
    if any(str(m.get("run_id", "")) not in clock_runs_by_id for m in all_manifests):
        registered_sha = None
    registered_decl: dict[str, Any] | None = None
    if registered_sha is not None:
        if registered_sha == baseline_sha and first_decl is not None:
            registered_decl = dict(first_decl)
        elif registered_sha == decl_sha:
            registered_decl = dict(declaration)
        elif store.has(registered_sha):
            try:
                registered_decl = tomllib.loads(store.get_bytes(registered_sha).decode("utf-8"))
            except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValueError):
                registered_decl = None
    sealed_dump_cache: dict[str, dict[str, np.ndarray | StringArray]] = {}
    sealed_dump_dtypes_cache: dict[str, dict[str, str]] = {}
    floor_cache: dict[tuple[str, str | None], bool] = {}
    g11_floor_cache: dict[str, dict[str, Any]] = {}
    raw_pairs_by_cell_id: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    p_values_by_cell_id: dict[str, float] = {}
    effective_uses_by_cell_id: dict[str, Mapping[str, Any]] = {}
    registry_check = evaluate_registry_drift(
        store,
        declaration,
        as_of=as_of,
        replay=replay,
        recorded_drift_run_id=recorded_drift_run_id,
        recorded_drift_sha256=recorded_drift_sha256,
        baseline_declaration=registered_decl if registered_sha is not None else first_decl,
    )
    eff_withheld = frozenset(
        s.strip().lower() for s in withheld_shas if isinstance(s, str) and s.strip()
    )
    if portable_context is not None and portable_context.withheld_shas:
        eff_withheld = eff_withheld | frozenset(
            s.strip().lower()
            for s in portable_context.withheld_shas
            if isinstance(s, str) and s.strip()
        )
    declared_metrics = extract_declared_metrics(declaration)
    target_repo_roots, reference_repo_roots = _collect_repo_roots_for_isolation(declaration)
    parity_mode_str = (
        str((declaration.get("parity") or {}).get("mode", "confirmatory")).strip() or "confirmatory"
    )
    prefer_cas_metrics_main = bool(replay or portable_context is not None)
    if declared_metrics:
        active_metric_shas = {
            str(m["sha256"]).strip().lower()
            for m in declared_metrics.values()
            if is_sha256_hex(str(m.get("sha256", "")).strip().lower())
        }
        withheld_metric_overlap = sorted(active_metric_shas & eff_withheld)
        if withheld_metric_overlap:
            raise ParityVerifyError(
                f"METRIC_ARTIFACT_WITHHELD: cannot withhold active metric artifact sha256 {withheld_metric_overlap}"
            )
        if replay or portable_context is not None:
            for m_uid in sorted(declared_metrics):
                m_info = declared_metrics[m_uid]
                if m_info.get("source") == "entry_point":
                    u_obj = uses_by_id.get(m_uid)
                    if isinstance(u_obj, Mapping) and isinstance(u_obj.get("metric"), Mapping):
                        verify_entry_point_metric_installed(
                            u_obj["metric"], parity_mode=parity_mode_str
                        )
    stored_cells_by_id: dict[str, dict[str, Any]] = {}
    stored_ev_runs_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(stored_result, Mapping):
        for sc in stored_result.get("cells", ()) or ():
            if isinstance(sc, Mapping) and sc.get("cell_id"):
                stored_cells_by_id[str(sc["cell_id"])] = dict(sc)
        for sr in stored_result.get("evidence_runs", ()) or ():
            if isinstance(sr, Mapping) and sr.get("run_id"):
                stored_ev_runs_by_id[str(sr["run_id"])] = dict(sr)
    loaded_files_cache: dict[str, Mapping[str, Any] | None] = {}
    evidence_script_refs_by_cell: dict[str, tuple[list[Path], list[str]]] = {}
    cell_ev_levels: dict[str, tuple[str, ...]] = {}
    skipped_cids_local: set[str] = set()
    raised_calls: list[dict[str, str]] = []
    own_paths: list[tuple[str, OwnPath]] = []
    tier_notes: list[str] = []
    evaluated_cells: list[dict[str, Any]] = []
    for plan_cell in declaration.get("cell_plan", []):
        uid = str(plan_cell["use_id"])
        use_obj = uses_by_id[uid]
        cid = compute_cell_id(
            str(plan_cell["component_id"]),
            uid,
            plan_cell["knob_setting"],
            plan_cell["axis_value"],
            str(plan_cell["data_tier"]),
            str(plan_cell["pairing"]),
        )
        stored_c = stored_cells_by_id.get(cid)
        if eff_withheld and replay and stored_c is not None:
            ref_shas = _cell_referenced_shas(
                cell_id=cid,
                plan_cell=plan_cell,
                declaration=declaration,
                manifests_by_cell=manifests_by_cell,
                runs_by_id=runs_by_id,
                declared_cell_runs=declared_cell_runs,
                stored_cell=stored_c,
            )
            if ref_shas & eff_withheld:
                skipped_cids_local.add(cid)
                if skipped_cells_out is not None and cid not in skipped_cells_out:
                    skipped_cells_out.append(cid)
                evaluated_cells.append(stored_c)
                kept_own, kept_tier = stored_cell_notes(stored_result or {}, cid)
                own_paths.extend(kept_own)
                tier_notes.extend(kept_tier)
                continue
        eff_plan_cell = (
            {**plan_cell, "not_exposed": True}
            if cid in standalone_not_exposed and not bool(plan_cell.get("not_exposed", False))
            else plan_cell
        )
        evaluated_cells.append(
            _evaluate_cell(
                declaration=declaration,
                plan_cell=eff_plan_cell,
                use_obj=use_obj,
                store=store,
                manifests_by_cell=manifests_by_cell,
                runs_by_id=runs_by_id,
                validity_by_id=validity_by_id,
                run_supersession_edges=run_supersession_edges,
                declared_cell_runs=declared_cell_runs,
                expected_project_slug=expected_project_slug,
                sealed_dump_cache=sealed_dump_cache,
                sealed_dump_dtypes_cache=sealed_dump_dtypes_cache,
                hooks=all_hooks,
                context=grade_context,
                context_hooks=all_context_hooks,
                static_overlays=g20_cell_overlays,
                version_sha=decl_sha,
                run_orderings=ordering_by_run,
                missing_judgement_keys=missing_keys,
                env_cache=env_cache,
                floor_cache=floor_cache,
                registry_check=registry_check,
                g11_floor_cache=g11_floor_cache,
                raw_pairs_out=raw_pairs_by_cell_id,
                p_values_out=p_values_by_cell_id,
                effective_uses_out=effective_uses_by_cell_id,
                all_runs_by_id=all_runs_by_id,
                catalog_dir=catalog_dir,
                loaded_files_cache=loaded_files_cache,
                evidence_script_refs_out=evidence_script_refs_by_cell,
                cell_ev_levels_out=cell_ev_levels,
                run_hooks=False,
                decl_path=decl_path,
                prefer_cas_metrics=prefer_cas_metrics_main,
                record_id=record_id,
                target_repo_roots=target_repo_roots,
                reference_repo_roots=reference_repo_roots,
                parity_mode=parity_mode_str,
                raised_calls_out=raised_calls,
                own_paths_out=own_paths,
                tier_notes_out=tier_notes,
            )
        )
    evaluated_cells.sort(key=lambda c: str(c["cell_id"]))
    if named_inputs_out is not None:
        graded_shas = {s for c in evaluated_cells for s in c.get("cell_evidence_sha256s") or ()}
        named_inputs_out.update(
            named_inputs(
                m
                for found in manifests_by_cell.values()
                for m in found
                if m.get("manifest_sha256") in graded_shas
            )
        )

    # WP59 (§3.4): re-check pairwise disjointness across corpus cells of each use;
    # overlapping non-failing/non-contested cells become inconclusive ('input_mismatch').
    corpora_by_use: dict[str, list[tuple[str, list[str]]]] = {}
    corpus_error_cells: set[str] = set()
    for plan_cell in declaration.get("cell_plan", []):
        if plan_cell.get("pooling_rule") != "per_input":
            continue
        cid = compute_cell_id(
            str(plan_cell["component_id"]),
            str(plan_cell["use_id"]),
            plan_cell["knob_setting"],
            plan_cell["axis_value"],
            str(plan_cell["data_tier"]),
            str(plan_cell["pairing"]),
        )
        csha = str(plan_cell.get("corpus_sha256", "")).strip()
        try:
            digests = load_corpus_list(store, csha)
        except CorpusError:
            corpus_error_cells.add(cid)
            continue
        corpora_by_use.setdefault(str(plan_cell["use_id"]), []).append((cid, digests))
    overlapping_cells = set(corpus_error_cells)
    for _use_id, cid_a, cid_b, _shared in check_corpus_disjointness(corpora_by_use):
        overlapping_cells.add(cid_a)
        overlapping_cells.add(cid_b)
    if overlapping_cells:
        for cell_row in evaluated_cells:
            if str(cell_row["cell_id"]) in overlapping_cells:
                if cell_row.get("verdict") not in ("fail", "contested"):
                    cell_row["verdict"] = "inconclusive"
                    cell_row["achieved_kinds"] = []
                if "input_mismatch" not in cell_row["flags"]:
                    cell_row["flags"].append("input_mismatch")

    # A run set aside by a later run need not be run again. A tolerance basis or a control still
    # in use is not set aside this way.
    cleared_run_ids = frozenset(
        {str(r) for c in evaluated_cells for r in c.get("superseded_run_ids", [])}
        - {
            str(r)
            for c in evaluated_cells
            for r in c.get("evidence_run_ids", [])
            if str(r) not in {str(x) for x in c.get("superseded_run_ids", [])}
        }
        - set(nc_run_ids)
        - set(basis_run_ids(declaration))
    )
    # The catalog alone may know a basis run, and a replay loads what its grade checked.
    wanted_run_ids = basis_run_ids(declaration)
    if replay and isinstance(stored_result, Mapping):
        wanted_run_ids = sorted({*wanted_run_ids, *recorded_run_ids(stored_result)})
    wanted_runs = (
        _load_runs_by_id(catalog_dir, wanted_run_ids, portable_context=portable_context)
        if wanted_run_ids
        else {}
    )
    if mode_str == "confirmatory":
        current_controls = {str(r) for ids in nc_run_ids_by_use.values() for r in ids}
        cited = set(collect_discrepancy_run_ids(discrepancy_doc))
        # A replaced control holds no role in the current result.
        replaced = set(nc_run_ids) - current_controls - set(clock_runs_by_id) - cited
        order_problems(
            record_id=record_id,
            declaration=declaration,
            runs={**runs_by_id, **clock_runs_by_id},
            other_runs={
                k: v for k, v in {**all_runs_by_id, **wanted_runs}.items() if k not in replaced
            },
            cell_run_ids=clock_runs_by_id,
            ledger_entries=grade_context.ledger_entries,
            store_root=grade_context.store_root,
            controls=frozenset(current_controls),
            cleared=cleared_run_ids,
            basis_only=frozenset(basis_run_ids(declaration))
            - set(clock_runs_by_id)
            - set(nc_run_ids)
            - cited,
        )
        apply_order_problems(evaluated_cells, order_notes(cleared_run_ids, scope="current"))
    order_considered = list(
        order_pinned({**all_runs_by_id, **wanted_runs, **runs_by_id, **clock_runs_by_id}).values()
    )

    all_ev_paths = [p for paths, _ in evidence_script_refs_by_cell.values() for p in paths]
    all_ev_shas = [s for _, shas in evidence_script_refs_by_cell.values() for s in shas]
    all_loaded_files = [lf for lf in loaded_files_cache.values() if isinstance(lf, Mapping)]
    main_pre_holm = _snapshot_holm_cells(
        evaluated_cells,
        uses_by_id,
        effective_uses_by_cell_id,
    )
    stored_levels = {
        cid: (c.get("metric_values") or {}).get("alpha_adjusted")
        for cid, c in stored_cells_by_id.items()
    }
    apply_holm_multiplicity_to_cells(
        evaluated_cells,
        uses_by_id,
        raw_pairs_by_cell_id,
        p_values_by_cell_id=p_values_by_cell_id,
        effective_uses_by_cell_id=effective_uses_by_cell_id,
        evidence_script_paths=all_ev_paths,
        evidence_script_shas=all_ev_shas,
        record_root=(decl_path.parent if decl_path is not None else None),
        store=store,
        prefer_cas_metrics=prefer_cas_metrics_main,
        target_repo_roots=target_repo_roots,
        reference_repo_roots=reference_repo_roots,
        loaded_files=all_loaded_files,
        record_id=record_id,
        parity_mode=parity_mode_str,
        stored_levels=stored_levels,
        kept_cell_ids=skipped_cids_local,
    )
    nc_loaded_files_by_run: dict[str, Mapping[str, Any]] = {}
    for nc_rid in nc_run_ids:
        nc_lf = _load_loaded_files_for_run(store, nc_rid, loaded_files_cache)
        if nc_lf is not None:
            nc_loaded_files_by_run[nc_rid] = nc_lf
    terminal_run_ids: set[str] | None = (
        {
            rid
            for rid, r in {**runs_by_id, **nc_runs_by_id}.items()
            if _run_can_carry_control(r, expected_project_slug, validity_by_id.get(rid))
        }
        if (catalog_dir is not None or portable_context is not None)
        else None
    )

    all_superseded_runs = sorted(
        {str(rid) for c in evaluated_cells for rid in c.get("superseded_run_ids", [])}
    )
    superseded_set = set(all_superseded_runs)
    cell_superseded_by_cell: dict[str, set[str]] = {
        str(c["cell_id"]): {str(r) for r in c.get("superseded_run_ids", [])}
        for c in evaluated_cells
    }
    active_run_ids: set[str] = set()
    for c in evaluated_cells:
        c_sup = cell_superseded_by_cell[str(c["cell_id"])]
        for rid in c.get("evidence_run_ids", []):
            s_rid = str(rid)
            if s_rid in c_sup:
                continue
            val = validity_by_id.get(s_rid)
            if val is not None and val.is_hidden and val.state != "superseded":
                continue
            active_run_ids.add(s_rid)
    globally_superseded_set = superseded_set - active_run_ids

    planned_cell_ids = {
        compute_cell_id(
            str(pc["component_id"]),
            str(pc["use_id"]),
            pc["knob_setting"],
            pc["axis_value"],
            str(pc["data_tier"]),
            str(pc["pairing"]),
        )
        for pc in declaration.get("cell_plan", [])
    }
    graded_manifests = [
        m
        for m in manifests
        if str(m.get("cell_id", "")) in planned_cell_ids
        and str(m.get("run_id", ""))
        not in cell_superseded_by_cell.get(str(m.get("cell_id", "")), set())
        and not (
            (val := validity_by_id.get(str(m.get("run_id", "")))) is not None
            and val.is_hidden
            and val.state != "superseded"
        )
    ]
    verified_weights = _verify_implementation_weights(
        declaration=declaration,
        decl_path=decl_path,
        manifests=graded_manifests,
        portable_context=portable_context,
    )
    apply_record_c_np_propagation(
        evaluated_cells,
        manifests=graded_manifests,
        declaration=declaration,
    )

    evidence_runs_summary: list[dict[str, Any]] = []
    # A run that G03 or G05 dropped is not evidence for this version, so it is not counted as cited (k).
    not_evidence = {rid for rid, o in ordering_by_run.items() if o.flags or o.cited_sha != decl_sha}
    cited_by_counted = _runs_cited_by_counted_cells(evaluated_cells, declaration) - not_evidence
    # A run named for a cell that stored nothing from our side measured no commit of ours.
    runs_with_evidence = {str(m.get("run_id", "")) for m in manifests}
    for rid in referenced_run_ids:
        run = runs_by_id.get(rid)
        run_env_sha = getattr(run, "env_blob_sha256", None) if run is not None else None
        if (
            eff_withheld
            and replay
            and isinstance(run_env_sha, str)
            and run_env_sha.strip().lower() in eff_withheld
            and rid in stored_ev_runs_by_id
        ):
            evidence_runs_summary.append(stored_ev_runs_by_id[rid])
            continue
        val = validity_by_id.get(rid)
        if val is None:
            eff_state = (
                "superseded"
                if rid in globally_superseded_set
                else ("current" if run else "unknown")
            )
            eff_hidden = rid in globally_superseded_set
        elif val.state == "superseded":
            eff_state = "superseded" if rid in globally_superseded_set else "current"
            eff_hidden = rid in globally_superseded_set
        else:
            eff_state = val.state
            eff_hidden = bool(val.is_hidden)
        git_fields = _run_git_fields(run)
        env_fields = _run_env_fields(run, store)
        er_entry: dict[str, Any] = {
            "run_id": rid,
            "status": run.status if run else "unknown",
            "outcome": run.outcome if run else "",
            "validity_state": eff_state,
            "is_hidden": eff_hidden,
            "cited_by_counted_cell": rid in cited_by_counted,
            "git_hash": git_fields["git_hash"],
            "git_dirty": git_fields["git_dirty"],
            "git_provenance_source": git_fields["git_provenance_source"],
            "git_group_status": env_fields["git_group_status"],
            "env_blob_sha256": env_fields["env_blob_sha256"],
            # The run row's sha is the version the run cites (G03). Not the manifest's, and not
            # the graded sha when the row carries none.
            "declaration_blob_sha256": run.declaration_blob_sha256 if run is not None else None,
        }
        if rid in standalone_run_ids:
            er_entry["provenance"] = "standalone"
        if rid not in runs_with_evidence:
            er_entry["no_cell_evidence"] = True
        impl_checkout = _implementation_checkout(
            run,
            store,
            str((declaration.get("implementation") or {}).get("name") or ""),
            _load_loaded_files_for_run(store, rid, loaded_files_cache),
        )
        if impl_checkout is not None:
            er_entry["implementation_checkout"] = impl_checkout
        if env_fields.get("bathos_commit") is not None:
            er_entry["bathos_commit"] = env_fields["bathos_commit"]
        if env_fields.get("bathos_version") is not None:
            er_entry["bathos_version"] = env_fields["bathos_version"]
        evidence_runs_summary.append(er_entry)
    if declared_metrics:
        _check_metric_env_blobs_corroboration(
            store,
            declared_metrics,
            evidence_runs_summary,
            graded_manifests,
            replay=replay,
        )
    dirty_evidence_run_ids = sorted(
        {str(er["run_id"]) for er in evidence_runs_summary if evidence_run_counts_as_dirty(er)}
    )
    has_dirty_evidence_run = bool(dirty_evidence_run_ids)

    primary_ref = (
        resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    )
    chained_base_axes: dict[str, Any] | None = None
    if primary_ref.get("kind") == "chained_record":
        base_res_info = resolve_chained_base_result(primary_ref, store.root, env_cache)
        if base_res_info["status"] == "ok" and isinstance(base_res_info.get("result"), Mapping):
            chained_base_axes = extract_chained_base_axes(
                with_base_gaps(base_res_info["result"], store.root)
            )
        else:
            chained_base_axes = {"status": str(base_res_info["status"])}
            if base_res_info["status"] == "unresolved":
                for c in evaluated_cells:
                    if c.get("verdict") in ("pass", "not_run"):
                        c["verdict"] = "inconclusive"
                        if "base_record_unresolved" not in c["flags"]:
                            c["flags"].append("base_record_unresolved")

    g21_res = evaluate_g21_record(
        declaration=declaration,
        first_decl=first_decl,
        evaluated_cells=evaluated_cells,
        discrepancy_doc=discrepancy_doc,
        store=store,
        grade_context=grade_context,
        all_runs_by_id=all_runs_by_id,
        clock_runs_by_id=clock_runs_by_id,
        expected_project_slug=expected_project_slug,
        judgement_mark=judgement_mark,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
        baseline_manifests_by_cell=manifests_by_cell,
        effective_uses_by_cell_id=effective_uses_by_cell_id,
        tols_by_id=tols_by_id,
    )
    record_pin_sets = populate_record_pin_sets(
        evaluated_cells=evaluated_cells,
        declaration=declaration,
        manifests_by_cell=manifests_by_cell,
        runs_by_id=runs_by_id,
        store=store,
        standard_version=STANDARD_VERSION,
        grader_version=_package_version(),
        comparison_backend=comparison_backend,
        registry_snapshot=registry_check.snapshot if registry_check is not None else None,
        chained_base=chained_base_axes,
        cache=env_cache,
        evaluated_cell_ids=cell_ev_levels,
    )
    evaluate_g22_record(evaluated_cells=evaluated_cells, declaration=declaration, store=store)
    _apply_post_cell_hooks(
        evaluated_cells,
        declaration=declaration,
        hooks=all_hooks,
        context=grade_context,
        context_hooks=all_context_hooks,
        cell_ev_levels=cell_ev_levels,
    )
    payload_supplementary, payload_checks_admissibility = apply_default_supplementary_checks(
        evaluated_cells,
        declaration=declaration,
        decl_path=decl_path,
        grade_context=grade_context,
    )
    nc_problems: list[dict[str, str]] = []
    nc_untied: list[dict[str, str]] = []
    check_g23_use_discrimination(
        store,
        record_id=record_id,
        cells=evaluated_cells,
        uses_by_id=uses_by_id,
        tols_by_id=tols_by_id,
        terminal_run_ids=terminal_run_ids,
        effective_uses_by_cell_id=effective_uses_by_cell_id,
        nc_loaded_files_by_run_id=nc_loaded_files_by_run,
        judgement_mark=judgement_mark,
        enforce_judgement_mark=True,
        record_root=(decl_path.parent if decl_path is not None else None),
        prefer_cas_metrics=prefer_cas_metrics_main,
        target_repo_roots=target_repo_roots,
        reference_repo_roots=reference_repo_roots,
        evidence_script_paths=all_ev_paths,
        evidence_script_shas=all_ev_shas,
        parity_mode=parity_mode_str,
        pinned_nc_run_ids_by_use=pinned_nc_for_main,
        nc_run_ids_by_control=nc_by_control,
        sealed_references=load_sealed_reference(store, declaration),
        problems_out=nc_problems,
        port_arrays_by_cell=raw_pairs_by_cell_id,
        untied_out=nc_untied,
    )
    knob_cov = evaluate_knob_coverage(
        store,
        declaration,
        registry_check.snapshot,
        evaluated_cells=evaluated_cells,
        has_registered_declaration=registered_sha is not None,
        as_of=as_of,
        replay=replay,
        recorded_proving_run_id=recorded_proving_run_id,
        recorded_proving_sha256=recorded_proving_sha256,
    )

    registered_exp_cids = (
        frozenset(
            compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )
            for pc in registered_decl.get("cell_plan", ()) or ()
            if isinstance(pc, Mapping) and bool(pc.get("exploratory", False))
        )
        if registered_decl is not None
        else frozenset()
    )

    g26 = evaluate_g26_record(
        declaration=declaration,
        decl_sha=decl_sha,
        first_decl=first_decl,
        baseline_sha=baseline_sha,
        registered_sha=registered_sha,
        registered_decl=registered_decl,
        evaluated_cells=evaluated_cells,
        discrepancy_doc=discrepancy_doc,
        store=store,
        grade_context=grade_context,
        runs_by_id=runs_by_id,
        all_runs_by_id=all_runs_by_id,
        clock_runs_by_id=clock_runs_by_id,
        manifests_by_cell=manifests_by_cell,
        unfiltered_manifest_run_ids=unfiltered_manifest_run_ids,
        registered_exploratory_cell_ids=registered_exp_cids,
        expected_project_slug=expected_project_slug,
        catalog_dir=catalog_dir,
        judgement_mark=judgement_mark,
        results_start=results_start,
        first_has_prior_runs=first_has_prior_runs,
        evidence_run_ids=evidence_run_ids,
        decl_path=decl_path,
        impl_rev=impl_rev,
        force_amended=registry_check.registry_id_changed,
        portable_context=portable_context,
        stored_result=stored_result,
        replay=replay,
    )
    # Orders the checks above could not establish (debt 4439). Those of the controls are noted here,
    # where a replay adds the stored ones, so that both write the flags of a cell in one order.
    used = declared_control_stems(declaration, {str(c.get("use_id")) for c in evaluated_cells})
    unordered_controls = [row for row in unordered_controls if row[0] in used]
    for _stem, chosen, other, why in unordered_controls:
        note_control_order(chosen, other, why)
    if control_notes_out is not None and counted_instead:
        control_notes_out += _control_notes(
            store,
            record_id,
            counted_instead,
            unordered={stem: other for stem, _run, other, _why in unordered_controls},
        )
    add_stored_notes()
    if mode_str == "confirmatory":
        apply_order_problems(evaluated_cells, order_notes(cleared_run_ids, scope="current"))
    as_registered_scope()

    if g26.union_violation_reason is not None:
        raise ParityGradeError(g26.union_violation_reason)

    _apply_precision_qualification_and_reconcile_holm(
        evaluated_cells=evaluated_cells,
        declaration=declaration,
        store=store,
        manifests=manifests,
        parity_mode=parity_mode_str,
        skipped_cids=skipped_cids_local,
        pre_holm_snapshot=main_pre_holm,
        uses_by_id=uses_by_id,
        raw_pairs_by_cell_id=raw_pairs_by_cell_id,
        p_values_by_cell_id=p_values_by_cell_id,
        effective_uses_by_cell_id=effective_uses_by_cell_id,
        evidence_script_paths=all_ev_paths,
        evidence_script_shas=all_ev_shas,
        record_root=(decl_path.parent if decl_path is not None else None),
        prefer_cas_metrics=prefer_cas_metrics_main,
        target_repo_roots=target_repo_roots,
        reference_repo_roots=reference_repo_roots,
        loaded_files=all_loaded_files,
        record_id=record_id,
        stored_levels=stored_levels,
    )

    effective_baseline_sha = registered_sha if registered_sha is not None else baseline_sha
    effective_baseline_decl = registered_decl if registered_sha is not None else first_decl
    _apply_nothing_compared(evaluated_cells, declaration, raised_calls, skipped=skipped_cids_local)
    clauses, gates, cell_counts = compute_axes_and_clauses(
        declaration=declaration,
        cells=evaluated_cells,
        active_g_codes=ACTIVE_G_CODES,
        gate_stages=gate_stages,
        baseline_sha=effective_baseline_sha,
        graded_sha=decl_sha,
        has_registered_declaration=registered_sha is not None,
        knobs_uncovered=knob_cov.knobs_uncovered,
        knobs_non_excluded=knob_cov.knobs_non_excluded,
        knobs_covered=knob_cov.knobs_covered,
        knobs_excluded=knob_cov.knobs_excluded,
        knobs_extension=knob_cov.knobs_extension,
        refused_waivers=knob_cov.refused_waivers,
        force_amended=registry_check.registry_id_changed or g26.record_level_unaccounted,
        accounted_differences=g26.accounted_differences,
        unaccounted_cell_ids=g26.unaccounted_cell_ids,
        registered_exploratory_cell_ids=registered_exp_cids,
        chained_base=chained_base_axes,
    )
    # The headline counts what the clauses count: mark the cells they leave out.
    for cell in evaluated_cells:
        if not cell_is_counted(
            cell,
            badge_min_tier=str(
                declaration.get("parity", {}).get("badge_min_tier", "production_shape")
            ),
            registered_exploratory=registered_exp_cids,
            has_registered_declaration=registered_sha is not None,
        ):
            cell["counted"] = False
    if all_superseded_runs:
        cell_counts["superseded_runs"] = len(all_superseded_runs)
    unprobed_k = len(unprobed_assumption_ids(declaration))
    if unprobed_k:
        cell_counts["unprobed_assumptions"] = unprobed_k

    # Resolve historical pre-results discrepancy snapshot for dual_display_result (#4128)
    registered_disc_sha: str | None = None
    has_reg_disc_pin = False
    if replay:
        if has_recorded_registered_discrepancies_key:
            has_reg_disc_pin = True
            if recorded_registered_discrepancies_sha256 is not None:
                if not store.has(recorded_registered_discrepancies_sha256):
                    raise ParityVerifyError(
                        f"Missing registered discrepancies CAS blob {recorded_registered_discrepancies_sha256!r} "
                        f"in store {store.root}"
                    )
                registered_disc_sha = recorded_registered_discrepancies_sha256
        else:
            registered_disc_sha = disc_sha
            has_reg_disc_pin = False
    elif (
        isinstance(stored_result, Mapping)
        and isinstance(stored_result.get("grade_inputs"), Mapping)
        and "registered_discrepancies_sha256" in stored_result["grade_inputs"]
    ):
        has_reg_disc_pin = True
        prev_reg_disc = stored_result["grade_inputs"]["registered_discrepancies_sha256"]
        if (
            isinstance(prev_reg_disc, str)
            and prev_reg_disc.strip()
            and store.has(prev_reg_disc.strip().lower())
        ):
            registered_disc_sha = prev_reg_disc.strip().lower()
    else:
        has_reg_disc_pin = disc_sha is not None
        if results_start is None:
            registered_disc_sha = disc_sha
        else:
            snaps = load_discrepancy_snapshots(store, record_id)
            eligible_snaps = [
                s
                for s in snaps
                if isinstance(s.get("discrepancies_sha256"), str)
                and store.has(str(s["discrepancies_sha256"]))
                and isinstance(s.get("appended_at"), str)
                and _snapshot_precedes_results(s, grade_context, results_start)
                and (
                    grade_context.ledger_high_water_mark is None
                    or not s.get("max_entry_id")
                    or str(s["max_entry_id"]) <= grade_context.ledger_high_water_mark
                )
            ]
            if eligible_snaps:
                registered_disc_sha = str(eligible_snaps[-1]["discrepancies_sha256"])
            elif (
                disc_sha is not None
                and isinstance(discrepancy_doc, Mapping)
                and not first_has_prior_runs
            ):
                ledger_by_eid = {
                    e.entry_id: e
                    for e in grade_context.ledger_entries
                    if e.kind == "discrepancy" and e.record_id == record_id
                }
                entries_list = list(discrepancy_doc.get("discrepancy") or ())
                if entries_list and all(
                    isinstance(ent, Mapping)
                    and str(ent.get("created", "")).strip() in ledger_by_eid
                    and entry_registered_before(
                        ledger_by_eid[str(ent["created"]).strip()],
                        grade_context.results_runs,
                        {e.entry_id: e for e in grade_context.ledger_entries},
                        grade_context.store_root,
                    )
                    for ent in entries_list
                ):
                    registered_disc_sha = disc_sha

    dual_discrepancy_doc: dict[str, Any] | None = (
        parse_discrepancies_toml(store.get_bytes(registered_disc_sha))
        if registered_disc_sha is not None
        else (None if has_reg_disc_pin else discrepancy_doc)
    )

    # Dual display: whenever registration is AMENDED or graded differs from registered/first (§3.17.3, WP55)
    dual_display_result: dict[str, Any] | None = None
    as_registered_confirmatory = False
    first_reg_check: RegistryDriftCheckResult | None = None
    first_knob_cov_res: Any = None
    first_nc_run_ids_by_use: dict[str, list[str]] = {}
    preserved_first_grade_inputs: dict[str, Any] = {}
    any_clause_amended = any(
        cl["axes"]["registration"]["value"] == "amended"
        and not cl["axes"]["registration"].get("from_base")
        for cl in clauses
    )
    if (
        effective_baseline_sha
        and effective_baseline_decl is not None
        and (any_clause_amended or decl_sha != effective_baseline_sha)
    ):
        dual_basis = "registered" if registered_sha is not None else "first_declared"
        dual_decl = copy.deepcopy(dict(effective_baseline_decl))
        if g26.route_r_cleared_pins and isinstance(dual_decl.get("reference"), list):
            dual_decl["reference"] = [
                g26.route_r_cleared_pins.get(str(r.get("id", "")), r)
                if isinstance(r, Mapping)
                else r
                for r in dual_decl["reference"]
            ]
        first_has_withheld = False
        if eff_withheld and replay and isinstance(stored_result, Mapping):
            for plan_cell in dual_decl.get("cell_plan", []):
                cid_first = compute_cell_id(
                    str(plan_cell["component_id"]),
                    str(plan_cell["use_id"]),
                    plan_cell["knob_setting"],
                    plan_cell["axis_value"],
                    str(plan_cell["data_tier"]),
                    str(plan_cell["pairing"]),
                )
                ref_shas_first = _cell_referenced_shas(
                    cell_id=cid_first,
                    plan_cell=plan_cell,
                    declaration=dual_decl,
                    manifests_by_cell=manifests_by_cell,
                    runs_by_id=runs_by_id,
                    declared_cell_runs=declared_cell_runs,
                    stored_cell=stored_cells_by_id.get(cid_first),
                )
                if ref_shas_first & eff_withheld:
                    first_has_withheld = True
                    if skipped_cells_out is not None and cid_first not in skipped_cells_out:
                        skipped_cells_out.append(cid_first)
        stored_dual = (
            stored_result.get("dual_display_result") if isinstance(stored_result, Mapping) else None
        )
        if first_has_withheld and isinstance(stored_dual, Mapping):
            dual_display_result = dict(stored_dual)
            stored_gi = (
                stored_result.get("grade_inputs") if isinstance(stored_result, Mapping) else None
            )
            if isinstance(stored_gi, Mapping):
                for first_key in (
                    "first_drift_run_id",
                    "first_drift_result_sha256",
                    "first_proving_run_id",
                    "first_proving_result_sha256",
                    "first_nc_run_ids_by_use",
                ):
                    if first_key in stored_gi:
                        preserved_first_grade_inputs[first_key] = stored_gi[first_key]
            if recorded_first_drift_run_id is not None:
                preserved_first_grade_inputs.setdefault(
                    "first_drift_run_id", recorded_first_drift_run_id
                )
                preserved_first_grade_inputs.setdefault(
                    "first_drift_result_sha256", recorded_first_drift_sha256
                )
            if recorded_first_proving_run_id is not None:
                preserved_first_grade_inputs.setdefault(
                    "first_proving_run_id", recorded_first_proving_run_id
                )
                preserved_first_grade_inputs.setdefault(
                    "first_proving_result_sha256", recorded_first_proving_sha256
                )
            if recorded_first_nc_run_ids_by_use:
                preserved_first_grade_inputs.setdefault(
                    "first_nc_run_ids_by_use",
                    {str(k): list(v) for k, v in sorted(recorded_first_nc_run_ids_by_use.items())},
                )
        else:
            dual_mode = str((dual_decl.get("parity") or {}).get("mode", "")).strip()
            as_registered_confirmatory = dual_mode == "confirmatory"
            dual_orderings: dict[str, RunOrdering] = {}
            if dual_mode == "confirmatory":
                dual_orderings = (
                    ordering_by_run
                    if mode_str == "confirmatory"
                    else {
                        rid: _classify_run_with_standalone(
                            run,
                            entries_by_sha,
                            standalone_run_ids=standalone_run_ids,
                            standalone_anchor=standalone_by_run.get(rid, {}).get("bundle_anchor"),
                            standalone_canon_sha=standalone_by_run.get(rid, {}).get(
                                "canonical_declaration_sha256"
                            ),
                            graded_decl_canon_sha=graded_decl_canon_sha,
                            graded_decl_sha=decl_sha,
                            ledger={e.entry_id: e for e in grade_context.ledger_entries},
                            store_root=grade_context.store_root,
                        )
                        for rid, run in runs_by_id.items()
                    }
                )
            if g26.route_r_cleared_pins:
                dual_version_sha: str | None = decl_sha
            elif dual_basis == "registered":
                has_reg_runs = any(
                    getattr(r, "declaration_blob_sha256", None) == registered_sha
                    for r in clock_runs_by_id.values()
                    if r is not None
                )
                dual_version_sha = registered_sha if has_reg_runs else None
            else:
                dual_version_sha = effective_baseline_sha

            first_reg_check = evaluate_registry_drift(
                store,
                dual_decl,
                as_of=as_of,
                replay=replay,
                recorded_drift_run_id=recorded_first_drift_run_id,
                recorded_drift_sha256=recorded_first_drift_sha256,
                baseline_declaration=None,
            )
            first_missing_keys = missing_judgements(
                dual_decl, judgement_ids_upto(store.root, judgement_mark)
            )
            first_uses = {str(u["id"]): u for u in dual_decl.get("use", [])}
            first_tols = {
                str(t["id"]): t
                for t in dual_decl.get("tolerance", ())
                if isinstance(t, Mapping) and t.get("id") is not None
            }
            first_raw_pairs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            first_p_values: dict[str, float] = {}
            first_eff_uses: dict[str, Mapping[str, Any]] = {}
            first_ev_refs: dict[str, tuple[list[Path], list[str]]] = {}
            first_ev_levels: dict[str, tuple[str, ...]] = {}
            first_cells: list[dict[str, Any]] = []
            dual_target_roots, dual_ref_roots = _collect_repo_roots_for_isolation(dual_decl)
            dual_mode_eff = dual_mode or parity_mode_str
            for plan_cell in dual_decl.get("cell_plan", []):
                uid = str(plan_cell["use_id"])
                if uid not in first_uses:
                    continue
                first_cells.append(
                    _evaluate_cell(
                        declaration=dual_decl,
                        plan_cell=plan_cell,
                        use_obj=first_uses[uid],
                        store=store,
                        manifests_by_cell=manifests_by_cell,
                        runs_by_id=runs_by_id,
                        validity_by_id=validity_by_id,
                        run_supersession_edges=run_supersession_edges,
                        declared_cell_runs=declared_cell_runs,
                        expected_project_slug=expected_project_slug,
                        sealed_dump_cache=sealed_dump_cache,
                        sealed_dump_dtypes_cache=sealed_dump_dtypes_cache,
                        hooks=all_hooks,
                        context=grade_context,
                        context_hooks=all_context_hooks,
                        static_overlays=g20_cell_overlays,
                        version_sha=dual_version_sha,
                        run_orderings=dual_orderings,
                        missing_judgement_keys=first_missing_keys,
                        env_cache=env_cache,
                        floor_cache=floor_cache,
                        registry_check=first_reg_check,
                        g11_floor_cache=g11_floor_cache,
                        raw_pairs_out=first_raw_pairs,
                        p_values_out=first_p_values,
                        effective_uses_out=first_eff_uses,
                        all_runs_by_id=all_runs_by_id,
                        catalog_dir=catalog_dir,
                        loaded_files_cache=loaded_files_cache,
                        evidence_script_refs_out=first_ev_refs,
                        cell_ev_levels_out=first_ev_levels,
                        run_hooks=False,
                        decl_path=decl_path,
                        prefer_cas_metrics=True,
                        record_id=record_id,
                        target_repo_roots=dual_target_roots,
                        reference_repo_roots=dual_ref_roots,
                        parity_mode=dual_mode_eff,
                    )
                )
            first_cells.sort(key=lambda c: str(c["cell_id"]))
            first_ev_paths = [p for paths, _ in first_ev_refs.values() for p in paths]
            first_ev_shas = [s for _, shas in first_ev_refs.values() for s in shas]
            first_loaded_files = [
                lf for lf in loaded_files_cache.values() if isinstance(lf, Mapping)
            ]
            first_pre_holm = _snapshot_holm_cells(
                first_cells,
                first_uses,
                first_eff_uses,
            )
            apply_holm_multiplicity_to_cells(
                first_cells,
                first_uses,
                first_raw_pairs,
                p_values_by_cell_id=first_p_values,
                effective_uses_by_cell_id=first_eff_uses,
                evidence_script_paths=first_ev_paths,
                evidence_script_shas=first_ev_shas,
                record_root=(decl_path.parent if decl_path is not None else None),
                store=store,
                prefer_cas_metrics=True,
                target_repo_roots=dual_target_roots,
                reference_repo_roots=dual_ref_roots,
                loaded_files=first_loaded_files,
                record_id=record_id,
                parity_mode=dual_mode_eff,
            )
            first_nc_run_ids_by_use = _resolve_first_nc_run_ids_by_use(
                store,
                record_id=record_id,
                nc_run_ids_by_use=nc_run_ids_by_use,
                stored_result=stored_result,
                recorded_first=recorded_first_nc_run_ids_by_use,
                replay=replay,
                effective_baseline_sha=effective_baseline_sha,
                decl_sha=decl_sha,
                effective_baseline_decl=effective_baseline_decl,
                ledger_entries=grade_context.ledger_entries,
                catalog_dir=catalog_dir,
                standalone_runs=standalone_runs,
            )
            extra_first_nc = [
                rid
                for rids in first_nc_run_ids_by_use.values()
                for rid in rids
                if rid not in nc_runs_by_id
            ]
            if extra_first_nc:
                loaded_extra_nc = (
                    _load_runs_by_id(catalog_dir, extra_first_nc, portable_context=portable_context)
                    if portable_context is not None
                    else (
                        _load_runs_by_id(catalog_dir, extra_first_nc)
                        if catalog_dir is not None
                        else {}
                    )
                )
                for rid in extra_first_nc:
                    r_obj = loaded_extra_nc.get(rid) or standalone_runs.get(rid)
                    if r_obj is not None:
                        nc_runs_by_id[rid] = r_obj
                        if terminal_run_ids is not None and _run_can_carry_control(
                            r_obj, expected_project_slug, validity_by_id.get(rid)
                        ):
                            terminal_run_ids.add(rid)
                    nc_lf = _load_loaded_files_for_run(store, rid, loaded_files_cache)
                    if nc_lf is not None:
                        nc_loaded_files_by_run[rid] = nc_lf
            evaluate_g21_record(
                declaration=dual_decl,
                first_decl=first_decl,
                evaluated_cells=first_cells,
                discrepancy_doc=dual_discrepancy_doc,
                store=store,
                grade_context=grade_context,
                all_runs_by_id=all_runs_by_id,
                clock_runs_by_id=clock_runs_by_id,
                expected_project_slug=expected_project_slug,
                judgement_mark=judgement_mark,
                results_start=results_start,
                first_has_prior_runs=first_has_prior_runs,
            )
            _apply_post_cell_hooks(
                first_cells,
                declaration=dual_decl,
                hooks=all_hooks,
                context=grade_context,
                context_hooks=all_context_hooks,
                cell_ev_levels=first_ev_levels,
            )
            check_g23_use_discrimination(
                store,
                record_id=record_id,
                cells=first_cells,
                uses_by_id=first_uses,
                tols_by_id=first_tols,
                terminal_run_ids=terminal_run_ids,
                effective_uses_by_cell_id=first_eff_uses,
                nc_loaded_files_by_run_id=nc_loaded_files_by_run,
                judgement_mark=judgement_mark,
                enforce_judgement_mark=True,
                record_root=(decl_path.parent if decl_path is not None else None),
                prefer_cas_metrics=True,
                target_repo_roots=dual_target_roots,
                reference_repo_roots=dual_ref_roots,
                evidence_script_paths=first_ev_paths,
                evidence_script_shas=first_ev_shas,
                parity_mode=dual_mode_eff,
                pinned_nc_run_ids_by_use=first_nc_run_ids_by_use or None,
                nc_run_ids_by_control=controls_among(
                    str(effective_baseline_sha), first_nc_run_ids_by_use
                ),
                sealed_references=load_sealed_reference(store, dual_decl),
                port_arrays_by_cell=first_raw_pairs,
            )
            _apply_precision_qualification_and_reconcile_holm(
                evaluated_cells=first_cells,
                declaration=dual_decl,
                store=store,
                manifests=manifests,
                parity_mode=dual_mode_eff,
                skipped_cids=set(),
                pre_holm_snapshot=first_pre_holm,
                uses_by_id=first_uses,
                raw_pairs_by_cell_id=first_raw_pairs,
                p_values_by_cell_id=first_p_values,
                effective_uses_by_cell_id=first_eff_uses,
                evidence_script_paths=first_ev_paths,
                evidence_script_shas=first_ev_shas,
                record_root=(decl_path.parent if decl_path is not None else None),
                prefer_cas_metrics=True,
                target_repo_roots=dual_target_roots,
                reference_repo_roots=dual_ref_roots,
                loaded_files=first_loaded_files,
                record_id=record_id,
            )
            for c in first_cells:
                c.pop("_supplementary", None)
                c.pop("_checks_admissibility", None)
            first_knob_cov_res = evaluate_knob_coverage(
                store,
                dual_decl,
                first_reg_check.snapshot,
                evaluated_cells=first_cells,
                has_registered_declaration=(dual_basis == "registered"),
                as_of=as_of,
                replay=replay,
                recorded_proving_run_id=recorded_first_proving_run_id,
                recorded_proving_sha256=recorded_first_proving_sha256,
            )
            if mode_str == "confirmatory" or as_registered_confirmatory:
                # The as-registered result is held by every note, of either scope.
                apply_order_problems(first_cells, order_notes(cleared_run_ids))
            # The headline of this evaluation counts its own cells, under its own tiers.
            for c in first_cells:
                if not cell_is_counted(
                    c,
                    badge_min_tier=str(
                        dual_decl.get("parity", {}).get("badge_min_tier", "production_shape")
                    ),
                    registered_exploratory=None,
                    has_registered_declaration=(dual_basis == "registered"),
                ):
                    c["counted"] = False
            _apply_nothing_compared(first_cells, dual_decl)
            first_clauses, _first_gates, first_counts = compute_axes_and_clauses(
                declaration=dual_decl,
                cells=first_cells,
                active_g_codes=ACTIVE_G_CODES,
                gate_stages=gate_stages,
                baseline_sha=effective_baseline_sha,
                graded_sha=effective_baseline_sha,
                has_registered_declaration=(dual_basis == "registered"),
                knobs_uncovered=first_knob_cov_res.knobs_uncovered,
                knobs_non_excluded=first_knob_cov_res.knobs_non_excluded,
                knobs_covered=first_knob_cov_res.knobs_covered,
                knobs_excluded=first_knob_cov_res.knobs_excluded,
                knobs_extension=first_knob_cov_res.knobs_extension,
                refused_waivers=first_knob_cov_res.refused_waivers,
                accounted_differences=False,
                chained_base=chained_base_axes,
            )
            baseline_shas = {
                s
                for s in (dual_version_sha, effective_baseline_sha, registered_sha, baseline_sha)
                if s
            }
            excluded_amended_sha = decl_sha if decl_sha not in baseline_shas else ""
            am_sec_dual = declaration.get("amendment")
            am_jid_dual = (
                str(am_sec_dual.get("judgement_id", "")).strip()
                if isinstance(am_sec_dual, Mapping)
                else ""
            )
            am_date_dual = ""
            am_ts_dual = ""
            if decl_sha != effective_baseline_sha:
                for ent in reversed(grade_context.ledger_entries):
                    if (
                        ent.kind == KIND_DECLARATION
                        and ent.declaration_sha256 == decl_sha
                        and ent.appended_at
                    ):
                        am_ts_dual = str(ent.appended_at).strip()
                        am_date_dual = am_ts_dual[:10]
                        break
            manifest_decl_by_run: dict[str, str] = {}
            for m_list in manifests_by_cell.values():
                for m in m_list:
                    m_rid = str(m.get("run_id") or "").strip()
                    m_dsha = str(m.get("declaration_sha256") or "").strip()
                    if m_rid and m_dsha and m_rid not in manifest_decl_by_run:
                        manifest_decl_by_run[m_rid] = m_dsha
            first_sup_all = sorted(
                {str(rid) for c in first_cells for rid in c.get("superseded_run_ids", [])}
            )
            baseline_sup: list[str] = []
            for srid in first_sup_all:
                srun = runs_by_id.get(srid) or clock_runs_by_id.get(srid)
                run_dsha = (
                    str(getattr(srun, "declaration_blob_sha256", None) or "").strip()
                    if srun is not None
                    else ""
                ) or manifest_decl_by_run.get(srid, "")
                if run_dsha:
                    if run_dsha in baseline_shas and run_dsha != excluded_amended_sha:
                        baseline_sup.append(srid)
                elif dual_basis != "registered":
                    run_ts = getattr(srun, "timestamp", None) if srun is not None else None
                    run_ts_s = (
                        run_ts.isoformat() if hasattr(run_ts, "isoformat") else str(run_ts or "")
                    )
                    if not am_ts_dual or (run_ts_s and run_ts_s <= am_ts_dual):
                        baseline_sup.append(srid)
            if baseline_sup:
                first_counts["superseded_runs"] = len(baseline_sup)
            else:
                first_counts.pop("superseded_runs", None)
            dual_display_result = {
                "basis": dual_basis,
                "declaration_sha256": effective_baseline_sha,
                "clauses": first_clauses,
                "cell_counts": first_counts,
                "headline_counts": _with_weak_gates(headline_counts(first_cells), gate_stages),
            }
            if baseline_sup:
                dual_display_result["runs_superseded"] = True
            if am_date_dual:
                dual_display_result["amendment_date"] = am_date_dual
            if am_jid_dual:
                dual_display_result["amendment_judgement_id"] = am_jid_dual

    # Derived results_seen (§3.17.1): true iff prior_runs non-empty OR any evidence run exists
    prior_runs = list(declaration.get("parity", {}).get("prior_runs", []))
    results_seen = bool(prior_runs or referenced_run_ids)
    # The index or scan still runs: it refuses a corrupt prior declaration on disk (§3.17.1, loud). Its
    # value is used only when the grade recorded no mark. Otherwise the count is bounded at the mark, so a
    # later declaration on the same pair does not change a replay (§3.11).
    store_prior_count = _prior_records_count(
        store,
        declaration,
        record_id,
        up_to=ledger_mark if replay and ledger_mark is not None else None,
    )
    if ledger_mark is not None:
        prior_records_count = prior_records_from_ledger(grade_context, declaration)
    else:
        prior_records_count = store_prior_count

    store_meta = {"path": display_path(str(store.root)), "layer": store_res.source}
    norm_cell_runs = {
        str(cid): [str(r) for r in rids] for cid, rids in sorted(declared_cell_runs.items()) if rids
    }
    grade_inputs = {
        "same_agent_rule": active_same_agent_rule(),
        "own_path_rule": OWN_PATH_RULE,
        "as_of": as_of,
        "target_revisions": _target_revisions_from_decl(declaration, impl_rev),
        "drift_run_id": registry_check.drift_run_id,
        "drift_result_sha256": registry_check.drift_result_sha256,
        "proving_run_id": knob_cov.proving_run_id,
        "proving_result_sha256": knob_cov.proving_result_sha256,
        "ledger_high_water_mark": ledger_mark,
        "judgement_high_water_mark": judgement_mark,
        "gate_stages": {g["code"]: g["stage"] for g in gates},
        "comparison_backend": dict(comparison_backend),
        "cell_runs": norm_cell_runs,
        "parity_store": store_meta,
        "evidence_run_ids_filter": (
            sorted(str(r) for r in evidence_run_ids) if evidence_run_ids is not None else None
        ),
        "overlay_hooks": [_hook_identity(h) for h in [*all_hooks, *all_context_hooks]],
    }
    if ledger_mark is not None:
        # Written only when the ledger had entries, so a record with none keeps its bytes.
        grade_inputs["ledger_high_water_hash"] = ledger_mark_hash
        grade_inputs["registration_basis"] = REGISTRATION_BASIS
    if judgement_mark is not None:
        grade_inputs["judgement_high_water_hash"] = judgement_mark_hash
    if chained_base_axes is not None:
        grade_inputs["chained_base"] = chained_base_axes
    if replay and isinstance(stored_result, Mapping):
        ordered_as = (stored_result.get("grade_inputs") or {}).get("order_check")
    else:
        ordered_as = order_check(
            grade_context.store_root,
            order_considered,
            grade_context.ledger_entries,
            cleared=cleared_run_ids,
        )
    if ordered_as is not None:
        grade_inputs["order_check"] = ordered_as
    if first_reg_check is not None and first_reg_check.drift_run_id is not None:
        grade_inputs["first_drift_run_id"] = first_reg_check.drift_run_id
        grade_inputs["first_drift_result_sha256"] = first_reg_check.drift_result_sha256
    if first_knob_cov_res is not None and first_knob_cov_res.proving_run_id is not None:
        grade_inputs["first_proving_run_id"] = first_knob_cov_res.proving_run_id
        grade_inputs["first_proving_result_sha256"] = first_knob_cov_res.proving_result_sha256
    if nc_run_ids_by_use:
        grade_inputs["nc_run_ids_by_use"] = {
            str(k): list(v) for k, v in sorted(nc_run_ids_by_use.items())
        }
    if replay:
        if "nc_run_ids_by_control" in ((stored_result or {}).get("grade_inputs") or {}):
            grade_inputs["nc_run_ids_by_control"] = dict(sorted(nc_by_control.items()))
    elif any(len(rids) > 1 for rids in nc_run_ids_by_use.values()):
        # The named controls of one use come from different runs: say which is whose.
        grade_inputs["nc_run_ids_by_control"] = {
            stem: nc_by_control.get(stem) or active
            for stem, (active, _held) in sorted(stored_controls(store.root, record_id).items())
        }
    unordered = (
        ((stored_result or {}).get("grade_inputs") or {}).get(UNORDERED_FIELD)
        if replay
        else {
            stem: sorted({other for s, _run, other, _why in unordered_controls if s == stem})
            for stem in sorted({row[0] for row in unordered_controls})
        }
    )
    if unordered:
        grade_inputs[UNORDERED_FIELD] = unordered
    if first_nc_run_ids_by_use:
        grade_inputs["first_nc_run_ids_by_use"] = {
            str(k): list(v) for k, v in sorted(first_nc_run_ids_by_use.items())
        }
    for first_key, first_val in preserved_first_grade_inputs.items():
        grade_inputs.setdefault(first_key, first_val)
    if pins := evidence_file_pins(store.root, record_id, grade_inputs, referenced_run_ids):
        grade_inputs[PINS_FIELD] = pins
    if disc_sha is not None:
        grade_inputs["discrepancies_sha256"] = disc_sha
    if has_reg_disc_pin or disc_sha is not None or registered_disc_sha is not None:
        grade_inputs["registered_discrepancies_sha256"] = registered_disc_sha
    if declared_metrics:
        grade_inputs["declared_metrics_sha256"] = hashlib.sha256(
            canonical_json(declared_metrics).encode("utf-8")
        ).hexdigest()
    if g26.route_p_observation_states:
        grade_inputs["route_p_observation_states"] = dict(
            sorted(g26.route_p_observation_states.items())
        )
    if g26.route_p_ref_reexec_states:
        grade_inputs["route_p_ref_reexec_states"] = dict(
            sorted(g26.route_p_ref_reexec_states.items())
        )
    grade_inputs["implementation_revision"] = implementation_revision_record(
        evidence_runs_summary,
        impl_rev,
        str(declaration.get("parity", {}).get("instrumentation") or "instrumented"),
    )
    # Sub-rules of codes that are still pending (not in the active set) that this grader applied.
    grade_inputs["partially_applied"] = {
        code: list(rules) for code, rules in PARTIALLY_APPLIED.items()
    }

    components_list, consistency_flags, first_divergence = evaluate_g17_components(
        declaration=declaration,
        evaluated_cells=evaluated_cells,
        manifests=graded_manifests,
    )
    g18_precedents = evaluate_g18_precedents(store=store, declaration=declaration)

    if reexec_meta_out is not None:
        active_manifests_by_cell: dict[str, list[dict[str, Any]]] = {}
        for cid_key, m_list in manifests_by_cell.items():
            c_sup = cell_superseded_by_cell.get(str(cid_key), set())
            active_list = [
                m
                for m in m_list
                if str(m.get("run_id", "")) not in c_sup
                and not (
                    (val := validity_by_id.get(str(m.get("run_id", "")))) is not None
                    and val.is_hidden
                    and val.state != "superseded"
                )
            ]
            if active_list:
                active_manifests_by_cell[str(cid_key)] = active_list
        reexec_meta_out.update(
            {
                "manifests_by_cell": active_manifests_by_cell,
                "runs_by_id": runs_by_id,
                "registered_sha": registered_sha,
                "knob_cov": knob_cov,
                "force_amended": bool(
                    registry_check.registry_id_changed or g26.record_level_unaccounted
                ),
                "accounted_differences": g26.accounted_differences,
                "unaccounted_cell_ids": g26.unaccounted_cell_ids,
                "registered_exploratory_cell_ids": registered_exp_cids,
                "chained_base": chained_base_axes,
            }
        )

    payload: dict[str, Any] = {
        "schema_version": "parity_result.v1",
        "standard_version": STANDARD_VERSION,
        "probe_contract_version": get_probe_contract_version(),
        "record_id": record_id,
        "record_sha256": decl_sha,
        "ledger_entry_id": None,
        "grader_version": _package_version(),
        **_grader_build_fields(replay, stored_result),
        "results_seen": results_seen,
        "parity_store": store_meta,
        "grade_inputs": grade_inputs,
        "evidence_runs": evidence_runs_summary,
        "has_dirty_evidence_run": has_dirty_evidence_run,
        "dirty_evidence_run_ids": dirty_evidence_run_ids,
        **({"implementation_weights": verified_weights} if verified_weights is not None else {}),
        "cells": evaluated_cells,
        "headline_counts": _with_weak_gates(headline_counts(evaluated_cells), gate_stages),
        "components": components_list,
        "consistency_flags": consistency_flags,
        "first_divergence": first_divergence,
        "precedents": g18_precedents,
        "supplementary": payload_supplementary,
        "checks_admissibility": payload_checks_admissibility,
        "cell_counts": {**cell_counts, "dirty_runs": len(dirty_evidence_run_ids)},
        "clauses": clauses,
        "gates": gates,
        "amendments": [e.to_dict() for e in g26.entries],
        "dual_display_result": dual_display_result,
        "prior_records_on_pair": prior_records_count,
        "bundle_sha256": None,
    }
    if mode_str == "confirmatory" or as_registered_confirmatory:
        scope = "" if mode_str == "confirmatory" else "as_registered"
        if order_unknown := order_notes(cleared_run_ids, scope=scope):
            payload["order_unknown"] = order_unknown
    if raised_calls:
        payload["raised_calls"] = raised_calls
    if nc_problems:
        payload["negative_control_problems"] = nc_problems
    if nc_untied:
        # Sorted: with withheld evidence the cells are replayed in another order.
        payload["negative_controls_untied"] = sorted(nc_untied, key=lambda p: sorted(p.items()))
    if all_superseded_runs:
        payload["superseded_run_ids"] = all_superseded_runs
    if record_pin_sets:
        payload["pin_sets"] = record_pin_sets
    if declared_metrics:
        payload["declared_metrics"] = declared_metrics
    if isinstance(g21_res.get("adjudications"), Mapping) and g21_res["adjudications"]:
        payload["discrepancy_adjudications"] = dict(g21_res["adjudications"])
    if isinstance(g21_res.get("attribution"), Mapping) and g21_res["attribution"].get("present"):
        payload["attribution"] = dict(g21_res["attribution"])
    used_receipts = list(
        {
            id(standalone_by_run[rid]): standalone_by_run[rid]
            for rid in referenced_run_ids
            if rid in standalone_by_run
        }.values()
    )
    if used_receipts:
        payload["provenance"] = "standalone"
        payload["self_attested_ordering"] = any(
            bool(r.get("self_attested_ordering", False)) for r in used_receipts
        )
        block = establish_block(used_receipts)
        if block is not None:
            payload["what_this_run_can_and_cannot_establish"] = block
    scope_lines = [
        *own_path_lines(own_paths),
        *dict.fromkeys(tier_notes),
        *output_form_lines(evaluated_cells),
        *_uncounted_cell_lines(evaluated_cells, declaration),
        *(
            f"that cell `{str(c['cell_id'])[:12]}` passes: it {why}."
            for c, why in held_back_by_holm(evaluated_cells)
        ),
        *(
            dump_commit_lines(store, resolve_authoritative_reference(declaration))
            if declaration.get("reference")
            else ()
        ),
        *_distributional_scope_lines(
            evaluated_cells, uses_by_id, effective_uses_by_cell_id, declaration
        ),
    ]
    if scope_lines:
        block = dict(payload.get("what_this_run_can_and_cannot_establish") or {})
        block["cannot_establish"] = [*(block.get("cannot_establish") or ()), *scope_lines]
        payload["what_this_run_can_and_cannot_establish"] = block
    return payload


def _effective_use_of_row(
    row: Mapping[str, Any],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]],
    declaration: Mapping[str, Any],
) -> Mapping[str, Any]:
    """The use a cell was graded under; a replayed, withheld cell is looked up from its row."""
    found = effective_uses_by_cell_id.get(str(row.get("cell_id", "")))
    if found:
        return found
    use = uses_by_id.get(str(row.get("use_id", ""))) or {}
    if not row.get("fallback_from"):
        return use
    holders = [
        cell.get("incompatibility")
        for cell in declaration.get("cell_plan") or ()
        if cell.get("use_id") == row.get("use_id")
    ]
    for holder in [*holders, use.get("precision_amplification"), use.get("incompatibility")]:
        if isinstance(holder, Mapping) and isinstance(holder.get("fallback_use"), Mapping):
            return holder["fallback_use"]
    return use


def _uncounted_cell_lines(
    cells: Sequence[Mapping[str, Any]], declaration: Mapping[str, Any]
) -> list[str]:
    """That planned cells which the headline leaves out did not pass, one line per data tier."""
    said = {
        "fail": "failed",
        "inconclusive": "came out inconclusive",
        "contested": "contested",
        "not_run": "not run",
    }
    found: dict[tuple[str, str], list[str]] = {}
    for cell in cells:
        verdict = str(cell.get("verdict"))
        if cell.get("counted") is False and verdict in said:
            found.setdefault((str(cell.get("data_tier")), verdict), []).append(
                str(cell.get("cell_id"))[:12]
            )
    least = str((declaration.get("parity") or {}).get("badge_min_tier", "production_shape"))
    lines = []
    for (tier, verdict), ids in sorted(found.items()):
        named = ", ".join(f"`{i}`" for i in ids[:3]) + (
            f" and {len(ids) - 3} more" if ids[3:] else ""
        )
        why = (
            f"the data tier `{tier}` is below `badge_min_tier` (`{least}`)"
            if DATA_TIER_RANK.get(tier, 0) < DATA_TIER_RANK.get(least, 2)
            else "registered as exploratory"
        )
        lines.append(
            f"that every planned cell passes: {len(ids)} {said[verdict]} ({named}) and "
            f"{'is' if len(ids) == 1 else 'are'} not counted in the result: {why}."
        )
    return lines


def _distributional_scope_lines(
    cells: Sequence[Mapping[str, Any]],
    uses_by_id: Mapping[str, Mapping[str, Any]],
    effective_uses_by_cell_id: Mapping[str, Mapping[str, Any]],
    declaration: Mapping[str, Any],
) -> list[str]:
    """One "cannot establish" line for each distributional use."""
    by_use: dict[str, tuple[Mapping[str, Any], list[Mapping[str, Any]]]] = {}
    for row in cells:
        if row.get("declared_kind") != "distributional":
            continue
        use = _effective_use_of_row(row, uses_by_id, effective_uses_by_cell_id, declaration)
        uid = str(use.get("id") or row.get("use_id"))
        by_use.setdefault(uid, (use, []))[1].append(row.get("metric_values") or {})

    lines: list[str] = []
    for uid, (use, values) in sorted(by_use.items()):
        unit = str(use.get("independent_unit") or "").strip()
        if _is_custom_metric_use(use):
            metric_id = _metric_id_and_impl(use)[0]
            ran = any("value" in mv or "ci_low" in mv for mv in values)
            start = (
                "this result comes from" if ran else "no value was computed for this use, which names"
            )
            check = (
                f'Bathos did not check that the metric counts "{unit}" as the independent unit.'
                if unit
                else "No independent unit was declared."
            )
            lines.append(
                f"`{uid}`: {start} the project's own metric, `{metric_id}`. {check} "
                "Bathos holds no statement of what this metric cannot detect."
            )
            continue
        declared = (
            f'The declared unit, "{unit}", was not used.'
            if unit
            else "No independent unit was declared."
        )
        # An undefined procedure (one value a side, say) records n but compares nothing.
        counts = sorted(
            {
                (mv["n_ours"], mv["n_ref"])
                for mv in values
                if "n_ours" in mv
                and "n_ref" in mv
                and (mv.get("value") is not None or mv.get("ci_low") is not None)
            }
        )
        if not counts:
            subject = "the built-in metric compares"
            taken = f"No values were compared. {declared}"
        else:
            subject = "this result compares"
            if len(counts) == 1:
                seen = f"It treated all {counts[0][0]} and {counts[0][1]} stored values as independent."
            else:
                listed = ", ".join(f"{ours} and {ref}" for ours, ref in counts)
                seen = (
                    "It treated all stored values in each cell as independent "
                    f"(n_ours and n_ref by cell: {listed})."
                )
            taken = (
                f"{seen} {declared} If one unit supplied several values, the interval is probably "
                "too narrow, and a pass or a fail may be wrong."
            )
        lines.append(
            f"`{uid}`: {subject} averages only. It does not show that the port and the "
            f"reference have the same spread, shape or extremes. {taken}"
        )
    return lines


def serialize_result(result: Mapping[str, Any]) -> bytes:
    """Deterministically serialize a result dictionary to UTF-8 JSON bytes."""
    text = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    return text.encode("utf-8")


def _runs_cited_by_counted_cells(
    cells: Sequence[Mapping[str, Any]], declaration: Mapping[str, Any]
) -> set[str]:
    """Return the run ids cited by a counted cell of the graded declaration (spec §2436, §3.11.2).

    A cell is counted when its tier is at or above ``badge_min_tier``. This mirrors the counted rule of
    ``axes.compute_axes_and_clauses``; Ring 0 has no ledger anchoring, so a registered-exploratory flag
    does not exclude a cell here.
    """
    badge_min_tier = str(declaration.get("parity", {}).get("badge_min_tier", "production_shape"))
    min_rank = DATA_TIER_RANK.get(badge_min_tier, 2)
    cited: set[str] = set()
    for cell in cells:
        if DATA_TIER_RANK.get(str(cell.get("data_tier", "toy")), 0) < min_rank:
            continue
        superseded = {str(rid) for rid in cell.get("superseded_run_ids", []) or []}
        for rid in cell.get("evidence_run_ids", []) or []:
            s_rid = str(rid)
            if s_rid not in superseded:
                cited.add(s_rid)
    return cited


def _run_git_fields(run: Any) -> dict[str, Any]:
    """Read the git fields an ``evidence_runs[]`` entry records, from a ``Run`` or a mapping."""

    def _get(name: str, default: Any) -> Any:
        if run is None:
            return default
        if isinstance(run, Mapping):
            return run.get(name, default)
        return getattr(run, name, default)

    return {
        "git_hash": _get("git_hash", None),
        "git_dirty": bool(_get("git_dirty", False)),
        "git_provenance_source": _get("git_provenance_source", None),
    }


def _extract_bathos_provenance(
    run: Any, blob: Mapping[str, Any] | None
) -> tuple[str | None, str | None]:
    """Extract ``(bathos_commit, bathos_version)`` from recorded run metadata or env blob."""
    commit: str | None = None
    version: str | None = None

    raw_meta = run.get("metadata") if isinstance(run, Mapping) else getattr(run, "metadata", None)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed_meta = json.loads(raw_meta)
        except (ValueError, TypeError):
            parsed_meta = None
        if isinstance(parsed_meta, Mapping) and isinstance(parsed_meta.get("bathos"), Mapping):
            meta_bathos = parsed_meta["bathos"]
            raw_c = meta_bathos.get("commit")
            raw_v = meta_bathos.get("version")
            if isinstance(raw_c, str) and raw_c.strip():
                commit = raw_c.strip()
            if isinstance(raw_v, str) and raw_v.strip():
                version = raw_v.strip()

    if isinstance(blob, Mapping) and isinstance(blob.get("bathos"), Mapping):
        launcher = blob["bathos"].get("launcher")
        if isinstance(launcher, Mapping):
            if commit is None:
                raw_c = launcher.get("commit")
                if isinstance(raw_c, str) and raw_c.strip():
                    commit = raw_c.strip()
            if version is None:
                raw_v = launcher.get("version")
                if isinstance(raw_v, str) and raw_v.strip():
                    version = raw_v.strip()

    return commit, version


def _import_check(found: Any, loaded: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """How the import of one editable package was confirmed, or why it was not.

    Returns ``(check, reason)``. ``check`` is ``"loaded_files"`` when every module of the package
    that the run loaded is a tracked file of the checkout with the same bytes, ``"static"`` when the
    run has no usable loaded-files list and only what ``import`` would find was checked, and None
    when the commit is not confirmed.
    """
    if not isinstance(found, Mapping) or found.get("ok") is not True:
        why = found.get("reason") if isinstance(found, Mapping) else None
        return None, str(why or "the run did not record which files it would import")
    # Before the loaded-files comparison, which cannot see a library opened with ``ctypes``.
    native = found.get("native") or ()
    if native:
        return None, f"the package folder holds a compiled library git does not track: {native[0]}"
    tops = set(found.get("tops") or ())
    tracked = found.get("modules") or {}
    rows: list[Mapping[str, Any]] = []
    if isinstance(loaded, Mapping) and loaded.get("coverage") != "none":
        rows = [
            m
            for m in loaded.get("modules") or ()
            if isinstance(m, Mapping) and str(m.get("module", "")).split(".")[0] in tops
        ]
        if not rows:
            return None, "the loaded-files record lists no module of the package"
    complete = bool(rows)
    for row in rows:
        module, digest = str(row.get("module", "")), str(row.get("sha256", ""))
        if not is_sha256_hex(digest):
            complete = False
        elif tracked.get(module) != digest:
            return None, f"the run loaded module {module} from a file that is not in this commit"
    if complete:
        return "loaded_files", None
    untracked = found.get("untracked") or ()
    if untracked:
        return None, f"the package folder holds files git does not track, such as {untracked[0]}"
    return "static", None


def _commit_remedy(reason: str) -> str:
    """What to do about an unconfirmed commit, by the kind of reason ``_import_check`` gave."""
    if "git does not track" in reason or "not in this commit" in reason:
        return (
            "Commit that file, rerun and regrade. If it is only a generated file such as "
            "_version.py, you can instead keep the result with this caveat."
        )
    if "not imported from" in reason or "lists no module" in reason:
        return "Make the run import the package from its checkout, then rerun and regrade."
    return "Rerun with the current bathos and regrade."


def implementation_commit_notes(result: Mapping[str, Any]) -> list[str]:
    """Why a counted run's implementation commit was not confirmed, and what to do about it."""
    notes = []
    for entry in result.get("evidence_runs") or ():
        own = entry.get("implementation_checkout") if isinstance(entry, Mapping) else None
        if not isinstance(own, Mapping) or own.get("imported") or not own.get("reason"):
            continue
        if not entry.get("cited_by_counted_cell"):
            continue
        notes.append(
            f"implementation commit not confirmed for run {str(entry.get('run_id', ''))[:8]}: "
            f"{own['reason']}. {_commit_remedy(str(own['reason']))}"
        )
    return notes


def _implementation_checkout(
    run: Any, store: ParityStore, impl_name: str, loaded: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The implementation's own editable checkout, when the run's env blob holds one.

    ``bth run`` records the run script's checkout as ``git_hash``. The env blob lists the editable
    packages in other repositories than the working folder's (``editable_siblings``) and in that
    repository (``editable_in_checkout``). ``imported`` is true only when the files the run would
    import, or did import, are tracked files of the one checkout named.
    """
    raw = getattr(run, "env_blob_inline", None)
    sha = str(getattr(run, "env_blob_sha256", None) or "")
    try:
        if not raw and is_sha256_hex(sha) and store.has(sha):
            raw = store.get_bytes(sha).decode("utf-8")
        blob = json.loads(raw) if raw else None
    except (OSError, ValueError, TypeError):
        return None

    def _name(value: Any) -> str:
        return re.sub(r"[-_.]+", "-", str(value)).lower()

    matches: list[Mapping[str, Any]] = []
    for group_name, key in (
        ("editable_siblings", "siblings"),
        ("editable_in_checkout", "packages"),
    ):
        group = blob.get(group_name) if isinstance(blob, Mapping) else None
        if isinstance(group, Mapping):
            matches += [
                entry
                for entry in group.get(key) or ()
                if isinstance(entry, Mapping) and _name(entry.get("package")) == _name(impl_name)
            ]
    if not matches:
        return None
    first = matches[0]
    commit = first.get("commit")
    dirty = True if any(s.get("dirty") is True for s in matches) else first.get("dirty")
    checkouts = blob.get("checkouts") if isinstance(blob, Mapping) else None
    script = checkouts.get("script") if isinstance(checkouts, Mapping) else None
    if (
        isinstance(script, Mapping)
        and script.get("git_root") == first.get("git_root")
        and commit == getattr(run, "git_hash", None)
        and isinstance(getattr(run, "git_dirty", None), bool)
    ):
        # The run's own flag for this same checkout leaves out what bathos writes into it.
        dirty = run.git_dirty
    checks = [_import_check(s.get("checkout_import"), loaded) for s in matches]
    reasons = [reason for check, reason in checks if check is None]
    if len({(str(s.get("git_root")), str(s.get("commit"))) for s in matches}) != 1:
        reasons.append("the package is installed from more than one checkout")
    out: dict[str, Any] = {"commit": commit, "dirty": dirty, "imported": not reasons}
    if reasons:
        out["reason"] = reasons[0]
    else:
        static = any(check == "static" for check, _ in checks)
        out["import_check"] = "static" if static else "loaded_files"
    return out


def _run_env_fields(run: Any, store: ParityStore) -> dict[str, Any]:
    """Read ``env_blob_sha256``, ``git.status``, and bathos identity from ``Run`` (WP12a, #6928)."""
    if run is None:
        return {
            "env_blob_sha256": None,
            "git_group_status": None,
            "bathos_commit": None,
            "bathos_version": None,
        }
    if isinstance(run, Mapping):
        sha = run.get("env_blob_sha256")
        inline = run.get("env_blob_inline")
    else:
        sha = getattr(run, "env_blob_sha256", None)
        inline = getattr(run, "env_blob_inline", None)
    norm_sha = sha if isinstance(sha, str) and sha else None

    blob: Mapping[str, Any] | None = None
    if isinstance(inline, str) and inline.strip():
        try:
            parsed = json.loads(inline)
            if isinstance(parsed, Mapping):
                blob = parsed
            else:
                b_commit, b_version = _extract_bathos_provenance(run, None)
                return {
                    "env_blob_sha256": norm_sha,
                    "git_group_status": "failed:corrupt_env_blob",
                    "bathos_commit": b_commit,
                    "bathos_version": b_version,
                }
        except (ValueError, TypeError):
            b_commit, b_version = _extract_bathos_provenance(run, None)
            return {
                "env_blob_sha256": norm_sha,
                "git_group_status": "failed:corrupt_env_blob",
                "bathos_commit": b_commit,
                "bathos_version": b_version,
            }
    elif norm_sha is not None and is_sha256_hex(norm_sha):
        try:
            raw = store.get_bytes(norm_sha)
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, Mapping):
                blob = parsed
            else:
                b_commit, b_version = _extract_bathos_provenance(run, None)
                return {
                    "env_blob_sha256": norm_sha,
                    "git_group_status": "failed:corrupt_env_blob",
                    "bathos_commit": b_commit,
                    "bathos_version": b_version,
                }
        except FileNotFoundError:
            blob = None
        except (ValueError, OSError, UnicodeDecodeError):
            b_commit, b_version = _extract_bathos_provenance(run, None)
            return {
                "env_blob_sha256": norm_sha,
                "git_group_status": "failed:corrupt_env_blob",
                "bathos_commit": b_commit,
                "bathos_version": b_version,
            }

    b_commit, b_version = _extract_bathos_provenance(run, blob)
    if blob is None:
        return {
            "env_blob_sha256": norm_sha,
            "git_group_status": None,
            "bathos_commit": b_commit,
            "bathos_version": b_version,
        }
    git_grp = blob.get("git")
    if isinstance(git_grp, Mapping):
        status = git_grp.get("status")
        return {
            "env_blob_sha256": norm_sha,
            "git_group_status": str(status) if isinstance(status, str) else None,
            "bathos_commit": b_commit,
            "bathos_version": b_version,
        }
    cap_err = blob.get("capture_error")
    if isinstance(cap_err, str) and cap_err.startswith("failed:"):
        return {
            "env_blob_sha256": norm_sha,
            "git_group_status": cap_err,
            "bathos_commit": b_commit,
            "bathos_version": b_version,
        }
    return {
        "env_blob_sha256": norm_sha,
        "git_group_status": None,
        "bathos_commit": b_commit,
        "bathos_version": b_version,
    }


def _strip_environment(result: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``result`` with the environment fields removed.

    The environment fields are the shared constants in ``schema`` (spec §3.11, revision 11), the same set
    ``report.verify_parity_report`` pins. Any other key, in either parity_store copy, is content.
    """
    obj: dict[str, Any] = json.loads(json.dumps(result))
    gi = obj.get("grade_inputs")
    if isinstance(gi, dict):
        backend = gi.get("comparison_backend")
        if isinstance(backend, dict):
            for key in ENVIRONMENT_BACKEND_KEYS:
                backend.pop(key, None)
        store = gi.get("parity_store")
        if isinstance(store, dict):
            gi["parity_store"] = split_store_environment(store)[1]
    top_store = obj.get("parity_store")
    if isinstance(top_store, dict):
        obj["parity_store"] = split_store_environment(top_store)[1]
    return obj


def _environment_differences(
    replayed: Mapping[str, Any], recorded: Mapping[str, Any]
) -> list[tuple[str, Any, Any]]:
    """List ``(field, replay value, recorded value)`` for each environment field that differs."""
    diffs: list[tuple[str, Any, Any]] = []

    def _nested(obj: Mapping[str, Any], *keys: str) -> Any:
        cur: Any = obj
        for key in keys:
            if not isinstance(cur, Mapping):
                return None
            cur = cur.get(key)
        return cur

    pairs = [
        ("numpy", ("grade_inputs", "comparison_backend", "numpy_version")),
        ("scipy", ("grade_inputs", "comparison_backend", "scipy_version")),
        ("parity_store.path", ("grade_inputs", "parity_store", "path")),
        ("parity_store.layer", ("grade_inputs", "parity_store", "layer")),
    ]
    for field, keys in pairs:
        replay_val = _nested(replayed, *keys)
        recorded_val = _nested(recorded, *keys)
        if replay_val != recorded_val:
            diffs.append((field, replay_val, recorded_val))
    return diffs


def _environment_keys_missing(replayed: Mapping[str, Any], recorded: Mapping[str, Any]) -> list[str]:
    """The environment keys that a replay writes and *recorded* does not have, whatever the value."""
    missing: list[str] = []
    for table in ("comparison_backend", "parity_store"):
        now = (replayed.get("grade_inputs") or {}).get(table) or {}
        then = (recorded.get("grade_inputs") or {}).get(table) or {}
        missing += [
            f"grade_inputs.{table}.{key}"
            for key in (*ENVIRONMENT_BACKEND_KEYS, "path", "layer")
            if key in now and key not in then
        ]
    return missing


def _strip_environment_for_compare(
    replayed: Mapping[str, Any],
    recorded: Mapping[str, Any],
    *,
    allow_plugin_ulp: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    rep_s = _strip_environment(replayed)
    rec_s = _strip_environment(recorded)
    if not allow_plugin_ulp:
        return rep_s, rec_s
    declared_m = rep_s.get("declared_metrics")
    if not isinstance(declared_m, Mapping) or not declared_m:
        return rep_s, rec_s
    rec_cells = {
        str(c.get("cell_id")): c
        for c in rec_s.get("cells", ()) or ()
        if isinstance(c, Mapping) and c.get("cell_id")
    }
    for rc in rep_s.get("cells", ()) or ():
        if not isinstance(rc, Mapping):
            continue
        cid = str(rc.get("cell_id", ""))
        uid = str(rc.get("use_id", ""))
        rmv = rc.get("metric_values")
        ec = rec_cells.get(cid)
        emv = ec.get("metric_values") if isinstance(ec, Mapping) else None
        is_plugin_cell = uid in declared_m or (
            isinstance(rmv, Mapping) and rmv.get("plugin_metric") is True
        )
        if not is_plugin_cell or not isinstance(rmv, dict) or not isinstance(emv, Mapping):
            continue
        for fk in ("value", "ci_low", "ci_high", "p_value"):
            rv = rmv.get(fk)
            ev = emv.get(fk)
            if (
                isinstance(rv, (int, float))
                and not isinstance(rv, bool)
                and isinstance(ev, (int, float))
                and not isinstance(ev, bool)
                and math.isfinite(float(rv))
                and math.isfinite(float(ev))
                and abs(float(rv) - float(ev)) <= 1e-12 * max(1.0, abs(float(ev)))
            ):
                rmv[fk] = ev
    return rep_s, rec_s


def environment_differs_list(
    env_diffs: Sequence[tuple[str, Any, Any]],
) -> list[dict[str, Any]]:
    """Turn ``(field, replay, recorded)`` tuples into the structured ``environment_differs`` list."""
    return [
        {"field": field, "replay": replay, "recorded": recorded}
        for field, replay, recorded in env_diffs
    ]


def environment_note(environment_differs: Sequence[Mapping[str, Any]]) -> str:
    """Return the statement verify prints for a same-content, different-environment replay (spec §9.3.3)."""
    listed = "; ".join(
        f"{d['field']} {d['replay']} vs {d['recorded']}" for d in environment_differs
    )
    return f"VERIFIED (environment differs: {listed})"


def _env_evidence_differences(
    replayed: Mapping[str, Any], recorded: Mapping[str, Any]
) -> list[str]:
    """``cell <id>: run <id> field <name> was <recorded>, now <replayed>`` for each differing G06/G07 fact."""
    out: list[str] = []
    old_cells = {
        str(c.get("cell_id")): c for c in recorded.get("cells", []) if isinstance(c, Mapping)
    }
    for cell in replayed.get("cells", []):
        old = old_cells.get(str(cell.get("cell_id")))
        if old is None:
            continue
        old_by_run = {
            str(e.get("run_id")): e
            for e in old.get("env_evidence", []) or []
            if isinstance(e, Mapping)
        }
        for entry in cell.get("env_evidence", []) or []:
            before = old_by_run.get(str(entry.get("run_id")), {})
            for name in sorted(set(entry) | set(before)):
                if entry.get(name) != before.get(name):
                    out.append(
                        f"cell {cell.get('cell_id')}: run {entry.get('run_id')} field {name} "
                        f"was {before.get(name)!r}, now {entry.get(name)!r}"
                    )
    return out


def _runs_added_since(replayed: Mapping[str, Any], recorded: Mapping[str, Any]) -> list[str]:
    """Runs whose evidence the store holds now and that no cell of the stored result names."""
    if (recorded.get("grade_inputs") or {}).get("evidence_run_ids_filter") is not None:
        return []  # graded on chosen runs, so an unnamed run may be an older one

    def named(result: Mapping[str, Any]) -> set[str]:
        return {
            str(rid)
            for cell in result.get("cells") or ()
            if isinstance(cell, Mapping)
            for rid in cell.get("evidence_run_ids") or ()
        }

    return sorted(named(replayed) - named(recorded))


def _holds(path: Path, sha: str) -> bool:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == sha
    except OSError:
        return False


def controls_that_count_instead(
    store: ParityStore,
    record_id: str,
    decl_sha: str,
    catalog_dir: Path | None,
    portable_context: PortableReplayContext | None,
    among: Mapping[str, Sequence[str]] | None = None,
    on_unknown: OnUnknown | None = None,
) -> dict[str, str]:
    """`controls_instead_of_active`, with the runs of the catalog and of ingested bundles."""
    stated = portable_context.controls if portable_context is not None else None
    if stated is not None and among is None:
        return controls_instead_of_active_in_import(store.root, record_id, stated)

    def load_runs(ids: Sequence[str]) -> dict[str, Run]:
        ingested, _ = _load_standalone_runs(store, record_id=record_id)
        found = _load_runs_by_id(catalog_dir, ids, portable_context=portable_context)
        return {**{rid: ingested[rid] for rid in ids if rid in ingested}, **found}

    return controls_instead_of_active(
        store.root,
        record_id,
        decl_sha,
        load_runs,
        among=among,
        active_counts=portable_context is not None and stated is None,
        on_unknown=on_unknown,
    )


def _result_of_declaration(dpath: Path, record_id: str, decl_sha: str) -> Path | None:
    """The newest result file beside *dpath* that was graded from *decl_sha*."""
    for _version, path in reversed(discover_record_results(dpath, record_id)):
        if _stated(path, "record_sha256") == decl_sha:
            return path
    return None


def _stated(path: Path, key: str) -> str:
    """The text field *key* of the JSON file at *path*; ``""`` if it cannot be read."""
    try:
        obj = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return ""
    return str(obj.get(key) or "") if isinstance(obj, Mapping) else ""


def _other_record_problem(
    out_p: Path, stated_id: str, dpath: Path, record_id: str, *, writes: bool
) -> str:
    """That the result at *out_p* belongs to another record than *dpath*, or ``""``."""
    if not stated_id or stated_id == record_id:
        return ""
    fix = (
        "Grading to this file would replace that result: pass another --out"
        if writes
        else f"Pass the declaration of {stated_id}, or the result of {record_id}. Do not grade to "
        "this file: that would replace the result"
    )
    return f"{out_p} is a result of record {stated_id}, and {dpath} declares {record_id}. {fix}"


def _other_declaration_problem(
    store: ParityStore,
    record_id: str,
    dpath: Path,
    decl_sha: str,
    result: Mapping[str, Any],
    out_p: Path,
    store_args: str,
    confirmatory: bool,
) -> str:
    """Why *result* cannot verify against a declaration it was not graded from, or ``""``.

    Only for a declared version of the record: a result that names no such version was edited,
    and the byte comparison says so.
    """
    graded_from = str(result.get("record_sha256") or "")
    if graded_from == decl_sha or not is_sha256_hex(graded_from):
        return ""
    declared = {
        e.declaration_sha256
        for e in read_entries(store.root)
        if e.record_id == record_id and e.kind == KIND_DECLARATION
    }
    declared |= {
        sha
        for sha in (graded_from, decl_sha)
        if load_declaration_version_meta(store, record_id, sha) is not None
    }
    if graded_from not in declared:
        return ""
    decl_arg = shlex.quote(str(dpath))
    kept = f" (its bytes are at {store.blob_path(graded_from)})" if store.blob_path(graded_from).is_file() else ""
    new_result, new_report = (shlex.quote(str(p)) for p in next_versioned_paths(dpath, record_id))
    run_cells = (
        "run every cell again under it and supersede each old run (`bth parity supersede "
        f"--record {record_id} --decl-path {decl_arg}{store_args}` lists them), then "
        if confirmatory
        else ""
    )
    run_again = (
        f"{run_cells}grade to a new file with `bth parity grade {decl_arg} --out {new_result}{store_args}`, build the "
        f"report with `bth parity report build {new_result} --decl-path {decl_arg} --out "
        f"{new_report}{store_args}` and register with `bth parity register {decl_arg} "
        f"--result-path {new_result}{store_args}`"
    )
    message = (
        f"Result verification failed: {out_p} was graded from declaration {graded_from[:12]}, "
        f"and {dpath} is now {decl_sha[:12]}. "
    )
    if decl_sha in declared:
        message += (
            "Both are declared versions of this record. To check this result, put back the "
            f"declaration that it was graded from{kept}; it does not verify any more once newer "
            "runs of the record exist. "
        )
        if present := _result_of_declaration(dpath, record_id, decl_sha):
            arg = shlex.quote(str(present))
            return message + (
                f"The present declaration has a result of its own, {present}: check it with "
                f"`bth parity grade {decl_arg} --verify --out {arg}{store_args}`"
            )
        message += f"For a result of the present one, {run_again}. "
    else:
        message += (
            "If the change is not meant, put back the declaration that the result was graded "
            f"from{kept} to keep the result. If it is meant, record it with `bth parity amend "
            f"{decl_arg} --reason <why>{store_args}` (a confirmatory record with results also "
            f"needs --judgement-id), {run_again}. "
        )
    if not confirmatory:
        return message + "Do not grade to the old file: that would replace the result"
    return message + (
        "Do not only grade again: runs made under another declaration do not count, so a pass "
        "would give way to NO RESULT"
    )


def _control_notes(
    store: ParityStore,
    record_id: str,
    instead: Mapping[str, str],
    unordered: Mapping[str, str] | None = None,
) -> list[str]:
    """One line for each control that counts although another was recorded last.

    *unordered* names, per control, a run whose order with the one that counts is not known. Then
    the line says that it counts for now.
    """
    held = stored_controls(store.root, record_id)
    lines: list[str] = []
    for stem, rid in sorted(instead.items()):
        if not rid:
            continue
        other = f"not the one recorded last (run {held[stem][0]})"
        how = (
            f"the one of run {rid} counts for now, {other}. Which of the runs {rid} and "
            f"{unordered[stem]} started last is not known."
            if unordered and stem in unordered
            else f"the one of run {rid} counts here, {other}. Of the controls of this declaration, "
            "or else of those before it, the run that started last counts, and so does one whose "
            "run is no longer in the catalog if this declaration has no other."
        )
        lines.append(
            f"negative control {stem!r}: {how} To replace it, record the control from a new "
            "finished run of this declaration"
        )
    return lines


def _newer_version_with_the_control(
    store: ParityStore,
    dpath: Path,
    declaration: Mapping[str, Any],
    decl_sha: str,
    out_p: Path,
    instead: Mapping[str, str],
) -> Path | None:
    """The newest version beside *out_p* that this grader graded with the current controls."""
    results = discover_record_results(dpath, str(declaration["parity"]["record_id"]))
    here = max((version for version, path in results if path == out_p), default=None)
    for version, path in reversed(results):
        if here is None or version <= here:
            break
        try:
            obj = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if (
            isinstance(obj, Mapping)
            and obj.get("record_sha256") == decl_sha
            and obj.get("grader_version") == _package_version()
            and not _came_from_an_import(path, store)
            and not newer_controls(store.root, declaration, obj, instead)
        ):
            return path
    return None


def repository_state(start: Path) -> tuple[str, str, bool]:
    """``(commit, branch, uncommitted changes)`` of the project of *start*, for a run's record.

    Call it before the command writes: a file of its own would count as an uncommitted change.
    """
    try:
        state = capture_git_state(resolve_workspace(start).fs_root)
        return (
            str(state.hash or "failed:not_a_repo"),
            str(state.branch or "unknown"),
            bool(state.dirty),
        )
    except Exception:
        return "failed:not_a_repo", "unknown", False


def _came_from_an_import(path: Path, store: ParityStore) -> bool:
    """Also for a file edited since ``parity import --out-dir``, whose marker no longer matches."""
    from bathos.parity.history import IMPORT_MARKER_SUFFIX, is_imported_file

    marker = path.with_name(path.name + IMPORT_MARKER_SUFFIX)
    return marker.is_file() or is_imported_file(path, store.root / "imported")


def _is_changed_import(path: Path, result: Mapping[str, Any], store: ParityStore) -> bool:
    """Whether *path* was imported, holds an exporter's result, and no longer fits its import."""
    from bathos.parity.history import other_store
    from bathos.parity.portable import _import_beside

    return (
        _came_from_an_import(path, store)
        and bool(other_store(result, store.root))
        and _import_beside(path, store.root) is None
    )


def _supersessions_not_held(
    replayed: Mapping[str, Any], recorded: Mapping[str, Any], catalog_dir: Path | None
) -> list[str]:
    """Runs the stored result left out as superseded that the catalog has no supersession for."""
    ran = {str(r) for r in replayed.get("superseded_run_ids") or ()}
    gone = {str(r) for r in recorded.get("superseded_run_ids") or ()} - ran
    if not gone:
        return []
    held = {old for old, _new, why in _load_run_supersession_edges(catalog_dir) if why.strip()}
    return sorted(gone - held)


def _cited_runs_missing(
    replayed: Mapping[str, Any],
    recorded: Mapping[str, Any],
    catalog_dir: Path | None,
    store: ParityStore,
    record_id: str,
    portable_context: PortableReplayContext | None,
) -> list[str]:
    """Runs the stored result was graded on that cannot be found here."""
    cited = [
        str(row["run_id"])
        for row in recorded.get("evidence_runs") or ()
        if isinstance(row, Mapping) and row.get("run_id") and row.get("status")
    ]
    problems = "negative_control_problems"
    if replayed.get(problems) and replayed.get(problems) != recorded.get(problems):
        by_use = (recorded.get("grade_inputs") or {}).get("nc_run_ids_by_use") or {}
        cited += [str(rid) for rids in by_use.values() for rid in rids]
    found = _load_runs_by_id(catalog_dir, cited, portable_context=portable_context)
    receipts, _ = _load_standalone_runs(store, record_id=record_id)
    # A superseded run that was already lost when the result was graded is no news.
    known_lost = {
        str(rid)
        for cell in recorded.get("cells") or ()
        if isinstance(cell, Mapping)
        for rid in cell.get("superseded_runs_not_found") or ()
    }
    return sorted(set(cited) - set(found) - set(receipts) - known_lost)


def _default_result_path(decl_path: Path) -> Path:
    name = decl_path.name
    stem = name[: -len(".parity.bth.toml")] if name.endswith(".parity.bth.toml") else decl_path.stem
    return decl_path.parent / f"{stem}.parity.result.json"


def _stored_gate_stages(
    recorded_inputs: Mapping[str, Any], out_p: Path, regrade_how: Callable[[], str]
) -> dict[str, str]:
    stored = recorded_inputs.get("gate_stages")
    valid = ("off", "shadow", "advisory", "enforce")
    if not isinstance(stored, Mapping) or any(
        stored.get(code) not in valid for code in ACTIVE_G_CODES
    ):
        raise ParityVerifyError(
            f"Result JSON at {out_p} does not record a valid stage for every gate in "
            "grade_inputs.gate_stages. " + regrade_how()
        )
    return {code: str(stored[code]) for code in ACTIVE_G_CODES}


def _recorded_mark(recorded_inputs: Mapping[str, Any], key: str, out_p: Path) -> str | None:
    """A ledger high-water mark from a stored result. ``None`` means the ledger was empty at grade time.

    A result that does not record the key predates the mark: it is refused, so the caller regrades
    instead of replaying an unbounded read.
    """
    if key not in recorded_inputs:
        raise ParityVerifyError(
            f"Result JSON at {out_p} predates grade_inputs.{key}; regrade it before verifying"
        )
    value = recorded_inputs[key]
    if value is not None and not isinstance(value, str):
        raise ParityVerifyError(f"Result JSON at {out_p} has invalid grade_inputs.{key}")
    return value


def _holm_could_pass(row: Mapping[str, Any]) -> bool:
    """A fail for a shortfall alone, with no crash counted: Holm re-decides such a cell."""
    counts = row.get("input_counts") or {}
    return set(row["flags"]) <= {"kind_shortfall"} and not counts.get("crashed")


def _newly_masked_cells(stored: Mapping[str, Any], replayed: Mapping[str, Any]) -> str:
    """Name the cells that counted a stored mask as data when *stored* was graded."""
    old = {c.get("cell_id"): c for c in stored.get("cells") or ()}
    return " ".join(
        str(cell["metric_values"]["reason"])
        for cell in replayed.get("cells") or ()
        if STORED_MASK_FLAG in (cell.get("flags") or ())
        and (before := old.get(cell.get("cell_id"))) is not None
        and STORED_MASK_FLAG not in (before.get("flags") or ())
    )


def _under_same_agent_rule(fn: Callable[..., GradeResult]) -> Callable[..., GradeResult]:
    """Run a grade under the ``[parity] same_agent_rule`` of the declaration's project."""

    @functools.wraps(fn)
    def graded(decl_path: Path | str, **kwargs: Any) -> GradeResult:
        try:
            rule, _cfg = load_same_agent_rule(Path(decl_path).resolve().parent)
        except ParityRecordConfigError as exc:
            # The same refusal the grade gives for any project config it cannot use.
            raise ParityDeclareError(f"Failed to read project config: {exc}") from exc
        with same_agent_rule_scope(rule):
            return fn(decl_path, **kwargs)

    return graded


@_under_same_agent_rule
def grade_parity_record(
    decl_path: Path | str,
    *,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    evidence_run_ids: Sequence[str] | None = None,
    cell_runs: Mapping[str, Sequence[str]] | None = None,
    as_of: str | None = None,
    output_path: Path | str | None = None,
    verify: bool = False,
    reexecute: bool = False,
    track_run: bool = True,
    overlay_hooks: Sequence[CellOverlayHook] = (),
    context_hooks: Sequence[ContextCellHook] = (),
    portable_context: PortableReplayContext | None = None,
    withheld_shas: Collection[str] | None = None,
    stored_bytes: bytes | None = None,
    declaration_bytes: bytes | None = None,
) -> GradeResult:
    """Grade a parity declaration against stored ``cell_evidence.v1`` (WP05d).

    With ``verify``, a claim passes the exact result and declaration it rests on as
    *stored_bytes* and *declaration_bytes*; the two paths then only say where they belong.
    """
    from bathos.parity.portable import imported_withheld_reasons

    if reexecute and not verify:
        raise ParityReexecuteError("--reexecute requires --verify")
    if not verify and (stored_bytes is not None or declaration_bytes is not None):
        raise ValueError("stored_bytes and declaration_bytes require verify=True")
    dpath = Path(decl_path).resolve()
    if declaration_bytes is None:
        raw_bytes, declaration = load_parsed_declaration(dpath)
    else:
        raw_bytes = declaration_bytes
        declaration = parse_declaration_bytes(raw_bytes, dpath)
    issues = validate_declaration(declaration)
    if issues:
        raise ParityValidationError(issues)
    decl_sv = declaration.get("parity", {}).get("schema_version")
    sv_res = check_schema_version(decl_sv)
    if not sv_res.can_read:
        raise ParityGradeError(sv_res.warning or f"Unsupported schema_version {decl_sv!r}")
    if sv_res.status == "newer_minor_warning":
        raise ParityGradeError(
            sv_res.warning
            or f"Refusing to grade or re-grade newer minor schema_version {decl_sv!r} (§3.15.4)"
        )
    if sv_res.status == "older_major_upgrade_needed":
        if not sv_res.can_grade:
            raise ParityGradeError(
                sv_res.warning
                or f"Declaration schema_version {decl_sv!r} ({sv_res.label}) requires a registered upgrader before grading"
            )
        try:
            declaration, _ = upgrade_declaration(declaration)
        except SchemaVersionError as exc:
            raise ParityGradeError(str(exc)) from exc

    decl_sha = hashlib.sha256(raw_bytes).hexdigest()
    record_id = str(declaration["parity"]["record_id"])
    out_p = Path(output_path).resolve() if output_path is not None else _default_result_path(dpath)

    store, store_res = require_parity_store(
        explicit=parity_store, start_dir=resolve_start_dir(dpath)
    )
    # The grade reads each ledger only up to these marks, and records them (spec §3.11). A verify
    # replays with the recorded marks, so appends made after the grade do not change its bytes.
    ledger_mark = high_water_mark(store.root)
    if verify and portable_context is None:
        from bathos.parity.portable import imported_replay_context

        portable_context = imported_replay_context(out_p, store.root)
    judgement_mark = high_water_mark(judgement_root(store.root))
    cat_dir: Path | None = None
    if catalog_dir is not None:
        cat_dir = Path(catalog_dir).resolve()
    elif portable_context is None:
        if os.environ.get("BTH_CATALOG_DIR"):
            cat_dir = Path(os.environ["BTH_CATALOG_DIR"]).resolve()
        else:
            cat_dir = default_catalog_dir()

    if not verify and (
        problem := _other_record_problem(
            out_p, _stated(out_p, "record_id"), dpath, record_id, writes=True
        )
    ):
        raise ParityGradeError(problem)

    first_meta, first_decl = load_declaration_baseline(store, record_id)
    if first_meta is None:
        raise ParityDeclareError(
            f"Record {record_id!r} has no declared baseline in store {store.root}; run 'bth parity declare' first"
        )
    baseline_sha = str(first_meta["declaration_sha256"])
    impl_rev = _resolve_decl_revision(store, record_id, decl_sha, first_meta)
    expected_project_slug = _resolve_record_project_slug(
        dpath,
        declaration,
        portable_context=portable_context,
        parity_store=store,
        record_id=record_id,
    )
    def current_stages() -> dict[str, str]:
        found = load_parity_gate_stages(mode_state_dir=mode_state_dir, start_dir=dpath.parent)
        return {code: found.get(code, "shadow") for code in ACTIVE_G_CODES}

    if verify:
        if stored_bytes is None and not out_p.is_file():
            raise ParityVerifyError(f"Cannot verify: result file not found at {out_p}")
        existing_bytes = out_p.read_bytes() if stored_bytes is None else stored_bytes
        try:
            existing_obj = json.loads(existing_bytes.decode("utf-8"))
        except Exception as exc:
            raise ParityVerifyError(f"Malformed result JSON at {out_p}: {exc}") from exc
        if not isinstance(existing_obj, Mapping):
            raise ParityVerifyError(f"Result JSON at {out_p} must be an object")
        if problem := _other_record_problem(
            out_p, str(existing_obj.get("record_id") or ""), dpath, record_id, writes=False
        ):
            raise ParityVerifyError(f"Result verification failed: {problem}")
        # Before any advice to grade again: after a change of the declaration that loses the result.
        if portable_context is None and not _came_from_an_import(out_p, store):
            store_args = ""
            if parity_store is not None:
                store_args += f" --parity-store {shlex.quote(str(parity_store))}"
            if catalog_dir is not None:
                store_args += f" --catalog-dir {shlex.quote(str(catalog_dir))}"
            if problem := _other_declaration_problem(
                store,
                record_id,
                dpath,
                decl_sha,
                existing_obj,
                out_p,
                store_args,
                confirmatory=str(declaration["parity"].get("mode") or "confirmatory").strip()
                == "confirmatory",
            ):
                raise ParityVerifyError(problem)
        rec_std_ver = existing_obj.get("standard_version")
        if isinstance(rec_std_ver, str):
            try:
                rec_sv = check_schema_version(rec_std_ver)
            except SchemaVersionError as exc:
                raise ParityVerifyError(str(exc)) from exc
            if not rec_sv.can_grade:
                raise ParityVerifyError(
                    rec_sv.warning
                    or f"Refusing to re-grade result with standard_version {rec_std_ver!r} (§3.15.4)"
                )
        # grader_version is content (spec §3.11): a result recorded under a different grader cannot be
        # reproduced by this one, so the failure names both versions before the byte comparison.
        recorded_grader = existing_obj.get("grader_version")
        running_grader = _package_version()

        def regrade_how() -> str:
            if portable_context is not None:
                identity = resolve_authoritative_reference(declaration).get("identity") or {}
                dump = str(identity.get("dump_sha256") or "").lower()
                if dump and dump in portable_context.withheld_shas:
                    return (
                        f"The bundle leaves out the sealed dump {dump} of the reference, and the "
                        "result cannot be checked without it: ask its exporter to export the "
                        "record again with the dump."
                    )
                return (
                    "An imported bundle cannot be regraded here: ask its exporter to grade and "
                    "export it again."
                )
            store_args = ""
            if parity_store is not None:
                store_args += f" --parity-store {shlex.quote(str(parity_store))}"
            if catalog_dir is not None:
                store_args += f" --catalog-dir {shlex.quote(str(catalog_dir))}"
            decl_arg, result_arg = shlex.quote(str(dpath)), shlex.quote(str(out_p))
            report_out = when = ""
            if {path for _v, path in discover_record_results(dpath, record_id)} - {out_p}:
                # Written over an older version, the new result could not be told from the others.
                new_result, new_report = next_versioned_paths(dpath, record_id)
                result_arg = shlex.quote(str(new_result))
                report_out = f" --out {shlex.quote(str(new_report))}"
                when = ", at least 60 seconds after the last grade,"
            return (
                f"Grade it again{when} with `bth parity grade {decl_arg} --out {result_arg}{store_args}`, "
                f"rebuild the report with `bth parity report build {result_arg} --decl-path "
                f"{decl_arg}{report_out}{store_args}`, and register the new result with `bth parity register "
                f"{decl_arg} --result-path {result_arg}{store_args}`."
            )

        if recorded_grader != running_grader:
            raise ParityVerifyError(
                f"recorded under grader {recorded_grader!r}, this is grader {running_grader!r}: "
                "a different grader must reproduce the bytes or fail (spec §3.11). " + regrade_how()
            )
        # Only the running version gets here, so a key it always writes is not merely new.
        if absent := missing_keys(existing_obj, by_this_grader=True):
            raise ParityVerifyError(
                f"Result JSON at {out_p} has no {name_some(absent)}. Grader {running_grader} always "
                "writes that, so the file was edited or written by an unfinished build. "
                + regrade_how()
            )
        # Same grader, but the result predates the revision 11 fields: say so first, and name the fields.
        pre_rev11 = revision11_missing_fields(existing_obj)
        if pre_rev11:
            raise ParityVerifyError(
                "this result predates the dirty-run fields (revision 11) and was graded by an earlier build "
                f"of grader {running_grader!r}; regrade it (missing: {', '.join(pre_rev11)}). "
                + regrade_how()
            )
        recorded_inputs = existing_obj.get("grade_inputs")
        if not isinstance(recorded_inputs, Mapping) or not recorded_inputs.get("as_of"):
            raise ParityVerifyError(f"Result JSON at {out_p} missing grade_inputs.as_of")
        replay_as_of = str(recorded_inputs["as_of"])
        # The store path and layer are recorded twice; a result whose copies disagree is refused.
        if recorded_inputs.get("parity_store") != existing_obj.get("parity_store"):
            raise ParityVerifyError(
                f"Result JSON at {out_p} records two different parity stores "
                "(grade_inputs.parity_store and top-level parity_store disagree); refusing to verify"
            )
        # The stages are part of what was graded: a verify uses the stored ones, never a folder
        # found near this machine's declaration. Weak ones are computed again below and named in
        # the result. An explicit --mode-state-dir still overrides. The backend is recomputed.
        if mode_state_dir is not None:
            replay_gate_stages = current_stages()
        else:
            replay_gate_stages = _stored_gate_stages(recorded_inputs, out_p, regrade_how)
        replay_backend = dict(get_backend_identity())
        decl_metrics_for_backend = extract_declared_metrics(declaration)
        if any(bool(m.get("requires_scipy")) for m in decl_metrics_for_backend.values()):
            replay_backend["scipy_version"] = _get_scipy_version()
        # Discover runs fresh from store (respecting only caller-passed evidence_run_ids).
        replay_ev_runs = evidence_run_ids
        if cell_runs is not None:
            replay_cell_runs: Mapping[str, Sequence[str]] = cell_runs
        else:
            raw_cell_runs = recorded_inputs.get("cell_runs")
            if raw_cell_runs is None:
                replay_cell_runs = {}
            elif isinstance(raw_cell_runs, Mapping) and all(
                isinstance(rids, list) and all(isinstance(r, str) for r in rids)
                for rids in raw_cell_runs.values()
            ):
                replay_cell_runs = raw_cell_runs
            else:
                raise ParityVerifyError(
                    f"Result JSON at {out_p} has invalid grade_inputs.cell_runs"
                )

        replay_ledger_mark = _recorded_mark(recorded_inputs, "ledger_high_water_mark", out_p)
        replay_judgement_mark = _recorded_mark(recorded_inputs, "judgement_high_water_mark", out_p)
        replay_mark_hash: str | None = None
        if replay_ledger_mark is not None:
            replay_mark_hash = _recorded_mark(recorded_inputs, "ledger_high_water_hash", out_p)
        replay_judgement_hash: str | None = None
        if replay_judgement_mark is not None:
            replay_judgement_hash = _recorded_mark(
                recorded_inputs, "judgement_high_water_hash", out_p
            )

        def _opt_recorded_str(key: str) -> str | None:
            val = recorded_inputs.get(key)
            if val is not None and not isinstance(val, str):
                raise ParityVerifyError(f"Result JSON at {out_p} has invalid grade_inputs.{key}")
            return val

        replay_drift_run_id = _opt_recorded_str("drift_run_id")
        replay_drift_sha256 = _opt_recorded_str("drift_result_sha256")
        replay_proving_run_id = _opt_recorded_str("proving_run_id")
        replay_proving_sha256 = _opt_recorded_str("proving_result_sha256")
        replay_first_drift_run_id = _opt_recorded_str("first_drift_run_id")
        replay_first_drift_sha256 = _opt_recorded_str("first_drift_result_sha256")
        replay_first_proving_run_id = _opt_recorded_str("first_proving_run_id")
        replay_first_proving_sha256 = _opt_recorded_str("first_proving_result_sha256")

        raw_disc_sha = recorded_inputs.get("discrepancies_sha256")
        replay_disc_sha: str | None = None
        if raw_disc_sha is not None:
            if not isinstance(raw_disc_sha, str) or not raw_disc_sha.strip():
                raise ParityVerifyError(
                    f"Result JSON at {out_p} has invalid grade_inputs.discrepancies_sha256"
                )
            replay_disc_sha = raw_disc_sha.strip().lower()

        has_reg_disc_pin = "registered_discrepancies_sha256" in recorded_inputs
        raw_reg_disc_sha = recorded_inputs.get("registered_discrepancies_sha256")
        replay_reg_disc_sha: str | None = None
        if raw_reg_disc_sha is not None:
            if not isinstance(raw_reg_disc_sha, str) or not raw_reg_disc_sha.strip():
                raise ParityVerifyError(
                    f"Result JSON at {out_p} has invalid grade_inputs.registered_discrepancies_sha256"
                )
            replay_reg_disc_sha = raw_reg_disc_sha.strip().lower()

        def _opt_nc_map(key: str) -> dict[str, list[str]] | None:
            raw_m = recorded_inputs.get(key)
            if raw_m is None:
                return None
            if not isinstance(raw_m, Mapping):
                raise ParityVerifyError(f"Result JSON at {out_p} has invalid grade_inputs.{key}")
            parsed_m: dict[str, list[str]] = {}
            for uk, rids in raw_m.items():
                if not isinstance(rids, Sequence) or isinstance(rids, (str, bytes)):
                    raise ParityVerifyError(
                        f"Result JSON at {out_p} has invalid grade_inputs.{key}[{uk!r}]"
                    )
                parsed_m[str(uk)] = [str(r) for r in rids]
            return parsed_m

        # The same-agent rule is content. A project that now says otherwise must regrade. An imported
        # bundle, or a declaration with no .bth.toml above it, replays the recorded rule.
        recorded_rule = recorded_inputs["same_agent_rule"]
        if recorded_rule not in SAME_AGENT_RULES:
            raise ParityVerifyError(
                f"Result JSON at {out_p} has invalid grade_inputs.same_agent_rule"
            )
        current_rule, rule_cfg = load_same_agent_rule(dpath.parent)
        if (
            portable_context is None
            and rule_cfg is not None
            and current_rule != recorded_rule
        ):
            raise ParityVerifyError(
                f"result was graded with same_agent_rule={recorded_rule!r} and {rule_cfg} now gives "
                f"{current_rule!r}: regrade the record; regenerated bytes differ from {out_p}"
            )
        if not_pinned_lines(existing_obj):
            raise ParityVerifyError(
                f"Result JSON at {out_p} has no grade_inputs.{PINS_FIELD} for the evidence files it "
                "used, so the file was edited or written by an unfinished build. " + regrade_how()
            )
        # A replay context without an installed file: `parity import` checks a bundle.
        in_bundle = portable_context is not None and not _came_from_an_import(out_p, store)
        replaced_controls: list[NewerControl] = []
        if PINS_FIELD in recorded_inputs:
            if bad := pins_problem(recorded_inputs[PINS_FIELD]):
                raise ParityVerifyError(f"Result JSON at {out_p} is not valid: {bad}")
            imported = _came_from_an_import(out_p, store)
            for found, advice in (
                (
                    control_problems(store.root, record_id, recorded_inputs, replaced_controls),
                    CONTROL_ADVICE,
                ),
                (receipt_problems(store.root, record_id, recorded_inputs), RECEIPT_ADVICE),
            ):
                if found:
                    raise ParityEvidenceChangedError(
                        f"Result verification failed for {out_p}: {'; '.join(found)}. "
                        f"{BUNDLE_ADVICE if in_bundle else IMPORT_ADVICE if imported else advice}"
                    )
        replay_nc_run_ids_by_use = _opt_nc_map("nc_run_ids_by_use")
        replay_first_nc_run_ids_by_use = _opt_nc_map("first_nc_run_ids_by_use")
        skipped_cells_list: list[str] = []
        eff_withheld_shas = frozenset(
            s.strip().lower() for s in (withheld_shas or ()) if isinstance(s, str) and s.strip()
        )
        if portable_context is not None and portable_context.withheld_shas:
            eff_withheld_shas = eff_withheld_shas | frozenset(
                s.strip().lower()
                for s in portable_context.withheld_shas
                if isinstance(s, str) and s.strip()
            )
        reexec_meta: dict[str, Any] = {}
        named_now: set[str] = set()
        with same_agent_rule_scope(recorded_rule):
            replayed = _build_result_payload(
                declaration=declaration,
                decl_path=dpath,
                decl_sha=decl_sha,
                impl_rev=impl_rev,
                baseline_sha=baseline_sha,
                first_decl=first_decl,
                store=store,
                store_res=store_res,
                catalog_dir=cat_dir,
                evidence_run_ids=replay_ev_runs,
                declared_cell_runs=replay_cell_runs,
                expected_project_slug=expected_project_slug,
                as_of=replay_as_of,
                gate_stages=replay_gate_stages,
                comparison_backend=replay_backend,
                overlay_hooks=overlay_hooks,
                context_hooks=context_hooks,
                ledger_mark=replay_ledger_mark,
                judgement_mark=replay_judgement_mark,
                replay=True,
                recorded_mark_hash=replay_mark_hash,
                recorded_judgement_hash=replay_judgement_hash,
                portable_context=portable_context,
                withheld_shas=eff_withheld_shas,
                stored_result=existing_obj,
                named_inputs_out=named_now,
                skipped_cells_out=skipped_cells_list,
                recorded_drift_run_id=replay_drift_run_id,
                recorded_drift_sha256=replay_drift_sha256,
                recorded_proving_run_id=replay_proving_run_id,
                recorded_proving_sha256=replay_proving_sha256,
                recorded_first_drift_run_id=replay_first_drift_run_id,
                recorded_first_drift_sha256=replay_first_drift_sha256,
                recorded_first_proving_run_id=replay_first_proving_run_id,
                recorded_first_proving_sha256=replay_first_proving_sha256,
                recorded_discrepancies_sha256=replay_disc_sha,
                recorded_registered_discrepancies_sha256=replay_reg_disc_sha,
                has_recorded_registered_discrepancies_key=has_reg_disc_pin,
                recorded_nc_run_ids_by_use=replay_nc_run_ids_by_use,
                recorded_first_nc_run_ids_by_use=replay_first_nc_run_ids_by_use,
                reexec_meta_out=reexec_meta if reexecute else None,
            )
        masked = _newly_masked_cells(existing_obj, replayed)
        if masked:
            raise ParityVerifyError(
                f"result at {out_p} was graded under an older rule: {masked} Regrade the record"
            )
        # What the store held is a fact of the grading time: carried over, then checked.
        inputs_problem = presence_problem(recorded_inputs, named_now)
        graded_from = str(existing_obj.get("record_sha256") or "")
        if inputs_problem and graded_from != decl_sha and portable_context is None:
            # No version of the record, or it was named above: the file graded was never declared.
            inputs_problem = (
                f"Result JSON at {out_p} names declaration {graded_from[:12]}, which this record "
                f"never declared; {dpath} is {decl_sha[:12]}. {regrade_how()}"
            )
        elif inputs_problem:
            # Raised below, after the causes that make a replay read other evidence.
            inputs_problem = f"Result JSON at {out_p} {inputs_problem}. {regrade_how()}"
        else:
            replayed["grade_inputs"].update(
                {key: recorded_inputs[key] for key in PRESENCE_FIELDS if key in recorded_inputs}
            )
        notes = tuple(n for n in (not_held_note(replayed),) if n)
        replayed_bytes = serialize_result(replayed)
        env_diffs: list[tuple[str, Any, Any]] = []
        # Same content, different environment: verify passes and reports the environment
        # difference. The stored file is not rewritten.
        env_only = False
        if replayed_bytes != existing_bytes:
            env_diffs = _environment_differences(replayed, existing_obj)
            # Another version is a difference between machines; no version at all is an edit.
            if unnamed := _environment_keys_missing(replayed, existing_obj):
                raise ParityVerifyError(
                    f"Result JSON at {out_p} has no {', '.join(unnamed)}, which its "
                    "grader always writes, so the file was edited. " + regrade_how()
                )
            backend_env_differs = any(field in {"numpy", "scipy"} for field, _, _ in env_diffs)
            stored_is_canonical = serialize_result(existing_obj) == existing_bytes
            cmp_rep, cmp_rec = _strip_environment_for_compare(
                replayed,
                existing_obj,
                allow_plugin_ulp=backend_env_differs,
            )
            same_content = serialize_result(cmp_rep) == serialize_result(cmp_rec)
            env_only = bool(env_diffs) and same_content and stored_is_canonical
        # The most specific cause first: it is what the user has to put right.
        if inputs_problem or (replayed_bytes != existing_bytes and not env_only):
            if _is_changed_import(out_p, existing_obj, store):
                raise ParityVerifyError(
                    f"Result verification failed: {out_p} came from an import and is no longer "
                    "the file that the import wrote, or the manifest beside it is not. Move the "
                    "changed file away and import the bundle again"
                )
            added = _runs_added_since(replayed, existing_obj)
            if added:
                raise ParityVerifyError(
                    f"Result verification failed: {out_p} was graded before run "
                    f"{', '.join(added)} was added: grade again. {regrade_how()}"
                )
            # An import never brings the cited runs. If it needs them here, its files were edited.
            missing = (
                []
                if _came_from_an_import(out_p, store)
                else _cited_runs_missing(
                    replayed, existing_obj, cat_dir, store, record_id, portable_context
                )
            )
            if missing:
                raise ParityRunsMissingError(
                    f"Result verification failed: {out_p} cites run {', '.join(missing)}, which is "
                    f"neither in the catalog used here ({cat_dir}) nor in a readable receipt. "
                    "Do not grade again without it. Use the catalog that holds it (--catalog-dir, or "
                    "catalog_dir in the project's .bth.toml), or bring it here with `bth bundle "
                    "export` and `bth bundle import`; for a run from parity-run, ingest its bundle "
                    "again (`bth parity ingest`), then grade and register the new result, because an "
                    "ingest dates the evidence anew. If it is lost, run the cell again, then grade and "
                    "register the new result"
                )
            if portable_context is None and (
                unheld := _supersessions_not_held(replayed, existing_obj, cat_dir)
            ):
                first = unheld[0]
                options = "".join(
                    f" --{flag} {shlex.quote(str(value))}"
                    for flag, value in (
                        ("decl-path", dpath),
                        ("parity-store", parity_store),
                        ("catalog-dir", catalog_dir),
                    )
                    if value is not None
                )
                raise ParityVerifyError(
                    f"Result verification failed: {out_p} leaves out run {', '.join(unheld)} as "
                    f"superseded, and the supersession of that run is not in the catalog used here "
                    f"({cat_dir}). Use the catalog that holds it (--catalog-dir, or catalog_dir in "
                    "the project's .bth.toml), or record it again, once for each such run: "
                    f"`bth parity supersede --record {record_id} --from-run {first} --to-run <the "
                    f"run that replaced it> --reason <why>{options}`; then run this command again"
                )
        if inputs_problem:
            raise ParityVerifyError(inputs_problem)
        excused = eff_withheld_shas | set(imported_withheld_reasons(out_p, store.root))
        held = held_in(existing_obj)
        if portable_context is None and named_now - held:
            # Recorded as not held, but another result of this record says that it was.
            held |= _held_before(store, dpath, record_id, out_p)
        if lost := lost_inputs(store, named_now, held, excused):
            raise ParityInputLostError(
                f"Result verification failed for {out_p}: " + "\n".join(lost)
            )
        _refuse_edited_stamp(
            store,
            record_id=record_id,
            decl_sha=decl_sha,
            stored=existing_obj,
            stored_bytes=existing_bytes,
            stored_path=out_p,
        )
        unordered: dict[str, list[str]] = {}
        instead = controls_that_count_instead(
            store,
            record_id,
            decl_sha,
            cat_dir,
            portable_context,
            on_unknown=lambda stem, _run, other, _why: unordered.setdefault(stem, []).append(other),
        )
        if newer := (
            newer_controls(store.root, declaration, existing_obj, instead, unordered)
            or replaced_controls
        ):
            advice = f"grade again. {regrade_how()}"
            graded_since = _newer_version_with_the_control(
                store, dpath, declaration, decl_sha, out_p, instead
            )
            if portable_context is not None and not in_bundle:
                advice = (
                    "it does not count here. The bundle does not have that control: it was "
                    "recorded in this store. To check the result as it was exported, import the "
                    "bundle into another store: `bth parity import <bundle> --parity-store "
                    "<new folder>`"
                )
            elif declaration_bytes is not None and not _holds(dpath, decl_sha):
                advice = "it does not count"  # that file moved on: the caller says what to do
            elif graded_since is not None:
                from bathos.parity.registered import register_command

                command = register_command(dpath, graded_since, store.root, catalog_dir)
                advice = (
                    f"{graded_since} is a newer version, graded with it. Register that one: "
                    f"{command}"
                )
            raise ParityVerifyError(
                f"Result verification failed: {out_p} was graded before the negative control "
                f"{'; '.join(map(str, newer))}: {advice}"
            )
        registration_note: str | None = None
        if portable_context is None:
            from bathos.parity.registered import (
                not_registered_note,
                register_command,
                registered_results,
            )

            if registered := registered_results(store, record_id, decl_sha):
                registration_note = (
                    not_registered_note(
                        store,
                        registered,
                        hashlib.sha256(existing_bytes).hexdigest(),
                        out_p,
                        register_command(dpath, out_p, store.root, catalog_dir),
                    )
                    or None
                )
        env_only_note: str | None = None
        env_only_diffs: list[dict[str, Any]] = []
        if replayed_bytes != existing_bytes:
            changed = _env_evidence_differences(replayed, existing_obj)
            if changed:
                raise ParityVerifyError(
                    f"Result verification failed: {changed[0]}; regenerated bytes differ from {out_p}"
                    "\nIf another catalog or store graded this result, use that one (--catalog-dir, "
                    "--parity-store). Otherwise the file was edited, or the evidence, a setting or a "
                    "rule changed since. "
                    + (
                        "Import the bundle again."
                        if _came_from_an_import(out_p, store)
                        else regrade_how()
                    )
                    + _withheld_note(out_p, store.root)
                )
            if env_only:
                env_only_diffs = environment_differs_list(env_diffs)
                env_only_note = environment_note(env_only_diffs)
                if not reexecute:
                    return GradeResult(
                        record_id=record_id,
                        result_path=out_p,
                        result=replayed,
                        grade_run_id=None,
                        verified=True,
                        environment_note=env_only_note,
                        environment_differs=env_only_diffs,
                        stored_result=existing_obj,
                        input_notes=notes,
                        registration_note=registration_note,
                        skipped_cells=tuple(sorted(skipped_cells_list)),
                    )
            else:
                # Content differs. The cause is content, so the error is the plain verify error; any
                # environment difference is named only as a secondary line (spec §3.11, revision 11).
                message = f"Result verification failed: regenerated bytes differ from {out_p}"
                for named in _named_differences(
                    replayed,
                    existing_obj,
                    lambda: mode_state_source(mode_state_dir, start_dir=dpath.parent),
                ):
                    message += f"\n{named}"
                if env_diffs:
                    listed = "; ".join(f"{field} {rep} vs {rec}" for field, rep, rec in env_diffs)
                    message += f"\nSecondary, not the cause: environment also differs ({listed})"
                withheld = _withheld_note(out_p, store.root)
                if not withheld and "egrade" not in message:
                    message += (
                        "\nThe file was edited, or the evidence, a setting or a rule changed since. "
                    ) + (
                        "Import the bundle again."
                        if _came_from_an_import(out_p, store)
                        else regrade_how()
                    )
                raise ParityVerifyError(message + withheld)
        if reexecute:
            reg_sha_re = reexec_meta.get("registered_sha")
            reexec_payload, all_matched = run_reexecution(
                declaration=declaration,
                decl_path=dpath,
                replayed_payload=replayed,
                manifests_by_cell=reexec_meta["manifests_by_cell"],
                runs_by_id=reexec_meta["runs_by_id"],
                active_g_codes=ACTIVE_G_CODES,
                gate_stages=replay_gate_stages,
                baseline_sha=reg_sha_re if reg_sha_re is not None else baseline_sha,
                decl_sha=decl_sha,
                has_registered_declaration=reg_sha_re is not None,
                knobs_uncovered=reexec_meta["knob_cov"].knobs_uncovered,
                knobs_non_excluded=reexec_meta["knob_cov"].knobs_non_excluded,
                knobs_covered=reexec_meta["knob_cov"].knobs_covered,
                knobs_excluded=reexec_meta["knob_cov"].knobs_excluded,
                knobs_extension=reexec_meta["knob_cov"].knobs_extension,
                refused_waivers=reexec_meta["knob_cov"].refused_waivers,
                force_amended=bool(reexec_meta["force_amended"]),
                accounted_differences=bool(reexec_meta.get("accounted_differences", False)),
                unaccounted_cell_ids=reexec_meta.get("unaccounted_cell_ids"),
                registered_exploratory_cell_ids=reexec_meta.get("registered_exploratory_cell_ids"),
                chained_base=reexec_meta["chained_base"],
            )
            return GradeResult(
                record_id=record_id,
                result_path=out_p,
                result=reexec_payload,
                grade_run_id=None,
                verified=all_matched,
                environment_note=env_only_note,
                environment_differs=env_only_diffs,
                stored_result=existing_obj,
                input_notes=notes,
                registration_note=registration_note,
                skipped_cells=tuple(sorted(skipped_cells_list)),
            )
        return GradeResult(
            record_id=record_id,
            result_path=out_p,
            result=replayed,
            grade_run_id=None,
            verified=True,
            stored_result=existing_obj,
            input_notes=notes,
            registration_note=registration_note,
            skipped_cells=tuple(sorted(skipped_cells_list)),
        )

    fresh_backend = dict(get_backend_identity())
    fresh_decl_metrics = extract_declared_metrics(declaration)
    if any(bool(m.get("requires_scipy")) for m in fresh_decl_metrics.values()):
        fresh_backend["scipy_version"] = _get_scipy_version()

    from bathos.parity.history import brought_by_import  # history imports this module's users

    baseline_stored_result: Mapping[str, Any] | None = None
    try:
        safe_rid = validate_safe_store_segment(record_id, "record_id")
        res_file = store.root / "results" / f"{safe_rid}.json"
        if res_file.is_file() and not brought_by_import(store.root)(res_file):
            loaded_res = json.loads(res_file.read_text(encoding="utf-8"))
            if isinstance(loaded_res, Mapping):
                baseline_stored_result = loaded_res
    except (ValueError, OSError, json.JSONDecodeError):
        baseline_stored_result = None

    effective_as_of = as_of or datetime.now(UTC).isoformat()
    fresh_stages = current_stages()
    stage_folder = local_mode_state_dir(mode_state_dir, start_dir=dpath.parent)
    named_now = set()
    control_notes: list[str] = []
    git_hash, git_branch, git_dirty = repository_state(dpath.parent)  # before anything is written
    payload = _build_result_payload(
        declaration=declaration,
        decl_path=dpath,
        decl_sha=decl_sha,
        impl_rev=impl_rev,
        baseline_sha=baseline_sha,
        first_decl=first_decl,
        store=store,
        store_res=store_res,
        catalog_dir=cat_dir,
        evidence_run_ids=evidence_run_ids,
        declared_cell_runs=cell_runs or {},
        expected_project_slug=expected_project_slug,
        as_of=effective_as_of,
        gate_stages=fresh_stages,
        comparison_backend=fresh_backend,
        overlay_hooks=overlay_hooks,
        context_hooks=context_hooks,
        ledger_mark=ledger_mark,
        judgement_mark=judgement_mark,
        portable_context=portable_context,
        stored_result=baseline_stored_result,
        named_inputs_out=named_now,
        control_notes_out=control_notes,
    )
    # A regrade writes a new version, and what an earlier one held stays held.
    earlier = _held_before(store, dpath, record_id, out_p) if named_now else set()
    payload["grade_inputs"].update(input_record(store, named_now, earlier))
    # A grade does not need an input's bytes for its numbers: it says so and does not fail.
    excused = set(imported_withheld_reasons(out_p, store.root))
    notes = (
        *(n for n in (not_held_note(payload),) if n),
        *(
            f"{line} (--verify and register refuse this result until then)"
            for line in lost_inputs(store, named_now, held_in(payload), excused)
        ),
        *control_notes,
    )
    out_bytes = serialize_result(payload)
    atomic_write_bytes(out_p, out_bytes)

    grade_run_id: str | None = None
    if track_run and cat_dir is not None:
        ws = resolve_workspace(dpath.parent)
        slug = ws.slug or "bathos"
        bth_toml = ws.fs_root / ".bth.toml"
        if bth_toml.is_file():
            try:
                cfg = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
                slug = str(cfg.get("project", {}).get("slug") or slug)
            except Exception as exc:
                logger.debug("Could not read project slug from %s: %s", bth_toml, exc)
        store_meta = {"path": display_path(str(store.root)), "layer": store_res.source}
        run = Run(
            project_slug=slug,
            command=f"bth parity grade {dpath.name}",
            argv=["bth", "parity", "grade", str(dpath)],
            git_hash=git_hash,
            git_branch=git_branch,
            git_dirty=git_dirty,
            exit_code=0,
            status="completed",
            output_paths=[str(out_p)],
            metadata=json.dumps(
                {
                    "parity_store": store_meta,
                    "record_id": record_id,
                    "record_sha256": decl_sha,
                    "result_sha256": hashlib.sha256(out_bytes).hexdigest(),
                },
                sort_keys=True,
            ),
            tags=[
                "parity_grade",
                f"record:{record_id}",
                f"parity_store_layer:{store_res.source}",
            ],
        )
        try:
            record_run(run, cat_dir, cwd=dpath.parent)
        except OSError as exc:
            raise OSError(
                f"{exc}. The result file was already written: {out_p}. It is complete, but no run "
                "shows who graded it and when. Make the log writable (the reason is named above), "
                "then run the same command again"
            ) from exc
        grade_run_id = run.id

    return GradeResult(
        record_id=record_id,
        result_path=out_p,
        result=payload,
        grade_run_id=grade_run_id,
        verified=False,
        gate_stage_folder=str(stage_folder) if stage_folder else None,
        input_notes=notes,
    )


def find_stale_declaration_pooled_runs(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return pooled runs in *result* whose declaration SHA differs from ``result['record_sha256']`` (#4124)."""
    current_sha = str(result.get("record_sha256") or "").strip().lower()
    if not current_sha:
        return []
    ev_by_id: dict[str, Mapping[str, Any]] = {}
    for er in result.get("evidence_runs") or ():
        if isinstance(er, Mapping) and er.get("run_id"):
            ev_by_id[str(er["run_id"])] = er

    cells_by_pooled_run: dict[str, list[str]] = {}
    for cell in result.get("cells") or ():
        if not isinstance(cell, Mapping):
            continue
        cid = str(cell.get("cell_id") or "")
        for rv in cell.get("run_verdicts") or ():
            if isinstance(rv, Mapping) and rv.get("run_id"):
                rid = str(rv["run_id"])
                cells_by_pooled_run.setdefault(rid, [])
                if cid and cid not in cells_by_pooled_run[rid]:
                    cells_by_pooled_run[rid].append(cid)

    stale: list[dict[str, Any]] = []
    for rid in sorted(cells_by_pooled_run):
        er = ev_by_id.get(rid)
        if er is None:
            continue
        run_decl_sha = str(er.get("declaration_blob_sha256") or "").strip().lower()
        if run_decl_sha and run_decl_sha != current_sha:
            stale.append(
                {
                    "run_id": rid,
                    "declaration_blob_sha256": run_decl_sha,
                    "current_declaration_sha256": current_sha,
                    "cell_ids": sorted(cells_by_pooled_run[rid]),
                }
            )
    return stale
