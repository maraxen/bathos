"""Parity report core (`parity_report.v1`), T3 bundle manifest, and MD/HTML renderers (WP30a).

Implements Spec 261123 §9.1, §9.2, §9.3.3, §9.3.4, and §12.2 WP30a.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import json
import re
import shlex
import tomllib
import warnings
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import bathos
from bathos.parity.axes import extract_chained_base_axes
from bathos.parity.badge import (
    BadgeValidationError,
    ReportLintError,
    display_badge,
    format_impl_revision,
    format_kind_set,
    format_prior_records_on_pair,
    lint_rendered_text,
    pins_headline,
    render_t0,
    render_t1,
    split_t1_groups,
    validate_badge,
)
from bathos.parity.base_gaps import shown_with_base_gaps
from bathos.parity.declare import _load_declaration_blob_by_prefix, load_parsed_declaration
from bathos.parity.discrepancy import parse_discrepancies_toml
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.graded_by import (
    BASE_GRADERS_KEY,
    BUILD_KEY,
    REPORT_BUILDER_KEY,
    RUN_BY_KEY,
    RUNNER_ADAPTER_NAME,
    current_stamp,
    graded_line,
    run_by_lines,
    stamp_of,
)
from bathos.parity.grader import (
    CellOverlayHook,
    environment_note,
    extract_declared_metrics,
    grade_parity_record,
)
from bathos.parity.grader_env import resolve_chained_base_result
from bathos.parity.grader_kinds import STORED_MASK_FLAG
from bathos.parity.grader_registry import waiver_matches_cell
from bathos.parity.headline import (
    BASE_HEADLINE_KEYS,
    cell_problem_text,
    control_suffix,
    headline_qualifier,
    record_headline,
    undetermined_commit_note,
)
from bathos.parity.input_store import not_held_note
from bathos.parity.judgement import (
    LOOSER_SAME_AGENT_RULES,
    SAME_AGENT_RULE_SESSION,
    JudgementError,
    load_judgement,
)
from bathos.parity.not_established import not_established_note
from bathos.parity.pathdisplay import display_path
from bathos.parity.pins import build_staleness_report_section
from bathos.parity.provenance import _is_clean_room_decl, project_implementer_view
from bathos.parity.raised_calls import shown_detail
from bathos.parity.record_config import declaration_stem
from bathos.parity.rerun_advice import rerun_note
from bathos.parity.schema import (
    ENVIRONMENT_STORE_KEYS,
    INPUT_CLASSES,
    INPUT_CLASSES_ORDER,
    PROBE_CONTRACT_VERSION_RE,
    WEIGHTS_CHECKPOINT_STATUSES_GRADABLE,
    SchemaVersionError,
    ValidationIssue,
    canonical_json,
    check_schema_version,
    compute_cell_id,
    evidence_run_counts_as_dirty,
    get_probe_contract_version,
    implementation_revision_block,
    is_sha256_hex,
    measured_revision_token,
    parse_base_record_ref,
    resolve_authoritative_reference,
    revision11_missing_fields,
    split_store_environment,
)
from bathos.parity.shared_stages import evaluate_shared_stages
from bathos.parity.store import (
    ParityBundleIntegrityError,
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)

REPORT_SCHEMA_VERSION = "parity_report.v1"


class ParityReportVerifyError(RuntimeError):
    """Raised when report T0->T1->T2->T3 tier chain or bundle verification fails."""


class BuildReportResult(tuple[Path, dict[str, Any]]):
    """2-tuple ``(report_path, report)`` carrying ``grade --verify`` environment metadata."""

    environment_note: str | None
    environment_differs: list[dict[str, Any]]
    replaced_note: str | None

    def __new__(
        cls,
        report_path: Path,
        report: dict[str, Any],
        *,
        environment_note: str | None = None,
        environment_differs: Sequence[Mapping[str, Any]] = (),
        replaced_note: str | None = None,
    ) -> BuildReportResult:
        inst = super().__new__(cls, (report_path, report))
        inst.environment_note = environment_note
        inst.environment_differs = [dict(d) for d in environment_differs]
        inst.replaced_note = replaced_note
        return inst


def _verified_blob_status(store: ParityStore, sha: str) -> str:
    if not sha:
        return "absent"
    try:
        store.get_bytes(sha)
        return "present"
    except (FileNotFoundError, ValueError):
        return "absent"


def _member_status_fields(
    store: ParityStore,
    section: str,
    sha: str,
    member_status_overrides: Mapping[Any, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    if member_status_overrides is not None:
        norm = sha.strip().lower()
        override = member_status_overrides.get((section, norm)) or member_status_overrides.get(norm)
        if isinstance(override, Mapping) and "status" in override:
            out = {"status": str(override["status"])}
            if isinstance(override.get("reason"), str) and override["reason"].strip():
                out["reason"] = str(override["reason"])
            return out
    return {"status": _verified_blob_status(store, sha)}


def canonical_report_bytes(payload: Mapping[str, Any]) -> bytes:
    """Deterministically serialize report JSON with sorted keys and compact canonical float repr."""
    text = canonical_json(payload) + "\n"
    return text.encode("utf-8")


def build_t3_bundle_manifest(
    *,
    result: Mapping[str, Any],
    declaration: Mapping[str, Any],
    store: ParityStore,
    store_meta: Mapping[str, str] | None = None,
    write: bool = True,
    member_status_overrides: Mapping[Any, Mapping[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build deterministic T3 bundle manifest (§9.3.3) with `absent` markers for un-stored members."""
    record_id = validate_safe_store_segment(str(result["record_id"]), "record_id")
    decl_sha = str(result["record_sha256"])
    all_manifests = load_cell_evidence_for_record(store, record_id)

    graded_run_ids = {
        str(r["run_id"])
        for r in result.get("evidence_runs", [])
        if isinstance(r, Mapping) and r.get("run_id")
    }
    graded_ev_shas = {
        str(c["cell_evidence_sha256"])
        for c in result.get("cells", [])
        if isinstance(c, Mapping) and c.get("cell_evidence_sha256")
    }
    manifests = [
        m
        for m in all_manifests
        if str(m.get("run_id", "")) in graded_run_ids
        and (
            not graded_ev_shas
            or str(m.get("manifest_sha256", "")) in graded_ev_shas
            or str(m.get("run_id", "")) in graded_run_ids
        )
    ]

    inputs_entries: list[dict[str, Any]] = []
    seen_inputs: set[tuple[str, str]] = set()
    arrays_entries: list[dict[str, Any]] = []
    seen_arrays: set[tuple[str, str, str]] = set()
    env_blob_shas: set[str] = set()
    compared_calls_entries: list[dict[str, Any]] = []
    manifest_witness_ids: set[str] = set()

    cell_superseded: dict[str, set[str]] = {}
    active_cell_runs: set[str] = set()
    all_cell_superseded: set[str] = {
        str(r) for r in (result.get("superseded_run_ids") or ()) if str(r)
    }
    for c in result.get("cells", []):
        if not isinstance(c, Mapping):
            continue
        cid = str(c.get("cell_id", ""))
        c_sup = {str(x) for x in (c.get("superseded_run_ids") or ()) if str(x)}
        if cid:
            cell_superseded[cid] = c_sup
        all_cell_superseded.update(c_sup)
        for rid in c.get("evidence_run_ids") or ():
            s_rid = str(rid)
            if s_rid and s_rid not in c_sup:
                active_cell_runs.add(s_rid)

    globally_superseded_run_ids: set[str] = set(all_cell_superseded - active_cell_runs)
    for r in result.get("evidence_runs", []):
        if not isinstance(r, Mapping) or not r.get("run_id"):
            continue
        rid = str(r["run_id"])
        if r.get("cited_by_counted_cell") is True or rid in active_cell_runs:
            globally_superseded_run_ids.discard(rid)
        elif r.get("validity_state") == "superseded":
            globally_superseded_run_ids.add(rid)

    for r in result.get("evidence_runs", []):
        if (
            isinstance(r, Mapping)
            and isinstance(r.get("env_blob_sha256"), str)
            and r["env_blob_sha256"]
            and str(r.get("run_id", "")) not in globally_superseded_run_ids
        ):
            env_blob_shas.add(str(r["env_blob_sha256"]))

    for m in manifests:
        m_rid = str(m.get("run_id", ""))
        m_cid = str(m.get("cell_id", ""))
        m_is_superseded = m_rid in globally_superseded_run_ids or m_rid in cell_superseded.get(
            m_cid, set()
        )
        ref_env = m.get("ref_env_blob_sha256")
        if not m_is_superseded and isinstance(ref_env, str) and ref_env:
            env_blob_shas.add(ref_env)
        for cc in m.get("compared_calls") or []:
            if isinstance(cc, Mapping):
                compared_calls_entries.append(dict(cc))
        wit = m.get("witnesses")
        if isinstance(wit, Mapping):
            for wkey in wit:
                manifest_witness_ids.add(str(wkey))

        for side in ("ours", "reference"):
            for sha in m.get("input_sha256", {}).get(side, []):
                key = (str(sha), side)
                if key in seen_inputs:
                    continue
                seen_inputs.add(key)
                inputs_entries.append(
                    {
                        "sha256": str(sha),
                        "side": side,
                        "dtype": None,
                        "shape": None,
                        "declared_span": None,
                        **_member_status_fields(store, "inputs", str(sha), member_status_overrides),
                    }
                )
        for arr_side_key in ("ours_arrays", "reference_arrays"):
            side_label = "ours" if arr_side_key == "ours_arrays" else "reference"
            side_map = m.get(arr_side_key) or {}
            for arr_name, meta in sorted(side_map.items()):
                cdig = str(meta.get("canonical_digest", ""))
                akey = (side_label, str(arr_name), cdig)
                if not cdig or akey in seen_arrays:
                    continue
                seen_arrays.add(akey)
                bundle_sha = str(
                    m.get(
                        "ours_bundle_sha256"
                        if arr_side_key == "ours_arrays"
                        else "reference_bundle_sha256"
                    )
                    or ""
                )
                arrays_entries.append(
                    {
                        "side": side_label,
                        "name": str(arr_name),
                        "canonical_digest": cdig,
                        "dtype": meta.get("dtype"),
                        "shape": meta.get("shape"),
                        "bundle_sha256": bundle_sha,
                        **_member_status_fields(
                            store, "arrays", bundle_sha, member_status_overrides
                        ),
                    }
                )

    inputs_entries.sort(key=lambda e: (e["sha256"], e["side"]))
    arrays_entries.sort(key=lambda e: (e["canonical_digest"], e["side"], e["name"]))

    declarations_list: list[dict[str, Any]] = [
        {
            "sha256": decl_sha,
            "role": "graded",
            **_member_status_fields(store, "declarations", decl_sha, member_status_overrides),
        }
    ]
    dual_display = result.get("dual_display_result")
    if isinstance(dual_display, Mapping):
        dual_sha = dual_display.get("declaration_sha256")
        if isinstance(dual_sha, str) and dual_sha and dual_sha != decl_sha:
            declarations_list.append(
                {
                    "sha256": dual_sha,
                    "role": "first_declared",
                    **_member_status_fields(
                        store, "declarations", dual_sha, member_status_overrides
                    ),
                }
            )

    ref_entry = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    ref_dump_sha: str | None = None
    if ref_entry.get("kind") == "sealed_dump":
        raw_dump = str(ref_entry.get("identity", {}).get("dump_sha256", "")).strip().lower()
        ref_dump_sha = raw_dump or None

    judgement_ids: set[str] = set()
    for u in declaration.get("use", []):
        if isinstance(u, Mapping) and u.get("judgement_id"):
            judgement_ids.add(str(u["judgement_id"]))
    for t in declaration.get("tolerance", []):
        if isinstance(t, Mapping) and t.get("judgement_id"):
            judgement_ids.add(str(t["judgement_id"]))
    for w in declaration.get("waiver", []):
        if isinstance(w, Mapping) and w.get("judgement_id"):
            judgement_ids.add(str(w["judgement_id"]))
    am = declaration.get("amendment")
    if isinstance(am, Mapping) and am.get("judgement_id"):
        judgement_ids.add(str(am["judgement_id"]))

    judgements_entries = (
        [
            {
                "judgement_id": jid,
                "status": "present" if jid in manifest_witness_ids else "absent",
            }
            for jid in sorted(judgement_ids)
        ]
        if judgement_ids
        else [{"status": "absent"}]
    )
    env_blobs_entries = (
        [
            {
                "sha256": sha,
                **_member_status_fields(store, "env_blobs", sha, member_status_overrides),
            }
            for sha in sorted(env_blob_shas)
        ]
        if env_blob_shas
        else [{"status": "absent"}]
    )
    compared_calls_out = (
        compared_calls_entries if compared_calls_entries else [{"status": "absent"}]
    )

    grade_run_id = result.get("grade_run_id") or result.get("grade_inputs", {}).get("grade_run_id")
    grade_runs_entries = (
        [{"run_id": str(grade_run_id), "status": "present"}] if grade_run_id else []
    )

    raw_decl_metrics = result.get("declared_metrics")
    declared_metrics_map = (
        dict(raw_decl_metrics)
        if isinstance(raw_decl_metrics, Mapping)
        else extract_declared_metrics(declaration)
    )
    metric_artifacts_entries: list[dict[str, Any]] = []
    for m_uid in sorted(declared_metrics_map):
        m_info = declared_metrics_map[m_uid]
        if not isinstance(m_info, Mapping):
            continue
        m_sha = str(m_info.get("sha256") or "").strip().lower()
        m_src = str(m_info.get("source") or "").strip()
        if m_src == "file_pinned":
            metric_artifacts_entries.append(
                {
                    "use_id": m_uid,
                    "metric_id": str(m_info.get("metric_id", "")),
                    "source": "file_pinned",
                    "file": str(m_info.get("file", "")),
                    "attr": str(m_info.get("attr", "")),
                    "sha256": m_sha,
                    "kwargs_sha256": str(m_info.get("kwargs_sha256", "")),
                    **_member_status_fields(
                        store, "metric_artifacts", m_sha, member_status_overrides
                    ),
                }
            )
        else:
            art_ep: dict[str, Any] = {
                "use_id": m_uid,
                "metric_id": str(m_info.get("metric_id", "")),
                "source": "entry_point",
                "package": str(m_info.get("package", "")),
                "version": str(m_info.get("version", "")),
                "entry_point": str(m_info.get("entry_point", "")),
                "sha256": m_sha,
                "kwargs_sha256": str(m_info.get("kwargs_sha256", "")),
                "status": "metadata_only",
            }
            if m_info.get("wheel_sha256"):
                art_ep["wheel_sha256"] = str(m_info["wheel_sha256"])
            metric_artifacts_entries.append(art_ep)

    manifest: dict[str, Any] = {
        "schema_version": "parity_bundle.v1",
        "record_id": record_id,
        "declarations": declarations_list,
        "inputs": inputs_entries,
        "arrays": arrays_entries,
        "reference_dump_sha256": ref_dump_sha,
        "sealed_dumps": (
            [
                {
                    "dump_sha256": ref_dump_sha,
                    **_member_status_fields(
                        store, "sealed_dumps", ref_dump_sha, member_status_overrides
                    ),
                }
            ]
            if ref_dump_sha
            else []
        ),
        "evidence_runs": [
            {
                "run_id": r["run_id"],
                "status": "present"
                if r.get("status") not in ("untracked_fixture", "unknown", None, "")
                else "absent",
                "validity_state": r.get("validity_state", "current"),
                "declaration_blob_sha256": r.get("declaration_blob_sha256"),
                "env_blob_sha256": r.get("env_blob_sha256"),
            }
            for r in sorted(result.get("evidence_runs", []), key=lambda x: str(x["run_id"]))
        ],
        "grade_runs": grade_runs_entries,
        "pilot_runs": [],
        "prior_runs": [
            {"run_id": rid} for rid in sorted(declaration.get("parity", {}).get("prior_runs", []))
        ],
        "env_blobs": env_blobs_entries,
        "compared_calls": compared_calls_out,
        "judgements": judgements_entries,
        "ledger_high_water_mark": result.get("grade_inputs", {}).get("ledger_high_water_mark"),
    }
    if metric_artifacts_entries:
        manifest["metric_artifacts"] = metric_artifacts_entries
    effective_store_meta = store_meta if store_meta is not None else result.get("parity_store")
    if isinstance(effective_store_meta, Mapping):
        copied_meta = dict(effective_store_meta)
        if store_meta is None and isinstance(copied_meta.get("path"), str):
            copied_meta["path"] = display_path(copied_meta["path"])
        manifest["parity_store"] = copied_meta
    manifest_bytes = canonical_report_bytes(manifest)
    bundle_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if write:
        store.put_bytes(manifest_bytes)
        bundles_root = (store.root / "bundles").resolve()
        bundle_index = (bundles_root / f"{record_id}.parity.bundle.json").resolve()
        if bundles_root not in bundle_index.parents:
            raise ValueError(f"Bundle index path escapes bundles directory: {record_id!r}")
        atomic_write_bytes(bundle_index, manifest_bytes)
    return bundle_sha, manifest


_VERSIONED_RESULT_RE = re.compile(r"^((.+)\.v\d+)\.parity\.result\.json$")


def _default_report_path(result_path: Path, record_id: str, stem: str | None = None) -> Path:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    parent_dir = result_path.parent.resolve()
    # A versioned result keeps its version, under the name `parity regrade` writes.
    versioned = _VERSIONED_RESULT_RE.match(result_path.name)
    # `.vN` marks a version only after the record id or the declaration's stem.
    name = versioned.group(1) if versioned and versioned.group(2) in (safe_rid, stem) else safe_rid
    target = (parent_dir / f"{name}.parity.report.json").resolve()
    if target.parent != parent_dir:
        raise ValueError(f"Report path escapes result directory: {record_id!r}")
    return target


def _refuse_foreign_report(
    out_p: Path, result_path: Path, record_id: str, result_sha: str, stem: str
) -> str | None:
    """Refuse to replace a file that is not the report of this result.

    A report of the same result is rebuilt. So is the report of a result that was graded again in
    place, when it has the name this result gives and no other result file holds what it reported;
    the returned line says so.
    """
    if not out_p.exists():
        return None
    advice = "Name another file with --out, or move the existing one away first."
    try:
        old = json.loads(out_p.read_text(encoding="utf-8"))
        old_rid, old_sha = str(old["record_id"]), str(old["result_sha256"])
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise ParityReportVerifyError(
            f"Refusing to overwrite {out_p}: it is not a parity report. {advice}"
        ) from exc
    if old_rid != record_id:
        raise ParityReportVerifyError(
            f"Refusing to overwrite {out_p}: it is a report of record {old_rid!r}. {advice}"
        )
    if old_sha == result_sha:
        return None
    for folder in dict.fromkeys((out_p.parent, result_path.parent)):
        for other in sorted(folder.glob("*.parity.result.json")):
            if other != result_path and hashlib.sha256(other.read_bytes()).hexdigest() == old_sha:
                raise ParityReportVerifyError(
                    f"Refusing to overwrite {out_p}: it is the report of {other}. {advice}"
                )
    own_stem = result_path.name.removesuffix(".parity.result.json")
    if out_p not in (
        _default_report_path(result_path, record_id, stem),
        result_path.parent / f"{own_stem}.parity.report.json",
    ):
        raise ParityReportVerifyError(
            f"Refusing to overwrite {out_p}: it reports another result (sha256 {old_sha[:12]}) than "
            f"{result_path}. {advice}"
        )
    return (
        f"note: replaced {out_p}, the report of an earlier result (sha256 {old_sha[:12]}) that "
        "no result file beside it holds any more."
    )


def _default_decl_path(result_path: Path) -> Path:
    name = result_path.name
    if name.endswith(".parity.result.json"):
        stem = name[: -len(".parity.result.json")]
        candidate = result_path.parent / f"{stem}.parity.bth.toml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Cannot locate companion *.parity.bth.toml for {result_path}; pass decl_path explicitly"
    )


def _runner_versions(store: ParityStore, result: Mapping[str, Any]) -> list[str]:
    """Versions of the standalone runner behind the evidence runs of *result*.

    Ingest keeps the runner's own version in each cell's ``adapter``.
    """
    run_ids = {
        str(r.get("run_id"))
        for r in result.get("evidence_runs") or ()
        if isinstance(r, Mapping) and r.get("run_id")
    }
    versions: set[str] = set()
    for evidence in load_cell_evidence_for_record(store, str(result.get("record_id") or "")):
        adapter = evidence.get("adapter")
        if (
            str(evidence.get("run_id")) in run_ids
            and isinstance(adapter, Mapping)
            and adapter.get("name") == RUNNER_ADAPTER_NAME
            and adapter.get("version")
        ):
            versions.add(str(adapter["version"]))
    return sorted(versions)


def _wants_the_result(decl_path: Path) -> str:
    """What to say when the declaration was given in place of the result."""
    from bathos.parity.record_config import discover_record_results

    decl = shlex.quote(str(decl_path))
    found = discover_record_results(decl_path)
    what_to_do = (
        f"run `bth parity report build {shlex.quote(str(found[-1][1]))} --decl-path {decl}`"
        if found
        else f"there is none beside it yet, so grade first with `bth parity grade {decl}`"
    )
    return (
        f"{decl_path} is a declaration, and a report is built from a result file "
        f"(*.parity.result.json): {what_to_do}"
    )


def build_parity_report(
    result_path: Path | str,
    *,
    decl_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    evidence_run_ids: Sequence[str] | None = None,
    cell_runs: Mapping[str, Sequence[str]] | None = None,
    overlay_hooks: Sequence[CellOverlayHook] = (),
    output_path: Path | str | None = None,
    optional_sections: Mapping[str, Any] | None = None,
    write: bool = True,
    pinned_store_meta: Mapping[str, str] | None = None,
    on_verified: Callable[[str | None, Sequence[Mapping[str, Any]]], None] | None = None,
    portable_context: Any = None,
    withheld_shas: Sequence[str] | frozenset[str] | None = None,
    member_status_overrides: Mapping[Any, Mapping[str, Any]] | None = None,
    pinned_headline: bool | None = None,
    pinned_report: Mapping[str, Any] | None = None,
    write_bundle: bool | None = None,
) -> BuildReportResult:
    """Build T2 report JSON (`parity_report.v1`), T3 manifest, and T0/T1 badge.

    `pinned_store_meta` is used only by `verify_parity_report`: it pins the recorded store path and layer
    so that the rebuilt report is compared on content, with the store as an environment difference.
    `write_bundle` (default: as `write`) is off for a caller that publishes the T3 manifest itself
    once it accepts the report.
    """
    rpath = Path(result_path).resolve()
    if rpath.suffix == ".toml":
        raise ParityReportVerifyError(_wants_the_result(rpath))
    res_bytes = rpath.read_bytes()
    result = json.loads(res_bytes.decode("utf-8"))
    result_sha = hashlib.sha256(res_bytes).hexdigest()
    missing_rev11 = revision11_missing_fields(result)
    if missing_rev11:
        raise ParityReportVerifyError(
            f"Result lacks the revision 11 fields {missing_rev11}: it was recorded before they existed, and "
            "the spec gives no migration rule. Regenerate the result with `bth parity regrade`; no report is "
            "built from it."
        )

    dpath = Path(decl_path).resolve() if decl_path is not None else _default_decl_path(rpath)
    raw_decl, declaration = load_parsed_declaration(dpath)
    decl_sha = hashlib.sha256(raw_decl).hexdigest()
    decl_rid = str(declaration.get("parity", {}).get("record_id", ""))
    res_rid = str(result.get("record_id", ""))
    if res_rid != decl_rid:
        raise ValueError(
            f"Result record_id {res_rid!r} does not match declaration record_id {decl_rid!r}"
        )
    if str(result.get("record_sha256", "")) != decl_sha:
        raise ValueError(
            f"Result record_sha256 {result.get('record_sha256')!r} does not match declaration sha256 {decl_sha!r}"
        )

    if portable_context is None:
        from bathos.parity.portable import imported_replay_context

        found_store, _ = require_parity_store(
            explicit=parity_store, start_dir=resolve_start_dir(dpath)
        )
        portable_context = imported_replay_context(rpath, found_store.root)

    # B2: Refuse forged/stale result.json by replaying deterministic verification before building T2/T3
    replay = grade_parity_record(
        dpath,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        mode_state_dir=mode_state_dir,
        evidence_run_ids=evidence_run_ids,
        cell_runs=cell_runs,
        output_path=rpath,
        verify=True,
        track_run=False,
        overlay_hooks=overlay_hooks,
        portable_context=portable_context,
        withheld_shas=withheld_shas,
    )
    if on_verified is not None:
        on_verified(replay.environment_note, list(replay.environment_differs))

    store, store_res = require_parity_store(
        explicit=parity_store, start_dir=resolve_start_dir(dpath)
    )
    store_meta = (
        dict(pinned_store_meta)
        if pinned_store_meta is not None
        else {"path": display_path(str(store.root)), "layer": store_res.source}
    )
    # Published below, once the report is accepted: a refused build writes nothing into the store.
    bundle_sha, _ = build_t3_bundle_manifest(
        result=result,
        declaration=declaration,
        store=store,
        store_meta=store_meta,
        write=False,
        member_status_overrides=member_status_overrides,
    )

    parity_sec = declaration.get("parity", {})
    impl_sec = declaration.get("implementation", {})
    weights_sec = impl_sec.get("weights")
    weights_attested_only = False
    weights_status: str | None = None
    implementation_weights: dict[str, Any] | None = None
    if "weights" in impl_sec and weights_sec is not None:
        if not isinstance(weights_sec, Mapping):
            raise ParityReportVerifyError("[implementation.weights] must be a table")
        raw_status = weights_sec.get("source_checkpoint_status")
        if (
            not isinstance(raw_status, str)
            or raw_status not in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE
        ):
            raise ParityReportVerifyError(
                f"[implementation.weights].source_checkpoint_status invalid: {raw_status!r} "
                f"(expected one of {sorted(WEIGHTS_CHECKPOINT_STATUSES_GRADABLE)})"
            )
        weights_status = raw_status
        weights_attested_only = raw_status.startswith("attested_only")
        res_weights = result.get("implementation_weights")
        if isinstance(res_weights, Mapping):
            implementation_weights = dict(res_weights)
        else:
            implementation_weights = {
                "artifact_path": str(weights_sec.get("artifact_path", "")),
                "artifact_sha256": str(weights_sec.get("artifact_sha256", "")),
                "source_checkpoint_status": raw_status,
            }
            if weights_sec.get("hf_repo") is not None:
                implementation_weights["hf_repo"] = str(weights_sec["hf_repo"])
            if weights_sec.get("hf_revision") is not None:
                implementation_weights["hf_revision"] = str(weights_sec["hf_revision"])

    ev_runs = list(result.get("evidence_runs", []))
    dirty_run_ids = sorted(
        {
            str(r["run_id"])
            for r in ev_runs
            if isinstance(r, Mapping) and r.get("run_id") and evidence_run_counts_as_dirty(r)
        }
    )
    has_dirty_evidence_run = bool(result.get("has_dirty_evidence_run")) or bool(dirty_run_ids)

    superseded_ids = result.get("superseded_run_ids")
    superseded_runs_count = (
        len(superseded_ids)
        if isinstance(superseded_ids, Sequence) and not isinstance(superseded_ids, (str, bytes))
        else int(result.get("cell_counts", {}).get("superseded_runs") or 0)
    )
    is_legacy = bool(result.get("legacy") or parity_sec.get("legacy"))
    tolerances = declaration.get("tolerance", [])
    has_owner_stated_tol = any(t.get("basis") == "owner_stated" for t in tolerances)
    raw_impl_rev = str(
        result.get("grade_inputs", {}).get("target_revisions", {}).get("implementation", "0" * 40)
    )
    impl_rev_block = implementation_revision_block(result)
    impl_rev = raw_impl_rev if impl_rev_block is None else measured_revision_token(impl_rev_block)

    opt = dict(optional_sections or {})
    cells_sorted = sorted(result.get("cells", []), key=lambda c: str(c["cell_id"]))
    evaluated_cells = [c for c in cells_sorted if c.get("evidence_level") not in (None, "none")]
    if evaluated_cells and all(c.get("evidence_level") == "reexecuted" for c in evaluated_cells):
        evidence_level = "reexecuted"
    elif evaluated_cells:
        evidence_level = "self_reported"
    else:
        evidence_level = "none"
    reference_self_reported = any(
        c.get("reference_source") == "evidence_bundle" for c in cells_sorted
    )
    registry_unverified = any(
        "registry_unverified" in (c.get("flags") or ()) for c in cells_sorted
    ) or bool(result.get("grade_inputs", {}).get("registry_unverified"))
    grader_ver = result.get("grader_version")
    if not isinstance(grader_ver, str) or not grader_ver.strip():
        raise ParityReportVerifyError("Result JSON missing required grader_version")

    chained_base = result.get("grade_inputs", {}).get("chained_base")
    refs_list = [r for r in declaration.get("reference", []) if isinstance(r, Mapping)]
    in_house_only = bool(refs_list) and all(r.get("in_house") is True for r in refs_list)
    base_stamps: list[dict[str, Any]] = []
    chained_lineage = _build_chained_lineage(
        declaration, store, result=result, base_stamps=base_stamps
    )
    # A report built before this key existed is rebuilt without it, so that it still verifies.
    if pinned_report is not None and BASE_GRADERS_KEY not in pinned_report:
        base_stamps = []
    discrepancies_t2 = (
        opt["discrepancies"]
        if "discrepancies" in opt
        else _build_discrepancies_section(result=result, store=store)
    )
    staleness_t2 = (
        opt["staleness"]
        if "staleness" in opt
        else build_staleness_report_section(result=result, declaration=declaration, store=store)
    )
    components_t2 = list(result.get("components", [])) or [
        {"id": "model", "parent": "", "kind": "model"}
    ]
    consistency_flags_t2 = list(result.get("consistency_flags") or [])
    first_divergence_t2: Any = (
        "not computed" if result.get("first_divergence") is None else result["first_divergence"]
    )
    component_details_t2 = _build_component_details(
        components=components_t2,
        cells=cells_sorted,
        consistency_flags=consistency_flags_t2,
        first_divergence=first_divergence_t2,
    )
    shared_stages_t2 = (
        opt["shared_stages"]
        if "shared_stages" in opt
        else evaluate_shared_stages(declaration=declaration, result=result, store=store)
    )
    metric_ledger_t2 = (
        opt["metric_ledger"]
        if "metric_ledger" in opt
        else _build_metric_ledger_section(declaration=declaration, result=result)
    )
    provenance_t2 = (
        opt["provenance"]
        if "provenance" in opt
        else _build_provenance_section(declaration=declaration, result=result)
    )
    audit_t2 = (
        opt["audit"]
        if "audit" in opt
        else _build_audit_section(record_id=str(result["record_id"]), store=store)
    )
    amendments_t2 = (
        opt["amendments"] if "amendments" in opt else _build_amendments_section(result=result)
    )
    input_classes_t2 = (
        opt["input_classes"]
        if "input_classes" in opt
        else _build_input_classes_section(declaration=declaration, cells=cells_sorted)
    )
    # Report body WITHOUT badge (§9.3.3 no hash cycle)
    probe_ver = result.get("probe_contract_version")
    if not isinstance(probe_ver, str) or not probe_ver.strip():
        probe_ver = get_probe_contract_version()
    report_body: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "standard_version": result.get("standard_version", "1.0.0"),
        "probe_contract_version": probe_ver.strip(),
        "record_id": result["record_id"],
        "record_sha256": result["record_sha256"],
        "result_sha256": result_sha,
        "parity_store": store_meta,
        **({"chained_base": chained_base} if isinstance(chained_base, Mapping) else {}),
        **(
            {"headline_counts": dict(result["headline_counts"])}
            if isinstance(result.get("headline_counts"), Mapping)
            else {}
        ),
        **({"chained_lineage": chained_lineage} if chained_lineage else {}),
        **({BASE_GRADERS_KEY: base_stamps} if base_stamps else {}),
        "parity_metadata": {
            "prong": parity_sec.get("prong"),
            "layer_under_test": parity_sec.get("layer_under_test"),
            "instrumentation": parity_sec.get("instrumentation"),
            "mode": parity_sec.get("mode"),
            "strictness": parity_sec.get("strictness"),
            "badge_min_tier": parity_sec.get("badge_min_tier"),
            "control": bool(parity_sec.get("control", False)),
            "in_house_only": in_house_only,
            "has_owner_stated_tolerance": has_owner_stated_tol,
            "reference_self_reported": reference_self_reported,
            "weights_attested_only": weights_attested_only,
            **({"weights_status": weights_status} if weights_status is not None else {}),
            "has_dirty_evidence_run": has_dirty_evidence_run,
            "dirty_evidence_run_ids": dirty_run_ids,
            **(
                {"superseded_runs_count": superseded_runs_count}
                if superseded_runs_count > 0
                else {}
            ),
            **({"legacy": True} if is_legacy else {}),
            **({"registry_unverified": True} if registry_unverified else {}),
            **({"self_attested_ordering": True} if result.get("self_attested_ordering") else {}),
        },
        **(
            {
                "what_this_run_can_and_cannot_establish": dict(
                    result["what_this_run_can_and_cannot_establish"]
                )
            }
            if isinstance(result.get("what_this_run_can_and_cannot_establish"), Mapping)
            else {}
        ),
        **(
            {"implementation_weights": implementation_weights}
            if implementation_weights is not None
            else {}
        ),
        **({"implementation_revision": dict(impl_rev_block)} if impl_rev_block is not None else {}),
        "tool": {
            "name": impl_sec.get("name"),
            "repo": impl_sec.get("repo"),
            "revision": impl_rev,
            "licence": impl_sec.get("licence"),
            "third_party": bool(impl_sec.get("third_party", False)),
        },
        "references": list(declaration.get("reference", [])),
        **(
            {"reference_set": dict(declaration["reference_set"])}
            if isinstance(declaration.get("reference_set"), Mapping)
            else {}
        ),
        "environment": {
            "pool_critical": list(declaration.get("environment", {}).get("pool_critical", [])),
            "frameworks": dict(declaration.get("environment", {}).get("frameworks", {})),
            "evidence_runs": ev_runs,
        },
        "uses": list(declaration.get("use", [])),
        **(
            {"declared_metrics": dict(result["declared_metrics"])}
            if isinstance(result.get("declared_metrics"), Mapping) and result["declared_metrics"]
            else {}
        ),
        "tolerances": list(tolerances),
        "waivers": list(declaration.get("waiver", [])),
        "components": components_t2,
        "component_details": component_details_t2,
        "cells": cells_sorted,
        "waived_cells": [c for c in cells_sorted if c.get("verdict") == "waived"],
        "not_covered_cells": [c for c in cells_sorted if c.get("verdict") == "not_covered"],
        "supplementary": list(result.get("supplementary", [])),
        "checks_admissibility": list(result.get("checks_admissibility", [])),
        "consistency_flags": consistency_flags_t2,
        **_control_report_fields(result),
        "first_divergence": first_divergence_t2,
        "shared_stages": shared_stages_t2,
        "metric_ledger": metric_ledger_t2,
        "discrepancies": discrepancies_t2,
        "staleness": staleness_t2,
        "amendments": amendments_t2,
        "audit": audit_t2,
        "provenance": provenance_t2,
        "input_classes": input_classes_t2,
        "cell_counts": result["cell_counts"],
        "clauses": result["clauses"],
        **(
            {"attribution": result["attribution"]}
            if isinstance(result.get("attribution"), Mapping)
            else {}
        ),
        **(
            {"discrepancy_adjudications": result["discrepancy_adjudications"]}
            if isinstance(result.get("discrepancy_adjudications"), Mapping)
            else {}
        ),
        "dual_display_result": result.get("dual_display_result"),
        "gates": result["gates"],
        **({BUILD_KEY: dict(result[BUILD_KEY])} if isinstance(result.get(BUILD_KEY), Mapping) else {}),
        "prior_records_on_pair": result["prior_records_on_pair"],
        "evidence_level": evidence_level,
        "bundle_sha256": bundle_sha,
        "generator": {
            "name": "bathos",
            "version": grader_ver,
            "schema": REPORT_SCHEMA_VERSION,
        },
    }
    if result.get("order_unknown"):
        report_body["order_unknown"] = list(result["order_unknown"])

    # `pinned_report` is the report being verified. Who built it is a fact of the build time, so
    # it is carried over. The runner versions are read again from the store, but only for a report
    # that records them: an older report has none.
    if pinned_report is None:
        builder = current_stamp(str(bathos.__version__))
        if builder != stamp_of(result):
            report_body[REPORT_BUILDER_KEY] = builder
    elif REPORT_BUILDER_KEY in pinned_report:
        report_body[REPORT_BUILDER_KEY] = pinned_report[REPORT_BUILDER_KEY]
    if pinned_report is None or RUN_BY_KEY in pinned_report:
        run_by = _runner_versions(store, result)
        if run_by:
            report_body[RUN_BY_KEY] = run_by

    # `pinned_headline=False` rebuilds, for verification, a report made before the headline rule.
    if pinned_headline is not False and pins_headline(report_body):
        report_body["headline"] = record_headline(report_body)

    h2 = hashlib.sha256(canonical_report_bytes(report_body)).hexdigest()
    t1 = render_t1(report_body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(report_body, h1)

    badge_errors = validate_badge(t0, t1, report_body)
    if badge_errors:
        raise BadgeValidationError("; ".join(badge_errors))

    clauses_list = report_body.get("clauses", [])
    checks_pending = (not clauses_list) or any(
        cl["axes"]["assurance"]["value"] == "PROVISIONAL" for cl in clauses_list
    )
    lint_errors = lint_rendered_text(t0, checks_pending=checks_pending) + lint_rendered_text(
        t1, checks_pending=checks_pending
    )
    if lint_errors:
        raise ReportLintError("; ".join(lint_errors))

    full_report = dict(report_body)
    full_report["badge"] = {
        "t0": t0,
        "t1": t1,
        "t1_sha256": h1,
        "t2_sha256": h2,
    }

    out_p = (
        Path(output_path).resolve()
        if output_path is not None
        else _default_report_path(rpath, str(result["record_id"]), declaration_stem(dpath))
    )
    replaced_note = None
    if write:
        replaced_note = _refuse_foreign_report(
            out_p, rpath, res_rid, result_sha, declaration_stem(dpath)
        )
    if write if write_bundle is None else write_bundle:
        build_t3_bundle_manifest(
            result=result,
            declaration=declaration,
            store=store,
            store_meta=store_meta,
            member_status_overrides=member_status_overrides,
        )
    if write:
        atomic_write_bytes(out_p, canonical_report_bytes(full_report))
    return BuildReportResult(
        out_p,
        full_report,
        environment_note=replay.environment_note,
        environment_differs=replay.environment_differs,
        replaced_note=replaced_note,
    )


def verify_report_tier_chain_in_memory(report: Mapping[str, Any]) -> None:
    """Recompute and verify T0 -> T1 -> T2 hash and badge consistency for an in-memory report."""
    std_ver = report.get("standard_version")
    if isinstance(std_ver, str):
        try:
            sv_res = check_schema_version(std_ver)
        except SchemaVersionError as exc:
            raise ParityReportVerifyError(f"REPORT_SCHEMA: {exc}") from exc
        if not sv_res.can_read:
            raise ParityReportVerifyError(
                sv_res.warning or f"Unsupported newer major standard_version {std_ver!r}"
            )
        if sv_res.warning:
            warnings.warn(sv_res.warning, UserWarning, stacklevel=2)
    badge = report.get("badge")
    if not isinstance(badge, Mapping):
        raise ParityReportVerifyError("TIER_LINK_BROKEN:T0 missing or invalid badge object")
    report_body = {k: v for k, v in report.items() if k != "badge"}
    try:
        h2 = hashlib.sha256(canonical_report_bytes(report_body)).hexdigest()
        t1 = render_t1(report_body, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(report_body, h1)
    except (KeyError, TypeError, ValueError) as exc:
        raise ParityReportVerifyError(f"TIER_LINK_BROKEN:T2 malformed report body: {exc}") from exc

    if badge.get("t2_sha256") != h2:
        raise ParityReportVerifyError(
            f"TIER_LINK_BROKEN:T2 t2_sha256 mismatch: stored={badge.get('t2_sha256')!r}, computed={h2!r}"
        )
    if badge.get("t1") != t1:
        raise ParityReportVerifyError("TIER_LINK_BROKEN:T1 rendered T1 badge mismatch")
    if badge.get("t1_sha256") != h1:
        raise ParityReportVerifyError(
            f"TIER_LINK_BROKEN:T1 t1_sha256 mismatch: stored={badge.get('t1_sha256')!r}, computed={h1!r}"
        )
    if badge.get("t0") != t0:
        raise ParityReportVerifyError("TIER_LINK_BROKEN:T0 rendered T0 badge mismatch")
    badge_errs = validate_badge(t0, t1, report_body)
    if badge_errs:
        raise ParityReportVerifyError(f"TIER_LINK_BROKEN:T0 {'; '.join(badge_errs)}")


def _discover_companion_result_path(rpath: Path, report: Mapping[str, Any]) -> Path | None:
    if rpath.name.endswith(".parity.report.json"):
        stem = rpath.name[: -len(".parity.report.json")]
        cand_res = rpath.parent / f"{stem}.parity.result.json"
        if cand_res.is_file():
            return cand_res
    expected_sha = str(report.get("result_sha256", ""))
    expected_rid = str(report.get("record_id", ""))
    id_matches: list[Path] = []
    for cand in sorted(rpath.parent.glob("*.parity.result.json")):
        try:
            raw = cand.read_bytes()
        except OSError:
            continue
        if expected_sha and hashlib.sha256(raw).hexdigest() == expected_sha:
            return cand
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(obj, Mapping) and str(obj.get("record_id", "")) == expected_rid:
            id_matches.append(cand)
    if len(id_matches) == 1:
        return id_matches[0]
    if len(id_matches) > 1:
        raise ParityReportVerifyError(
            f"Multiple *.parity.result.json files in {rpath.parent} match record_id {expected_rid!r}; pass --result-path"
        )
    return None


def _discover_companion_decl_path(
    rpath: Path, res_p: Path | None, report: Mapping[str, Any]
) -> Path | None:
    if rpath.name.endswith(".parity.report.json"):
        stem = rpath.name[: -len(".parity.report.json")]
        cand_decl = rpath.parent / f"{stem}.parity.bth.toml"
        if cand_decl.is_file():
            return cand_decl
    if res_p is not None and res_p.name.endswith(".parity.result.json"):
        res_stem = res_p.name[: -len(".parity.result.json")]
        cand_decl = res_p.parent / f"{res_stem}.parity.bth.toml"
        if cand_decl.is_file():
            return cand_decl
    expected_sha = str(report.get("record_sha256", ""))
    expected_rid = str(report.get("record_id", ""))
    search_dirs: list[Path] = [rpath.parent]
    if res_p is not None and res_p.parent != rpath.parent:
        search_dirs.append(res_p.parent)
    id_matches: list[Path] = []
    for sdir in search_dirs:
        for cand in sorted(sdir.glob("*.parity.bth.toml")):
            try:
                raw = cand.read_bytes()
            except OSError:
                continue
            if expected_sha and hashlib.sha256(raw).hexdigest() == expected_sha:
                return cand
            try:
                obj = tomllib.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError):
                continue
            if (
                isinstance(obj, Mapping)
                and str(obj.get("parity", {}).get("record_id", "")) == expected_rid
            ):
                id_matches.append(cand)
    if len(id_matches) == 1:
        return id_matches[0]
    if len(id_matches) > 1:
        raise ParityReportVerifyError(
            f"Multiple *.parity.bth.toml files match record_id {expected_rid!r}; pass --decl-path"
        )
    return None


def verify_parity_report(
    report_path: Path | str,
    *,
    result_path: Path | str | None = None,
    decl_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    evidence_run_ids: Sequence[str] | None = None,
    cell_runs: Mapping[str, Sequence[str]] | None = None,
    overlay_hooks: Sequence[CellOverlayHook] = (),
    portable_context: Any = None,
) -> dict[str, Any]:
    """Verify full T0 -> T1 -> T2 -> T3 disclosure chain and result/declaration replay."""
    rpath = Path(report_path).resolve()
    if not rpath.is_file():
        raise ParityReportVerifyError(f"Report file not found: {rpath}")
    try:
        report = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityReportVerifyError(f"Malformed report JSON at {rpath}: {exc}") from exc
    if not isinstance(report, Mapping):
        raise ParityReportVerifyError(f"Report JSON at {rpath} must be an object")

    struct_issues = validate_report_structure(report)
    if struct_issues:
        raise ParityReportVerifyError(
            "Report structure validation failed: " + "; ".join(str(i) for i in struct_issues)
        )
    verify_report_tier_chain_in_memory(report)

    res_p: Path | None = (
        Path(result_path).resolve()
        if result_path is not None
        else _discover_companion_result_path(rpath, report)
    )
    dpath: Path | None = (
        Path(decl_path).resolve()
        if decl_path is not None
        else _discover_companion_decl_path(rpath, res_p, report)
    )

    if res_p is None:
        raise ParityReportVerifyError(
            f"Cannot verify report {rpath}: companion *.parity.result.json not found; pass --result-path"
        )
    if dpath is None:
        raise ParityReportVerifyError(
            f"Cannot verify report {rpath}: companion *.parity.bth.toml not found; pass --decl-path"
        )

    store_anchor = resolve_start_dir(dpath if dpath is not None else rpath)
    store, _store_res = require_parity_store(explicit=parity_store, start_dir=store_anchor)
    if portable_context is None:
        from bathos.parity.portable import imported_replay_context

        portable_context = imported_replay_context(res_p, store.root)

    bundle_sha = str(report["bundle_sha256"])
    try:
        bundle_bytes = store.get_bytes(bundle_sha)
        t3_manifest = json.loads(bundle_bytes.decode("utf-8"))
    except (FileNotFoundError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityReportVerifyError(
            f"TIER_LINK_BROKEN:T3 bundle {bundle_sha} missing or corrupt in store {store.root}: {exc}"
        ) from exc
    if not isinstance(t3_manifest, Mapping):
        raise ParityReportVerifyError(
            f"TIER_LINK_BROKEN:T3 bundle {bundle_sha} must be a JSON object"
        )

    portable_withheld_reasons: dict[str, str] = {}
    if portable_context is not None:
        raw_reasons = getattr(portable_context, "withheld_reasons", None)
        if isinstance(raw_reasons, Mapping):
            for k, v in raw_reasons.items():
                if isinstance(k, str) and k.strip():
                    portable_withheld_reasons[k.strip().lower()] = (
                        str(v) if isinstance(v, str) else ""
                    )
        for s in getattr(portable_context, "withheld_shas", ()) or ():
            if isinstance(s, str) and s.strip():
                portable_withheld_reasons.setdefault(s.strip().lower(), "")

    from bathos.parity.portable import (
        imported_withheld_line,
        imported_withheld_reasons,
        not_checked_in_store,
    )

    import_withheld = imported_withheld_reasons(res_p or rpath, store.root)
    present_count = 0
    absent_count = 0
    withheld_shas: set[str] = set()
    withheld_counted_keys: set[tuple[str, str]] = set()
    withheld_details: list[dict[str, Any]] = []
    member_status_overrides: dict[tuple[str, str], dict[str, Any]] = {}
    t3_sections = [
        ("declarations", "sha256"),
        ("inputs", "sha256"),
        ("arrays", "bundle_sha256"),
        ("sealed_dumps", "dump_sha256"),
        ("env_blobs", "sha256"),
    ]
    if "metric_artifacts" in t3_manifest:
        t3_sections.append(("metric_artifacts", "sha256"))
    for section, sha_key in t3_sections:
        entries = t3_manifest.get(section, [])
        if not isinstance(entries, list):
            raise ParityReportVerifyError(
                f"TIER_LINK_BROKEN:T3 manifest {section!r} must be a list"
            )
        for idx, item in enumerate(entries):
            if not isinstance(item, Mapping):
                raise ParityReportVerifyError(
                    f"TIER_LINK_BROKEN:T3 manifest {section}[{idx}] must be an object"
                )
            status = item.get("status")
            member_sha = item.get(sha_key)
            norm_sha = (
                member_sha.strip().lower()
                if isinstance(member_sha, str) and member_sha.strip()
                else ""
            )
            canon_dig = (
                str(item.get("canonical_digest", "")).strip().lower()
                if section == "arrays" and isinstance(item.get("canonical_digest"), str)
                else ""
            )
            if (
                section == "metric_artifacts"
                and norm_sha
                and (status == "withheld" or norm_sha in portable_withheld_reasons)
            ):
                raise ParityReportVerifyError(
                    f"METRIC_ARTIFACT_WITHHELD: cannot withhold active metric_artifacts member {norm_sha}"
                )
            if status == "absent":
                absent_count += 1
            elif status == "metadata_only" and section == "metric_artifacts":
                continue
            elif status == "withheld":
                if not norm_sha:
                    raise ParityReportVerifyError(
                        f"TIER_LINK_BROKEN:T3 manifest {section}[{idx}] withheld entry missing {sha_key}"
                    )
                reason = item.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise ParityReportVerifyError(
                        f"TIER_LINK_BROKEN:T3 withheld member {section}[{idx}] ({norm_sha}) missing non-empty reason"
                    )
                withheld_shas.add(norm_sha)
                if canon_dig:
                    withheld_shas.add(canon_dig)
                if (section, norm_sha) not in withheld_counted_keys:
                    withheld_counted_keys.add((section, norm_sha))
                    withheld_details.append(
                        {"section": section, "sha256": norm_sha, "reason": reason.strip()}
                    )
                member_status_overrides[(section, norm_sha)] = {
                    "status": "withheld",
                    "reason": reason,
                }
            elif status == "present":
                if not norm_sha:
                    raise ParityReportVerifyError(
                        f"TIER_LINK_BROKEN:T3 manifest {section}[{idx}] missing {sha_key}"
                    )
                matched_reason: str | None = None
                if norm_sha in portable_withheld_reasons:
                    matched_reason = portable_withheld_reasons[norm_sha]
                elif canon_dig and canon_dig in portable_withheld_reasons:
                    matched_reason = portable_withheld_reasons[canon_dig]
                if matched_reason is not None:
                    if not matched_reason.strip():
                        raise ParityReportVerifyError(
                            f"TIER_LINK_BROKEN:T3 withheld member {section}[{idx}] ({norm_sha}) missing non-empty reason"
                        )
                    withheld_shas.add(norm_sha)
                    if canon_dig:
                        withheld_shas.add(canon_dig)
                    if (section, norm_sha) not in withheld_counted_keys:
                        withheld_counted_keys.add((section, norm_sha))
                        withheld_details.append(
                            {
                                "section": section,
                                "sha256": norm_sha,
                                "reason": matched_reason.strip(),
                            }
                        )
                    member_status_overrides[(section, norm_sha)] = {"status": "present"}
                else:
                    try:
                        store.get_bytes(norm_sha)
                    except (FileNotFoundError, ValueError) as exc:
                        # As grade --verify does: an import may lack a member its exporter
                        # withheld. The replay below still needs every array.
                        why = (
                            import_withheld.get(norm_sha)
                            if section == "inputs" and isinstance(exc, FileNotFoundError)
                            else None
                        )
                        if why is None:
                            named = imported_withheld_line(res_p or rpath, store.root)
                            raise ParityReportVerifyError(
                                f"TIER_LINK_BROKEN:T3 present member {section}[{idx}] ({norm_sha}) missing or corrupt: {exc}"
                                + (f"\n{named}" if named else "")
                            ) from exc
                        if (section, norm_sha) not in withheld_counted_keys:
                            withheld_counted_keys.add((section, norm_sha))
                            withheld_details.append(
                                {"section": section, "sha256": norm_sha, "reason": why}
                            )
                        member_status_overrides[(section, norm_sha)] = {"status": "present"}
                    else:
                        present_count += 1
            else:
                raise ParityReportVerifyError(
                    f"TIER_LINK_BROKEN:T3 manifest {section}[{idx}] has invalid status {status!r}"
                )

    result_verified = False
    environment_differs: list[dict[str, Any]] = []
    skipped_cells: list[str] = []
    if res_p is not None and dpath is not None:
        if not res_p.is_file():
            raise ParityReportVerifyError(f"Result file not found: {res_p}")
        res_bytes = res_p.read_bytes()
        actual_res_sha = hashlib.sha256(res_bytes).hexdigest()
        if actual_res_sha != report.get("result_sha256"):
            raise ParityReportVerifyError(
                f"TIER_LINK_BROKEN:T2 result_sha256 mismatch: report={report.get('result_sha256')!r}, actual={actual_res_sha!r}"
            )
        replay = grade_parity_record(
            dpath,
            parity_store=parity_store,
            catalog_dir=catalog_dir,
            mode_state_dir=mode_state_dir,
            evidence_run_ids=evidence_run_ids,
            cell_runs=cell_runs,
            output_path=res_p,
            verify=True,
            track_run=False,
            overlay_hooks=overlay_hooks,
            portable_context=portable_context,
            withheld_shas=sorted(withheld_shas),
        )
        skipped_cells = list(replay.skipped_cells)
        environment_differs.extend(replay.environment_differs)
        # Store path and layer are environment (spec §9.3.3), the same ENVIRONMENT_STORE_KEYS grade verify
        # strips. Any other parity_store key is content: it is refused here, not passed through the rebuild.
        recorded_store = report.get("parity_store")
        if not isinstance(recorded_store, Mapping):
            raise ParityReportVerifyError("TIER_LINK_BROKEN:T2 report has no parity_store object")
        recorded_env, recorded_content = split_store_environment(recorded_store)
        if recorded_content:
            raise ParityReportVerifyError(
                "TIER_LINK_BROKEN:T2 report parity_store has content keys outside the environment fields "
                f"{list(ENVIRONMENT_STORE_KEYS)}: {sorted(recorded_content)}"
            )
        local_store = {"path": display_path(str(store.root)), "layer": _store_res.source}
        listed = {d["field"]: d for d in environment_differs}
        for key in ENVIRONMENT_STORE_KEYS:
            recorded_value = recorded_env.get(key)
            if recorded_value == local_store[key]:
                continue
            grade_entry = listed.get(f"parity_store.{key}")
            if grade_entry is not None and grade_entry["recorded"] == recorded_value:
                continue  # the result already lists this difference with the same recorded value
            environment_differs.append(
                {
                    "field": f"report.parity_store.{key}",
                    "replay": local_store[key],
                    "recorded": recorded_value,
                }
            )
        result_obj = json.loads(res_bytes.decode("utf-8"))
        _raw_decl, decl_obj = load_parsed_declaration(dpath)
        recomputed_bundle_sha, _ = build_t3_bundle_manifest(
            result=result_obj,
            declaration=decl_obj,
            store=store,
            store_meta=report.get("parity_store")
            if isinstance(report.get("parity_store"), Mapping)
            else None,
            write=False,
            member_status_overrides=member_status_overrides or None,
        )
        if recomputed_bundle_sha != bundle_sha:
            raise ParityReportVerifyError(
                f"TIER_LINK_BROKEN:T3 bundle_sha256 mismatch: stored={bundle_sha!r}, recomputed={recomputed_bundle_sha!r}"
            )

        rebuild_opt = {"audit": _replay_audit_section(report, store)}
        try:
            _rebuilt_path, rebuilt_report = build_parity_report(
                res_p,
                decl_path=dpath,
                parity_store=parity_store,
                catalog_dir=catalog_dir,
                mode_state_dir=mode_state_dir,
                evidence_run_ids=evidence_run_ids,
                cell_runs=cell_runs,
                overlay_hooks=overlay_hooks,
                optional_sections=rebuild_opt,
                write=False,
                pinned_store_meta=recorded_env,
                pinned_headline="headline" in report,
                pinned_report=report,
                portable_context=portable_context,
                withheld_shas=sorted(withheld_shas),
                member_status_overrides=member_status_overrides or None,
            )
        except (BadgeValidationError, ReportLintError, ValueError) as exc:
            raise ParityReportVerifyError(
                f"TIER_LINK_BROKEN:T2 failed to rebuild report for verification: {exc}"
            ) from exc

        if canonical_report_bytes(report) != canonical_report_bytes(rebuilt_report):
            diff_keys = sorted(
                k
                for k in set(report.keys()) | set(rebuilt_report.keys())
                if report.get(k) != rebuilt_report.get(k)
            )
            raise ParityReportVerifyError(
                f"TIER_LINK_BROKEN:T2 report body mismatch against rebuilt report (differing keys: {diff_keys})"
            )
        result_verified = True

    return {
        "verified": True,
        "record_id": str(report["record_id"]),
        "report_path": str(rpath),
        "t0_verified": True,
        "t1_sha256": str(report["badge"]["t1_sha256"]),
        "t2_sha256": str(report["badge"]["t2_sha256"]),
        "bundle_sha256": bundle_sha,
        "present_members": present_count,
        "absent_members": absent_count,
        "withheld_members": len(withheld_counted_keys),
        "withheld_details": withheld_details,
        # By the result, which is what was replayed: the report may be kept elsewhere.
        **(
            {"not_checked": gaps}
            if (gaps := not_checked_in_store(res_p or rpath, store.root))
            else {}
        ),
        "skipped_cells": skipped_cells,
        "result_verified": result_verified,
        "environment_differs": environment_differs,
        "environment_note": environment_note(environment_differs) if environment_differs else None,
        **({"audit_note": note} if (note := _current_audit_note(report, store)) else {}),
        **(
            {"not_established": short}
            if (short := not_established_note(report, report_path=rpath))
            else {}
        ),
    }


def _md_cell(val: Any) -> str:
    return str(val).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _impl_rev_from_result(res_obj: Mapping[str, Any] | None) -> str | None:
    if not isinstance(res_obj, Mapping):
        return None
    block = implementation_revision_block(res_obj)
    if block is not None:
        # A dirty tree's base commit does not identify its code, so it takes part in no comparison.
        if block.get("status") not in ("observed", "stated"):
            return None
        return str(block["commit"])
    gi = res_obj.get("grade_inputs")
    if not isinstance(gi, Mapping):
        return None
    trevs = gi.get("target_revisions")
    if not isinstance(trevs, Mapping):
        return None
    rev = trevs.get("implementation")
    return str(rev).strip() if isinstance(rev, str) and rev.strip() else None


def _lineage_revision(impl_sec: Mapping[str, Any], res_obj: Mapping[str, Any] | None) -> str | None:
    """A measured revision, when the result records one, outranks the declared one."""
    if res_obj is not None and implementation_revision_block(res_obj) is not None:
        return _impl_rev_from_result(res_obj)
    return str(impl_sec.get("revision") or "").strip() or _impl_rev_from_result(res_obj)


def _build_chained_lineage(
    declaration: Mapping[str, Any],
    store: ParityStore,
    *,
    result: Mapping[str, Any] | None = None,
    base_stamps: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build transitive ``chained_record`` lineage hops with repo/commit agreement notes (T2)."""
    if not declaration.get("reference"):
        return []
    lineage: list[dict[str, Any]] = []
    cur_decl: Mapping[str, Any] | None = declaration
    cur_res: Mapping[str, Any] | None = result
    seen: set[tuple[str, str]] = set()
    env_cache: dict[Any, Any] = {}
    while cur_decl is not None and cur_decl.get("reference"):
        cur_ref = resolve_authoritative_reference(cur_decl)
        if cur_ref.get("kind") != "chained_record":
            break
        ident = cur_ref.get("identity")
        if not isinstance(ident, Mapping):
            break
        base_rec_str = str(ident.get("base_record", "")).strip()
        base_res_sha = str(ident.get("base_result_sha256", "")).strip().lower()
        try:
            base_id, base_sha12 = parse_base_record_ref(base_rec_str)
        except ValueError:
            lineage.append(
                {
                    "base_record": base_rec_str,
                    "base_result_sha256": base_res_sha or None,
                    "status": "unresolved",
                    "repo_commit_agreement": "unknown",
                    "note": "malformed base_record reference",
                }
            )
            break
        visit_key = (base_id, base_res_sha or base_sha12)
        if visit_key in seen:
            lineage.append(
                {
                    "base_record": base_rec_str,
                    "base_result_sha256": base_res_sha or None,
                    "status": "cycle",
                    "repo_commit_agreement": "unknown",
                    "note": "cycle halted during lineage walk",
                }
            )
            break
        seen.add(visit_key)
        res_info = resolve_chained_base_result(cur_ref, store.root, env_cache)
        status = str(res_info.get("status", "unresolved"))
        base_res_obj = res_info.get("result")
        if base_stamps is not None and status == "ok" and isinstance(base_res_obj, Mapping):
            stamp = stamp_of(base_res_obj)
            if stamp is not None:
                base_stamps.append({"record_id": base_id, "grader": stamp})
        base_axes = (
            extract_chained_base_axes(base_res_obj)
            if status == "ok" and isinstance(base_res_obj, Mapping)
            else None
        )
        if base_axes is not None:
            # Lineage holds the five axes only; a report rebuilt for verification must match.
            for key in BASE_HEADLINE_KEYS:
                base_axes.pop(key, None)
        base_decl = _load_declaration_blob_by_prefix(store, base_id, base_sha12)
        raw_cur_impl = cur_decl.get("implementation")
        cur_impl: Mapping[str, Any] = raw_cur_impl if isinstance(raw_cur_impl, Mapping) else {}
        raw_base_impl = base_decl.get("implementation") if isinstance(base_decl, Mapping) else None
        base_impl: Mapping[str, Any] = raw_base_impl if isinstance(raw_base_impl, Mapping) else {}
        cur_repo = str(cur_impl.get("repo") or "").strip() or None
        cur_rev = _lineage_revision(cur_impl, cur_res)
        base_repo = str(base_impl.get("repo") or "").strip() or None
        base_res_map = base_res_obj if isinstance(base_res_obj, Mapping) else None
        base_rev = _lineage_revision(base_impl, base_res_map)
        if cur_repo and base_repo and cur_rev and base_rev:
            if cur_repo == base_repo and cur_rev == base_rev:
                agr = "agree"
                note = "repo and implementation revision match base record"
            else:
                agr = "differs"
                note = f"repo/revision differs ({cur_repo}@{cur_rev} vs {base_repo}@{base_rev})"
        else:
            agr = "unknown"
            note = (
                "base declaration metadata unavailable in store"
                if base_decl is None
                else "repo/revision not fully pinned"
            )
        hop: dict[str, Any] = {
            "base_record": base_rec_str,
            "base_result_sha256": base_res_sha or None,
            "status": status,
            "declared_repo": cur_repo,
            "declared_revision": cur_rev,
            "base_repo": base_repo,
            "base_revision": base_rev,
            "repo_commit_agreement": agr,
            "note": note,
        }
        if base_axes is not None:
            hop["effective_axes"] = base_axes
        lineage.append(hop)
        cur_decl = base_decl
        cur_res = base_res_map
    return lineage


def _build_discrepancies_section(
    *,
    result: Mapping[str, Any],
    store: ParityStore,
) -> dict[str, Any]:
    """Build structured T2 ``discrepancies`` payload from graded result and CAS register."""
    grade_inputs = (
        result.get("grade_inputs", {}) if isinstance(result.get("grade_inputs"), Mapping) else {}
    )
    raw_disc_sha = grade_inputs.get("discrepancies_sha256")
    disc_sha = (
        str(raw_disc_sha).strip().lower()
        if isinstance(raw_disc_sha, str) and raw_disc_sha.strip()
        else None
    )
    disc_doc: Mapping[str, Any] | None = None
    if disc_sha and store.has(disc_sha):
        try:
            disc_doc = parse_discrepancies_toml(store.get_bytes(disc_sha))
        except Exception:
            disc_doc = None

    jmark = grade_inputs.get("judgement_high_water_mark")
    jmark_str = str(jmark).strip() if isinstance(jmark, str) and jmark.strip() else None
    cells = [c for c in result.get("cells", []) if isinstance(c, Mapping)]
    counts = result.get("cell_counts", {}) if isinstance(result.get("cell_counts"), Mapping) else {}

    cells_by_did: dict[str, list[Mapping[str, Any]]] = {}
    bug_compat_notes: list[dict[str, Any]] = []
    for c in cells:
        for did in c.get("discrepancy_ids", []) or []:
            cells_by_did.setdefault(str(did), []).append(c)
        if c.get("reproduces_defect"):
            rep_id = str(c["reproduces_defect"])
            bug_compat_notes.append(
                {
                    "cell_id": str(c.get("cell_id", "")),
                    "discrepancy_id": rep_id,
                    "note": f"reproduces reference defect {rep_id}",
                }
            )

    entries_out: list[dict[str, Any]] = []
    raw_entries = disc_doc.get("discrepancy", []) if isinstance(disc_doc, Mapping) else []
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            continue
        eid = str(entry.get("id", "")).strip()
        eff = entry.get("effect")
        measured = eff.get("measured") if isinstance(eff, Mapping) else entry.get("measured")
        linked = cells_by_did.get(eid, [])
        judge_actor: Any = None
        jid = (
            str(entry.get("judgement_id", "")).strip()
            if isinstance(entry.get("judgement_id"), str)
            else ""
        )
        if jid:
            try:
                j_obj = load_judgement(store.root, jid, up_to=jmark_str)
                judge_actor = j_obj.actor.to_dict()
            except (JudgementError, OSError, ValueError):
                judge_actor = None
        ent_out: dict[str, Any] = {
            "id": eid,
            "kind": entry.get("kind"),
            "we_follow": entry.get("we_follow"),
            "measured": measured,
            **({"not_measured_note": "effect not measured"} if measured is False else {}),
            **({"reason": entry.get("reason")} if entry.get("reason") is not None else {}),
            **(
                {"format_citation": entry.get("format_citation")}
                if entry.get("format_citation") is not None
                else {}
            ),
            **({"judgement_id": jid} if jid else {}),
            **({"judge_actor": judge_actor} if judge_actor is not None else {}),
            **(
                {"known_from": dict(entry["known_from"])}
                if isinstance(entry.get("known_from"), Mapping)
                else {}
            ),
            "linked_cell_ids": [str(c.get("cell_id", "")) for c in linked],
            "cell_verdicts": {str(c.get("cell_id", "")): c.get("verdict") for c in linked},
        }
        entries_out.append(ent_out)

    cats = counts.get("deviations_by_category")
    if isinstance(cats, Mapping):
        by_cat: dict[str, int] = {
            "defect": int(cats.get("defect") or 0),
            "policy": int(cats.get("policy") or 0),
        }
        if int(cats.get("mixed") or 0) > 0:
            by_cat["mixed"] = int(cats.get("mixed") or 0)
    else:
        by_cat = {"defect": 0, "policy": 0}
    return {
        "discrepancies_sha256": disc_sha,
        "entries": entries_out,
        "bug_compatible_notes": bug_compat_notes,
        "summary": {
            "total_entries": len(entries_out),
            "declared_deviations": int(counts.get("declared_deviations") or 0),
            "by_category": by_cat,
            "inputs_affected": counts.get("deviation_inputs_affected"),
            "inputs_total": counts.get("deviation_inputs_total"),
        },
    }


def _build_component_details(
    *,
    components: Sequence[Mapping[str, Any]],
    cells: Sequence[Mapping[str, Any]],
    consistency_flags: Sequence[Mapping[str, Any]],
    first_divergence: Any,
) -> list[dict[str, Any]]:
    """Build deterministic per-component summary rows for T2 and renderers (§9.2, WP30b)."""
    verdict_order = (
        "pass",
        "fail",
        "not_run",
        "not_covered",
        "waived",
        "inconclusive",
        "contested",
        "declared_deviation",
    )
    first_cid = (
        first_divergence.get("component_id")
        if isinstance(first_divergence, Mapping) and first_divergence.get("status") == "located"
        else None
    )
    details: list[dict[str, Any]] = []
    for comp in components:
        if not isinstance(comp, Mapping):
            continue
        cid = str(comp.get("id", ""))
        comp_cells = [
            c for c in cells if isinstance(c, Mapping) and str(c.get("component_id", "")) == cid
        ]
        vcounts: dict[str, int] = {v: 0 for v in verdict_order}
        max_diffs: list[float] = []
        for c in comp_cells:
            v = str(c.get("verdict", ""))
            vcounts[v] = vcounts.get(v, 0) + 1
            mv = c.get("metric_values")
            if isinstance(mv, Mapping):
                mad = mv.get("max_abs_diff")
                if isinstance(mad, (int, float)) and not isinstance(mad, bool):
                    max_diffs.append(float(mad))
        comp_flags = [
            dict(f)
            for f in consistency_flags
            if isinstance(f, Mapping)
            and (
                str(f.get("component_id", "")) == cid
                or cid in [str(r) for r in (f.get("related_components") or ())]
            )
        ]
        details.append(
            {
                "id": cid,
                "parent": str(comp.get("parent", "")),
                "kind": str(comp.get("kind", "model")),
                "role": str(comp.get("role") or ("composite" if comp.get("children") else "leaf")),
                "order": int(comp.get("order") or 0),
                "children": [str(ch) for ch in (comp.get("children") or ())],
                "cell_count": len(comp_cells),
                "cell_ids": [str(c.get("cell_id", "")) for c in comp_cells],
                "verdict_counts": vcounts,
                "consistency_flags": comp_flags,
                "is_first_divergence": bool(first_cid is not None and cid == first_cid),
                "worst_max_abs_diff": max(max_diffs) if max_diffs else None,
            }
        )
    return details


def _build_metric_ledger_section(
    *,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Any:
    """Build T2 ``metric_ledger`` section from graded precedents and ``[[use]]`` entries."""
    prec = result.get("precedents")
    if not isinstance(prec, Mapping):
        return "not computed"
    prec_uses = prec.get("uses") if isinstance(prec.get("uses"), Mapping) else {}
    uses_out: list[dict[str, Any]] = []
    for use in declaration.get("use", ()) or ():
        if not isinstance(use, Mapping):
            continue
        uid = str(use.get("id", "")).strip()
        if not uid:
            continue
        metric_tbl = use.get("metric") if isinstance(use.get("metric"), Mapping) else {}
        pinfo_raw = prec_uses.get(uid)
        pinfo: Mapping[str, Any] = pinfo_raw if isinstance(pinfo_raw, Mapping) else {}
        uses_out.append(
            {
                "use_id": uid,
                "purpose": str(use.get("purpose", "")),
                "output_type": str(use.get("output_type", "")),
                "parity_kind": str(use.get("parity_kind", "")),
                "metric_id": str(metric_tbl.get("id", "")),
                "metric_impl": str(metric_tbl.get("impl", "")),
                "judgement_id": str(use.get("judgement_id", "")),
                "precedent_valid": pinfo.get("valid"),
                "followed": list(pinfo.get("followed") or ()),
                "followed_resolved": list(pinfo.get("followed_resolved") or ()),
                "followed_unresolved": list(pinfo.get("followed_unresolved") or ()),
                "overturned_citations": list(pinfo.get("overturned_citations") or ()),
                "departure_reason": str(pinfo.get("departure_reason") or ""),
                "reason": str(pinfo.get("reason") or ""),
            }
        )
    return {
        "all_valid": bool(prec.get("all_valid", False)),
        "uses": uses_out,
    }


def _build_provenance_section(
    *,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Any:
    """Build T2 ``provenance`` section using implementer-safe D3 projection (WP22/WP30b)."""
    raw_prov = declaration.get("provenance")
    if not isinstance(raw_prov, Mapping) or not raw_prov:
        return "not computed"
    projected = project_implementer_view(declaration)
    prov = projected.get("provenance")
    if not isinstance(prov, Mapping):
        return "not computed"

    modules_out: list[dict[str, Any]] = []
    raw_mods = prov.get("modules")
    if isinstance(raw_mods, list):
        for entry in raw_mods:
            if isinstance(entry, Mapping):
                modules_out.append(dict(entry))
    elif isinstance(raw_mods, Mapping):
        for mod_name in sorted(raw_mods):
            entry = raw_mods[mod_name]
            if isinstance(entry, Mapping):
                modules_out.append({"module": mod_name, **dict(entry)})
    for key in sorted(prov):
        if key != "modules" and isinstance(prov[key], Mapping):
            modules_out.append({"module": key, **dict(prov[key])})

    res_prov = result.get("provenance")
    level_achieved = (
        str(res_prov.get("level_achieved"))
        if isinstance(res_prov, Mapping) and res_prov.get("level_achieved")
        else "not computed"
    )
    return {
        "clean_room": _is_clean_room_decl(declaration),
        "level_claimed": prov.get("level_claimed"),
        "level_achieved": level_achieved,
        "spec_sha256": list(prov.get("spec_sha256", []))
        if isinstance(prov.get("spec_sha256"), list)
        else [],
        "spec_author": prov.get("spec_author"),
        "deny_policy_sha256": prov.get("deny_policy_sha256"),
        "verifier_only_toml_sha256": prov.get("verifier_only_toml_sha256"),
        "implementer_sessions": (
            list(prov.get("implementer_sessions", []))
            if isinstance(prov.get("implementer_sessions"), list)
            else []
        ),
        "modules": modules_out,
    }


def _audit_bytes_match(data: bytes, sha: str) -> bool:
    """Whether *data* is the audit record named *sha*.

    The store blob hashes to *sha*. The files under ``audits/`` hold the same record with an added
    ``audit_sha256`` key, so they are compared without it. The key itself is never trusted.
    """
    if hashlib.sha256(data).hexdigest() == sha:
        return True
    try:
        obj = json.loads(data.decode("utf-8"))
        if not isinstance(obj, Mapping):
            return False
        body = {k: v for k, v in obj.items() if k != "audit_sha256"}
        return hashlib.sha256((canonical_json(body) + "\n").encode("utf-8")).hexdigest() == sha
    except (UnicodeDecodeError, ValueError, TypeError):
        return False


def load_pinned_audit(
    store: ParityStore, record_id: str, audit_sha: str
) -> tuple[bytes, Mapping[str, Any]]:
    """Return the bytes and content of the stored audit named *audit_sha*; read only.

    An audit is kept as ``audits/<record_id>/<sha>.json`` and as the store blob ``<sha>``; a store
    from before the pointer layout has the blob and one ``audits/<record_id>.json``. Each copy at a
    content-addressed place must match the hash. The single file is replaced by later audits, so one
    that does not match is only another audit.
    """
    seg = validate_safe_store_segment(record_id, "record_id")
    history = store.root / "audits" / seg / f"{audit_sha}.json"
    blob = f"{audit_sha[:2]}/{audit_sha}"
    edited: list[str] = []
    good: bytes | None = None
    try:
        if history.is_file():
            data = history.read_bytes()
            if _audit_bytes_match(data, audit_sha):
                good = data
            else:
                edited.append(str(history))
        try:
            good = store.get_bytes(audit_sha)
        except FileNotFoundError:
            pass
        except ParityBundleIntegrityError:
            edited.append(str(store.root / blob))
        if good is None and not edited:
            single = store.root / "audits" / f"{seg}.json"
            if single.is_file():
                data = single.read_bytes()
                if _audit_bytes_match(data, audit_sha):
                    good = data
    except OSError as exc:
        raise ParityReportVerifyError(
            f"PINNED_AUDIT_UNREADABLE: audit {audit_sha} of record {record_id} cannot be read: {exc}"
        ) from exc
    if edited:
        raise ParityReportVerifyError(
            f"PINNED_AUDIT_EDITED: {', '.join(edited)} no longer matches audit {audit_sha} of record "
            f"{record_id}: the file was changed after it was written. Restore it from a backup; no "
            "report that pins this audit is verified until then."
        )
    obj: Any = None
    if good is not None:
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            obj = json.loads(good.decode("utf-8"))
    if good is None:
        raise ParityReportVerifyError(
            f"PINNED_AUDIT_MISSING: audit {audit_sha} of record {record_id} is not in the store "
            f"{store.root}: neither {history} nor the blob {blob} is there. Restore either file from "
            "a backup. Without it this report cannot be verified; `bth parity report build` makes a "
            "new report that pins the store's current audit."
        )
    if (
        not isinstance(obj, Mapping)
        or obj.get("schema_version") != "parity_audit_record.v1"
        or str(obj.get("record_id", "")) != record_id
    ):
        raise ParityReportVerifyError(
            f"PINNED_AUDIT_EDITED: blob {audit_sha} in {store.root} is not an audit of record "
            f"{record_id}. Restore the audit from a backup."
        )
    return good, obj


def _audit_section(obj: Mapping[str, Any], audit_sha: Any) -> dict[str, Any]:
    return {
        "schema_version": str(obj.get("schema_version")),
        "audit_sha256": audit_sha,
        "ok": bool(obj.get("ok")),
        "exit_code": int(obj.get("exit_code", 0)),
        "declaration_sha256": obj.get("declaration_sha256"),
        "result_sha256": obj.get("result_sha256"),
        "breaks_count": len(obj.get("breaks") or ()),
        "downgrades_count": len(obj.get("downgrades") or ()),
        "absent_member_count": int(obj.get("absent_member_count") or 0),
        "audited_at": obj.get("audited_at"),
    }


def _current_audit_file(store: ParityStore, record_id: str) -> Mapping[str, Any] | None:
    """``<store>/audits/<record_id>.json`` (pointer.v1 or legacy), or None when unusable."""
    try:
        seg = validate_safe_store_segment(record_id, "record_id")
        obj = json.loads((store.root / "audits" / f"{seg}.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, Mapping) or str(obj.get("record_id", "")) != record_id:
        return None
    if obj.get("schema_version") not in ("parity_audit_pointer.v1", "parity_audit_record.v1"):
        return None
    return obj


def _build_audit_section(*, record_id: str, store: ParityStore) -> Any:
    """The audit section of a new report: the store's current WP29a audit, checked by its hash."""
    obj = _current_audit_file(store, record_id)
    if obj is None:
        return "not computed"
    audit_sha = str(obj.get("audit_sha256") or "").strip().lower()
    pointer = obj.get("schema_version") == "parity_audit_pointer.v1"
    if not is_sha256_hex(audit_sha):
        return "not computed" if pointer else _audit_section(obj, obj.get("audit_sha256"))
    try:
        _data, audit = load_pinned_audit(store, record_id, audit_sha)
    except ParityReportVerifyError as exc:
        if pointer and str(exc).startswith("PINNED_AUDIT_MISSING"):
            return "not computed"
        if not pointer and str(exc).startswith("PINNED_AUDIT_MISSING"):
            return _audit_section(obj, obj.get("audit_sha256"))
        raise
    return _audit_section(audit, audit_sha)


def _replay_audit_section(report: Mapping[str, Any], store: ParityStore) -> Any:
    """The audit section a report is rebuilt with: the audit it pins, not the current one."""
    pinned = report.get("audit")
    if pinned == "not computed":
        return "not computed"
    record_id = str(report.get("record_id", ""))
    sha = pinned.get("audit_sha256") if isinstance(pinned, Mapping) else None
    if isinstance(sha, str) and is_sha256_hex(sha):
        try:
            _data, audit = load_pinned_audit(store, record_id, sha)
        except ParityReportVerifyError as exc:
            raise ParityReportVerifyError(f"TIER_LINK_BROKEN:T2 {exc}") from exc
        return _audit_section(audit, sha)
    current = _build_audit_section(record_id=record_id, store=store)
    if current != pinned:
        raise ParityReportVerifyError(
            "TIER_LINK_BROKEN:T2 the report's audit section names no audit hash and is not the "
            "store's current audit, so it cannot be checked against any stored audit. Build the "
            "report again with `bth parity report build`."
        )
    return current


def _current_audit_note(report: Mapping[str, Any], store: ParityStore) -> str | None:
    """One line when the store's current audit is another than the pinned one and is not ok."""
    record_id = str(report.get("record_id", ""))
    obj = _current_audit_file(store, record_id)
    if obj is None or obj.get("ok") is not False:
        return None
    pinned = report.get("audit")
    pinned_sha = pinned.get("audit_sha256") if isinstance(pinned, Mapping) else None
    sha = str(obj.get("audit_sha256") or "")
    if sha == pinned_sha:
        return None
    result_sha = str(obj.get("result_sha256") or "")[:12] or "none"
    return (
        f"note: the store's current audit of record {record_id} is not ok (audit {sha[:12]}, of "
        f"result sha256 {result_sha}). This report pins "
        f"{'audit ' + pinned_sha[:12] if isinstance(pinned_sha, str) else 'no audit'}; run "
        "`bth parity audit` to see what breaks."
    )


def _build_amendments_section(*, result: Mapping[str, Any]) -> Any:
    """Surface WP55 amendment records defensively when present/active, else ``not computed``."""
    raw_am = result.get("amendments")
    g26_active = any(
        isinstance(g, Mapping)
        and g.get("code") == "G26"
        and g.get("stage") not in (None, "not_active")
        for g in (result.get("gates") or ())
    )
    if not g26_active and not raw_am:
        return "not computed"
    if isinstance(raw_am, list):
        normalized: list[Any] = []
        for item in raw_am:
            if not isinstance(item, Mapping):
                normalized.append(item)
                continue
            entry = dict(item)
            aid = item.get("entry_id") or item.get("amendment_id") or item.get("id")
            if aid is not None and "amendment_id" not in entry:
                entry["amendment_id"] = aid
            cls = item.get("kind") or item.get("evidence_class") or item.get("classification")
            if cls is not None and "evidence_class" not in entry:
                entry["evidence_class"] = cls
            clr = item.get("status") or item.get("clearing_state")
            if clr is not None and "clearing_state" not in entry:
                entry["clearing_state"] = clr
            if "scope_cell_ids" in item and "scope" not in entry:
                entry["scope"] = (
                    list(item["scope_cell_ids"])
                    if isinstance(item["scope_cell_ids"], Sequence)
                    else item["scope_cell_ids"]
                )
            if "detail" in item and "rationale" not in entry:
                entry["rationale"] = item["detail"]
            normalized.append(entry)
        return normalized
    if isinstance(raw_am, Mapping):
        return dict(raw_am)
    return []


_INPUT_CLASS_EVIDENCE_DESC: dict[str, str] = {
    "random": "random: code path only",
    "bounded_random": "bounded random: declared domain",
    "exemplar": "exemplar: inspected cases",
    "representative": "representative: stated use",
}


def _build_input_classes_section(
    *,
    declaration: Mapping[str, Any],
    cells: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build deterministic T2 ``input_classes`` summary from cell_plan and passing verdicts."""
    plan_by_cell_id: dict[str, Mapping[str, Any]] = {}
    for pc in declaration.get("cell_plan", ()) or ():
        if not isinstance(pc, Mapping):
            continue
        try:
            cid = compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )
        except (KeyError, TypeError, ValueError):
            continue
        plan_by_cell_id[cid] = pc

    counted_set: set[str] = set()
    uncounted_notes: list[str] = []
    representative_cells: list[dict[str, Any]] = []

    for cell_row in cells:
        if not isinstance(cell_row, Mapping):
            continue
        cid = str(cell_row.get("cell_id", ""))
        verdict = str(cell_row.get("verdict", ""))
        pc = plan_by_cell_id.get(cid)
        if pc is None:
            continue
        if bool(cell_row.get("exploratory")) or bool(pc.get("exploratory")):
            continue
        raw_cls = pc.get("input_class")
        ic = raw_cls if isinstance(raw_cls, str) and raw_cls in INPUT_CLASSES else None
        if ic == "representative":
            csha_raw = pc.get("corpus_sha256")
            csha = csha_raw.strip() if isinstance(csha_raw, str) and csha_raw.strip() else None
            has_corpus = pc.get("pooling_rule") == "per_input" and csha is not None
            ia = pc.get("input_assertion")
            has_assertion = isinstance(ia, Mapping) and all(
                isinstance(ia.get(k), str) and bool(ia[k].strip())
                for k in ("asserter", "role", "covers", "not_covers")
            )
            rep_counted = verdict == "pass" and has_corpus and has_assertion
            rep_entry: dict[str, Any] = {
                "cell_id": cid,
                "verdict": verdict,
                "counted": rep_counted,
                "registered_corpus": has_corpus,
                "has_assertion": has_assertion,
            }
            if csha is not None:
                rep_entry["corpus_sha256"] = csha
            if isinstance(ia, Mapping):
                for ak in ("asserter", "role", "covers", "not_covers"):
                    if ia.get(ak) is not None:
                        rep_entry[ak] = str(ia[ak])
            representative_cells.append(rep_entry)

            if verdict == "pass":
                if not has_corpus:
                    note_txt = "representative (declared, no registered corpus)"
                    if note_txt not in uncounted_notes:
                        uncounted_notes.append(note_txt)
                elif not has_assertion:
                    note_txt = "representative (declared, no assertion)"
                    if note_txt not in uncounted_notes:
                        uncounted_notes.append(note_txt)
                else:
                    counted_set.add("representative")
        elif ic is not None and verdict == "pass":
            counted_set.add(ic)

    counted_classes = [c for c in INPUT_CLASSES_ORDER if c in counted_set]
    n = len(counted_classes)
    has_non_generator = any(c in ("exemplar", "representative") for c in counted_classes)
    is_generator_only = bool(counted_classes) and not has_non_generator
    is_several = n >= 2 and has_non_generator
    ev_parts = [_INPUT_CLASS_EVIDENCE_DESC[c] for c in counted_classes]

    if n == 0:
        line = "input classes: 0 of 4 (not declared)"
    elif is_several:
        line = f"input classes: {n} of 4 — several ({'; '.join(ev_parts)})"
    elif is_generator_only:
        line = f"input classes: {n} of 4 ({'; '.join(ev_parts)}); not counted as breadth"
    else:
        line = f"input classes: {n} of 4 ({'; '.join(ev_parts)})"

    if uncounted_notes:
        line += "; " + "; ".join(uncounted_notes)
    line += "; assertion text and axes are not machine-checked"

    return {
        "line": line,
        "count": n,
        "total": 4,
        "counted_classes": counted_classes,
        "breadth": has_non_generator,
        "several": is_several,
        "uncounted_notes": uncounted_notes,
        "representative_cells": representative_cells,
        "variants_label": "variants (settings, inputs)",
        "note": "assertion text and axes are not machine-checked",
    }


def _format_discrepancies_summary(val: Any) -> str:
    """Format T2 ``discrepancies`` field (dict or legacy string) safely for MD/HTML."""
    if isinstance(val, Mapping):
        summary = val.get("summary")
        if isinstance(summary, Mapping):
            tot = int(summary.get("total_entries") or 0)
            dd = int(summary.get("declared_deviations") or 0)
            cats = (
                summary.get("by_category")
                if isinstance(summary.get("by_category"), Mapping)
                else {}
            )
            d_n = int(cats.get("defect") or 0)
            p_n = int(cats.get("policy") or 0)
            txt = f"{tot} entries, {dd} declared deviations (defect={d_n}, policy={p_n})"
            notes = val.get("bug_compatible_notes")
            if isinstance(notes, list) and notes:
                txt += f"; {len(notes)} bug-compatible"
            return txt
    return str(val)


def _format_staleness_summary(val: Any) -> str:
    """Format T2 ``staleness`` field (dict or legacy string) safely for MD/HTML."""
    if isinstance(val, Mapping):
        tok = str(val.get("freshness_token") or val.get("freshness") or "current")
        reasons = [str(r) for r in (val.get("reasons") or ()) if str(r).strip()]
        if reasons:
            return f"{tok} ({', '.join(reasons[:4])})"
        return tok
    return str(val)


def _format_prior_records_summary(val: Any) -> str:
    cnt = int(val) if isinstance(val, int) and not isinstance(val, bool) else 0
    phrase = format_prior_records_on_pair(cnt)
    return f"{cnt} ({phrase})" if phrase else str(val)


def _format_amendments_summary(val: Any) -> str:
    if isinstance(val, list):
        if not val:
            return "0 amendments"
        parts = []
        for item in val:
            if isinstance(item, Mapping):
                aid = (
                    item.get("entry_id")
                    or item.get("amendment_id")
                    or item.get("id")
                    or "amendment"
                )
                cls = item.get("kind") or item.get("evidence_class") or "unspecified"
                clr = item.get("status") or item.get("clearing_state") or "unspecified"
                route = item.get("route")
                suffix = f"{cls}, {clr}, route={route}" if route else f"{cls}, {clr}"
                parts.append(f"{aid} ({suffix})")
            else:
                parts.append(str(item))
        return f"{len(val)} amendments: " + "; ".join(parts)
    if isinstance(val, Mapping):
        return json.dumps(dict(val), sort_keys=True)
    return str(val)


def _format_audit_summary(val: Any) -> str:
    if isinstance(val, Mapping):
        sha = str(val.get("audit_sha256") or "")[:12] or "none"
        return (
            f"ok={val.get('ok')} (breaks={val.get('breaks_count', 0)}, "
            f"downgrades={val.get('downgrades_count', 0)}, sha256={sha})"
        )
    return str(val)


def _level_achieved_text(prov: Mapping[str, Any]) -> str:
    """The level as rendered. ``_build_provenance_section`` reads it from the result, where the
    grader does not write it; the clean-room audit is a separate record that no report pins."""
    level = prov.get("level_achieved", "not computed")
    if level == "not computed" and prov.get("clean_room"):
        return (
            "not in this report (`bth cleanroom audit` with this record's id computes it, and "
            "states the transcript search beside it; the search is separate from the L levels)"
        )
    return str(level)


def _format_provenance_summary(val: Any) -> str:
    if isinstance(val, Mapping):
        mods = val.get("modules") or []
        return (
            f"clean_room={val.get('clean_room')}, level_claimed={val.get('level_claimed')}, "
            f"level_achieved={_level_achieved_text(val)}, modules={len(mods)}"
        )
    return str(val)


def _format_metric_ledger_summary(val: Any) -> str:
    if isinstance(val, Mapping):
        uses = val.get("uses") or []
        return f"all_valid={val.get('all_valid')}, uses={len(uses)}"
    return str(val)


def _format_first_divergence_summary(val: Any) -> str:
    if isinstance(val, Mapping):
        st = val.get("status", "not_defined")
        cid = val.get("component_id")
        reason = val.get("reason", "")
        if cid:
            return f"{st}: {cid} ({reason})"
        return f"{st} ({reason})"
    return str(val)


def _resolved_component_details(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = report.get("component_details")
    if isinstance(raw, list) and raw:
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    return _build_component_details(
        components=report.get("components") or (),
        cells=report.get("cells") or (),
        consistency_flags=report.get("consistency_flags") or (),
        first_divergence=report.get("first_divergence"),
    )


def _worst_cells(cells: list[Mapping[str, Any]], limit: int = 5) -> list[Mapping[str, Any]]:
    def _score(cell: Mapping[str, Any]) -> tuple[int, float]:
        verdict = str(cell.get("verdict"))
        rank = 0 if verdict in ("fail", "contested", "inconclusive") else 1
        max_abs = float(cell.get("metric_values", {}).get("max_abs_diff") or 0.0)
        return (rank, -max_abs)

    return sorted(cells, key=_score)[:limit]


def _normalize_withheld_reasons(
    withheld_reasons: Mapping[str, Any] | None,
) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(withheld_reasons, Mapping):
        return out
    for key, value in withheld_reasons.items():
        sha = str(key).strip().lower()
        if not sha:
            continue
        reason = str(value).strip() if value is not None else ""
        out[sha] = reason
    return out


def _summarize_t3_members(
    manifest: Mapping[str, Any] | None,
    *,
    withheld_reasons: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compact T3 member verification summary for Stage 5 report rendering.

    ``withheld_reasons`` is overlaid in memory onto ``status == "present"`` items.
    T2 report bytes and T3 CAS blobs are never mutated.
    """
    members: list[dict[str, Any]] = []
    if not isinstance(manifest, Mapping):
        return {"present": 0, "absent": 0, "withheld": 0, "metadata_only": 0, "members": members}
    overlay = _normalize_withheld_reasons(withheld_reasons)
    sections = (
        "declarations",
        "inputs",
        "arrays",
        "sealed_dumps",
        "evidence_runs",
        "grade_runs",
        "env_blobs",
        "judgements",
        "metric_artifacts",
        "compared_calls",
    )
    counts = {"present": 0, "absent": 0, "withheld": 0, "metadata_only": 0}
    for section in sections:
        for item in manifest.get(section) or ():
            if not isinstance(item, Mapping):
                continue
            # A compared-call entry has no status: the bundle manifest holds it.
            status = str(
                item.get("status") or ("present" if section == "compared_calls" else "absent")
            )
            if status not in counts:
                status = "absent" if status in ("", "unknown") else status
            if section == "arrays":
                # Arrays are addressed by bundle_sha256; verify_parity_report also matches canonical_digest.
                ident = item.get("bundle_sha256") or item.get("canonical_digest") or ""
                sha_keys = [
                    str(item.get("bundle_sha256") or "").strip().lower(),
                    str(item.get("canonical_digest") or "").strip().lower(),
                ]
            else:
                ident = (
                    item.get("sha256")
                    or item.get("run_id")
                    or item.get("judgement_id")
                    or item.get("dump_sha256")
                    or item.get("canonical_digest")
                    or item.get("use_id")
                    or ""
                )
                sha_keys = [str(item.get("sha256") or str(ident)).strip().lower()]
            ident_s = str(ident)
            reason = str(item["reason"]) if item.get("reason") else ""
            hit = next((k for k in sha_keys if k and k in overlay), "") if overlay else ""
            if status == "present" and hit:
                status = "withheld"
                if overlay[hit]:
                    reason = overlay[hit]
            if status in counts:
                counts[status] += 1
            members.append(
                {
                    "section": section,
                    "id": ident_s[:16],
                    "full_id": ident_s,
                    "status": status,
                    **({"reason": reason} if reason else {}),
                }
            )
    return {**counts, "members": members}


def _fmt_seq(val: Any) -> str:
    if val is None:
        return "—"
    if isinstance(val, (str, bytes)):
        return str(val) or "—"
    if isinstance(val, Sequence):
        items = [str(x) for x in val if str(x)]
        return ", ".join(items) if items else "—"
    return str(val)


def _report_instrumentation(report: Mapping[str, Any]) -> str:
    pmeta = report.get("parity_metadata")
    if isinstance(pmeta, Mapping) and pmeta.get("instrumentation"):
        return str(pmeta.get("instrumentation"))
    return "instrumented"


def _waiver_reason_fields(waiver: Mapping[str, Any]) -> tuple[str, str]:
    reason_code = str(waiver.get("reason_code") or "—")
    reason_text = waiver.get("reason_text")
    if not (isinstance(reason_text, str) and reason_text.strip()):
        reason_text = waiver.get("reason")
    text = str(reason_text).strip() if reason_text not in (None, "") else "—"
    return reason_code, text


def _waiver_selector_hits_cell(
    waiver: Mapping[str, Any],
    cell: Mapping[str, Any],
    *,
    instrumentation: str,
) -> bool:
    if waiver_matches_cell(waiver, cell, instrumentation=instrumentation):
        return True
    sel = waiver.get("cell_selector")
    if not isinstance(sel, str):
        return False
    s = sel.strip()
    if not s.startswith("knob:"):
        return False
    name = s[len("knob:") :].strip()
    ks = cell.get("knob_setting")
    return bool(name) and isinstance(ks, Mapping) and name in ks


def _cell_waiver_id(
    cell: Mapping[str, Any],
    waivers: Sequence[Any],
    *,
    instrumentation: str = "instrumented",
) -> str:
    raw = cell.get("waiver_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    ids = cell.get("waiver_ids")
    if isinstance(ids, Sequence) and not isinstance(ids, (str, bytes)):
        joined = ", ".join(str(x) for x in ids if str(x).strip())
        if joined:
            return joined
    if str(cell.get("verdict", "")) != "waived":
        return "—"
    matched: list[str] = []
    for idx, waiver in enumerate(waivers):
        if not isinstance(waiver, Mapping):
            continue
        if _waiver_selector_hits_cell(waiver, cell, instrumentation=instrumentation):
            matched.append(str(waiver.get("id") or waiver.get("judgement_id") or idx))
    return ", ".join(matched) if matched else "—"


_GENERATED_CHROME_STRINGS: tuple[str, ...] = (
    "Comparison Report",
    "What this run can and cannot establish",
    "Cell Spotlight",
    "Cell Verdict Matrix",
    "Full T0/T1 badge",
    "Risk / Caveat Flags",
    "Verdict & Clauses",
    "Provenance & Contract Metadata",
    "Tolerances & Thresholds",
    "Discrepancies",
    "Waivers & Not-Covered Cells",
    "Amendments & Dual-Display Lineage",
    "References, Uses & Chained Ancestor Floor",
    "Components & Input Classes",
    "Shared Stages, Metric Ledger & Provenance",
    "Environment, Evidence Runs & Staleness",
    "Audit & T3 Bundle Member Verification",
    "Staleness & Environment Diff",
    "L3 cryptographic verification",
    "L3 Verification",
    "Five Worst Cells",
    "Passing cells",
    "L0 verdict",
    "L0 evidence level",
    "L0 same-agent rule",
    "L0 negative controls",
    "L0 control not tied to a run",
    "Negative controls that did not count",
    "L0 integrity",
    "L0 versions",
    "L0 T1 hash",
    "L0 T2 hash",
    "L0 T3 hash",
    "Badge & T2 Body Chain: VERIFIED IN-MEMORY · T3 Store & Bundle Members: NOT CHECKED (JSON-only render)",
    "Badge & T2 Verified In-Memory · T3 Manifest Shown (unverified against companion inputs)",
    "Store + WP58 Verified",
    "T3 member verification: not computed",
)


def _strip_html_chrome(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(text).strip()


def _live_generated_chrome_from_html(doc: str) -> list[str]:
    """Collect emitted HTML headings, summaries, and L3 banners; author prose stays out."""
    chrome: list[str] = []
    for pattern in (r"<h1>(.*?)</h1>", r"<h2>(.*?)</h2>", r"<summary>(.*?)</summary>"):
        for match in re.finditer(pattern, doc, flags=re.S):
            text = _strip_html_chrome(match.group(1))
            if text:
                chrome.append(text)
    for banner in (L3_BANNER_JSON_ONLY, L3_BANNER_T3_UNVERIFIED, L3_BANNER_STORE_VERIFIED):
        if html.escape(banner, quote=True) in doc or banner in doc:
            chrome.append(banner)
    return chrome


def _live_generated_chrome_from_markdown(md: str) -> list[str]:
    """Collect emitted Markdown headings and L0/L3 chrome labels; author prose stays out."""
    chrome: list[str] = []
    for line in md.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            chrome.append(stripped.lstrip("#").strip())
        elif stripped.startswith(("- **L0 ", "- **L3 ", "Passing cells (")):
            chrome.append(stripped)
    for banner in (L3_BANNER_JSON_ONLY, L3_BANNER_T3_UNVERIFIED, L3_BANNER_STORE_VERIFIED):
        if banner in md:
            chrome.append(banner)
    return chrome


def _generated_report_lint_issues(
    report: Mapping[str, Any],
    *,
    checks_pending: bool,
    chrome: Sequence[str] | None = None,
) -> list[str]:
    """Lint generated badge / verdict surfaces only; author prose is out of scope."""
    raw_badge = report.get("badge")
    badge: Mapping[str, Any] = raw_badge if isinstance(raw_badge, Mapping) else {}
    issues: list[str] = []
    for key in ("t0", "t1"):
        text = badge.get(key)
        if isinstance(text, str) and text:
            issues.extend(lint_rendered_text(text, checks_pending=checks_pending))
    live = list(chrome) if chrome is not None else list(_GENERATED_CHROME_STRINGS)
    seen: set[str] = set()
    for text in (*_GENERATED_CHROME_STRINGS, *live):
        if text and text not in seen:
            seen.add(text)
            issues.extend(lint_rendered_text(text, checks_pending=checks_pending))
    return issues


def _weights_provenance_text(report: Mapping[str, Any]) -> str | None:
    pmeta = report.get("parity_metadata", {})
    w_obj = report.get("implementation_weights")
    status = pmeta.get("weights_status")
    if status is None and isinstance(w_obj, Mapping):
        status = w_obj.get("source_checkpoint_status")
    attested_only = pmeta.get("weights_attested_only")
    if status is None and not attested_only:
        return None
    if status is not None:
        if not isinstance(status, str) or status not in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE:
            raise ParityReportVerifyError(f"Invalid weights source_checkpoint_status {status!r}")
        sha_suffix = ""
        if isinstance(w_obj, Mapping) and w_obj.get("artifact_sha256"):
            sha_suffix = f", artifact sha256 {str(w_obj['artifact_sha256'])[:12]}"
        if status.startswith("attested_only"):
            return f"attested-only ({status}{sha_suffix}; source checkpoint not re-derived)"
        return f"rederived ({status}{sha_suffix})"
    return "attested-only (source checkpoint not re-derived)"


def _format_t1_group_lines_md(t1: str) -> list[str]:
    groups = split_t1_groups(t1)
    lines = [
        f"  - **Verdict & Clauses:** {' · '.join(groups['verdict']) or '—'}",
    ]
    if groups["risk"]:
        lines.append(f"  - **Risk / Caveat Flags:** {' · '.join(groups['risk'])}")
    lines.append(
        f"  - **Provenance & Contract Metadata:** {' · '.join(groups['provenance']) or '—'}"
    )
    return lines


def _md_mapping_lines(obj: Mapping[str, Any], keys: Sequence[str]) -> list[str]:
    lines: list[str] = []
    for key in keys:
        if key in obj and obj.get(key) not in (None, "", [], {}):
            lines.append(f"  - **{key}:** {_md_cell(obj.get(key))}")
    return lines


def _t3_members_for_render(
    report: Mapping[str, Any],
    t3_manifest: Mapping[str, Any] | None,
    *,
    withheld_reasons: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Resolve a T3 member summary for rendering without reading disk."""
    if t3_manifest is not None:
        return _summarize_t3_members(t3_manifest, withheld_reasons=withheld_reasons)
    t3 = report.get("t3_members")
    if isinstance(t3, Mapping):
        return t3
    return None


_BTH_ANCHOR_PREFIXES = frozenset(
    {
        "cell",
        "spot-cell",
        "tol",
        "disc",
        "waiver",
        "amend",
        "run",
        "ref",
        "chain",
        "jdg",
        "t3m",
    }
)
_BTH_RESERVED_IDS = frozenset(
    {"bth-sec-top", "bth-sec-triage", "bth-sec-matrix", "bth-sec-t3-bundle", "bth-report-nav"}
)
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_BLOCKING_VERDICTS = frozenset({"fail", "contested", "inconclusive", "not_covered", "not_run"})
_EXCEPTION_VERDICTS = frozenset({"waived", "declared_deviation"})
_PROBLEM_VERDICTS = _BLOCKING_VERDICTS | _EXCEPTION_VERDICTS

L3_BANNER_JSON_ONLY = (
    "Badge & T2 Body Chain: VERIFIED IN-MEMORY · T3 Store & Bundle Members: "
    "NOT CHECKED (JSON-only render)"
)
L3_BANNER_T3_UNVERIFIED = (
    "Badge & T2 Verified In-Memory · T3 Manifest Shown (unverified against companion inputs)"
)
L3_BANNER_STORE_VERIFIED = "Store + WP58 Verified"

_VERDICT_PILLS: dict[str, dict[str, str]] = {
    "pass": {"fg": "#009E73", "bg": "#dff5e1", "glyph": "✓", "label": "pass"},
    "fail": {"fg": "#D55E00", "bg": "#fde0e0", "glyph": "✗", "label": "fail"},
    "inconclusive": {"fg": "#E69F00", "bg": "#ffe5cc", "glyph": "?", "label": "inconclusive"},
    "contested": {"fg": "#CC79A7", "bg": "#f3d9fa", "glyph": "⚡", "label": "contested"},
    "not_covered": {"fg": "#F0E442", "bg": "#fff3cd", "glyph": "○", "label": "not_covered"},
    "not_run": {"fg": "#7F7F7F", "bg": "#f0f0f0", "glyph": "–", "label": "not_run"},
    "waived": {"fg": "#56B4E9", "bg": "#e6ecf5", "glyph": "⊘", "label": "waived"},
    "declared_deviation": {
        "fg": "#0072B2",
        "bg": "#e0f2fe",
        "glyph": "Δ",
        "label": "declared_deviation",
    },
}

_REPORT_INLINE_JS = (
    "(function(){"
    "function openAncestors(el){while(el){if(el.tagName==='DETAILS'){el.open=true;}el=el.parentElement;}}"
    "function openHash(){var id=(location.hash||'').replace(/^#/,'');if(!id){return;}"
    "var t=document.getElementById(id);if(t){openAncestors(t);}}"
    "window.addEventListener('hashchange',openHash);openHash();"
    "document.querySelectorAll('[data-bth-sha-toggle]').forEach(function(btn){"
    "btn.addEventListener('click',function(){"
    "var box=btn.parentElement&&btn.parentElement.querySelector('[data-bth-full-sha-box]');"
    "if(!box){return;}box.hidden=!box.hidden;box.textContent=btn.getAttribute('data-bth-full-sha')||'';"
    "});});"
    "var filt=document.getElementById('bth-verdict-filter');"
    "if(filt){filt.addEventListener('change',function(){"
    "var v=filt.value;document.querySelectorAll('div[data-bth-matrix] tr[data-bth-entity=\"cell\"]').forEach(function(row){"
    "row.hidden=!!(v&&row.getAttribute('data-bth-verdict')!==v);});});}"
    "var opened=[];"
    "window.addEventListener('beforeprint',function(){opened=[];"
    "document.querySelectorAll('details').forEach(function(d){opened.push(d.open);d.open=true;});});"
    "window.addEventListener('afterprint',function(){"
    "document.querySelectorAll('details').forEach(function(d,i){d.open=!!opened[i];});});"
    "})();"
)


def _bth_anchor(prefix: str, raw_id: str) -> str:
    """Collision-resistant CSS-safe anchor: ``bth-<prefix>-<slug>-<sha256[:8]>``."""
    pref = str(prefix).strip() or "cell"
    if pref not in _BTH_ANCHOR_PREFIXES:
        pref = "cell"
    raw = str(raw_id)
    slug = _SAFE_SLUG_RE.sub("-", raw).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:24].strip("-") or "id"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    anchor = f"bth-{pref}-{slug}-{digest}"
    if anchor in _BTH_RESERVED_IDS:
        anchor = f"{anchor}-x"
    return anchor


def _https_href(value: Any) -> str | None:
    """Return the original string only when urlparse reports https + netloc."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme == "https" and parsed.netloc:
        return text
    return None


def _escape_nav_json(payload: Mapping[str, Any]) -> str:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _csp_script_hash(script: str) -> str:
    digest = hashlib.sha256(script.encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def _l3_verification_banner(
    *,
    t3_manifest: Mapping[str, Any] | None,
    store_verified: bool,
    verified_info: Mapping[str, Any] | None = None,
) -> str:
    verified_ok = bool(verified_info.get("verified")) if isinstance(verified_info, Mapping) else False
    if store_verified and (t3_manifest is not None or verified_ok):
        return L3_BANNER_STORE_VERIFIED
    if t3_manifest is not None:
        return L3_BANNER_T3_UNVERIFIED
    return L3_BANNER_JSON_ONLY


def _verdict_pill_html(verdict: str, esc: Callable[[Any], str]) -> str:
    spec = _VERDICT_PILLS.get(str(verdict), {"fg": "#111", "bg": "#fff", "glyph": "·", "label": str(verdict)})
    return (
        f'<span class="bth-pill" data-bth-verdict="{esc(verdict)}" '
        f'style="color:{spec["fg"]};background:{spec["bg"]};border:1px solid {spec["fg"]}">'
        f'{esc(spec["glyph"])} {esc(spec["label"])}</span>'
    )


def _short_hash_pill_html(full: str, esc: Callable[[Any], str], *, label: str) -> str:
    short = str(full)[:12]
    return (
        f'<span class="bth-hash-pill" title="{esc(full)}">'
        f'<button type="button" data-bth-sha-toggle="1" data-bth-full-sha="{esc(full)}">'
        f"{esc(label)} {esc(short)}</button>"
        f'<code data-bth-full-sha-box hidden>{esc(full)}</code></span>'
    )


def _risk_box_needed(report: Mapping[str, Any], t1: str) -> bool:
    groups = split_t1_groups(t1)
    if groups["risk"]:
        return True
    pmeta = report.get("parity_metadata")
    if isinstance(pmeta, Mapping):
        if pmeta.get("has_dirty_evidence_run") or pmeta.get("registry_unverified"):
            return True
        dirty_ids = pmeta.get("dirty_evidence_run_ids") or ()
        if dirty_ids:
            return True
    disc = report.get("discrepancies")
    if isinstance(disc, Mapping):
        for entry in disc.get("entries") or ():
            if isinstance(entry, Mapping) and entry.get("measured") is False:
                return True
    return False


def _problem_cells(cells: Sequence[Any]) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    blocking: list[Mapping[str, Any]] = []
    exceptions: list[Mapping[str, Any]] = []
    for cell in cells:
        if not isinstance(cell, Mapping):
            continue
        verdict = str(cell.get("verdict") or "")
        if verdict in _BLOCKING_VERDICTS:
            blocking.append(cell)
        elif verdict in _EXCEPTION_VERDICTS:
            exceptions.append(cell)
    return blocking, exceptions


# Rendered only for a result that records its same-agent rule, so older reports rebuild unchanged.
CALL_RECORDS_CAVEAT = "call records are written by the caller; they do not prove that the code ran"


def _control_report_fields(result: Mapping[str, Any]) -> dict[str, Any]:
    """The same-agent rule of the grade and the negative controls that did not count, when recorded."""
    out: dict[str, Any] = {}
    gi = result.get("grade_inputs")
    if isinstance(gi, Mapping) and gi.get("same_agent_rule"):
        out["same_agent_rule"] = str(gi["same_agent_rule"])
    if result.get("negative_control_problems"):
        out["negative_control_problems"] = [dict(p) for p in result["negative_control_problems"]]
    if result.get("negative_controls_untied"):
        out["negative_controls_untied"] = [dict(p) for p in result["negative_controls_untied"]]
    if result.get("raised_calls"):
        out["raised_calls"] = [dict(p) for p in result["raised_calls"]]
    if note := not_held_note(result):
        out["inputs_not_held"] = note
    return out


def _raised_lines(report: Mapping[str, Any]) -> list[str]:
    """One line per cell and kind of call that raised or was refused."""
    return [
        f"`{str(item.get('cell_id'))[:12]}`: {shown_detail(item.get('detail'))}"
        for item in report.get("raised_calls") or ()
    ]


def same_agent_rule_text(rule: str) -> str:
    """The rule as a reader sees it; a rule looser than the default says so."""
    if rule in LOOSER_SAME_AGENT_RULES:
        return (
            f"`{rule}` (LOOSER than the default `{SAME_AGENT_RULE_SESSION}`: an agent with no "
            "dispatch_id counts as different from one that has it)"
        )
    if rule == SAME_AGENT_RULE_SESSION:
        return f"`{rule}` (default)"
    return f"`{rule}` (stricter than the default `{SAME_AGENT_RULE_SESSION}`)"


def _control_lines(report: Mapping[str, Any]) -> list[str]:
    """One line per negative control that did not count."""
    lines: list[str] = []
    for item in report.get("negative_control_problems") or ():
        label = str(item.get("use_id"))
        if item.get("nc_id"):
            label += f" / {item['nc_id']}"
        lines.append(f"`{label}` ({item.get('reason')}): {item.get('detail')}")
    return lines


def _untied_lines(report: Mapping[str, Any]) -> list[str]:
    """One line per counted control with a call that carries no run stamp."""
    lines: list[str] = []
    for item in report.get("negative_controls_untied") or ():
        label = str(item.get("use_id"))
        if item.get("nc_id"):
            label += f" / {item['nc_id']}"
        lines.append(f"`{label}`: counted, but its calls are not tied to a run")
    return lines


def _stored_mask_lines(report: Mapping[str, Any]) -> list[str]:
    """Why each cell that stores a mask was not graded."""
    return [
        str((cell.get("metric_values") or {}).get("reason"))
        for cell in report.get("cells") or ()
        if isinstance(cell, Mapping) and STORED_MASK_FLAG in (cell.get("flags") or ())
    ]


def _control_html(report: Mapping[str, Any], esc: Callable[[Any], str]) -> str:
    items: list[str] = []
    if report.get("same_agent_rule"):
        rule = same_agent_rule_text(str(report["same_agent_rule"]))
        items.append(f"<li><strong>Same-agent rule:</strong> {esc(rule.replace('`', ''))}</li>")
        items.append(f"<li><strong>Negative controls:</strong> {esc(CALL_RECORDS_CAVEAT)}</li>")
    items += [
        f"<li><strong>Negative control not counted:</strong> {esc(ln.replace('`', ''))}</li>"
        for ln in _control_lines(report)
    ]
    items += [
        f"<li><strong>Negative control not tied to a run:</strong> {esc(ln.replace('`', ''))}</li>"
        for ln in _untied_lines(report)
    ]
    items += [
        f"<li><strong>Calls that raised:</strong> {esc(ln.replace('`', ''))}</li>"
        for ln in _raised_lines(report)
    ]
    items += [
        f"<li><strong>Stored mask:</strong> {esc(ln.replace('`', ''))}</li>"
        for ln in _stored_mask_lines(report)
    ]
    return "".join(items)


def _overall_verdict_label(report: Mapping[str, Any]) -> str:
    raw_counts = report.get("cell_counts")
    counts = raw_counts if isinstance(raw_counts, Mapping) else {}
    passing = int(counts.get("passing") or 0)
    required = int(counts.get("required") or 0)
    counted = f"{passing}/{required} passing"
    report = shown_with_base_gaps(report)
    counted += control_suffix(report.get("parity_metadata"))
    if not headline_qualifier(report):
        return counted
    pending = any(
        ((c.get("axes") or {}).get("assurance") or {}).get("value") == "PROVISIONAL"
        for c in report.get("clauses") or ()
    )
    prefix = "PROVISIONAL " if pending else ""
    return f"{prefix}{record_headline(report)} · {counted}"


def _render_t2_traceability_markdown(
    report: Mapping[str, Any],
    *,
    t3_manifest: Mapping[str, Any] | None = None,
    withheld_reasons: Mapping[str, Any] | None = None,
) -> list[str]:
    lines: list[str] = []

    disc = report.get("discrepancies")
    lines.extend(["", "## Discrepancies", ""])
    if isinstance(disc, Mapping):
        lines.append(f"- **Summary:** {_format_discrepancies_summary(disc)}")
        entries = [e for e in (disc.get("entries") or ()) if isinstance(e, Mapping)]
        if not entries:
            lines.append("- No discrepancy entries.")
        for entry in entries:
            lines.append(
                f"- `{entry.get('id')}` kind={entry.get('kind')} we_follow={entry.get('we_follow')} "
                f"measured={entry.get('measured')} judgement_id={entry.get('judgement_id') or '—'}"
            )
            lines.extend(
                _md_mapping_lines(
                    entry,
                    (
                        "reason",
                        "format_citation",
                        "judge_actor",
                        "linked_cell_ids",
                        "cell_verdicts",
                    ),
                )
            )
    else:
        lines.append(f"- {disc}")

    lines.extend(["", "## Tolerances & Thresholds", ""])
    tols = [t for t in (report.get("tolerances") or ()) if isinstance(t, Mapping)]
    if not tols:
        lines.append("- No tolerances declared.")
    for tol in tols:
        lines.append(
            f"- `{tol.get('id')}` basis={tol.get('basis')} atol={tol.get('atol')} rtol={tol.get('rtol')} "
            f"judgement_id={tol.get('judgement_id') or '—'}"
        )
        if tol.get("basis_evidence") is not None:
            lines.append(f"  - **basis_evidence:** {_md_cell(tol.get('basis_evidence'))}")

    lines.extend(["", "## Waivers & Not-Covered Cells", ""])
    waivers = [w for w in (report.get("waivers") or ()) if isinstance(w, Mapping)]
    if not waivers:
        lines.append("- No waivers declared.")
    instrumentation = _report_instrumentation(report)
    for waiver in waivers:
        reason_code, reason_text = _waiver_reason_fields(waiver)
        lines.append(
            f"- waiver `{waiver.get('id') or waiver.get('judgement_id') or 'waiver'}` "
            f"reason_code={_md_cell(reason_code)} "
            f"reason_text={_md_cell(reason_text)} "
            f"judgement_id={waiver.get('judgement_id') or '—'}"
        )
    waived_cells = [c for c in (report.get("waived_cells") or ()) if isinstance(c, Mapping)]
    nc_cells = [c for c in (report.get("not_covered_cells") or ()) if isinstance(c, Mapping)]
    lines.append(f"- **Waived cells:** {len(waived_cells)}")
    for cell in waived_cells:
        lines.append(
            f"  - `{cell.get('cell_id')}` waiver_id={_cell_waiver_id(cell, waivers, instrumentation=instrumentation)} "
            f"flags={_fmt_seq(cell.get('flags'))}"
        )
    lines.append(f"- **Not-covered cells:** {len(nc_cells)}")
    for cell in nc_cells:
        reason = cell.get("reason") or _fmt_seq(cell.get("flags"))
        lines.append(
            f"  - `{cell.get('cell_id')}` reason={reason} judgement_id={cell.get('judgement_id') or '—'}"
        )

    lines.extend(["", "## Amendments & Dual-Display Lineage", ""])
    amendments = report.get("amendments", "not computed")
    if isinstance(amendments, list):
        if not amendments:
            lines.append("- 0 amendments")
        for item in amendments:
            if isinstance(item, Mapping):
                lines.append(
                    f"- `{item.get('amendment_id') or item.get('entry_id') or item.get('id')}` "
                    f"evidence_class={item.get('evidence_class') or item.get('kind')} "
                    f"clearing_state={item.get('clearing_state') or item.get('status')} "
                    f"route={item.get('route')} scope={item.get('scope') or item.get('scope_cell_ids')}"
                )
                if item.get("rationale") or item.get("detail"):
                    lines.append(
                        f"  - **rationale:** {item.get('rationale') or item.get('detail')}"
                    )
            else:
                lines.append(f"- {item}")
    else:
        lines.append(f"- {amendments}")
    dual = report.get("dual_display_result")
    if isinstance(dual, Mapping):
        lines.append(
            f"- **Dual display:** basis={dual.get('basis')} "
            f"amendment_id={dual.get('amendment_judgement_id') or dual.get('amendment_id') or '—'}"
        )

    lines.extend(["", "## Staleness & Environment Diff", ""])
    stale = report.get("staleness")
    if isinstance(stale, Mapping):
        lines.append(f"- **Freshness:** {_format_staleness_summary(stale)}")
        reasons = [str(r) for r in (stale.get("reasons") or ()) if str(r).strip()]
        lines.append(f"- **Staleness reasons:** {', '.join(reasons) if reasons else 'none'}")
        for sc in stale.get("stale_cells") or ():
            if isinstance(sc, Mapping):
                lines.append(
                    f"  - stale cell `{sc.get('cell_id')}` overlays={_fmt_seq(sc.get('overlays'))}"
                )
    else:
        lines.append(f"- {stale}")
    raw_env = report.get("environment")
    env: Mapping[str, Any] = raw_env if isinstance(raw_env, Mapping) else {}
    raw_fw = env.get("frameworks")
    frameworks: Mapping[str, Any] = raw_fw if isinstance(raw_fw, Mapping) else {}
    lines.append(f"- **ours env:** {_md_cell(frameworks.get('ours') or env.get('ours') or '—')}")
    lines.append(
        f"- **reference env:** {_md_cell(frameworks.get('reference') or env.get('reference') or '—')}"
    )
    ev_runs = [r for r in (env.get("evidence_runs") or ()) if isinstance(r, Mapping)]
    lines.append(f"- **evidence_runs:** {len(ev_runs)}")
    for run in ev_runs:
        pin_diff = run.get("pin_diff") or run.get("pin_diffs") or run.get("code_key_diff")
        extra = f" pin_diff={pin_diff}" if pin_diff else ""
        lines.append(
            f"  - `{run.get('run_id')}` status={run.get('status')} "
            f"validity={run.get('validity_state')} dirty={run.get('git_dirty')}{extra}"
        )
    dirty_ids = []
    pmeta = report.get("parity_metadata")
    if isinstance(pmeta, Mapping):
        dirty_ids = [str(x) for x in (pmeta.get("dirty_evidence_run_ids") or ()) if str(x)]
    lines.append(f"- **dirty_evidence_run_ids:** {', '.join(dirty_ids) if dirty_ids else 'none'}")
    for cell in report.get("cells") or ():
        if not isinstance(cell, Mapping):
            continue
        pin_set = cell.get("pin_set")
        if isinstance(pin_set, Mapping) and (
            pin_set.get("incomparable_reasons") or pin_set.get("pin_diffs")
        ):
            lines.append(
                f"  - pin diff `{cell.get('cell_id')}`: "
                f"{pin_set.get('pin_diffs') or pin_set.get('incomparable_reasons')}"
            )

    lines.extend(["", "## Audit & T3 Bundle Member Verification", ""])
    audit = report.get("audit", "not computed")
    lines.append(f"- **Audit:** {_format_audit_summary(audit)}")
    if isinstance(audit, Mapping):
        lines.append(f"- **ok:** {audit.get('ok')}")
        lines.append(
            f"- **counts:** breaks={audit.get('breaks_count', 0)}, "
            f"downgrades={audit.get('downgrades_count', 0)}, "
            f"absent_members={audit.get('absent_member_count', 0)}"
        )
        lines.append(f"- **audited_at:** {audit.get('audited_at') or '—'}")
    t3 = _t3_members_for_render(report, t3_manifest, withheld_reasons=withheld_reasons)
    if isinstance(t3, Mapping):
        lines.append(
            f"- **T3 members:** present={t3.get('present', 0)}, "
            f"absent={t3.get('absent', 0)}, withheld={t3.get('withheld', 0)}, "
            f"metadata_only={t3.get('metadata_only', 0)}"
        )
        for member in t3.get("members") or ():
            if isinstance(member, Mapping):
                reason = f" reason={member.get('reason')}" if member.get("reason") else ""
                lines.append(
                    f"  - {member.get('section')} `{member.get('id') or '—'}` "
                    f"status={member.get('status')}{reason}"
                )
    else:
        lines.append(f"- **T3 bundle:** `{report.get('bundle_sha256')}`")
        lines.append("- T3 member verification: not computed")
    return lines


_MD_SECTION_HEADINGS: dict[str, tuple[str, ...]] = {
    "triage": (
        "What this run can and cannot establish",
        "Risk / Caveat Flags",
        "Stored masks",
        "Cell Spotlight",
    ),
    "cells": ("Cell Verdict Matrix", "Five Worst Cells", "Cell Spotlight"),
    "tolerances": ("Tolerances & Thresholds",),
    "discrepancies": ("Discrepancies",),
    "waivers": ("Waivers & Not-Covered Cells",),
    "amendments": ("Amendments & Dual-Display Lineage",),
    "lineage": ("Chained Lineage", "References, Uses & Chained Ancestor Floor"),
    "uses": ("Uses",),
    "shared_stages": ("Shared Stages",),
    "metric_ledger": ("Metric Ledger",),
    "provenance": ("Provenance",),
    "components": ("Per-Component Detail", "Components & Input Classes", "Input Classes"),
    "environment": ("Staleness & Environment Diff", "Environment, Evidence Runs & Staleness"),
    "hashes": ("L3 Verification",),
}


def _filter_report_cells(
    cells: Sequence[Any],
    *,
    cell_id: str = "",
    only_problems: bool = False,
) -> list[Mapping[str, Any]]:
    out = [c for c in cells if isinstance(c, Mapping)]
    if cell_id:
        out = [c for c in out if str(c.get("cell_id")) == str(cell_id)]
    if only_problems:
        out = [c for c in out if str(c.get("verdict")) in _PROBLEM_VERDICTS]
    return out


def _slice_markdown_section(lines: Sequence[str], section: str) -> list[str]:
    headings = _MD_SECTION_HEADINGS.get(section, ())
    if not headings:
        return list(lines)
    kept: list[str] = []
    capture = False
    for line in lines:
        if line.startswith("## "):
            title = line[3:].strip()
            capture = title in headings or any(title.startswith(h) for h in headings)
        if (capture or (not kept and not line.startswith("## "))) and (
            capture or line.startswith(("# ", "- **L0 "))
        ):
            kept.append(line)
    return kept or list(lines)


def _not_found_notes(report: Mapping[str, Any]) -> list[tuple[str, str]]:
    """``(label, sentence)`` for each superseded run that cannot be found, and what follows."""
    cells = [c for c in report.get("cells") or () if c.get("superseded_runs_not_found")]
    notes = [
        (
            "Superseded, run not found",
            f"cell {str(c['cell_id'])[:12]}: {', '.join(c['superseded_runs_not_found'])}",
        )
        for c in cells
    ]
    if cells:
        notes.append(
            (
                "Registration",
                "nobody can show when a run that cannot be found took place, so this record does "
                "not read prospective; a new record version (new record_id) clears it.",
            )
        )
    return notes


def _spotlight_md(cell: Mapping[str, Any]) -> str:
    """One cell of the spotlight: its verdict and why it did not pass."""
    why = cell_problem_text(cell)
    tail = f" — {why}" if why else ""
    return f"`{cell.get('cell_id')}` verdict={cell.get('verdict')}{tail}"


def _undetermined_notes(report: Mapping[str, Any]) -> list[str]:
    """Why the report names no implementation commit, when it names none."""
    if str(report["tool"]["revision"]) != "undetermined":
        return []
    return [undetermined_commit_note(_report_instrumentation(report))]


#: What the comparison of the port's files with the reference's covers, said in every report.
_COPIED_CODE_NOTE = (
    "Copied code",
    "only whole, unmodified files of the reference are recognised when the port runs them. A pass "
    "does not show that the port holds no pasted function and no edited copy of the reference.",
)


def _retrospective_after_retiring_note(report: Mapping[str, Any]) -> str:
    """One sentence for a `retrospective` record that had a run superseded, else ""."""
    retired = any(c.get("superseded_run_ids") for c in report.get("cells") or ())
    reads = any(
        ((cl.get("axes") or {}).get("registration") or {}).get("value") == "retrospective"
        for cl in report.get("clauses") or ()
    )
    if not (retired and reads):
        return ""
    return (
        "Superseding a run does not change registration: a superseded run still counts as a "
        "result that existed, so a rerun cannot turn `retrospective` into `prospective`."
    )


def render_report_markdown(
    report: Mapping[str, Any],
    *,
    t3_manifest: Mapping[str, Any] | None = None,
    withheld_reasons: Mapping[str, Any] | None = None,
    store_verified: bool = False,
    layer: str = "all",
    section: str = "",
    cell_id: str = "",
    only_problems: bool = False,
) -> str:
    """Render deterministic Markdown summary + matrix strictly from report JSON (§9.2)."""
    verify_report_tier_chain_in_memory(report)
    shown_t0, shown_t1 = display_badge(report)
    badge = {**report["badge"], "t0": shown_t0, "t1": shown_t1}
    tool = report["tool"]
    impl_rev_disp = format_impl_revision(str(tool["revision"]))
    counts = report["cell_counts"]
    cells = _filter_report_cells(
        report.get("cells") or (), cell_id=cell_id, only_problems=only_problems
    )
    clauses_list = report.get("clauses", [])
    checks_pending = (not clauses_list) or any(
        cl["axes"]["assurance"]["value"] == "PROVISIONAL" for cl in clauses_list
    )
    weights_prov = _weights_provenance_text(report)
    ic_obj = report.get("input_classes")
    if isinstance(ic_obj, Mapping):
        ic_line = str(ic_obj.get("line") or "input classes: 0 of 4 (not declared)")
        ic_var_label = str(ic_obj.get("variants_label") or "variants (settings, inputs)")
        ic_rep_cells = [
            rc for rc in (ic_obj.get("representative_cells") or ()) if isinstance(rc, Mapping)
        ]
    elif isinstance(ic_obj, str):
        ic_line = ic_obj
        ic_var_label = "variants (settings, inputs)"
        ic_rep_cells = []
    else:
        ic_line = (
            "input classes: 0 of 4 (not declared); assertion text and axes are not machine-checked"
        )
        ic_var_label = "variants (settings, inputs)"
        ic_rep_cells = []

    banner = _l3_verification_banner(t3_manifest=t3_manifest, store_verified=store_verified)
    t1_sha = str(badge.get("t1_sha256") or "")
    t2_sha = str(badge.get("t2_sha256") or "")
    t3_sha = str(report.get("bundle_sha256") or "")
    layer_key = str(layer or "all").strip() or "all"
    l0_lines: list[str] = [
        f"# Comparison Report: `{report['record_id']}`",
        "",
        *(f"**{line}**  " for line in (graded_line(report), *run_by_lines(report))),
        "",
        f"- **L0 verdict:** {_overall_verdict_label(report)}",
        f"- **L0 evidence level:** {report.get('evidence_level', 'self_reported')}",
        *(
            [
                f"- **L0 same-agent rule:** {same_agent_rule_text(str(report['same_agent_rule']))}",
                f"- **L0 negative controls:** {CALL_RECORDS_CAVEAT}",
                *(f"- **L0 control not tied to a run:** {ln}" for ln in _untied_lines(report)),
                *(f"- **L0 calls that raised:** {ln}" for ln in _raised_lines(report)),
            ]
            if report.get("same_agent_rule")
            else []
        ),
        f"- **L0 integrity:** {banner}",
        f"- **L0 versions:** standard `{report.get('standard_version', '1.0.0')}`, probe contract `{report.get('probe_contract_version', get_probe_contract_version())}`",
        f"- **L0 T1 hash:** `{t1_sha[:12]}`",
        f"- **L0 T2 hash:** `{t2_sha[:12]}`",
        f"- **L0 T3 hash:** `{t3_sha[:12]}`",
        f"- **T0 Badge:** `{badge['t0']}`",
        f"- **T1 Badge:** `{badge['t1']}`",
        *_format_t1_group_lines_md(str(badge["t1"])),
        f"- **Versions:** standard `{report.get('standard_version', '1.0.0')}`, probe contract `{report.get('probe_contract_version', get_probe_contract_version())}`",
        f"- **Evidence level:** {report.get('evidence_level', 'self_reported')}",
        f"- **Implementation:** `{tool['name']}@{impl_rev_disp}` ({tool['licence']})",
        *(f"- {note}" for note in _undetermined_notes(report)),
        f"- **{_COPIED_CODE_NOTE[0]}:** {_COPIED_CODE_NOTE[1]}",
        f"- **Coverage:** {counts['passing']}/{counts['required']} passing "
        f"(not_run={counts['not_run']}, not_covered={counts['not_covered']}, waived={counts['waived']})",
        f"- **Input classes ({ic_var_label}):** {ic_line}",
        f"- **Prior records on pair:** {_format_prior_records_summary(report['prior_records_on_pair'])}",
        *([f"- **Weights provenance:** {weights_prov}"] if weights_prov is not None else []),
    ]

    l1_lines: list[str] = []
    est_block = report.get("what_this_run_can_and_cannot_establish")
    if isinstance(est_block, Mapping):
        l1_lines.extend(["", "## What this run can and cannot establish", ""])
        for item in est_block.get("can_establish") or ():
            l1_lines.append(f"- Can establish: {item}")
        for item in est_block.get("cannot_establish") or ():
            l1_lines.append(f"- Cannot establish: {item}")
    t1_text = str(badge["t1"])
    if _risk_box_needed(report, t1_text):
        risk_bits = list(split_t1_groups(t1_text)["risk"])
        raw_pmeta = report.get("parity_metadata")
        pmeta = raw_pmeta if isinstance(raw_pmeta, Mapping) else {}
        if pmeta.get("has_dirty_evidence_run"):
            risk_bits.append("dirty evidence runs")
        if pmeta.get("registry_unverified"):
            risk_bits.append("registry unverified")
        l1_lines.extend(
            ["", "## Risk / Caveat Flags", "", f"- {' · '.join(risk_bits) or 'see T1'}"]
        )

    if report.get("negative_control_problems"):
        l1_lines.extend(["", "## Negative controls that did not count", ""])
        l1_lines.extend(f"- {ln}" for ln in _control_lines(report))

    if report.get("inputs_not_held"):
        l1_lines.extend(["", "## Inputs not held", "", str(report["inputs_not_held"])])

    if report.get("raised_calls"):
        l1_lines.extend(["", "## Calls that raised", ""])
        l1_lines.extend(f"- {ln}" for ln in _raised_lines(report))

    if _stored_mask_lines(report):
        l1_lines.extend(["", "## Stored masks", ""])
        l1_lines.extend(f"- {ln}" for ln in _stored_mask_lines(report))

    if again := rerun_note(report):
        l1_lines.extend(["", "## Running a cell again", "", again[0], "", *again[1:]])

    blocking, exceptions = _problem_cells(cells)
    l1_lines.extend(["", "## Cell Spotlight", ""])
    if not blocking and not exceptions:
        l1_lines.append("- All cells pass.")
    else:
        if blocking:
            l1_lines.append("- **Blocking problems:**")
            for cell in blocking:
                l1_lines.append(f"  - {_spotlight_md(cell)}")
        if exceptions:
            l1_lines.append("- **Non-passing exceptions:**")
            for cell in exceptions:
                l1_lines.append(f"  - {_spotlight_md(cell)}")

    l2_lines: list[str] = []
    if ic_rep_cells:
        l2_lines.extend(["", "## Input Classes", ""])
        for rc in ic_rep_cells:
            l2_lines.append(
                f"- `{rc.get('cell_id')}` (verdict={rc.get('verdict')}, "
                f"counted={rc.get('counted')}): "
                + (
                    f"asserter={rc.get('asserter')}, role={rc.get('role')}, "
                    f"covers={rc.get('covers')}, not_covers={rc.get('not_covers')}"
                    if rc.get("has_assertion")
                    else (
                        "representative (declared, no registered corpus)"
                        if not rc.get("registered_corpus")
                        else "representative (declared, no assertion)"
                    )
                )
            )
    l2_lines.extend(["", "## Uses", ""])
    raw_decl_metrics = report.get("declared_metrics")
    decl_metrics: Mapping[str, Any] = (
        raw_decl_metrics if isinstance(raw_decl_metrics, Mapping) else {}
    )
    for u in report.get("uses", []):
        uid = str(u.get("id", ""))
        dm = decl_metrics.get(uid) if isinstance(decl_metrics.get(uid), Mapping) else None
        if dm is not None:
            pin_s = (
                f"sha256={dm.get('sha256', '')[:12]}" if dm.get("sha256") else dm.get("impl", "")
            )
            kw_s = canonical_json(dm.get("kwargs") or {})
            l2_lines.append(
                f"- `{u['id']}` ({u['parity_kind']}): {u['purpose']} — metric `{u['metric']['id']}` "
                f"[source={dm.get('source')}, {pin_s}, kwargs=`{kw_s}`]"
            )
        else:
            l2_lines.append(
                f"- `{u['id']}` ({u['parity_kind']}): {u['purpose']} — metric `{u['metric']['id']}`"
            )

    l2_lines.extend(
        [
            "",
            "## Cell Verdict Matrix",
            "",
            "| cell_id | component | use | tier | pairing | kind | verdict | max_abs_diff | flags | tolerance_ref | evidence_run_ids | discrepancy_ids | waiver_id |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
    )
    waivers = report.get("waivers") or ()
    instrumentation = _report_instrumentation(report)
    problem_cells = [c for c in cells if str(c.get("verdict")) != "pass"]
    passing_cells = [c for c in cells if str(c.get("verdict")) == "pass"]
    ordered_cells = problem_cells + passing_cells
    for c in ordered_cells:
        ktxt = format_kind_set(
            [c["declared_kind"]],
            fallback_from=c.get("fallback_from"),
            incompat_class=c.get("incompatibility_class"),
        )
        max_abs = c.get("metric_values", {}).get("max_abs_diff")
        abs_s = f"{max_abs:.3e}" if isinstance(max_abs, (int, float)) else "—"
        flags_s = ", ".join(c.get("flags", [])) or "—"
        l2_lines.append(
            f"| `{_md_cell(c['cell_id'])}` | `{_md_cell(c['component_id'])}` | `{_md_cell(c['use_id'])}` | "
            f"{_md_cell(c['data_tier'])} | {_md_cell(c['pairing'])} | {_md_cell(ktxt)} | "
            f"**{_md_cell(c['verdict'])}** | {_md_cell(abs_s)} | {_md_cell(flags_s)} | "
            f"{_md_cell(c.get('tolerance_ref') or '—')} | {_md_cell(_fmt_seq(c.get('evidence_run_ids')))} | "
            f"{_md_cell(_fmt_seq(c.get('discrepancy_ids')))} | {_md_cell(_cell_waiver_id(c, waivers, instrumentation=instrumentation))} |"
        )

    l2_lines.extend(["", "## Five Worst Cells", ""])
    for c in _worst_cells(cells):
        max_abs = c.get("metric_values", {}).get("max_abs_diff")
        abs_s = f"{max_abs:.3e}" if isinstance(max_abs, (int, float)) else "n/a"
        l2_lines.append(
            f"- `{c['cell_id']}` (`{c['use_id']}`): **{c['verdict']}** (max_abs_diff={abs_s})"
        )

    comp_details = _resolved_component_details(report)
    l2_lines.extend(
        [
            "",
            "## Per-Component Detail",
            "",
            *(
                f"- **Order unknown:** {str(r).removeprefix('order unknown: ')}"
                for r in report.get("order_unknown") or ()
            ),
            *(
                [f"- **Registration:** {said}"]
                if (said := _retrospective_after_retiring_note(report))
                else []
            ),
            f"- **First divergence:** {_format_first_divergence_summary(report.get('first_divergence', 'not computed'))}",
            *(f"- **{label}:** {said}" for label, said in _not_found_notes(report)),
            f"- **Consistency flags:** {len(report.get('consistency_flags') or ())}",
            "",
        ]
    )
    for cd in comp_details:
        vcounts = cd.get("verdict_counts") or {}
        flags_txt = (
            ", ".join(
                str(f.get("flag"))
                for f in (cd.get("consistency_flags") or ())
                if isinstance(f, Mapping)
            )
            or "none"
        )
        fd_note = " [first_divergence]" if cd.get("is_first_divergence") else ""
        l2_lines.append(
            f"- `{cd['id']}` (role={cd.get('role')}, kind={cd.get('kind')}, parent={cd.get('parent') or 'root'}){fd_note}: "
            f"cells={cd.get('cell_count', 0)}, pass={vcounts.get('pass', 0)}, fail={vcounts.get('fail', 0)}, "
            f"consistency_flags={flags_txt}"
        )

    ss_obj = report.get("shared_stages")
    l2_lines.extend(["", "## Shared Stages", ""])
    if isinstance(ss_obj, Mapping):
        if int(ss_obj.get("declared_count") or 0) == 0:
            l2_lines.append(
                f"- {ss_obj.get('statement') or 'No shared stages declared (this is not a claim that none exists).'}"
            )
        else:
            for st in ss_obj.get("stages") or ():
                if not isinstance(st, Mapping):
                    continue
                fl = ", ".join(str(x) for x in (st.get("flags") or ())) or "none"
                l2_lines.append(
                    f"- `{st.get('id')}` (`{st.get('name')}`): library `{st.get('library')}` "
                    f"version `{st.get('version')}`, env_match=`{st.get('environment_match')}`, flags={fl}"
                )
                l2_lines.append(f"  - {st.get('statement')}")
    else:
        l2_lines.append("- No shared stages declared (this is not a claim that none exists).")

    ml_obj = report.get("metric_ledger", "not computed")
    l2_lines.extend(["", "## Metric Ledger", ""])
    if isinstance(ml_obj, Mapping):
        l2_lines.append(f"- **All valid:** {ml_obj.get('all_valid')}")
        for u_item in ml_obj.get("uses") or ():
            if isinstance(u_item, Mapping):
                l2_lines.append(
                    f"- `{u_item.get('use_id')}`: metric=`{u_item.get('metric_id')}` "
                    f"(valid={u_item.get('precedent_valid')}, followed={u_item.get('followed')})"
                )
    else:
        l2_lines.append(f"- {ml_obj}")

    prov_obj = report.get("provenance", "not computed")
    l2_lines.extend(["", "## Provenance", ""])
    if isinstance(prov_obj, Mapping):
        l2_lines.append(
            f"- **Clean-room:** {prov_obj.get('clean_room')}, "
            f"level_claimed={prov_obj.get('level_claimed')}, "
            f"level_achieved={_level_achieved_text(prov_obj)}"
        )
        for mod in prov_obj.get("modules") or ():
            if isinstance(mod, Mapping):
                l2_lines.append(
                    f"- `{mod.get('module')}`: relationship={mod.get('relationship')}, "
                    f"upstream=`{mod.get('upstream')}`"
                )
    else:
        l2_lines.append(f"- {prov_obj}")

    lineage = report.get("chained_lineage")
    if isinstance(lineage, list) and lineage:
        l2_lines.extend(["", "## Chained Lineage", ""])
        for hop in lineage:
            if isinstance(hop, Mapping):
                l2_lines.append(
                    f"- `{hop.get('base_record', 'unknown')}` status={hop.get('status', 'unknown')} "
                    f"({hop.get('repo_commit_agreement', 'unknown')}: {hop.get('note', '')})"
                )

    l2_lines.extend(
        _render_t2_traceability_markdown(
            report, t3_manifest=t3_manifest, withheld_reasons=withheld_reasons
        )
    )

    l3_lines: list[str] = [
        "",
        "## L3 Verification",
        "",
        f"- {banner}",
        f"- **L3 T1 SHA-256:** `{t1_sha}`",
        f"- **L3 T2 Body SHA-256:** `{t2_sha}`",
        f"- **L3 T3 Bundle SHA-256:** `{t3_sha}`",
        f"- **T2 Hash:** `{t2_sha}`",
        f"- **T3 Bundle Hash:** `{t3_sha}`",
    ]

    lines: list[str] = list(l0_lines)
    if layer_key in {"L1", "L2", "L3", "all"}:
        lines.extend(l1_lines)
    if layer_key in {"L2", "L3", "all"}:
        lines.extend(l2_lines)
    if layer_key in {"L3", "all"}:
        lines.extend(l3_lines)
    section_key = str(section or "").strip()
    if section_key:
        lines = _slice_markdown_section(lines, section_key)

    rendered = "\n".join(lines) + "\n"
    lint_issues = _generated_report_lint_issues(
        report,
        checks_pending=checks_pending,
        chrome=_live_generated_chrome_from_markdown(rendered),
    )
    if lint_issues:
        raise ReportLintError("; ".join(lint_issues))
    return rendered


_VERDICT_COLORS: dict[str, str] = {
    "pass": "#dff5e1",
    "fail": "#fde0e0",
    "not_run": "#f0f0f0",
    "not_covered": "#fff3cd",
    "waived": "#e6ecf5",
    "inconclusive": "#ffe5cc",
    "contested": "#f3d9fa",
    "declared_deviation": "#e0f2fe",
}


def _html_t1_groups(t1: str, esc: Callable[[Any], str]) -> str:
    groups = split_t1_groups(t1)
    risk_html = (
        f"<div><strong>Risk / Caveat Flags:</strong> {esc(' · '.join(groups['risk']))}</div>"
        if groups["risk"]
        else ""
    )
    return (
        '<div class="badge">'
        f"<div><strong>Verdict &amp; Clauses:</strong> {esc(' · '.join(groups['verdict']) or '—')}</div>"
        f"{risk_html}"
        f"<div><strong>Provenance &amp; Contract Metadata:</strong> {esc(' · '.join(groups['provenance']) or '—')}</div>"
        "</div>"
    )


def _html_details(title: str, body: str) -> str:
    return f"<details><summary>{title}</summary>{body}</details>"


_HTML_T2_SKIP_TITLES = frozenset(
    {
        "Discrepancies",
        "Tolerances & Thresholds",
        "Waivers & Not-Covered Cells",
        "Amendments & Dual-Display Lineage",
    }
)


def _html_t2_traceability(
    report: Mapping[str, Any],
    esc: Callable[[Any], str],
    *,
    t3_manifest: Mapping[str, Any] | None = None,
    withheld_reasons: Mapping[str, Any] | None = None,
) -> str:
    md_lines = _render_t2_traceability_markdown(
        report, t3_manifest=t3_manifest, withheld_reasons=withheld_reasons
    )
    sections: list[tuple[str, list[str]]] = []
    current_title = ""
    current_body: list[str] = []
    for line in md_lines:
        if line.startswith("## "):
            if current_title:
                sections.append((current_title, current_body))
            current_title = line[3:]
            current_body = []
        elif line:
            current_body.append(line)
    if current_title:
        sections.append((current_title, current_body))
    chunks: list[str] = []
    for title, body in sections:
        if title in _HTML_T2_SKIP_TITLES:
            continue
        items = "".join(f"<li>{esc(ln.lstrip('- ').lstrip())}</li>" for ln in body)
        chunks.append(_html_details(esc(title), f"<ul>{items}</ul>"))
    return "".join(chunks)


def render_report_html(
    report: Mapping[str, Any],
    *,
    t3_manifest: Mapping[str, Any] | None = None,
    withheld_reasons: Mapping[str, Any] | None = None,
    store_verified: bool = False,
    collapse_passing_after: int = 25,
) -> str:
    """Render deterministic self-contained HTML summary + verdict matrix strictly from report JSON (§9.2)."""
    verify_report_tier_chain_in_memory(report)
    shown_t0, shown_t1 = display_badge(report)
    badge = {**report["badge"], "t0": shown_t0, "t1": shown_t1}
    tool = report["tool"]
    impl_rev_disp = format_impl_revision(str(tool["revision"]))
    counts = report["cell_counts"]
    cells = report["cells"]
    clauses_list = report.get("clauses", [])
    checks_pending = (not clauses_list) or any(
        cl["axes"]["assurance"]["value"] == "PROVISIONAL" for cl in clauses_list
    )

    def _e(v: Any) -> str:
        return html.escape(str(v), quote=True)

    def _link(prefix: str, raw: Any, label: Any | None = None) -> str:
        raw_s = str(raw)
        href = _bth_anchor(prefix, raw_s)
        text = raw_s if label is None else str(label)
        return f'<a href="#{_e(href)}">{_e(text)}</a>'

    weights_prov = _weights_provenance_text(report)
    weights_prov_html = (
        f"<li><strong>Weights provenance:</strong> {_e(weights_prov)}</li>"
        if weights_prov is not None
        else ""
    )
    ic_obj = report.get("input_classes")
    if isinstance(ic_obj, Mapping):
        ic_line = str(ic_obj.get("line") or "input classes: 0 of 4 (not declared)")
        ic_var_label = str(ic_obj.get("variants_label") or "variants (settings, inputs)")
        ic_rep_cells = [
            rc for rc in (ic_obj.get("representative_cells") or ()) if isinstance(rc, Mapping)
        ]
    elif isinstance(ic_obj, str):
        ic_line = ic_obj
        ic_var_label = "variants (settings, inputs)"
        ic_rep_cells = []
    else:
        ic_line = (
            "input classes: 0 of 4 (not declared); assertion text and axes are not machine-checked"
        )
        ic_var_label = "variants (settings, inputs)"
        ic_rep_cells = []
    if ic_rep_cells:
        ic_items_html = "".join(
            f"<li><code>{_e(rc.get('cell_id'))}</code> (verdict={_e(rc.get('verdict'))}, "
            f"counted={_e(rc.get('counted'))}): "
            + (
                f"asserter={_e(rc.get('asserter'))}, role={_e(rc.get('role'))}, "
                f"covers={_e(rc.get('covers'))}, not_covers={_e(rc.get('not_covers'))}"
                if rc.get("has_assertion")
                else (
                    "representative (declared, no registered corpus)"
                    if not rc.get("registered_corpus")
                    else "representative (declared, no assertion)"
                )
            )
            + "</li>"
            for rc in ic_rep_cells
        )
        ic_rep_section_html = f"<h2>Input Classes</h2><ul>{ic_items_html}</ul>"
    else:
        ic_rep_section_html = ""
    if report.get("order_unknown"):
        items = "".join(
            f"<li>{_e(str(r).removeprefix('order unknown: '))}</li>" for r in report["order_unknown"]
        )
        order_section_html = f"<h2>Order unknown</h2><ul>{items}</ul>"
    else:
        order_section_html = ""
    for label, note in _not_found_notes(report):
        order_section_html += f"<p><strong>{_e(label)}:</strong> {_e(note)}</p>"
    if said := _retrospective_after_retiring_note(report):
        order_section_html += f"<p><strong>Registration:</strong> {_e(said.replace('`', ''))}</p>"

    waivers = report.get("waivers") or ()
    instrumentation = _report_instrumentation(report)
    banner = _l3_verification_banner(t3_manifest=t3_manifest, store_verified=store_verified)
    t1_sha = str(badge.get("t1_sha256") or "")
    t2_sha = str(badge.get("t2_sha256") or "")
    t3_sha = str(report.get("bundle_sha256") or "")

    def _cell_row(c: Mapping[str, Any]) -> str:
        verdict = str(c["verdict"])
        bg = _VERDICT_PILLS.get(verdict, {}).get("bg") or _VERDICT_COLORS.get(verdict, "#ffffff")
        ktxt = format_kind_set(
            [c["declared_kind"]],
            fallback_from=c.get("fallback_from"),
            incompat_class=c.get("incompatibility_class"),
        )
        max_abs = c.get("metric_values", {}).get("max_abs_diff")
        abs_s = f"{max_abs:.3e}" if isinstance(max_abs, (int, float)) else "—"
        flags_s = ", ".join(c.get("flags", [])) or "—"
        cell_id = str(c["cell_id"])
        anchor = _bth_anchor("cell", cell_id)
        tol = c.get("tolerance_ref")
        tol_html = _link("tol", tol) if tol else "—"
        run_ids = c.get("evidence_run_ids") or ()
        if isinstance(run_ids, Sequence) and not isinstance(run_ids, (str, bytes)):
            runs_html = ", ".join(_link("run", rid) for rid in run_ids if str(rid)) or "—"
        else:
            runs_html = _e(_fmt_seq(run_ids))
        disc_ids = c.get("discrepancy_ids") or ()
        if isinstance(disc_ids, Sequence) and not isinstance(disc_ids, (str, bytes)):
            discs_html = ", ".join(_link("disc", did) for did in disc_ids if str(did)) or "—"
        else:
            discs_html = _e(_fmt_seq(disc_ids))
        waiver_id = _cell_waiver_id(c, waivers, instrumentation=instrumentation)
        waiver_html = _link("waiver", waiver_id) if waiver_id not in ("", "—") else "—"
        return (
            f'<tr id="{_e(anchor)}" data-bth-entity="cell" data-bth-id="{_e(cell_id)}" '
            f'data-bth-verdict="{_e(verdict)}" style="background:{bg}">'
            f"<td><code>{_e(cell_id)}</code></td>"
            f"<td><code>{_e(c['component_id'])}</code></td>"
            f"<td><code>{_e(c['use_id'])}</code></td>"
            f"<td>{_e(c['data_tier'])}</td>"
            f"<td>{_e(c['pairing'])}</td>"
            f"<td>{_e(ktxt)}</td>"
            f"<td>{_verdict_pill_html(verdict, _e)}</td>"
            f"<td>{_e(abs_s)}</td>"
            f"<td>{_e(flags_s)}</td>"
            f"<td>{tol_html}</td>"
            f"<td>{runs_html}</td>"
            f"<td>{discs_html}</td>"
            f"<td>{waiver_html}</td>"
            f"</tr>"
        )

    problem_rows: list[str] = []
    passing_rows: list[str] = []
    for c in cells:
        if not isinstance(c, Mapping):
            continue
        row = _cell_row(c)
        if str(c.get("verdict")) == "pass":
            passing_rows.append(row)
        else:
            problem_rows.append(row)
    collapse_n = max(0, int(collapse_passing_after))
    if passing_rows and len(passing_rows) > collapse_n:
        matrix_body = (
            "".join(problem_rows)
            + f'<tr><td colspan="13"><details><summary>Passing cells ({len(passing_rows)})</summary>'
            + '<table><tbody>'
            + "".join(passing_rows)
            + "</tbody></table></details></td></tr>"
        )
    else:
        matrix_body = "".join(problem_rows) + "".join(passing_rows)

    blocking, exceptions = _problem_cells(cells)
    if not blocking and not exceptions:
        spotlight_html = "<p>All cells pass.</p>"
    else:
        spot_items: list[str] = []
        for group_name, group in (("Blocking problems", blocking), ("Non-passing exceptions", exceptions)):
            if not group:
                continue
            spot_items.append(f"<li><strong>{_e(group_name)}</strong><ul>")
            for cell in group:
                cid = str(cell.get("cell_id") or "")
                spot_id = _bth_anchor("spot-cell", cid)
                cell_href = _bth_anchor("cell", cid)
                extras: list[str] = []
                if cell.get("tolerance_ref"):
                    extras.append(_link("tol", cell.get("tolerance_ref")))
                for did in cell.get("discrepancy_ids") or ():
                    extras.append(_link("disc", did))
                wid = _cell_waiver_id(cell, waivers, instrumentation=instrumentation)
                if wid not in ("", "—"):
                    extras.append(_link("waiver", wid))
                extra_s = (" · " + " · ".join(extras)) if extras else ""
                if why := cell_problem_text(cell):
                    extra_s = f" — {_e(why)}{extra_s}"
                spot_items.append(
                    f'<li id="{_e(spot_id)}" data-bth-entity="cell" data-bth-id="{_e(cid)}" '
                    f'data-bth-verdict="{_e(cell.get("verdict"))}">'
                    f'<a href="#{_e(cell_href)}"><code>{_e(cid)}</code></a> '
                    f"{_verdict_pill_html(str(cell.get('verdict')), _e)}{extra_s}</li>"
                )
            spot_items.append("</ul></li>")
        spotlight_html = f"<ul>{''.join(spot_items)}</ul>"

    worst_items: list[str] = []
    for c in _worst_cells(cells):
        max_abs = c.get("metric_values", {}).get("max_abs_diff")
        abs_s = f"{max_abs:.3e}" if isinstance(max_abs, (int, float)) else "n/a"
        worst_items.append(
            f"<li><code>{_e(c['cell_id'])}</code> ({_e(c['use_id'])}): "
            f"{_verdict_pill_html(str(c['verdict']), _e)} (max_abs_diff={_e(abs_s)})</li>"
        )
    worst_html = "".join(worst_items)
    comp_items: list[str] = []
    for cd in _resolved_component_details(report):
        flags_txt = (
            ", ".join(
                str(f.get("flag"))
                for f in (cd.get("consistency_flags") or ())
                if isinstance(f, Mapping)
            )
            or "none"
        )
        fd_note = " <strong>[first_divergence]</strong>" if cd.get("is_first_divergence") else ""
        comp_items.append(
            f"<li><code>{_e(cd['id'])}</code> (role={_e(cd.get('role'))}, kind={_e(cd.get('kind'))}, "
            f"parent={_e(cd.get('parent') or 'root')}){fd_note}: "
            f"cells={_e(cd.get('cell_count', 0))}, pass={_e((cd.get('verdict_counts') or {}).get('pass', 0))}, "
            f"fail={_e((cd.get('verdict_counts') or {}).get('fail', 0))}, "
            f"consistency_flags={_e(flags_txt)}</li>"
        )
    comp_details_html = "".join(comp_items)
    ss_obj = report.get("shared_stages")
    if isinstance(ss_obj, Mapping):
        if int(ss_obj.get("declared_count") or 0) == 0:
            ss_html = f"<p>{_e(ss_obj.get('statement') or 'No shared stages declared (this is not a claim that none exists).')}</p>"
        else:
            ss_items = "".join(
                f"<li><code>{_e(st.get('id'))}</code> (<code>{_e(st.get('name'))}</code>): "
                f"library <code>{_e(st.get('library'))}</code> version <code>{_e(st.get('version'))}</code>, "
                f"env_match=<code>{_e(st.get('environment_match'))}</code>, "
                f"flags={_e(', '.join(str(x) for x in (st.get('flags') or ())) or 'none')}<br>"
                f"{_e(st.get('statement'))}</li>"
                for st in (ss_obj.get("stages") or ())
                if isinstance(st, Mapping)
            )
            ss_html = f"<ul>{ss_items}</ul>"
    else:
        ss_html = "<p>No shared stages declared (this is not a claim that none exists).</p>"

    ml_obj = report.get("metric_ledger", "not computed")
    if isinstance(ml_obj, Mapping):
        ml_items = "".join(
            f"<li><code>{_e(u.get('use_id'))}</code>: metric=<code>{_e(u.get('metric_id'))}</code> "
            f"(valid={_e(u.get('precedent_valid'))}, followed={_e(u.get('followed'))})</li>"
            for u in (ml_obj.get("uses") or ())
            if isinstance(u, Mapping)
        )
        ml_html = f"<p>All valid: {_e(ml_obj.get('all_valid'))}</p><ul>{ml_items}</ul>"
    else:
        ml_html = f"<p>{_e(ml_obj)}</p>"

    prov_obj = report.get("provenance", "not computed")
    if isinstance(prov_obj, Mapping):
        prov_items = "".join(
            f"<li><code>{_e(m.get('module'))}</code>: relationship={_e(m.get('relationship'))}, "
            f"upstream=<code>{_e(m.get('upstream'))}</code></li>"
            for m in (prov_obj.get("modules") or ())
            if isinstance(m, Mapping)
        )
        prov_html = (
            f"<p>Clean-room={_e(prov_obj.get('clean_room'))}, "
            f"level_claimed={_e(prov_obj.get('level_claimed'))}, "
            f"level_achieved={_e(_level_achieved_text(prov_obj))}</p>"
            f"<ul>{prov_items}</ul>"
        )
    else:
        prov_html = f"<p>{_e(prov_obj)}</p>"

    tols = [t for t in (report.get("tolerances") or ()) if isinstance(t, Mapping)]
    tol_items = "".join(
        f'<li id="{_e(_bth_anchor("tol", str(t.get("id") or idx)))}" data-bth-entity="tolerance" '
        f'data-bth-id="{_e(t.get("id") or idx)}"><code>{_e(t.get("id"))}</code> '
        f"basis={_e(t.get('basis'))} atol={_e(t.get('atol'))} rtol={_e(t.get('rtol'))}</li>"
        for idx, t in enumerate(tols)
    ) or "<li>No tolerances declared.</li>"

    disc = report.get("discrepancies")
    disc_entries = []
    if isinstance(disc, Mapping):
        disc_entries = [e for e in (disc.get("entries") or ()) if isinstance(e, Mapping)]
    disc_item_bits: list[str] = []
    for idx, e in enumerate(disc_entries):
        disc_id = str(e.get("id") or idx)
        jdg = str(e.get("judgement_id") or "").strip()
        jdg_html = (
            f' <span id="{_e(_bth_anchor("jdg", jdg))}">judgement {_e(jdg)}</span>' if jdg else ""
        )
        linked = e.get("linked_cell_ids") or ()
        back_bits: list[str] = []
        if isinstance(linked, Sequence) and not isinstance(linked, (str, bytes)):
            for cid in linked:
                cid_s = str(cid).strip()
                if cid_s:
                    back_bits.append(
                        f'<a href="#{_e(_bth_anchor("cell", cid_s))}"><code>{_e(cid_s)}</code></a>'
                    )
        back_html = (" cells=" + ", ".join(back_bits)) if back_bits else ""
        disc_item_bits.append(
            f'<li id="{_e(_bth_anchor("disc", disc_id))}" data-bth-entity="discrepancy" '
            f'data-bth-id="{_e(disc_id)}"><code>{_e(e.get("id"))}</code> '
            f"kind={_e(e.get('kind'))} reason={_e(e.get('reason') or '—')}{jdg_html}{back_html}</li>"
        )
    if isinstance(disc, str) and disc.strip():
        disc_item_bits.append(f'<li data-bth-entity="discrepancy">{_e(disc)}</li>')
    disc_items = "".join(disc_item_bits) or "<li>No discrepancy entries.</li>"

    waiver_maps = [w for w in waivers if isinstance(w, Mapping)]
    waiver_item_bits: list[str] = []
    for idx, w in enumerate(waiver_maps):
        wid = str(w.get("id") or w.get("judgement_id") or idx)
        jdg = str(w.get("judgement_id") or "").strip()
        jdg_html = (
            f' <span id="{_e(_bth_anchor("jdg", jdg))}">judgement {_e(jdg)}</span>' if jdg else ""
        )
        waiver_item_bits.append(
            f'<li id="{_e(_bth_anchor("waiver", wid))}" '
            f'data-bth-entity="waiver" data-bth-id="{_e(wid)}">'
            f"waiver <code>{_e(w.get('id') or w.get('judgement_id') or 'waiver')}</code> "
            f"reason_code={_e(_waiver_reason_fields(w)[0])} reason_text={_e(_waiver_reason_fields(w)[1])}"
            f"{jdg_html}</li>"
        )
    waiver_items = "".join(waiver_item_bits) or "<li>No waivers declared.</li>"

    raw_amendments = report.get("amendments")
    amendments = raw_amendments if isinstance(raw_amendments, list) else []
    amend_item_bits: list[str] = []
    for idx, item in enumerate(amendments):
        if not isinstance(item, Mapping):
            continue
        aid = str(item.get("entry_id") or item.get("amendment_id") or item.get("id") or idx)
        jdg = str(
            item.get("judgement_id") or item.get("amendment_judgement_id") or ""
        ).strip()
        jdg_html = (
            f' <span id="{_e(_bth_anchor("jdg", jdg))}">judgement {_e(jdg)}</span>' if jdg else ""
        )
        amend_item_bits.append(
            f'<li id="{_e(_bth_anchor("amend", aid))}" '
            f'data-bth-entity="amendment" data-bth-id="{_e(aid)}">'
            f"<code>{_e(aid)}</code>{jdg_html}</li>"
        )
    amend_items = "".join(amend_item_bits) or "<li>0 amendments</li>"

    ref_items: list[str] = []
    for idx, ref in enumerate(report.get("references") or ()):
        if not isinstance(ref, Mapping):
            continue
        rid = str(ref.get("id") or idx)
        ident = ref.get("identity") if isinstance(ref.get("identity"), Mapping) else {}
        href_src = None
        if isinstance(ident, Mapping):
            for key in ("repo", "url", "homepage"):
                href_src = _https_href(ident.get(key))
                if href_src:
                    break
        if href_src is None:
            href_src = _https_href(ref.get("url") or ref.get("repo"))
        label = _e(rid)
        if href_src:
            label = f'<a href="{_e(href_src)}" rel="noopener noreferrer">{_e(rid)}</a>'
        entity = "chained-record" if str(ref.get("kind")) == "chained_record" else "reference"
        prefix = "chain" if entity == "chained-record" else "ref"
        ref_items.append(
            f'<li id="{_e(_bth_anchor(prefix, rid))}" data-bth-entity="{entity}" data-bth-id="{_e(rid)}">'
            f"{label} kind={_e(ref.get('kind'))}</li>"
        )
    tool_repo_href = _https_href(tool.get("repo"))
    tool_repo_html = (
        f'<a href="{_e(tool_repo_href)}" rel="noopener noreferrer">{_e(tool.get("repo"))}</a>'
        if tool_repo_href
        else _e(tool.get("repo"))
    )
    uses_items = "".join(
        f"<li><code>{_e(u.get('id'))}</code> ({_e(u.get('parity_kind'))}): {_e(u.get('purpose'))}</li>"
        for u in (report.get("uses") or ())
        if isinstance(u, Mapping)
    )
    raw_env = report.get("environment")
    env = raw_env if isinstance(raw_env, Mapping) else {}
    run_items = "".join(
        f'<li id="{_e(_bth_anchor("run", str(run.get("run_id") or idx)))}" data-bth-entity="evidence-run" '
        f'data-bth-id="{_e(run.get("run_id") or idx)}"><code>{_e(run.get("run_id"))}</code> '
        f"status={_e(run.get('status'))} outcome={_e(run.get('outcome'))} "
        f"validity={_e(run.get('validity_state'))} dirty={_e(run.get('git_dirty'))}</li>"
        for idx, run in enumerate(env.get("evidence_runs") or ())
        if isinstance(run, Mapping)
    ) or "<li>No evidence runs.</li>"

    t3_summary = _t3_members_for_render(report, t3_manifest, withheld_reasons=withheld_reasons)
    if isinstance(t3_summary, Mapping):
        t3_member_html = (
            f"<p>T3 members: present={_e(t3_summary.get('present', 0))}, "
            f"absent={_e(t3_summary.get('absent', 0))}, withheld={_e(t3_summary.get('withheld', 0))}, "
            f"metadata_only={_e(t3_summary.get('metadata_only', 0))}</p><ul>"
            + "".join(
                f'<li id="{_e(_bth_anchor("t3m", str(m.get("full_id") or m.get("id") or "")))}" '
                f'data-bth-entity="t3-member" data-bth-id="{_e(m.get("full_id") or m.get("id"))}" '
                f'data-bth-status="{_e(m.get("status"))}">'
                f"{_e(m.get('section'))} <code>{_e(m.get('id') or '—')}</code> "
                f"status={_e(m.get('status'))}"
                + (f" reason={_e(m.get('reason'))}" if m.get("reason") else "")
                + "</li>"
                for m in (t3_summary.get("members") or ())
                if isinstance(m, Mapping)
            )
            + "</ul>"
        )
    else:
        t3_member_html = (
            f"<p>**T3 bundle:** `{_e(report.get('bundle_sha256'))}`</p>"
            "<p>T3 member verification: not computed</p>"
        )

    est_block = report.get("what_this_run_can_and_cannot_establish")
    if isinstance(est_block, Mapping) and (
        est_block.get("can_establish") or est_block.get("cannot_establish")
    ):
        est_html = (
            "<h2>What this run can and cannot establish</h2><ul>"
            + "".join(
                f"<li><strong>Can establish:</strong> {_e(it)}</li>"
                for it in (est_block.get("can_establish") or ())
            )
            + "".join(
                f"<li><strong>Cannot establish:</strong> {_e(it)}</li>"
                for it in (est_block.get("cannot_establish") or ())
            )
            + "</ul>"
        )
    else:
        est_html = ""
    if again := rerun_note(report):
        steps = "".join(f"<li>{_e(line.split('. ', 1)[1].replace('`', ''))}</li>" for line in again[1:])
        est_html += f"<h2>Running a cell again</h2><p>{_e(again[0])}</p><ol>{steps}</ol>"

    t1_groups = split_t1_groups(str(badge["t1"]))
    if _risk_box_needed(report, str(badge["t1"])):
        risk_bits = list(t1_groups["risk"])
        raw_pmeta = report.get("parity_metadata")
        pmeta = raw_pmeta if isinstance(raw_pmeta, Mapping) else {}
        if pmeta.get("has_dirty_evidence_run"):
            risk_bits.append("dirty evidence runs")
        if pmeta.get("registry_unverified"):
            risk_bits.append("registry unverified")
        risk_html = (
            '<div class="badge" data-bth-risk="1"><strong>Risk / Caveat Flags:</strong> '
            + _e(" · ".join(risk_bits) or "see T1")
            + "</div>"
        )
    else:
        risk_html = ""

    verdict_counts: dict[str, int] = {}
    for c in cells:
        if isinstance(c, Mapping):
            v = str(c.get("verdict") or "")
            verdict_counts[v] = verdict_counts.get(v, 0) + 1
    anchors = {
        "cells": {str(c.get("cell_id")): _bth_anchor("cell", str(c.get("cell_id"))) for c in cells if isinstance(c, Mapping)},
        "tolerances": {
            str(t.get("id") or idx): _bth_anchor("tol", str(t.get("id") or idx))
            for idx, t in enumerate(tols)
        },
        "discrepancies": {
            str(e.get("id") or idx): _bth_anchor("disc", str(e.get("id") or idx))
            for idx, e in enumerate(disc_entries)
        },
        "waivers": {
            str(w.get("id") or w.get("judgement_id") or idx): _bth_anchor(
                "waiver", str(w.get("id") or w.get("judgement_id") or idx)
            )
            for idx, w in enumerate(waiver_maps)
        },
    }
    nav_payload = {
        "report_meta": {
            "record_id": report.get("record_id"),
            "t1_sha256": t1_sha,
            "t2_sha256": t2_sha,
            "t3_sha256": t3_sha,
            "schema_version": report.get("schema_version"),
        },
        "verdict_counts": verdict_counts,
        "anchors": anchors,
        "problem_cells": [str(c.get("cell_id")) for c in blocking + exceptions],
    }
    nav_json = _escape_nav_json(nav_payload)
    script_hash = _csp_script_hash(_REPORT_INLINE_JS)
    csp = (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"script-src 'sha256-{script_hash}'; object-src 'none'; base-uri 'none'"
    )

    l3_store_ok = bool(store_verified and t3_manifest is not None)
    l0_pills = (
        f'<span class="bth-pill">{_e(_overall_verdict_label(report))}</span>'
        f'<span class="bth-pill">{_e(report.get("evidence_level", "self_reported"))}</span>'
        f'<span class="bth-pill">{_e("store verified" if l3_store_ok else ("T3 shown unverified" if t3_manifest is not None else "in-memory T0-T2"))}</span>'
        f'<span class="bth-pill">std {_e(report.get("standard_version", "1.0.0"))} / probe {_e(report.get("probe_contract_version", get_probe_contract_version()))}</span>'
    )

    verdict_options = "".join(
        f'<option value="{_e(v)}">{_e(v)}</option>' for v in sorted(_VERDICT_PILLS)
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{_e(csp)}">
<title>Comparison Report: {_e(report["record_id"])}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #111; }}
code {{ background: #f4f4f6; padding: 0.1rem 0.3rem; border-radius: 3px; }}
table {{ border-collapse: collapse; width: 100%; margin-top: 1rem; }}
th, td {{ border: 1px solid #d0d7de; padding: 0.4rem 0.6rem; text-align: left; font-size: 0.9rem; }}
th {{ background: #f6f8fa; }}
.badge {{ background: #f6f8fa; border: 1px solid #d0d7de; padding: 0.75rem; border-radius: 6px; margin: 0.5rem 0; font-family: monospace; }}
details {{ margin: 0.75rem 0; }}
.bth-pill {{ display: inline-block; margin: 0.15rem; padding: 0.15rem 0.45rem; border-radius: 999px; font-size: 0.85rem; }}
.bth-hash-pill button {{ font-family: monospace; }}
@media print {{ .bth-filters {{ display: none; }} details {{ display: block; }} }}
</style>
</head>
<body data-bth-record-id="{_e(report["record_id"])}" data-bth-t1-sha256="{_e(t1_sha)}" data-bth-t2-sha256="{_e(t2_sha)}" data-bth-t3-sha256="{_e(t3_sha)}">
<section id="bth-sec-top" data-bth-layer="L0">
<h1>Comparison Report: <code>{_e(report["record_id"])}</code></h1>
<p class="bth-graded-by">{"<br>".join(_e(ln) for ln in (graded_line(report), *run_by_lines(report)))}</p>
<div class="bth-l0-pills">{l0_pills} {_short_hash_pill_html(t1_sha, _e, label="T1")}</div>
<details><summary>Full T0/T1 badge</summary>
<div class="badge"><strong>T0:</strong> {_e(badge["t0"])}</div>
<div class="badge"><strong>T1:</strong> {_e(badge["t1"])}</div>
{_html_t1_groups(str(badge["t1"]), _e)}
</details>
<ul>
  <li><strong>Versions:</strong> standard <code>{_e(report.get("standard_version", "1.0.0"))}</code>, probe contract <code>{_e(report.get("probe_contract_version", get_probe_contract_version()))}</code></li>
  <li><strong>Evidence level:</strong> {_e(report.get("evidence_level", "self_reported"))}</li>
  {_control_html(report, _e)}
  <li><strong>Implementation:</strong> <code>{_e(tool["name"])}@{_e(impl_rev_disp)}</code> repo {tool_repo_html}</li>
  {"".join(f"<li>{_e(note)}</li>" for note in _undetermined_notes(report))}
  <li><strong>{_COPIED_CODE_NOTE[0]}:</strong> {_e(_COPIED_CODE_NOTE[1])}</li>
  <li><strong>Coverage:</strong> {_e(counts["passing"])}/{_e(counts["required"])} passing (not_run={_e(counts["not_run"])}, not_covered={_e(counts["not_covered"])}, waived={_e(counts["waived"])})</li>
  <li><strong>Input classes ({_e(ic_var_label)}):</strong> {_e(ic_line)}</li>
  <li><strong>Prior records on pair:</strong> {_e(_format_prior_records_summary(report["prior_records_on_pair"]))}</li>
  {weights_prov_html}
</ul>
</section>
<section id="bth-sec-triage" data-bth-layer="L1">
{est_html}
{risk_html}
<h2>Cell Spotlight</h2>
{spotlight_html}
</section>
<section id="bth-sec-matrix" data-bth-layer="L2">
{ic_rep_section_html}{order_section_html}
<h2>Cell Verdict Matrix</h2>
<div class="bth-filters"><label>Verdict filter <select id="bth-verdict-filter"><option value="">all</option>{verdict_options}</select></label></div>
<div data-bth-matrix="1"><table>
<thead><tr><th>cell_id</th><th>component</th><th>use</th><th>tier</th><th>pairing</th><th>kind</th><th>verdict</th><th>max_abs_diff</th><th>flags</th><th>tolerance_ref</th><th>evidence_run_ids</th><th>discrepancy_ids</th><th>waiver_id</th></tr></thead>
<tbody>
{matrix_body}
</tbody>
</table></div>
<h2>Five Worst Cells</h2>
<ul>{worst_html}</ul>
<details><summary>Tolerances &amp; Thresholds ({len(tols)})</summary><ul>{tol_items}</ul></details>
<details><summary>Discrepancies ({len(disc_entries)})</summary><ul>{disc_items}</ul></details>
<details><summary>Waivers &amp; Not-Covered Cells ({len(waiver_maps)})</summary><ul>{waiver_items}</ul></details>
<details><summary>Amendments &amp; Dual-Display Lineage ({len(amendments) if isinstance(amendments, list) else 0})</summary><ul>{amend_items}</ul></details>
<details><summary>References, Uses &amp; Chained Ancestor Floor ({len(ref_items)})</summary><ul>{"".join(ref_items) or "<li>No references.</li>"}{uses_items}</ul></details>
<details><summary>Components &amp; Input Classes ({len(comp_items)})</summary>
<h2>Per-Component Detail</h2>
<p><strong>First divergence:</strong> {_e(_format_first_divergence_summary(report.get("first_divergence", "not computed")))} | <strong>Consistency flags:</strong> {_e(len(report.get("consistency_flags") or ()))}</p>
<ul>{comp_details_html}</ul>
</details>
<details><summary>Shared Stages, Metric Ledger &amp; Provenance</summary>
<h2>Shared Stages</h2>
{ss_html}
<h2>Metric Ledger</h2>
{ml_html}
<h2>Provenance</h2>
{prov_html}
</details>
<details><summary>Environment, Evidence Runs &amp; Staleness ({len([r for r in (env.get("evidence_runs") or ()) if isinstance(r, Mapping)])})</summary>
<ul>{run_items}</ul>
</details>
{"".join(["<h2>Chained Lineage</h2><ul>", *[f"<li><code>{_e(h.get('base_record', 'unknown'))}</code> status={_e(h.get('status', 'unknown'))} ({_e(h.get('repo_commit_agreement', 'unknown'))}: {_e(h.get('note', ''))})</li>" for h in report.get("chained_lineage", []) if isinstance(h, Mapping)], "</ul>"]) if isinstance(report.get("chained_lineage"), list) and report.get("chained_lineage") else ""}
{_html_t2_traceability(report, _e, t3_manifest=t3_manifest, withheld_reasons=withheld_reasons)}
</section>
<section id="bth-sec-t3-bundle" data-bth-layer="L3">
<details open><summary>L3 cryptographic verification</summary>
<p>{_e(banner)}</p>
<ul id="l3-hashes">
  <li><strong>T1 SHA-256:</strong> <code>{_e(t1_sha)}</code></li>
  <li><strong>T2 Body SHA-256:</strong> <code>{_e(t2_sha)}</code></li>
  <li><strong>T3 Bundle SHA-256:</strong> <code>{_e(t3_sha)}</code></li>
</ul>
<div class="badge"><strong>T0:</strong> {_e(badge["t0"])}</div>
<div class="badge"><strong>T1:</strong> {_e(badge["t1"])}</div>
{t3_member_html}
<p><code>bth parity report verify {_e(report.get("record_id"))}</code></p>
</details>
</section>
<script type="application/json" id="bth-report-nav">{nav_json}</script>
<script type="text/javascript">{_REPORT_INLINE_JS}</script>
</body>
</html>
"""
    lint_issues = _generated_report_lint_issues(
        report,
        checks_pending=checks_pending,
        chrome=_live_generated_chrome_from_html(doc),
    )
    if lint_issues:
        raise ReportLintError("; ".join(lint_issues))
    return doc


def validate_report_structure(report: Mapping[str, Any]) -> list[ValidationIssue]:
    """Validate structural conformance of a ``parity_report.v1`` object."""
    issues: list[ValidationIssue] = []
    required_top = (
        "schema_version",
        "standard_version",
        "record_id",
        "record_sha256",
        "result_sha256",
        "parity_metadata",
        "tool",
        "references",
        "environment",
        "uses",
        "tolerances",
        "waivers",
        "components",
        "cells",
        "waived_cells",
        "not_covered_cells",
        "supplementary",
        "checks_admissibility",
        "consistency_flags",
        "first_divergence",
        "discrepancies",
        "staleness",
        "amendments",
        "audit",
        "provenance",
        "cell_counts",
        "clauses",
        "gates",
        "prior_records_on_pair",
        "evidence_level",
        "bundle_sha256",
        "generator",
        "badge",
    )
    for key in required_top:
        if key not in report or report[key] is None:
            issues.append(
                ValidationIssue(
                    f"report.{key}",
                    "REPORT_MISSING_FIELD",
                    f"missing required field 'report.{key}'",
                )
            )
    if report.get("schema_version") not in (None, REPORT_SCHEMA_VERSION):
        issues.append(
            ValidationIssue(
                "report.schema_version",
                "REPORT_SCHEMA",
                f"schema_version must be {REPORT_SCHEMA_VERSION!r}",
            )
        )
    std_ver = report.get("standard_version")
    if isinstance(std_ver, str):
        try:
            sv_res = check_schema_version(std_ver)
        except SchemaVersionError:
            issues.append(
                ValidationIssue(
                    "report.standard_version",
                    "REPORT_SCHEMA",
                    f"invalid standard_version {std_ver!r}",
                )
            )
        else:
            if not sv_res.can_read:
                issues.append(
                    ValidationIssue(
                        "report.standard_version",
                        "REPORT_UNSUPPORTED_SCHEMA_MAJOR",
                        sv_res.warning or f"unsupported newer major standard_version {std_ver!r}",
                    )
                )
    if "probe_contract_version" in report:
        pcv = report.get("probe_contract_version")
        if not isinstance(pcv, str) or not PROBE_CONTRACT_VERSION_RE.match(pcv.strip()):
            issues.append(
                ValidationIssue(
                    "report.probe_contract_version",
                    "REPORT_SCHEMA",
                    f"invalid probe_contract_version {pcv!r}",
                )
            )
    rset = report.get("reference_set")
    if rset is not None:
        if not isinstance(rset, Mapping):
            issues.append(
                ValidationIssue(
                    "report.reference_set", "REPORT_TYPE", "reference_set must be an object"
                )
            )
        else:
            for rk in ("authoritative", "authority_judgement"):
                if not isinstance(rset.get(rk), str) or not str(rset.get(rk)).strip():
                    issues.append(
                        ValidationIssue(
                            f"report.reference_set.{rk}",
                            "REPORT_MISSING_FIELD",
                            f"reference_set.{rk} must be a non-empty string",
                        )
                    )
    for hex_key in ("record_sha256", "result_sha256", "bundle_sha256"):
        val = report.get(hex_key)
        if val is not None and (
            not isinstance(val, str)
            or len(val) != 64
            or any(c not in "0123456789abcdef" for c in val)
        ):
            issues.append(
                ValidationIssue(
                    f"report.{hex_key}",
                    "REPORT_SHA256",
                    f"{hex_key} must be a 64-char lowercase hex string",
                )
            )
    badge = report.get("badge")
    if isinstance(badge, Mapping):
        for bk in ("t0", "t1", "t1_sha256", "t2_sha256"):
            if not isinstance(badge.get(bk), str) or not str(badge.get(bk)).strip():
                issues.append(
                    ValidationIssue(
                        f"report.badge.{bk}", "REPORT_BADGE", f"badge.{bk} must be non-empty string"
                    )
                )
    elif badge is not None:
        issues.append(ValidationIssue("report.badge", "REPORT_TYPE", "badge must be an object"))
    tool = report.get("tool")
    if isinstance(tool, Mapping):
        for tk in ("name", "repo", "revision", "licence"):
            if not isinstance(tool.get(tk), str) or not str(tool.get(tk)).strip():
                issues.append(
                    ValidationIssue(
                        f"report.tool.{tk}", "REPORT_TOOL", f"tool.{tk} must be non-empty string"
                    )
                )
    gen = report.get("generator")
    if isinstance(gen, Mapping):
        for gk in ("name", "version", "schema"):
            if not isinstance(gen.get(gk), str) or not str(gen.get(gk)).strip():
                issues.append(
                    ValidationIssue(
                        f"report.generator.{gk}",
                        "REPORT_GEN",
                        f"generator.{gk} must be non-empty string",
                    )
                )
    ps = report.get("parity_store")
    if ps is not None and (
        not isinstance(ps, Mapping)
        or not isinstance(ps.get("path"), str)
        or not str(ps.get("path")).strip()
        or not isinstance(ps.get("layer"), str)
        or not str(ps.get("layer")).strip()
    ):
        issues.append(
            ValidationIssue(
                "report.parity_store",
                "REPORT_STORE",
                "parity_store must have non-empty path and layer",
            )
        )
    pmeta = report.get("parity_metadata")
    if isinstance(pmeta, Mapping):
        for bool_k in ("weights_attested_only", "has_dirty_evidence_run", "in_house_only"):
            if (
                bool_k in pmeta
                and pmeta[bool_k] is not None
                and not isinstance(pmeta[bool_k], bool)
            ):
                issues.append(
                    ValidationIssue(
                        f"report.parity_metadata.{bool_k}",
                        "REPORT_TYPE",
                        f"{bool_k} must be boolean",
                    )
                )
        w_st = pmeta.get("weights_status")
        if w_st is not None and (
            not isinstance(w_st, str) or w_st not in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE
        ):
            issues.append(
                ValidationIssue(
                    "report.parity_metadata.weights_status",
                    "REPORT_ENUM",
                    f"invalid weights_status {w_st!r}",
                )
            )
        drids = pmeta.get("dirty_evidence_run_ids")
        if drids is not None and (
            not isinstance(drids, list) or any(not isinstance(x, str) for x in drids)
        ):
            issues.append(
                ValidationIssue(
                    "report.parity_metadata.dirty_evidence_run_ids",
                    "REPORT_TYPE",
                    "dirty_evidence_run_ids must be list of strings",
                )
            )
    return issues


_SHOW_LAYERS = frozenset({"L0", "L1", "L2", "L3", "all"})
_SHOW_SECTIONS = frozenset(
    {
        "triage",
        "cells",
        "tolerances",
        "discrepancies",
        "waivers",
        "amendments",
        "lineage",
        "uses",
        "shared_stages",
        "metric_ledger",
        "provenance",
        "components",
        "environment",
        "hashes",
    }
)


def _contain_under_root(path: Path, root: Path, *, label: str) -> Path:
    resolved = path.resolve()
    root_res = root.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise ParityReportVerifyError(
            f"{label} {resolved} is outside project_root {root_res}"
        ) from exc
    return resolved


def _contain_catalog_dir(path: Path, root: Path) -> Path:
    """Allow catalog_dir inside project_root or the configured/default catalog root."""
    from bathos.config import default_catalog_dir

    resolved = path.resolve()
    allowed = [root.resolve(), default_catalog_dir().resolve()]
    home_bth = (Path.home() / ".bth").resolve()
    allowed.append(home_bth)
    for base in allowed:
        try:
            resolved.relative_to(base)
            return resolved
        except ValueError:
            continue
    raise ParityReportVerifyError(
        f"catalog_dir {resolved} is outside project_root {root.resolve()} "
        f"and allowed catalog roots"
    )


def _resolve_under_root(raw: str | Path, root: Path, *, label: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = root / path
    return _contain_under_root(path, root, label=label)


def _load_withheld_reasons_from_portable(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    reasons: dict[str, str] = {}
    if not isinstance(data, Mapping):
        return reasons
    for item in data.get("withheld") or ():
        if not isinstance(item, Mapping):
            continue
        sha = str(item.get("sha256") or "").strip().lower()
        reason = str(item.get("reason") or "").strip()
        if sha:
            reasons[sha] = reason
    return reasons


def _sibling_manifest_matches(path: Path, report: Mapping[str, Any]) -> bool:
    """True when the portable manifest beside a report describes that report's record."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(obj, dict) and all(
        obj.get(k) == report.get(k) for k in ("record_id", "record_sha256")
    )


def _show_stale_note(
    report: Mapping[str, Any],
    report_path: Path,
    *,
    decl_path: Path | None,
    parity_store: str | Path,
    start_dir: Path,
) -> str:
    """Why *report* may not be the newest local result's, or that a bundle brought it."""
    from bathos.errors import ParityStoreError
    from bathos.parity.history import (  # history imports this module
        IMPORTED_DIR,
        _name_version,
        brought_by_import,
        is_imported_file,
        local_record_files,
        stale_result_note,
        this_store_results,
    )
    from bathos.parity.ledger import read_entries
    from bathos.parity.store import ParityStoreUnavailableError

    rid = str(report.get("record_id") or "")
    try:
        store, _res = require_parity_store(
            explicit=str(parity_store) if parity_store else None, start_dir=start_dir
        )
    except (ParityStoreError, ParityStoreUnavailableError, OSError, ValueError):
        store = None
    imported_root = (store.root if store else report_path.parent) / IMPORTED_DIR
    manifest = report_path.with_name("portable_manifest.json")
    if is_imported_file(report_path, imported_root) or (
        manifest.is_file() and _sibling_manifest_matches(manifest, report)
    ):
        return "IMPORTED: a bundle brought this report; this store did not grade it"
    _reports, results = local_record_files(rid, [str(decl_path)] if decl_path else [], [])
    # Results are named after the declaration, which need not match the report's name, so
    # every result here is read. One that cannot be read counts only if it shares the name.
    stem = re.sub(r"(\.v\d+)?\.parity\.report\.json$", "", report_path.name)
    named = re.compile(re.escape(stem) + r"(\.v\d+)?\.parity\.result\.json")
    for path in report_path.parent.glob("*.parity.result.json"):
        try:
            owner = json.loads(path.read_text(encoding="utf-8")).get("record_id")
        except (OSError, ValueError, AttributeError, RecursionError):
            owner = rid if named.fullmatch(path.name) else None
        if owner == rid:
            results.append((_name_version(path.name), path.resolve()))
    declaration_sha = str(report.get("record_sha256") or "").lower()
    cache: dict[Path, Any] = {}
    if store is None:
        results = [e for e in results if not is_imported_file(e[1], imported_root)]
    else:
        try:
            entries = read_entries(store.root)
        except Exception:  # history reports a damaged ledger; the files still say something
            entries = []
        brought = brought_by_import(store.root)
        results = this_store_results(
            store, entries, rid, declaration_sha, results, brought, cache
        )
    return stale_result_note(
        str(report.get("result_sha256") or ""), results, rid, declaration_sha, cache
    )


def show_parity_report(
    report_path: str | Path = "",
    *,
    record: str = "",
    decl_path: str | Path = "",
    layer: str = "L1",
    section: str = "",
    cell_id: str = "",
    only_problems: bool = False,
    with_links: bool = True,
    include_t3: bool = False,
    portable_manifest: str | Path = "",
    parity_store: str | Path = "",
    verify: bool = False,
    result_path: str | Path = "",
    catalog_dir: str | Path = "",
    project_root: str | Path = "",
) -> dict[str, Any]:
    """Progressive read of a ``parity_report.v1`` JSON file (L0–L3 disclosure)."""
    from bathos.parity.record_config import discover_record_reports, resolve_record_options

    root = Path(project_root).resolve() if str(project_root).strip() else Path.cwd().resolve()
    layer_key = str(layer or "L1").strip() or "L1"
    if layer_key not in _SHOW_LAYERS:
        raise ParityReportVerifyError(
            f"layer must be one of {sorted(_SHOW_LAYERS)}; got {layer_key!r}"
        )
    section_key = str(section or "").strip()
    if section_key and section_key not in _SHOW_SECTIONS:
        raise ParityReportVerifyError(
            f"section must be one of {sorted(_SHOW_SECTIONS)}; got {section_key!r}"
        )

    contained_decl: Path | None = None
    decl_s = str(decl_path).strip()
    if decl_s:
        contained_decl = _resolve_under_root(decl_s, root, label="decl_path")
    resolved = resolve_record_options(
        record or None,
        decl_path=str(contained_decl) if contained_decl is not None else None,
        project_root=str(root),
        start_dir=root,
    )
    if resolved.declaration:
        resolved_decl = Path(resolved.declaration)
        if not resolved_decl.is_absolute():
            resolved_decl = root / resolved_decl
        contained_decl = _contain_under_root(resolved_decl, root, label="decl_path")
    cat_s = str(catalog_dir).strip()
    contained_catalog: Path | None = None
    if cat_s:
        cat_path = Path(cat_s)
        if not cat_path.is_absolute():
            cat_path = root / cat_path
        contained_catalog = _contain_catalog_dir(cat_path, root)
    eff_report = str(report_path).strip()
    if not eff_report and contained_decl is not None:
        found = discover_record_reports(contained_decl, resolved.record_id)
        if found:
            eff_report = str(found[-1][1])
    if not eff_report:
        raise ParityReportVerifyError(
            "report_path or record (with an existing report JSON) is required"
        )
    rpath = Path(eff_report)
    if not rpath.is_absolute():
        rpath = root / rpath
    rpath = _contain_under_root(rpath, root, label="report_path")
    if not rpath.is_file():
        raise ParityReportVerifyError(f"Report file not found: {rpath}")
    report = json.loads(rpath.read_text(encoding="utf-8"))
    if not isinstance(report, Mapping):
        raise ParityReportVerifyError(f"Report JSON at {rpath} must be an object")
    verify_report_tier_chain_in_memory(report)

    t3_manifest: Mapping[str, Any] | None = None
    withheld_reasons: dict[str, str] = {}
    store_verified = False
    if include_t3:
        store, _res = require_parity_store(
            explicit=str(parity_store) if parity_store else None,
            start_dir=root,
        )
        bundle_sha = str(report["bundle_sha256"])
        bundle_bytes = store.get_bytes(bundle_sha)
        loaded = json.loads(bundle_bytes.decode("utf-8"))
        if not isinstance(loaded, Mapping):
            raise ParityReportVerifyError("T3 bundle manifest must be a JSON object")
        t3_manifest = loaded
        pm_path_s = str(portable_manifest).strip()
        sibling = rpath.with_name("portable_manifest.json")
        pm_candidate: Path | None = None
        if pm_path_s:
            pm_candidate = Path(pm_path_s)
            if not pm_candidate.is_absolute():
                pm_candidate = root / pm_candidate
            pm_candidate = _contain_under_root(pm_candidate, root, label="portable_manifest")
        elif sibling.is_file() and _sibling_manifest_matches(sibling, report):
            pm_candidate = _contain_under_root(sibling, root, label="portable_manifest")
        if pm_candidate is not None and pm_candidate.is_file():
            withheld_reasons = _load_withheld_reasons_from_portable(pm_candidate)
    else:
        pm_candidate = None
        pm_path_s = str(portable_manifest).strip()
        sibling = rpath.with_name("portable_manifest.json")
        if pm_path_s:
            pm_candidate = Path(pm_path_s)
            if not pm_candidate.is_absolute():
                pm_candidate = root / pm_candidate
            pm_candidate = _contain_under_root(pm_candidate, root, label="portable_manifest")
        elif sibling.is_file() and _sibling_manifest_matches(sibling, report):
            pm_candidate = _contain_under_root(sibling, root, label="portable_manifest")

    verified_info: Mapping[str, Any] | None = None
    if verify:
        if not include_t3:
            raise ParityReportVerifyError("--verify requires --include-t3 / include_t3")
        res_p = str(result_path).strip()
        dec_p = str(contained_decl) if contained_decl is not None else ""
        contained_result: Path | None = None
        if res_p:
            contained_result = _resolve_under_root(res_p, root, label="result_path")
        portable_context = None
        if pm_candidate is not None and pm_candidate.is_file():
            from bathos.parity.portable import (
                PortableRecordError,
                portable_replay_context_from_manifest,
            )

            try:
                manifest_obj = json.loads(pm_candidate.read_text(encoding="utf-8"))
                portable_context = portable_replay_context_from_manifest(manifest_obj)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, PortableRecordError) as exc:
                raise ParityReportVerifyError(
                    f"portable_manifest.json at {pm_candidate} is unusable: {exc}"
                ) from exc
            if not withheld_reasons:
                withheld_reasons = _load_withheld_reasons_from_portable(pm_candidate)
        info = verify_parity_report(
            rpath,
            result_path=contained_result,
            decl_path=dec_p or None,
            parity_store=str(parity_store) if parity_store else None,
            catalog_dir=str(contained_catalog) if contained_catalog is not None else None,
            portable_context=portable_context,
        )
        verified_info = info
        store_verified = bool(info.get("verified"))

    cells = [c for c in (report.get("cells") or ()) if isinstance(c, Mapping)]
    if cell_id:
        cells = [c for c in cells if str(c.get("cell_id")) == str(cell_id)]
    if only_problems:
        cells = [c for c in cells if str(c.get("verdict")) in _PROBLEM_VERDICTS]
    blocking, exceptions = _problem_cells(cells if (cell_id or only_problems) else report.get("cells") or ())

    # A 0.24.0 chained report did not keep its base's counts: read them for what is shown.
    view = shown_with_base_gaps(report, parity_store, root)  # for text only, never hashed
    raw_badge = report.get("badge")
    badge: Mapping[str, Any] = raw_badge if isinstance(raw_badge, Mapping) else {}
    shown_t0, shown_t1 = display_badge(view)
    banner = _l3_verification_banner(
        t3_manifest=t3_manifest,
        store_verified=store_verified,
        verified_info=verified_info,
    )
    slice_out: dict[str, Any] = {
        "record_id": report.get("record_id"),
        "layer": layer_key,
        "section": section_key,
        "cell_id": cell_id,
        "only_problems": only_problems,
        "with_links": with_links,
        "verification_banner": banner,
        "store_verified": store_verified,
        "t3_checked": t3_manifest is not None,
    }
    if layer_key in {"L0", "L1", "L2", "L3", "all"}:
        slice_out["l0"] = {
            "overall_verdict": _overall_verdict_label(view),
            "graded_by": graded_line(report),
            **({"run_by": run_by_lines(report)} if run_by_lines(report) else {}),
            "evidence_level": report.get("evidence_level"),
            "integrity": banner,
            "standard_version": report.get("standard_version"),
            "probe_contract_version": report.get("probe_contract_version"),
            "t1_sha256_short": str(badge.get("t1_sha256") or "")[:12],
        }
        if report.get("same_agent_rule"):
            slice_out["l0"]["same_agent_rule"] = same_agent_rule_text(str(report["same_agent_rule"]))
            slice_out["l0"]["negative_control_records"] = CALL_RECORDS_CAVEAT
        if report.get("negative_controls_untied"):
            slice_out["l0"]["negative_controls_not_tied_to_a_run"] = _untied_lines(report)
        if report.get("negative_control_problems"):
            slice_out["l0"]["negative_controls_not_counted"] = _control_lines(report)
        if report.get("raised_calls"):
            slice_out["l0"]["calls_that_raised"] = _raised_lines(report)
    if layer_key in {"L1", "L2", "L3", "all"}:
        slice_out["what_this_run_can_and_cannot_establish"] = report.get(
            "what_this_run_can_and_cannot_establish"
        )
        slice_out["problem_cells"] = [
            {"cell_id": c.get("cell_id"), "verdict": c.get("verdict")}
            for c in (blocking + exceptions)
        ]
    if layer_key in {"L2", "all"} or section_key:
        slice_out["cells"] = cells
        if section_key in {"", "tolerances"}:
            slice_out["tolerances"] = report.get("tolerances")
        if section_key in {"", "discrepancies"}:
            slice_out["discrepancies"] = report.get("discrepancies")
        if section_key in {"", "waivers"}:
            slice_out["waivers"] = report.get("waivers")
        if section_key in {"", "amendments"}:
            slice_out["amendments"] = report.get("amendments")
        if section_key in {"", "uses"}:
            slice_out["uses"] = report.get("uses")
        if section_key in {"", "components"}:
            slice_out["components"] = report.get("components")
        if section_key in {"", "environment"}:
            slice_out["environment"] = report.get("environment")
        if section_key in {"", "shared_stages"}:
            slice_out["shared_stages"] = report.get("shared_stages")
        if section_key in {"", "metric_ledger"}:
            slice_out["metric_ledger"] = report.get("metric_ledger")
        if section_key in {"", "provenance"}:
            slice_out["provenance"] = report.get("provenance")
        if section_key in {"", "lineage"}:
            slice_out["chained_lineage"] = report.get("chained_lineage")
            slice_out["references"] = report.get("references")
    if layer_key in {"L3", "all"} or section_key == "hashes":
        slice_out["hashes"] = {
            "t1_sha256": badge.get("t1_sha256"),
            "t2_sha256": badge.get("t2_sha256"),
            "bundle_sha256": report.get("bundle_sha256"),
            "t0": shown_t0,
            "t1": shown_t1,
        }
        if t3_manifest is not None:
            slice_out["t3_members"] = _summarize_t3_members(
                t3_manifest, withheld_reasons=withheld_reasons
            )
    if with_links:
        slice_out["anchors"] = {
            str(c.get("cell_id")): _bth_anchor("cell", str(c.get("cell_id")))
            for c in (report.get("cells") or ())
            if isinstance(c, Mapping)
        }
    stale_note = _show_stale_note(
        report,
        rpath,
        decl_path=contained_decl,
        parity_store=parity_store,
        start_dir=root,
    )
    slice_out["stale_note"] = stale_note
    slice_out["markdown"] = (f"> {stale_note}\n\n" if stale_note else "") + render_report_markdown(
        report,
        t3_manifest=t3_manifest,
        withheld_reasons=withheld_reasons or None,
        store_verified=store_verified,
        layer=layer_key,
        section=section_key,
        cell_id=cell_id,
        only_problems=only_problems,
    )
    return slice_out
