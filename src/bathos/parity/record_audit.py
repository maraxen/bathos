"""Record-level parity audit core (Spec 261123 §10.4, WP29a, Decision A4).

Walks a single parity record (given by ``record_id`` or ``*.parity.result.json``) across:
1. Target resolution & report-file rejection (usage error -> exit 2).
2. Declaration SHA-256 & ledger anchoring (``SHA_MISMATCH``, ``DECLARATION_UNANCHORED``).
3. Ledger & run ordering (``ORDER_VIOLATION``).
4. Catalog runs, env blobs, and input blobs (``RUN_MISSING``, ``ENV_BLOB_MISSING``, ``INPUT_SHA_MISMATCH``).
5. Judgements, actor dispatch resolution, & transcripts
   (``JUDGEMENT_MISSING``, ``JUDGEMENT_INCOMPLETE``, ``ACTOR_UNRESOLVED``, ``TRANSCRIPT_UNAVAILABLE``).
6. Amendments & registry drift (``AMENDMENT_WITHOUT_REASON``, ``REGISTRY_UNVERIFIED``).
7. T0 -> T1 -> T2 -> T3 disclosure chain (``TIER_LINK_BROKEN:T1|T2|T3``, ``BUNDLE_MEMBER_ABSENT``).

Writes an anchored audit record to the parity store and records a tracked ``bth`` run when
requested (default for CLI).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.anchor import register_anchor
from bathos.catalog import record_run
from bathos.config import default_catalog_dir
from bathos.errors import AuditUsageError, ParityVerifyError
from bathos.parity.declare import load_parsed_declaration
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.evidence_pins import (
    CONTROL_ADVICE,
    PINS_FIELD,
    RECEIPT_ADVICE,
    NewerControl,
    control_problems,
    not_pinned_lines,
    pins_problem,
    receipt_problems,
)
from bathos.parity.grader import (
    _evidence_stored_at,
    _load_run_supersession_edges,
    _load_runs_by_id,
    _load_standalone_runs,
    _parse_iso_utc,
    _qualifying_superseded_runs_for_cell,
    repository_state,
)
from bathos.parity.grader_core import judgement_bearing_blocks
from bathos.parity.grader_registry import evaluate_registry_drift
from bathos.parity.judgement import (
    ALTERNATIVES_REQUIRED_STEPS,
    AMEND_STEP,
    WRONG_IF_STEPS,
    JudgementTranscriptError,
    _canon,
    hash_transcript,
    judgement_root,
)
from bathos.parity.ledger import (
    KIND_ATTRIBUTION,
    KIND_DECLARATION,
    KIND_DISCREPANCY,
    ParityLedgerEntry,
    ParityLedgerError,
    read_entries,
    verify_chain,
)
from bathos.parity.receipts import receipts_by_run
from bathos.parity.register import _find_parity_anchors
from bathos.parity.report import ParityReportVerifyError, verify_report_tier_chain_in_memory
from bathos.parity.run_order import (
    AFTER,
    BEFORE,
    UNKNOWN,
    ending,
    recorded_store_key,
    run_order,
    run_vs_entry,
)
from bathos.parity.schema import canonical_json
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.schema import Run
from bathos.validity import resolve_validity
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)

_DISPATCH_RE = re.compile(r"^dsp_[0-9a-f]{16}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ParityRecordAuditError(RuntimeError):
    """Base error for record-level parity audit failures."""


class AuditRegressionError(ParityRecordAuditError):
    """Raised when moving an audit pointer would regress checked tiers, checks, or cell coverage (#4119)."""


def record_dispatch_actor(
    parity_store: Path | str | ParityStore,
    dispatch_id: str,
    *,
    agent_name: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """Record a dispatch entry under ``<store>/dispatches/<dispatch_id>.json``."""
    store = (
        parity_store
        if isinstance(parity_store, ParityStore)
        else require_parity_store(explicit=parity_store)[0]
    )
    did = dispatch_id.strip()
    if not _DISPATCH_RE.match(did):
        raise AuditUsageError(
            f"Invalid dispatch_id {dispatch_id!r}; expected dsp_<16 lowercase hex>"
        )
    seg = validate_safe_store_segment(did, "dispatch_id")
    target = store.root / "dispatches" / f"{seg}.json"
    payload = {
        "dispatch_id": did,
        "agent_name": agent_name,
        "recorded_at": datetime.now(UTC).isoformat(),
        **({"metadata": dict(metadata)} if metadata else {}),
    }
    atomic_write_json(target, payload)
    return target


def _is_report_payload(data: Mapping[str, Any]) -> bool:
    if data.get("schema_version") == "parity_report.v1":
        return True
    return "result_sha256" in data and "badge" in data and "bundle_sha256" in data


def _resolve_catalog_dir(catalog_dir: Path | str | None) -> Path:
    if catalog_dir is not None:
        return Path(catalog_dir).resolve()
    env_cat = os.environ.get("BTH_CATALOG_DIR", "").strip()
    if env_cat:
        return Path(env_cat).resolve()
    return default_catalog_dir().resolve()


def _load_json_mapping(path: Path, *, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuditUsageError(f"Failed to read {label} JSON {path}: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise AuditUsageError(f"{label} at {path} must be a JSON object")
    return dict(parsed)


def _find_reg_meta(store: ParityStore, record_id: str) -> dict[str, Any] | None:
    try:
        seg = validate_safe_store_segment(record_id, "record_id")
    except ValueError:
        return None
    reg_p = store.root / "registrations" / f"{seg}.json"
    if not reg_p.is_file():
        return None
    try:
        obj = json.loads(reg_p.read_text(encoding="utf-8"))
        return dict(obj) if isinstance(obj, Mapping) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _discover_result_from_report(rep_p: Path, record_id: str) -> Path | None:
    if not rep_p.is_file():
        return None
    if rep_p.name.endswith(".parity.report.json"):
        stem = rep_p.name[: -len(".parity.report.json")]
        cand_res = rep_p.parent / f"{stem}.parity.result.json"
        if cand_res.is_file():
            return cand_res.resolve()
    expected_sha = ""
    with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError):
        rep_data = json.loads(rep_p.read_text(encoding="utf-8"))
        if isinstance(rep_data, Mapping):
            expected_sha = str(rep_data.get("result_sha256", "")).strip().lower()
    id_matches: list[Path] = []
    for cand in sorted(rep_p.parent.glob("*.parity.result.json")):
        try:
            raw = cand.read_bytes()
        except OSError:
            continue
        if expected_sha and hashlib.sha256(raw).hexdigest() == expected_sha:
            return cand.resolve()
        with contextlib.suppress(UnicodeDecodeError, json.JSONDecodeError):
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, Mapping) and str(obj.get("record_id", "")) == record_id:
                id_matches.append(cand.resolve())
    if len(id_matches) == 1:
        return id_matches[0]
    return None


def _require_explicit_file(value: Path | str | None, *, flag: str, label: str) -> Path | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        raise AuditUsageError(f"{label} path must not be empty ({flag})")
    p = Path(raw).resolve()
    if not p.is_file():
        raise AuditUsageError(f"{label} path not found or not a file: {p}")
    return p


def _resolve_audit_inputs(
    target: str | Path,
    *,
    parity_store: Path | str | None,
    decl_path: Path | str | None,
    result_path: Path | str | None,
    result_paths: Sequence[Path | str] | None = None,
    report_path: Path | str | None,
    start_dir: Path | None,
) -> tuple[
    ParityStore,
    str,
    dict[str, Any] | None,
    Path | None,
    Path | None,
    Path | None,
]:
    raw_target = str(target).strip()
    if not raw_target:
        raise AuditUsageError("audit_parity_record requires a non-empty record_id or result file")

    cand = Path(raw_target)
    if cand.name.endswith(".report.json") or cand.name.endswith(".parity.report.json"):
        raise AuditUsageError(
            f"bth parity audit takes a record_id or result file, never a report file: {cand}"
        )

    res_obj: dict[str, Any] | None = None
    res_p = _require_explicit_file(result_path, flag="--result-path", label="Result")
    d_p = _require_explicit_file(decl_path, flag="--decl-path", label="Declaration")
    rep_p = _require_explicit_file(report_path, flag="--report-path", label="Report")

    looks_like_path = (
        cand.exists()
        or cand.is_symlink()
        or raw_target.endswith((".json", ".toml"))
        or "/" in raw_target
        or "\\" in raw_target
    )
    if cand.is_file():
        resolved_cand = cand.resolve()
        if resolved_cand.suffix == ".toml":
            raise AuditUsageError(
                f"bth parity audit takes a record_id or result file, not a TOML declaration: {resolved_cand}"
            )
        parsed = _load_json_mapping(resolved_cand, label="target")
        if _is_report_payload(parsed):
            raise AuditUsageError(
                f"bth parity audit takes a record_id or result file, never a report file: {resolved_cand}"
            )
        if "record_id" not in parsed or "cells" not in parsed:
            raise AuditUsageError(
                f"Target JSON {resolved_cand} is not a valid parity_result.v1 result file"
            )
        res_obj = parsed
        res_p = resolved_cand
        try:
            record_id = validate_safe_store_segment(str(parsed["record_id"]), "record_id")
        except ValueError as exc:
            raise AuditUsageError(str(exc)) from exc
    elif looks_like_path:
        raise AuditUsageError(f"Audit target file not found: {cand}")
    else:
        try:
            record_id = validate_safe_store_segment(raw_target, "record_id")
        except ValueError as exc:
            raise AuditUsageError(str(exc)) from exc

    anchor_dir = resolve_start_dir(d_p or res_p or rep_p or start_dir)
    if parity_store is not None and not str(parity_store).strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    explicit_store = (
        parity_store is not None
        and bool(str(parity_store).strip())
        and str(parity_store).strip().lower() != "none"
    )
    store, _ = require_parity_store(explicit=parity_store, start_dir=anchor_dir)
    if explicit_store and not store.root.is_dir():
        raise AuditUsageError(f"Parity store directory not found: {store.root}")

    if result_paths is not None:
        raw_items = list(result_paths)
        if not raw_items:
            raise AuditUsageError("--result-paths must contain at least one result file path")
        explicit_paths: list[Path] = []
        for raw_p in raw_items:
            if not str(raw_p).strip():
                raise AuditUsageError("Empty path in --result-paths")
            explicit_paths.append(Path(raw_p).resolve())
        matched: list[tuple[Path, dict[str, Any]]] = []
        for ep in explicit_paths:
            if not ep.is_file():
                raise AuditUsageError(f"Result path not found or not a file: {ep}")
            parsed_ep = _load_json_mapping(ep, label="result")
            if _is_report_payload(parsed_ep):
                raise AuditUsageError(f"Result path {ep} is a report file, not a result file")
            if len(explicit_paths) == 1 or str(parsed_ep.get("record_id", "")) == record_id:
                matched.append((ep, parsed_ep))
        if res_p is None and explicit_paths:
            if len(matched) == 1:
                res_p, res_obj = matched[0]
            elif not matched:
                raise AuditUsageError(
                    f"No entry in --result-paths matches parity record {record_id!r}"
                )
            else:
                raise AuditUsageError(
                    f"Multiple entries in --result-paths match parity record {record_id!r}"
                )

    reg_meta = _find_reg_meta(store, record_id)
    if res_p is None:
        if rep_p is not None:
            comp_res = _discover_result_from_report(rep_p, record_id)
            if comp_res is not None:
                res_p = comp_res
        if res_p is None:
            candidates: list[Path] = []
            if d_p is not None:
                stem = (
                    d_p.name[: -len(".parity.bth.toml")]
                    if d_p.name.endswith(".parity.bth.toml")
                    else d_p.stem
                )
                candidates.append(d_p.parent / f"{stem}.parity.result.json")
            candidates.append(store.root / "results" / f"{record_id}.result.json")
            candidates.append(store.root / "results" / f"{record_id}.parity.result.json")
            candidates.append(store.root / "results" / f"{record_id}.json")
            if reg_meta and isinstance(reg_meta.get("result_path"), str):
                candidates.append(Path(reg_meta["result_path"]))
            for rp in candidates:
                if rp.is_file():
                    res_p = rp.resolve()
                    break
    if res_obj is None and res_p is not None and res_p.is_file():
        res_obj = _load_json_mapping(res_p, label="result")
        if _is_report_payload(res_obj):
            raise AuditUsageError(f"Result path {res_p} is a report file, not a result file")

    if d_p is None:
        decl_candidates: list[Path] = []
        if rep_p is not None and rep_p.name.endswith(".parity.report.json"):
            rep_stem = rep_p.name[: -len(".parity.report.json")]
            decl_candidates.append(rep_p.parent / f"{rep_stem}.parity.bth.toml")
        if res_p is not None:
            stem = (
                res_p.name[: -len(".parity.result.json")]
                if res_p.name.endswith(".parity.result.json")
                else res_p.stem
            )
            decl_candidates.append(res_p.parent / f"{stem}.parity.bth.toml")
        if reg_meta and isinstance(reg_meta.get("decl_path"), str):
            decl_candidates.append(Path(reg_meta["decl_path"]))
        for dp in decl_candidates:
            if dp.is_file():
                d_p = dp.resolve()
                break

    if rep_p is None and res_p is not None:
        stem = (
            res_p.name[: -len(".parity.result.json")]
            if res_p.name.endswith(".parity.result.json")
            else res_p.stem
        )
        for cand_rep in (
            res_p.parent / f"{stem}.parity.report.json",
            store.root / "reports" / f"{record_id}.report.json",
        ):
            if cand_rep.is_file():
                rep_p = cand_rep.resolve()
                break

    if res_obj is None and d_p is None and reg_meta is None:
        decl_dir = store.root / "declarations" / record_id
        has_ledger = any(e.record_id == record_id for e in read_entries(store.root))
        if not decl_dir.is_dir() and not has_ledger:
            raise AuditUsageError(
                f"No parity record, result, or declaration found for {record_id!r}"
            )

    return store, record_id, res_obj, res_p, d_p, rep_p


def _add_break(
    breaks: list[dict[str, Any]],
    code: str,
    message: str,
    **extra: Any,
) -> None:
    item: dict[str, Any] = {"code": code, "severity": "break", "message": message}
    item.update({k: v for k, v in extra.items() if v is not None})
    breaks.append(item)


def _add_downgrade(
    downgrades: list[dict[str, Any]],
    code: str,
    message: str,
    **extra: Any,
) -> None:
    item: dict[str, Any] = {"code": code, "severity": "downgrade", "message": message}
    item.update({k: v for k, v in extra.items() if v is not None})
    downgrades.append(item)


def _load_known_dispatches(
    store: ParityStore,
    project_root: Path | None,
    explicit_ids: Collection[str] | None,
) -> set[str]:
    ids: set[str] = set()
    if explicit_ids is not None:
        ids.update(str(x).strip() for x in explicit_ids if str(x).strip())
    dsp_dir = store.root / "dispatches"
    if dsp_dir.is_dir():
        for jf in dsp_dir.glob("*.json"):
            ids.add(jf.stem)
            try:
                obj = json.loads(jf.read_text(encoding="utf-8"))
                if isinstance(obj, Mapping) and isinstance(obj.get("dispatch_id"), str):
                    ids.add(obj["dispatch_id"].strip())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
    for jsonl in (
        store.root / "dispatches.jsonl",
        *(
            [
                project_root / ".bth" / "dispatches.jsonl",
                project_root / ".praxia" / "dispatches.jsonl",
            ]
            if project_root
            else []
        ),
    ):
        if jsonl.is_file():
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    did = obj.get("dispatch_id") or obj.get("id")
                    if isinstance(did, str) and did.strip():
                        ids.add(did.strip())
                except (ValueError, TypeError):
                    pass
    return ids


def _check_declaration_and_ledger(
    *,
    store: ParityStore,
    cat_dir: Path,
    record_id: str,
    decl_path: Path | None,
    result_obj: Mapping[str, Any] | None,
    breaks: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None, list[ParityLedgerEntry], ParityLedgerEntry | None]:
    declaration: dict[str, Any] | None = None
    decl_sha: str | None = None
    if decl_path is not None and decl_path.is_file():
        try:
            raw_bytes, declaration = load_parsed_declaration(decl_path)
            decl_sha = hashlib.sha256(raw_bytes).hexdigest()
        except Exception as exc:
            _add_break(
                breaks,
                "SHA_MISMATCH",
                f"Declaration {decl_path} unreadable or invalid: {exc}",
                path=str(decl_path),
            )

    try:
        chain_verdict = verify_chain(store.root)
    except ParityLedgerError as exc:
        _add_break(breaks, "DECLARATION_UNANCHORED", f"Parity ledger unreadable: {exc}")
        return declaration, decl_sha, [], None

    if not chain_verdict.ok:
        _add_break(
            breaks,
            "DECLARATION_UNANCHORED",
            f"Parity ledger chain broken at {chain_verdict.first_broken}: {chain_verdict.reason}",
        )
        return declaration, decl_sha, [], None

    all_entries = read_entries(store.root)
    decl_entries = [
        e for e in all_entries if e.kind == KIND_DECLARATION and e.record_id == record_id
    ]
    if not decl_entries:
        _add_break(
            breaks,
            "DECLARATION_UNANCHORED",
            f"No declaration ledger entry found for record {record_id!r} in {store.root}",
        )
        return declaration, decl_sha, decl_entries, None

    raw_expected = result_obj.get("record_sha256") if isinstance(result_obj, Mapping) else None
    expected_sha = (
        raw_expected.strip().lower()
        if isinstance(raw_expected, str) and raw_expected.strip()
        else None
    )

    matched_entry: ParityLedgerEntry | None = None
    if decl_sha is not None:
        matched_entry = next(
            (e for e in reversed(decl_entries) if e.declaration_sha256 == decl_sha), None
        )
        if matched_entry is None:
            _add_break(
                breaks,
                "SHA_MISMATCH",
                f"Declaration {decl_path} sha256 {decl_sha} has no matching anchored ledger entry for {record_id!r}",
                expected_sha256=decl_entries[-1].declaration_sha256,
                actual_sha256=decl_sha,
            )
    elif expected_sha is not None:
        matched_entry = next(
            (e for e in reversed(decl_entries) if e.declaration_sha256 == expected_sha), None
        )
        if matched_entry is None:
            _add_break(
                breaks,
                "SHA_MISMATCH",
                f"Result record_sha256 {expected_sha} has no matching anchored ledger entry for {record_id!r}",
                expected_sha256=decl_entries[-1].declaration_sha256,
                actual_sha256=expected_sha,
            )
    else:
        matched_entry = decl_entries[-1]

    if expected_sha is not None and decl_sha is not None and expected_sha != decl_sha:
        _add_break(
            breaks,
            "SHA_MISMATCH",
            f"Declaration sha256 {decl_sha} disagrees with result record_sha256 {expected_sha}",
            expected_sha256=expected_sha,
            actual_sha256=decl_sha,
        )
    if (
        expected_sha is not None
        and matched_entry is not None
        and matched_entry.declaration_sha256 != expected_sha
    ):
        _add_break(
            breaks,
            "SHA_MISMATCH",
            f"Anchored ledger entry {matched_entry.entry_id} sha256 {matched_entry.declaration_sha256} != result record_sha256 {expected_sha}",
            expected_sha256=expected_sha,
            actual_sha256=matched_entry.declaration_sha256,
        )

    sha_to_verify = (
        decl_sha
        or expected_sha
        or (matched_entry.declaration_sha256 if matched_entry is not None else None)
    )
    if sha_to_verify and _HEX64_RE.match(sha_to_verify):
        if not store.has(sha_to_verify):
            _add_break(
                breaks,
                "SHA_MISMATCH",
                f"Anchored declaration blob {sha_to_verify} missing from parity store {store.root}",
            )
        else:
            try:
                blob_bytes = store.get_bytes(sha_to_verify)
                if declaration is None:
                    declaration = tomllib.loads(blob_bytes.decode("utf-8"))
                    decl_sha = sha_to_verify
            except (
                FileNotFoundError,
                ValueError,
                UnicodeDecodeError,
                tomllib.TOMLDecodeError,
            ) as exc:
                _add_break(
                    breaks,
                    "SHA_MISMATCH",
                    f"Anchored declaration blob {sha_to_verify} failed verification: {exc}",
                )

    # Ledger high-water mark check across modes when recorded in grade_inputs
    if isinstance(result_obj, Mapping) and isinstance(result_obj.get("grade_inputs"), Mapping):
        gi = result_obj["grade_inputs"]
        hw_mark = gi.get("ledger_high_water_mark")
        hw_hash = gi.get("ledger_high_water_hash")
        if isinstance(hw_mark, str) and hw_mark.strip():
            hw_id = hw_mark.strip()
            entry_pos = {e.entry_id: (idx, e) for idx, e in enumerate(all_entries)}
            if hw_id not in entry_pos:
                _add_break(
                    breaks,
                    "ORDER_VIOLATION",
                    f"grade_inputs.ledger_high_water_mark {hw_id!r} missing from parity ledger",
                    entry_id=hw_id,
                )
            else:
                hw_idx, hw_entry = entry_pos[hw_id]
                if (
                    isinstance(hw_hash, str)
                    and hw_hash.strip()
                    and hw_entry.entry_hash != hw_hash.strip()
                ):
                    _add_break(
                        breaks,
                        "SHA_MISMATCH",
                        f"Ledger high-water entry {hw_id!r} hash {hw_entry.entry_hash} != {hw_hash}",
                        entry_id=hw_id,
                    )
                if matched_entry is not None and matched_entry.entry_id in entry_pos:
                    m_idx, _ = entry_pos[matched_entry.entry_id]
                    if m_idx > hw_idx:
                        _add_break(
                            breaks,
                            "ORDER_VIOLATION",
                            f"Declaration ledger entry {matched_entry.entry_id} follows result ledger_high_water_mark {hw_id!r}",
                            entry_id=matched_entry.entry_id,
                        )

    # Also check durable anchor in catalog if present and not superseded by a newer ledgered version
    anchors = [a for a in _find_parity_anchors(cat_dir) if a.label == record_id]
    if anchors and decl_sha is not None:
        latest_anchor = max(anchors, key=lambda a: (a.anchored_at, a.sha256))
        if latest_anchor.sha256 != decl_sha and matched_entry is None:
            _add_break(
                breaks,
                "SHA_MISMATCH",
                f"Registered parity_record anchor sha256 {latest_anchor.sha256} != declaration {decl_sha}",
            )

    return declaration, decl_sha, decl_entries, matched_entry


def _resolve_audit_project_slug(
    *,
    decl_path: Path | None,
    result_path: Path | None,
    start_dir: Path | None,
) -> str | None:
    from bathos.config import find_project_config

    for candidate in (decl_path, result_path, start_dir):
        if candidate is None:
            continue
        anchor = candidate.parent if candidate.is_file() or candidate.suffix else candidate
        cfg_path = find_project_config(anchor)
        if cfg_path is not None and cfg_path.is_file():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                slug = str((cfg.get("project") or {}).get("slug", "")).strip()
                if slug:
                    return slug.lower()
            except Exception as exc:
                logger.debug("Could not read project slug from %s: %s", cfg_path, exc)
    env_slug = os.environ.get("BTH_PROJECT_SLUG", "").strip()
    return env_slug.lower() if env_slug else None


def _check_runs_env_inputs_and_order(
    *,
    store: ParityStore,
    cat_dir: Path,
    record_id: str,
    declaration: Mapping[str, Any] | None,
    decl_sha: str | None,
    matched_entry: ParityLedgerEntry | None,
    result_obj: Mapping[str, Any] | None,
    cell_filter: str | None,
    breaks: list[dict[str, Any]],
    decl_path: Path | None = None,
    result_path: Path | None = None,
    start_dir: Path | None = None,
) -> list[dict[str, Any]]:
    cells = (
        [c for c in (result_obj.get("cells") or ()) if isinstance(c, Mapping)]
        if isinstance(result_obj, Mapping)
        else []
    )
    if cell_filter:
        cells = [c for c in cells if str(c.get("cell_id", "")) == cell_filter]

    manifests = load_cell_evidence_for_record(store, record_id)
    if cell_filter:
        manifests = [m for m in manifests if str(m.get("cell_id", "")) == cell_filter]

    candidate_run_ids: list[str] = []
    for c in cells:
        for rid in c.get("evidence_run_ids") or ():
            s = str(rid).strip()
            if s and s not in candidate_run_ids:
                candidate_run_ids.append(s)
    for m in manifests:
        s = str(m.get("run_id") or "").strip()
        if s and s not in candidate_run_ids:
            candidate_run_ids.append(s)
    if isinstance(result_obj, Mapping) and not cell_filter:
        for er in result_obj.get("evidence_runs") or ():
            if isinstance(er, Mapping) and er.get("run_id"):
                s = str(er["run_id"]).strip()
                if s and s not in candidate_run_ids:
                    candidate_run_ids.append(s)

    all_runs_by_id = _load_runs_by_id(cat_dir, candidate_run_ids) if candidate_run_ids else {}
    validity_by_id = (
        resolve_validity(list(all_runs_by_id.keys()), catalog_dir=cat_dir) if all_runs_by_id else {}
    )
    run_supersession_edges = _load_run_supersession_edges(cat_dir) if candidate_run_ids else []
    expected_slug_norm = _resolve_audit_project_slug(
        decl_path=decl_path,
        result_path=result_path,
        start_dir=start_dir,
    )

    cell_runs_map: dict[str, set[str]] = {}
    for c in cells:
        cid = str(c.get("cell_id", ""))
        rset = cell_runs_map.setdefault(cid, set())
        for rid in c.get("evidence_run_ids") or ():
            sr = str(rid).strip()
            if sr:
                rset.add(sr)
    for m in manifests:
        cid = str(m.get("cell_id", ""))
        sr = str(m.get("run_id") or "").strip()
        if sr:
            cell_runs_map.setdefault(cid, set()).add(sr)

    cell_superseded_by_cell: dict[str, set[str]] = {}
    superseded_by_targets: dict[str, set[str]] = {}
    for cid, cell_all_rids in cell_runs_map.items():
        if not cell_all_rids or not run_supersession_edges:
            cell_superseded_by_cell[cid] = set()
            continue
        slug_norm = expected_slug_norm
        if slug_norm is None:
            cell_slugs = {
                all_runs_by_id[r].project_slug.strip().lower()
                for r in cell_all_rids
                if r in all_runs_by_id and all_runs_by_id[r].project_slug.strip()
            }
            slug_norm = next(iter(cell_slugs)) if len(cell_slugs) == 1 else ""
        if not slug_norm:
            cell_superseded_by_cell[cid] = set()
            continue
        qual_sup = _qualifying_superseded_runs_for_cell(
            cell_all_run_ids=cell_all_rids,
            run_supersession_edges=run_supersession_edges,
            runs_by_id=all_runs_by_id,
            validity_by_id=validity_by_id,
            expected_slug_norm=slug_norm,
            evidence_stored_at=_evidence_stored_at(
                m for m in manifests if str(m.get("cell_id", "")) == cid
            ),
        )
        cell_superseded_by_cell[cid] = qual_sup
        for old_id, new_id, reason in run_supersession_edges:
            if (
                old_id in qual_sup
                and new_id in cell_all_rids
                and reason.strip()
                and old_id != new_id
            ):
                superseded_by_targets.setdefault(old_id, set()).add(new_id)

    all_cell_superseded: set[str] = {
        rid for sup_set in cell_superseded_by_cell.values() for rid in sup_set
    }
    active_run_ids: set[str] = set()
    for c in cells:
        cid = str(c.get("cell_id", ""))
        c_sup = cell_superseded_by_cell.get(cid, set())
        for rid in c.get("evidence_run_ids") or ():
            sr = str(rid).strip()
            if sr and sr not in c_sup:
                active_run_ids.add(sr)
    if isinstance(result_obj, Mapping) and not cell_filter:
        for er in result_obj.get("evidence_runs") or ():
            if isinstance(er, Mapping) and er.get("run_id"):
                sr = str(er["run_id"]).strip()
                if not sr:
                    continue
                if er.get("cited_by_counted_cell") is True or sr not in all_cell_superseded:
                    active_run_ids.add(sr)

    globally_superseded_set = all_cell_superseded - active_run_ids

    cited_run_ids: list[str] = []
    for c in cells:
        cid = str(c.get("cell_id", ""))
        c_sup = cell_superseded_by_cell.get(cid, set())
        for rid in c.get("evidence_run_ids") or ():
            s = str(rid).strip()
            if s and s not in c_sup and s not in globally_superseded_set and s not in cited_run_ids:
                cited_run_ids.append(s)
    if isinstance(result_obj, Mapping) and not cell_filter:
        for er in result_obj.get("evidence_runs") or ():
            if isinstance(er, Mapping) and er.get("run_id"):
                s = str(er["run_id"]).strip()
                if s and s not in globally_superseded_set and s not in cited_run_ids:
                    cited_run_ids.append(s)

    runs_by_id = {rid: all_runs_by_id[rid] for rid in cited_run_ids if rid in all_runs_by_id}
    standalone_runs, standalone_receipts = _load_standalone_runs(store, record_id=record_id)
    standalone_run_ids = set(standalone_runs.keys())
    for rid in cited_run_ids:
        if rid not in runs_by_id and rid in standalone_runs:
            runs_by_id[rid] = standalone_runs[rid]
        if rid not in runs_by_id:
            _add_break(
                breaks,
                "RUN_MISSING",
                f"Evidence run {rid!r} missing from catalog {cat_dir}",
                run_id=rid,
            )

    # Terminal status, ledger ordering, and declaration_blob_sha256 verification
    entry_dt = _parse_iso_utc(matched_entry.appended_at) if matched_entry is not None else None
    standalone_by_run = receipts_by_run(standalone_receipts)
    decl_canon_sha = (
        hashlib.sha256(
            json.dumps(
                dict(declaration), sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        .hexdigest()
        .lower()
        if isinstance(declaration, Mapping)
        else None
    )

    decl_mode = (
        str(declaration.get("parity", {}).get("mode", ""))
        if isinstance(declaration, Mapping)
        else ""
    )
    ledger = {e.entry_id: e for e in read_entries(store.root)} if matched_entry is not None else {}
    for rid, run in runs_by_id.items():
        run_status = getattr(run, "status", None)
        if run_status != "completed":
            _add_break(
                breaks,
                "RUN_NOT_TERMINAL",
                f"Evidence run {rid!r} has non-terminal status {run_status!r}",
                run_id=rid,
                status=run_status,
            )
        run_dt = _parse_iso_utc(run.timestamp)
        is_standalone = rid in standalone_run_ids
        # Each run answers to the receipt that brought it, never to another ingest's anchor.
        receipt = standalone_by_run.get(rid, {})
        standalone_self_attested = bool(receipt.get("self_attested_ordering", False))
        raw_cs = receipt.get("canonical_declaration_sha256")
        standalone_canon_sha = (
            raw_cs.strip().lower() if isinstance(raw_cs, str) and raw_cs.strip() else None
        )
        raw_ba = receipt.get("bundle_anchor")
        standalone_anchor_dt = (
            _parse_iso_utc(str(raw_ba["anchored_at"]))
            if isinstance(raw_ba, Mapping) and raw_ba.get("anchored_at")
            else None
        )
        if is_standalone:
            if standalone_anchor_dt is None:
                _add_break(
                    breaks,
                    "ORDER_VIOLATION",
                    f"Standalone run {rid!r} missing bundle_anchor timestamp",
                    run_id=rid,
                )
            elif run_dt < standalone_anchor_dt:
                _add_break(
                    breaks,
                    "ORDER_VIOLATION",
                    f"Standalone run {rid!r} ({run_dt.isoformat()}) precedes bundle anchor ({standalone_anchor_dt.isoformat()})",
                    run_id=rid,
                )
        order = None
        if matched_entry is not None and (not is_standalone or not standalone_self_attested):
            order = run_vs_entry(run, matched_entry, ledger, store.root)
        if matched_entry is not None and order is not None and order.value == UNKNOWN:
            _add_break(
                breaks,
                "ORDER_UNKNOWN",
                f"Run {rid!r} and declaration ledger entry {matched_entry.entry_id}: "
                f"{ending(rid, matched_entry, order, ledger)[0]}",
                run_id=rid,
                entry_id=matched_entry.entry_id,
            )
        if (
            matched_entry is not None
            and entry_dt is not None
            and order is not None
            and order.value == BEFORE
        ):
            _add_break(
                breaks,
                "ORDER_VIOLATION",
                f"Run {rid!r} ({run_dt.isoformat()}) precedes declaration ledger entry {matched_entry.entry_id} ({entry_dt.isoformat()})",
                run_id=rid,
                entry_id=matched_entry.entry_id,
            )
        run_decl_sha = (getattr(run, "declaration_blob_sha256", None) or "").strip().lower()
        if decl_sha:
            norm_decl = decl_sha.strip().lower()
            canon_ok = (
                is_standalone
                and standalone_canon_sha is not None
                and decl_canon_sha is not None
                and standalone_canon_sha == decl_canon_sha
            )
            if run_decl_sha and run_decl_sha != norm_decl and not canon_ok:
                _add_break(
                    breaks,
                    "ORDER_VIOLATION",
                    f"Run {rid!r} declaration_blob_sha256 {run_decl_sha} != {norm_decl}",
                    run_id=rid,
                )
            elif not run_decl_sha and decl_mode == "confirmatory":
                _add_break(
                    breaks,
                    "ORDER_VIOLATION",
                    f"Confirmatory run {rid!r} missing declaration_blob_sha256 (expected {norm_decl})",
                    run_id=rid,
                )

    # Tolerance basis_evidence.run_id ordering against declaration & evidence runs (Spec §10.4)
    if isinstance(declaration, Mapping):
        allowed_tol_ids: set[str] | None = None
        if cell_filter:
            allowed_tol_ids = set()
            for c in cells:
                tid = c.get("tolerance_id")
                if isinstance(tid, str) and tid.strip():
                    allowed_tol_ids.add(tid.strip())
            for pc in declaration.get("cell_plan") or ():
                if isinstance(pc, Mapping):
                    tid = pc.get("tolerance_id")
                    if (
                        isinstance(tid, str)
                        and tid.strip()
                        and str(pc.get("cell_id", "")) == cell_filter
                    ):
                        allowed_tol_ids.add(tid.strip())
        tol_basis_pairs: list[tuple[str, str]] = []
        for tol in declaration.get("tolerance") or ():
            if not isinstance(tol, Mapping):
                continue
            tid = str(tol.get("id") or "?")
            if allowed_tol_ids is not None and allowed_tol_ids and tid not in allowed_tol_ids:
                continue
            be = tol.get("basis_evidence")
            if isinstance(be, Mapping):
                tol_rid = str(be.get("run_id") or "").strip()
                if tol_rid:
                    tol_basis_pairs.append((tid, tol_rid))
        if tol_basis_pairs:
            tol_runs_by_id = _load_runs_by_id(cat_dir, sorted({tr for _t, tr in tol_basis_pairs}))
            for tid, tol_rid in tol_basis_pairs:
                tol_run = tol_runs_by_id.get(tol_rid)
                if tol_run is None:
                    _add_break(
                        breaks,
                        "RUN_MISSING",
                        f"Tolerance {tid!r} basis_evidence run {tol_rid!r} missing from catalog {cat_dir}",
                        run_id=tol_rid,
                        tolerance_id=tid,
                    )
                    continue
                tol_status = getattr(tol_run, "status", None)
                if tol_status != "completed":
                    _add_break(
                        breaks,
                        "RUN_NOT_TERMINAL",
                        f"Tolerance {tid!r} basis_evidence run {tol_rid!r} has non-terminal status {tol_status!r}",
                        run_id=tol_rid,
                        tolerance_id=tid,
                        status=tol_status,
                    )
                tol_dt = _parse_iso_utc(tol_run.timestamp)
                if matched_entry is None or entry_dt is None:
                    against = None
                else:
                    against = run_vs_entry(tol_run, matched_entry, ledger, store.root)
                if matched_entry is None or entry_dt is None or against is None:
                    pass
                elif against.value == UNKNOWN:
                    _add_break(
                        breaks,
                        "ORDER_UNKNOWN",
                        f"Tolerance {tid!r} basis_evidence run {tol_rid!r} and declaration ledger entry {matched_entry.entry_id}: {against.cause}. "
                        "To clear this, run the basis again and name a new basis run in an amended declaration "
                        "(an amendment made after results also needs an `amend` judgement)",
                        run_id=tol_rid,
                        tolerance_id=tid,
                        entry_id=matched_entry.entry_id,
                    )
                elif against.value == AFTER and (against.by_ledger or tol_dt > entry_dt):
                    _add_break(
                        breaks,
                        "ORDER_VIOLATION",
                        f"Tolerance {tid!r} basis_evidence run {tol_rid!r} ({tol_dt.isoformat()}) follows declaration ledger entry {matched_entry.entry_id} ({entry_dt.isoformat()})",
                        run_id=tol_rid,
                        tolerance_id=tid,
                        entry_id=matched_entry.entry_id,
                    )
                for ev_rid, ev_run in runs_by_id.items():
                    ev_dt = _parse_iso_utc(ev_run.timestamp)
                    value, why = run_order(tol_run, ev_run)
                    if value == UNKNOWN and ev_rid != tol_rid:
                        _add_break(
                            breaks,
                            "ORDER_UNKNOWN",
                            f"Evidence run {ev_rid!r} and tolerance {tid!r} basis_evidence run {tol_rid!r}: {why}. "
                            "Run `bth doctor --clock`, fix the clock, then run the evidence run again later and retire it "
                            f'with `bth supersede add run {ev_rid} run <new run id> "<reason>"`',
                            run_id=ev_rid,
                            tolerance_id=tid,
                            basis_run_id=tol_rid,
                        )
                    elif value == BEFORE:
                        _add_break(
                            breaks,
                            "ORDER_VIOLATION",
                            f"Evidence run {ev_rid!r} ({ev_dt.isoformat()}) precedes tolerance {tid!r} basis_evidence run {tol_rid!r} ({tol_dt.isoformat()})",
                            run_id=ev_rid,
                            tolerance_id=tid,
                            basis_run_id=tol_rid,
                        )

    # Env blob verification (active/counted runs and non-superseded manifests only)
    active_manifests = [
        m
        for m in manifests
        if str(m.get("run_id") or "").strip()
        not in cell_superseded_by_cell.get(str(m.get("cell_id", "")), set())
        and str(m.get("run_id") or "").strip() not in globally_superseded_set
    ]
    env_shas: set[str] = set()
    if isinstance(result_obj, Mapping):
        for er in result_obj.get("evidence_runs") or ():
            if isinstance(er, Mapping):
                er_rid = str(er.get("run_id", "")).strip()
                if er_rid in globally_superseded_set:
                    continue
                if cell_filter and er_rid not in cited_run_ids:
                    continue
                eb = er.get("env_blob_sha256")
                if isinstance(eb, str) and eb.strip():
                    env_shas.add(eb.strip().lower())
    for run in runs_by_id.values():
        eb = getattr(run, "env_blob_sha256", None)
        if isinstance(eb, str) and eb.strip():
            env_shas.add(eb.strip().lower())
    for m in active_manifests:
        reb = m.get("ref_env_blob_sha256")
        if isinstance(reb, str) and reb.strip():
            env_shas.add(reb.strip().lower())
    loaded_env_blobs: list[tuple[str, Mapping[str, Any]]] = []
    for sha in sorted(env_shas):
        try:
            raw_b = store.get_bytes(sha)
            parsed_b = json.loads(raw_b.decode("utf-8"))
            if isinstance(parsed_b, Mapping):
                loaded_env_blobs.append((sha, parsed_b))
        except (FileNotFoundError, ValueError) as exc:
            _add_break(
                breaks,
                "ENV_BLOB_MISSING",
                f"Environment blob {sha} missing or corrupt: {exc}",
                sha256=sha,
            )
        except UnicodeDecodeError as exc:
            _add_break(
                breaks,
                "ENV_BLOB_MISSING",
                f"Environment blob {sha} invalid UTF-8: {exc}",
                sha256=sha,
            )

    if isinstance(result_obj, Mapping) and isinstance(result_obj.get("declared_metrics"), Mapping):
        from packaging.utils import canonicalize_name
        from packaging.version import InvalidVersion, Version

        for dm_uid, dm in result_obj["declared_metrics"].items():
            if not isinstance(dm, Mapping) or dm.get("source") != "entry_point":
                continue
            pkg = str(dm.get("package") or "").partition("[")[0].strip()
            ver = str(dm.get("version") or "").strip()
            if not pkg or not ver:
                continue
            pkg_norm = canonicalize_name(pkg)
            for sha, blob in loaded_env_blobs:
                pkgs = blob.get("packages")
                if not isinstance(pkgs, Mapping):
                    continue
                norm_pkgs = {
                    canonicalize_name(str(k)): str(v) for k, v in pkgs.items() if isinstance(k, str)
                }
                if pkg_norm not in norm_pkgs:
                    continue
                env_ver = norm_pkgs[pkg_norm]
                try:
                    mismatch = Version(env_ver) != Version(ver)
                except InvalidVersion:
                    mismatch = env_ver.strip() != ver.strip()
                if mismatch:
                    _add_break(
                        breaks,
                        "METRIC_ENV_DRIFT",
                        f"Use {dm_uid!r} declared {pkg_norm}=={ver}, but env_blob {sha[:12]} recorded {env_ver}",
                        use_id=dm_uid,
                        sha256=sha,
                    )

    # Input SHA verification (for any input blob stored in CAS and consistency between manifests and result)
    manifest_by_cell: dict[str, list[Mapping[str, Any]]] = {}
    for m in active_manifests:
        manifest_by_cell.setdefault(str(m.get("cell_id", "")), []).append(m)

    input_shas: set[str] = set()
    for c in cells:
        cid = str(c.get("cell_id", ""))
        inp = c.get("input_sha256")
        if isinstance(inp, Mapping):
            for side in ("ours", "reference"):
                for sha in inp.get(side, ()) or ():
                    if isinstance(sha, str) and _HEX64_RE.match(sha.strip().lower()):
                        input_shas.add(sha.strip().lower())
        cell_ms = manifest_by_cell.get(cid, [])
        if cell_ms and isinstance(inp, Mapping):
            m_ours = {
                str(s).strip().lower()
                for m in cell_ms
                for s in ((m.get("input_sha256") or {}).get("ours") or ())
                if isinstance(s, str)
            }
            c_ours = {str(s).strip().lower() for s in (inp.get("ours") or ()) if isinstance(s, str)}
            if c_ours and m_ours and not (c_ours <= m_ours):
                _add_break(
                    breaks,
                    "INPUT_SHA_MISMATCH",
                    f"Result cell {cid} input_sha256.ours {sorted(c_ours)} not in manifests {sorted(m_ours)}",
                    cell_id=cid,
                )

    for m in active_manifests:
        inp = m.get("input_sha256")
        if isinstance(inp, Mapping):
            for side in ("ours", "reference"):
                for sha in inp.get(side, ()) or ():
                    if isinstance(sha, str) and _HEX64_RE.match(sha.strip().lower()):
                        input_shas.add(sha.strip().lower())

    for sha in sorted(input_shas):
        if store.blob_path(sha).is_file():
            try:
                store.get_bytes(sha)
            except ValueError as exc:
                _add_break(
                    breaks,
                    "INPUT_SHA_MISMATCH",
                    f"Input blob {sha} failed SHA verification: {exc}",
                    sha256=sha,
                )

    superseded_runs_info: list[dict[str, Any]] = []
    for rid in sorted(globally_superseded_set):
        sup_run = all_runs_by_id.get(rid)
        superseded_runs_info.append(
            {
                "run_id": rid,
                "superseded_by": sorted(superseded_by_targets.get(rid, set())),
                "status": getattr(sup_run, "status", None) if sup_run is not None else None,
                "note": "superseded by qualifying edge; excluded from terminal/order/env checks",
            }
        )
    return superseded_runs_info


def _check_judgements_actors_and_transcripts(
    *,
    store: ParityStore,
    declaration: Mapping[str, Any] | None,
    project_root: Path | None,
    known_dispatch_ids: Collection[str] | None,
    breaks: list[dict[str, Any]],
    downgrades: list[dict[str, Any]],
) -> None:
    if declaration is None:
        return
    req_blocks = [
        (f"{kind}:{key}", jid)
        for (kind, key), jid in sorted(judgement_bearing_blocks(declaration).items())
    ]
    j_root = judgement_root(store.root)

    try:
        j_verdict = verify_chain(j_root)
    except ParityLedgerError as exc:
        if req_blocks:
            _add_break(breaks, "JUDGEMENT_MISSING", f"Judgement chain unreadable: {exc}")
        return

    if not j_verdict.ok and req_blocks:
        _add_break(
            breaks,
            "JUDGEMENT_INCOMPLETE",
            f"Judgement chain broken at {j_verdict.first_broken}: {j_verdict.reason}",
        )

    raw_by_id: dict[str, dict[str, Any]] = {}
    if (j_root / "ledger").is_dir():
        try:
            for e in read_entries(j_root):
                try:
                    pl = json.loads(e.payload)
                except (ValueError, TypeError):
                    continue
                if isinstance(pl, Mapping) and isinstance(pl.get("id"), str):
                    raw_by_id[pl["id"].strip()] = dict(pl)
        except ParityLedgerError:
            pass

    dispatches = _load_known_dispatches(store, project_root, known_dispatch_ids)

    seen_jids: set[str] = set()
    for block_path, raw_jid in req_blocks:
        if not isinstance(raw_jid, str) or not raw_jid.strip():
            _add_break(
                breaks,
                "JUDGEMENT_MISSING",
                f"{block_path} is missing judgement_id",
                field=block_path,
            )
            continue
        jid = raw_jid.strip()
        if jid not in raw_by_id:
            _add_break(
                breaks,
                "JUDGEMENT_MISSING",
                f"Judgement {jid!r} required by {block_path} not found in {j_root}",
                judgement_id=jid,
                field=block_path,
            )
            continue
        if jid in seen_jids:
            continue
        seen_jids.add(jid)

        jdata = raw_by_id[jid]
        step = str(jdata.get("step", "")).strip()
        incomplete_keys: list[str] = []
        for req_k in ("id", "step", "subject", "choice", "rationale", "created_at"):
            val = jdata.get(req_k)
            if not isinstance(val, str) or not val.strip():
                incomplete_keys.append(req_k)
        if step in WRONG_IF_STEPS:
            wif = jdata.get("wrong_if")
            if not isinstance(wif, str) or not _canon(wif):
                incomplete_keys.append("wrong_if")
        if step in ALTERNATIVES_REQUIRED_STEPS:
            alts = jdata.get("alternatives")
            if not isinstance(alts, list) or not alts:
                incomplete_keys.append("alternatives")
        if step == AMEND_STEP and (
            not jdata.get("observed")
            or not jdata.get("evidence")
            or not str(jdata.get("why_original_wrong", "")).strip()
        ):
            incomplete_keys.append("amend_fields")

        content_complete = len(incomplete_keys) == 0
        if not content_complete:
            _add_break(
                breaks,
                "JUDGEMENT_INCOMPLETE",
                f"Judgement {jid!r} is incomplete (missing/empty: {', '.join(incomplete_keys)})",
                judgement_id=jid,
                missing_keys=incomplete_keys,
            )

        # Actor / dispatch resolution
        actor = jdata.get("actor")
        if not isinstance(actor, Mapping):
            _add_break(
                breaks,
                "ACTOR_UNRESOLVED",
                f"Judgement {jid!r} missing actor object",
                judgement_id=jid,
            )
        else:
            akind = str(actor.get("kind", "")).strip()
            aname = str(actor.get("name", "")).strip()
            sess = str(actor.get("session_id", "")).strip()
            dsp = str(actor.get("dispatch_id", "")).strip()
            if akind not in ("agent", "person") or not aname:
                _add_break(
                    breaks,
                    "ACTOR_UNRESOLVED",
                    f"Judgement {jid!r} has invalid actor kind/name",
                    judgement_id=jid,
                )
            elif akind == "agent" and not (sess or dsp):
                _add_break(
                    breaks,
                    "ACTOR_UNRESOLVED",
                    f"Judgement {jid!r} agent actor has neither session_id nor dispatch_id",
                    judgement_id=jid,
                )
            elif dsp and (not _DISPATCH_RE.match(dsp) or dsp not in dispatches):
                _add_break(
                    breaks,
                    "ACTOR_UNRESOLVED",
                    f"Judgement {jid!r} actor dispatch_id {dsp!r} could not be resolved",
                    judgement_id=jid,
                    dispatch_id=dsp,
                )

        # Transcript verification
        trace = jdata.get("trace")
        if isinstance(trace, Mapping):
            t_path = trace.get("transcript_source_path")
            t_sha = trace.get("transcript_archive_sha256")
            if (
                isinstance(t_path, str)
                and t_path.strip()
                and isinstance(t_sha, str)
                and t_sha.strip()
            ):
                try:
                    actual_sha, _disp = hash_transcript(t_path)
                    if actual_sha != t_sha.strip().lower():
                        _add_break(
                            breaks,
                            "SHA_MISMATCH",
                            f"Judgement {jid!r} transcript {t_path} sha256 {actual_sha} != {t_sha}",
                            judgement_id=jid,
                        )
                except JudgementTranscriptError:
                    if content_complete:
                        _add_downgrade(
                            downgrades,
                            "TRANSCRIPT_UNAVAILABLE",
                            f"Judgement {jid!r} transcript unavailable at {t_path} (judgement content complete)",
                            judgement_id=jid,
                            transcript_path=t_path,
                        )
                    else:
                        _add_break(
                            breaks,
                            "JUDGEMENT_INCOMPLETE",
                            f"Judgement {jid!r} transcript unavailable and judgement content incomplete",
                            judgement_id=jid,
                        )


def _check_amendments_and_registry(
    *,
    store: ParityStore,
    declaration: Mapping[str, Any] | None,
    decl_entries: Sequence[ParityLedgerEntry],
    result_obj: Mapping[str, Any] | None,
    breaks: list[dict[str, Any]],
) -> None:
    if isinstance(declaration, Mapping):
        am_sec = declaration.get("amendment")
        if isinstance(am_sec, Mapping):
            reason = am_sec.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                _add_break(
                    breaks,
                    "AMENDMENT_WITHOUT_REASON",
                    "Declaration [amendment] block has missing or empty reason",
                )

    for e in decl_entries:
        if e.supersedes:
            try:
                pl = json.loads(e.payload)
            except (ValueError, TypeError):
                pl = {}
            reason = pl.get("reason") or pl.get("amendment_reason")
            if "amendment_reason" in pl and (not isinstance(reason, str) or not reason.strip()):
                _add_break(
                    breaks,
                    "AMENDMENT_WITHOUT_REASON",
                    f"Amendment ledger entry {e.entry_id} has empty amendment reason",
                    entry_id=e.entry_id,
                )

    if isinstance(declaration, Mapping) and isinstance(declaration.get("registry"), Mapping):
        gi = result_obj.get("grade_inputs", {}) if isinstance(result_obj, Mapping) else {}
        as_of = str(gi.get("as_of") or datetime.now(UTC).isoformat())
        drift_rid = gi.get("drift_run_id") if isinstance(gi.get("drift_run_id"), str) else None
        drift_sha = (
            gi.get("drift_result_sha256")
            if isinstance(gi.get("drift_result_sha256"), str)
            else None
        )
        mode = str(declaration.get("parity", {}).get("mode", ""))
        try:
            reg_check = evaluate_registry_drift(
                store,
                declaration,
                as_of=as_of,
                replay=bool(drift_rid),
                recorded_drift_run_id=drift_rid,
                recorded_drift_sha256=drift_sha,
            )
        except ParityVerifyError as exc:
            _add_break(
                breaks,
                "REGISTRY_UNVERIFIED",
                f"Registry drift verification failed: {exc}",
                reason="drift_missing_or_tampered",
            )
            return
        if (
            mode == "confirmatory"
            and reg_check.reason != "verified"
            or mode != "confirmatory"
            and reg_check.drift_record is not None
            and reg_check.reason != "verified"
        ):
            _add_break(
                breaks,
                "REGISTRY_UNVERIFIED",
                f"Registry drift verification failed ({reg_check.reason}): {reg_check.detail}",
                reason=reg_check.reason,
            )


def _check_tier_chain(
    *,
    store: ParityStore,
    report_path: Path | None,
    result_path: Path | None,
    breaks: list[dict[str, Any]],
    downgrades: list[dict[str, Any]],
) -> int:
    if report_path is None:
        return 0
    if not report_path.is_file():
        raise AuditUsageError(f"Report path not found or not a file: {report_path}")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _add_break(breaks, "TIER_LINK_BROKEN:T2", f"Report JSON unreadable at {report_path}: {exc}")
        return 0
    if not isinstance(report, Mapping):
        _add_break(breaks, "TIER_LINK_BROKEN:T2", f"Report JSON at {report_path} must be an object")
        return 0

    try:
        verify_report_tier_chain_in_memory(report)
    except ParityReportVerifyError as exc:
        msg = str(exc)
        code = (
            msg.split(" ", 1)[0] if msg.startswith("TIER_LINK_BROKEN:") else "TIER_LINK_BROKEN:T2"
        )
        _add_break(breaks, code, msg)
        return 0

    if result_path is not None and result_path.is_file():
        actual_res_sha = hashlib.sha256(result_path.read_bytes()).hexdigest()
        if report.get("result_sha256") != actual_res_sha:
            _add_break(
                breaks,
                "TIER_LINK_BROKEN:T2",
                f"Report result_sha256 {report.get('result_sha256')!r} != {actual_res_sha!r}",
            )

    bundle_sha = str(report.get("bundle_sha256", "")).strip().lower()
    if not _HEX64_RE.match(bundle_sha):
        _add_break(breaks, "TIER_LINK_BROKEN:T3", f"Invalid report bundle_sha256: {bundle_sha!r}")
        return 0
    try:
        t3_manifest = json.loads(store.get_bytes(bundle_sha).decode("utf-8"))
    except (FileNotFoundError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _add_break(
            breaks,
            "TIER_LINK_BROKEN:T3",
            f"T3 bundle manifest {bundle_sha} missing or corrupt: {exc}",
        )
        return 0
    if not isinstance(t3_manifest, Mapping):
        _add_break(
            breaks, "TIER_LINK_BROKEN:T3", f"T3 bundle manifest {bundle_sha} must be a JSON object"
        )
        return 0

    absent_count = 0
    audit_sections = [
        ("declarations", "sha256"),
        ("inputs", "sha256"),
        ("arrays", "bundle_sha256"),
        ("sealed_dumps", "dump_sha256"),
        ("env_blobs", "sha256"),
    ]
    if "metric_artifacts" in t3_manifest:
        audit_sections.append(("metric_artifacts", "sha256"))
    for section, sha_key in audit_sections:
        entries = t3_manifest.get(section, [])
        if not isinstance(entries, list):
            _add_break(
                breaks, "TIER_LINK_BROKEN:T3", f"T3 manifest section {section!r} must be a list"
            )
            continue
        for idx, item in enumerate(entries):
            if not isinstance(item, Mapping):
                _add_break(
                    breaks, "TIER_LINK_BROKEN:T3", f"T3 manifest {section}[{idx}] must be an object"
                )
                continue
            status = item.get("status")
            member_sha = item.get(sha_key)
            norm_sha = (
                member_sha.strip().lower()
                if isinstance(member_sha, str) and member_sha.strip()
                else ""
            )
            if status == "absent":
                absent_count += 1
            elif status == "metadata_only" and section == "metric_artifacts":
                continue
            elif status == "withheld":
                if section == "metric_artifacts":
                    _add_break(
                        breaks,
                        "METRIC_ARTIFACT_WITHHELD",
                        f"T3 metric_artifacts[{idx}] ({norm_sha or 'unknown'}) cannot be withheld",
                        section=section,
                        sha256=norm_sha,
                    )
                elif (
                    not norm_sha
                    or not isinstance(item.get("reason"), str)
                    or not item["reason"].strip()
                ):
                    _add_break(
                        breaks,
                        "TIER_LINK_BROKEN:T3",
                        f"T3 withheld member {section}[{idx}] missing sha or reason",
                    )
            elif status == "present":
                if not norm_sha:
                    _add_break(
                        breaks,
                        "TIER_LINK_BROKEN:T3",
                        f"T3 present member {section}[{idx}] missing {sha_key}",
                    )
                    continue
                try:
                    store.get_bytes(norm_sha)
                except (FileNotFoundError, ValueError) as exc:
                    _add_break(
                        breaks,
                        "TIER_LINK_BROKEN:T3",
                        f"T3 present member {section}[{idx}] ({norm_sha}) missing or corrupt: {exc}",
                        section=section,
                        sha256=norm_sha,
                    )
            else:
                _add_break(
                    breaks,
                    "TIER_LINK_BROKEN:T3",
                    f"T3 manifest {section}[{idx}] has invalid status {status!r}",
                )

    if absent_count > 0:
        _add_downgrade(
            downgrades,
            "BUNDLE_MEMBER_ABSENT",
            f"BUNDLE_MEMBER_ABSENT: {absent_count} absent bundle member(s) in T3 manifest",
            absent_count=absent_count,
        )
    return absent_count


def _load_existing_audit_pointer(
    store: ParityStore,
    record_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None, bytes | None]:
    """Read ``audits/<record_id>.json`` supporting both ``parity_audit_pointer.v1`` and legacy ``parity_audit_record.v1``."""
    seg = validate_safe_store_segment(record_id, "record_id")
    pointer_file = store.root / "audits" / f"{seg}.json"
    if not pointer_file.is_file():
        return None, None, None, None
    try:
        raw_bytes = pointer_file.read_bytes()
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityRecordAuditError(
            f"Existing audit pointer {pointer_file} is unreadable: {exc}"
        ) from exc
    if not isinstance(obj, Mapping):
        raise ParityRecordAuditError(f"Existing audit pointer {pointer_file} must be a JSON object")
    sv = obj.get("schema_version")
    if sv == "parity_audit_pointer.v1":
        if str(obj.get("record_id", "")) != record_id:
            raise ParityRecordAuditError(
                f"Audit pointer {pointer_file} record_id {obj.get('record_id')!r} != {record_id!r}"
            )
        prev_sha = str(obj.get("audit_sha256") or "").strip().lower()
        if not _HEX64_RE.match(prev_sha):
            raise ParityRecordAuditError(f"Audit pointer {pointer_file} missing valid audit_sha256")
        hist_file = store.root / "audits" / seg / f"{prev_sha}.json"
        audit_obj: dict[str, Any] | None = None
        if hist_file.is_file():
            try:
                loaded = json.loads(hist_file.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    audit_obj = dict(loaded)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ParityRecordAuditError(
                    f"Audit history file {hist_file} unreadable: {exc}"
                ) from exc
        elif store.has(prev_sha):
            try:
                loaded = json.loads(store.get_bytes(prev_sha).decode("utf-8"))
                if isinstance(loaded, Mapping):
                    audit_obj = dict(loaded)
            except (FileNotFoundError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ParityRecordAuditError(
                    f"Audit CAS blob {prev_sha} unreadable: {exc}"
                ) from exc
        if audit_obj is None:
            audit_obj = dict(obj)
        return dict(obj), audit_obj, prev_sha, None
    if sv == "parity_audit_record.v1":
        if str(obj.get("record_id", "")) != record_id:
            raise ParityRecordAuditError(
                f"Legacy audit record {pointer_file} record_id {obj.get('record_id')!r} != {record_id!r}"
            )
        legacy_sha = str(obj.get("audit_sha256") or "").strip().lower()
        if not _HEX64_RE.match(legacy_sha):
            legacy_sha = hashlib.sha256(raw_bytes).hexdigest()
        return None, dict(obj), legacy_sha, raw_bytes
    raise ParityRecordAuditError(
        f"Unsupported audit pointer schema_version {sv!r} at {pointer_file}"
    )


def _coverage_from_audit(
    audit_obj: Mapping[str, Any],
) -> tuple[set[str], set[str], set[str], str | None, int | None]:
    raw_tiers = audit_obj.get("tiers_checked")
    if isinstance(raw_tiers, list):
        tiers = {str(t) for t in raw_tiers if str(t).strip()}
    else:
        # Infer tier-chain coverage for legacy parity_audit_record.v1 payloads.
        has_t_signal = int(audit_obj.get("absent_member_count") or 0) > 0 or any(
            isinstance(item, Mapping)
            and (
                str(item.get("code", "")).startswith("TIER_LINK_BROKEN:")
                or str(item.get("code", "")) == "BUNDLE_MEMBER_ABSENT"
            )
            for item in [*(audit_obj.get("breaks") or ()), *(audit_obj.get("downgrades") or ())]
        )
        tiers = {"T0", "T1", "T2", "T3"} if has_t_signal else set()

    raw_checks = audit_obj.get("checks_run")
    if isinstance(raw_checks, list):
        checks = {str(c) for c in raw_checks if str(c).strip()}
    else:
        checks = {"declaration_ledger", "runs_env_inputs", "amendments_registry"}
        if audit_obj.get("result_sha256"):
            checks.add("result_file")
        if tiers:
            checks.add("tier_chain")
        if audit_obj.get("cleanroom_links") is not None:
            checks.add("cleanroom_links")

    raw_sub = audit_obj.get("subchecks_run")
    if isinstance(raw_sub, list):
        subchecks = {str(s) for s in raw_sub if str(s).strip()}
    else:
        subchecks = {
            "declaration_ledger_chain",
            "runs_terminal_and_order",
            "env_blobs",
            "input_shas",
            "amendments",
        }
        if audit_obj.get("result_sha256"):
            subchecks.add("result_payload")
        if tiers:
            subchecks.update({"tier_t0_t1_t2", "tier_t3"})
        if audit_obj.get("cleanroom_links") is not None:
            subchecks.update({"cleanroom_deny_log", "cleanroom_l3_audit"})

    raw_cf = audit_obj.get("cell_filter")
    cell_filter = str(raw_cf).strip() if isinstance(raw_cf, str) and raw_cf.strip() else None
    raw_cc = audit_obj.get("cells_checked")
    cells_checked = raw_cc if isinstance(raw_cc, int) and not isinstance(raw_cc, bool) else None
    return checks, tiers, subchecks, cell_filter, cells_checked


def _check_pointer_regression(
    *,
    prev_audit_obj: Mapping[str, Any] | None,
    checks_run: Sequence[str],
    tiers_checked: Sequence[str],
    subchecks_run: Sequence[str],
    cell_filter: str | None,
    cells_checked: int,
    force_regression_reason: str | None,
) -> dict[str, Any] | None:
    if prev_audit_obj is None:
        return None
    prev_checks, prev_tiers, prev_subchecks, prev_cf, prev_cc = _coverage_from_audit(prev_audit_obj)
    missing_tiers = sorted(prev_tiers - set(tiers_checked))
    missing_checks = sorted(prev_checks - set(checks_run))
    missing_subchecks = sorted(prev_subchecks - set(subchecks_run))
    cell_filter_regressed = (prev_cf is None and cell_filter is not None) or (
        prev_cf is not None and cell_filter is not None and prev_cf != cell_filter
    )
    cells_count_regressed = prev_cc is not None and cells_checked < prev_cc

    if not (
        missing_tiers
        or missing_checks
        or missing_subchecks
        or cell_filter_regressed
        or cells_count_regressed
    ):
        return None

    details: dict[str, Any] = {
        "missing_tiers": missing_tiers,
        "missing_checks": missing_checks,
        "missing_subchecks": missing_subchecks,
        "previous_cell_filter": prev_cf,
        "new_cell_filter": cell_filter,
        "previous_cells_checked": prev_cc,
        "new_cells_checked": cells_checked,
    }
    if force_regression_reason is None:
        parts: list[str] = []
        if missing_tiers:
            parts.append(f"omitted tiers={missing_tiers}")
        if missing_checks:
            parts.append(f"omitted checks={missing_checks}")
        if missing_subchecks:
            parts.append(f"omitted subchecks={missing_subchecks}")
        if cell_filter_regressed:
            parts.append(f"cell_filter narrowed/changed ({prev_cf!r} -> {cell_filter!r})")
        if cells_count_regressed:
            parts.append(f"cells_checked decreased ({prev_cc} -> {cells_checked})")
        raise AuditRegressionError(
            "Refusing to move audit pointer to an audit with reduced coverage ("
            + "; ".join(parts)
            + "). Re-run with full coverage or pass --force-regression-reason with a non-empty reason."
        )
    return details


def _anchor_audit_record(
    *,
    store: ParityStore,
    cat_dir: Path,
    record_id: str,
    payload: Mapping[str, Any],
    decl_path: Path | None,
    track_run: bool,
    target_arg: str,
    prev_pointer: Mapping[str, Any] | None = None,
    prev_audit: Mapping[str, Any] | None = None,
    prev_sha: str | None = None,
    prev_legacy_bytes: bytes | None = None,
    force_regression_reason: str | None = None,
    git_state: tuple[str, str, bool] | None = None,
) -> tuple[str, Path, Path, str | None, int]:
    anchor_dir = decl_path.parent if decl_path is not None else store.root
    if track_run and git_state is None:
        git_state = repository_state(anchor_dir)  # before anything is written
    raw_bytes = (canonical_json(payload) + "\n").encode("utf-8")
    audit_sha = store.put_bytes(raw_bytes)
    seg = validate_safe_store_segment(record_id, "record_id")
    history_file = store.root / "audits" / seg / f"{audit_sha}.json"
    full_record = dict(payload, audit_sha256=audit_sha)
    atomic_write_json(history_file, full_record)

    history_entries: list[dict[str, Any]] = []
    if prev_pointer is not None and isinstance(prev_pointer.get("history"), list):
        history_entries = [dict(h) for h in prev_pointer["history"] if isinstance(h, Mapping)]
    elif prev_audit is not None and prev_sha is not None:
        legacy_hist_file = store.root / "audits" / seg / f"{prev_sha}.json"
        if not legacy_hist_file.exists():
            if prev_legacy_bytes is not None:
                legacy_hist_file.parent.mkdir(parents=True, exist_ok=True)
                legacy_hist_file.write_bytes(prev_legacy_bytes)
            else:
                atomic_write_json(legacy_hist_file, dict(prev_audit))
        if not store.has(prev_sha):
            if (
                prev_legacy_bytes is not None
                and hashlib.sha256(prev_legacy_bytes).hexdigest() == prev_sha
            ):
                store.put_bytes(prev_legacy_bytes)
            else:
                canon_without_sha = (
                    canonical_json({k: v for k, v in prev_audit.items() if k != "audit_sha256"})
                    + "\n"
                ).encode("utf-8")
                if hashlib.sha256(canon_without_sha).hexdigest() == prev_sha:
                    store.put_bytes(canon_without_sha)
        p_checks, p_tiers, p_sub, p_cf, p_cc = _coverage_from_audit(prev_audit)
        history_entries.append(
            {
                "audit_sha256": prev_sha,
                "previous_audit_sha256": prev_audit.get("previous_audit_sha256"),
                "audit_path": f"audits/{seg}/{prev_sha}.json",
                "audited_at": prev_audit.get("audited_at"),
                "ok": bool(prev_audit.get("ok")),
                "exit_code": int(prev_audit.get("exit_code", 0)),
                "checks_run": sorted(p_checks),
                "tiers_checked": sorted(p_tiers),
                "subchecks_run": sorted(p_sub),
                "cells_checked": p_cc,
                "cell_filter": p_cf,
                "legacy": True,
            }
        )

    new_hist_entry: dict[str, Any] = {
        "audit_sha256": audit_sha,
        "previous_audit_sha256": prev_sha,
        "audit_path": f"audits/{seg}/{audit_sha}.json",
        "audited_at": payload.get("audited_at"),
        "ok": bool(payload.get("ok")),
        "exit_code": int(payload.get("exit_code", 0)),
        "checks_run": list(payload.get("checks_run") or ()),
        "tiers_checked": list(payload.get("tiers_checked") or ()),
        "subchecks_run": list(payload.get("subchecks_run") or ()),
        "cells_checked": payload.get("cells_checked"),
        "cell_filter": payload.get("cell_filter"),
    }
    if force_regression_reason is not None:
        new_hist_entry["force_regression_reason"] = force_regression_reason
    history_entries.append(new_hist_entry)

    pointer_file = store.root / "audits" / f"{seg}.json"
    pointer_payload: dict[str, Any] = {
        "schema_version": "parity_audit_pointer.v1",
        "record_id": record_id,
        "audit_sha256": audit_sha,
        "audit_path": str(history_file),
        "audit_relpath": f"audits/{seg}/{audit_sha}.json",
        "previous_audit_sha256": prev_sha,
        "ok": bool(payload.get("ok")),
        "exit_code": int(payload.get("exit_code", 0)),
        "declaration_sha256": payload.get("declaration_sha256"),
        "result_sha256": payload.get("result_sha256"),
        "checks_run": list(payload.get("checks_run") or ()),
        "tiers_checked": list(payload.get("tiers_checked") or ()),
        "subchecks_run": list(payload.get("subchecks_run") or ()),
        "cells_checked": payload.get("cells_checked"),
        "cell_filter": payload.get("cell_filter"),
        "audited_at": payload.get("audited_at"),
        "history_count": len(history_entries),
        "history": history_entries,
    }
    if force_regression_reason is not None:
        pointer_payload["force_regression_reason"] = force_regression_reason
    atomic_write_json(pointer_file, pointer_payload)

    with contextlib.suppress(Exception):
        register_anchor(
            cat_dir,
            str(history_file),
            audit_sha,
            "parity_audit",
            label=record_id,
            content_hash=audit_sha,
        )

    audit_run_id: str | None = None
    if track_run:
        assert git_state is not None
        git_hash, git_branch, git_dirty = git_state
        ws = resolve_workspace(anchor_dir)
        slug = ws.slug or "bathos"
        bth_toml = ws.fs_root / ".bth.toml"
        if bth_toml.is_file():
            try:
                cfg = tomllib.loads(bth_toml.read_text(encoding="utf-8"))
                slug = str(cfg.get("project", {}).get("slug") or slug)
            except Exception as exc:
                logger.debug("Could not read project slug from %s: %s", bth_toml, exc)
        exit_code = int(payload["exit_code"])
        run = Run(
            project_slug=slug,
            command=f"bth parity audit {target_arg}",
            argv=["bth", "parity", "audit", str(target_arg)],
            git_hash=git_hash,
            git_branch=git_branch,
            git_dirty=git_dirty,
            exit_code=exit_code,
            status="completed" if exit_code == 0 else "failed",
            outcome="pass" if exit_code == 0 else "fail",
            output_paths=[str(history_file), str(pointer_file)],
            metadata=json.dumps(
                {
                    "record_id": record_id,
                    "audit_sha256": audit_sha,
                    "previous_audit_sha256": prev_sha,
                    "breaks_count": len(payload["breaks"]),
                    "downgrades_count": len(payload["downgrades"]),
                },
                sort_keys=True,
            ),
            tags=["parity_audit", f"record:{record_id}"],
        )
        try:
            record_run(run, cat_dir, cwd=anchor_dir)
        except OSError as exc:
            raise OSError(
                f"{exc}. The audit record was already written: {history_file}. Make the log "
                "writable (the reason is named above), then run the same command again"
            ) from exc
        audit_run_id = run.id
    return audit_sha, history_file, pointer_file, audit_run_id, len(history_entries)


def _mapping_flag_enabled(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, Mapping):
        if "enabled" not in val:
            return True
        en = val.get("enabled")
        return isinstance(en, bool) and en
    return False


def _record_is_clean_room(
    declaration: Mapping[str, Any] | None,
    result_obj: Mapping[str, Any] | None,
) -> bool:
    """Return True iff the parity declaration or result explicitly declares ``clean_room``."""
    if isinstance(declaration, Mapping):
        from bathos.parity.provenance import _is_clean_room_decl

        if _is_clean_room_decl(declaration):
            return True
        if _mapping_flag_enabled(declaration.get("clean_room")):
            return True
        parity_sec = declaration.get("parity")
        if isinstance(parity_sec, Mapping) and _mapping_flag_enabled(parity_sec.get("clean_room")):
            return True
        if str(declaration.get("relationship", "")).strip() == "clean_room":
            return True
    return isinstance(result_obj, Mapping) and _mapping_flag_enabled(result_obj.get("clean_room"))


def _check_cleanroom_links(
    *,
    store: ParityStore,
    record_id: str,
    declaration: Mapping[str, Any] | None,
    result_obj: Mapping[str, Any] | None,
    breaks: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Verify WP24 deny-log and WP25 trace audit links when the record declares ``clean_room`` (WP29b)."""
    if not _record_is_clean_room(declaration, result_obj):
        return None

    from bathos.errors import CleanroomAuditError, CleanroomDenyLogError
    from bathos.parity.cleanroom_audit import (
        audit_currency,
        cleanroom_audit_path,
        load_cleanroom_audit,
    )
    from bathos.parity.cleanroom_policy import deny_log_path, read_deny_log

    log_path = deny_log_path(store)
    log_entries: list[dict[str, Any]] = []
    if not log_path.is_file():
        _add_break(
            breaks,
            "CLEANROOM_LOG_MISSING",
            f"Clean-room deny log missing at {log_path} for clean_room record {record_id!r}",
            path=str(log_path),
            artifact="deny_log",
        )
    else:
        try:
            all_entries = read_deny_log(store)
            log_entries = [
                e for e in all_entries if str(e.get("record_id", "")).strip() == record_id
            ]
            if not log_entries:
                _add_break(
                    breaks,
                    "CLEANROOM_LOG_MISSING",
                    f"Clean-room deny log {log_path} contains no entries for record {record_id!r}",
                    path=str(log_path),
                    artifact="deny_log",
                )
        except CleanroomDenyLogError as exc:
            _add_break(
                breaks,
                "CLEANROOM_LOG_MISSING",
                f"Clean-room deny log unreadable at {log_path}: {exc}",
                path=str(log_path),
                artifact="deny_log",
            )

    cr_audit_path = cleanroom_audit_path(store, record_id)
    cr_audit: dict[str, Any] | None = None
    if os.path.lexists(cr_audit_path) and cr_audit_path.is_symlink():
        _add_break(
            breaks,
            "SHA_MISMATCH:cleanroom_audit",
            f"Clean-room trace audit path {cr_audit_path} is a symlink (refused)",
            path=str(cr_audit_path),
        )
    elif not cr_audit_path.is_file():
        _add_break(
            breaks,
            "CLEANROOM_LOG_MISSING",
            f"Clean-room trace audit missing at {cr_audit_path} for clean_room record {record_id!r}",
            path=str(cr_audit_path),
            artifact="cleanroom_audit",
        )
    else:
        try:
            cr_audit = load_cleanroom_audit(store, record_id)
        except CleanroomAuditError as exc:
            _add_break(
                breaks,
                "SHA_MISMATCH:cleanroom_audit",
                f"Clean-room trace audit at {cr_audit_path} failed integrity verification: {exc}",
                path=str(cr_audit_path),
            )
        else:
            if not isinstance(cr_audit, Mapping) or cr_audit.get("record_id") != record_id:
                _add_break(
                    breaks,
                    "SHA_MISMATCH:cleanroom_audit",
                    f"Clean-room trace audit at {cr_audit_path} record_id mismatch for {record_id!r}",
                    path=str(cr_audit_path),
                )
            elif log_entries:
                logged_sids = {
                    str(e.get("session_id") or "").strip()
                    for e in log_entries
                    if str(e.get("session_id") or "").strip()
                }
                for sess in cr_audit.get("sessions") or ():
                    if not isinstance(sess, Mapping):
                        continue
                    role = str(sess.get("role") or "implementer").strip()
                    sid = str(sess.get("session_id") or "").strip()
                    if role == "implementer" and sid and sid not in logged_sids:
                        _add_break(
                            breaks,
                            "CLEANROOM_LOG_MISSING",
                            f"Clean-room deny log missing entries for audited session {sid!r} of {record_id!r}",
                            path=str(log_path),
                            artifact="deny_log",
                            session_id=sid,
                        )

    imp_sids: set[str] = {
        str(e.get("session_id") or "").strip()
        for e in log_entries
        if str(e.get("session_id") or "").strip()
    }
    if isinstance(cr_audit, Mapping):
        for sess in cr_audit.get("sessions") or ():
            if (
                isinstance(sess, Mapping)
                and str(sess.get("role") or "implementer").strip() == "implementer"
                and str(sess.get("session_id") or "").strip()
            ):
                imp_sids.add(str(sess["session_id"]).strip())
    stale_reasons: list[str] = []
    if cr_audit is not None:
        try:
            stale_reasons = audit_currency(store, cr_audit)
        except CleanroomAuditError as exc:
            stale_reasons = [f"the audit could not be checked against the store: {exc}"]
    current = cr_audit if isinstance(cr_audit, Mapping) and not stale_reasons else None
    return {
        "deny_log_path": str(log_path),
        "deny_log_entry_count": len(log_entries),
        "cleanroom_audit_path": str(cr_audit_path),
        "cleanroom_audit_sha256": (
            cr_audit.get("sha256") if isinstance(cr_audit, Mapping) else None
        ),
        "level_achieved": current.get("level_achieved") if current else None,
        "l3": current.get("l3") if current else None,
        "display_level": current.get("display_level") if current else None,
        "level_notices": list(current.get("level_notices") or ()) if current else [],
        "stale_level_achieved": (
            cr_audit.get("level_achieved") if stale_reasons and cr_audit else None
        ),
        "stale_reasons": stale_reasons,
        "implementer_sessions": sorted(imp_sids),
    }


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_negative_controls(
    *,
    store: ParityStore,
    cat_dir: Path,
    record_id: str,
    declaration: Mapping[str, Any] | None,
    result_obj: Mapping[str, Any] | None,
    breaks: list[dict[str, Any]],
) -> bool:
    """Verify active NC pointer files and pinned ``nc_run_ids_by_use`` / ``first_nc_run_ids_by_use``."""
    from bathos.parity.grader_kinds import _decode_nc_npz, _is_nc_snapshot_path, _nc_path

    safe_rid = validate_safe_store_segment(record_id, "record_id")
    nc_dir = store.root / "negative_controls" / safe_rid
    gi = result_obj.get("grade_inputs") if isinstance(result_obj, Mapping) else None
    gi_map = gi if isinstance(gi, Mapping) else {}
    nc_by_use = gi_map.get("nc_run_ids_by_use")
    first_nc_by_use = gi_map.get("first_nc_run_ids_by_use")

    has_expect_cells = False
    nc_ids_by_use: dict[str, list[str]] = {}
    if isinstance(declaration, Mapping):
        for u in declaration.get("use") or ():
            if not isinstance(u, Mapping):
                continue
            uid = str(u.get("id") or "").strip()
            nc_ids: list[str] = []
            neg = u.get("negative_control")
            if isinstance(neg, Mapping):
                if neg.get("expect_cells") is not None:
                    has_expect_cells = True
                if isinstance(neg.get("id"), str) and neg["id"].strip():
                    nc_ids.append(neg["id"].strip())
            negs = u.get("negative_controls")
            if isinstance(negs, list):
                for n in negs:
                    if isinstance(n, Mapping):
                        if n.get("expect_cells") is not None:
                            has_expect_cells = True
                        if isinstance(n.get("id"), str) and n["id"].strip():
                            nc_ids.append(n["id"].strip())
            if uid and nc_ids:
                nc_ids_by_use[uid] = nc_ids

    if (
        not nc_dir.is_dir()
        and not isinstance(nc_by_use, Mapping)
        and not isinstance(first_nc_by_use, Mapping)
        and not has_expect_cells
    ):
        return False

    referenced_rids: set[str] = set()

    def _verify_nc_pair(
        json_p: Path, npz_p: Path, *, expected_rid: str | None = None
    ) -> str | None:
        if not json_p.is_file():
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence JSON missing at {json_p}",
                path=str(json_p),
            )
            return None
        try:
            payload = json.loads(json_p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence JSON unreadable at {json_p}: {exc}",
                path=str(json_p),
            )
            return None
        if not isinstance(payload, Mapping):
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence JSON at {json_p} must be an object",
                path=str(json_p),
            )
            return None
        rid_found = str(payload.get("nc_run_id") or payload.get("run_id") or "").strip()
        if not rid_found:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence JSON at {json_p} missing nc_run_id/run_id",
                path=str(json_p),
            )
            return None
        if expected_rid is not None and rid_found != expected_rid:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence at {json_p} has nc_run_id={rid_found!r}, expected {expected_rid!r}",
                path=str(json_p),
                run_id=rid_found,
            )
            return rid_found

        def _fail(message: str, path: Path) -> str:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"{message}. Restore the file from a copy of the store, or record the control "
                "again from a new finished run and regrade",
                path=str(path),
                run_id=rid_found,
            )
            return rid_found

        # From 0.24.0 a control is written twice: the active file of its use and an immutable
        # snapshot named after its run. Earlier payloads carry no nc_run_id and have no snapshot.
        copies: list[tuple[Path, Path]] = []
        if payload.get("nc_run_id"):
            try:
                uid = str(payload.get("use_id") or "")
                nc_id = payload.get("nc_id")
                active = _nc_path(store, record_id, uid, nc_id=nc_id)
                snapshot = _nc_path(store, record_id, uid, nc_id=nc_id, nc_run_id=rid_found)
            except ValueError as exc:
                return _fail(f"Negative control evidence JSON names an unsafe path: {exc}", json_p)
            if not snapshot[0].is_file():
                return _fail(f"Negative control snapshot missing at {snapshot[0]}", snapshot[0])
            if not active[0].is_file():
                return _fail(f"Negative control evidence JSON missing at {active[0]}", active[0])
            try:
                active_obj = json.loads(active[0].read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                active_obj = None
            # A control recorded again under a new run legitimately replaces the active file.
            if (
                not isinstance(active_obj, Mapping)
                or str(active_obj.get("nc_run_id") or "") == rid_found
            ):
                copies.append((active[0], snapshot[0]))
                if payload.get("has_npz"):
                    copies.append((active[1], snapshot[1]))
        for first, second in copies:
            for side in (first, second):
                if not side.is_file():
                    return _fail(f"Negative control evidence arrays missing at {side}", side)
            if _file_sha256(first) != _file_sha256(second):
                return _fail(
                    f"Negative control evidence at {first} and its snapshot {second} differ "
                    "(sha256): one of them was changed after the control was recorded",
                    first,
                )

        # A --per-input control writes no arrays: its results are in the JSON compared above.
        if payload.get("has_npz") is False:
            specs = payload.get("cell_specs") or ()
            if not payload.get("per_input") and not any(
                isinstance(cs, Mapping) and cs.get("per_input") for cs in specs
            ):
                return _fail(
                    f"Negative control evidence at {json_p} holds neither arrays nor per-input "
                    "results",
                    json_p,
                )
            return rid_found
        if not npz_p.is_file():
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence arrays missing at {npz_p}",
                path=str(npz_p),
                run_id=rid_found,
            )
            return rid_found
        try:
            decoded_nc = _decode_nc_npz(npz_p)
        except Exception as exc:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"Negative control evidence arrays unreadable at {npz_p}: {exc}",
                path=str(npz_p),
                run_id=rid_found,
            )
        else:
            if decoded_nc is None:
                _add_break(
                    breaks,
                    "NC_EVIDENCE_UNVERIFIED",
                    f"Negative control evidence arrays corrupt or truncated at {npz_p}",
                    path=str(npz_p),
                    run_id=rid_found,
                )
        return rid_found

    if nc_dir.is_dir():
        for jp in sorted(nc_dir.glob("*.json")):
            if jp.name.startswith("."):
                continue
            try:
                raw_pl = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raw_pl = None
            if isinstance(raw_pl, Mapping) and _is_nc_snapshot_path(jp, raw_pl):
                continue
            npz_p = jp.with_suffix(".arrays.npz")
            rid_f = _verify_nc_pair(jp, npz_p)
            if rid_f:
                referenced_rids.add(rid_f)

    for map_key, raw_map in (
        ("nc_run_ids_by_use", nc_by_use),
        ("first_nc_run_ids_by_use", first_nc_by_use),
    ):
        if raw_map is None:
            continue
        if not isinstance(raw_map, Mapping):
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"grade_inputs.{map_key} must be a mapping",
            )
            continue
        for uid, rids in sorted(raw_map.items()):
            if not isinstance(rids, Sequence) or isinstance(rids, (str, bytes)):
                _add_break(
                    breaks,
                    "NC_EVIDENCE_UNVERIFIED",
                    f"grade_inputs.{map_key}[{uid!r}] must be a list of run IDs",
                )
                continue
            nc_ids = nc_ids_by_use.get(str(uid), [])
            for idx, raw_rid in enumerate(rids):
                nc_rid = str(raw_rid or "").strip()
                if not nc_rid:
                    _add_break(
                        breaks,
                        "NC_EVIDENCE_UNVERIFIED",
                        f"grade_inputs.{map_key}[{uid!r}] contains empty nc_run_id",
                    )
                    continue
                nc_id = (
                    nc_ids[idx] if idx < len(nc_ids) else (nc_ids[0] if len(nc_ids) == 1 else None)
                )
                try:
                    snap_j, snap_npz = _nc_path(
                        store, record_id, str(uid), nc_id=nc_id, nc_run_id=nc_rid
                    )
                    if not snap_j.is_file():
                        act_j, act_npz = _nc_path(store, record_id, str(uid), nc_id=nc_id)
                        if act_j.is_file():
                            snap_j, snap_npz = act_j, act_npz
                except ValueError as exc:
                    _add_break(
                        breaks,
                        "NC_EVIDENCE_UNVERIFIED",
                        f"Unsafe NC pointer in grade_inputs.{map_key}[{uid!r}]: {exc}",
                    )
                    continue
                found_rid = _verify_nc_pair(snap_j, snap_npz, expected_rid=nc_rid)
                if found_rid:
                    referenced_rids.add(found_rid)

    if PINS_FIELD in gi_map and pins_problem(gi_map[PINS_FIELD]) is None:
        replaced: list[NewerControl] = []
        for line in control_problems(store.root, record_id, gi_map, replaced):
            _add_break(breaks, "NC_EVIDENCE_UNVERIFIED", f"{line}. {CONTROL_ADVICE}")
        for control in replaced:
            _add_break(
                breaks,
                "NC_EVIDENCE_UNVERIFIED",
                f"the result was graded before the negative control {control}: grade again",
            )

    if referenced_rids and cat_dir.is_dir():
        runs_map = _load_runs_by_id(cat_dir, sorted(referenced_rids))
        standalone_runs, _ = _load_standalone_runs(store, record_id=record_id)
        for rid in sorted(referenced_rids):
            r_obj = runs_map.get(rid) or standalone_runs.get(rid)
            if r_obj is None:
                _add_break(
                    breaks,
                    "NC_EVIDENCE_UNVERIFIED",
                    f"Negative control run {rid!r} missing from catalog {cat_dir}",
                    run_id=rid,
                )
            elif getattr(r_obj, "status", None) != "completed":
                _add_break(
                    breaks,
                    "NC_EVIDENCE_UNVERIFIED",
                    f"Negative control run {rid!r} has non-terminal status {getattr(r_obj, 'status', None)!r}",
                    run_id=rid,
                )
    return True


def _check_discrepancies_and_attributions(
    *,
    store: ParityStore,
    record_id: str,
    declaration: Mapping[str, Any] | None,
    decl_path: Path | None,
    result_obj: Mapping[str, Any] | None,
    cleanroom_links: Mapping[str, Any] | None,
    breaks: list[dict[str, Any]],
    cat_dir: Path | None = None,
) -> bool:
    """Verify discrepancy/judgement integrity, Stage-A/B ledger chains, and clean-room redaction (#4128)."""
    from bathos.parity.discrepancy import (
        DiscrepancyError,
        attribution_entry_sha256,
        discover_discrepancies_path,
        discrepancy_entry_sha256,
        find_linked_attributions,
        hypothesis_sha256,
        load_discrepancies,
        parse_discrepancies_toml,
        redact_discrepancies_for_implementer,
    )
    from bathos.parity.judgement import (
        JudgementError,
        validate_recorded_judgement_without_actor_check,
    )
    from bathos.parity.schema import is_sha256_hex

    gi = result_obj.get("grade_inputs") if isinstance(result_obj, Mapping) else None
    gi_map = gi if isinstance(gi, Mapping) else {}
    raw_disc_sha = gi_map.get("discrepancies_sha256")
    raw_reg_disc_sha = gi_map.get("registered_discrepancies_sha256")
    l_mark = str(gi_map.get("ledger_high_water_mark") or "").strip() or None
    j_mark = str(gi_map.get("judgement_high_water_mark") or "").strip() or None

    gates = result_obj.get("gates") if isinstance(result_obj, Mapping) else ()
    g21_active = isinstance(gates, Sequence) and any(
        isinstance(g, Mapping) and g.get("code") == "G21" and g.get("stage") != "not_active"
        for g in gates
    )
    disk_disc_path = discover_discrepancies_path(decl_path) if decl_path is not None else None
    has_any_disc = bool(raw_disc_sha or raw_reg_disc_sha or disk_disc_path is not None)
    if not has_any_disc and not g21_active:
        return False

    discrepancy_doc: dict[str, Any] | None = None
    for sha_key, raw_sha in (
        ("discrepancies_sha256", raw_disc_sha),
        ("registered_discrepancies_sha256", raw_reg_disc_sha),
    ):
        if raw_sha is None:
            continue
        if not isinstance(raw_sha, str) or not is_sha256_hex(raw_sha.strip().lower()):
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"grade_inputs.{sha_key} has invalid SHA-256 {raw_sha!r}",
            )
            continue
        norm_sha = raw_sha.strip().lower()
        if not store.has(norm_sha):
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Missing CAS blob for grade_inputs.{sha_key} ({norm_sha})",
            )
            continue
        try:
            parsed = parse_discrepancies_toml(store.get_bytes(norm_sha))
        except DiscrepancyError as exc:
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Unparseable CAS discrepancies blob for grade_inputs.{sha_key}: {exc}",
            )
            continue
        if sha_key == "discrepancies_sha256" and discrepancy_doc is None:
            discrepancy_doc = parsed

    if discrepancy_doc is None and disk_disc_path is not None:
        try:
            _, discrepancy_doc = load_discrepancies(disk_disc_path)
        except DiscrepancyError as exc:
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Unparseable discrepancies file {disk_disc_path}: {exc}",
                path=str(disk_disc_path),
            )
            return True

    if discrepancy_doc is None:
        return bool(raw_disc_sha or raw_reg_disc_sha)

    entries = discrepancy_doc.get("discrepancy") or ()
    has_attr = bool(discrepancy_doc.get("attribution"))
    if not entries and not has_attr:
        return bool(raw_disc_sha or raw_reg_disc_sha)

    try:
        ledger_entries = read_entries(store.root)
    except ParityLedgerError:
        ledger_entries = []

    disc_ledger_by_eid: dict[str, tuple[ParityLedgerEntry, dict[str, Any]]] = {}
    attr_ledger_by_did: dict[str, list[dict[str, Any]]] = {}
    for le in ledger_entries:
        if le.record_id != record_id:
            continue
        if l_mark is not None and le.entry_id > l_mark:
            continue
        try:
            pl = json.loads(le.payload)
        except (ValueError, TypeError):
            pl = {}
        if not isinstance(pl, dict):
            pl = {}
        if le.kind == KIND_DISCREPANCY:
            disc_ledger_by_eid[le.entry_id] = (le, pl)
        elif le.kind == KIND_ATTRIBUTION:
            did_pl = str(pl.get("discrepancy_id", "")).strip()
            if did_pl:
                attr_ledger_by_did.setdefault(did_pl, []).append(pl)

    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        did = str(entry.get("id", "")).strip()
        kind = str(entry.get("kind", "")).strip()
        jid = str(entry.get("judgement_id", "")).strip()
        if jid:
            try:
                validate_recorded_judgement_without_actor_check(
                    store.root,
                    jid,
                    "resolve_discrepancy",
                    up_to=j_mark,
                )
            except JudgementError as exc:
                _add_break(
                    breaks,
                    "DISCREPANCY_JUDGEMENT_INVALID",
                    f"Discrepancy {did!r} judgement_id {jid!r} failed validation: {exc}",
                    discrepancy_id=did,
                    judgement_id=jid,
                )
        elif kind == "policy_difference":
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Discrepancy {did!r} has kind='policy_difference' without required judgement_id",
                discrepancy_id=did,
            )

        created_id = str(entry.get("created", "")).strip()
        pb = str(entry.get("prediction_basis", "")).strip()
        if created_id:
            rec_pair = disc_ledger_by_eid.get(created_id)
            if rec_pair is None or str(rec_pair[1].get("discrepancy_id", "")) != did:
                _add_break(
                    breaks,
                    "DISCREPANCY_JUDGEMENT_INVALID",
                    f"Discrepancy {did!r} created={created_id!r} missing from KIND_DISCREPANCY ledger",
                    discrepancy_id=did,
                )
                continue
            le, pl = rec_pair
            frozen_pb = str(pl.get("prediction_basis") or pb or "").strip()
            if frozen_pb == "pre_ablation":
                linked_attrs = find_linked_attributions(discrepancy_doc, did)
                raw_pcells = pl.get("resolved_predicted_cell_ids") or ()
                frozen_pcells = (
                    [str(c) for c in raw_pcells]
                    if isinstance(raw_pcells, Sequence) and not isinstance(raw_pcells, (str, bytes))
                    else []
                )
                cur_hyp = hypothesis_sha256(
                    entry,
                    resolved_predicted_cell_ids=frozen_pcells,
                    linked_attributions=linked_attrs,
                )
                if cur_hyp != str(pl.get("hypothesis_sha256", "")):
                    _add_break(
                        breaks,
                        "DISCREPANCY_JUDGEMENT_INVALID",
                        f"Discrepancy {did!r} hypothesis_sha256 diverged from Stage-A freeze {created_id!r}",
                        discrepancy_id=did,
                    )
                cur_entry_sha = discrepancy_entry_sha256(entry)
                has_stage_b = bool(
                    entry.get("our_test_run_id")
                    or entry.get("reproduction_run_id")
                    or entry.get("effect")
                    or any(
                        isinstance(arm, Mapping) and bool(arm.get("run_id"))
                        for attr in linked_attrs
                        for arm in (attr.get("arms") or ())
                    )
                    or (pl.get("entry_sha256") and cur_entry_sha != pl.get("entry_sha256"))
                )
                if has_stage_b:
                    attr_pls = attr_ledger_by_did.get(did, [])
                    exp_attr_sha = attribution_entry_sha256(entry, linked_attrs)
                    if not attr_pls or (
                        str(attr_pls[-1].get("hypothesis_sha256", ""))
                        != str(pl.get("hypothesis_sha256", ""))
                        or str(attr_pls[-1].get("entry_sha256", "")) != cur_entry_sha
                        or str(attr_pls[-1].get("attribution_sha256", "")) != exp_attr_sha
                    ):
                        _add_break(
                            breaks,
                            "DISCREPANCY_JUDGEMENT_INVALID",
                            f"Discrepancy {did!r} Stage-B KIND_ATTRIBUTION ledger entry missing or mismatched",
                            discrepancy_id=did,
                        )
            elif frozen_pb in ("pre_results", "post_hoc"):
                cur_entry_sha = discrepancy_entry_sha256(entry)
                if cur_entry_sha != le.declaration_sha256 or (
                    pl.get("entry_sha256") and cur_entry_sha != str(pl.get("entry_sha256"))
                ):
                    _add_break(
                        breaks,
                        "DISCREPANCY_JUDGEMENT_INVALID",
                        f"Discrepancy {did!r} entry_sha256 diverged from KIND_DISCREPANCY freeze {created_id!r}",
                        discrepancy_id=did,
                    )

        if "known_from" in entry and entry["known_from"] is not None:
            from bathos.parity.g21 import verify_known_code_defect_from_other_record

            kf_check = verify_known_code_defect_from_other_record(
                entry=entry,
                record_id=record_id,
                ledger_entries=ledger_entries,
                store=store,
                ledger_high_water_mark=l_mark,
            )
            if not kf_check["ok"]:
                _add_break(
                    breaks,
                    "DISCREPANCY_JUDGEMENT_INVALID",
                    f"Discrepancy {did!r} known_from verification failed: {kf_check['reason']}",
                    discrepancy_id=did,
                )

    if _record_is_clean_room(declaration, result_obj):
        try:
            view = redact_discrepancies_for_implementer(
                discrepancy_doc,
                references=(
                    declaration.get("reference") or () if isinstance(declaration, Mapping) else ()
                ),
            )
        except DiscrepancyError as exc:
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Clean-room discrepancy redaction leak detected: {exc}",
            )
        else:
            if isinstance(cleanroom_links, Mapping):
                l3 = cleanroom_links.get("l3")
                if isinstance(l3, Mapping):
                    expected_impl_sha = l3.get("implementer_view_sha256")
                    if (
                        isinstance(expected_impl_sha, str)
                        and expected_impl_sha.strip()
                        and expected_impl_sha.strip() != view.implementer_view_sha256
                    ):
                        _add_break(
                            breaks,
                            "DISCREPANCY_JUDGEMENT_INVALID",
                            f"Clean-room implementer_view_sha256 {expected_impl_sha!r} != {view.implementer_view_sha256!r}",
                        )

    if has_attr:
        from bathos.parity.attribution import AttributionError, load_ablation_evidence_for_record

        try:
            ab_manifests = load_ablation_evidence_for_record(store, record_id)
        except AttributionError as exc:
            _add_break(
                breaks,
                "DISCREPANCY_JUDGEMENT_INVALID",
                f"Ablation evidence tampered or missing for record {record_id!r}: {exc}",
            )
            ab_manifests = {}
        arm_run_ids: list[str] = []
        for attr_s in discrepancy_doc.get("attribution") or ():
            if not isinstance(attr_s, Mapping):
                continue
            for arm in attr_s.get("arms") or ():
                if not isinstance(arm, Mapping):
                    continue
                aid = str(arm.get("id") or "").strip()
                if aid == "baseline":
                    continue
                rid = str(arm.get("run_id") or "").strip()
                if rid and rid not in arm_run_ids:
                    arm_run_ids.append(rid)
        arm_runs_by_id = (
            _load_runs_by_id(cat_dir, arm_run_ids) if (cat_dir is not None and arm_run_ids) else {}
        )
        imp_sessions = (
            {
                str(s).strip()
                for s in (cleanroom_links.get("implementer_sessions") or ())
                if str(s).strip()
            }
            if isinstance(cleanroom_links, Mapping)
            else set()
        )
        for attr_s in discrepancy_doc.get("attribution") or ():
            if not isinstance(attr_s, Mapping):
                continue
            sid = str(attr_s.get("id") or "").strip()
            for arm in attr_s.get("arms") or ():
                if not isinstance(arm, Mapping):
                    continue
                aid = str(arm.get("id") or "").strip()
                if aid == "baseline":
                    continue
                rid = str(arm.get("run_id") or "").strip()
                if not rid or not any(a == aid and r == rid for (a, _c, r) in ab_manifests):
                    _add_break(
                        breaks,
                        "DISCREPANCY_JUDGEMENT_INVALID",
                        f"Attribution suite {sid!r} arm {aid!r} (run_id={rid!r}) missing ablations/ manifest",
                    )
                    continue
                if cat_dir is not None:
                    r_obj = arm_runs_by_id.get(rid)
                    if r_obj is None or getattr(r_obj, "status", None) != "completed":
                        _add_break(
                            breaks,
                            "DISCREPANCY_JUDGEMENT_INVALID",
                            f"Attribution suite {sid!r} arm {aid!r} run {rid!r} missing or non-completed in catalog",
                            run_id=rid,
                        )
                        continue
                    if imp_sessions:
                        raw_meta = getattr(r_obj, "metadata", None)
                        meta_d: dict[str, Any] = {}
                        if isinstance(raw_meta, Mapping):
                            meta_d = dict(raw_meta)
                        elif isinstance(raw_meta, str) and raw_meta.strip():
                            with contextlib.suppress(ValueError, TypeError):
                                loaded_m = json.loads(raw_meta)
                                if isinstance(loaded_m, Mapping):
                                    meta_d = dict(loaded_m)
                        raw_actor = meta_d.get("actor")
                        actor_m: Mapping[str, Any] = (
                            raw_actor if isinstance(raw_actor, Mapping) else {}
                        )
                        arm_sess = str(
                            getattr(r_obj, "agent_session", None)
                            or meta_d.get("session_id")
                            or actor_m.get("session_id")
                            or ""
                        ).strip()
                        if arm_sess and arm_sess in imp_sessions:
                            _add_break(
                                breaks,
                                "DISCREPANCY_JUDGEMENT_INVALID",
                                f"Attribution suite {sid!r} arm {aid!r} run {rid!r} executed in clean-room implementer session {arm_sess!r}",
                                run_id=rid,
                                session_id=arm_sess,
                            )

    return True


def audit_parity_record(
    target: str | Path,
    *,
    cell: str | None = None,
    decl_path: Path | str | None = None,
    result_path: Path | str | None = None,
    result_paths: Sequence[Path | str] | None = None,
    report_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    start_dir: Path | None = None,
    known_dispatch_ids: Collection[str] | None = None,
    track_run: bool = True,
    force_regression_reason: str | None = None,
    git_state: tuple[str, str, bool] | None = None,
    _require_catalog_exists: bool | None = None,
) -> dict[str, Any]:
    """Audit a single parity record's provenance links and T0-T3 tier chain (WP29a).

    *git_state* is `repository_state` from before the caller wrote its own files.
    """
    norm_force_reason: str | None = None
    if force_regression_reason is not None:
        if not isinstance(force_regression_reason, str) or not force_regression_reason.strip():
            raise AuditUsageError("force_regression_reason must be a non-empty string")
        norm_force_reason = force_regression_reason.strip()

    store, record_id, result_obj, resolved_res_p, resolved_decl_p, resolved_rep_p = (
        _resolve_audit_inputs(
            target,
            parity_store=parity_store,
            decl_path=decl_path,
            result_path=result_path,
            result_paths=result_paths,
            report_path=report_path,
            start_dir=start_dir,
        )
    )
    if catalog_dir is not None and not str(catalog_dir).strip():
        raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
    cat_dir = _resolve_catalog_dir(catalog_dir)
    require_cat = (
        (catalog_dir is not None) if _require_catalog_exists is None else _require_catalog_exists
    )
    if require_cat and not cat_dir.is_dir():
        raise AuditUsageError(f"Catalog directory not found: {cat_dir}")

    norm_cell_filter = cell.strip() if isinstance(cell, str) and cell.strip() else None

    breaks: list[dict[str, Any]] = []
    downgrades: list[dict[str, Any]] = []

    declaration, decl_sha, decl_entries, matched_entry = _check_declaration_and_ledger(
        store=store,
        cat_dir=cat_dir,
        record_id=record_id,
        decl_path=resolved_decl_p,
        result_obj=result_obj,
        breaks=breaks,
    )

    inputs = (result_obj or {}).get("grade_inputs") or {}
    graded_key = (inputs.get("order_check") or {}).get("store_key")
    with recorded_store_key(graded_key):  # an imported result orders as its grade did
        superseded_runs_info = _check_runs_env_inputs_and_order(
            store=store,
            cat_dir=cat_dir,
            record_id=record_id,
            declaration=declaration,
            decl_sha=decl_sha,
            matched_entry=matched_entry,
            result_obj=result_obj,
            cell_filter=norm_cell_filter,
            breaks=breaks,
            decl_path=resolved_decl_p,
            result_path=resolved_res_p,
            start_dir=start_dir,
        )

    project_root = (
        resolve_workspace(resolved_decl_p.parent).fs_root if resolved_decl_p is not None else None
    )
    _check_judgements_actors_and_transcripts(
        store=store,
        declaration=declaration,
        project_root=project_root,
        known_dispatch_ids=known_dispatch_ids,
        breaks=breaks,
        downgrades=downgrades,
    )

    _check_amendments_and_registry(
        store=store,
        declaration=declaration,
        decl_entries=decl_entries,
        result_obj=result_obj,
        breaks=breaks,
    )

    absent_count = _check_tier_chain(
        store=store,
        report_path=resolved_rep_p,
        result_path=resolved_res_p,
        breaks=breaks,
        downgrades=downgrades,
    )

    cleanroom_links = _check_cleanroom_links(
        store=store,
        record_id=record_id,
        declaration=declaration,
        result_obj=result_obj,
        breaks=breaks,
    )

    nc_checked = _check_negative_controls(
        store=store,
        cat_dir=cat_dir,
        record_id=record_id,
        declaration=declaration,
        result_obj=result_obj,
        breaks=breaks,
    )

    if PINS_FIELD in inputs:
        if bad_pins := pins_problem(inputs[PINS_FIELD]):
            _add_break(breaks, "NC_EVIDENCE_UNVERIFIED", f"{resolved_res_p}: {bad_pins}")
        else:
            for line in receipt_problems(store.root, record_id, inputs):
                _add_break(breaks, "INPUT_SHA_MISMATCH", f"{line}. {RECEIPT_ADVICE}")
    not_checked = not_pinned_lines(result_obj or {})

    disc_checked = _check_discrepancies_and_attributions(
        store=store,
        record_id=record_id,
        declaration=declaration,
        decl_path=resolved_decl_p,
        result_obj=result_obj,
        cleanroom_links=cleanroom_links,
        breaks=breaks,
        cat_dir=cat_dir,
    )

    tier_chain_checked = resolved_rep_p is not None and resolved_rep_p.is_file()
    checks_run_set = {"declaration_ledger", "runs_env_inputs", "amendments_registry"}
    subchecks_set = {
        "declaration_ledger_chain",
        "runs_terminal_and_order",
        "env_blobs",
        "input_shas",
        "amendments",
    }
    if result_obj is not None:
        checks_run_set.add("result_file")
        subchecks_set.add("result_payload")
    if declaration is not None:
        checks_run_set.add("judgements_actors")
        subchecks_set.update({"judgement_chain", "actors", "transcripts"})
        if isinstance(declaration.get("registry"), Mapping):
            subchecks_set.add("registry_drift")
    if resolved_decl_p is not None:
        subchecks_set.add("declaration_toml")
    if tier_chain_checked:
        checks_run_set.add("tier_chain")
        subchecks_set.update({"tier_t0_t1_t2", "tier_t3"})
        tiers_checked = ["T0", "T1", "T2", "T3"]
    else:
        tiers_checked = []
    if cleanroom_links is not None:
        checks_run_set.add("cleanroom_links")
        subchecks_set.update({"cleanroom_deny_log", "cleanroom_l3_audit"})
    if nc_checked:
        subchecks_set.add("nc_evidence")
    if disc_checked:
        subchecks_set.add("discrepancies_judgements")

    checks_run = sorted(checks_run_set)
    subchecks_run = sorted(subchecks_set)
    raw_cells = result_obj.get("cells") if isinstance(result_obj, Mapping) else None
    if isinstance(raw_cells, list):
        cells_checked = sum(
            1
            for c in raw_cells
            if isinstance(c, Mapping)
            and (norm_cell_filter is None or str(c.get("cell_id", "")) == norm_cell_filter)
        )
    else:
        cells_checked = 0

    prev_pointer, prev_audit, prev_sha, prev_legacy_bytes = _load_existing_audit_pointer(
        store, record_id
    )
    regression_details = _check_pointer_regression(
        prev_audit_obj=prev_audit,
        checks_run=checks_run,
        tiers_checked=tiers_checked,
        subchecks_run=subchecks_run,
        cell_filter=norm_cell_filter,
        cells_checked=cells_checked,
        force_regression_reason=norm_force_reason,
    )

    ok = len(breaks) == 0
    exit_code = 0 if ok else 1
    result_sha = (
        hashlib.sha256(resolved_res_p.read_bytes()).hexdigest()
        if resolved_res_p is not None and resolved_res_p.is_file()
        else None
    )
    audit_payload: dict[str, Any] = {
        "schema_version": "parity_audit_record.v1",
        "ok": ok,
        "exit_code": exit_code,
        "store_root": str(store.root),
        "record_id": record_id,
        "declaration_sha256": decl_sha,
        "result_sha256": result_sha,
        "cell_filter": norm_cell_filter,
        "cells_checked": cells_checked,
        "checks_run": checks_run,
        "tiers_checked": tiers_checked,
        "subchecks_run": subchecks_run,
        "previous_audit_sha256": prev_sha,
        "breaks": breaks,
        "downgrades": downgrades,
        "superseded_runs": superseded_runs_info,
        "superseded_runs_count": len(superseded_runs_info),
        "absent_member_count": absent_count,
        **({"not_checked": not_checked} if not_checked else {}),
        **({"cleanroom_links": cleanroom_links} if cleanroom_links is not None else {}),
        **(
            {
                "force_regression_reason": norm_force_reason,
                "regressed_from_audit_sha256": prev_sha,
                **(
                    {"regression_details": regression_details}
                    if regression_details is not None
                    else {}
                ),
            }
            if norm_force_reason is not None
            else {}
        ),
        "audited_at": datetime.now(UTC).isoformat(),
    }

    audit_sha, history_file, pointer_file, audit_run_id, history_count = _anchor_audit_record(
        store=store,
        cat_dir=cat_dir,
        record_id=record_id,
        payload=audit_payload,
        decl_path=resolved_decl_p,
        track_run=track_run,
        target_arg=str(target),
        prev_pointer=prev_pointer,
        prev_audit=prev_audit,
        prev_sha=prev_sha,
        prev_legacy_bytes=prev_legacy_bytes,
        force_regression_reason=norm_force_reason,
        git_state=git_state,
    )
    audit_payload["audit_sha256"] = audit_sha
    audit_payload["audit_path"] = str(history_file)
    audit_payload["audit_pointer_path"] = str(pointer_file)
    audit_payload["audit_run_id"] = audit_run_id
    audit_payload["history_count"] = history_count
    return audit_payload
