"""Parity declaration command (`bth parity declare`, WP03a).

``declare_parity_record`` validates the declaration (G01/G02), captures git
``HEAD`` from the declaration repository, writes the exact raw TOML bytes to the
content-addressed parity store, and records the first/known declaration metadata
in the store. WP02 (spec 261123) also appends each declaration version to the
hash-chained parity ledger (``bathos.parity.ledger``). The stored blob is not
modified by the append. A version already in the ledger is not appended again.
"""

from __future__ import annotations

import json
import subprocess
import tomllib
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.corpus import CorpusError, check_corpus_disjointness, load_corpus_list
from bathos.parity.ledger import (
    append_declaration_once,
    pair_identity_key,
    pair_key_string,
    refresh_index,
)
from bathos.parity.schema import (
    ParityValidationError,
    SchemaVersionError,
    ValidationIssue,
    check_schema_version,
    compute_cell_id,
    parse_base_record_ref,
    validate_declaration,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)


class ParityDeclareError(RuntimeError):
    """Raised when ``bth parity declare`` cannot capture git HEAD or read declaration."""


@dataclass(frozen=True)
class DeclareResult:
    """Result of declaring a ``*.parity.bth.toml`` file into the parity store."""

    record_id: str
    declaration_sha256: str
    head_commit: str
    blob_path: Path
    is_first_declaration: bool
    first_declaration_sha256: str


def _capture_git_head(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ParityDeclareError(f"Failed to invoke git in {repo_dir}: {exc}") from exc
    if proc.returncode != 0:
        raise ParityDeclareError(
            f"Declaration directory {repo_dir} is not in a git repository with HEAD: {proc.stderr.strip()}"
        )
    sha = proc.stdout.strip()
    if not sha:
        raise ParityDeclareError(f"git rev-parse HEAD returned empty output in {repo_dir}")
    return sha


def load_parsed_declaration(decl_path: Path) -> tuple[bytes, dict[str, Any]]:
    """Read raw declaration bytes, parse TOML, and enforce §3.15.4 reader version policy."""
    if not decl_path.is_file():
        raise ParityDeclareError(f"Declaration file not found: {decl_path}")
    raw_bytes = decl_path.read_bytes()
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityDeclareError(f"Malformed TOML in {decl_path}: {exc}") from exc
    parity_sec = data.get("parity")
    if isinstance(parity_sec, Mapping):
        sv = parity_sec.get("schema_version")
        if isinstance(sv, str) and sv.strip():
            try:
                sv_res = check_schema_version(sv)
            except SchemaVersionError:
                sv_res = None
            if sv_res is not None:
                if not sv_res.can_read:
                    raise ParityDeclareError(sv_res.warning or f"Unsupported newer major schema_version {sv!r}")
                if sv_res.warning:
                    warnings.warn(sv_res.warning, UserWarning, stacklevel=2)
    return raw_bytes, data


def _append_declaration_entry(
    store_root: Path,
    record_id: str,
    decl_sha: str,
    data: dict[str, Any],
    meta_payload: dict[str, Any],
    *,
    store: ParityStore | None = None,
) -> None:
    """Append this declaration version to the ledger unless the ledger already holds it.

    The version is superseded by the record's previous entry, if there is one. Dedupe keys on
    (record_id, declaration_sha256), so re-declaring identical bytes adds no entry.
    """
    append_declaration_once(
        store_root,
        record_id=record_id,
        declaration_sha256=decl_sha,
        pair_key=pair_key_string(pair_identity_key(data)),
        payload=meta_payload,
        store=store,
    )
    # declare is one of the two writers allowed to persist the index (the other is the audit check).
    refresh_index(store_root, persist=True, store=store)


def _load_declaration_blob_by_prefix(
    store: ParityStore,
    record_id: str,
    sha12: str,
) -> dict[str, Any] | None:
    """Load stored declaration TOML for ``<record_id>@<sha12>`` if present in *store*."""
    try:
        safe_rid = validate_safe_store_segment(record_id, "record_id")
    except ValueError:
        return None
    decl_dir = store.root / "declarations" / safe_rid
    if not decl_dir.is_dir():
        return None
    for meta_file in sorted(decl_dir.glob("*.json")):
        if meta_file.name == "first.json":
            continue
        if meta_file.stem.startswith(sha12):
            try:
                raw = store.get_bytes(meta_file.stem)
                return tomllib.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
                return None
    return None


def _check_chained_record_cycles(
    record_id: str,
    data: dict[str, Any],
    store: ParityStore,
) -> None:
    """Reject self-references or multi-hop cycles among ``chained_record`` links (G02, §3.3)."""
    refs = data.get("reference", [])
    if not isinstance(refs, list):
        return
    queue: list[tuple[int, str, str]] = []
    for idx, ref in enumerate(refs):
        if not isinstance(ref, dict) or ref.get("kind") != "chained_record":
            continue
        ident = ref.get("identity", {})
        brec = ident.get("base_record") if isinstance(ident, dict) else None
        if isinstance(brec, str) and brec.strip():
            try:
                b_id, b_sha12 = parse_base_record_ref(brec)
                queue.append((idx, b_id, b_sha12))
            except ValueError:
                continue

    visited = {record_id}
    while queue:
        src_idx, base_id, base_sha12 = queue.pop(0)
        if base_id in visited:
            raise ParityValidationError(
                [
                    ValidationIssue(
                        f"reference[{src_idx}].identity.base_record",
                        "G02_CHAIN_CYCLE",
                        f"chained_record cycle detected involving {base_id!r}",
                    )
                ]
            )
        visited.add(base_id)
        base_decl = _load_declaration_blob_by_prefix(store, base_id, base_sha12)
        if base_decl is None:
            continue
        for bref in base_decl.get("reference", []):
            if not isinstance(bref, dict) or bref.get("kind") != "chained_record":
                continue
            bident = bref.get("identity", {})
            next_rec = bident.get("base_record") if isinstance(bident, dict) else None
            if isinstance(next_rec, str) and next_rec.strip():
                try:
                    n_id, n_sha12 = parse_base_record_ref(next_rec)
                    queue.append((src_idx, n_id, n_sha12))
                except ValueError:
                    continue


def _check_corpus_lists(data: dict[str, Any], store: ParityStore) -> None:
    """Verify corpus_sha256 presence, canonicality, and pairwise disjointness within each use (§3.4)."""
    cell_plan = data.get("cell_plan", [])
    if not isinstance(cell_plan, list):
        return
    corpora_by_use: dict[str, list[tuple[str, list[str]]]] = {}
    for idx, cell in enumerate(cell_plan):
        if not isinstance(cell, dict) or cell.get("pooling_rule") != "per_input":
            continue
        csha = str(cell.get("corpus_sha256", "")).strip()
        try:
            digests = load_corpus_list(store, csha)
        except CorpusError as exc:
            raise ParityValidationError(
                [ValidationIssue(f"cell_plan[{idx}].corpus_sha256", "G01_CORPUS_INVALID", str(exc))]
            ) from exc
        cid = compute_cell_id(
            str(cell["component_id"]),
            str(cell["use_id"]),
            cell["knob_setting"],
            cell["axis_value"],
            str(cell["data_tier"]),
            str(cell["pairing"]),
        )
        corpora_by_use.setdefault(str(cell["use_id"]), []).append((cid, digests))
    overlaps = check_corpus_disjointness(corpora_by_use)
    if overlaps:
        use_id, cid_a, cid_b, shared = overlaps[0]
        raise ParityValidationError(
            [
                ValidationIssue(
                    "cell_plan",
                    "G01_CORPUS_OVERLAP",
                    f"corpus cells {cid_a} and {cid_b} in use {use_id!r} share input(s): {shared[:3]}",
                )
            ]
        )


def declare_parity_record(
    decl_path: Path | str,
    *,
    parity_store: Path | str | None = None,
    repo_root: Path | None = None,
) -> DeclareResult:
    """Validate and write a declaration blob + HEAD metadata to the parity store."""
    path = Path(decl_path).resolve()
    raw_bytes, data = load_parsed_declaration(path)
    issues = validate_declaration(data, allow_draft=False)
    if issues:
        raise ParityValidationError(issues)

    record_id = validate_safe_store_segment(str(data["parity"]["record_id"]), "record_id")
    head_dir = Path(repo_root).resolve() if repo_root is not None else path.parent
    head_commit = _capture_git_head(head_dir)

    store, _res = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(path))
    _check_chained_record_cycles(record_id, data, store)
    _check_corpus_lists(data, store)
    decl_sha = store.put_bytes(raw_bytes)
    blob_path = store.blob_path(decl_sha)

    decl_root = (store.root / "declarations").resolve()
    decl_dir = (decl_root / record_id).resolve()
    if decl_root not in decl_dir.parents:
        raise ParityDeclareError(f"record_id escapes declarations directory: {record_id!r}")
    first_meta_path = decl_dir / "first.json"
    version_meta_path = decl_dir / f"{decl_sha}.json"

    meta_payload = {
        "record_id": record_id,
        "declaration_sha256": decl_sha,
        "head_commit": head_commit,
        "declared_at": datetime.now(UTC).isoformat(),
        "source_path": str(path),
    }
    if version_meta_path.is_file():
        # The version already has metadata on disk; the ledger records that, not this run's values.
        ledger_payload = json.loads(version_meta_path.read_text(encoding="utf-8"))
    else:
        atomic_write_json(version_meta_path, meta_payload)
        ledger_payload = meta_payload

    is_first = not first_meta_path.is_file()
    if is_first:
        atomic_write_json(first_meta_path, meta_payload)
        first_sha = decl_sha
    else:
        first_data = json.loads(first_meta_path.read_text(encoding="utf-8"))
        first_sha = str(first_data["declaration_sha256"])

    _append_declaration_entry(store.root, record_id, decl_sha, data, ledger_payload, store=store)

    return DeclareResult(
        record_id=record_id,
        declaration_sha256=decl_sha,
        head_commit=head_commit,
        blob_path=blob_path,
        is_first_declaration=is_first,
        first_declaration_sha256=first_sha,
    )


def load_declaration_baseline(
    store: ParityStore,
    record_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(first_meta, first_declaration_data)`` from store if ``declare`` was run."""
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    first_meta_path = store.root / "declarations" / safe_rid / "first.json"
    if not first_meta_path.is_file():
        return None, None
    first_meta = json.loads(first_meta_path.read_text(encoding="utf-8"))
    first_sha = str(first_meta["declaration_sha256"])
    raw_bytes = store.get_bytes(first_sha)
    first_data = tomllib.loads(raw_bytes.decode("utf-8"))
    return first_meta, first_data


def load_declaration_version_meta(
    store: ParityStore,
    record_id: str,
    decl_sha: str,
) -> dict[str, Any] | None:
    """Return stored declaration metadata (e.g. ``head_commit``) for ``decl_sha`` if declared."""
    safe_rid = validate_safe_store_segment(record_id, "record_id")
    safe_sha = validate_safe_store_segment(decl_sha, "decl_sha")
    meta_path = store.root / "declarations" / safe_rid / f"{safe_sha}.json"
    if not meta_path.is_file():
        return None
    return json.loads(meta_path.read_text(encoding="utf-8"))
