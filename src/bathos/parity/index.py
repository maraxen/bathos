"""Parity store declaration index (``<store>/declarations/index.json``, WP02 / #6832).

Maintains ``parity_decl_index.v1`` keyed by comparator identity pair
``(impl_repo, ref_kind, canonical_json(ref_identity))`` -> sorted
``{record_id, declaration_sha256}`` entries so ``prior_records_on_pair`` (§3.17.1)
reads in O(1) without scanning every ``<store>/declarations/*/*.json`` file and
blob on every grade.

When ``index.json`` is deleted or missing, ``read_declaration_index(...,
rebuild_if_missing=True)`` rebuilds it deterministically from
``<store>/declarations/*/*.json``. ``verify_declaration_index`` compares the
indexed counts and entries against a fresh scan and raises
:class:`ParityIndexMismatchError` if they disagree.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.errors import ParityIndexMismatchError
from bathos.parity.schema import canonical_json
from bathos.parity.store import ParityStore, atomic_write_json, reentrant_file_lock

DECLARATION_INDEX_SCHEMA_VERSION = "parity_decl_index.v1"


def declaration_index_path(store: ParityStore) -> Path:
    """Return ``<store>/declarations/index.json``."""
    return store.root / "declarations" / "index.json"


def _declaration_index_lock(store: ParityStore):
    return reentrant_file_lock(store.root / "declarations" / ".index.lock")


def pair_identity_key(declaration: Mapping[str, Any]) -> tuple[str, str, str]:
    """Compute comparator identity pair ``(impl_repo, ref_kind, canonical_json(ref_identity))``."""
    impl_repo = str(declaration.get("implementation", {}).get("repo", "")).strip()
    refs = declaration.get("reference", [])
    primary_ref = refs[0] if refs and isinstance(refs[0], Mapping) else {}
    ref_kind = str(primary_ref.get("kind", "")).strip()
    ref_identity = primary_ref.get("identity", {})
    ident_json = canonical_json(ref_identity) if isinstance(ref_identity, Mapping) else "{}"
    return (impl_repo, ref_kind, ident_json)


def pair_key_str(pair: tuple[str, str, str]) -> str:
    """Canonical string encoding of a comparator identity pair for JSON object keys."""
    return canonical_json([pair[0], pair[1], pair[2]])


def _load_meta_pair(store: ParityStore, rec_dir: Path, mf: Path) -> tuple[str, str, tuple[str, str, str]]:
    from bathos.parity.declare import ParityDeclareError

    try:
        meta = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityDeclareError(f"Failed to read prior declaration metadata {mf}: {exc}") from exc
    if not isinstance(meta, Mapping):
        raise ParityDeclareError(f"Prior declaration metadata {mf} must be a JSON object")
    decl_sha = meta.get("declaration_sha256")
    if not isinstance(decl_sha, str) or not decl_sha.strip():
        raise ParityDeclareError(f"Prior declaration metadata {mf} missing valid declaration_sha256")
    try:
        other_decl = tomllib.loads(store.get_bytes(decl_sha).decode("utf-8"))
    except (FileNotFoundError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityDeclareError(
            f"Failed to load prior declaration blob {decl_sha} referenced by {mf}: {exc}"
        ) from exc
    record_id = str(meta.get("record_id") or rec_dir.name)
    return record_id, decl_sha, pair_identity_key(other_decl)


def _scan_dir_entries(
    store: ParityStore,
    rec_dir: Path,
) -> list[tuple[tuple[str, str, str], str, str]]:
    meta_files: list[Path] = []
    first_file = rec_dir / "first.json"
    if first_file.is_file():
        meta_files.append(first_file)
    for jf in sorted(rec_dir.glob("*.json")):
        if jf != first_file:
            meta_files.append(jf)
    out: list[tuple[tuple[str, str, str], str, str]] = []
    for mf in meta_files:
        record_id, decl_sha, pair = _load_meta_pair(store, rec_dir, mf)
        if pair[0]:
            out.append((pair, record_id, decl_sha))
    return out


def scan_declaration_pairs(store: ParityStore) -> dict[str, list[dict[str, str]]]:
    """Scan ``<store>/declarations/*/*.json`` and build the normalized ``pairs`` map."""
    decl_root = store.root / "declarations"
    if not decl_root.is_dir():
        return {}
    buckets: dict[str, set[tuple[str, str]]] = {}
    for rec_dir in sorted(decl_root.iterdir()):
        if not rec_dir.is_dir():
            continue
        for pair, record_id, decl_sha in _scan_dir_entries(store, rec_dir):
            k = pair_key_str(pair)
            buckets.setdefault(k, set()).add((record_id, decl_sha))

    return {
        k: [{"record_id": rid, "declaration_sha256": sha} for rid, sha in sorted(entries)]
        for k, entries in sorted(buckets.items())
    }


def _empty_index() -> dict[str, Any]:
    return {"schema_version": DECLARATION_INDEX_SCHEMA_VERSION, "pairs": {}}


def _validate_index_payload(raw: Any, idx_path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ParityIndexMismatchError(f"Declaration index at {idx_path} must be a JSON object")
    if raw.get("schema_version") != DECLARATION_INDEX_SCHEMA_VERSION:
        raise ParityIndexMismatchError(
            f"Declaration index at {idx_path} has invalid schema_version {raw.get('schema_version')!r} "
            f"(expected {DECLARATION_INDEX_SCHEMA_VERSION!r})"
        )
    pairs = raw.get("pairs")
    if not isinstance(pairs, dict):
        raise ParityIndexMismatchError(f"Declaration index at {idx_path} missing 'pairs' object")
    for k, entries in pairs.items():
        if not isinstance(k, str) or not isinstance(entries, list):
            raise ParityIndexMismatchError(f"Declaration index at {idx_path} has malformed entry for key {k!r}")
        for item in entries:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("record_id"), str)
                or not isinstance(item.get("declaration_sha256"), str)
            ):
                raise ParityIndexMismatchError(
                    f"Declaration index at {idx_path} has malformed record item under key {k!r}"
                )
    return raw


def rebuild_declaration_index(store: ParityStore) -> dict[str, Any]:
    """Rebuild ``<store>/declarations/index.json`` from ``<store>/declarations/*/*.json``."""
    with _declaration_index_lock(store):
        payload: dict[str, Any] = {
            "schema_version": DECLARATION_INDEX_SCHEMA_VERSION,
            "pairs": scan_declaration_pairs(store),
        }
        atomic_write_json(declaration_index_path(store), payload)
        return payload


def read_declaration_index(
    store: ParityStore,
    *,
    rebuild_if_missing: bool = True,
) -> dict[str, Any]:
    """Read ``<store>/declarations/index.json``, auto-rebuilding if missing when allowed."""
    idx_path = declaration_index_path(store)
    if not idx_path.is_file():
        if rebuild_if_missing:
            with _declaration_index_lock(store):
                if not idx_path.is_file():
                    return rebuild_declaration_index(store)
        else:
            raise ParityIndexMismatchError(f"Declaration index missing at {idx_path}")
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityIndexMismatchError(f"Malformed declaration index at {idx_path}: {exc}") from exc
    return _validate_index_payload(raw, idx_path)


def update_declaration_index(
    store: ParityStore,
    *,
    record_id: str,
    declaration_sha256: str,
    declaration: Mapping[str, Any],
) -> dict[str, Any]:
    """Insert ``{record_id, declaration_sha256}`` into ``declarations/index.json``."""
    with _declaration_index_lock(store):
        idx_path = declaration_index_path(store)
        if not idx_path.is_file():
            data = rebuild_declaration_index(store)
        else:
            data = read_declaration_index(store, rebuild_if_missing=False)

        pair = pair_identity_key(declaration)
        if not pair[0]:
            return data

        k = pair_key_str(pair)
        pairs = dict(data.get("pairs", {}))
        existing_items = list(pairs.get(k, []))
        entry_set = {
            (str(item["record_id"]), str(item["declaration_sha256"])) for item in existing_items
        }
        entry_set.add((record_id, declaration_sha256))
        pairs[k] = [
            {"record_id": rid, "declaration_sha256": sha} for rid, sha in sorted(entry_set)
        ]
        updated = {
            "schema_version": DECLARATION_INDEX_SCHEMA_VERSION,
            "pairs": dict(sorted(pairs.items())),
        }
        atomic_write_json(idx_path, updated)
        return updated


def verify_declaration_index(store: ParityStore) -> dict[str, Any]:
    """Compare indexed pair counts/entries against a fresh scan of ``declarations/*/*.json``."""
    scanned_pairs = scan_declaration_pairs(store)
    idx_path = declaration_index_path(store)
    if not idx_path.is_file():
        if not scanned_pairs:
            return _empty_index()
        scanned_count = sum(len(v) for v in scanned_pairs.values())
        raise ParityIndexMismatchError(
            f"Declaration index missing at {idx_path} (expected {scanned_count} indexed declaration(s) "
            f"across {len(scanned_pairs)} pair(s))"
        )

    index_data = read_declaration_index(store, rebuild_if_missing=False)
    indexed_pairs = index_data.get("pairs", {})

    indexed_total = sum(len(v) for v in indexed_pairs.values())
    scanned_total = sum(len(v) for v in scanned_pairs.values())
    if indexed_total != scanned_total:
        raise ParityIndexMismatchError(
            f"Declaration index count mismatch in {idx_path}: "
            f"indexed={indexed_total} vs scanned={scanned_total}"
        )

    all_keys = sorted(set(indexed_pairs.keys()) | set(scanned_pairs.keys()))
    for k in all_keys:
        idx_list = indexed_pairs.get(k, [])
        scan_list = scanned_pairs.get(k, [])
        if len(idx_list) != len(scan_list):
            raise ParityIndexMismatchError(
                f"Declaration index count mismatch for pair {k} in {idx_path}: "
                f"indexed={len(idx_list)} vs scanned={len(scan_list)}"
            )
        idx_set = {(e["record_id"], e["declaration_sha256"]) for e in idx_list}
        scan_set = {(e["record_id"], e["declaration_sha256"]) for e in scan_list}
        if idx_set != scan_set:
            raise ParityIndexMismatchError(
                f"Declaration index entries mismatch for pair {k} in {idx_path}: "
                f"indexed={sorted(idx_set)} vs scanned={sorted(scan_set)}"
            )
    return index_data


def count_prior_records_on_pair_indexed(
    store: ParityStore,
    declaration: Mapping[str, Any],
    current_record_id: str,
) -> int:
    """Count distinct other ``record_id``s sharing comparator pair using ``index.json``."""
    target_key = pair_identity_key(declaration)
    if not target_key[0]:
        return 0
    index_data = read_declaration_index(store, rebuild_if_missing=True)
    pairs = index_data.get("pairs", {})

    # Preserve strict fail-loud on unindexed on-disk directories (e.g. Ring 0 manual fixtures)
    indexed_records = {
        str(item["record_id"])
        for entries in pairs.values()
        for item in entries
        if isinstance(item, Mapping) and item.get("record_id")
    }
    extra_matching: set[str] = set()
    decl_root = store.root / "declarations"
    if decl_root.is_dir():
        for rec_dir in sorted(decl_root.iterdir()):
            if not rec_dir.is_dir() or rec_dir.name == current_record_id:
                continue
            if rec_dir.name in indexed_records:
                continue
            for pair, record_id, _decl_sha in _scan_dir_entries(store, rec_dir):
                if record_id != current_record_id and pair == target_key:
                    extra_matching.add(record_id)

    entries = pairs.get(pair_key_str(target_key), [])
    distinct_others = {
        str(entry["record_id"])
        for entry in entries
        if isinstance(entry, Mapping) and str(entry.get("record_id", "")) != current_record_id
    }
    return len(distinct_others | extra_matching)


__all__ = [
    "DECLARATION_INDEX_SCHEMA_VERSION",
    "count_prior_records_on_pair_indexed",
    "declaration_index_path",
    "pair_identity_key",
    "pair_key_str",
    "read_declaration_index",
    "rebuild_declaration_index",
    "scan_declaration_pairs",
    "update_declaration_index",
    "verify_declaration_index",
]
