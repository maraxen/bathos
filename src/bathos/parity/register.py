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

import functools
import hashlib
import json
import logging
import os
import tomllib
from collections.abc import Callable, Mapping, Sequence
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
from bathos.parity.base_gaps import shown_with_base_gaps
from bathos.parity.declare import ParityDeclareError, load_parsed_declaration
from bathos.parity.graded_by import graded_line
from bathos.parity.grader import (
    CellOverlayHook,
    ContextCellHook,
    _default_result_path,
    grade_parity_record,
    serialize_result,
)
from bathos.parity.headline import control_suffix, is_partial, record_headline
from bathos.parity.input_store import not_held_note
from bathos.parity.ledger import (
    KIND_REGISTRATION,
    ParityLedgerEntry,
    append_registration_once,
    not_writable_text,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
)
from bathos.parity.not_established import not_established_note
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
from bathos.validate import read_run_result_metadata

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
    registered_ledger_entry_id: str | None = None
    #: A line about inputs the parity store does not hold, when the result names any.
    inputs_note: str | None = None
    #: ``passing/required`` of each clause, as ``parity grade`` prints it.
    counts: str = ""
    not_established: str = ""
    headline: str = ""
    claim_note: str = ""
    graded_by: str = ""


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
    ledger_entry_id: str | None = None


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
    differs = list(grade_res.environment_differs)
    if not any(d["field"] == "parity_store.path" for d in differs):
        # The same store named another way (flag, variable, config) is the same environment.
        differs = [d for d in differs if d["field"] != "parity_store.layer"]
    env_diffs = tuple(f"{d['field']} {d['replay']} vs {d['recorded']}" for d in differs)
    return dict(stored_obj), existing_bytes, env_diffs


def _find_grade_run_id(
    catalog_dir: Path,
    *,
    record_id: str,
    decl_sha: str,
    result_path: Path,
    result_sha: str,
    existing_result: Mapping[str, Any],
) -> str | None:
    """The tracked ``bth parity grade`` run that wrote this result, or ``None``.

    A run counts when it recorded the sha256 of these bytes, or else when it wrote this path.
    The path alone decides for the runs of an older bathos, which recorded no sha256. Another
    worktree shares the catalog and grades the same declaration, so a run that shows neither is
    not named: a missing run id is better than a wrong one.
    """
    candidates: list[tuple[bool, bool, str, str]] = []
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
        if f"record:{record_id}" in tags and "record_id" not in meta:
            meta = read_run_result_metadata(run, catalog_dir)  # a logged run keeps it in its event
        out_paths = [str(p) for p in (getattr(run, "output_paths", None) or [])]
        matches_meta = meta.get("record_id") == record_id and meta.get("record_sha256") == decl_sha
        here = any(_is_written_at(p, result_path, record_id) for p in out_paths)
        matches_tag = f"record:{record_id}" in tags and here
        if matches_meta or matches_tag:
            seen_ids.add(rid)
            wrote = str(meta.get("result_sha256") or "").lower()
            if wrote == result_sha or (here and not wrote):
                stamp = str(getattr(run, "timestamp", ""))
                candidates.append((wrote == result_sha, here, stamp, rid))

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
        return max(candidates)[-1]

    gi_rid = existing_result.get("grade_run_id") or existing_result.get("grade_inputs", {}).get("grade_run_id")
    return str(gi_rid) if isinstance(gi_rid, str) and gi_rid.strip() else None


def _is_written_at(recorded: str, result_path: Path, record_id: str) -> bool:
    """Whether a run's output path is *result_path*; `regrade` graded into a folder beside it."""
    path = Path(recorded)
    staged = path.parent.name.startswith(f".{record_id}.regrade.")
    return (path.parent.parent / path.name if staged else path) == result_path


def _registration_meta_path(store: ParityStore, record_id: str) -> Path:
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    reg_root = (store.root / "registrations").resolve()
    target = (reg_root / f"{safe_rid}.json").resolve()
    if reg_root not in target.parents:
        raise ParityRegisterError(f"record_id escapes registrations directory: {record_id!r}")
    return target


def registration_summary(
    result: Mapping[str, Any], declaration: Mapping[str, Any], parity_store: Path
) -> tuple[str, str]:
    """``(headline, note)`` of what was registered; the note is empty for a full pass.

    A failure is registered so that it stays on record, so the command says what it is.
    """
    from bathos.claim import _clause_is_passing

    view = shown_with_base_gaps(result, parity_store)
    values = [
        str(((c.get("axes") or {}).get("result") or {}).get("value") or "")
        for c in result.get("clauses") or ()
        if isinstance(c, Mapping)
    ]
    why = ""
    parity = declaration.get("parity")
    if isinstance(parity, Mapping) and parity.get("control") is True:
        why = "This is a control record ([parity] control = true)"
    elif not values or not all(map(_clause_is_passing, values)) or is_partial(view):
        why = "This result is not a full pass"
    elif str((declaration.get("parity") or {}).get("mode") or "").strip() == "exploratory":
        why = "This record has mode='exploratory'"
    note = f"{why}: it gives no claim support. It is registered so that it is on record." if why else ""
    return record_headline(view) + control_suffix(parity), note


def _say_what_is_not_writable[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    """Turn a bare permission error of *fn* into a refusal that says what to do."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if text := not_writable_text(exc, "Registration"):
                raise ParityRegisterError(text) from exc
            raise

    return wrapper


@_say_what_is_not_writable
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
            result_sha=result_sha,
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
    for stamp_key in ("grader_version", "grader_build"):
        if verified_result.get(stamp_key) is not None:
            reg_payload[stamp_key] = verified_result[stamp_key]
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

    ledger_entry = append_registration_once(
        store.root,
        record_id=record_id,
        declaration_sha256=decl_sha,
        result_sha256=result_sha,
        pair_key=pair_key_string(pair_identity_key(declaration)),
        payload=reg_payload,
        store=store,
    )
    eff_entry_id = ledger_entry.entry_id if ledger_entry is not None else None
    if eff_entry_id is None:
        existing_reg = _lookup_registration_from_store(
            store,
            record_id=record_id,
            decl_sha=decl_sha,
            result_sha=result_sha,
        )
        if existing_reg is not None:
            eff_entry_id = existing_reg.get("ledger_entry_id")
    if eff_entry_id is not None:
        reg_payload["ledger_entry_id"] = eff_entry_id
    # Store registration metadata separately from the result file so result_sha256 and
    # `bth parity grade --verify` byte-replay invariants stay intact (#4157).
    atomic_write_json(_registration_meta_path(store, record_id), reg_payload)
    refresh_index(store.root, persist=True, store=store)

    # WP15: derive one metric-choice ledger entry per [[use]] on registration.
    from bathos.parity.metric_ledger import derive_metric_entries_on_register

    derive_metric_entries_on_register(
        store,
        declaration=declaration,
        result=verified_result,
        record_id=record_id,
        declaration_sha256=decl_sha,
        registration_entry_id=eff_entry_id,
        decl_path=dpath,
    )

    headline, claim_note = registration_summary(verified_result, declaration, store.root)
    if not claim_note:
        from bathos.claim import unusable_base_note

        claim_note = unusable_base_note(declaration, store, cat_dir, dpath.parent)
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
        registered_ledger_entry_id=eff_entry_id,
        inputs_note=not_held_note(verified_result),
        counts="; ".join(
            f"{c['passing']}/{c['required']}" for c in verified_result.get("clauses") or ()
        ),
        not_established=not_established_note(verified_result, result_path=res_path),
        headline=headline,
        claim_note=claim_note,
        graded_by=graded_line(verified_result),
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


def _lookup_registration_from_store(
    store: ParityStore,
    *,
    record_id: str,
    decl_sha: str | None = None,
    result_sha: str | None = None,
) -> dict[str, Any] | None:
    """Look up matching registration info from the parity ledger or ``registrations/`` metadata."""
    ledger_match: dict[str, Any] | None = None
    for entry in reversed(read_entries(store.root)):
        if entry.kind != KIND_REGISTRATION or entry.record_id != record_id:
            continue
        if decl_sha is not None and entry.declaration_sha256 != decl_sha:
            continue
        try:
            payload = json.loads(entry.payload)
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        if result_sha is not None and payload.get("result_sha256") != result_sha:
            continue
        ledger_match = {
            "ledger_entry_id": entry.entry_id,
            "declaration_sha256": entry.declaration_sha256,
            "result_sha256": payload.get("result_sha256"),
            "decl_path": payload.get("decl_path"),
            "result_path": payload.get("result_path"),
            "grade_run_id": payload.get("grade_run_id"),
            "campaign_id": payload.get("campaign_id"),
            "registered_at": payload.get("registered_at") or entry.appended_at,
            "grader_version": payload.get("grader_version"),
            "grader_build": payload.get("grader_build"),
            "source": "ledger",
        }
        break

    reg_file = _registration_meta_path(store, record_id)
    meta_match: dict[str, Any] | None = None
    if reg_file.is_file():
        try:
            meta = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            meta = {}
        if (
            isinstance(meta, Mapping)
            and (decl_sha is None or meta.get("declaration_sha256") == decl_sha)
            and (result_sha is None or meta.get("result_sha256") == result_sha)
        ):
            meta_match = {
                "ledger_entry_id": meta.get("ledger_entry_id"),
                "declaration_sha256": meta.get("declaration_sha256"),
                "result_sha256": meta.get("result_sha256"),
                "decl_path": meta.get("decl_path"),
                "result_path": meta.get("result_path"),
                "grade_run_id": meta.get("grade_run_id"),
                "campaign_id": meta.get("campaign_id"),
                "registered_at": meta.get("registered_at"),
                "grader_version": meta.get("grader_version"),
                "grader_build": meta.get("grader_build"),
                "source": "registrations_meta",
            }

    if ledger_match is not None:
        if meta_match is not None:
            for k in ("grade_run_id", "decl_path", "result_path", "campaign_id", "registered_at"):
                if not ledger_match.get(k) and meta_match.get(k):
                    ledger_match[k] = meta_match[k]
        return ledger_match
    return meta_match


def _lookup_grade_run_id_from_store(
    store: ParityStore,
    *,
    record_id: str,
    decl_sha: str,
) -> str | None:
    info = _lookup_registration_from_store(store, record_id=record_id, decl_sha=decl_sha)
    if info is not None:
        gid = info.get("grade_run_id")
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
    resolved_ledger_entry_id: str | None = None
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
        reg_info = _lookup_registration_from_store(
            store_obj, record_id=eff_record_id, decl_sha=anchor.sha256
        )
        if reg_info is not None:
            gid = reg_info.get("grade_run_id")
            resolved_grade_run_id = str(gid) if isinstance(gid, str) and gid.strip() else None
            lid = reg_info.get("ledger_entry_id")
            resolved_ledger_entry_id = str(lid) if isinstance(lid, str) and lid.strip() else None
    else:
        res = resolve_parity_store(start_dir=resolve_start_dir(target_path))
        if res.path is not None:
            store_obj = ParityStore(res.path, max_files=res.max_files, max_bytes=res.max_bytes)
            if store_obj.has(anchor.sha256):
                store_obj.get_bytes(anchor.sha256)
            reg_info = _lookup_registration_from_store(
                store_obj, record_id=eff_record_id, decl_sha=anchor.sha256
            )
            if reg_info is not None:
                gid = reg_info.get("grade_run_id")
                resolved_grade_run_id = str(gid) if isinstance(gid, str) and gid.strip() else None
                lid = reg_info.get("ledger_entry_id")
                resolved_ledger_entry_id = str(lid) if isinstance(lid, str) and lid.strip() else None

    return RegisteredParityRecord(
        record_id=eff_record_id,
        declaration_sha256=anchor.sha256,
        result_sha256=anchor.content_hash or "",
        decl_path=target_path,
        grade_run_id=resolved_grade_run_id,
        anchor=anchor,
        declaration=declaration,
        ledger_entry_id=resolved_ledger_entry_id,
    )


def _graded_by(
    store: ParityStore | None, result_sha: str | None, *paths: Path | str | None
) -> str:
    """Who graded the result with *result_sha*, from a file or the store; ``""`` without one."""
    if not result_sha:
        return ""
    raw: bytes | None = None
    for path in paths:
        if path and Path(path).is_file():
            data = Path(path).read_bytes()
            if hashlib.sha256(data).hexdigest() == result_sha:
                raw = data
                break
    if raw is None and store is not None:
        try:
            raw = store.get_bytes(result_sha)
        except Exception:  # the store does not hold it: the line then says it is unknown
            raw = None
    if raw is None:
        return "graded by: not known, this store does not hold the result"
    try:
        obj = json.loads(raw)
    except ValueError:
        obj = None
    return graded_line(obj)


def where_registered(
    target: Path | str | None = None,
    *,
    record_id: str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    start_dir: Path | None = None,
    anchor_store: AnchorStore | None = None,
) -> dict[str, Any]:
    """Look up registration state for a parity result JSON, declaration TOML, or record ID (#4157).

    Parity result JSON files retain ``ledger_entry_id: null`` at rest so ``result_sha256`` and
    ``bth parity grade --verify`` byte-replay invariants are preserved. Registration is recorded in
    the parity ledger (``kind='registration'``), ``registrations/<record_id>.json``, and the
    catalog ``parity_record`` anchor.
    """
    if target is None and not (record_id and record_id.strip()):
        raise ParityRegisterError("Provide a result/declaration path or record_id")

    target_kind = "record_id"
    eff_record_id = record_id.strip() if isinstance(record_id, str) and record_id.strip() else ""
    target_decl_sha: str | None = None
    target_result_sha: str | None = None
    result_file_ledger_entry_id: Any = None
    tpath: Path | None = None

    if target is not None:
        tpath = Path(target).resolve()
        if not tpath.is_file():
            raise ParityRegisterError(f"Target file not found: {tpath}")
        raw_bytes = tpath.read_bytes()
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        is_json = tpath.suffix.lower() == ".json"
        parsed_json: dict[str, Any] | None = None
        if is_json or raw_bytes.lstrip().startswith(b"{"):
            try:
                cand = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if is_json:
                    raise ParityRegisterError(f"Malformed result JSON {tpath}: {exc}") from exc
            else:
                if isinstance(cand, dict):
                    parsed_json = cand
                elif is_json:
                    raise ParityRegisterError(
                        f"Malformed result JSON {tpath}: expected JSON object"
                    )
        if parsed_json is not None:
            target_kind = "result"
            target_result_sha = raw_sha
            json_rid = parsed_json.get("record_id")
            if isinstance(json_rid, str) and json_rid.strip():
                eff_record_id = eff_record_id or json_rid.strip()
            json_sha = parsed_json.get("record_sha256")
            if isinstance(json_sha, str) and json_sha.strip():
                target_decl_sha = json_sha.strip()
            result_file_ledger_entry_id = parsed_json.get("ledger_entry_id")
        else:
            target_kind = "declaration"
            target_decl_sha = raw_sha
            try:
                decl_obj = tomllib.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                raise ParityRegisterError(f"Malformed declaration TOML {tpath}: {exc}") from exc
            decl_rid = (
                decl_obj.get("parity", {}).get("record_id")
                if isinstance(decl_obj, dict) and isinstance(decl_obj.get("parity"), Mapping)
                else None
            )
            if isinstance(decl_rid, str) and decl_rid.strip():
                eff_record_id = eff_record_id or decl_rid.strip()

    if not eff_record_id:
        raise ParityRegisterError("Could not determine record_id from target or arguments")
    eff_record_id = validate_safe_store_segment(eff_record_id, "record_id")

    cat_dir = _resolve_catalog_dir(catalog_dir)
    anchors = _find_parity_anchors(cat_dir, anchor_store=anchor_store)
    matching_anchors = [
        a
        for a in anchors
        if a.label == eff_record_id
        and (target_decl_sha is None or a.sha256 == target_decl_sha)
        and (target_result_sha is None or a.content_hash == target_result_sha)
    ]
    matched_anchor = (
        max(matching_anchors, key=lambda a: (a.anchored_at, a.sha256))
        if matching_anchors
        else None
    )

    store_obj: ParityStore | None = None
    eff_start = (
        start_dir
        if start_dir is not None
        else (resolve_start_dir(tpath) if tpath is not None else Path.cwd())
    )
    if parity_store is not None:
        store_obj, _ = require_parity_store(explicit=parity_store, start_dir=eff_start)
    else:
        res = resolve_parity_store(start_dir=eff_start)
        if res.path is not None and res.path.is_dir():
            store_obj = ParityStore(res.path, max_files=res.max_files, max_bytes=res.max_bytes)

    ledger_info: dict[str, Any] | None = None
    meta_registered = False
    if store_obj is not None:
        ledger_info = _lookup_registration_from_store(
            store_obj,
            record_id=eff_record_id,
            decl_sha=target_decl_sha,
            result_sha=target_result_sha,
        )
        reg_file = _registration_meta_path(store_obj, eff_record_id)
        if reg_file.is_file():
            try:
                rm = json.loads(reg_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                rm = {}
            if (
                isinstance(rm, Mapping)
                and (target_decl_sha is None or rm.get("declaration_sha256") == target_decl_sha)
                and (target_result_sha is None or rm.get("result_sha256") == target_result_sha)
            ):
                meta_registered = True

    ledger_entry_id = (
        str(ledger_info["ledger_entry_id"])
        if ledger_info is not None and ledger_info.get("ledger_entry_id")
        else None
    )
    ledger_registered = ledger_info is not None and ledger_info.get("source") == "ledger"
    anchor_registered = matched_anchor is not None
    registered = bool(anchor_registered or ledger_registered or meta_registered)

    resolved_decl_sha = (
        target_decl_sha
        or (matched_anchor.sha256 if matched_anchor is not None else None)
        or (str(ledger_info["declaration_sha256"]) if ledger_info and ledger_info.get("declaration_sha256") else None)
    )
    resolved_res_sha = (
        target_result_sha
        or (matched_anchor.content_hash if matched_anchor is not None and matched_anchor.content_hash else None)
        or (str(ledger_info["result_sha256"]) if ledger_info and ledger_info.get("result_sha256") else None)
    )

    note = (
        "Result JSON files retain ledger_entry_id=null so result_sha256 and `bth parity grade --verify` "
        "replay invariants remain intact; registration is recorded in the parity ledger, "
        "store registrations metadata, and catalog parity_record anchor."
    )

    return {
        "ok": True,
        "registered": registered,
        "target_kind": target_kind,
        "target_path": str(tpath) if tpath is not None else None,
        "record_id": eff_record_id,
        "declaration_sha256": resolved_decl_sha,
        "result_sha256": resolved_res_sha,
        "ledger_entry_id": ledger_entry_id,
        "ledger_registered": ledger_registered,
        "anchor_registered": anchor_registered,
        "meta_registered": meta_registered,
        "registered_at": ledger_info.get("registered_at") if ledger_info else (matched_anchor.anchored_at if matched_anchor else None),
        "grade_run_id": ledger_info.get("grade_run_id") if ledger_info else None,
        "decl_path": (ledger_info.get("decl_path") if ledger_info else None) or (matched_anchor.path if matched_anchor else None),
        "result_path": ledger_info.get("result_path") if ledger_info else None,
        "campaign_id": (ledger_info.get("campaign_id") if ledger_info else None) or (matched_anchor.campaign_id if matched_anchor else None),
        "anchor": (
            {
                "kind": matched_anchor.kind,
                "label": matched_anchor.label,
                "sha256": matched_anchor.sha256,
                "content_hash": matched_anchor.content_hash,
                "anchored_at": matched_anchor.anchored_at,
                "path": matched_anchor.path,
            }
            if matched_anchor is not None
            else None
        ),
        "result_file_ledger_entry_id": result_file_ledger_entry_id,
        "graded_by": _graded_by(
            store_obj,
            resolved_res_sha,
            tpath if target_kind == "result" else None,
            ledger_info.get("result_path") if ledger_info else None,
        ),
        "note": note,
    }
