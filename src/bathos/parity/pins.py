"""Unified per-cell pin set, staleness engine, G22, and shared pin queries (WP45).

Implements Spec 261123 §3.15.1–§3.15.3, §9.3.2 (chained-record staleness floor),
and §12.2 WP45. Absorbs bathos-internal import-closure / row-staleness rules,
registry drift pin queries, and blast-radius ledger queries over pins.

CRITICAL: This module MUST NEVER import ``jax``, ``torch``, or ``xtrax``.
"""

from __future__ import annotations

import ast
import contextlib
import fnmatch
import functools
import hashlib
import importlib.metadata
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from bathos.blast_radius import (
    _LEDGER_RECORD_COLUMNS,
    _LEDGER_RECORD_COLUMNS_LEGACY,
    BlastRadiusRecord,
    _is_missing_ledger_table,
    _record_from_values,
    read_ledger_fragments,
)
from bathos.config import default_catalog_dir
from bathos.errors import AuditUsageError, ParityStaleError
from bathos.index import connect_read
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.exit_shim import ExitShimError, load_loaded_files
from bathos.parity.grader_env import (
    _load_blob_by_sha,
    _load_run_env_blob,
    _static_pool_critical_signature,
    our_code_keys,
)
from bathos.parity.schema import (
    ENVIRONMENT_BACKEND_KEYS,
    canonical_json,
    parse_base_record_ref,
    resolve_authoritative_reference,
)
from bathos.parity.sealed_dump_writer import compute_producer_digest
from bathos.parity.store import (
    ParityStore,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.registry.models import KnobEntry, ReferenceSurface
from bathos.runlog.mode import is_log_mode
from bathos.schema import Run

if TYPE_CHECKING:
    from bathos.parity.grader import CellOverlayHook, ContextCellHook
    from bathos.parity.grader_core import GradeContext

PIN_SET_SCHEMA_VERSION = "pin_set.v1"
STALE_OVERLAY_PREFIX = "stale"
R_AND_D_VERDICTS: frozenset[str] = frozenset(
    {"pass", "fail", "not_run", "inconclusive", "contested", "declared_deviation"}
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_HEX_ANY_RE = re.compile(r"^[0-9a-f]{7,40}\Z")

_DEFAULT_ROOTS: tuple[str, ...] = ("src", "scripts/parity", "scripts")
_ALWAYS_GLOBAL_FILES = frozenset({"pyproject.toml"})
_ALWAYS_GLOBAL_PREFIXES = ("scripts/recapture/",)
_ALWAYS_REACHABLE_PACKAGE_GLOBS = ("nvidia-*", "jax-cuda*", "jaxlib")
_STDLIB_MODULES = frozenset(sys.stdlib_module_names | {"__future__", "typing"})
_DYNAMIC_CALLS = frozenset(
    {
        "import_module",
        "__import__",
        "spec_from_file_location",
        "run_path",
        "entry_points",
        "iter_modules",
        "files",
    }
)
_IMPORT_TO_DIST = {
    "bio": "biopython",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "google.protobuf": "protobuf",
    "orbax": "orbax-checkpoint",
    "PIL": "pillow",
    "pkg_resources": "setuptools",
    "sklearn": "scikit-learn",
    "skimage": "scikit-image",
    "yaml": "pyyaml",
}

_ACTIVE_BLAST_STATES = frozenset({"affected", "unverifiable", "unknown"})
_SKIPPED_BLAST_VERDICTS = frozenset({"waived", "not_covered"})
_ACTIVE_CELL_VERDICTS = frozenset({"pass", "fail", "inconclusive", "contested"})
_AUX_CELL_SCALAR_KEYS = (
    "nc_run_id",
    "basis_run_id",
    "tolerance_basis_run_id",
    "transcription_run_id",
)
_AUX_CELL_LIST_KEYS = ("nc_run_ids", "auxiliary_run_ids", "aux_run_ids")


# ---------------------------------------------------------------------------
# Basic Canonicalization & Pin Normalization Helpers
# ---------------------------------------------------------------------------


def _norm_sha(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip().lower()
    return s if _HEX64_RE.fullmatch(s) else None


def _norm_commit(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip().lower()
    return s or None


def _commits_equal(a: str | None, b: str | None) -> bool:
    ca = _norm_commit(a)
    cb = _norm_commit(b)
    if ca is None or cb is None:
        return ca == cb
    if len(ca) == 40 and len(cb) == 40:
        return ca == cb
    if len(ca) >= 7 and len(cb) == 40:
        return cb.startswith(ca)
    if len(cb) >= 7 and len(ca) == 40:
        return ca.startswith(cb)
    return ca == cb


def _short(val: Any, length: int = 12) -> str:
    if val is None:
        return "none"
    s = str(val).strip()
    if len(s) > length and (_HEX64_RE.fullmatch(s.lower()) or _HEX_ANY_RE.fullmatch(s.lower())):
        return s[:length]
    return s or "none"


def format_stale_overlay(pin_kind: str, old: Any = None, new: Any = None) -> str:
    """Format a closed-vocabulary ``stale(...)`` cell overlay (§3.15.2)."""
    kind = str(pin_kind).strip() or "pin"
    if old is None and new is None:
        return f"stale({kind})"
    return f"stale({kind}: {_short(old)} -> {_short(new)})"


def strip_environment_backend_keys(backend: Mapping[str, Any] | None) -> dict[str, str]:
    """Return comparison-backend identity pins excluding environment fields like ``numpy_version``."""
    if not isinstance(backend, Mapping):
        return {}
    excluded = set(ENVIRONMENT_BACKEND_KEYS)
    out: dict[str, str] = {}
    for k in sorted(backend):
        ks = str(k)
        if ks in excluded:
            continue
        v = backend[k]
        if v is not None:
            out[ks] = str(v)
    return out


def extract_pool_critical_env(blob: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Extract pool-critical environment fields from ``env_blob/1``, excluding ``git_sha`` and ``hostname``."""
    sig = _static_pool_critical_signature(blob)
    if sig is None:
        return None
    parsed = json.loads(sig)
    return parsed if isinstance(parsed, dict) else None


def _normalize_scope(scope: Any) -> dict[str, str]:
    """Normalize a code_key scope mapping across JAX/device representations."""
    if not isinstance(scope, Mapping):
        return {}
    out: dict[str, str] = {}
    jax_v = scope.get("jax") or scope.get("jax_version")
    jaxlib_v = scope.get("jaxlib") or scope.get("jaxlib_version")
    backend = scope.get("backend")
    dev_kind = scope.get("device_kind")
    if jax_v is not None and str(jax_v).strip():
        out["jax"] = str(jax_v).strip()
    if jaxlib_v is not None and str(jaxlib_v).strip():
        out["jaxlib"] = str(jaxlib_v).strip()
    if backend is not None and str(backend).strip():
        out["backend"] = str(backend).strip()
    if dev_kind is not None and str(dev_kind).strip():
        out["device_kind"] = str(dev_kind).strip()
    return out


def compare_code_key_scopes(
    recorded_scope: Mapping[str, Any] | None,
    target_scope: Mapping[str, Any] | None,
) -> tuple[bool, str | None]:
    """Return ``(comparable, reason)`` for two code-key scope objects (§3.15.3).

    Keys from different JAX releases, jaxlib versions, backends, or device kinds are
    ``incomparable`` (which always reads as stale, never fresh).
    """
    rec = _normalize_scope(recorded_scope)
    tgt = _normalize_scope(target_scope)
    if not rec or not tgt:
        return True, None
    for key in ("jax", "jaxlib", "backend", "device_kind"):
        if key in rec and key in tgt and rec[key] != tgt[key]:
            return False, f"incomparable:{key}:{rec[key]}->{tgt[key]}"
    return True, None


# ---------------------------------------------------------------------------
# Reference / Sealed Dump / Pin-Set Construction (Spec §3.15.1)
# ---------------------------------------------------------------------------


def _load_sealed_dump_meta(store: ParityStore, dump_sha256: str) -> dict[str, Any] | None:
    norm = _norm_sha(dump_sha256)
    if norm is None:
        return None
    manifest_path = store.root / "sealed_dumps" / f"{norm}.json"
    try:
        if manifest_path.is_file():
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            # A store filled by an import holds the dump and not this copy, which is otherwise
            # written when a cell loads the dump. A sealed_dump.v1 dump is its own manifest.
            raw = json.loads(store.get_bytes(norm))
    except (OSError, RuntimeError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    if isinstance(raw.get("manifest"), Mapping):
        raw = raw["manifest"]
    producer = raw.get("producer")
    if not isinstance(producer, Mapping):
        return None
    prod_digest = _norm_sha(producer.get("producer_digest"))
    if prod_digest is None and isinstance(raw.get("cases"), Mapping):
        with contextlib.suppress(Exception):
            prod_digest = compute_producer_digest(
                upstream_repo=str(producer.get("upstream_repo", "")),
                upstream_commit=str(producer.get("upstream_commit", "")),
                producer_script_sha256=str(producer.get("producer_script_sha256", "")),
                weights_sha256=producer.get("weights_sha256"),
                cases=raw["cases"],
                input_quantization_mode=str(raw.get("input_quantization_mode", "single_arm")),
                runtime=producer.get("runtime"),
                arm_runtimes=producer.get("arm_runtimes")
                if isinstance(producer.get("arm_runtimes"), Mapping)
                else {},
            )
    return {
        "producer_key": prod_digest,
        "producer_script_sha256": _norm_sha(producer.get("producer_script_sha256")),
        "producer_run_id": producer.get("producer_run_id"),
        "upstream_commit": _norm_commit(producer.get("upstream_commit")),
        "upstream_repo": producer.get("upstream_repo"),
        "weights_sha256": _norm_sha(producer.get("weights_sha256")),
        "input_quantization_mode": raw.get("input_quantization_mode"),
    }


def _reference_pin(
    declaration: Mapping[str, Any],
    store: ParityStore,
    chained_base: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    ref_entry = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    if not isinstance(ref_entry, Mapping) or not ref_entry:
        return {}
    rkind = str(ref_entry.get("kind", "")).strip()
    raw_ident = ref_entry.get("identity")
    ident: Mapping[str, Any] = raw_ident if isinstance(raw_ident, Mapping) else {}
    pin: dict[str, Any] = {
        "id": ref_entry.get("id"),
        "kind": rkind,
    }
    if rkind == "sealed_dump":
        dump_sha = _norm_sha(ident.get("dump_sha256"))
        pin["dump_sha256"] = dump_sha
        pin["producer_run_id"] = ident.get("producer_run_id") or ident.get("producer_record_id")
        pin["upstream_commit"] = _norm_commit(ident.get("upstream_commit"))
        sd_meta = _load_sealed_dump_meta(store, dump_sha) if dump_sha else None
        if sd_meta is not None:
            pin["producer_key"] = sd_meta.get("producer_key")
            pin["producer_script_sha256"] = sd_meta.get("producer_script_sha256")
            if sd_meta.get("weights_sha256") is not None:
                pin["producer_weights_sha256"] = sd_meta["weights_sha256"]
        else:
            pin["producer_key"] = None
    elif rkind == "upstream_live":
        is_release = any(
            k in ident for k in ("package", "distribution", "version", "artifact_sha256")
        )
        if is_release:
            pkg = ident.get("package") or ident.get("distribution")
            dist = ident.get("distribution") or ident.get("package")
            pin["form"] = "release"
            pin["package"] = str(pkg) if pkg is not None else None
            pin["distribution"] = str(dist) if dist is not None else None
            pin["version"] = str(ident["version"]) if ident.get("version") is not None else None
            pin["artifact_sha256"] = _norm_sha(ident.get("artifact_sha256"))
        else:
            pin["form"] = "commit"
            pin["repo"] = str(ident["repo"]) if ident.get("repo") is not None else None
            pin["commit"] = _norm_commit(ident.get("commit"))
    elif rkind == "chained_record":
        base_rec = str(ident.get("base_record", "")).strip()
        base_id: str | None = None
        decl_prefix: str | None = None
        if base_rec:
            with contextlib.suppress(ValueError):
                base_id, decl_prefix = parse_base_record_ref(base_rec)
        base_decl_sha = None
        if isinstance(chained_base, Mapping) and chained_base.get("record_sha256"):
            base_decl_sha = str(chained_base["record_sha256"]).strip().lower()
        pin["base_record"] = base_rec or None
        pin["base_record_id"] = base_id
        pin["base_declaration_sha256"] = base_decl_sha or decl_prefix
        pin["base_result_sha256"] = _norm_sha(ident.get("base_result_sha256"))
        if ident.get("repo") is not None:
            pin["repo"] = str(ident["repo"])
        if ident.get("commit") is not None:
            pin["commit"] = _norm_commit(ident["commit"])
    else:
        for k in ("repo", "commit", "dataset_sha256", "citation", "transcription_run_id"):
            if ident.get(k) is not None:
                val = ident[k]
                pin[k] = _norm_commit(val) if k == "commit" else val
    return pin


def _weights_pins(declaration: Mapping[str, Any], ref_pin: Mapping[str, Any]) -> dict[str, Any]:
    impl_sec = declaration.get("implementation", {})
    w_ours = impl_sec.get("weights") if isinstance(impl_sec, Mapping) else None
    ours_pin: dict[str, Any] | None = None
    if isinstance(w_ours, Mapping):
        ours_pin = {
            "artifact_sha256": _norm_sha(w_ours.get("artifact_sha256"))
            or w_ours.get("artifact_sha256"),
            "artifact_path": w_ours.get("artifact_path"),
            "source_checkpoint_status": w_ours.get("source_checkpoint_status"),
            **({"hf_repo": w_ours["hf_repo"]} if w_ours.get("hf_repo") is not None else {}),
            **(
                {"hf_revision": w_ours["hf_revision"]}
                if w_ours.get("hf_revision") is not None
                else {}
            ),
        }
    ref_sec = resolve_authoritative_reference(declaration) if declaration.get("reference") else {}
    w_ref = ref_sec.get("weights") if isinstance(ref_sec, Mapping) else None
    ref_w_pin: dict[str, Any] | None = None
    if isinstance(w_ref, Mapping):
        ref_w_pin = {
            "artifact_sha256": _norm_sha(w_ref.get("artifact_sha256"))
            or w_ref.get("artifact_sha256"),
            "artifact_path": w_ref.get("artifact_path"),
        }
    elif ref_pin.get("producer_weights_sha256"):
        ref_w_pin = {"artifact_sha256": ref_pin["producer_weights_sha256"]}
    return {"ours": ours_pin, "reference": ref_w_pin}


def _collect_declaration_entries(
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    *,
    cell_id: str,
    discrepancy_ids: Sequence[str] = (),
    incompatibility_class: str | None = None,
) -> dict[str, Any]:
    waivers = declaration.get("waiver", ()) or ()
    waiver_ids = sorted(
        {
            str(w.get("id") or w.get("judgement_id") or idx)
            for idx, w in enumerate(waivers)
            if isinstance(w, Mapping)
            and (
                w.get("cell_selector") == cell_id
                or w.get("cell_selector") == f"cell:{cell_id}"
                or (
                    isinstance(w.get("cell_selector"), Mapping)
                    and w["cell_selector"].get("cell_id") == cell_id
                )
            )
        }
    )
    assump_ids = sorted(
        {
            str(a.get("id"))
            for a in (declaration.get("assumption", ()) or ())
            if isinstance(a, Mapping) and a.get("id")
        }
    )
    return {
        "cell_id": cell_id,
        "use_id": str(plan_cell.get("use_id", "")),
        "tolerance_id": str(plan_cell["tolerance_id"])
        if plan_cell.get("tolerance_id") is not None
        else None,
        "waiver_ids": waiver_ids,
        "discrepancy_ids": sorted(str(d) for d in discrepancy_ids if str(d).strip()),
        "incompatibility_class": incompatibility_class,
        "assumption_ids": assump_ids,
    }


def _summarize_code_key_rows(
    usable_manifests: Sequence[Mapping[str, Any]],
    store_root: Path,
    cache: dict[Any, Any],
    *,
    layer_under_test: str | None,
) -> tuple[dict[str, Any], list[str]]:
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for m in usable_manifests:
        rid = str(m.get("run_id", "")).strip()
        if rid:
            by_run.setdefault(rid, []).append(m)

    norm_rows: list[dict[str, Any]] = []
    seen_row_sigs: set[str] = set()
    constants_digests: set[str] = set()
    scopes: list[dict[str, str]] = []
    seen_scope_sigs: set[str] = set()
    external_bodies: list[dict[str, Any]] = []
    seen_ext_sigs: set[str] = set()
    entry_files: set[str] = set()
    loaded_modules: list[dict[str, str]] = []
    seen_loaded: set[tuple[str, str, str]] = set()
    has_graph_key = False

    for rid, r_manifests in sorted(by_run.items()):
        rows = our_code_keys(r_manifests, store_root, rid, cache=cache)
        entry_meta_by_qual: dict[str, Mapping[str, Any]] = {}
        for m in r_manifests:
            for cc in m.get("compared_calls") or ():
                if isinstance(cc, Mapping) and cc.get("side") == "ours":
                    ent = cc.get("entry")
                    if isinstance(ent, Mapping) and str(ent.get("qualname") or ""):
                        entry_meta_by_qual[str(ent["qualname"])] = ent
                    ck_raw = cc.get("code_key")
                    if (
                        isinstance(ck_raw, Mapping)
                        and isinstance(ck_raw.get("entry_file"), str)
                        and ck_raw["entry_file"].strip()
                    ):
                        entry_files.add(ck_raw["entry_file"].strip())
                    elif isinstance(ent, Mapping):
                        ef = ent.get("file")
                        if isinstance(ef, str) and ef.strip():
                            entry_files.add(ef.strip())
                    if isinstance(ck_raw, Mapping):
                        for eb in ck_raw.get("external_bodies") or ():
                            if isinstance(eb, Mapping):
                                eb_d = {str(k): v for k, v in sorted(eb.items())}
                                sig = json.dumps(eb_d, sort_keys=True, separators=(",", ":"))
                                if sig not in seen_ext_sigs:
                                    seen_ext_sigs.add(sig)
                                    external_bodies.append(eb_d)
        # Include loaded_files module records if stored for this run (immutable store artifact)
        loaded_path = store_root / "loaded" / f"{rid}.json"
        if loaded_path.is_file():
            with contextlib.suppress(ExitShimError, OSError, ValueError):
                loaded_rec = load_loaded_files(store_root, rid)
                for mod in loaded_rec.get("modules") or ():
                    if isinstance(mod, Mapping):
                        mname = str(mod.get("module") or "")
                        mpath = str(mod.get("path") or "")
                        msha = str(mod.get("sha256") or "")
                        t = (mname, mpath, msha)
                        if t not in seen_loaded and (mname or mpath):
                            seen_loaded.add(t)
                            loaded_modules.append({"module": mname, "path": mpath, "sha256": msha})

        for row in rows:
            dig = (
                row.get("code_digest")
                or row.get("graph_key")
                or row.get("key")
                or row.get("implementation_sha256")
            )
            cdig = _norm_sha(row.get("constants_digest"))
            if cdig:
                constants_digests.add(cdig)
            cov = row.get("coverage")
            if cov == "graph_key":
                has_graph_key = True
            sc = _normalize_scope(row.get("scope"))
            if sc:
                sc_sig = json.dumps(sc, sort_keys=True, separators=(",", ":"))
                if sc_sig not in seen_scope_sigs:
                    seen_scope_sigs.add(sc_sig)
                    scopes.append(sc)
            for eb in row.get("external_bodies") or ():
                if isinstance(eb, Mapping):
                    eb_d = {str(k): v for k, v in sorted(eb.items())}
                    sig = json.dumps(eb_d, sort_keys=True, separators=(",", ":"))
                    if sig not in seen_ext_sigs:
                        seen_ext_sigs.add(sig)
                        external_bodies.append(eb_d)
            if isinstance(row.get("entry_file"), str) and row["entry_file"].strip():
                entry_files.add(row["entry_file"].strip())
            summary_row: dict[str, Any] = {
                "provider": row.get("provider"),
                "package": row.get("package"),
                "status": row.get("status"),
                "coverage": cov,
                "scope": sc if sc else row.get("scope"),
                "code_digest": _norm_sha(dig) or dig,
            }
            if cdig is not None:
                summary_row["constants_digest"] = cdig
            if row.get("render_path") is not None:
                summary_row["render_path"] = row["render_path"]
            if row.get("entry_qualname") is not None:
                summary_row["entry_qualname"] = row["entry_qualname"]
            if row.get("entry_file") is not None:
                summary_row["entry_file"] = row["entry_file"]
            if entry_meta_by_qual and not summary_row.get("entry_qualname"):
                first_qn = sorted(entry_meta_by_qual)[0]
                summary_row["entry_qualname"] = first_qn
                ent_m = entry_meta_by_qual[first_qn]
                if ent_m.get("file_sha256"):
                    summary_row["entry_file_sha256"] = ent_m["file_sha256"]
            row_sig = json.dumps(summary_row, sort_keys=True, separators=(",", ":"), default=str)
            if row_sig not in seen_row_sigs:
                seen_row_sigs.add(row_sig)
                norm_rows.append(summary_row)

    incomparable_reasons: list[str] = []
    if len(scopes) > 1:
        base_sc = scopes[0]
        for other_sc in scopes[1:]:
            ok, reason = compare_code_key_scopes(base_sc, other_sc)
            if not ok and reason and reason not in incomparable_reasons:
                incomparable_reasons.append(reason)

    loaded_modules.sort(key=lambda item: (item["module"], item["path"], item["sha256"]))
    code_key_pin = {
        "rows": norm_rows,
        "constants_digests": sorted(constants_digests),
        "scopes": scopes,
        "external_bodies": external_bodies,
        "entry_files": sorted(entry_files),
        "loaded_modules": loaded_modules,
        "has_graph_key": has_graph_key,
        "layer_under_test": layer_under_test,
    }
    return code_key_pin, incomparable_reasons


def build_cell_pin_set(
    *,
    declaration: Mapping[str, Any],
    plan_cell: Mapping[str, Any],
    cell_row: Mapping[str, Any],
    usable_manifests: Sequence[Mapping[str, Any]],
    runs_by_id: Mapping[str, Run],
    store: ParityStore,
    standard_version: str,
    grader_version: str,
    comparison_backend: Mapping[str, Any],
    registry_snapshot: Any = None,
    chained_base: Mapping[str, Any] | None = None,
    cache: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    """Build the unified Spec §3.15.1 ``pin_set`` dictionary for one graded cell."""
    cache = cache if cache is not None else {}
    ref_pin = _reference_pin(declaration, store, chained_base=chained_base)
    weights_pin = _weights_pins(declaration, ref_pin)
    reg_sec = declaration.get("registry", {})
    raw_reg_id = (
        str(reg_sec.get("registry_id", "")).strip().lower() if isinstance(reg_sec, Mapping) else ""
    )
    registry_id = raw_reg_id or None

    raw_inp = cell_row.get("input_sha256")
    inp_ours = sorted(
        str(x).strip().lower()
        for x in (raw_inp.get("ours", ()) if isinstance(raw_inp, Mapping) else ())
        if str(x).strip()
    )
    inp_ref = sorted(
        str(x).strip().lower()
        for x in (raw_inp.get("reference", ()) if isinstance(raw_inp, Mapping) else ())
        if str(x).strip()
    )

    # Pool-critical environment fields (excluding git_sha & hostname)
    env_by_side: dict[str, list[dict[str, Any]]] = {"ours": [], "reference": []}
    seen_env_sigs: dict[str, set[str]] = {"ours": set(), "reference": set()}
    adapters: list[dict[str, str]] = []
    seen_adapters: set[tuple[str, str]] = set()
    ref_kind = str(ref_pin.get("kind") or "")
    pairing = str(plan_cell.get("pairing") or "")
    ref_runs_code = pairing == "live"

    for m in usable_manifests:
        rid = str(m.get("run_id", "")).strip()
        run = runs_by_id.get(rid)
        if run is not None:
            ours_blob = _load_run_env_blob(run, store.root, cache)
            ours_env = extract_pool_critical_env(ours_blob)
            if ours_env is not None:
                sig = json.dumps(ours_env, sort_keys=True, separators=(",", ":"))
                if sig not in seen_env_sigs["ours"]:
                    seen_env_sigs["ours"].add(sig)
                    env_by_side["ours"].append(ours_env)
        if ref_runs_code or ref_kind == "upstream_live":
            ref_blob = _load_blob_by_sha(m.get("ref_env_blob_sha256"), store.root, cache)
            ref_env = extract_pool_critical_env(ref_blob)
            if ref_env is not None:
                sig = json.dumps(ref_env, sort_keys=True, separators=(",", ":"))
                if sig not in seen_env_sigs["reference"]:
                    seen_env_sigs["reference"].add(sig)
                    env_by_side["reference"].append(ref_env)
        ad = m.get("adapter")
        if isinstance(ad, Mapping):
            aname = str(ad.get("name", "")).strip()
            aver = str(ad.get("version", "")).strip()
            if aname and (aname, aver) not in seen_adapters:
                seen_adapters.add((aname, aver))
                adapters.append({"name": aname, "version": aver})

    adapters.sort(key=lambda a: (a["name"], a["version"]))
    extractor_info: dict[str, Any] | None = None
    if registry_snapshot is not None and getattr(registry_snapshot, "surface", None) is not None:
        surf = registry_snapshot.surface
        extractor_info = {
            "name": str(getattr(surf, "extractor", "")),
            "extractor_sha256": str(getattr(surf, "extractor_sha256", "")),
        }

    layer = declaration.get("parity", {}).get("layer_under_test")
    code_key_pin, incomp_reasons = _summarize_code_key_rows(
        usable_manifests,
        store.root,
        cache,
        layer_under_test=str(layer) if layer is not None else None,
    )
    decl_entries = _collect_declaration_entries(
        declaration,
        plan_cell,
        cell_id=str(cell_row["cell_id"]),
        discrepancy_ids=cell_row.get("discrepancy_ids") or (),
        incompatibility_class=cell_row.get("incompatibility_class"),
    )
    verdict = str(cell_row.get("verdict", ""))
    needs_evidence_pins = verdict in (
        "pass",
        "fail",
        "inconclusive",
        "contested",
        "declared_deviation",
    ) and bool(usable_manifests)
    has_code_pin = any(r.get("status") in ("ok", "complete") for r in code_key_pin["rows"])
    has_ref_pin = bool(ref_pin.get("kind"))
    is_complete = bool(
        standard_version
        and grader_version
        and comparison_backend
        and has_ref_pin
        and (not needs_evidence_pins or (has_code_pin and adapters))
    )
    ref_settings_pins = _canonical_reference_settings_pins(declaration)

    out_pin_set: dict[str, Any] = {
        "schema_version": PIN_SET_SCHEMA_VERSION,
        "standard_version": str(standard_version),
        "grader_version": str(grader_version),
        "comparison_backend": strip_environment_backend_keys(comparison_backend),
        "registry_id": registry_id,
        "reference": ref_pin,
        "weights": weights_pin,
        "inputs": {"ours": inp_ours, "reference": inp_ref},
        "pool_critical_env": env_by_side,
        "code_key": code_key_pin,
        "adapters_and_extractors": {
            "adapters": adapters,
            "extractor": extractor_info,
        },
        "declaration_entries": decl_entries,
        "incomparable_reasons": incomp_reasons,
        "is_complete": is_complete,
    }
    if ref_settings_pins:
        out_pin_set["reference_settings"] = ref_settings_pins
    return out_pin_set


def _canonical_reference_settings_pins(declaration: Mapping[str, Any]) -> dict[str, str]:
    raw_rs = declaration.get("reference_settings")
    if not isinstance(raw_rs, Mapping):
        return {}
    out: dict[str, str] = {}
    for sid, row in sorted(raw_rs.items(), key=lambda item: str(item[0])):
        sid_s = str(sid).strip()
        if sid_s and isinstance(row, Mapping):
            out[sid_s] = hashlib.sha256(canonical_json(row).encode("utf-8")).hexdigest()
    return out


def _canonical_node_graph_pin_sort_key(entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    scope_json = json.dumps(entry.get("scope"), sort_keys=True, separators=(",", ":"), default=str)
    return (
        str(entry.get("qualname") or ""),
        scope_json,
        str(entry.get("code_digest") or ""),
        str(entry.get("constants_digest") or ""),
    )


def _canonicalize_node_graph_pins(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    dedup: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        scope_raw = entry.get("scope")
        norm_sc = _normalize_scope(scope_raw)
        scope_val: Any = (
            norm_sc
            if norm_sc
            else (dict(scope_raw) if isinstance(scope_raw, Mapping) else scope_raw)
        )
        cd = _norm_sha(entry.get("code_digest") or entry.get("graph_key")) or str(
            entry.get("code_digest") or entry.get("graph_key") or ""
        )
        cstd = (
            _norm_sha(entry.get("constants_digest"))
            if entry.get("constants_digest") is not None
            else None
        )
        item = {
            "qualname": str(entry.get("qualname") or ""),
            "scope": scope_val,
            "code_digest": cd,
            "constants_digest": cstd,
        }
        dedup[_canonical_node_graph_pin_sort_key(item)] = item
    return [dedup[k] for k in sorted(dedup)]


def collect_component_node_graph_pins(
    *,
    declaration: Mapping[str, Any],
    evaluated_cells: Sequence[Mapping[str, Any]],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    store: ParityStore,
    cache: dict[Any, Any] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Collect sorted ``compared_calls`` graph pins for components with ``track_node_graph = true`` (#7096 P4).

    Returns ``(component_node_graph_pins, unavailable_cell_ids)``.
    """
    cache = cache if cache is not None else {}
    tracked_comps = {
        str(comp["id"]).strip()
        for comp in (declaration.get("component") or ())
        if isinstance(comp, Mapping)
        and comp.get("track_node_graph") is True
        and isinstance(comp.get("id"), str)
        and comp["id"].strip()
    }
    if not tracked_comps:
        return {}, set()

    from bathos.parity.schema import compute_cell_id

    comp_by_cid: dict[str, str] = {}
    for pc in declaration.get("cell_plan") or ():
        if isinstance(pc, Mapping):
            cid = compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )
            comp_by_cid[cid] = str(pc["component_id"]).strip()

    pins_by_comp: dict[str, list[dict[str, Any]]] = {c: [] for c in sorted(tracked_comps)}
    unavailable_cids: set[str] = set()

    for cell in evaluated_cells:
        cid = str(cell.get("cell_id") or "")
        comp_id = str(cell.get("component_id") or comp_by_cid.get(cid) or "").strip()
        if comp_id not in tracked_comps:
            continue
        verdict = str(cell.get("verdict") or "")
        if verdict in ("waived", "not_covered", "not_run"):
            continue
        usable_shas = {
            str(rv.get("manifest_sha256"))
            for rv in (cell.get("run_verdicts") or ())
            if isinstance(rv, Mapping) and rv.get("manifest_sha256")
        }
        usable_rids = {
            str(rv.get("run_id"))
            for rv in (cell.get("run_verdicts") or ())
            if isinstance(rv, Mapping) and rv.get("run_id")
        }
        all_cell_manifests = manifests_by_cell.get(cid, ())
        if usable_shas:
            manifests = [
                m for m in all_cell_manifests if str(m.get("manifest_sha256", "")) in usable_shas
            ]
        elif usable_rids:
            manifests = [m for m in all_cell_manifests if str(m.get("run_id", "")) in usable_rids]
        else:
            manifests = list(all_cell_manifests)

        if not manifests:
            continue
        for m in manifests:
            rid = str(m.get("run_id") or "").strip()
            ours_calls = [
                cc
                for cc in (m.get("compared_calls") or ())
                if isinstance(cc, Mapping) and cc.get("side") == "ours"
            ]
            if not ours_calls:
                unavailable_cids.add(cid)
                continue
            cached_ck_rows = our_code_keys([m], store.root, rid, cache=cache) if rid else []
            for cc in ours_calls:
                ck = cc.get("code_key")
                row: Mapping[str, Any] | None = ck if isinstance(ck, Mapping) else None
                if row is None or row.get("coverage") != "graph_key":
                    qn = str((cc.get("entry") or {}).get("qualname") or cc.get("qualname") or "")
                    row = next(
                        (
                            r
                            for r in cached_ck_rows
                            if r.get("coverage") == "graph_key"
                            and (
                                not qn
                                or not r.get("entry_qualname")
                                or r.get("entry_qualname") == qn
                            )
                        ),
                        None,
                    )
                if (
                    row is None
                    or row.get("coverage") != "graph_key"
                    or row.get("provider") == "file_hash"
                ):
                    unavailable_cids.add(cid)
                    continue
                if row.get("status") not in (None, "ok", "complete"):
                    unavailable_cids.add(cid)
                    continue
                dig = _norm_sha(
                    row.get("code_digest") or row.get("graph_key") or row.get("key")
                ) or str(row.get("code_digest") or row.get("graph_key") or row.get("key") or "")
                if not dig:
                    unavailable_cids.add(cid)
                    continue
                ent = cc.get("entry") if isinstance(cc.get("entry"), Mapping) else {}
                qualname = str(
                    ent.get("qualname")
                    or row.get("entry_qualname")
                    or cc.get("qualname")
                    or cc.get("function")
                    or ""
                )
                cstd_raw = row.get("constants_digest")
                cstd = _norm_sha(cstd_raw) if cstd_raw is not None else None
                pins_by_comp[comp_id].append(
                    {
                        "qualname": qualname,
                        "scope": _normalize_scope(row.get("scope")) or row.get("scope"),
                        "code_digest": dig,
                        "constants_digest": cstd,
                    }
                )

    for comp_id in list(pins_by_comp):
        pins_by_comp[comp_id] = _canonicalize_node_graph_pins(pins_by_comp[comp_id])
    return pins_by_comp, unavailable_cids


# ---------------------------------------------------------------------------
# AST Import-Closure Engine & Inner-Helper Canonicalization (§3.15.2–§3.15.3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClosureResult:
    """Static import closure of an entry module/script and its AST digests."""

    entry_files: tuple[str, ...]
    files: frozenset[str]
    ast_digests: Mapping[str, str]
    host_ast_digests: Mapping[str, str]
    external_body_digests: Mapping[str, str]
    dynamic_sites: tuple[str, ...]
    packages: frozenset[str]
    data_prefixes: tuple[str, ...] = ()
    oracle_dirs: tuple[str, ...] = ()
    slug: str = ""

    @property
    def sound(self) -> bool:
        return not self.dynamic_sites


def _norm_rel(raw: str) -> str:
    path = raw.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _read_text_at_rev(repo: Path, rel_path: str, rev: str | None) -> str | None:
    if rev is None:
        target = repo / rel_path
        if not target.is_file():
            return None
        with contextlib.suppress(OSError, UnicodeDecodeError):
            return target.read_text(encoding="utf-8")
        return None
    proc = subprocess.run(
        ["git", "show", f"{rev}:{rel_path}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _file_exists_at_rev(repo: Path, rel_path: str, rev: str | None) -> bool:
    if rev is None:
        return (repo / rel_path).is_file()
    proc = subprocess.run(
        ["git", "cat-file", "-e", f"{rev}:{rel_path}"],
        cwd=str(repo),
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def _module_file(
    repo: Path, module: str, *, roots: Sequence[str], rev: str | None = None
) -> str | None:
    parts = module.split(".")
    for root in roots:
        base_prefix = _norm_rel(root).rstrip("/")
        rel_file = f"{base_prefix}/{'/'.join(parts)}.py" if base_prefix else f"{'/'.join(parts)}.py"
        if _file_exists_at_rev(repo, rel_file, rev):
            return rel_file
        rel_pkg = (
            f"{base_prefix}/{'/'.join(parts)}/__init__.py"
            if base_prefix
            else f"{'/'.join(parts)}/__init__.py"
        )
        if _file_exists_at_rev(repo, rel_pkg, rev):
            return rel_pkg
    return None


def _module_name(path: str, *, roots: Sequence[str]) -> tuple[str, bool]:
    norm = _norm_rel(path)
    for root in roots:
        prefix = _norm_rel(root).rstrip("/") + "/"
        if norm.startswith(prefix):
            rel = norm[len(prefix) :].removesuffix(".py")
            parts = rel.split("/")
            is_pkg = parts[-1] == "__init__"
            if is_pkg:
                parts = parts[:-1]
            return ".".join(parts), is_pkg
    return "", False


def _ancestors(module: str) -> Iterable[str]:
    parts = module.split(".")
    for end in range(1, len(parts) + 1):
        yield ".".join(parts[:end])


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _canonical_package(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


@functools.cache
def _installed_import_map() -> Mapping[str, Sequence[str]]:
    try:
        return importlib.metadata.packages_distributions()
    except Exception:  # noqa: BLE001
        return {}


def _import_to_distributions(dotted: str) -> set[str]:
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        alias = _IMPORT_TO_DIST.get(".".join(parts[:end]))
        if alias is not None:
            return {_canonical_package(alias)}
    names = {_canonical_package(parts[0])}
    for dist in _installed_import_map().get(parts[0], ()):
        names.add(_canonical_package(dist))
    return names


class _LoweredMasker(ast.NodeTransformer):
    """Mask lowered entry functions and private inner helpers when building host-side AST digests."""

    def __init__(self, masked_funcs: set[str], external_funcs: set[str]) -> None:
        self._masked = masked_funcs
        self._external = external_funcs

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        if node.name in self._masked and node.name not in self._external:
            return ast.FunctionDef(
                name="__lowered_fn__",
                args=ast.arguments(
                    posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]
                ),
                body=[ast.Pass()],
                decorator_list=[],
                returns=None,
                type_comment=None,
                type_params=[],
            )
        return self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        if node.name in self._masked and node.name not in self._external:
            return ast.AsyncFunctionDef(
                name="__lowered_fn__",
                args=ast.arguments(
                    posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]
                ),
                body=[ast.Pass()],
                decorator_list=[],
                returns=None,
                type_comment=None,
                type_params=[],
            )
        return self.generic_visit(node)


def _private_callees_only_from_lowered(
    tree: ast.Module,
    lowered_names: set[str],
    external_names: set[str],
) -> set[str]:
    """Identify module-level functions called exclusively by lowered functions (inner helpers)."""
    if not lowered_names:
        return set()
    top_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    calls_by_func: dict[str, set[str]] = {}
    module_level_refs: set[str] = set()

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_funcs[stmt.name] = stmt
            callees: set[str] = set()
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Name):
                    callees.add(sub.id)
            calls_by_func[stmt.name] = callees
        else:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Name):
                    module_level_refs.add(sub.id)

    host_funcs = set(top_funcs) - lowered_names
    # Compute functions reachable from lowered functions
    lowered_reach: set[str] = set()
    queue = list(lowered_names & set(top_funcs))
    while queue:
        cur = queue.pop()
        if cur in lowered_reach:
            continue
        lowered_reach.add(cur)
        for callee in calls_by_func.get(cur, ()):
            if callee in top_funcs and callee not in lowered_reach:
                queue.append(callee)

    # Iteratively prune any function referenced by host functions or module-level code
    host_used = set(module_level_refs) | (host_funcs - lowered_reach)
    changed = True
    while changed:
        changed = False
        for hf in list(host_funcs):
            if hf in host_used:
                for ref in calls_by_func.get(hf, ()):
                    if ref in top_funcs and ref not in host_used:
                        host_used.add(ref)
                        changed = True

    masked = set(lowered_names)
    for fn in lowered_reach:
        if fn not in host_used and fn not in external_names:
            masked.add(fn)
    return masked - external_names


def _analyze_python_source(
    source: str,
    path: str,
    *,
    repo: Path,
    roots: Sequence[str],
    rev: str | None = None,
    lowered_qualnames: Sequence[str] = (),
    external_qualnames: Sequence[str] = (),
) -> tuple[set[str], list[int], set[str], str, str, dict[str, str]]:
    """Analyze one Python file: imports, dynamic sites, third-party imports, full/host/external AST digests."""
    tree = ast.parse(source, filename=path)
    own, is_pkg = _module_name(path, roots=roots)
    package = own if is_pkg else own.rpartition(".")[0]
    found_mods: set[str] = set()
    dynamic_lines: list[int] = []
    third_party_dotted: list[str] = []

    def add_mod(name: str) -> bool:
        matched_local = False
        for part in _ancestors(name):
            if _module_file(repo, part, roots=roots, rev=rev) is not None:
                found_mods.add(part)
                matched_local = True
        return matched_local

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not add_mod(alias.name):
                    third_party_dotted.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                pkg_parts = package.split(".") if package else []
                keep = len(pkg_parts) - (node.level - 1)
                base = ".".join(pkg_parts[: max(keep, 0)])
                base = f"{base}.{node.module}" if node.module else base
            else:
                base = node.module or ""
            if base:
                matched = add_mod(base)
                for alias in node.names:
                    if add_mod(f"{base}.{alias.name}"):
                        matched = True
                if not matched and not node.level:
                    third_party_dotted.append(base)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name in _DYNAMIC_CALLS:
                literal = (
                    bool(node.args)
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                )
                if name in {"import_module", "__import__"} and literal:
                    assert isinstance(node.args[0], ast.Constant)
                    mod_str = str(node.args[0].value)
                    if not add_mod(mod_str):
                        third_party_dotted.append(mod_str)
                else:
                    dynamic_lines.append(node.lineno)

    pkgs: set[str] = set()
    for dotted in third_party_dotted:
        root = dotted.split(".")[0]
        if root in _STDLIB_MODULES or _module_file(repo, root, roots=roots, rev=rev) is not None:
            continue
        pkgs.update(_import_to_distributions(dotted))

    full_dump = ast.dump(tree, annotate_fields=True, include_attributes=False)
    full_sha = hashlib.sha256(full_dump.encode("utf-8")).hexdigest()

    lowered_leaf_names = {q.split(".")[-1] for q in lowered_qualnames if q}
    ext_leaf_names = {q.split(".")[-1] for q in external_qualnames if q}
    masked = _private_callees_only_from_lowered(tree, lowered_leaf_names, ext_leaf_names)
    if masked:
        import copy

        host_tree = _LoweredMasker(masked, ext_leaf_names).visit(copy.deepcopy(tree))
        ast.fix_missing_locations(host_tree)
        host_dump = ast.dump(host_tree, annotate_fields=True, include_attributes=False)
        host_sha = hashlib.sha256(host_dump.encode("utf-8")).hexdigest()
    else:
        host_sha = full_sha

    ext_digests: dict[str, str] = {}
    if ext_leaf_names:
        for stmt in ast.walk(tree):
            if (
                isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
                and stmt.name in ext_leaf_names
            ):
                ext_dump = ast.dump(stmt, annotate_fields=True, include_attributes=False)
                ext_digests[f"{path}::{stmt.name}"] = hashlib.sha256(
                    ext_dump.encode("utf-8")
                ).hexdigest()

    return found_mods, dynamic_lines, pkgs, full_sha, host_sha, ext_digests


def _resolve_transitive_packages(direct: Iterable[str], lock_text: str | None) -> frozenset[str]:
    if not lock_text:
        return frozenset(_canonical_package(p) for p in direct)
    try:
        data = tomllib.loads(lock_text)
    except Exception:  # noqa: BLE001
        return frozenset(_canonical_package(p) for p in direct)

    deps_map: dict[str, set[str]] = {}
    for pkg in data.get("package", []):
        if isinstance(pkg, Mapping) and "name" in pkg:
            name = _canonical_package(str(pkg["name"]))
            deps: set[str] = set()
            for dep in pkg.get("dependencies", []):
                if isinstance(dep, Mapping) and "name" in dep:
                    deps.add(_canonical_package(str(dep["name"])))
            extras = pkg.get("optional-dependencies", {})
            if isinstance(extras, Mapping):
                for edges in extras.values():
                    if isinstance(edges, list):
                        for dep in edges:
                            if isinstance(dep, Mapping) and "name" in dep:
                                deps.add(_canonical_package(str(dep["name"])))
            deps_map[name] = deps

    resolved: set[str] = set()
    queue = [_canonical_package(p) for p in direct]
    queue.extend(
        name
        for name in deps_map
        if any(fnmatch.fnmatchcase(name, glob) for glob in _ALWAYS_REACHABLE_PACKAGE_GLOBS)
    )
    while queue:
        curr = queue.pop()
        if curr in resolved:
            continue
        resolved.add(curr)
        for child in deps_map.get(curr, ()):
            if child not in resolved:
                queue.append(child)
    return frozenset(resolved)


def changed_packages_in_uv_lock(
    repo: Path,
    base_rev: str | None,
    head_rev: str | None = None,
) -> set[str] | None:
    """Return distribution names whose ``uv.lock`` entry changed between *base_rev* and *head_rev*."""
    if not base_rev:
        return None
    old_text = _read_text_at_rev(repo, "uv.lock", base_rev)
    new_text = _read_text_at_rev(repo, "uv.lock", head_rev)
    if old_text is None or new_text is None:
        return None
    try:
        old_data = tomllib.loads(old_text)
        curr_data = tomllib.loads(new_text)
    except Exception:  # noqa: BLE001
        return None

    def _pkg_map(data: Mapping[str, Any]) -> dict[str, tuple[Any, ...]]:
        out: dict[str, tuple[Any, ...]] = {}
        for p in data.get("package", []):
            if isinstance(p, Mapping) and "name" in p:
                out[_canonical_package(str(p["name"]))] = (
                    p.get("version"),
                    p.get("source"),
                    p.get("sdist"),
                    p.get("wheels"),
                    p.get("dependencies"),
                    p.get("optional-dependencies"),
                    p.get("dev-dependencies"),
                )
        return out

    old_map = _pkg_map(old_data)
    curr_map = _pkg_map(curr_data)
    return {
        name for name in (set(old_map) | set(curr_map)) if old_map.get(name) != curr_map.get(name)
    }


def compute_python_closure(
    repo: Path | str,
    *,
    entry: str | Sequence[str],
    roots: Sequence[str] = _DEFAULT_ROOTS,
    rev: str | None = None,
    soft_edges: Sequence[str] = (),
    dynamic_ok: Sequence[str] = (),
    data_prefixes: Sequence[str] = (),
    oracle_dirs: Sequence[str] = (),
    lowered_qualnames_by_file: Mapping[str, Sequence[str]] | None = None,
    external_qualnames_by_file: Mapping[str, Sequence[str]] | None = None,
    slug: str = "",
) -> ClosureResult:
    """Compute the static Python AST import closure from *entry* over *roots*."""
    repo_p = Path(repo).resolve()
    raw_entries = [entry] if isinstance(entry, str) else list(entry)
    resolved_entries: list[str] = []
    for raw_e in raw_entries:
        s = str(raw_e).strip()
        if not s:
            continue
        rel_e = _to_repo_rel(s, repo_p)
        if rel_e is None:
            raise FileNotFoundError(f"Closure entry/module {s!r} not found at rev={rev!r}")
        resolved_entries.append(rel_e)
    entries = tuple(resolved_entries)
    dyn_ok = {
        rel_d if (rel_d := _to_repo_rel(str(d), repo_p)) is not None else _norm_rel(str(d))
        for d in dynamic_ok
    }
    lmap = lowered_qualnames_by_file or {}
    emap = external_qualnames_by_file or {}

    files: set[str] = set()
    ast_digests: dict[str, str] = {}
    host_ast_digests: dict[str, str] = {}
    ext_body_digests: dict[str, str] = {}
    dynamic_sites: list[str] = []
    direct_pkgs: set[str] = set()
    queue: list[str] = list(entries)

    for soft in soft_edges:
        target = _module_file(repo_p, soft, roots=roots, rev=rev)
        if target is None:
            raise ValueError(f"Soft edge {soft!r} resolves to no file")
        queue.append(target)

    while queue:
        rel_path = queue.pop()
        if rel_path in files:
            continue
        source = _read_text_at_rev(repo_p, rel_path, rev)
        if source is None:
            raise FileNotFoundError(f"Closure entry/module {rel_path!r} not found at rev={rev!r}")
        files.add(rel_path)
        mods, dyn_lines, pkgs, full_sha, host_sha, ext_digs = _analyze_python_source(
            source,
            rel_path,
            repo=repo_p,
            roots=roots,
            rev=rev,
            lowered_qualnames=lmap.get(rel_path, ()),
            external_qualnames=emap.get(rel_path, ()),
        )
        ast_digests[rel_path] = full_sha
        host_ast_digests[rel_path] = host_sha
        ext_body_digests.update(ext_digs)
        direct_pkgs.update(pkgs)
        if dyn_lines and rel_path not in dyn_ok:
            dynamic_sites.extend(f"{rel_path}:{ln}" for ln in dyn_lines)
        for mod in mods:
            target = _module_file(repo_p, mod, roots=roots, rev=rev)
            if target is not None and target not in files:
                queue.append(target)

    lock_text = _read_text_at_rev(repo_p, "uv.lock", rev)
    packages = _resolve_transitive_packages(direct_pkgs, lock_text)
    return ClosureResult(
        entry_files=entries,
        files=frozenset(files),
        ast_digests=ast_digests,
        host_ast_digests=host_ast_digests,
        external_body_digests=ext_body_digests,
        dynamic_sites=tuple(sorted(dynamic_sites)),
        packages=packages,
        data_prefixes=tuple(_norm_rel(p) for p in data_prefixes),
        oracle_dirs=tuple(_norm_rel(p) for p in oracle_dirs),
        slug=slug,
    )


def row_is_stale(
    paths: Sequence[str],
    closure: ClosureResult | None,
    *,
    repo: Path | None = None,
    git_hash: str | None = None,
    head: str | None = None,
    uv_changed_packages: set[str] | None = None,
    narrowed_py_prefixes: Sequence[str] = ("src/aminx/", "scripts/parity/", "src/"),
    declared_oracle_dirs: Sequence[str] = (),
) -> bool:
    """Fail-safe per-row staleness predicate absorbed from ``aminx/tests/knob_gate/_closure.py``."""
    for raw in paths:
        path = _norm_rel(raw)
        if path in _ALWAYS_GLOBAL_FILES or path.startswith(_ALWAYS_GLOBAL_PREFIXES):
            return True
        if path == "uv.lock":
            if closure is None or not closure.sound:
                return True
            if uv_changed_packages is not None:
                changed_pkgs = uv_changed_packages
            elif repo is not None and git_hash is not None:
                changed_pkgs = changed_packages_in_uv_lock(repo, git_hash, head)
            else:
                changed_pkgs = None
            if changed_pkgs is None or bool(closure.packages & changed_pkgs):
                return True
            continue
        if path.startswith("aminx-oracles"):
            if closure is None or not closure.sound:
                return True
            if any(path.startswith(p) for p in closure.oracle_dirs):
                return True
            if not any(path.startswith(p) for p in declared_oracle_dirs):
                return True
            continue
        if path.startswith("tests/port/"):
            continue
        if not any(path.startswith(pref) for pref in narrowed_py_prefixes):
            continue
        if closure is None or not closure.sound:
            return True
        if path in closure.files or path.startswith(closure.data_prefixes):
            return True
        if path.endswith(".py"):
            continue
        if path.startswith("scripts/parity/") and path.endswith(".bth.toml"):
            continue
        return True
    return False


def loaded_outside_closure(
    loaded: Iterable[str],
    closure: ClosureResult,
    *,
    narrowed_py_prefixes: Sequence[str] = ("src/aminx/", "scripts/parity/", "src/"),
) -> list[str]:
    """Return runtime-loaded local ``.py`` files missing from the static closure (fail-safe check)."""
    return sorted(
        path
        for path in (_norm_rel(p) for p in loaded)
        if path.endswith(".py")
        and any(path.startswith(pref) for pref in narrowed_py_prefixes)
        and path not in closure.files
    )


# ---------------------------------------------------------------------------
# Subprocess Entry-Point Invocation for `--against <rev>` (No xtrax import!)
# ---------------------------------------------------------------------------


def invoke_code_key_plugins_subprocess(
    *,
    target_root: Path,
    entry_file: str,
    entry_qualname: str,
    shapes: Mapping[str, Any] | None = None,
    python_executable: str | None = None,
) -> list[dict[str, Any]] | None:
    """Invoke ``bathos.code_key`` entry points in an isolated interpreter against *target_root*.

    Never imports ``xtrax`` or ``jax`` inside the bathos process.
    """
    py_exe = python_executable or sys.executable
    script = (
        "import importlib, importlib.metadata, json, sys\n"
        "from pathlib import Path\n"
        "target_root, entry_file, entry_qual, shapes_json = sys.argv[1:5]\n"
        "shapes = json.loads(shapes_json)\n"
        "sys.path.insert(0, target_root)\n"
        "src_dir = Path(target_root) / 'src'\n"
        "if src_dir.is_dir(): sys.path.insert(0, str(src_dir))\n"
        "eps = sorted(importlib.metadata.entry_points(group='bathos.code_key'), key=lambda e: str(getattr(e, 'name', '')))\n"
        "if not eps:\n"
        "    print(json.dumps({'status': 'no_providers', 'rows': []}))\n"
        "    sys.exit(0)\n"
        "ep_path = Path(target_root) / entry_file\n"
        "ns = {}\n"
        "exec(compile(ep_path.read_text(encoding='utf-8'), str(ep_path), 'exec'), ns)\n"
        "fn = ns\n"
        "for part in entry_qual.split('.'):\n"
        "    fn = fn[part] if isinstance(fn, dict) else getattr(fn, part)\n"
        "rows = []\n"
        "for ep in eps:\n"
        "    try:\n"
        "        prov = ep.load()\n"
        "        res = prov(fn, shapes)\n"
        "        if isinstance(res, dict):\n"
        "            res.setdefault('provider', str(getattr(ep, 'name', 'code_key')))\n"
        "            rows.append(res)\n"
        "    except Exception as exc:\n"
        "        rows.append({'provider': str(getattr(ep, 'name', 'code_key')), 'status': 'failed', 'error': str(exc)})\n"
        "print(json.dumps({'status': 'ok', 'rows': rows}))\n"
    )
    env = dict(os.environ)
    try:
        proc = subprocess.run(
            [
                py_exe,
                "-c",
                script,
                str(target_root),
                entry_file,
                entry_qualname,
                json.dumps(dict(shapes or {})),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        parsed = json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return None
    rows = parsed.get("rows")
    return [dict(r) for r in rows if isinstance(r, Mapping)] if isinstance(rows, list) else None


def _materialize_rev_to_temp(repo: Path, rev: str, rel_paths: Iterable[str], dest: Path) -> None:
    for rel in rel_paths:
        txt = _read_text_at_rev(repo, rel, rev)
        if txt is not None:
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(txt, encoding="utf-8")


# ---------------------------------------------------------------------------
# Record Resolution & Unified Staleness Assessment (§3.15.2, §9.3.2)
# ---------------------------------------------------------------------------


def _default_decl_from_result(result_path: Path) -> Path:
    name = result_path.name
    stem = (
        name[: -len(".parity.result.json")]
        if name.endswith(".parity.result.json")
        else result_path.stem
    )
    return result_path.parent / f"{stem}.parity.bth.toml"


def _default_result_from_decl(decl_path: Path) -> Path:
    name = decl_path.name
    stem = name[: -len(".parity.bth.toml")] if name.endswith(".parity.bth.toml") else decl_path.stem
    return decl_path.parent / f"{stem}.parity.result.json"


def _parse_reference_heads(raw_heads: Sequence[str] | Mapping[str, str] | None) -> dict[str, str]:
    if raw_heads is None:
        return {}
    if isinstance(raw_heads, Mapping):
        return {
            str(k).strip(): str(v).strip()
            for k, v in raw_heads.items()
            if str(k).strip() and str(v).strip()
        }
    out: dict[str, str] = {}
    for item in raw_heads:
        s = str(item).strip()
        if "=" not in s:
            raise ParityStaleError(f"Invalid --reference-head {item!r}: expected <source>=<rev>")
        src, rev = s.split("=", 1)
        src_s = src.strip()
        rev_s = rev.strip()
        if not src_s or not rev_s:
            raise ParityStaleError(
                f"Invalid --reference-head {item!r}: expected non-empty <source>=<rev>"
            )
        out[src_s] = rev_s
    return out


def _resolve_record_artifacts(
    record: Path | str,
    *,
    decl_path: Path | str | None = None,
    result_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    _result_obj: Mapping[str, Any] | None = None,
    _declaration: Mapping[str, Any] | None = None,
) -> tuple[ParityStore, Path | None, Path | None, Mapping[str, Any] | None, dict[str, Any]]:
    raw_rec = str(record).strip()
    if not raw_rec and _result_obj is None:
        raise ParityStaleError("record identifier or path is required")
    cand = Path(raw_rec) if raw_rec else None
    res_p: Path | None = None
    if result_path is not None:
        raw_rp = str(result_path).strip()
        if not raw_rp:
            raise AuditUsageError("Result path must not be empty (--result-path)")
        res_p = Path(raw_rp).resolve()
        if not res_p.is_file():
            raise AuditUsageError(f"Result path not found or not a file: {res_p}")
    d_p: Path | None = None
    if decl_path is not None:
        raw_dp = str(decl_path).strip()
        if not raw_dp:
            raise AuditUsageError("Declaration path must not be empty (--decl-path)")
        d_p = Path(raw_dp).resolve()
        if not d_p.is_file():
            raise AuditUsageError(f"Declaration path not found or not a file: {d_p}")

    if cand is not None and cand.is_file():
        if cand.name.endswith(".parity.result.json") or cand.suffix == ".json":
            res_p = res_p or cand.resolve()
            if d_p is None:
                companion = _default_decl_from_result(res_p)
                if companion.is_file():
                    d_p = companion
        else:
            d_p = d_p or cand.resolve()
            if res_p is None:
                companion = _default_result_from_decl(d_p)
                if companion.is_file():
                    res_p = companion
    elif raw_rec and (
        (cand is not None and (cand.exists() or cand.is_symlink()))
        or raw_rec.endswith((".json", ".toml"))
        or "/" in raw_rec
        or "\\" in raw_rec
    ):
        raise AuditUsageError(f"Record artifact file not found: {raw_rec}")

    anchor = resolve_start_dir(d_p or res_p)
    if parity_store is not None and not str(parity_store).strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    explicit_store = (
        parity_store is not None
        and bool(str(parity_store).strip())
        and str(parity_store).strip().lower() != "none"
    )
    store, _ = require_parity_store(explicit=parity_store, start_dir=anchor)
    if explicit_store and not store.root.is_dir():
        raise AuditUsageError(f"Parity store directory not found: {store.root}")
    if catalog_dir is not None:
        raw_cat = str(catalog_dir).strip()
        if not raw_cat:
            raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
        cat_check = Path(raw_cat).resolve()
        if not cat_check.is_dir():
            raise AuditUsageError(f"Catalog directory not found: {cat_check}")

    result_obj: dict[str, Any] | None = dict(_result_obj) if _result_obj is not None else None
    if result_obj is None and res_p is not None:
        if not res_p.is_file():
            raise ParityStaleError(f"Result file not found: {res_p}")
        result_obj = json.loads(res_p.read_text(encoding="utf-8"))
    elif result_obj is None:
        seg = validate_safe_store_segment(raw_rec, "record_id")
        store_res_path = store.root / "results" / f"{seg}.json"
        if store_res_path.is_file():
            res_p = store_res_path
            result_obj = json.loads(store_res_path.read_text(encoding="utf-8"))
        else:
            # Search workspace for matching *.parity.result.json
            ws_root = anchor or Path.cwd()
            for p in sorted(ws_root.rglob("*.parity.result.json")):
                with contextlib.suppress(OSError, ValueError, json.JSONDecodeError):
                    loaded = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and loaded.get("record_id") == raw_rec:
                        res_p = p
                        result_obj = loaded
                        if d_p is None and _default_decl_from_result(p).is_file():
                            d_p = _default_decl_from_result(p)
                        break

    if result_obj is None:
        raise ParityStaleError(
            f"No graded result found for parity record {raw_rec!r} in {store.root}"
        )

    declaration: Mapping[str, Any] | None = _declaration
    if declaration is None:
        if d_p is not None and d_p.is_file():
            _, declaration = load_parsed_declaration(d_p)
        else:
            rec_sha = str(result_obj.get("record_sha256", "")).strip().lower()
            if _HEX64_RE.fullmatch(rec_sha) and store.has(rec_sha):
                declaration = tomllib.loads(store.get_bytes(rec_sha).decode("utf-8"))
    return store, d_p, res_p, declaration, result_obj


def _resolve_repo_root(
    decl_path: Path | None, result_path: Path | None, repo_root: Path | str | None
) -> Path | None:
    if repo_root is not None:
        return Path(repo_root).resolve()
    for base in (decl_path, result_path):
        if base is not None:
            for parent in [base.parent, *base.parent.parents]:
                if (parent / ".git").exists() or (parent / ".bth.toml").is_file():
                    return parent
    return None


def _match_reference_head(ref_pin: Mapping[str, Any], heads: Mapping[str, str]) -> str | None:
    if not heads:
        return None
    rkind = str(ref_pin.get("kind") or "")
    for key in (
        ref_pin.get("id"),
        ref_pin.get("base_record_id"),
        ref_pin.get("repo") if rkind != "chained_record" else None,
        "reference" if rkind != "chained_record" else None,
        "*",
    ):
        if isinstance(key, str) and key in heads:
            return heads[key]
    if rkind != "chained_record" and len(heads) == 1:
        # Match by repo basename or explicit single override (e.g. "upstream=<sha>")
        k, v = next(iter(heads.items()))
        repo = str(ref_pin.get("repo") or "")
        if k == "upstream" or (repo and repo.rstrip("/").endswith(f"/{k}")) or not repo:
            return v
    return None


def _expand_display_path(path_str: str) -> str:
    raw = str(path_str).strip()
    if raw == "~" or raw.startswith(("~/", "~\\")):
        return os.path.expanduser(raw)
    return raw


def _is_non_repo_display_token(path_str: str) -> bool:
    raw = str(path_str).strip()
    return not raw or raw.startswith(("<site-packages>/", "<stdlib>/", "redacted:", "failed:"))


def _to_repo_rel(path_str: str, repo_root: Path) -> str | None:
    raw = str(path_str).strip()
    if _is_non_repo_display_token(raw):
        return None
    expanded = _expand_display_path(raw)
    if expanded == "~" or expanded.startswith(("~/", "~\\")):
        return None
    try:
        repo_resolved = repo_root.resolve()
    except (OSError, RuntimeError):
        return None
    repo_abs = Path(os.path.abspath(repo_root))
    p = Path(expanded)
    if p.is_absolute():
        try:
            resolved_p = p.resolve()
        except (OSError, RuntimeError):
            return None
        if not resolved_p.is_relative_to(repo_resolved):
            return None
        abs_p = Path(os.path.abspath(expanded))
        for cand, rroot in ((abs_p, repo_abs), (abs_p, repo_resolved), (resolved_p, repo_resolved)):
            try:
                rel = cand.relative_to(rroot).as_posix()
                if rel and rel != ".":
                    return rel
            except ValueError:
                pass
        return None
    norm = _norm_rel(expanded)
    lex_norm = posixpath.normpath(norm) if norm else ""
    if not lex_norm or lex_norm in (".", "..") or lex_norm.startswith("../"):
        return None
    try:
        resolved_rel = (repo_resolved / lex_norm).resolve()
    except (OSError, RuntimeError):
        return None
    if not resolved_rel.is_relative_to(repo_resolved):
        return None
    return lex_norm


def _parent_init_paths(rel_paths: Iterable[str], roots: Sequence[str]) -> set[str]:
    out: set[str] = set()
    norm_roots = tuple(_norm_rel(r).rstrip("/") for r in roots)
    for raw in rel_paths:
        rel = _norm_rel(raw)
        for root in norm_roots:
            prefix = f"{root}/" if root else ""
            if prefix and not rel.startswith(prefix):
                continue
            inner = rel[len(prefix) :]
            parts = inner.split("/")[:-1]
            cur = prefix.rstrip("/")
            for part in parts:
                cur = f"{cur}/{part}" if cur else part
                out.add(f"{cur}/__init__.py")
    return out


def _check_code_key_staleness(
    *,
    cell: Mapping[str, Any],
    pin_set: Mapping[str, Any],
    repo_root: Path | None,
    against_rev: str | None,
    runs_by_id: Mapping[str, Run],
    store: ParityStore | None,
    target_code_keys: Mapping[str, Any] | None,
    target_files: Mapping[str, str] | None,
    uv_changed_packages: set[str] | None,
    dynamic_ok: Sequence[str] = (),
) -> tuple[list[str], list[str], bool]:
    """Return ``(overlays, reasons, incomparable)`` for a cell's ``code_key`` pin."""
    overlays: list[str] = []
    reasons: list[str] = []
    incomparable = False

    raw_ck_pin = pin_set.get("code_key")
    ck_pin: Mapping[str, Any] = raw_ck_pin if isinstance(raw_ck_pin, Mapping) else {}
    incomp_reasons = pin_set.get("incomparable_reasons") or ()
    if incomp_reasons:
        incomparable = True
        for ir in incomp_reasons:
            overlays.append(format_stale_overlay("code_key", "pooled", str(ir)))
            reasons.append(str(ir))

    rows = [r for r in (ck_pin.get("rows") or ()) if isinstance(r, Mapping)]
    recorded_scopes = [s for s in (ck_pin.get("scopes") or ()) if isinstance(s, Mapping)]
    recorded_consts = list(ck_pin.get("constants_digests") or ())
    external_bodies = [
        eb for eb in (ck_pin.get("external_bodies") or ()) if isinstance(eb, Mapping)
    ]
    entry_files = [str(f) for f in (ck_pin.get("entry_files") or ()) if str(f).strip()]
    layer = str(ck_pin.get("layer_under_test") or "")
    closure_only_layer = layer in ("pipeline", "api", "cli")

    # Pre-compute AST import closure at against_rev so full reachable repo files can be materialized
    repo_entry_files: list[str] = []
    roots: tuple[str, ...] = ("",)
    lowered_by_file: dict[str, list[str]] = {}
    ext_by_file: dict[str, list[str]] = {}
    target_closure: ClosureResult | None = None
    materialize_files: list[str] = []
    loaded_mods = ck_pin.get("loaded_modules") or ()
    loaded_paths = [
        str(m.get("path") or "") for m in loaded_mods if isinstance(m, Mapping) and m.get("path")
    ]
    loaded_repo_paths: set[str] = set()
    unresolvable_entries: list[str] = []

    if repo_root is not None:
        repo_abs = Path(os.path.abspath(repo_root))
        repo_res = repo_root.resolve()
        for ef in entry_files:
            if _is_non_repo_display_token(ef):
                continue
            rel_ef = _to_repo_rel(ef, repo_root)
            if rel_ef is not None:
                repo_entry_files.append(rel_ef)
            else:
                expanded_ef = _expand_display_path(ef)
                ext_p = Path(expanded_ef)
                abs_ef = Path(os.path.abspath(expanded_ef)) if ext_p.is_absolute() else None
                in_repo_lex = abs_ef is not None and (
                    abs_ef.is_relative_to(repo_abs) or abs_ef.is_relative_to(repo_res)
                )
                if in_repo_lex or not (
                    ext_p.is_absolute() and ext_p.is_file() and against_rev is None
                ):
                    unresolvable_entries.append(ef)

    if repo_root is not None and unresolvable_entries:
        overlays.append(
            format_stale_overlay(
                "code_key:closure",
                "valid",
                f"Closure entry/module {unresolvable_entries[0]!r} not found under repo {repo_root}",
            )
        )
        reasons.append("closure_unresolvable:FileNotFoundError")

    if repo_root is not None and repo_entry_files and not unresolvable_entries:
        roots = tuple(r for r in _DEFAULT_ROOTS if (repo_root / r).exists()) or ("",)
        if not closure_only_layer:
            for r in rows:
                ef = r.get("entry_file")
                qn = r.get("entry_qualname")
                if isinstance(ef, str) and ef.strip() and isinstance(qn, str) and qn.strip():
                    rel_ef = _to_repo_rel(ef, repo_root)
                    if rel_ef is not None:
                        lowered_by_file.setdefault(rel_ef, []).append(qn.strip())
            for eb in external_bodies:
                ef = eb.get("file") or (entry_files[0] if entry_files else None)
                qn = eb.get("qualname") or eb.get("target")
                if isinstance(ef, str) and ef.strip() and isinstance(qn, str) and qn.strip():
                    rel_ef = _to_repo_rel(ef, repo_root)
                    if rel_ef is not None:
                        ext_by_file.setdefault(rel_ef, []).append(qn.strip())

        try:
            target_closure = compute_python_closure(
                repo_root,
                entry=repo_entry_files,
                roots=roots,
                rev=against_rev,
                dynamic_ok=dynamic_ok,
                lowered_qualnames_by_file=lowered_by_file,
                external_qualnames_by_file=ext_by_file,
            )
        except (FileNotFoundError, ValueError, SyntaxError) as exc:
            overlays.append(format_stale_overlay("code_key:closure", "valid", str(exc)))
            reasons.append(f"closure_unresolvable:{type(exc).__name__}")
            return overlays, reasons, incomparable

        loaded_repo_paths = {
            rel_lp for lp in loaded_paths if (rel_lp := _to_repo_rel(lp, repo_root)) is not None
        }
        base_mat = (
            set(target_closure.files) | set(repo_entry_files) | loaded_repo_paths | set(ext_by_file)
        )
        materialize_files = sorted(base_mat | _parent_init_paths(base_mat, roots))

    # 1. Explicit or plugin-derived target_code_keys check (graph_key, constants_digest, scope)
    resolved_target_ck = dict(target_code_keys) if isinstance(target_code_keys, Mapping) else None
    if (
        resolved_target_ck is None
        and against_rev is not None
        and repo_root is not None
        and repo_entry_files
        and not closure_only_layer
    ):
        eps: list[Any] = []
        try:
            eps = list(importlib.metadata.entry_points(group="bathos.code_key"))
        except Exception as exc:  # noqa: BLE001
            overlays.append(
                format_stale_overlay("code_key:plugin", "ok", f"{type(exc).__name__}: {exc}")
            )
            reasons.append("code_key_plugin_failed")
        if eps and rows:
            qn_row = next((r for r in rows if str(r.get("entry_qualname") or "").strip()), rows[0])
            qn = str(qn_row.get("entry_qualname") or "").strip()
            raw_ep_file = str(qn_row.get("entry_file") or "")
            entry_rel = (
                _to_repo_rel(raw_ep_file, repo_root) if raw_ep_file else None
            ) or repo_entry_files[0]
            if not qn:
                if ck_pin.get("has_graph_key"):
                    overlays.append(
                        format_stale_overlay("code_key:plugin", "ok", "missing_entry_qualname")
                    )
                    reasons.append("code_key_plugin_failed")
            else:
                try:
                    with tempfile.TemporaryDirectory() as tmpd:
                        tdir = Path(tmpd)
                        _materialize_rev_to_temp(
                            repo_root, against_rev, materialize_files or repo_entry_files, tdir
                        )
                        sub_rows = invoke_code_key_plugins_subprocess(
                            target_root=tdir,
                            entry_file=entry_rel,
                            entry_qualname=qn,
                        )
                except Exception as exc:  # noqa: BLE001
                    overlays.append(
                        format_stale_overlay(
                            "code_key:plugin", "ok", f"{type(exc).__name__}: {exc}"
                        )
                    )
                    reasons.append("code_key_plugin_failed")
                else:
                    if sub_rows is None:
                        overlays.append(
                            format_stale_overlay("code_key:plugin", "ok", "subprocess_failed")
                        )
                        reasons.append("code_key_plugin_failed")
                    else:
                        for sr in sub_rows:
                            if sr.get("status") in ("ok", "complete"):
                                resolved_target_ck = sr
                                break
                        if resolved_target_ck is None:
                            fail_detail = next(
                                (
                                    str(sr.get("error") or sr.get("status") or "failed")
                                    for sr in sub_rows
                                    if isinstance(sr, Mapping)
                                ),
                                "no_ok_row",
                            )
                            overlays.append(
                                format_stale_overlay("code_key:plugin", "ok", fail_detail)
                            )
                            reasons.append("code_key_plugin_failed")

    graph_key_matched = False
    if resolved_target_ck is not None and not closure_only_layer:
        tgt_scope = resolved_target_ck.get("scope")
        scope_ok = True
        for rsc in recorded_scopes:
            ok, sc_reason = compare_code_key_scopes(
                rsc, tgt_scope if isinstance(tgt_scope, Mapping) else None
            )
            if not ok:
                scope_ok = False
                incomparable = True
                overlays.append(
                    format_stale_overlay("code_key", "scope", sc_reason or "incomparable")
                )
                reasons.append(sc_reason or "incomparable_scope")
        tgt_dig = _norm_sha(
            resolved_target_ck.get("code_digest")
            or resolved_target_ck.get("graph_key")
            or resolved_target_ck.get("key")
        )
        tgt_const = _norm_sha(resolved_target_ck.get("constants_digest"))
        rec_graph_digs = [
            _norm_sha(r.get("code_digest"))
            for r in rows
            if r.get("coverage") == "graph_key" or r.get("status") in ("ok", "complete")
        ]
        rec_graph_digs = [d for d in rec_graph_digs if d is not None]
        if tgt_dig is not None and rec_graph_digs and tgt_dig not in rec_graph_digs:
            overlays.append(format_stale_overlay("code_key:graph_key", rec_graph_digs[0], tgt_dig))
            reasons.append("graph_key_changed")
        elif tgt_const is not None and recorded_consts and tgt_const not in recorded_consts:
            overlays.append(
                format_stale_overlay("code_key:constants_digest", recorded_consts[0], tgt_const)
            )
            reasons.append("constants_digest_changed")
        elif (
            tgt_dig is not None
            and rec_graph_digs
            and scope_ok
            and not incomparable
            and ck_pin.get("has_graph_key")
            and resolved_target_ck.get("coverage") in (None, "graph_key")
        ):
            graph_key_matched = True

    # 2. Host-side AST import-closure check (always checks host code, external_bodies, dynamic imports, uv.lock)
    base_commits: list[str] = []
    for rid in cell.get("evidence_run_ids") or ():
        run = runs_by_id.get(str(rid))
        if run is not None and _norm_commit(run.git_hash) and set(str(run.git_hash)) != {"0"}:
            base_commits.append(str(run.git_hash))
    base_rev = base_commits[0] if base_commits else None

    if repo_root is not None and target_closure is not None:
        # Lowered-body clearing is ONLY permitted when resolved_target_ck produced a valid, scope-compatible match.
        use_graph_clearing = bool(graph_key_matched and not closure_only_layer)

        if not target_closure.sound:
            overlays.append(
                format_stale_overlay(
                    "code_key:dynamic_import", "sound", target_closure.dynamic_sites[0]
                )
            )
            reasons.append("dynamic_import_in_closure")

        # Validate runtime loaded files against static closure
        if loaded_repo_paths:
            outside = loaded_outside_closure(
                sorted(loaded_repo_paths),
                target_closure,
                narrowed_py_prefixes=tuple(f"{r}/" for r in roots if r) or ("src/",),
            )
            if outside:
                overlays.append(format_stale_overlay("code_key:closure", "covered", outside[0]))
                reasons.append("loaded_outside_closure")

        if base_rev is not None and _file_exists_at_rev(repo_root, repo_entry_files[0], base_rev):
            try:
                base_closure = compute_python_closure(
                    repo_root,
                    entry=repo_entry_files,
                    roots=roots,
                    rev=base_rev,
                    dynamic_ok=dynamic_ok,
                    lowered_qualnames_by_file=lowered_by_file,
                    external_qualnames_by_file=ext_by_file,
                )
            except (FileNotFoundError, ValueError, SyntaxError):
                base_closure = None

            if base_closure is not None:
                if not base_closure.sound:
                    overlays.append(
                        format_stale_overlay(
                            "code_key:dynamic_import", "sound", base_closure.dynamic_sites[0]
                        )
                    )
                    reasons.append("dynamic_import_in_closure")
                # Check external callback bodies first (NC 7)
                for ext_k, base_ext_sha in base_closure.external_body_digests.items():
                    tgt_ext_sha = target_closure.external_body_digests.get(ext_k)
                    if tgt_ext_sha != base_ext_sha:
                        overlays.append(
                            format_stale_overlay("code_key:closure", base_ext_sha, tgt_ext_sha)
                        )
                        reasons.append("external_body_closure_changed")
                # Check closure files
                all_closure_files = set(base_closure.files) | set(target_closure.files)
                for fpath in sorted(all_closure_files):
                    if target_files and fpath in target_files:
                        continue
                    base_map = (
                        base_closure.host_ast_digests
                        if use_graph_clearing
                        else base_closure.ast_digests
                    )
                    tgt_map = (
                        target_closure.host_ast_digests
                        if use_graph_clearing
                        else target_closure.ast_digests
                    )
                    if base_map.get(fpath) != tgt_map.get(fpath):
                        overlays.append(
                            format_stale_overlay(
                                "code_key:closure", base_map.get(fpath), tgt_map.get(fpath)
                            )
                        )
                        reasons.append(f"closure_changed:{fpath}")
                # Check uv.lock dependencies reachable by closure
                if uv_changed_packages is not None or against_rev is not None:
                    chg_pkgs = (
                        uv_changed_packages
                        if uv_changed_packages is not None
                        else changed_packages_in_uv_lock(repo_root, base_rev, against_rev)
                    )
                    if chg_pkgs and (base_closure.packages & chg_pkgs):
                        hit = sorted(base_closure.packages & chg_pkgs)[0]
                        overlays.append(format_stale_overlay("code_key:dependency", hit, "bumped"))
                        reasons.append(f"dependency_changed:{hit}")

    # Direct file-hash override map check
    if target_files:
        for fpath, new_sha in sorted(target_files.items()):
            norm_fpath = (
                _to_repo_rel(fpath, repo_root) if repo_root is not None else None
            ) or _norm_rel(fpath)
            for r in rows:
                raw_rf = r.get("entry_file")
                norm_rf = (
                    (_to_repo_rel(str(raw_rf), repo_root) if repo_root is not None else None)
                    or _norm_rel(str(raw_rf))
                    if isinstance(raw_rf, str) and raw_rf.strip()
                    else None
                )
                if (
                    norm_rf == norm_fpath
                    and r.get("entry_file_sha256")
                    and r["entry_file_sha256"] != new_sha
                ):
                    overlays.append(
                        format_stale_overlay("code_key:closure", r["entry_file_sha256"], new_sha)
                    )
                    reasons.append(f"closure_file_changed:{norm_fpath}")

    _ = store
    return overlays, reasons, incomparable


def _check_cell_pins(
    *,
    cell: Mapping[str, Any],
    store: ParityStore | None,
    runs_by_id: Mapping[str, Run],
    repo_root: Path | None,
    against_rev: str | None,
    reference_heads: Mapping[str, str],
    target_code_keys: Mapping[str, Any] | None,
    target_files: Mapping[str, str] | None,
    target_registry_id: str | None,
    target_env: Mapping[str, Any] | None,
    target_backend: Mapping[str, Any] | None,
    target_inputs: Mapping[str, Sequence[str]] | None,
    target_weights: Mapping[str, Any] | None,
    target_node_graph_pins: Mapping[str, Any] | None = None,
    target_reference_settings: Mapping[str, Any] | None = None,
    producer_script_path: Path | None = None,
    uv_changed_packages: set[str] | None = None,
) -> tuple[list[str], list[str], bool]:
    """Compare one cell's ``pin_set`` against target revisions. Returns ``(overlays, reasons, incomparable)``."""
    pin_set = cell.get("pin_set")
    if not isinstance(pin_set, Mapping) or not pin_set:
        return [], [], False

    overlays: list[str] = list(cell.get("overlays") or ())
    reasons: list[str] = []
    incomparable = False

    def _add(ov: str, reason: str) -> None:
        if ov not in overlays:
            overlays.append(ov)
        if reason not in reasons:
            reasons.append(reason)

    # 1. Reference pin
    ref_pin = pin_set.get("reference") if isinstance(pin_set.get("reference"), Mapping) else {}
    rkind = str(ref_pin.get("kind") or "")
    head_override = _match_reference_head(ref_pin, reference_heads)
    if rkind == "upstream_live":
        if ref_pin.get("form") == "release":
            if head_override is not None:
                cur_ver = str(ref_pin.get("version") or "")
                cur_sha = str(ref_pin.get("artifact_sha256") or "")
                if head_override != cur_ver and head_override.lower() != cur_sha.lower():
                    _add(
                        format_stale_overlay("reference", cur_ver or cur_sha, head_override),
                        "reference_release_changed",
                    )
        else:
            if head_override is not None and not _commits_equal(
                ref_pin.get("commit"), head_override
            ):
                _add(
                    format_stale_overlay("reference", ref_pin.get("commit"), head_override),
                    "reference_commit_changed",
                )
    elif rkind == "sealed_dump":
        dump_sha = _norm_sha(ref_pin.get("dump_sha256"))
        if head_override is not None and dump_sha is not None and head_override.lower() != dump_sha:
            _add(format_stale_overlay("reference", dump_sha, head_override), "fixture_dump_changed")
        if producer_script_path is not None and producer_script_path.is_file():
            cur_script_sha = hashlib.sha256(producer_script_path.read_bytes()).hexdigest()
            rec_script_sha = _norm_sha(ref_pin.get("producer_script_sha256"))
            if rec_script_sha is not None and cur_script_sha != rec_script_sha:
                _add(
                    format_stale_overlay("fixture:producer_script", rec_script_sha, cur_script_sha),
                    "fixture_producer_script_changed",
                )
        elif dump_sha is not None and store is not None:
            sd_meta = _load_sealed_dump_meta(store, dump_sha)
            rec_pk = _norm_sha(ref_pin.get("producer_key"))
            if sd_meta is not None and rec_pk is not None and sd_meta.get("producer_key") != rec_pk:
                _add(
                    format_stale_overlay(
                        "fixture:producer_key", rec_pk, sd_meta.get("producer_key")
                    ),
                    "fixture_producer_key_changed",
                )
    elif rkind == "chained_record":
        base_id = str(ref_pin.get("base_record_id") or "").strip()
        rec_base_sha = _norm_sha(ref_pin.get("base_result_sha256"))
        if (
            head_override is not None
            and rec_base_sha is not None
            and head_override.lower() != rec_base_sha
        ):
            _add(
                format_stale_overlay("reference", rec_base_sha, head_override),
                "chained_base_result_replaced",
            )
        elif base_id and rec_base_sha is not None and store is not None:
            with contextlib.suppress(ValueError):
                seg = validate_safe_store_segment(base_id, "base_record_id")
                res_file = store.root / "results" / f"{seg}.json"
                if res_file.is_file():
                    cur_base_sha = hashlib.sha256(res_file.read_bytes()).hexdigest()
                    if cur_base_sha != rec_base_sha:
                        _add(
                            format_stale_overlay("reference", rec_base_sha, cur_base_sha),
                            "chained_base_result_replaced",
                        )

    # 2. Registry pin
    rec_reg_id = str(pin_set.get("registry_id") or "").strip().lower()
    if (
        target_registry_id is not None
        and rec_reg_id
        and target_registry_id.strip().lower() != rec_reg_id
    ):
        _add(
            format_stale_overlay("registry", rec_reg_id, target_registry_id.strip().lower()),
            "registry_id_changed",
        )

    # 3. Pool-critical env pin (git_sha & hostname excluded!)
    if target_env is not None:
        tgt_env_pin = extract_pool_critical_env(target_env)
        rec_ours_envs = (pin_set.get("pool_critical_env") or {}).get("ours") or ()
        if tgt_env_pin is not None and rec_ours_envs and tgt_env_pin not in rec_ours_envs:
            _add(
                format_stale_overlay("environment", "recorded", "changed"),
                "pool_critical_env_changed",
            )

    # 4. Comparison backend pin (numpy_version excluded!)
    if target_backend is not None:
        tgt_bk = strip_environment_backend_keys(target_backend)
        rec_bk = strip_environment_backend_keys(pin_set.get("comparison_backend"))
        if tgt_bk and rec_bk and tgt_bk != rec_bk:
            _add(
                format_stale_overlay(
                    "comparison_backend", rec_bk.get("file_sha256"), tgt_bk.get("file_sha256")
                ),
                "comparison_backend_changed",
            )

    # 5. Inputs & Weights pins
    if target_inputs is not None:
        rec_inps = pin_set.get("inputs") or {}
        for side in ("ours", "reference"):
            if side in target_inputs:
                tgt_side = sorted(str(x).strip().lower() for x in target_inputs[side])
                if tgt_side != list(rec_inps.get(side) or ()):
                    _add(
                        format_stale_overlay(f"inputs:{side}", "recorded", "changed"),
                        f"inputs_{side}_changed",
                    )
    if target_weights is not None:
        rec_w = pin_set.get("weights") or {}
        if "ours" in target_weights and target_weights["ours"] != (rec_w.get("ours") or {}).get(
            "artifact_sha256"
        ):
            _add(
                format_stale_overlay(
                    "weights:ours",
                    (rec_w.get("ours") or {}).get("artifact_sha256"),
                    target_weights["ours"],
                ),
                "weights_changed",
            )

    # 6. Code key + AST closure check
    ck_ovs, ck_reasons, ck_incomp = _check_code_key_staleness(
        cell=cell,
        pin_set=pin_set,
        repo_root=repo_root,
        against_rev=against_rev,
        runs_by_id=runs_by_id,
        store=store,
        target_code_keys=target_code_keys,
        target_files=target_files,
        uv_changed_packages=uv_changed_packages,
    )
    for ov in ck_ovs:
        if ov not in overlays:
            overlays.append(ov)
    for r in ck_reasons:
        if r not in reasons:
            reasons.append(r)
    if ck_incomp:
        incomparable = True

    # 7. Node-graph pin drift (#7096 P4)
    comp_id = str(cell.get("component_id") or "").strip()
    rec_ng = pin_set.get("node_graph_pins")
    if (
        target_node_graph_pins is not None
        and comp_id
        and comp_id in target_node_graph_pins
        and rec_ng is not None
    ):
        tgt_ng = _canonicalize_node_graph_pins(target_node_graph_pins[comp_id] or ())
        if _canonicalize_node_graph_pins(rec_ng) != tgt_ng:
            _add(format_stale_overlay("node_graph", "recorded", "changed"), "node_graph_changed")
    elif (
        target_code_keys is not None
        and isinstance(rec_ng, Sequence)
        and not isinstance(rec_ng, (str, bytes))
    ):
        tgt_digs: list[str] = []
        for v in target_code_keys.values():
            if isinstance(v, Mapping) and (v.get("code_digest") or v.get("graph_key")):
                tgt_digs.append(str(_norm_sha(v.get("code_digest") or v.get("graph_key")) or ""))
            elif isinstance(v, str) and v.strip():
                tgt_digs.append(str(_norm_sha(v) or v.strip()))
        rec_digs = [
            str(item.get("code_digest") or "") for item in rec_ng if isinstance(item, Mapping)
        ]
        if tgt_digs and rec_digs and any(d not in tgt_digs for d in rec_digs):
            _add(format_stale_overlay("node_graph", "recorded", "changed"), "node_graph_changed")

    # 8. [reference_settings.*] pin drift (#7096 P1)
    if target_reference_settings is not None:
        rec_rs = (
            pin_set.get("reference_settings")
            if isinstance(pin_set.get("reference_settings"), Mapping)
            else {}
        )
        tgt_rs = {
            str(sid).strip(): hashlib.sha256(canonical_json(row).encode("utf-8")).hexdigest()
            for sid, row in target_reference_settings.items()
            if str(sid).strip() and isinstance(row, Mapping)
        }
        if dict(rec_rs) != tgt_rs:
            _add(
                format_stale_overlay("reference_settings", "recorded", "changed"),
                "setting_deviation_undeclared",
            )

    return overlays, reasons, incomparable


def _load_runs_for_result(
    catalog_dir: Path | None, result_obj: Mapping[str, Any]
) -> dict[str, Run]:
    if catalog_dir is None or not catalog_dir.exists():
        return {}
    from bathos.parity.grader import _load_runs_by_id

    run_ids: list[str] = []
    for er in result_obj.get("evidence_runs") or ():
        if isinstance(er, Mapping) and er.get("run_id"):
            run_ids.append(str(er["run_id"]))
    for c in result_obj.get("cells") or ():
        if isinstance(c, Mapping):
            for rid in c.get("evidence_run_ids") or ():
                if rid and str(rid) not in run_ids:
                    run_ids.append(str(rid))
    if not run_ids:
        return {}
    return _load_runs_by_id(catalog_dir, run_ids)


def _resolve_decl_for_base(
    store: ParityStore,
    base_res_obj: Mapping[str, Any],
    decl_prefix: str | None,
) -> Mapping[str, Any] | None:
    rec_sha = str(base_res_obj.get("record_sha256", "")).strip().lower()
    if _HEX64_RE.fullmatch(rec_sha) and store.has(rec_sha):
        with contextlib.suppress(OSError, ValueError, tomllib.TOMLDecodeError):
            return tomllib.loads(store.get_bytes(rec_sha).decode("utf-8"))
    if decl_prefix:
        pref = decl_prefix.strip().lower()
        if _HEX64_RE.fullmatch(pref) and store.has(pref):
            with contextlib.suppress(OSError, ValueError, tomllib.TOMLDecodeError):
                return tomllib.loads(store.get_bytes(pref).decode("utf-8"))
        if len(pref) >= 2 and (store.root / pref[:2]).is_dir():
            matches = sorted(
                p
                for p in (store.root / pref[:2]).iterdir()
                if p.is_file() and p.name.startswith(pref) and _HEX64_RE.fullmatch(p.name)
            )
            if len(matches) == 1:
                with contextlib.suppress(OSError, ValueError, tomllib.TOMLDecodeError):
                    return tomllib.loads(store.get_bytes(matches[0].name).decode("utf-8"))
    return None


def _chained_base_is_stale(
    *,
    declaration: Mapping[str, Any] | None,
    result_obj: Mapping[str, Any],
    store: ParityStore,
    catalog_dir: Path | None,
    against_rev: str | None,
    reference_heads: Mapping[str, str],
    repo_root: Path | None,
    target_code_keys: Mapping[str, Any] | None,
    target_files: Mapping[str, str] | None,
    target_registry_id: str | None,
    target_env: Mapping[str, Any] | None,
    target_backend: Mapping[str, Any] | None,
    producer_script_path: Path | None = None,
    uv_changed_packages: set[str] | None = None,
    visited: set[str],
) -> tuple[bool, str | None]:
    """Return ``(base_stale, base_record_id)`` checking stored axes and recursive base staleness (§9.3.2)."""
    gi = (
        result_obj.get("grade_inputs")
        if isinstance(result_obj.get("grade_inputs"), Mapping)
        else {}
    )
    cb = gi.get("chained_base") if isinstance(gi, Mapping) else None
    if isinstance(cb, Mapping) and cb.get("freshness") == "stale":
        return True, str(cb.get("record_id") or "") or None

    ref_entry = (
        resolve_authoritative_reference(declaration)
        if declaration and declaration.get("reference")
        else {}
    )
    if not isinstance(ref_entry, Mapping) or ref_entry.get("kind") != "chained_record":
        return False, None
    raw_ident = ref_entry.get("identity")
    ident: Mapping[str, Any] = raw_ident if isinstance(raw_ident, Mapping) else {}
    base_rec_raw = str(ident.get("base_record", "")).strip()
    if not base_rec_raw:
        return False, None
    try:
        base_id, decl_prefix = parse_base_record_ref(base_rec_raw)
    except ValueError:
        return False, None
    if base_id in visited:
        return False, base_id

    # Load base result from store (by results/<base_id>.json or base_result_sha256)
    base_res_obj: dict[str, Any] | None = None
    base_res_path: Path | None = None
    with contextlib.suppress(ValueError):
        seg = validate_safe_store_segment(base_id, "base_record_id")
        cand = store.root / "results" / f"{seg}.json"
        if cand.is_file():
            base_res_path = cand
            base_res_obj = json.loads(cand.read_text(encoding="utf-8"))
    if base_res_obj is None:
        base_sha = _norm_sha(ident.get("base_result_sha256"))
        if base_sha and store.has(base_sha):
            with contextlib.suppress(Exception):
                base_res_obj = json.loads(store.get_bytes(base_sha).decode("utf-8"))
    if not isinstance(base_res_obj, Mapping):
        return False, base_id

    # If the base result's stored clauses already read stale -> base is stale!
    for cl in base_res_obj.get("clauses") or ():
        if isinstance(cl, Mapping):
            fr = (cl.get("axes") or {}).get("freshness")
            if isinstance(fr, Mapping) and fr.get("value") == "stale":
                return True, base_id

    # Recursively assess staleness of the base record (A -> B -> C transitive chain!)
    # Run even when base_res_path is None and base_res_obj came from store.get_bytes(base_sha).
    base_decl = (
        None
        if base_res_path is not None
        else _resolve_decl_for_base(store, base_res_obj, decl_prefix)
    )
    sub = assess_record_staleness(
        base_res_path if base_res_path is not None else base_id,
        parity_store=store.root,
        catalog_dir=catalog_dir,
        against_rev=against_rev,
        reference_heads=reference_heads,
        repo_root=repo_root,
        target_code_keys=target_code_keys,
        target_files=target_files,
        target_registry_id=target_registry_id,
        target_env=target_env,
        target_backend=target_backend,
        producer_script_path=producer_script_path,
        uv_changed_packages=uv_changed_packages,
        _visited=visited | {base_id},
        _result_obj=base_res_obj if base_res_path is None else None,
        _declaration=base_decl if base_res_path is None else None,
    )
    if sub.get("freshness") == "stale":
        return True, base_id
    return False, base_id


def assess_record_staleness(
    record: Path | str,
    *,
    decl_path: Path | str | None = None,
    result_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    against_rev: str | None = None,
    reference_heads: Sequence[str] | Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    target_code_keys: Mapping[str, Any] | None = None,
    target_files: Mapping[str, str] | None = None,
    target_registry_id: str | None = None,
    target_env: Mapping[str, Any] | None = None,
    target_backend: Mapping[str, Any] | None = None,
    target_inputs: Mapping[str, Sequence[str]] | None = None,
    target_weights: Mapping[str, Any] | None = None,
    target_node_graph_pins: Mapping[str, Any] | None = None,
    target_reference_settings: Mapping[str, Any] | None = None,
    producer_script_path: Path | str | None = None,
    uv_changed_packages: set[str] | None = None,
    _visited: set[str] | None = None,
    _result_obj: Mapping[str, Any] | None = None,
    _declaration: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute unified per-cell and record-level staleness for *record* against target revisions."""
    ref_heads_map = _parse_reference_heads(reference_heads)
    store, d_p, res_p, declaration, result_obj = _resolve_record_artifacts(
        record,
        decl_path=decl_path,
        result_path=result_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        _result_obj=_result_obj,
        _declaration=_declaration,
    )
    record_id = str(result_obj.get("record_id") or "")
    visited = set(_visited or ()) | {record_id}
    cat_dir = Path(catalog_dir).resolve() if catalog_dir is not None else default_catalog_dir()
    runs_by_id = _load_runs_for_result(cat_dir, result_obj)
    resolved_repo = _resolve_repo_root(d_p, res_p, repo_root)
    prod_path = Path(producer_script_path).resolve() if producer_script_path is not None else None

    updated_cells: list[dict[str, Any]] = []
    stale_cells_detail: list[dict[str, Any]] = []
    all_reasons: list[str] = []
    any_incomparable = False
    re_runs: set[str] = set()
    re_fixtures: set[str] = set()

    for raw_cell in result_obj.get("cells") or ():
        cell = dict(raw_cell)
        verdict = str(cell.get("verdict", ""))
        if verdict in R_AND_D_VERDICTS:
            ovs, reasons, incomp = _check_cell_pins(
                cell=cell,
                store=store,
                runs_by_id=runs_by_id,
                repo_root=resolved_repo,
                against_rev=against_rev,
                reference_heads=ref_heads_map,
                target_code_keys=target_code_keys,
                target_files=target_files,
                target_registry_id=target_registry_id,
                target_env=target_env,
                target_backend=target_backend,
                target_inputs=target_inputs,
                target_weights=target_weights,
                target_node_graph_pins=target_node_graph_pins,
                target_reference_settings=target_reference_settings,
                producer_script_path=prod_path,
                uv_changed_packages=uv_changed_packages,
            )
            cell["overlays"] = ovs
            if incomp:
                any_incomparable = True
            for r in reasons:
                if r not in all_reasons:
                    all_reasons.append(r)
            if any(str(o).startswith(STALE_OVERLAY_PREFIX) for o in ovs):
                stale_cells_detail.append(
                    {
                        "cell_id": str(cell.get("cell_id", "")),
                        "verdict": verdict,
                        "overlays": list(ovs),
                        "reasons": list(reasons),
                        "incomparable": incomp,
                    }
                )
                for rid in cell.get("evidence_run_ids") or ():
                    re_runs.add(str(rid))
                if any("fixture" in r for r in reasons):
                    re_fixtures.add(str(cell.get("cell_id", "")))
        updated_cells.append(cell)

    stale_count = sum(
        1
        for c in updated_cells
        if c.get("verdict") in R_AND_D_VERDICTS
        and any(str(ov).startswith(STALE_OVERLAY_PREFIX) for ov in (c.get("overlays") or ()))
    )

    base_stale, base_record_id = _chained_base_is_stale(
        declaration=declaration,
        result_obj=result_obj,
        store=store,
        catalog_dir=cat_dir,
        against_rev=against_rev,
        reference_heads=ref_heads_map,
        repo_root=resolved_repo,
        target_code_keys=target_code_keys,
        target_files=target_files,
        target_registry_id=target_registry_id,
        target_env=target_env,
        target_backend=target_backend,
        producer_script_path=prod_path,
        uv_changed_packages=uv_changed_packages,
        visited=visited,
    )
    if base_stale and "base_record_stale" not in all_reasons:
        all_reasons.append("base_record_stale")

    is_stale = stale_count > 0 or base_stale
    if is_stale:
        if base_stale and stale_count > 0:
            freshness_token = f"stale ({stale_count}, base)"
        elif base_stale:
            freshness_token = "stale (base)"
        else:
            freshness_token = f"stale ({stale_count})"
    else:
        freshness_token = "current"

    return {
        "record_id": record_id,
        "result_path": str(res_p) if res_p is not None else None,
        "decl_path": str(d_p) if d_p is not None else None,
        "against_rev": against_rev,
        "reference_heads": dict(ref_heads_map),
        "freshness": "stale" if is_stale else "current",
        "stale_count": stale_count,
        "base_stale": base_stale,
        **({"base_record_id": base_record_id} if base_record_id is not None else {}),
        "freshness_token": freshness_token,
        "incomparable": any_incomparable,
        "stale_cells": stale_cells_detail,
        "reasons": sorted(all_reasons),
        "cells": updated_cells,
        "remediation": {
            "runs": sorted(re_runs),
            "fixtures": sorted(re_fixtures),
            "regrades": [record_id] if is_stale else [],
        },
    }


# ---------------------------------------------------------------------------
# Grader G22 Evaluator, Overlay Hooks & Report Section (§3.11.2, §9.1)
# ---------------------------------------------------------------------------


def populate_record_pin_sets(
    *,
    evaluated_cells: Sequence[dict[str, Any]],
    declaration: Mapping[str, Any],
    manifests_by_cell: Mapping[str, Sequence[Mapping[str, Any]]],
    runs_by_id: Mapping[str, Run],
    store: ParityStore,
    standard_version: str,
    grader_version: str,
    comparison_backend: Mapping[str, Any],
    registry_snapshot: Any = None,
    chained_base: Mapping[str, Any] | None = None,
    cache: dict[Any, Any] | None = None,
    evaluated_cell_ids: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Populate ``pin_set`` on every freshly evaluated cell and return record-level ``pin_sets`` (#7096 P4)."""
    from bathos.parity.schema import compute_cell_id

    plan_by_id: dict[str, Mapping[str, Any]] = {}
    for pc in declaration.get("cell_plan") or ():
        if isinstance(pc, Mapping):
            cid = compute_cell_id(
                str(pc["component_id"]),
                str(pc["use_id"]),
                pc["knob_setting"],
                pc["axis_value"],
                str(pc["data_tier"]),
                str(pc["pairing"]),
            )
            plan_by_id[cid] = pc

    ng_pins_by_comp, ng_unavail_cids = collect_component_node_graph_pins(
        declaration=declaration,
        evaluated_cells=evaluated_cells,
        manifests_by_cell=manifests_by_cell,
        store=store,
        cache=cache,
    )

    for cell in evaluated_cells:
        cid = str(cell.get("cell_id", ""))
        if evaluated_cell_ids is not None and cid not in evaluated_cell_ids:
            continue
        plan_cell = plan_by_id.get(cid)
        if plan_cell is None:
            continue
        usable_shas = {
            str(rv.get("manifest_sha256"))
            for rv in (cell.get("run_verdicts") or ())
            if isinstance(rv, Mapping) and rv.get("manifest_sha256")
        }
        usable_rids = {
            str(rv.get("run_id"))
            for rv in (cell.get("run_verdicts") or ())
            if isinstance(rv, Mapping) and rv.get("run_id")
        }
        all_cell_manifests = manifests_by_cell.get(cid, ())
        if usable_shas:
            usable_manifests = [
                m for m in all_cell_manifests if str(m.get("manifest_sha256", "")) in usable_shas
            ]
        elif usable_rids:
            usable_manifests = [
                m for m in all_cell_manifests if str(m.get("run_id", "")) in usable_rids
            ]
        else:
            usable_manifests = []

        pin_set = build_cell_pin_set(
            declaration=declaration,
            plan_cell=plan_cell,
            cell_row=cell,
            usable_manifests=usable_manifests,
            runs_by_id=runs_by_id,
            store=store,
            standard_version=standard_version,
            grader_version=grader_version,
            comparison_backend=comparison_backend,
            registry_snapshot=registry_snapshot,
            chained_base=chained_base,
            cache=cache,
        )
        comp_id = str(plan_cell.get("component_id") or "").strip()
        if comp_id in ng_pins_by_comp:
            pin_set["node_graph_pins"] = list(ng_pins_by_comp[comp_id])
        if cid in ng_unavail_cids:
            pin_set["graph_key_unavailable"] = True
        cell["pin_set"] = pin_set

    record_pin_sets: dict[str, Any] = {}
    if ng_pins_by_comp:
        record_pin_sets["component_node_graph_pins"] = ng_pins_by_comp
    ref_s_pins = _canonical_reference_settings_pins(declaration)
    if ref_s_pins:
        record_pin_sets["reference_settings"] = ref_s_pins
    return record_pin_sets


def evaluate_g22_record(
    *,
    evaluated_cells: list[dict[str, Any]],
    declaration: Mapping[str, Any],
    store: ParityStore,
) -> None:
    """Apply deterministic G22 pin checks during grading over ``R ∪ D`` (never mutates verdicts except fail-closed GRAPH_KEY_UNAVAILABLE)."""
    _ = declaration
    for cell in evaluated_cells:
        pin_set = cell.get("pin_set")
        if (
            isinstance(pin_set, Mapping)
            and pin_set.get("graph_key_unavailable")
            and cell.get("verdict") not in ("waived", "not_covered")
        ):
            flags = cell.setdefault("flags", [])
            if isinstance(flags, list) and "graph_key_unavailable" not in flags:
                flags.append("graph_key_unavailable")
            cell["verdict"] = "fail"
            overlays = cell.setdefault("overlays", [])
            ov_ng = format_stale_overlay("node_graph", "graph_key", "unavailable")
            if ov_ng not in overlays:
                overlays.append(ov_ng)
        if cell.get("verdict") not in R_AND_D_VERDICTS:
            continue
        if not isinstance(pin_set, Mapping):
            continue
        overlays = cell.setdefault("overlays", [])
        incomp = pin_set.get("incomparable_reasons") or ()
        if incomp:
            for reason in incomp:
                ov = format_stale_overlay("code_key", "pooled", str(reason))
                if ov not in overlays:
                    overlays.append(ov)
        if pin_set.get("is_complete") is False:
            ov = format_stale_overlay("pin_set", "complete", "incomplete")
            if ov not in overlays:
                overlays.append(ov)
        ref_pin = pin_set.get("reference")
        if isinstance(ref_pin, Mapping) and ref_pin.get("kind") == "chained_record":
            base_id = str(ref_pin.get("base_record_id") or "").strip()
            rec_base_sha = _norm_sha(ref_pin.get("base_result_sha256"))
            if base_id and rec_base_sha is not None:
                with contextlib.suppress(ValueError):
                    seg = validate_safe_store_segment(base_id, "base_record_id")
                    res_file = store.root / "results" / f"{seg}.json"
                    if res_file.is_file():
                        cur_base_sha = hashlib.sha256(res_file.read_bytes()).hexdigest()
                        if cur_base_sha != rec_base_sha:
                            ov = format_stale_overlay("reference", rec_base_sha, cur_base_sha)
                            if ov not in overlays:
                                overlays.append(ov)


def make_staleness_overlay_hook(
    *,
    against_rev: str | None = None,
    reference_heads: Sequence[str] | Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    target_code_keys: Mapping[str, Any] | None = None,
    target_files: Mapping[str, str] | None = None,
    target_registry_id: str | None = None,
    target_env: Mapping[str, Any] | None = None,
    target_backend: Mapping[str, Any] | None = None,
    producer_script_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    runs_by_id: Mapping[str, Run] | None = None,
    context: GradeContext | None = None,
) -> CellOverlayHook:
    """Return a ``grader.CellOverlayHook`` applying WP45 staleness overlays over ``R ∪ D``."""
    ref_heads_map = _parse_reference_heads(reference_heads)
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else None
    prod_path = Path(producer_script_path).resolve() if producer_script_path is not None else None
    explicit_cat_dir = Path(catalog_dir).resolve() if catalog_dir is not None else None

    def staleness_overlay_hook(cell: dict[str, Any], declaration: Mapping[str, Any]) -> list[str]:
        if cell.get("verdict") not in R_AND_D_VERDICTS:
            return []
        from bathos.parity.grader import _load_runs_by_id
        from bathos.parity.store import ParityStoreUnavailableError

        store_obj: ParityStore | None = None
        if parity_store is not None:
            with contextlib.suppress(ParityStoreUnavailableError):
                store_obj, _ = require_parity_store(explicit=parity_store)
        elif context is not None:
            store_obj = ParityStore(context.store_root)
        else:
            with contextlib.suppress(ParityStoreUnavailableError):
                store_obj, _ = require_parity_store()

        resolved_runs: dict[str, Run] = {}
        if runs_by_id is not None:
            resolved_runs.update(runs_by_id)
        elif context is not None and context.runs_by_id:
            resolved_runs.update(context.runs_by_id)

        usable, hidden, aux = collect_cell_run_ids(
            cell,
            context=context,
            verdict=str(cell.get("verdict", "")),
        )
        raw_ev_ids = [str(r) for r in (cell.get("evidence_run_ids") or ()) if r]
        needed_rids = [
            rid
            for rid in dict.fromkeys([*usable, *hidden, *aux, *raw_ev_ids])
            if rid not in resolved_runs
        ]
        if needed_rids:
            cat_dir = (
                explicit_cat_dir
                or (
                    context.catalog_dir
                    if context is not None and context.catalog_dir is not None
                    else None
                )
                or default_catalog_dir()
            )
            portable_ctx = (
                getattr(context, "portable_context", None) if context is not None else None
            )
            if (cat_dir is not None and cat_dir.exists()) or portable_ctx is not None:
                resolved_runs.update(
                    _load_runs_by_id(cat_dir, needed_rids, portable_context=portable_ctx)
                )

        _ = declaration
        ovs, _reasons, _incomp = _check_cell_pins(
            cell=cell,
            store=store_obj,
            runs_by_id=resolved_runs,
            repo_root=resolved_repo,
            against_rev=against_rev,
            reference_heads=ref_heads_map,
            target_code_keys=target_code_keys,
            target_files=target_files,
            target_registry_id=target_registry_id,
            target_env=target_env,
            target_backend=target_backend,
            target_inputs=None,
            target_weights=None,
            producer_script_path=prod_path,
            uv_changed_packages=None,
        )
        return [o for o in ovs if str(o).startswith(STALE_OVERLAY_PREFIX)]

    return staleness_overlay_hook


def make_staleness_context_hook(
    *,
    against_rev: str | None = None,
    reference_heads: Sequence[str] | Mapping[str, str] | None = None,
    repo_root: Path | str | None = None,
    target_code_keys: Mapping[str, Any] | None = None,
    target_files: Mapping[str, str] | None = None,
    target_registry_id: str | None = None,
    target_env: Mapping[str, Any] | None = None,
    target_backend: Mapping[str, Any] | None = None,
    producer_script_path: Path | str | None = None,
) -> ContextCellHook:
    """Return a ``grader.ContextCellHook`` applying WP45 staleness overlays with ``GradeContext``."""
    ref_heads_map = _parse_reference_heads(reference_heads)
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else None
    prod_path = Path(producer_script_path).resolve() if producer_script_path is not None else None

    def staleness_context_hook(
        cell: dict[str, Any],
        declaration: Mapping[str, Any],
        context: GradeContext,
    ) -> list[str]:
        if cell.get("verdict") not in R_AND_D_VERDICTS:
            return []
        _ = declaration
        store = ParityStore(context.store_root)
        ovs, _reasons, _incomp = _check_cell_pins(
            cell=cell,
            store=store,
            runs_by_id=context.runs_by_id,
            repo_root=resolved_repo,
            against_rev=against_rev,
            reference_heads=ref_heads_map,
            target_code_keys=target_code_keys,
            target_files=target_files,
            target_registry_id=target_registry_id,
            target_env=target_env,
            target_backend=target_backend,
            target_inputs=None,
            target_weights=None,
            producer_script_path=prod_path,
            uv_changed_packages=None,
        )
        return [o for o in ovs if str(o).startswith(STALE_OVERLAY_PREFIX)]

    return staleness_context_hook


def install_staleness_overlay(
    *,
    as_context_hook: bool = True,
    **kwargs: Any,
) -> CellOverlayHook | ContextCellHook:
    """Register a WP45 staleness overlay hook with ``grader`` and return the hook."""
    from bathos.parity.grader import register_context_hook, register_overlay_hook

    if as_context_hook:
        ctx_hook = make_staleness_context_hook(**kwargs)
        register_context_hook(ctx_hook)
        return ctx_hook
    ov_hook = make_staleness_overlay_hook(**kwargs)
    register_overlay_hook(ov_hook)
    return ov_hook


def uninstall_staleness_overlay(hook: CellOverlayHook | ContextCellHook) -> bool:
    """Remove *hook* from ``grader._REGISTERED_OVERLAY_HOOKS`` / ``_REGISTERED_CONTEXT_HOOKS``."""
    import bathos.parity.grader as grader_mod

    removed = False
    kept_ov = [h for h in grader_mod._REGISTERED_OVERLAY_HOOKS if h is not hook]
    if len(kept_ov) != len(grader_mod._REGISTERED_OVERLAY_HOOKS):
        grader_mod._REGISTERED_OVERLAY_HOOKS[:] = kept_ov
        removed = True
    kept_ctx = [h for h in grader_mod._REGISTERED_CONTEXT_HOOKS if h is not hook]
    if len(kept_ctx) != len(grader_mod._REGISTERED_CONTEXT_HOOKS):
        grader_mod._REGISTERED_CONTEXT_HOOKS[:] = kept_ctx
        removed = True
    return removed


def build_staleness_report_section(
    *,
    result: Mapping[str, Any],
    declaration: Mapping[str, Any] | None = None,
    store: ParityStore | None = None,
) -> dict[str, Any]:
    """Build the T2 report ``staleness`` section deterministically from graded result + store."""
    _ = declaration
    _ = store
    cells = [c for c in (result.get("cells") or ()) if isinstance(c, Mapping)]
    clauses = [c for c in (result.get("clauses") or ()) if isinstance(c, Mapping)]

    stale_cells: list[dict[str, Any]] = []
    reasons: set[str] = set()
    incomparable = False
    for c in sorted(cells, key=lambda item: str(item.get("cell_id", ""))):
        if c.get("verdict") not in R_AND_D_VERDICTS:
            continue
        stale_ovs = [
            str(ov) for ov in (c.get("overlays") or ()) if str(ov).startswith(STALE_OVERLAY_PREFIX)
        ]
        pin_set = c.get("pin_set") if isinstance(c.get("pin_set"), Mapping) else {}
        if pin_set.get("incomparable_reasons") or any("incomparable" in ov for ov in stale_ovs):
            incomparable = True
        if stale_ovs:
            stale_cells.append(
                {
                    "cell_id": str(c.get("cell_id", "")),
                    "verdict": str(c.get("verdict", "")),
                    "overlays": stale_ovs,
                }
            )
            reasons.update(stale_ovs)

    base_stale = any(
        bool((cl.get("axes") or {}).get("freshness", {}).get("base_stale")) for cl in clauses
    )
    if base_stale:
        reasons.add("base_record_stale")

    stale_count = len(stale_cells)
    is_stale = (
        stale_count > 0
        or base_stale
        or any(
            (cl.get("axes") or {}).get("freshness", {}).get("value") == "stale" for cl in clauses
        )
    )
    if is_stale:
        if base_stale and stale_count > 0:
            token = f"stale ({stale_count}, base)"
        elif base_stale:
            token = "stale (base)"
        else:
            token = f"stale ({stale_count})"
    else:
        token = "current"

    return {
        "freshness": "stale" if is_stale else "current",
        "stale_count": stale_count,
        "base_stale": base_stale,
        "freshness_token": token,
        "incomparable": incomparable,
        "stale_cells": stale_cells,
        "reasons": sorted(reasons),
    }


# ---------------------------------------------------------------------------
# Unified Pin Queries: Blast Radius (WP21b) & Registry Drift (WP10a)
# ---------------------------------------------------------------------------


def format_blast_radius_flag(record: BlastRadiusRecord) -> str:
    """Format ``blast_radius:<anchor>`` flag from a ``BlastRadiusRecord``."""
    kind = (record.anchor_kind or "").strip()
    val = (record.anchor_value or "").strip()
    if kind and val:
        anchor = val if val.startswith(f"{kind}:") else f"{kind}:{val}"
    elif val:
        anchor = val
    elif kind:
        anchor = kind
    else:
        anchor = "unknown"
    return f"blast_radius:{anchor}"


def _anchor_key(record: BlastRadiusRecord) -> tuple[str, str]:
    kind = (record.anchor_kind or "").strip()
    val = (record.anchor_value or "").strip()
    if kind and val.startswith(f"{kind}:"):
        val = val[len(kind) + 1 :].strip()
    return (kind, val)


def fold_active_blast_anchors(records: Sequence[BlastRadiusRecord]) -> list[BlastRadiusRecord]:
    """Fold full blast-radius ledger history for one entity keyed by ``(anchor_kind, anchor_value)``."""
    ordered = sorted(records, key=lambda r: (r.amended_at or "", r.id or ""))
    active_by_anchor: dict[tuple[str, str], BlastRadiusRecord] = {}
    for rec in ordered:
        kind, val = _anchor_key(rec)
        if kind == "dependency_range":
            continue
        state = (rec.to_state or "").strip()
        if state == "unknown" and (kind, val) in active_by_anchor:
            continue
        if state in _ACTIVE_BLAST_STATES:
            active_by_anchor[(kind, val)] = rec
        elif state == "cleared":
            if not kind and not val:
                active_by_anchor.clear()
            else:
                active_by_anchor.pop((kind, val), None)
    return list(active_by_anchor.values())


def _query_warm_blast_records(
    con: duckdb.DuckDBPyConnection,
    entity_ids: Sequence[str],
) -> list[BlastRadiusRecord]:
    if not entity_ids:
        return []
    out: list[BlastRadiusRecord] = []
    chunk_size = 500
    for start in range(0, len(entity_ids), chunk_size):
        chunk = list(entity_ids[start : start + chunk_size])
        placeholders = ", ".join("?" for _ in chunk)

        def _run_query(cols: tuple[str, ...]) -> list[tuple[Any, ...]]:
            cols_sql = ", ".join(cols)
            return con.execute(
                f"SELECT {cols_sql} FROM blast_radius_ledger "  # noqa: S608
                f"WHERE entity_type = 'run' AND entity_id IN ({placeholders}) "
                "ORDER BY amended_at ASC, id ASC",
                chunk,
            ).fetchall()

        try:
            used_cols = _LEDGER_RECORD_COLUMNS
            rows = _run_query(used_cols)
        except duckdb.BinderException:
            used_cols = _LEDGER_RECORD_COLUMNS_LEGACY
            rows = _run_query(used_cols)
        except duckdb.Error as exc:
            if _is_missing_ledger_table(exc):
                return []
            raise

        for row in rows:
            out.append(_record_from_values(dict(zip(used_cols, row, strict=True))))
    return out


def read_run_blast_radius_records(
    cat: Path,
    run_ids: Sequence[str],
) -> dict[str, list[BlastRadiusRecord]]:
    """Read full unfolded blast-radius ledger history for *run_ids*."""
    target_ids = sorted({str(r) for r in run_ids if r})
    if not target_ids or not cat.exists():
        return {}
    target_set = set(target_ids)

    if is_log_mode(cat):
        con = connect_read(cat, read_only=True, wire_validity=False, missing="empty")
        try:
            recs = _query_warm_blast_records(con, target_ids)
        finally:
            con.close()
        grouped: dict[str, list[BlastRadiusRecord]] = {}
        for rec in recs:
            grouped.setdefault(rec.entity_id, []).append(rec)
        for rid_list in grouped.values():
            rid_list.sort(key=lambda r: (r.amended_at or "", r.id or ""))
        return grouped

    by_pk: dict[str, BlastRadiusRecord] = {}
    db_path = cat / "bathos.db"
    if db_path.exists():
        try:
            con = connect_read(cat, read_only=True, wire_validity=False)
        except duckdb.ConnectionException as exc:
            if "different configuration" not in str(exc).lower():
                raise
            con = connect_read(cat, read_only=False, wire_validity=False)
        try:
            for rec in _query_warm_blast_records(con, target_ids):
                by_pk[rec.id] = rec
        finally:
            con.close()

    if (cat / "blast_radius").is_dir():
        for rec in read_ledger_fragments(cat):
            if rec.entity_type == "run" and rec.entity_id in target_set:
                by_pk.setdefault(rec.id, rec)

    grouped = {}
    for rec in by_pk.values():
        grouped.setdefault(rec.entity_id, []).append(rec)
    for rid_list in grouped.values():
        rid_list.sort(key=lambda r: (r.amended_at or "", r.id or ""))
    return grouped


def _extend_run_ids(dest: list[str], seen: set[str], raw: Any) -> None:
    if isinstance(raw, str):
        rid = raw.strip()
        if rid and rid not in seen:
            seen.add(rid)
            dest.append(rid)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        for item in raw:
            if isinstance(item, str):
                rid = item.strip()
                if rid and rid not in seen:
                    seen.add(rid)
                    dest.append(rid)


def collect_cell_run_ids(
    cell: Mapping[str, Any],
    *,
    context: GradeContext | None = None,
    verdict: str = "",
) -> tuple[list[str], list[str], list[str]]:
    """Collect ``(usable_run_ids, hidden_run_ids, auxiliary_run_ids)`` for a cell's pin query."""
    superseded = {str(r) for r in (cell.get("superseded_run_ids") or ()) if r}
    usable: list[str] = []
    seen_usable: set[str] = set()
    for rv in cell.get("run_verdicts") or ():
        if isinstance(rv, Mapping) and rv.get("run_id"):
            rid = str(rv["run_id"])
            if rid not in superseded and rid not in seen_usable:
                seen_usable.add(rid)
                usable.append(rid)

    hidden: list[str] = []
    seen_hidden: set[str] = set()
    for raw_rid in cell.get("evidence_run_ids") or ():
        if not raw_rid:
            continue
        rid = str(raw_rid)
        if rid in superseded or rid in seen_usable or rid in seen_hidden:
            continue
        seen_hidden.add(rid)
        hidden.append(rid)

    aux: list[str] = []
    seen_aux = set(superseded) | set(usable) | set(hidden)
    for key in _AUX_CELL_SCALAR_KEYS:
        _extend_run_ids(aux, seen_aux, cell.get(key))
    for key in _AUX_CELL_LIST_KEYS:
        _extend_run_ids(aux, seen_aux, cell.get(key))

    if context is not None and verdict in _ACTIVE_CELL_VERDICTS:
        cid = str(cell.get("cell_id", "") or "").strip()
        uid = str(cell.get("effective_use_id") or cell.get("use_id") or "").strip()
        nc_by_use = getattr(context, "nc_run_ids_by_use", None)
        has_explicit_nc = False
        if isinstance(nc_by_use, Mapping):
            has_explicit_nc = True
            if uid and uid in nc_by_use:
                _extend_run_ids(aux, seen_aux, nc_by_use[uid])
        for attr in ("nc_runs_by_cell", "auxiliary_runs_by_cell"):
            by_cell = getattr(context, attr, None)
            if isinstance(by_cell, Mapping):
                if attr.startswith("nc_"):
                    has_explicit_nc = True
                if cid and cid in by_cell:
                    _extend_run_ids(aux, seen_aux, by_cell[cid])
        for attr in ("nc_run_ids", "auxiliary_run_ids", "aux_run_ids"):
            val = getattr(context, attr, None)
            if val is not None:
                if attr == "nc_run_ids":
                    has_explicit_nc = True
                _extend_run_ids(aux, seen_aux, val)
        if not has_explicit_nc and uid and "/" not in uid and "\\" not in uid and ".." not in uid:
            store_root = getattr(context, "store_root", None)
            record_id = getattr(context, "record_id", None)
            if store_root is not None and isinstance(record_id, str) and record_id:
                nc_dir = Path(store_root) / "negative_controls" / record_id
                nc_candidates = [nc_dir / f"{uid}.json"]
                if nc_dir.is_dir():
                    nc_candidates.extend(sorted(nc_dir.glob(f"{uid}__*.json")))
                for nc_json in nc_candidates:
                    if nc_json.is_file():
                        with contextlib.suppress(OSError, ValueError):
                            payload = json.loads(nc_json.read_text(encoding="utf-8"))
                            if isinstance(payload, Mapping):
                                _extend_run_ids(aux, seen_aux, payload.get("run_id"))

    return usable, hidden, aux


def query_cell_blast_radius_flags(
    cell: Mapping[str, Any],
    *,
    catalog_dir: Path | None,
    validity_map: Mapping[str, Any],
    context: GradeContext | None = None,
) -> tuple[list[str], bool]:
    """Query active blast-radius flags for *cell* via unified pin/run ledger lookup."""
    verdict = str(cell.get("verdict", ""))
    if verdict in _SKIPPED_BLAST_VERDICTS:
        return [], False
    cat_exists = catalog_dir is not None and catalog_dir.exists()
    if not cat_exists and not validity_map:
        return [], False

    usable_rids, hidden_rids, aux_rids = collect_cell_run_ids(
        cell, context=context, verdict=verdict
    )
    all_rids = [*usable_rids, *hidden_rids, *aux_rids]
    rec_id = str(getattr(context, "record_id", "") or "").strip() if context is not None else ""
    if not all_rids and not (cat_exists and catalog_dir is not None and rec_id):
        return [], False

    records_by_run = (
        read_run_blast_radius_records(catalog_dir, all_rids)
        if all_rids and cat_exists and catalog_dir is not None
        else {}
    )
    matched_flags: list[str] = []
    saw_affected_hidden = False

    def _check_run(rid: str, *, allow_unverifiable: bool) -> None:
        nonlocal saw_affected_hidden
        recs = records_by_run.get(rid)
        if recs:
            for rec in fold_active_blast_anchors(recs):
                if rec.to_state in ("unverifiable", "unknown") and not allow_unverifiable:
                    continue
                if rec.to_state == "affected":
                    saw_affected_hidden = True
                flag = format_blast_radius_flag(rec)
                if flag not in matched_flags:
                    matched_flags.append(flag)
            return
        val = validity_map.get(rid)
        if val is None:
            return
        v_state = str(getattr(val, "state", "") or "")
        v_defect = getattr(val, "defect_id", None)
        if v_state == "affected" or (
            v_state == "unverifiable" and allow_unverifiable and v_defect is None
        ):
            if v_state == "affected":
                saw_affected_hidden = True
            flag = f"blast_radius:{v_state}"
            if flag not in matched_flags:
                matched_flags.append(flag)

    for rid in sorted(usable_rids):
        _check_run(rid, allow_unverifiable=True)
    for rid in sorted(aux_rids):
        _check_run(rid, allow_unverifiable=True)
    has_direct_verdict_without_rv = not usable_rids and verdict in _ACTIVE_CELL_VERDICTS
    for rid in sorted(hidden_rids):
        _check_run(rid, allow_unverifiable=has_direct_verdict_without_rv)

    # Also resolve standalone parity_setting / parity_record ledger anchors (#7096 P5)
    rec_id = str(getattr(context, "record_id", "") or "").strip() if context is not None else ""
    if cat_exists and catalog_dir is not None and rec_id:
        prec_records = read_parity_record_blast_radius_records(catalog_dir, [rec_id]).get(
            rec_id, []
        )
        if prec_records:
            cell_dids = {str(d) for d in (cell.get("discrepancy_ids") or ()) if str(d).strip()}
            for rec in fold_active_blast_anchors(prec_records):
                if rec.to_state == "unverifiable" and not usable_rids:
                    continue
                if rec.anchor_kind == "parity_setting":
                    _, val = _anchor_key(rec)
                    if "@" in val:
                        target_did = val.rsplit("@", 1)[1].strip()
                        if target_did and target_did not in cell_dids:
                            continue
                if rec.to_state == "affected":
                    saw_affected_hidden = True
                flag = format_blast_radius_flag(rec)
                if flag not in matched_flags:
                    matched_flags.append(flag)

    return matched_flags, saw_affected_hidden


def read_parity_record_blast_radius_records(
    cat: Path,
    record_ids: Sequence[str],
) -> dict[str, list[BlastRadiusRecord]]:
    """Read full unfolded blast-radius ledger history for standalone parity records (#7096 P5)."""
    target_ids = sorted({str(r) for r in record_ids if r})
    if not target_ids or not cat.exists():
        return {}
    target_set = set(target_ids)
    by_pk: dict[str, BlastRadiusRecord] = {}

    def _query_db(con: duckdb.DuckDBPyConnection) -> list[BlastRadiusRecord]:
        placeholders = ", ".join("?" for _ in target_ids)
        for cols in (_LEDGER_RECORD_COLUMNS, _LEDGER_RECORD_COLUMNS_LEGACY):
            cols_sql = ", ".join(cols)
            try:
                rows = con.execute(
                    f"SELECT {cols_sql} FROM blast_radius_ledger "  # noqa: S608
                    f"WHERE entity_type IN ('parity_record', 'parity_setting') AND entity_id IN ({placeholders}) "
                    "ORDER BY amended_at ASC, id ASC",
                    target_ids,
                ).fetchall()
                return [_record_from_values(dict(zip(cols, row, strict=True))) for row in rows]
            except duckdb.BinderException:
                continue
            except duckdb.Error as exc:
                if _is_missing_ledger_table(exc):
                    return []
                raise
        return []

    if is_log_mode(cat):
        con = connect_read(cat, read_only=True, wire_validity=False, missing="empty")
        try:
            for rec in _query_db(con):
                by_pk[rec.id] = rec
        finally:
            con.close()
    else:
        db_path = cat / "bathos.db"
        if db_path.exists():
            try:
                con = connect_read(cat, read_only=True, wire_validity=False)
            except duckdb.ConnectionException as exc:
                if "different configuration" not in str(exc).lower():
                    raise
                con = connect_read(cat, read_only=False, wire_validity=False)
            try:
                for rec in _query_db(con):
                    by_pk[rec.id] = rec
            finally:
                con.close()
        if (cat / "blast_radius").is_dir():
            for rec in read_ledger_fragments(cat):
                if (
                    rec.entity_type in ("parity_record", "parity_setting")
                    and rec.entity_id in target_set
                ):
                    by_pk.setdefault(rec.id, rec)

    grouped: dict[str, list[BlastRadiusRecord]] = {}
    for rec in by_pk.values():
        grouped.setdefault(rec.entity_id, []).append(rec)
    for rid_list in grouped.values():
        rid_list.sort(key=lambda r: (r.amended_at or "", r.id or ""))
    return grouped


def _knob_signature(knob: KnobEntry) -> tuple[Any, ...]:
    return (
        knob.type,
        knob.default_repr,
        knob.resolved,
        knob.unresolved_reason,
        knob.source,
        knob.line,
    )


def diff_registry_surfaces(
    committed: ReferenceSurface,
    fresh: ReferenceSurface,
    *,
    repo: str | None = None,
    ignore_manual: bool = True,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return ``(added_refs, removed_refs, changed_refs)`` between *committed* and *fresh* surfaces."""
    expected_map = {
        k.ref: k
        for k in committed.knobs
        if (repo is None or k.repo == repo) and (not ignore_manual or not k.is_manual)
    }
    fresh_map = {
        k.ref: k
        for k in fresh.knobs
        if (repo is None or k.repo == repo) and (not ignore_manual or not k.is_manual)
    }
    expected_refs = set(expected_map)
    fresh_refs = set(fresh_map)
    added = tuple(sorted(fresh_refs - expected_refs))
    removed = tuple(sorted(expected_refs - fresh_refs))
    changed = tuple(
        sorted(
            ref
            for ref in (expected_refs & fresh_refs)
            if _knob_signature(expected_map[ref]) != _knob_signature(fresh_map[ref])
        )
    )
    return added, removed, changed


def infer_registry_repo_and_pin(
    surface: ReferenceSurface,
    config: Mapping[str, Any] | None,
    family: str,
) -> tuple[str, str]:
    """Resolve target repository name and pinned commit from a registry surface or config."""
    if config and config.get("repo"):
        repo = str(config["repo"])
    elif family and family in surface.commits:
        repo = family
    elif len(surface.commits) == 1:
        repo = next(iter(surface.commits))
    elif surface.knobs:
        repo = surface.knobs[0].repo
    else:
        raise ValueError("Cannot infer target repo/commit from registry snapshot or config")

    pin = surface.commits.get(repo, "")
    if not pin:
        raise ValueError(f"Registry snapshot has no pinned commit for repo {repo!r}")
    return repo, pin
