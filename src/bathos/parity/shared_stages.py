"""Shared stages (``[[shared_stage]]``) evaluation and report rendering helpers (WP30b).

Implements Spec 261123 §3.14.5, §9.3.4, §12.2 WP30b, and A112:
- Confirms whether both sides' environment blobs list each declared shared stage's
  library at the declared version (``both`` | ``one side`` | ``neither`` | ``not computed``).
- Handles foreign-runtime sides gracefully by returning ``"not computed"`` (A112).
- Sets only the informational ``shared_stage_unconfirmed`` flag when not confirmed on both
  sides; never alters any cell verdict or axis result.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.grader_env import _process_mode
from bathos.parity.schema import resolve_authoritative_reference
from bathos.parity.store import ParityStore, validate_safe_store_segment

SHARED_STAGE_UNCONFIRMED_FLAG = "shared_stage_unconfirmed"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PKG_NORM_RE = re.compile(r"[-_.]+")
_LOG = logging.getLogger(__name__)


def normalize_package_name(name: str) -> str:
    """Return PEP 503 canonical distribution name matching ``envcap_probe._normalise``."""
    return _PKG_NORM_RE.sub("-", str(name).strip()).lower()


def extract_installed_packages(env_blob: Mapping[str, Any] | None) -> tuple[str, dict[str, str]]:
    """Extract ``(status, {normalized_pkg: version})`` from an ``env_blob/1`` mapping.

    Returns ``("foreign_runtime", {})`` when the blob describes a non-Python foreign runtime
    (A112), ``("captured", pkgs)`` when installed packages were captured, or
    ``("unavailable", {})`` when no package scan is available.
    """
    if not isinstance(env_blob, Mapping):
        return "unavailable", {}

    fr = env_blob.get("foreign_runtime")
    py = env_blob.get("python")
    if (isinstance(fr, Mapping) and fr.get("status") == "captured") or (
        isinstance(py, Mapping) and str(py.get("status", "")).startswith("failed:no_python")
    ):
        return "foreign_runtime", {}

    for group_key in ("packages", "distributions"):
        raw_grp = env_blob.get(group_key)
        if not isinstance(raw_grp, Mapping):
            continue
        if "status" in raw_grp:
            if raw_grp.get("status") != "captured":
                return "unavailable", {}
            inner = raw_grp.get(group_key) if isinstance(raw_grp.get(group_key), Mapping) else raw_grp.get("packages")
            if isinstance(inner, Mapping):
                return "captured", {
                    normalize_package_name(str(k)): str(v)
                    for k, v in inner.items()
                    if str(k).strip() and v is not None
                }
            return "unavailable", {}
        if all(isinstance(v, str) for v in raw_grp.values()):
            return "captured", {
                normalize_package_name(str(k)): str(v)
                for k, v in raw_grp.items()
                if str(k).strip()
            }

    return "unavailable", {}


def format_shared_stage_statement(stage: Mapping[str, Any]) -> str:
    """Format the §3.14.5 non-tested disclosure line for one ``[[shared_stage]]`` block."""
    name = str(stage.get("name", "")).strip()
    library = str(stage.get("library", "")).strip()
    version = str(stage.get("version", "")).strip()
    produces = str(stage.get("produces", "")).strip()
    return (
        f"This record does not test {name}: both sides run {library} {version}, "
        f"so its output ({produces}) is the same code on both sides."
    )


def _load_json_blob(
    store: ParityStore,
    sha: str | None,
    cache: dict[str, Mapping[str, Any] | None],
) -> Mapping[str, Any] | None:
    if not isinstance(sha, str):
        return None
    norm = sha.strip().lower()
    if not _HEX64_RE.fullmatch(norm):
        return None
    if norm in cache:
        return cache[norm]
    try:
        raw = store.get_bytes(norm)
        obj = json.loads(raw.decode("utf-8"))
        parsed: Mapping[str, Any] | None = obj if isinstance(obj, Mapping) else None
    except (OSError, ValueError, UnicodeDecodeError):
        parsed = None
    cache[norm] = parsed
    return parsed


def _collect_side_env_blobs(
    *,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
    store: ParityStore,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    cache: dict[str, Mapping[str, Any] | None] = {}
    ours_blobs: list[Mapping[str, Any]] = []
    seen_ours: set[str] = set()

    raw_runs = [r for r in (result.get("evidence_runs") or ()) if isinstance(r, Mapping)]
    active_runs = [
        r for r in raw_runs if r.get("validity_state") != "superseded" and not r.get("is_hidden")
    ]
    selected_runs = active_runs or raw_runs
    for er in selected_runs:
        inline = er.get("env_blob_inline")
        if isinstance(inline, Mapping):
            ours_blobs.append(inline)
            continue
        sha = er.get("env_blob_sha256")
        if isinstance(sha, str) and sha.strip():
            norm = sha.strip().lower()
            if norm not in seen_ours:
                seen_ours.add(norm)
                blob = _load_json_blob(store, norm, cache)
                if blob is not None:
                    ours_blobs.append(blob)

    manifests: list[Mapping[str, Any]] = []
    record_id = str(result.get("record_id", "")).strip()
    if record_id:
        try:
            safe_rid = validate_safe_store_segment(record_id, "record_id")
            all_manifests = load_cell_evidence_for_record(store, safe_rid)
        except (OSError, ValueError):
            all_manifests = []
        graded_run_ids = {str(r["run_id"]) for r in selected_runs if r.get("run_id")}
        graded_ev_shas = {
            str(c["cell_evidence_sha256"])
            for c in (result.get("cells") or ())
            if isinstance(c, Mapping) and c.get("cell_evidence_sha256")
        }
        manifests = [
            m
            for m in all_manifests
            if (not graded_run_ids or str(m.get("run_id", "")) in graded_run_ids)
            and (
                not graded_ev_shas
                or str(m.get("manifest_sha256", "")) in graded_ev_shas
                or str(m.get("run_id", "")) in graded_run_ids
            )
        ]

    ref_blobs: list[Mapping[str, Any]] = []
    seen_ref: set[str] = set()
    for m in manifests:
        rsha = m.get("ref_env_blob_sha256")
        if isinstance(rsha, str) and rsha.strip():
            norm = rsha.strip().lower()
            if norm not in seen_ref:
                seen_ref.add(norm)
                blob = _load_json_blob(store, norm, cache)
                if blob is not None:
                    ref_blobs.append(blob)

    if not ref_blobs and manifests and _process_mode(manifests) == "same_process":
        ref_blobs = list(ours_blobs)

    if not ref_blobs:
        dump_shas: list[str] = []
        for m in manifests:
            dsha = m.get("reference_dump_sha256")
            if isinstance(dsha, str) and dsha.strip():
                dump_shas.append(dsha.strip().lower())
        if not dump_shas and declaration.get("reference"):
            try:
                auth_ref = resolve_authoritative_reference(declaration)
                if auth_ref.get("kind") == "sealed_dump":
                    dsha = str(auth_ref.get("identity", {}).get("dump_sha256", "")).strip().lower()
                    if dsha:
                        dump_shas.append(dsha)
            except Exception as exc:
                _LOG.debug("Could not resolve authoritative reference for shared_stages: %s", exc)
        for dsha in sorted(set(dump_shas)):
            dump_doc = _load_json_blob(store, dsha, cache)
            if isinstance(dump_doc, Mapping):
                prod = dump_doc.get("producer")
                psha = (
                    prod.get("env_blob_sha256") if isinstance(prod, Mapping) else None
                ) or dump_doc.get("env_blob_sha256")
                if isinstance(psha, str) and psha.strip():
                    norm = psha.strip().lower()
                    if norm not in seen_ref:
                        seen_ref.add(norm)
                        blob = _load_json_blob(store, norm, cache)
                        if blob is not None:
                            ref_blobs.append(blob)

    return ours_blobs, ref_blobs


def _check_side_library(
    blobs: Sequence[Mapping[str, Any]],
    norm_lib: str,
    expected_version: str,
) -> tuple[str, str | None]:
    """Return ``(state, listed_version)`` where state is ``matched | missing | foreign_runtime | unavailable``."""
    if not blobs:
        return "unavailable", None

    captured_maps: list[dict[str, str]] = []
    for blob in blobs:
        status, pkgs = extract_installed_packages(blob)
        if status == "foreign_runtime":
            return "foreign_runtime", None
        if status == "captured":
            captured_maps.append(pkgs)

    if not captured_maps:
        return "unavailable", None

    versions = [pkgs.get(norm_lib) for pkgs in captured_maps]
    if all(v == expected_version for v in versions):
        return "matched", expected_version
    first_found = next((v for v in versions if v is not None), None)
    return "missing", first_found


def evaluate_shared_stages(
    *,
    declaration: Mapping[str, Any],
    result: Mapping[str, Any],
    store: ParityStore,
) -> dict[str, Any]:
    """Evaluate all declared ``[[shared_stage]]`` blocks against both sides' env blobs (§3.14.5)."""
    raw_stages = declaration.get("shared_stage")
    if not isinstance(raw_stages, Sequence) or isinstance(raw_stages, (str, bytes)) or len(raw_stages) == 0:
        return {
            "declared_count": 0,
            "stages": [],
            "flags": [],
            "statement": "No shared stages declared (this is not a claim that none exists).",
        }

    ours_blobs, ref_blobs = _collect_side_env_blobs(
        declaration=declaration,
        result=result,
        store=store,
    )

    stages_out: list[dict[str, Any]] = []
    any_unconfirmed = False

    for raw_st in raw_stages:
        if not isinstance(raw_st, Mapping):
            continue
        sid = str(raw_st.get("id", "")).strip()
        name = str(raw_st.get("name", "")).strip()
        library = str(raw_st.get("library", "")).strip()
        version = str(raw_st.get("version", "")).strip()
        produces = str(raw_st.get("produces", "")).strip()
        norm_lib = normalize_package_name(library)

        ours_state, ours_ver = _check_side_library(ours_blobs, norm_lib, version)
        ref_state, ref_ver = _check_side_library(ref_blobs, norm_lib, version)

        if "foreign_runtime" in (ours_state, ref_state) or "unavailable" in (ours_state, ref_state):
            env_match = "not computed"
        elif ours_state == "matched" and ref_state == "matched":
            env_match = "both"
        elif ours_state == "matched" or ref_state == "matched":
            env_match = "one side"
        else:
            env_match = "neither"

        confirmed = env_match == "both"
        stage_flags = [] if confirmed else [SHARED_STAGE_UNCONFIRMED_FLAG]
        if not confirmed:
            any_unconfirmed = True

        stages_out.append(
            {
                "id": sid,
                "name": name,
                "library": library,
                "version": version,
                "produces": produces,
                "environment_match": env_match,
                "ours_listed_version": ours_ver,
                "reference_listed_version": ref_ver,
                "confirmed": confirmed,
                "flags": stage_flags,
                "statement": format_shared_stage_statement(raw_st),
            }
        )

    n = len(stages_out)
    return {
        "declared_count": n,
        "stages": stages_out,
        "flags": [SHARED_STAGE_UNCONFIRMED_FLAG] if any_unconfirmed else [],
        "statement": f"{n} shared stage{'s' if n != 1 else ''} declared.",
    }


__all__ = [
    "SHARED_STAGE_UNCONFIRMED_FLAG",
    "evaluate_shared_stages",
    "extract_installed_packages",
    "format_shared_stage_statement",
    "normalize_package_name",
]
