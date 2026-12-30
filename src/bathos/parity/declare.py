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
import logging
import subprocess
import tomllib
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.corpus import CorpusError, check_corpus_disjointness, load_corpus_list
from bathos.parity.grader_kinds import resolve_file_pinned_metric_bytes
from bathos.parity.judgement import load_judgement
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerError,
    append_declaration_once,
    pair_identity_key,
    pair_key_string,
    read_entries,
    refresh_index,
)
from bathos.parity.provenance import check_spec_sha256_append_only, extract_spec_sha256_chain
from bathos.parity.schema import (
    ParityValidationError,
    SchemaVersionError,
    ValidationIssue,
    check_schema_version,
    compute_cell_id,
    load_verifier_only_toml,
    parse_base_record_ref,
    parse_decision_function_spec,
    parse_use_metric_spec,
    validate_declaration,
)
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.run_clock import watching

logger = logging.getLogger(__name__)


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
    verifier_toml_verified: bool = False
    #: Every ``provenance.implementer_sessions`` string is a ``session_key`` opened on this record (AC-1.4).
    sessions_registered: bool = False
    #: ... and every one is also ``bound`` over its stored collector evidence. Legacy strings give False.
    sessions_bound: bool = False
    #: HEAD at this call. ``head_commit`` is what the store holds for this version, which is older when
    #: the same file was declared before.
    current_head_commit: str = ""

    @property
    def head_commit_recorded(self) -> bool:
        """False when this version was already declared at another commit, so HEAD was not recorded."""
        return not self.current_head_commit or self.current_head_commit == self.head_commit

    @property
    def head_commit_note(self) -> str | None:
        """The message to show when HEAD was not recorded, else ``None``."""
        if self.head_commit_recorded:
            return None
        return (
            f"note: this file was already declared, so commit {self.head_commit[:12]} stays stored; "
            f"the current commit {self.current_head_commit[:12]} was not recorded. Nothing needs to "
            "change: reports take the measured commit from the evidence runs, not from this one."
        )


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
    return raw_bytes, parse_declaration_bytes(raw_bytes, decl_path)


def parse_declaration_bytes(raw_bytes: bytes, decl_path: Path) -> dict[str, Any]:
    """Parse a declaration's bytes; *decl_path* only names them in messages."""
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
                    raise ParityDeclareError(
                        sv_res.warning or f"Unsupported newer major schema_version {sv!r}"
                    )
                if sv_res.warning:
                    warnings.warn(sv_res.warning, UserWarning, stacklevel=3)
    return data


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


def _check_cleanroom_verifier_toml(
    data: Mapping[str, Any],
    decl_path: Path,
    *,
    verifier_toml: Path | str | None = None,
    require_verifier_toml: bool = False,
) -> bool:
    """Verify D3 verifier-only TOML SHA-256 and actor disjointness when present or required."""
    prov = data.get("provenance")
    if not isinstance(prov, Mapping) or "verifier_only_toml_sha256" not in prov:
        if verifier_toml is not None:
            raise ParityValidationError(
                [
                    ValidationIssue(
                        "provenance",
                        "G01_MISSING_FIELD",
                        "verifier_toml provided for a declaration without clean-room [provenance].verifier_only_toml_sha256",
                    )
                ]
            )
        return False

    target_vpath: Path | None = None
    if verifier_toml is not None:
        target_vpath = Path(verifier_toml)
    else:
        raw_vp = prov.get("verifier_only_toml_path")
        if isinstance(raw_vp, str) and raw_vp.strip():
            vp = Path(raw_vp.strip())
            target_vpath = vp if vp.is_absolute() else (decl_path.parent / vp).resolve()

    if target_vpath is None:
        if require_verifier_toml:
            raise ParityValidationError(
                [
                    ValidationIssue(
                        "provenance.verifier_only_toml_path",
                        "G01_MISSING_FILE",
                        "verifier-only TOML required but neither verifier_toml nor provenance.verifier_only_toml_path is set",
                    )
                ]
            )
        return False

    if not target_vpath.is_file():
        if verifier_toml is not None or require_verifier_toml:
            raise ParityValidationError(
                [
                    ValidationIssue(
                        "provenance.verifier_only_toml_path",
                        "G01_MISSING_FILE",
                        f"verifier-only TOML not found: {target_vpath}",
                    )
                ]
            )
        return False

    comp_ids = {
        str(c["id"])
        for c in (data.get("component") or [])
        if isinstance(c, Mapping) and isinstance(c.get("id"), str) and c["id"].strip()
    }
    impl_sessions = [str(s) for s in (prov.get("implementer_sessions") or ()) if isinstance(s, str)]
    spec_author = prov.get("spec_author")
    load_verifier_only_toml(
        target_vpath,
        expected_sha256=str(prov.get("verifier_only_toml_sha256") or ""),
        implementer_sessions=impl_sessions,
        spec_author=str(spec_author) if isinstance(spec_author, str) else None,
        component_ids=comp_ids or None,
    )
    return True


def _check_spec_sha256_chain(
    record_id: str,
    data: Mapping[str, Any],
    store: ParityStore,
) -> None:
    """Enforce append-only ``provenance.spec_sha256`` across superseded ledger versions (§5.1)."""
    priors: list[tuple[str, dict[str, Any]]] = []
    seen_shas: set[str] = set()

    for entry in read_entries(store.root):
        if entry.kind != KIND_DECLARATION or entry.record_id != record_id:
            continue
        if entry.declaration_sha256 in seen_shas:
            continue
        seen_shas.add(entry.declaration_sha256)
        try:
            raw = store.get_bytes(entry.declaration_sha256)
            prior_data = tomllib.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            continue
        priors.append((f"ledger entry {entry.entry_id}", prior_data))

    sup = (
        data.get("parity", {}).get("supersedes")
        if isinstance(data.get("parity"), Mapping)
        else None
    )
    if isinstance(sup, str) and "@" in sup:
        prev_rid, prev_sha12 = sup.split("@", 1)
        prev_data = _load_declaration_blob_by_prefix(store, prev_rid, prev_sha12)
        if prev_data is not None:
            priors.append((f"superseded declaration {sup}", prev_data))

    if not priors:
        try:
            _first_meta, first_data = load_declaration_baseline(store, record_id)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
            first_data = None
        if first_data is not None:
            priors.append(("first declaration", first_data))

    curr_chain = extract_spec_sha256_chain(data)
    for label, prior_data in priors:
        prior_chain = extract_spec_sha256_chain(prior_data)
        if not prior_chain:
            continue
        issues = check_spec_sha256_append_only(prior_chain, curr_chain, prior_label=label)
        if issues:
            raise ParityValidationError(issues)


def _has_nonempty_precedent(prec: Any) -> bool:
    if not isinstance(prec, Mapping):
        return False
    followed = prec.get("followed")
    has_followed = isinstance(followed, list) and any(
        isinstance(x, str) and x.strip() for x in followed
    )
    dep = prec.get("departure_reason")
    has_dep = isinstance(dep, str) and bool(dep.strip())
    return has_followed or has_dep


def _check_use_precedents(data: Mapping[str, Any], store: ParityStore) -> None:
    """Enforce G18 at declare time: every [[use]] (and fallback_use) needs non-empty precedent.followed or departure_reason."""
    issues: list[ValidationIssue] = []

    def _check_one(use: Mapping[str, Any], prefix: str) -> None:
        if _has_nonempty_precedent(use.get("precedent")):
            return
        jid = str(use.get("judgement_id", "")).strip()
        if jid:
            try:
                rec = load_judgement(store.root, jid)
                if _has_nonempty_precedent(rec.precedent):
                    return
            except Exception as exc:
                logger.debug("Could not load judgement %s for precedent check: %s", jid, exc)
        issues.append(
            ValidationIssue(
                f"{prefix}.precedent",
                "G18_PRECEDENT_MISSING",
                "G18: use requires non-empty precedent.followed or precedent.departure_reason "
                "(inline or on linked judgement record)",
            )
        )

    for idx, use in enumerate(data.get("use", []) or []):
        if not isinstance(use, Mapping):
            continue
        _check_one(use, f"use[{idx}]")
        pa = use.get("precision_amplification")
        if isinstance(pa, Mapping) and isinstance(pa.get("fallback_use"), Mapping):
            _check_one(pa["fallback_use"], f"use[{idx}].precision_amplification.fallback_use")

    for idx, cell in enumerate(data.get("cell_plan", []) or []):
        if not isinstance(cell, Mapping):
            continue
        inc = cell.get("incompatibility")
        if isinstance(inc, Mapping) and isinstance(inc.get("fallback_use"), Mapping):
            _check_one(inc["fallback_use"], f"cell_plan[{idx}].incompatibility.fallback_use")

    if issues:
        raise ParityValidationError(issues)


def _anchor_declared_file_pinned_metrics(
    data: Mapping[str, Any],
    *,
    record_root: Path,
    store: ParityStore,
) -> None:
    """Verify and CAS-anchor any ``file_pinned`` metric artifacts referenced by *data*."""
    parity_sec = data.get("parity")
    parity_mode = (
        str(parity_sec.get("mode", "confirmatory")).strip()
        if isinstance(parity_sec, Mapping)
        else "confirmatory"
    )
    impl_sec = data.get("implementation")
    target_roots: list[str] = []
    if (
        isinstance(impl_sec, Mapping)
        and isinstance(impl_sec.get("repo"), str)
        and impl_sec["repo"].strip()
    ):
        target_roots.append(impl_sec["repo"].strip())
    ref_roots: list[str] = []
    for ref in data.get("reference", ()) or ():
        if isinstance(ref, Mapping):
            ident = ref.get("identity")
            if (
                isinstance(ident, Mapping)
                and isinstance(ident.get("repo"), str)
                and ident["repo"].strip()
            ):
                ref_roots.append(ident["repo"].strip())

    candidate_uses: list[Mapping[str, Any]] = []
    for u in data.get("use", ()) or ():
        if isinstance(u, Mapping):
            candidate_uses.append(u)
            pa = u.get("precision_amplification")
            if isinstance(pa, Mapping) and isinstance(pa.get("fallback_use"), Mapping):
                candidate_uses.append(pa["fallback_use"])
    for cell in data.get("cell_plan", ()) or ():
        if isinstance(cell, Mapping):
            inc = cell.get("incompatibility")
            if isinstance(inc, Mapping) and isinstance(inc.get("fallback_use"), Mapping):
                candidate_uses.append(inc["fallback_use"])

    anchored: set[str] = set()

    def _anchor_file(rel_file: str, sha: str, *, requires_scipy: bool) -> None:
        if sha in anchored:
            return
        blob = resolve_file_pinned_metric_bytes(
            rel_file=rel_file,
            expected_sha256=sha,
            requires_scipy=requires_scipy,
            record_root=record_root,
            store=store,
            prefer_cas_metrics=False,
            target_repo_roots=target_roots,
            reference_repo_roots=ref_roots,
        )
        store.put_bytes(blob)
        anchored.add(sha)

    for u in candidate_uses:
        m = u.get("metric")
        if isinstance(m, Mapping):
            parsed = parse_use_metric_spec(m, parity_mode=parity_mode)
            if parsed["source"] == "file_pinned":
                _anchor_file(
                    str(parsed["file"]),
                    str(parsed["sha256"]).lower(),
                    requires_scipy=bool(parsed["requires_scipy"]),
                )
        df = u.get("decision_function")
        if isinstance(df, str) and df.strip():
            parsed_df, df_issues = parse_decision_function_spec(df)
            if not df_issues and parsed_df.get("source") == "file_pinned":
                _anchor_file(
                    str(parsed_df["file"]),
                    str(parsed_df["sha256"]).lower(),
                    requires_scipy=False,
                )


@watching()
def declare_parity_record(
    decl_path: Path | str,
    *,
    parity_store: Path | str | None = None,
    repo_root: Path | None = None,
    verifier_toml: Path | str | None = None,
    require_verifier_toml: bool = False,
) -> DeclareResult:
    """Validate and write a declaration blob + HEAD metadata to the parity store."""
    path = Path(decl_path).resolve()
    raw_bytes, data = load_parsed_declaration(path)
    issues = validate_declaration(data, allow_draft=False)
    if issues:
        raise ParityValidationError(issues)

    verifier_verified = _check_cleanroom_verifier_toml(
        data,
        path,
        verifier_toml=verifier_toml,
        require_verifier_toml=require_verifier_toml,
    )

    record_id = validate_safe_store_segment(str(data["parity"]["record_id"]), "record_id")
    head_dir = Path(repo_root).resolve() if repo_root is not None else path.parent
    head_commit = _capture_git_head(head_dir)

    store, _res = require_parity_store(explicit=parity_store, start_dir=resolve_start_dir(path))
    _check_use_precedents(data, store)
    _check_spec_sha256_chain(record_id, data, store)
    _check_chained_record_cycles(record_id, data, store)
    _check_corpus_lists(data, store)
    _anchor_declared_file_pinned_metrics(data, record_root=path.parent, store=store)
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

    sessions_registered, sessions_bound = _session_report(store, record_id, data)

    stored_commit = str(ledger_payload.get("head_commit") or head_commit)
    return DeclareResult(
        record_id=record_id,
        declaration_sha256=decl_sha,
        head_commit=stored_commit,
        current_head_commit=head_commit,
        blob_path=blob_path,
        is_first_declaration=is_first,
        first_declaration_sha256=first_sha,
        verifier_toml_verified=verifier_verified,
        sessions_registered=sessions_registered,
        sessions_bound=sessions_bound,
    )


def _session_report(
    store: ParityStore, record_id: str, data: Mapping[str, Any]
) -> tuple[bool, bool]:
    """(registered, bound) for ``provenance.implementer_sessions``: a string equal to a ``session_key`` of
    the record is looked up with ``key_status``; any other string is legacy and gives (False, False)."""
    from bathos.parity.cleanroom_session import key_status

    prov = data.get("provenance")
    listed = (
        [s for s in (prov.get("implementer_sessions") or ()) if isinstance(s, str)]
        if isinstance(prov, Mapping)
        else []
    )
    if not listed:
        return False, False
    try:
        statuses = [key_status(store, record_id, s) for s in listed]
    except (ParityLedgerError, OSError, ValueError) as exc:
        # The declaration is already written; a ledger read error here must not undo that report.
        logger.warning(
            "session report for %s skipped, ledger could not be read: %s", record_id, exc
        )
        return False, False
    return all(st.registered for st in statuses), all(st.bound for st in statuses)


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
