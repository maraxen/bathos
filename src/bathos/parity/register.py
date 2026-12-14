"""Parity record registration as a durable anchored kind (WP04).

Implements Spec 261123 §3.11, §3.17.3, and §12.2 WP04:
- ``register_parity_record`` validates the declaration (refusing invalid records
  and any declared ``results_seen``), runs ``grade --verify`` (refusing any content
  difference per §3.11 while allowing environment-only differences cleanly),
  anchors the declaration + result pair via :class:`bathos.anchor.DurableAnchorStore`
  with ``kind="parity_record"`` (survives ``bth compact --force-rebuild`` and works
  in both legacy and log-mode catalogs), and records the registration in
  ``bathos.parity.ledger``.
- ``read_registered_parity_record`` reads the anchored registration back and
  fails closed with :class:`bathos.errors.ParityAnchorShaMismatchError` if an
  already-registered declaration was edited on disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.anchor import (
    AnchorRecord,
    AnchorStore,
    DurableAnchorStore,
    read_anchor_fragments,
    register_anchor,
)
from bathos.catalog import read_runs
from bathos.config import default_catalog_dir
from bathos.errors import (
    ParityAnchorShaMismatchError,
    ParityRegisterError,
)
from bathos.index import connect_read
from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
from bathos.parity.grader import (
    CellOverlayHook,
    ContextCellHook,
    _default_result_path,
    grade_parity_record,
    serialize_result,
)
from bathos.parity.ledger import (
    KIND_REGISTRATION,
    ParityLedgerEntry,
    append_registration_once,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
)
from bathos.parity.schema import ParityValidationError, validate_declaration
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    require_parity_store,
    resolve_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.query import list_runs

logger = logging.getLogger(__name__)

PARITY_ANCHOR_KIND = "parity_record"


@dataclass(frozen=True)
class RegisterResult:
    """Result of ``bth parity register``."""

    record_id: str
    declaration_sha256: str
    result_sha256: str
    decl_path: Path
    result_path: Path
    grade_run_id: str | None
    anchor: AnchorRecord
    ledger_entry: ParityLedgerEntry | None
    environment_differences: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegisteredParityRecord:
    """Verified read-back of a registered parity record anchor."""

    record_id: str
    declaration_sha256: str
    result_sha256: str
    decl_path: Path
    grade_run_id: str | None
    anchor: AnchorRecord
    declaration: dict[str, Any]


def _resolve_catalog_dir(catalog_dir: Path | str | None) -> Path:
    if catalog_dir is not None:
        return Path(catalog_dir).resolve()
    env_cat = os.environ.get("BTH_CATALOG_DIR", "").strip()
    if env_cat:
        return Path(env_cat).resolve()
    return default_catalog_dir().resolve()


def _verify_result_per_spec(
    *,
    decl_path: Path,
    result_path: Path,
    parity_store: Path | str | None,
    catalog_dir: Path,
    mode_state_dir: Path | str | None,
    evidence_run_ids: Sequence[str] | None,
    cell_runs: Mapping[str, Sequence[str]] | None,
    overlay_hooks: Sequence[CellOverlayHook],
    context_hooks: Sequence[ContextCellHook] = (),
) -> tuple[dict[str, Any], bytes, tuple[str, ...]]:
    """Run ``grade --verify`` and enforce §3.11 content-vs-environment separation."""
    grade_res = grade_parity_record(
        decl_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        mode_state_dir=mode_state_dir,
        evidence_run_ids=evidence_run_ids,
        cell_runs=cell_runs,
        output_path=result_path,
        verify=True,
        track_run=False,
        overlay_hooks=overlay_hooks,
        context_hooks=context_hooks,
    )
    stored_obj = grade_res.stored_result if grade_res.stored_result is not None else grade_res.result
    existing_bytes = serialize_result(stored_obj)
    env_diffs = tuple(
        f"{d['field']} {d['replay']} vs {d['recorded']}" for d in grade_res.environment_differs
    )
    return dict(stored_obj), existing_bytes, env_diffs


def _find_grade_run_id(
    catalog_dir: Path,
    *,
    record_id: str,
    decl_sha: str,
    result_path: Path,
    existing_result: Mapping[str, Any],
) -> str | None:
    """Find the most recent tracked ``bth parity grade`` run id matching this record+sha."""
    candidates: list[tuple[str, str]] = []
    seen_ids: set[str] = set()

    def _consider_run(run: Any) -> None:
        rid = str(getattr(run, "id", "") or "")
        if not rid or rid in seen_ids:
            return
        tags = getattr(run, "tags", None) or []
        if "parity_grade" not in tags:
            return
        if getattr(run, "status", None) != "completed":
            return
        meta_raw = getattr(run, "metadata", None)
        meta: dict[str, Any] = {}
        if isinstance(meta_raw, str) and meta_raw.strip():
            try:
                parsed = json.loads(meta_raw)
                if isinstance(parsed, dict):
                    meta = parsed
            except (ValueError, TypeError):
                meta = {}
        elif isinstance(meta_raw, Mapping):
            meta = dict(meta_raw)
        out_paths = [str(p) for p in (getattr(run, "output_paths", None) or [])]
        matches_meta = meta.get("record_id") == record_id and meta.get("record_sha256") == decl_sha
        matches_tag = f"record:{record_id}" in tags and str(result_path) in out_paths
        if matches_meta or matches_tag:
            seen_ids.add(rid)
            candidates.append((str(getattr(run, "timestamp", "")), rid))

    try:
        for run in list_runs(catalog_dir, limit=10_000, include_superseded=True):
            _consider_run(run)
    except Exception as exc:
        logger.debug("Warm list_runs scan failed for parity record %s: %s", record_id, exc)

    try:
        for run in read_runs(catalog_dir):
            _consider_run(run)
    except Exception as exc:
        logger.debug("Cool read_runs scan failed for parity record %s: %s", record_id, exc)

    if candidates:
        candidates.sort()
        return candidates[-1][1]

    gi_rid = existing_result.get("grade_run_id") or existing_result.get("grade_inputs", {}).get("grade_run_id")
    return str(gi_rid) if isinstance(gi_rid, str) and gi_rid.strip() else None


def _registration_meta_path(store: ParityStore, record_id: str) -> Path:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    reg_root = (store.root / "registrations").resolve()
    target = (reg_root / f"{safe_rid}.json").resolve()
    if reg_root not in target.parents:
        raise ParityRegisterError(f"record_id escapes registrations directory: {record_id!r}")
    return target


def register_parity_record(
    decl_path: Path | str,
    *,
    result_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    campaign_id: str | None = None,
    grade_run_id: str | None = None,
    mode_state_dir: Path | str | None = None,
    evidence_run_ids: Sequence[str] | None = None,
    cell_runs: Mapping[str, Sequence[str]] | None = None,
    overlay_hooks: Sequence[CellOverlayHook] = (),
    context_hooks: Sequence[ContextCellHook] = (),
    anchor_store: AnchorStore | None = None,
) -> RegisterResult:
    """Validate, verify (``grade --verify``), and durably anchor a parity record (WP04)."""
    dpath = Path(decl_path).resolve()
    try:
        raw_bytes, declaration = load_parsed_declaration(dpath)
    except ParityDeclareError as exc:
        raise ParityRegisterError(str(exc)) from exc

    issues = validate_declaration(declaration)
    if issues:
        raise ParityValidationError(issues)

    record_id = validate_safe_store_segment(str(declaration["parity"]["record_id"]), "record_id")
    decl_sha = hashlib.sha256(raw_bytes).hexdigest()
    res_path = Path(result_path).resolve() if result_path is not None else _default_result_path(dpath)

    store, _store_res = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(dpath))
    cat_dir = _resolve_catalog_dir(catalog_dir)

    verified_result, result_bytes, env_diffs = _verify_result_per_spec(
        decl_path=dpath,
        result_path=res_path,
        parity_store=store.root if parity_store is None else parity_store,
        catalog_dir=cat_dir,
        mode_state_dir=mode_state_dir,
        evidence_run_ids=evidence_run_ids,
        cell_runs=cell_runs,
        overlay_hooks=overlay_hooks,
        context_hooks=context_hooks,
    )
    result_sha = hashlib.sha256(result_bytes).hexdigest()

    # Ensure the declaration and verified result blobs are present in the content-addressed store.
    store.put_bytes(raw_bytes)
    store.put_bytes(result_bytes)

    resolved_grade_run_id = (
        grade_run_id.strip()
        if isinstance(grade_run_id, str) and grade_run_id.strip()
        else _find_grade_run_id(
            cat_dir,
            record_id=record_id,
            decl_sha=decl_sha,
            result_path=res_path,
            existing_result=verified_result,
        )
    )

    active_anchor_store = anchor_store if anchor_store is not None else DurableAnchorStore(cat_dir)
    anchor = register_anchor(
        cat_dir,
        str(dpath),
        decl_sha,
        PARITY_ANCHOR_KIND,
        label=record_id,
        content_hash=result_sha,
        campaign_id=campaign_id or None,
        store=active_anchor_store,
    )

    registered_at = datetime.now(UTC).isoformat()
    reg_payload: dict[str, Any] = {
        "record_id": record_id,
        "declaration_sha256": decl_sha,
        "result_sha256": result_sha,
        "decl_path": str(dpath),
        "result_path": str(res_path),
        "grade_run_id": resolved_grade_run_id,
        "campaign_id": campaign_id or None,
        "registered_at": registered_at,
    }
    grade_inputs = verified_result.get("grade_inputs")
    if isinstance(grade_inputs, Mapping):
        for hw_key in (
            "ledger_high_water_mark",
            "ledger_high_water_hash",
            "judgement_high_water_mark",
            "judgement_high_water_hash",
        ):
            if grade_inputs.get(hw_key) is not None:
                reg_payload[hw_key] = grade_inputs[hw_key]
    atomic_write_json(_registration_meta_path(store, record_id), reg_payload)

    ledger_entry = append_registration_once(
        store.root,
        record_id=record_id,
        declaration_sha256=decl_sha,
        result_sha256=result_sha,
        pair_key=pair_key_string(pair_identity_key(declaration)),
        payload=reg_payload,
        store=store,
    )
    refresh_index(store.root, persist=True, store=store)

    # WP15: derive one metric-choice ledger entry per [[use]] on registration.
    from bathos.parity.metric_ledger import derive_metric_entries_on_register

    derive_metric_entries_on_register(
        store,
        declaration=declaration,
        result=verified_result,
        record_id=record_id,
        declaration_sha256=decl_sha,
        registration_entry_id=ledger_entry.entry_id if ledger_entry is not None else None,
        decl_path=dpath,
    )

    return RegisterResult(
        record_id=record_id,
        declaration_sha256=decl_sha,
        result_sha256=result_sha,
        decl_path=dpath,
        result_path=res_path,
        grade_run_id=resolved_grade_run_id,
        anchor=anchor,
        ledger_entry=ledger_entry,
        environment_differences=env_diffs,
    )


def _find_parity_anchors(
    catalog_dir: Path,
    *,
    anchor_store: AnchorStore | None = None,
) -> list[AnchorRecord]:
    """Find ``kind='parity_record'`` anchors across legacy, log-mode, and fragment stores."""
    if anchor_store is not None:
        return anchor_store.find(kind=PARITY_ANCHOR_KIND)

    found: dict[tuple[str, str], AnchorRecord] = {}
    con = connect_read(catalog_dir, missing="empty")
    try:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "sidecar_anchors" in tables:
            rows = con.execute(
                "SELECT path, sha256, kind, label, content_hash, campaign_id, anchored_at "
                "FROM sidecar_anchors WHERE kind = ?",
                [PARITY_ANCHOR_KIND],
            ).fetchall()
            for row in rows:
                rec = AnchorRecord(*row)
                key = (rec.path, rec.sha256)
                existing = found.get(key)
                if existing is None or rec.anchored_at >= existing.anchored_at:
                    found[key] = rec
    finally:
        con.close()

    for rec in read_anchor_fragments(catalog_dir):
        if rec.kind != PARITY_ANCHOR_KIND:
            continue
        key = (rec.path, rec.sha256)
        existing = found.get(key)
        if existing is None or rec.anchored_at >= existing.anchored_at:
            found[key] = rec

    return list(found.values())


def _lookup_grade_run_id_from_store(
    store: ParityStore,
    *,
    record_id: str,
    decl_sha: str,
) -> str | None:
    for entry in reversed(read_entries(store.root)):
        if (
            entry.kind == KIND_REGISTRATION
            and entry.record_id == record_id
            and entry.declaration_sha256 == decl_sha
        ):
            try:
                payload = json.loads(entry.payload)
            except (ValueError, TypeError):
                payload = {}
            gid = payload.get("grade_run_id")
            if isinstance(gid, str) and gid.strip():
                return gid
    reg_file = _registration_meta_path(store, record_id)
    if reg_file.is_file():
        try:
            meta = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            meta = {}
        if meta.get("declaration_sha256") == decl_sha:
            gid = meta.get("grade_run_id")
            if isinstance(gid, str) and gid.strip():
                return gid
    return None


def read_registered_parity_record(
    decl_path: Path | str | None = None,
    *,
    record_id: str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    anchor_store: AnchorStore | None = None,
) -> RegisteredParityRecord:
    """Read back a registered parity record and fail closed on SHA mismatch."""
    if decl_path is None and not (record_id and record_id.strip()):
        raise ParityRegisterError("Provide decl_path or record_id to read a registered parity record")

    cat_dir = _resolve_catalog_dir(catalog_dir)
    anchors = _find_parity_anchors(cat_dir, anchor_store=anchor_store)
    if not anchors:
        raise ParityRegisterError(f"No registered parity_record anchors found in catalog {cat_dir}")

    norm_dpath = Path(decl_path).resolve() if decl_path is not None else None
    matches: list[AnchorRecord] = []
    if norm_dpath is not None:
        matches = [
            a
            for a in anchors
            if a.path == str(norm_dpath) and (record_id is None or a.label == record_id)
        ]
    if not matches and record_id is not None:
        matches = [a for a in anchors if a.label == record_id]
    if not matches and norm_dpath is not None and norm_dpath.is_file():
        try:
            parsed = tomllib.loads(norm_dpath.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            parsed = {}
        parsed_rid = parsed.get("parity", {}).get("record_id") if isinstance(parsed, dict) else None
        if isinstance(parsed_rid, str) and parsed_rid.strip():
            matches = [a for a in anchors if a.label == parsed_rid]

    if not matches:
        target_desc = str(norm_dpath) if norm_dpath is not None else str(record_id)
        raise ParityRegisterError(f"No registered parity_record anchor found for {target_desc!r}")

    anchor = max(matches, key=lambda a: (a.anchored_at, a.sha256))
    target_path = norm_dpath if norm_dpath is not None else Path(anchor.path)
    if not target_path.is_file():
        raise ParityRegisterError(f"Registered declaration file missing on disk: {target_path}")

    actual_bytes = target_path.read_bytes()
    actual_sha = hashlib.sha256(actual_bytes).hexdigest()
    if actual_sha != anchor.sha256:
        raise ParityAnchorShaMismatchError(
            f"Registered parity declaration {target_path} was modified after registration: "
            f"expected sha256 {anchor.sha256}, got {actual_sha}",
            record_id=anchor.label,
            expected_sha256=anchor.sha256,
            actual_sha256=actual_sha,
            decl_path=str(target_path),
        )

    try:
        declaration = tomllib.loads(actual_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityRegisterError(f"Registered declaration {target_path} is malformed TOML: {exc}") from exc

    issues = validate_declaration(declaration)
    if issues:
        raise ParityValidationError(issues)

    eff_record_id = anchor.label or str(declaration["parity"]["record_id"])

    resolved_grade_run_id: str | None = None
    if parity_store is not None:
        store_obj, _ = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(target_path))
        if store_obj.has(anchor.sha256):
            try:
                blob_bytes = store_obj.get_bytes(anchor.sha256)
            except ValueError as exc:
                raise ParityAnchorShaMismatchError(
                    f"Parity store blob for {eff_record_id!r} failed SHA verification: {exc}",
                    record_id=eff_record_id,
                    expected_sha256=anchor.sha256,
                    decl_path=str(target_path),
                ) from exc
            if hashlib.sha256(blob_bytes).hexdigest() != anchor.sha256:
                raise ParityAnchorShaMismatchError(
                    f"Parity store blob digest mismatch for {eff_record_id!r}",
                    record_id=eff_record_id,
                    expected_sha256=anchor.sha256,
                    decl_path=str(target_path),
                )
        resolved_grade_run_id = _lookup_grade_run_id_from_store(
            store_obj, record_id=eff_record_id, decl_sha=anchor.sha256
        )
    else:
        res = resolve_parity_store(start_dir=resolve_start_dir(target_path))
        if res.path is not None:
            store_obj = ParityStore(res.path, max_files=res.max_files, max_bytes=res.max_bytes)
            if store_obj.has(anchor.sha256):
                store_obj.get_bytes(anchor.sha256)
            resolved_grade_run_id = _lookup_grade_run_id_from_store(
                store_obj, record_id=eff_record_id, decl_sha=anchor.sha256
            )

    return RegisteredParityRecord(
        record_id=eff_record_id,
        declaration_sha256=anchor.sha256,
        result_sha256=anchor.content_hash or "",
        decl_path=target_path,
        grade_run_id=resolved_grade_run_id,
        anchor=anchor,
        declaration=declaration,
    )
