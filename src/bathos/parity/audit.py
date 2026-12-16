"""Whole-store parity audit and one-shot ledger backfill (WP02 #6832, #3693, #3695, #3699)."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.errors import AuditUsageError
from bathos.parity.declare import ParityDeclareError
from bathos.parity.grader import _count_prior_records_on_pair
from bathos.parity.judgement import judgement_root, verify_judgement_chain
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    ParityLedgerError,
    _entry_path,
    _index_path,
    _listed_ids,
    _read_entry_file,
    append_entry,
    check_index_against_scan,
    ledger_lock,
    pair_identity_key,
    pair_key_string,
    refresh_index,
    verify_chain,
)
from bathos.parity.store import ParityStore, require_parity_store, validate_safe_store_segment


@dataclass(frozen=True)
class BackfillResult:
    """Result of one-shot :func:`backfill_parity_ledger`."""

    store_root: Path
    entries_appended: int
    records_backfilled: int
    entry_ids: tuple[str, ...]
    high_water_mark: str | None
    high_water_hash: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of the backfill run."""
        return {
            "ok": True,
            "store_root": str(self.store_root),
            "entries_appended": self.entries_appended,
            "records_backfilled": self.records_backfilled,
            "entry_ids": list(self.entry_ids),
            "high_water_mark": self.high_water_mark,
            "high_water_hash": self.high_water_hash,
        }


def _parse_declared_timestamp(raw: Any, *, fallback_path: Path) -> float:
    """Return UTC epoch seconds for ``declared_at``, falling back to ``fallback_path`` mtime."""
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.timestamp()
        except ValueError:
            pass
    return fallback_path.stat().st_mtime


def _read_tail_info(ledger_root: Path, entries_checked: int) -> dict[str, Any]:
    """Read tail id and hash from an already-verified ledger directory."""
    ids = _listed_ids(ledger_root)
    if not ids:
        return {"entry_id": None, "entry_hash": None, "entries_checked": entries_checked}
    tail_id = ids[-1]
    tail_entry = _read_entry_file(_entry_path(ledger_root, tail_id))
    return {
        "entry_id": tail_id,
        "entry_hash": tail_entry.entry_hash,
        "entries_checked": entries_checked,
    }


def _check_external_anchor_chain(
    *,
    ledger_root: Path,
    chain_label: str,
    mark: str,
    expected_hash: str | None,
    source_path: Path,
    findings: list[dict[str, Any]],
) -> None:
    """Verify that *ledger_root* reaches *mark* and matches *expected_hash* if recorded."""
    try:
        live_ids = _listed_ids(ledger_root)
    except ParityLedgerError as exc:
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_unreadable",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} records {chain_label} mark {mark}, "
                    f"but {chain_label} ledger could not be listed: {exc}"
                ),
            }
        )
        return

    if not live_ids:
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_missing",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} records {chain_label} mark {mark}, "
                    f"but the live {chain_label} ledger is missing or empty"
                ),
            }
        )
        return

    live_tail = live_ids[-1]
    if live_tail < mark:
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_truncated",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} records {chain_label} mark {mark}, "
                    f"but live {chain_label} tail is shorter ({live_tail})"
                ),
            }
        )
        return

    entry_file = _entry_path(ledger_root, mark)
    if not entry_file.is_file():
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_entry_missing",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} references missing {chain_label} entry {mark}"
                ),
            }
        )
        return

    try:
        entry = _read_entry_file(entry_file)
    except Exception as exc:  # noqa: BLE001 - corrupt entry must be reported
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_entry_unreadable",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} entry {mark} in {chain_label} ledger is unreadable: {exc}"
                ),
            }
        )
        return

    if expected_hash is not None and entry.entry_hash != expected_hash:
        findings.append(
            {
                "check": "external_anchors",
                "severity": "error",
                "code": f"external_anchor_{chain_label}_hash_mismatch",
                "entry_id": mark,
                "path": str(source_path),
                "message": (
                    f"External anchor {source_path} hash mismatch at {chain_label} entry {mark}: "
                    f"expected {expected_hash}, got {entry.entry_hash}"
                ),
            }
        )


def _extract_anchor_blocks(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    blocks: list[Mapping[str, Any]] = [data]
    gi = data.get("grade_inputs")
    if isinstance(gi, Mapping):
        blocks.append(gi)
    res = data.get("result")
    if isinstance(res, Mapping):
        res_gi = res.get("grade_inputs")
        if isinstance(res_gi, Mapping):
            blocks.append(res_gi)
    return blocks


def _audit_declaration_blobs(store: ParityStore, findings: list[dict[str, Any]]) -> int:
    """Verify every declaration metadata file and blob under ``<store>/declarations/``."""
    decl_root = store.root / "declarations"
    if not decl_root.is_dir():
        return 0
    blobs_checked = 0
    for rec_dir in sorted(decl_root.iterdir(), key=lambda p: p.name):
        if not rec_dir.is_dir():
            continue
        try:
            record_id = validate_safe_store_segment(rec_dir.name, "record_id")
        except ValueError as exc:
            findings.append(
                {
                    "check": "declaration_blobs",
                    "severity": "error",
                    "code": "declaration_record_id_invalid",
                    "record_id": rec_dir.name,
                    "path": str(rec_dir),
                    "message": str(exc),
                }
            )
            continue

        for jf in sorted(rec_dir.glob("*.json")):
            blobs_checked += 1
            try:
                meta = json.loads(jf.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_metadata_corrupt",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": f"Failed to read declaration metadata {jf}: {exc}",
                    }
                )
                continue
            if not isinstance(meta, Mapping):
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_metadata_invalid",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": f"Declaration metadata {jf} must be a JSON object",
                    }
                )
                continue
            decl_sha = meta.get("declaration_sha256")
            if not isinstance(decl_sha, str) or not decl_sha.strip():
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_metadata_missing_sha",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": f"Declaration metadata {jf} missing valid declaration_sha256",
                    }
                )
                continue
            if jf.name != "first.json" and decl_sha != jf.stem:
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_metadata_sha_mismatch",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": (
                            f"Declaration metadata {jf} names declaration_sha256 {decl_sha!r}, "
                            f"expected {jf.stem!r}"
                        ),
                    }
                )
                continue
            try:
                raw = store.get_bytes(decl_sha)
                parsed = tomllib.loads(raw.decode("utf-8"))
            except (FileNotFoundError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_blob_corrupt",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": f"Failed to load declaration blob {decl_sha} referenced by {jf}: {exc}",
                    }
                )
                continue
            parity_tbl = parsed.get("parity") if isinstance(parsed, Mapping) else None
            if not isinstance(parity_tbl, Mapping) or parity_tbl.get("record_id") != record_id:
                findings.append(
                    {
                        "check": "declaration_blobs",
                        "severity": "error",
                        "code": "declaration_blob_record_mismatch",
                        "record_id": record_id,
                        "path": str(jf),
                        "message": (
                            f"Declaration blob {decl_sha} referenced by {jf} does not match "
                            f"record_id {record_id!r}"
                        ),
                    }
                )
    return blobs_checked


def _audit_external_anchors(
    store: ParityStore,
    *,
    result_paths: Sequence[Path | str] | None,
    findings: list[dict[str, Any]],
) -> int:
    """Scan stored results/registrations and explicit result paths for tail-anchor mismatches."""
    queue: list[tuple[Path, bool]] = []
    results_dir = store.root / "results"
    if results_dir.is_dir():
        for p in sorted(results_dir.rglob("*.json")):
            queue.append((p, True))
    regs_dir = store.root / "registrations"
    if regs_dir.is_dir():
        for p in sorted(regs_dir.glob("*.json")):
            queue.append((p, True))
    if result_paths:
        for raw_p in result_paths:
            queue.append((Path(raw_p), True))

    visited: set[Path] = set()
    anchors_checked = 0
    j_root = judgement_root(store.root)

    while queue:
        cand, required_if_queued = queue.pop(0)
        resolved = cand.resolve()
        if resolved in visited:
            continue
        visited.add(resolved)

        if not cand.is_file():
            if required_if_queued:
                findings.append(
                    {
                        "check": "external_anchors",
                        "severity": "error",
                        "code": "external_anchor_missing_file",
                        "path": str(cand),
                        "message": f"External anchor file not found: {cand}",
                    }
                )
            continue

        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            findings.append(
                {
                    "check": "external_anchors",
                    "severity": "error",
                    "code": "external_anchor_unreadable",
                    "path": str(cand),
                    "message": f"External anchor {cand} could not be parsed as JSON: {exc}",
                }
            )
            continue
        if not isinstance(data, Mapping):
            findings.append(
                {
                    "check": "external_anchors",
                    "severity": "error",
                    "code": "external_anchor_invalid",
                    "path": str(cand),
                    "message": f"External anchor {cand} must be a JSON object",
                }
            )
            continue

        linked_result = data.get("result_path")
        if isinstance(linked_result, str) and linked_result.strip():
            linked_path = Path(linked_result)
            if linked_path.is_file():
                queue.append((linked_path, False))

        seen_ledger_marks: set[tuple[str, str | None]] = set()
        seen_judgement_marks: set[tuple[str, str | None]] = set()
        for block in _extract_anchor_blocks(data):
            l_mark = block.get("ledger_high_water_mark")
            if l_mark is not None:
                l_mark_str = str(l_mark)
                l_hash = block.get("ledger_high_water_hash")
                l_hash_str = str(l_hash) if l_hash is not None else None
                key = (l_mark_str, l_hash_str)
                if key not in seen_ledger_marks:
                    seen_ledger_marks.add(key)
                    anchors_checked += 1
                    _check_external_anchor_chain(
                        ledger_root=store.root,
                        chain_label="ledger",
                        mark=l_mark_str,
                        expected_hash=l_hash_str,
                        source_path=cand,
                        findings=findings,
                    )

            j_mark = block.get("judgement_high_water_mark")
            if j_mark is not None:
                j_mark_str = str(j_mark)
                j_hash = block.get("judgement_high_water_hash")
                j_hash_str = str(j_hash) if j_hash is not None else None
                j_key = (j_mark_str, j_hash_str)
                if j_key not in seen_judgement_marks:
                    seen_judgement_marks.add(j_key)
                    anchors_checked += 1
                    _check_external_anchor_chain(
                        ledger_root=j_root,
                        chain_label="judgement",
                        mark=j_mark_str,
                        expected_hash=j_hash_str,
                        source_path=cand,
                        findings=findings,
                    )

    return anchors_checked


def audit_parity_store(
    parity_store: Path | str | None = None,
    *,
    start_dir: Path | None = None,
    result_paths: Sequence[Path | str] | None = None,
) -> dict[str, Any]:
    """Audit a parity store's ledger, judgement chain, declaration blobs, index, and tail anchors."""
    if parity_store is not None and not str(parity_store).strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    explicit_store = (
        parity_store is not None
        and bool(str(parity_store).strip())
        and str(parity_store).strip().lower() != "none"
    )
    store, _res = require_parity_store(explicit=parity_store, start_dir=start_dir)
    if explicit_store and not store.root.is_dir():
        raise AuditUsageError(f"Parity store directory not found: {store.root}")
    if result_paths is not None:
        raw_items = list(result_paths)
        if not raw_items:
            raise AuditUsageError("--result-paths must contain at least one result file path")
        for raw_p in raw_items:
            if not str(raw_p).strip():
                raise AuditUsageError("Empty path in --result-paths")
            rp = Path(raw_p).resolve()
            if not rp.is_file():
                raise AuditUsageError(f"Result path not found or not a file: {rp}")
    findings: list[dict[str, Any]] = []

    # (a) Declaration ledger chain integrity
    ledger_chain_dict: dict[str, Any]
    ledger_tail: dict[str, Any]
    ledger_chain_ok = False
    try:
        chain_verdict = verify_chain(store.root)
        ledger_chain_dict = {
            "ok": chain_verdict.ok,
            "entries_checked": chain_verdict.entries_checked,
            "first_broken": chain_verdict.first_broken,
            "reason": chain_verdict.reason,
        }
        if chain_verdict.ok:
            ledger_chain_ok = True
            ledger_tail = _read_tail_info(store.root, chain_verdict.entries_checked)
        else:
            ledger_tail = {"entry_id": None, "entry_hash": None, "entries_checked": chain_verdict.entries_checked}
            findings.append(
                {
                    "check": "ledger_chain",
                    "severity": "error",
                    "code": "ledger_chain_broken",
                    "entry_id": chain_verdict.first_broken,
                    "message": (
                        f"Declaration ledger chain broken at {chain_verdict.first_broken}: "
                        f"{chain_verdict.reason}"
                    ),
                }
            )
    except ParityLedgerError as exc:
        ledger_chain_dict = {"ok": False, "entries_checked": 0, "first_broken": None, "reason": str(exc)}
        ledger_tail = {"entry_id": None, "entry_hash": None, "entries_checked": 0}
        findings.append(
            {
                "check": "ledger_chain",
                "severity": "error",
                "code": "ledger_error",
                "message": str(exc),
            }
        )

    # (b) Judgement ledger chain integrity (missing/empty judgement ledger is clean)
    j_root = judgement_root(store.root)
    judgement_chain_dict: dict[str, Any]
    judgement_tail: dict[str, Any]
    try:
        j_verdict = verify_judgement_chain(store.root)
        judgement_chain_dict = {
            "ok": j_verdict.ok,
            "entries_checked": j_verdict.entries_checked,
            "first_broken": j_verdict.first_broken,
            "reason": j_verdict.reason,
        }
        if j_verdict.ok:
            judgement_tail = _read_tail_info(j_root, j_verdict.entries_checked)
        else:
            judgement_tail = {
                "entry_id": None,
                "entry_hash": None,
                "entries_checked": j_verdict.entries_checked,
            }
            findings.append(
                {
                    "check": "judgement_chain",
                    "severity": "error",
                    "code": "judgement_chain_broken",
                    "entry_id": j_verdict.first_broken,
                    "message": (
                        f"Judgement ledger chain broken at {j_verdict.first_broken}: {j_verdict.reason}"
                    ),
                }
            )
    except ParityLedgerError as exc:
        judgement_chain_dict = {"ok": False, "entries_checked": 0, "first_broken": None, "reason": str(exc)}
        judgement_tail = {"entry_id": None, "entry_hash": None, "entries_checked": 0}
        findings.append(
            {
                "check": "judgement_chain",
                "severity": "error",
                "code": "judgement_ledger_error",
                "message": str(exc),
            }
        )

    # (c) Whole-store declaration blob integrity
    blobs_checked = _audit_declaration_blobs(store, findings)

    # (d) check_index_against_scan agreement
    index_check_dict: dict[str, Any]
    has_store_state = (
        (store.root / "ledger").is_dir()
        or (store.root / "declarations").is_dir()
        or _index_path(store.root).is_file()
    )
    if not ledger_chain_ok:
        index_check_dict = {
            "ok": False,
            "records_checked": 0,
            "first_mismatch": None,
            "reason": "skipped because declaration ledger chain is invalid",
            "skipped": True,
        }
    elif not has_store_state:
        index_check_dict = {
            "ok": True,
            "records_checked": 0,
            "first_mismatch": None,
            "reason": None,
            "skipped": False,
        }
    else:
        try:
            idx_verdict = check_index_against_scan(store.root, _count_prior_records_on_pair)
            index_check_dict = {
                "ok": idx_verdict.ok,
                "records_checked": idx_verdict.records_checked,
                "first_mismatch": idx_verdict.first_mismatch,
                "reason": idx_verdict.reason,
                "skipped": False,
            }
            if not idx_verdict.ok:
                findings.append(
                    {
                        "check": "index_against_scan",
                        "severity": "error",
                        "code": "index_scan_mismatch",
                        "record_id": idx_verdict.first_mismatch,
                        "message": idx_verdict.reason or "index vs scan mismatch",
                    }
                )
        except (ParityLedgerError, ParityDeclareError, ValueError, OSError) as exc:
            index_check_dict = {
                "ok": False,
                "records_checked": 0,
                "first_mismatch": None,
                "reason": str(exc),
                "skipped": False,
            }
            findings.append(
                {
                    "check": "index_against_scan",
                    "severity": "error",
                    "code": "index_scan_error",
                    "message": str(exc),
                }
            )

    # (e) External tail anchoring (#3693)
    external_anchors_checked = _audit_external_anchors(
        store,
        result_paths=result_paths,
        findings=findings,
    )

    return {
        "ok": len(findings) == 0,
        "store_root": str(store.root),
        "findings": findings,
        "ledger_chain": ledger_chain_dict,
        "judgement_chain": judgement_chain_dict,
        "index_check": index_check_dict,
        "blobs_checked": blobs_checked,
        "ledger_tail": ledger_tail,
        "judgement_tail": judgement_tail,
        "external_anchors_checked": external_anchors_checked,
    }


def backfill_parity_ledger(
    parity_store: Path | str | None = None,
    *,
    start_dir: Path | None = None,
) -> BackfillResult:
    """One-shot backfill of pre-ledger declaration blobs into an empty parity ledger (#3695)."""
    store, _res = require_parity_store(explicit=parity_store, start_dir=start_dir)
    with ledger_lock(store.root):
        existing_ids = _listed_ids(store.root)
        if existing_ids:
            raise ParityLedgerError(
                f"Parity ledger under {store.root / 'ledger'} already holds {len(existing_ids)} "
                "entry(ies); backfill is one-shot and refuses non-empty ledgers"
            )

        decl_root = store.root / "declarations"
        candidates: list[tuple[float, str, str, str, dict[str, Any]]] = []
        records_seen: set[str] = set()

        if decl_root.is_dir():
            for rec_dir in sorted(decl_root.iterdir(), key=lambda p: p.name):
                if not rec_dir.is_dir():
                    continue
                try:
                    record_id = validate_safe_store_segment(rec_dir.name, "record_id")
                except ValueError as exc:
                    raise ParityLedgerError(f"Invalid record directory {rec_dir}: {exc}") from exc

                versions: dict[str, tuple[dict[str, Any], Path]] = {}
                for jf in sorted(rec_dir.glob("*.json")):
                    if jf.name == "first.json":
                        continue
                    try:
                        meta = json.loads(jf.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ParityLedgerError(f"Failed to read declaration metadata {jf}: {exc}") from exc
                    if not isinstance(meta, Mapping):
                        raise ParityLedgerError(f"Declaration metadata {jf} must be a JSON object")
                    sha = meta.get("declaration_sha256")
                    if not isinstance(sha, str) or not sha.strip():
                        raise ParityLedgerError(f"Declaration metadata {jf} missing declaration_sha256")
                    if sha != jf.stem:
                        raise ParityLedgerError(
                            f"Declaration metadata {jf} names declaration_sha256 {sha!r}, expected {jf.stem!r}"
                        )
                    versions[sha] = (dict(meta), jf)

                first_path = rec_dir / "first.json"
                if first_path.is_file():
                    try:
                        first_meta = json.loads(first_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ParityLedgerError(
                            f"Failed to read declaration metadata {first_path}: {exc}"
                        ) from exc
                    if not isinstance(first_meta, Mapping):
                        raise ParityLedgerError(f"Declaration metadata {first_path} must be a JSON object")
                    first_sha = first_meta.get("declaration_sha256")
                    if not isinstance(first_sha, str) or not first_sha.strip():
                        raise ParityLedgerError(
                            f"Declaration metadata {first_path} missing declaration_sha256"
                        )
                    if first_sha not in versions:
                        versions[first_sha] = (dict(first_meta), first_path)

                if versions:
                    records_seen.add(record_id)

                for sha, (meta, meta_path) in versions.items():
                    try:
                        raw = store.get_bytes(sha)
                        decl_data = tomllib.loads(raw.decode("utf-8"))
                    except (FileNotFoundError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
                        raise ParityLedgerError(
                            f"Failed to load declaration blob {sha} referenced by {meta_path}: {exc}"
                        ) from exc
                    if not isinstance(decl_data, Mapping):
                        raise ParityLedgerError(f"Declaration blob {sha} must parse to a TOML table")
                    pair_key = pair_key_string(pair_identity_key(decl_data))
                    sort_ts = _parse_declared_timestamp(meta.get("declared_at"), fallback_path=meta_path)
                    candidates.append((sort_ts, record_id, sha, pair_key, meta))

        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        last_by_record: dict[str, str] = {}
        appended: list[ParityLedgerEntry] = []
        for _sort_ts, record_id, sha, pair_key, meta in candidates:
            payload = {**meta, "backfilled": True}
            entry = append_entry(
                store.root,
                kind=KIND_DECLARATION,
                record_id=record_id,
                declaration_sha256=sha,
                pair_key=pair_key,
                payload=payload,
                supersedes=last_by_record.get(record_id, ""),
                store=store,
            )
            last_by_record[record_id] = entry.entry_id
            appended.append(entry)

        refresh_index(store.root, persist=True, entries=appended, store=store)
        tail = appended[-1] if appended else None
        return BackfillResult(
            store_root=store.root,
            entries_appended=len(appended),
            records_backfilled=len(records_seen),
            entry_ids=tuple(e.entry_id for e in appended),
            high_water_mark=tail.entry_id if tail is not None else None,
            high_water_hash=tail.entry_hash if tail is not None else None,
        )
