"""Portable parity record export/import (WP58; spec 261123 §9.4.1, §12.2 WP58, D8).

Exports a verified parity record and its transitive parity-store dependencies into a
deterministic plain PAX ``.tar`` archive carrying a sibling ``portable_manifest.json``
(keeping ``parity_bundle.v1`` ``bundle_sha256`` byte-identical per D8).

Imports perform a hardened single-pass pre-scan (refusing symlinks, hardlinks,
non-regular files, traversal/backslashes/NUL/duplicates, undeclared members, and any
checksum mismatch) into an isolated staging directory before atomically installing into
``--parity-store`` and running clean-shell ``verify_parity_report`` with no ``.bth.toml``,
no external ledger, and no live run catalog.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import shutil
import tarfile
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict
from dataclasses import fields as dc_fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import bathos
from bathos.config import default_catalog_dir
from bathos.parity.badge import display_badge
from bathos.parity.control_choice import controls_statement, stated_controls
from bathos.parity.declare import _load_declaration_blob_by_prefix, load_parsed_declaration
from bathos.parity.discrepancy import collect_discrepancy_run_ids, parse_discrepancies_toml
from bathos.parity.evidence import load_cell_evidence_for_record
from bathos.parity.evidence_pins import not_pinned_lines
from bathos.parity.graded_by import (
    current_stamp,
    describe,
    graded_line,
    run_by_lines,
    stamp_of,
)
from bathos.parity.grader import (
    PortableReplayContext,
    _load_run_supersession_edges,
    _load_runs_by_id,
    _resolve_record_project_slug,
    _resolve_weights_artifact_path,
    controls_that_count_instead,
)
from bathos.parity.history import (
    IMPORT_MARKER_SUFFIX,
    IMPORTED_DIR,
    PROVENANCE_DIR,
    is_imported_file,
)
from bathos.parity.judgement import judgement_root
from bathos.parity.ledger import (
    KIND_DECLARATION,
    LEDGER_DIRNAME,
    _entry_path,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.not_established import not_established_note
from bathos.parity.pathdisplay import display_path
from bathos.parity.receipts import (
    RECEIPTS_DIR,
    read_receipts,
    receipt_paths,
    receipt_run_ids,
    record_id_of_receipt_path,
)
from bathos.parity.report import (
    ParityReportVerifyError,
    _discover_companion_decl_path,
    _discover_companion_result_path,
    load_pinned_audit,
    verify_parity_report,
)
from bathos.parity.schema import canonical_json, is_sha256_hex, parse_base_record_ref
from bathos.parity.store import (
    ParityStore,
    atomic_write_bytes,
    require_parity_store,
    resolve_start_dir,
    validate_safe_store_segment,
)
from bathos.schema import Run
from bathos.validity import ValidityResult, resolve_validity

logger = logging.getLogger(__name__)

PORTABLE_MANIFEST_FILENAME = "portable_manifest.json"
PORTABLE_SCHEMA_VERSION = "portable_record.v1"
# Written only when the bundle carries parity-run receipts; 0.24.0 refuses it before writing.
PORTABLE_SCHEMA_VERSION_RECEIPTS = "portable_record.v1.1"
IMPORT_LOCK_FILENAME = ".import.lock"
_MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 1024 * 1024
_VALID_RUN_FIELDS = frozenset(f.name for f in dc_fields(Run))


class PortableRecordError(RuntimeError):
    """Raised when portable record export or import fails validation."""


class PortableSecurityError(PortableRecordError):
    """Raised when a portable archive violates tar hardening or integrity checks."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_tar_member_path(raw_name: str, *, pax_path: str | None = None) -> str:
    """Validate that a tar member path is a normalized relative POSIX path without traversal."""
    candidates = [raw_name]
    if pax_path is not None:
        if pax_path != raw_name:
            raise PortableSecurityError(
                f"PAX path header {pax_path!r} disagrees with tar header name {raw_name!r}"
            )
        candidates.append(pax_path)

    for name in candidates:
        if not isinstance(name, str) or not name:
            raise PortableSecurityError(f"Empty tar member path: {name!r}")
        if "\x00" in name:
            raise PortableSecurityError(f"NUL byte in tar member path: {name!r}")
        if "\\" in name:
            raise PortableSecurityError(f"Backslash not allowed in tar member path: {name!r}")
        if name.startswith("/") or name.endswith("/"):
            raise PortableSecurityError(
                f"Absolute or trailing-slash tar member path forbidden: {name!r}"
            )
        parts = name.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise PortableSecurityError(
                f"Path traversal or empty segment in tar member path: {name!r}"
            )
        norm = posixpath.normpath(name)
        if norm != name:
            raise PortableSecurityError(
                f"Non-canonical tar member path {name!r} (normalized {norm!r})"
            )
    return raw_name


def _validate_store_rel_path(rel_path: str) -> str:
    """Validate that a relative path under parity store has no traversal or unsafe segments."""
    norm = _validate_tar_member_path(rel_path)
    parts = norm.split("/")
    for seg in parts:
        if seg in ("", ".", ".."):
            raise PortableSecurityError(f"Unsafe store relative path: {rel_path!r}")
    return norm


# The store paths export writes, besides results/ (see _chained_base_ids). ``{rid}`` is the
# bundle's own record.
_EXPORTED_STORE_PATHS = (
    r"(?P<head>[0-9a-f]{2})/(?P=head)[0-9a-f]{62}",
    r"declarations/.+",  # base and prior records too; all of them go in the import list
    r"(?:evidence|ablations|negative_controls)/{rid}/.+",
    r"discrepancies/{rid}/snapshots\.jsonl",
    r"(?:judgements/)?ledger/entry_[0-9]+\.parquet",
    r"(?:pins|loaded|drifts|proving|basis_evidence)/[^/]+\.json",
    r"registries/[^/]+/manifest\.json",
    r"bundles/{rid}\.parity\.bundle\.json",
)


def _chained_base_ids(
    declaration: bytes, members: Mapping[str, Path], record_id: str
) -> set[str]:
    """The records *declaration* chains to, directly or through bundled base declarations."""

    def parse(data: bytes) -> Mapping[str, Any]:
        try:
            return tomllib.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            return {}

    by_record: dict[str, list[Mapping[str, Any]]] = {}
    for rel, path in members.items():
        if re.fullmatch(_EXPORTED_STORE_PATHS[0], rel):
            doc = parse(path.read_bytes())
            parity = doc.get("parity")
            if isinstance(parity, Mapping):
                by_record.setdefault(str(parity.get("record_id") or ""), []).append(doc)
    found: set[str] = set()
    queue = [parse(declaration)]
    while queue:
        for ref in queue.pop().get("reference", ()) or ():
            if not isinstance(ref, Mapping) or ref.get("kind") != "chained_record":
                continue
            ident = ref.get("identity")
            base = str(ident.get("base_record") or "") if isinstance(ident, Mapping) else ""
            base = base.split("@", 1)[0].strip()
            if base and base != record_id and base not in found:
                found.add(base)
                queue.extend(by_record.get(base, []))
    return found


def _refuse_unexported_members(
    manifest: Mapping[str, Any],
    staged: Mapping[str, tuple[Path, str, int]],
    expected_members: Mapping[str, Mapping[str, Any]],
    record_id: str,
) -> None:
    """Refuse a store member that export does not write.

    Verification reads only the three record files, so anything else a bundle could put in
    reports/, results/, imported/ or import_provenance/ would reach the store unchecked.
    """
    members = {
        _validate_store_rel_path(str(meta["store_rel_path"])): staged[tp][0]
        for tp, meta in expected_members.items()
        if meta.get("store_rel_path") is not None
    }
    rid = re.escape(record_id)
    shapes = [s.replace("{rid}", rid) for s in _EXPORTED_STORE_PATHS]
    bases: set[str] | None = None
    for rel, path in sorted(members.items()):
        receipt_ids = record_id_of_receipt_path(rel)
        if receipt_ids is not None and receipt_ids[0] == record_id:
            _check_receipt(manifest, path, rel, record_id, receipt_ids[1])
            continue
        if any(re.fullmatch(s, rel) for s in shapes):
            continue
        result = re.fullmatch(r"results/([^/]+)\.json", rel)
        if result is None:
            raise PortableSecurityError(f"Store member {rel!r} is not a path export writes")
        if bases is None:
            decl_path = staged[str(manifest["record_files"]["declaration"]["tar_path"])][0]
            bases = _chained_base_ids(decl_path.read_bytes(), members, record_id)
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = None
        base = result.group(1)
        if base not in bases or not isinstance(body, Mapping) or body.get("record_id") != base:
            raise PortableSecurityError(
                f"Store member {rel!r} is not the result of a chained base of {record_id!r}"
            )


def _check_receipt(
    manifest: Mapping[str, Any], path: Path, rel: str, record_id: str, run_id: str
) -> None:
    """A receipt must be what its path says, in a bundle that declares it carries receipts."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = None
    if (
        manifest.get("schema_version") != PORTABLE_SCHEMA_VERSION_RECEIPTS
        or not isinstance(body, Mapping)
        or body.get("record_id") != record_id
        or (run_id and run_id not in receipt_run_ids(body))
    ):
        raise PortableSecurityError(f"Store member {rel!r} is not a run receipt of {record_id!r}")


def _serialize_run(run: Run) -> dict[str, Any]:
    raw = asdict(run)
    ts = raw.get("timestamp")
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        raw["timestamp"] = dt.astimezone(UTC).isoformat()
    else:
        raw["timestamp"] = str(ts)
    raw["source"] = "exporter_statement"
    return raw


def _deserialize_run(obj: Mapping[str, Any]) -> Run:
    if not isinstance(obj, Mapping):
        raise PortableRecordError("Portable manifest run_record must be an object")
    kwargs: dict[str, Any] = {}
    for key, val in obj.items():
        if key not in _VALID_RUN_FIELDS:
            continue
        if key == "timestamp":
            dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            kwargs[key] = dt
        else:
            kwargs[key] = val
    return Run(**kwargs)


def _serialize_validity(val: ValidityResult) -> dict[str, Any]:
    return asdict(val)


def _deserialize_validity(obj: Mapping[str, Any]) -> ValidityResult:
    if not isinstance(obj, Mapping):
        raise PortableRecordError("Portable manifest validity_record must be an object")
    return ValidityResult(
        run_id=str(obj["run_id"]),
        state=str(obj["state"]),
        reason=obj.get("reason"),
        replacement_id=obj.get("replacement_id"),
        version_source=str(obj["version_source"]),
        evidence_tier=str(obj["evidence_tier"]),
        is_hidden=bool(obj["is_hidden"]),
        defect_id=obj.get("defect_id"),
        defect_revision=obj.get("defect_revision"),
        estimand_marker=obj.get("estimand_marker"),
    )


def _exported_by_line(stamp: Any) -> str:
    text = describe(stamp)
    return f"exported by bathos {text}" if text else "exported by an unknown bathos version"


def imported_replay_context(
    result_path: Path | str, store_root: Path
) -> PortableReplayContext | None:
    """What ``parity import`` replayed *result_path* with, so that a later replay agrees with it.

    ``None`` unless the file came from a bundle (:func:`~bathos.parity.history.is_imported_file`)
    and is still, byte for byte, the result its saved manifest names. A result graded or edited
    in this store is replayed as a local one.
    """
    path = Path(result_path).resolve()
    if not path.is_file() or not is_imported_file(path, Path(store_root) / IMPORTED_DIR):
        return None
    try:
        manifest = read_imported_manifest(path.parent)
    except PortableRecordError:
        return None
    if manifest is None:
        return None
    if str(manifest["result_sha256"]).lower() != hashlib.sha256(path.read_bytes()).hexdigest():
        return None
    # A weights file that is here is hashed, whatever the manifest says about sending it.
    weights_path = _imported_weights_file(path.parent, manifest)
    if weights_path is None and _weights_were_sent(manifest):
        # The expected place, present or not: a lost weights file is refused, not waved through.
        name = posixpath.basename(str(manifest["weights"].get("tar_path") or ""))
        weights_path = path.parent / "weights" / _safe_filename(name, "weights")
    ctx = portable_replay_context_from_manifest(
        manifest, weights_included=weights_path is not None, weights_local_path=weights_path
    )
    # Only an import replays around withheld members, and it says which. A later replay
    # still needs their bytes.
    return dataclasses.replace(ctx, withheld_shas=frozenset(), withheld_reasons={})



#: What ``parity import`` and every later command say about weights that no one could hash.
WEIGHTS_NOT_CHECKED = (
    "weights artifact hash check skipped (weights omitted on export; digests kept)"
)


def _weights_were_sent(manifest: Mapping[str, Any]) -> bool:
    weights = manifest.get("weights")
    return isinstance(weights, Mapping) and bool(weights.get("included"))


def _imported_declaration_weights(record_dir: Path, manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    """``[implementation.weights]`` of the declaration saved beside an import, or ``{}``."""
    try:
        name = str(manifest["record_files"]["declaration"]["filename"])
        decl_path = record_dir / _safe_filename(name, "declaration")
        decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError, PortableRecordError):
        return {}
    impl = decl.get("implementation")
    weights = impl.get("weights") if isinstance(impl, Mapping) else None
    return weights if isinstance(weights, Mapping) else {}


def _imported_weights_file(record_dir: Path, manifest: Mapping[str, Any]) -> Path | None:
    """The weights file among an import's files, whether or not the manifest says one was sent."""
    folder = record_dir / "weights"
    if not folder.is_dir():
        return None
    weights = manifest.get("weights")
    named = [
        weights.get("tar_path") if isinstance(weights, Mapping) else None,
        _imported_declaration_weights(record_dir, manifest).get("artifact_path"),
    ]
    for raw in named:
        base = posixpath.basename(str(raw or ""))
        if base and base not in (".", "..") and (folder / base).is_file():
            return folder / base
    return next((p for p in sorted(folder.iterdir()) if p.is_file()), None)


def weights_not_checked(record_dir: Path, manifest: Mapping[str, Any]) -> bool:
    """True when the record declares weights and the import holds none to hash."""
    weights = manifest.get("weights")
    declared = bool(isinstance(weights, Mapping) and weights.get("present")) or bool(
        _imported_declaration_weights(record_dir, manifest)
    )
    return (
        declared
        and not _weights_were_sent(manifest)
        and _imported_weights_file(record_dir, manifest) is None
    )


def withheld_line(manifest: Mapping[str, Any]) -> str | None:
    """One line naming what the exporter withheld, or ``None``."""
    named: dict[tuple[str, str], str] = {}
    for w in manifest.get("withheld") or ():
        if not isinstance(w, Mapping) or w.get("section") == "weights":
            continue  # weights have their own line, when no file of them is here to hash
        section = str(w.get("section") or "member")
        sha = str(w.get("sha256") or "")[:12]
        # The words come from an imported bundle: keep them on one line.
        text = f"{section} {sha} ({w.get('reason') or ''})"
        named[(section, sha)] = "".join(c if c.isprintable() else " " for c in text)
    return f"withheld on export: {'; '.join(named.values())}" if named else None


def _import_beside(record_file: Path | str, store_root: Path | str) -> tuple[Path, dict[str, Any]] | None:
    """``(folder, manifest)`` when *record_file* sits in an import whose result is unchanged."""
    path = Path(record_file).resolve()
    if not path.is_file() or not is_imported_file(path, Path(store_root) / IMPORTED_DIR):
        return None
    try:
        manifest = read_imported_manifest(path.parent)
        if manifest is None:
            return None
        name = str(manifest["record_files"]["result"]["filename"])
        result = path.parent / _safe_filename(name, "result")
        same = str(manifest["result_sha256"]).lower() == hashlib.sha256(result.read_bytes()).hexdigest()
    except (OSError, KeyError, TypeError, PortableRecordError):
        return None
    return (path.parent, manifest) if same else None


def not_checked_lines(
    record_file: Path | str,
    *,
    parity_store: Path | str | None = None,
    start_dir: Path | str | None = None,
) -> list[str]:
    """What a check of a record could not cover, in the words ``parity import`` uses.

    *record_file* is the record's result or report. For any record, the evidence files its grade
    did not pin; for an imported one, also what the exporter did not send.
    """
    store, _ = require_parity_store(
        explicit=parity_store, start_dir=resolve_start_dir(Path(start_dir or record_file))
    )
    return not_checked_in_store(record_file, store.root)


def not_checked_in_store(record_file: Path | str, store_root: Path | str) -> list[str]:
    """:func:`not_checked_lines` for a caller that has the store already."""
    unpinned = not_pinned_lines(_result_of(Path(record_file), Path(store_root)))
    found = _import_beside(record_file, store_root)
    if found is None:
        return unpinned
    record_dir, manifest = found
    lines = [WEIGHTS_NOT_CHECKED] if weights_not_checked(record_dir, manifest) else []
    line = withheld_line(manifest)
    return lines + ([line] if line else []) + unpinned


def _result_of(record_file: Path, store_root: Path) -> dict[str, Any]:
    """The result in *record_file*, or the one that the report in it names; else empty."""
    try:
        obj = json.loads(record_file.read_bytes())
        if not isinstance(obj, dict) or "grade_inputs" in obj:
            return obj if isinstance(obj, dict) else {}
        sha = str(obj.get("result_sha256") or "").lower()
        store = ParityStore(store_root)
        folder = record_file.parent
        twin = folder / record_file.name.replace(".report.json", ".result.json")
        # The likely places first: a folder of many records is hashed only when they fail.
        for path in (twin, *(() if store.has(sha) else folder.glob("*.parity.result.json"))):
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
                raw = path.read_bytes()
                break
        else:
            raw = store.get_bytes(sha)
        result = json.loads(raw)
    except (OSError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def imported_withheld_reasons(record_file: Path | str, store_root: Path | str) -> dict[str, str]:
    """``{sha256: reason}`` for the members withheld from the import that *record_file* is in."""
    found = _import_beside(record_file, store_root)
    if found is None:
        return {}
    return {
        str(w.get("sha256") or "").lower(): str(w.get("reason") or "").strip()
        for w in found[1].get("withheld") or ()
        if isinstance(w, Mapping) and w.get("sha256") and str(w.get("reason") or "").strip()
    }


def imported_withheld_line(record_file: Path | str, store_root: Path | str) -> str | None:
    """:func:`withheld_line` for the import that *record_file* is in, to name in a refusal."""
    found = _import_beside(record_file, store_root)
    return withheld_line(found[1]) if found else None

def portable_replay_context_from_manifest(
    manifest: Mapping[str, Any],
    *,
    weights_included: bool | None = None,
    weights_local_path: Path | None = None,
) -> PortableReplayContext:
    """Build a clean-shell ``PortableReplayContext`` from a WP58 ``portable_manifest.json``."""
    if not isinstance(manifest, Mapping):
        raise PortableRecordError("portable_manifest.json must be a JSON object")
    project_slug = str(manifest.get("project_slug") or "").strip()
    if not project_slug:
        raise PortableRecordError("portable_manifest.json missing non-empty project_slug")
    runs_by_id = {
        run.id: run
        for run in (
            _deserialize_run(r) for r in (manifest.get("run_records") or ()) if isinstance(r, Mapping)
        )
    }
    validity_by_id = {
        v.run_id: v
        for v in (
            _deserialize_validity(vr)
            for vr in (manifest.get("validity_records") or ())
            if isinstance(vr, Mapping)
        )
    }
    edges = tuple(
        (str(e[0]), str(e[1]), str(e[2]))
        for e in (manifest.get("run_supersession_edges") or ())
        if isinstance(e, Sequence) and not isinstance(e, (str, bytes)) and len(e) >= 3
    )
    withheld_reasons = {
        str(w["sha256"]).strip().lower(): str(w["reason"]).strip()
        for w in (manifest.get("withheld") or ())
        if isinstance(w, Mapping)
        and str(w.get("section", "")) != "weights"
        and str(w.get("sha256") or "").strip()
    }
    raw_weights = manifest.get("weights")
    weights_obj: Mapping[str, Any] = raw_weights if isinstance(raw_weights, Mapping) else {}
    try:
        controls = stated_controls(manifest.get("negative_controls"))
    except ValueError as exc:
        raise PortableRecordError(f"portable_manifest.json: {exc}") from exc
    included = bool(weights_obj.get("included")) if weights_included is None else bool(weights_included)
    return PortableReplayContext(
        project_slug=project_slug,
        runs_by_id=runs_by_id,
        validity_by_id=validity_by_id,
        run_supersession_edges=edges,
        withheld_shas=frozenset(withheld_reasons),
        withheld_reasons=withheld_reasons,
        weights_included=included,
        weights_local_path=weights_local_path,
        weights_metadata=weights_obj.get("metadata")
        if isinstance(weights_obj.get("metadata"), Mapping)
        else None,
        controls=controls,
    )


def _normalize_withheld_arg(
    withheld_members: Mapping[str, str] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, str]:
    """Normalize ``withheld_members`` to ``{lowercase_sha256: non_empty_reason}``."""
    out: dict[str, str] = {}
    if withheld_members is None:
        return out
    if isinstance(withheld_members, Mapping):
        items = [(str(k), v) for k, v in withheld_members.items()]
    elif isinstance(withheld_members, Sequence) and not isinstance(withheld_members, (str, bytes)):
        items = []
        for idx, entry in enumerate(withheld_members):
            if not isinstance(entry, Mapping):
                raise ValueError(f"withheld_members[{idx}] must be a mapping")
            sha_val = entry.get("sha256") or entry.get("digest") or entry.get("canonical_digest")
            if not isinstance(sha_val, str):
                raise ValueError(f"withheld_members[{idx}] missing sha256")
            items.append((sha_val, entry.get("reason")))
    else:
        raise TypeError("withheld_members must be a mapping or sequence of mappings")

    for raw_sha, raw_reason in items:
        sha = raw_sha.strip().lower()
        if not is_sha256_hex(sha):
            raise ValueError(f"Invalid sha256 in withheld_members: {raw_sha!r}")
        if not isinstance(raw_reason, str) or not raw_reason.strip():
            raise ValueError(f"Withheld member {sha} requires a non-empty reason")
        out[sha] = raw_reason.strip()
    return out


def _collect_sealed_dump_case_blobs(store: ParityStore, dump_sha: str, out_blobs: set[str]) -> None:
    """If *dump_sha* is a ``sealed_dump.v1`` manifest, also collect all case bundle blobs."""
    if not is_sha256_hex(dump_sha):
        return
    try:
        raw = store.get_bytes(dump_sha)
    except (FileNotFoundError, ValueError, OSError):
        return
    if not raw.lstrip().startswith(b"{"):
        return
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(parsed, Mapping) or parsed.get("schema_version") != "sealed_dump.v1":
        return
    cases = parsed.get("cases")
    if not isinstance(cases, Mapping):
        return
    for case_entry in cases.values():
        if isinstance(case_entry, Mapping):
            bsha = case_entry.get("bundle_sha256")
            if isinstance(bsha, str) and is_sha256_hex(bsha.strip().lower()):
                out_blobs.add(bsha.strip().lower())


def _add_blob(value: Any, store: ParityStore, withheld: set[str], out_blobs: set[str]) -> None:
    """Add a blob a record names, if it is a digest the exporter holds and did not withhold.

    A named blob the exporter does not hold is left out: the import-side replay then refuses.
    """
    if isinstance(value, str):
        sha = value.strip().lower()
        if is_sha256_hex(sha) and sha not in withheld and store.has(sha):
            out_blobs.add(sha)


def _collect_evidence_blobs(
    store: ParityStore, manifest: Mapping[str, Any], withheld: set[str], out_blobs: set[str]
) -> None:
    """The array bundles, reference dump and inputs one cell evidence manifest names.

    The T3 ``arrays`` section lists only pooled arrays, so a per-input cell's bundles are named
    here. The T3 manifest itself is not changed: its digest is part of existing reports.
    """
    for key in ("ours_bundle_sha256", "reference_bundle_sha256"):
        _add_blob(manifest.get(key), store, withheld, out_blobs)
    dump = manifest.get("reference_dump_sha256")
    _add_blob(dump, store, withheld, out_blobs)
    if isinstance(dump, str) and dump.strip().lower() in out_blobs:
        _collect_sealed_dump_case_blobs(store, dump.strip().lower(), out_blobs)
    inputs = manifest.get("input_sha256")
    if isinstance(inputs, Mapping):
        for side in inputs.values():
            if isinstance(side, Sequence) and not isinstance(side, (str, bytes)):
                for sha in side:
                    _add_blob(sha, store, withheld, out_blobs)


def _stored_declaration(store: ParityStore, sha: Any) -> Mapping[str, Any]:
    """The declaration blob *sha*, parsed, or ``{}``."""
    if not isinstance(sha, str) or not is_sha256_hex(sha.strip().lower()):
        return {}
    if not store.has(sha.strip().lower()):
        return {}
    return tomllib.loads(store.get_bytes(sha.strip().lower()).decode("utf-8"))


def _safe_filename(name: str, label: str) -> str:
    if not name or "/" in name or "\\" in name or "\x00" in name or name in (".", ".."):
        raise PortableRecordError(f"Unsafe filename for {label}: {name!r}")
    return name


def _build_deterministic_pax_tar(entries: Sequence[tuple[str, bytes]]) -> bytes:
    """Write a deterministic plain PAX ``.tar`` from ``(tar_path, data)`` pairs."""
    sorted_entries = sorted(entries, key=lambda item: item[0])
    seen: set[str] = set()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for tar_path, payload in sorted_entries:
            norm_path = _validate_tar_member_path(tar_path)
            if norm_path in seen:
                raise PortableRecordError(f"Duplicate tar path during export: {norm_path!r}")
            seen.add(norm_path)
            info = tarfile.TarInfo(name=norm_path)
            info.size = len(payload)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mode = 0o644
            info.type = tarfile.REGTYPE
            info.pax_headers = {}
            tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def export_portable_record(
    report_path: Path | str,
    out_path: Path | str,
    *,
    result_path: Path | str | None = None,
    decl_path: Path | str | None = None,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    include_weights: bool = False,
    withheld_members: Mapping[str, str] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify a parity report and export a deterministic portable PAX ``.tar`` record (WP58).

    Runs ``verify_parity_report`` first and refuses on any failure. Keeps ``parity_bundle.v1``
    (``bundle_sha256``) byte-identical per D8 and stores replay metadata in sibling
    ``portable_manifest.json``.
    """
    rpath = Path(report_path).resolve()
    verify_info = verify_parity_report(
        rpath,
        result_path=result_path,
        decl_path=decl_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
    )

    report_bytes = rpath.read_bytes()
    report_obj = json.loads(report_bytes.decode("utf-8"))
    report_sha = _sha256_bytes(report_bytes)

    res_p = (
        Path(result_path).resolve()
        if result_path is not None
        else _discover_companion_result_path(rpath, report_obj)
    )
    if res_p is None or not res_p.is_file():
        raise ParityReportVerifyError(f"Cannot locate companion *.parity.result.json for {rpath}")
    dpath = (
        Path(decl_path).resolve()
        if decl_path is not None
        else _discover_companion_decl_path(rpath, res_p, report_obj)
    )
    if dpath is None or not dpath.is_file():
        raise ParityReportVerifyError(f"Cannot locate companion *.parity.bth.toml for {rpath}")

    res_bytes = res_p.read_bytes()
    result_obj = json.loads(res_bytes.decode("utf-8"))
    result_sha = _sha256_bytes(res_bytes)

    raw_decl_bytes, declaration = load_parsed_declaration(dpath)
    decl_sha = _sha256_bytes(raw_decl_bytes)
    record_id = validate_safe_store_segment(str(report_obj["record_id"]), "record_id")

    store, _store_res = require_parity_store(
        explicit=parity_store, start_dir=resolve_start_dir(dpath)
    )
    cat_dir: Path | None = None
    if catalog_dir is not None:
        cat_dir = Path(catalog_dir).resolve()
    elif os.environ.get("BTH_CATALOG_DIR"):
        cat_dir = Path(os.environ["BTH_CATALOG_DIR"]).resolve()
    else:
        cat_dir = default_catalog_dir()

    project_slug = _resolve_record_project_slug(dpath, declaration)

    bundle_sha = str(report_obj["bundle_sha256"])
    bundle_bytes = store.get_bytes(bundle_sha)
    t3_manifest = json.loads(bundle_bytes.decode("utf-8"))

    withheld_arg_map = _normalize_withheld_arg(withheld_members)
    known_t3_shas: dict[str, str] = {}
    canon_to_bundle: dict[str, str] = {}
    absent_entries: list[dict[str, Any]] = []
    withheld_entries: list[dict[str, Any]] = []
    withheld_cas_shas: set[str] = set()

    active_metric_shas: set[str] = set()
    raw_decl_metrics = result_obj.get("declared_metrics")
    if isinstance(raw_decl_metrics, Mapping):
        for dm in raw_decl_metrics.values():
            if isinstance(dm, Mapping) and isinstance(dm.get("sha256"), str):
                s = dm["sha256"].strip().lower()
                if is_sha256_hex(s):
                    active_metric_shas.add(s)
    for item in t3_manifest.get("metric_artifacts", ()) or ():
        if not isinstance(item, Mapping):
            continue
        raw_sha = item.get("sha256")
        sha_norm = raw_sha.strip().lower() if isinstance(raw_sha, str) and raw_sha.strip() else ""
        if sha_norm and is_sha256_hex(sha_norm):
            active_metric_shas.add(sha_norm)
        if item.get("status") == "withheld":
            raise PortableRecordError(
                f"METRIC_ARTIFACT_WITHHELD: cannot export record with withheld metric_artifacts member {sha_norm}"
            )

    for section, sha_key in (
        ("declarations", "sha256"),
        ("inputs", "sha256"),
        ("arrays", "bundle_sha256"),
        ("sealed_dumps", "dump_sha256"),
        ("env_blobs", "sha256"),
    ):
        for item in t3_manifest.get(section, []):
            if not isinstance(item, Mapping):
                continue
            status = item.get("status")
            raw_sha = item.get(sha_key)
            sha_norm = (
                raw_sha.strip().lower() if isinstance(raw_sha, str) and raw_sha.strip() else ""
            )
            if sha_norm and is_sha256_hex(sha_norm):
                known_t3_shas[sha_norm] = section
            if section == "arrays" and isinstance(item.get("canonical_digest"), str) and sha_norm:
                canon_to_bundle[item["canonical_digest"].strip().lower()] = sha_norm
            if status == "absent":
                absent_entries.append({"section": section, **dict(item)})
            elif status == "withheld":
                reason = str(item.get("reason", "")).strip()
                if not reason:
                    raise PortableRecordError(f"Withheld T3 member {sha_norm} missing reason")
                withheld_cas_shas.add(sha_norm)
                withheld_entries.append({"section": section, "sha256": sha_norm, "reason": reason})

    # Resolve canonical_digest -> bundle_sha256 in withheld_arg_map if applicable, and verify all shas known.
    weights_sec = declaration.get("implementation", {}).get("weights")
    weights_sha_norm = (
        str(weights_sec.get("artifact_sha256", "")).strip().lower()
        if isinstance(weights_sec, Mapping) and isinstance(weights_sec.get("artifact_sha256"), str)
        else None
    )

    resolved_withheld_reasons: dict[str, tuple[str, str]] = {}
    for req_sha, reason in sorted(withheld_arg_map.items()):
        if req_sha in active_metric_shas:
            raise PortableRecordError(
                f"METRIC_ARTIFACT_WITHHELD: cannot withhold active metric artifact sha256 {req_sha!r}"
            )
        if req_sha in known_t3_shas:
            resolved_withheld_reasons[req_sha] = (known_t3_shas[req_sha], reason)
        elif req_sha in canon_to_bundle:
            bsha = canon_to_bundle[req_sha]
            resolved_withheld_reasons[bsha] = ("arrays", reason)
        elif weights_sha_norm and req_sha == weights_sha_norm:
            resolved_withheld_reasons[req_sha] = ("weights", reason)
        else:
            raise PortableRecordError(
                f"Withheld member digest {req_sha!r} is not referenced by record {record_id!r}"
            )

    existing_withheld_shas = {w["sha256"] for w in withheld_entries}
    for w_sha, (section, reason) in sorted(resolved_withheld_reasons.items()):
        if section != "weights":
            withheld_cas_shas.add(w_sha)
        if w_sha not in existing_withheld_shas:
            withheld_entries.append({"section": section, "sha256": w_sha, "reason": reason})
            existing_withheld_shas.add(w_sha)

    withheld_entries.sort(key=lambda e: (str(e.get("section", "")), str(e.get("sha256", ""))))

    # Collect CAS blobs and store files
    cas_shas: set[str] = {bundle_sha, decl_sha}
    dual_display = result_obj.get("dual_display_result")
    if isinstance(dual_display, Mapping):
        dual_sha = dual_display.get("declaration_sha256")
        if isinstance(dual_sha, str) and is_sha256_hex(dual_sha.strip().lower()):
            cas_shas.add(dual_sha.strip().lower())

    active_metric_shas: set[str] = set()
    raw_decl_metrics = result_obj.get("declared_metrics")
    if isinstance(raw_decl_metrics, Mapping):
        for dm in raw_decl_metrics.values():
            if isinstance(dm, Mapping) and isinstance(dm.get("sha256"), str):
                s = dm["sha256"].strip().lower()
                if is_sha256_hex(s):
                    active_metric_shas.add(s)
    for item in t3_manifest.get("metric_artifacts", ()) or ():
        if not isinstance(item, Mapping):
            continue
        raw_sha = item.get("sha256")
        sha_norm = raw_sha.strip().lower() if isinstance(raw_sha, str) and raw_sha.strip() else ""
        if sha_norm and is_sha256_hex(sha_norm):
            active_metric_shas.add(sha_norm)
        if item.get("status") == "withheld":
            raise PortableRecordError(
                f"METRIC_ARTIFACT_WITHHELD: cannot export record with withheld metric_artifacts member {sha_norm}"
            )

    for section, sha_key in (
        ("declarations", "sha256"),
        ("inputs", "sha256"),
        ("arrays", "bundle_sha256"),
        ("sealed_dumps", "dump_sha256"),
        ("env_blobs", "sha256"),
    ):
        for item in t3_manifest.get(section, []):
            if not isinstance(item, Mapping) or item.get("status") != "present":
                continue
            raw_sha = item.get(sha_key)
            if isinstance(raw_sha, str) and is_sha256_hex(raw_sha.strip().lower()):
                s = raw_sha.strip().lower()
                if s not in withheld_cas_shas:
                    cas_shas.add(s)
                    if section == "sealed_dumps":
                        _collect_sealed_dump_case_blobs(store, s, cas_shas)
    for item in t3_manifest.get("metric_artifacts", ()) or ():
        if not isinstance(item, Mapping):
            continue
        if item.get("status") == "absent":
            absent_entries.append({"section": "metric_artifacts", **dict(item)})
            continue
        if item.get("status") == "present":
            raw_sha = item.get("sha256")
            if isinstance(raw_sha, str) and is_sha256_hex(raw_sha.strip().lower()):
                s = raw_sha.strip().lower()
                if s in withheld_cas_shas:
                    raise PortableRecordError(
                        f"METRIC_ARTIFACT_WITHHELD: cannot withhold active metric artifact sha256 {s!r}"
                    )
                cas_shas.add(s)

    # Basis-evidence sealed dumps in tolerances
    for tol in declaration.get("tolerance", ()) or ():
        if isinstance(tol, Mapping):
            be = tol.get("basis_evidence")
            if isinstance(be, Mapping):
                b_sha = be.get("dump_sha256")
                if isinstance(b_sha, str) and is_sha256_hex(b_sha.strip().lower()):
                    s = b_sha.strip().lower()
                    if s not in withheld_cas_shas:
                        cas_shas.add(s)
                        _collect_sealed_dump_case_blobs(store, s, cas_shas)

    # Chained record base results & declarations (transitive BFS with cycle guard)
    extra_store_files: dict[str, tuple[bytes, str]] = {}
    chained_queue: list[Mapping[str, Any]] = [
        ref
        for ref in (declaration.get("reference", ()) or ())
        if isinstance(ref, Mapping) and ref.get("kind") == "chained_record"
    ]
    seen_chained: set[tuple[str, str]] = set()
    while chained_queue:
        ref = chained_queue.pop(0)
        ident = ref.get("identity")
        if not isinstance(ident, Mapping):
            continue
        b_res_sha_raw = ident.get("base_result_sha256")
        b_res_sha = (
            b_res_sha_raw.strip().lower()
            if isinstance(b_res_sha_raw, str) and is_sha256_hex(b_res_sha_raw.strip().lower())
            else ""
        )
        base_rec_raw = ident.get("base_record")
        base_id = ""
        base_sha12 = ""
        if isinstance(base_rec_raw, str) and base_rec_raw.strip():
            try:
                base_id, base_sha12 = parse_base_record_ref(base_rec_raw)
            except ValueError:
                base_id = base_rec_raw.split("@", 1)[0]
                base_sha12 = ""
        visit_k = (base_id, b_res_sha or base_sha12)
        if visit_k in seen_chained:
            continue
        seen_chained.add(visit_k)
        if b_res_sha:
            if b_res_sha not in withheld_cas_shas and store.has(b_res_sha):
                cas_shas.add(b_res_sha)
            elif base_id and not store.has(b_res_sha):
                cand = store.root / "results" / f"{base_id}.json"
                if cand.is_file():
                    rel = _validate_store_rel_path(f"results/{base_id}.json")
                    extra_store_files[rel] = (cand.read_bytes(), "chained_base_result")
        elif base_id:
            cand = store.root / "results" / f"{base_id}.json"
            if cand.is_file():
                rel = _validate_store_rel_path(f"results/{base_id}.json")
                extra_store_files[rel] = (cand.read_bytes(), "chained_base_result")
        if base_id:
            try:
                safe_bid = validate_safe_store_segment(base_id, "chained_base_id")
            except Exception:
                safe_bid = ""
            if safe_bid:
                b_decl_dir = store.root / "declarations" / safe_bid
                if b_decl_dir.is_dir():
                    for meta_file in sorted(b_decl_dir.glob("*.json")):
                        rel = _validate_store_rel_path(meta_file.relative_to(store.root).as_posix())
                        extra_store_files[rel] = (
                            meta_file.read_bytes(),
                            "chained_base_declaration_meta",
                        )
                        if meta_file.name != "first.json" and is_sha256_hex(meta_file.stem.lower()):
                            d_sha = meta_file.stem.lower()
                            if d_sha not in withheld_cas_shas and store.has(d_sha):
                                cas_shas.add(d_sha)
            if base_sha12:
                base_decl = _load_declaration_blob_by_prefix(store, base_id, base_sha12)
                if isinstance(base_decl, Mapping):
                    for next_ref in base_decl.get("reference", ()) or ():
                        if (
                            isinstance(next_ref, Mapping)
                            and next_ref.get("kind") == "chained_record"
                        ):
                            chained_queue.append(next_ref)

    # Discrepancies register CAS blob (WP44) & historical pre-results snapshot (#4128)
    disc_doc_for_runs: Mapping[str, Any] | None = None
    gi_map = result_obj.get("grade_inputs") or {}
    disc_sha_raw = gi_map.get("discrepancies_sha256")
    if isinstance(disc_sha_raw, str) and is_sha256_hex(disc_sha_raw.strip().lower()):
        disc_sha = disc_sha_raw.strip().lower()
        if disc_sha not in withheld_cas_shas and store.has(disc_sha):
            cas_shas.add(disc_sha)
            try:
                disc_doc_for_runs = parse_discrepancies_toml(store.get_bytes(disc_sha))
            except Exception:
                disc_doc_for_runs = None
    reg_disc_sha_raw = gi_map.get("registered_discrepancies_sha256")
    if isinstance(reg_disc_sha_raw, str) and is_sha256_hex(reg_disc_sha_raw.strip().lower()):
        reg_disc_sha = reg_disc_sha_raw.strip().lower()
        if reg_disc_sha not in withheld_cas_shas and store.has(reg_disc_sha):
            cas_shas.add(reg_disc_sha)
    safe_rid_disc = validate_safe_store_segment(record_id, "record_id")
    snap_jsonl = store.root / "discrepancies" / safe_rid_disc / "snapshots.jsonl"
    if snap_jsonl.is_file():
        rel_snap = _validate_store_rel_path(snap_jsonl.relative_to(store.root).as_posix())
        extra_store_files[rel_snap] = (snap_jsonl.read_bytes(), "discrepancy_snapshots")

    # Evidence manifests + blobs for this record
    manifests = load_cell_evidence_for_record(store, record_id)
    ev_dir = store.root / "evidence" / record_id
    if ev_dir.is_dir():
        for json_file in sorted(ev_dir.glob("*/*.json")):
            if json_file.name.startswith("."):
                continue
            rel = _validate_store_rel_path(json_file.relative_to(store.root).as_posix())
            extra_store_files[rel] = (json_file.read_bytes(), "evidence_index")
    for m in manifests:
        m_sha = m.get("manifest_sha256")
        if isinstance(m_sha, str) and is_sha256_hex(m_sha.strip().lower()):
            s = m_sha.strip().lower()
            if s not in withheld_cas_shas:
                cas_shas.add(s)
        ref_env = m.get("ref_env_blob_sha256")
        if isinstance(ref_env, str) and is_sha256_hex(ref_env.strip().lower()):
            s = ref_env.strip().lower()
            if s not in withheld_cas_shas:
                cas_shas.add(s)
        _collect_evidence_blobs(store, m, withheld_cas_shas, cas_shas)

    # The corpus list a per-input cell is graded against (the dual display may name another).
    dual_sha_c = dual_display.get("declaration_sha256") if isinstance(dual_display, Mapping) else None
    for plan_decl in (declaration, _stored_declaration(store, dual_sha_c)):
        for plan_cell in plan_decl.get("cell_plan", ()) or ():
            if isinstance(plan_cell, Mapping) and manifests:
                _add_blob(plan_cell.get("corpus_sha256"), store, withheld_cas_shas, cas_shas)

    # Counterfactual ablation manifests + blobs for this record (#4126)
    from bathos.parity.attribution import (
        iter_ablation_index_paths,
        load_ablation_evidence_for_record,
    )

    ablation_manifests = load_ablation_evidence_for_record(store, record_id)
    for ab_idx_path in iter_ablation_index_paths(store, record_id):
        rel_ab = _validate_store_rel_path(ab_idx_path.relative_to(store.root).as_posix())
        extra_store_files[rel_ab] = (ab_idx_path.read_bytes(), "ablation_index")
    for am in ablation_manifests.values():
        for sha_k in (
            "manifest_sha256",
            "ref_env_blob_sha256",
            "ours_bundle_sha256",
            "reference_bundle_sha256",
            "reference_dump_sha256",
            "corpus_sha256",
        ):
            raw_s = am.get(sha_k)
            if isinstance(raw_s, str) and is_sha256_hex(raw_s.strip().lower()):
                s = raw_s.strip().lower()
                if s not in withheld_cas_shas:
                    cas_shas.add(s)
        raw_inp = am.get("input_sha256")
        if isinstance(raw_inp, Mapping):
            for side_list in raw_inp.values():
                if isinstance(side_list, Sequence) and not isinstance(side_list, (str, bytes)):
                    for inp_s in side_list:
                        if isinstance(inp_s, str) and is_sha256_hex(inp_s.strip().lower()):
                            s = inp_s.strip().lower()
                            if s not in withheld_cas_shas:
                                cas_shas.add(s)
        raw_pi = am.get("per_input")
        if isinstance(raw_pi, Mapping):
            for pi_v in raw_pi.values():
                if not isinstance(pi_v, Mapping):
                    continue
                for side_k in ("ours", "reference"):
                    sobj = pi_v.get(side_k)
                    if isinstance(sobj, Mapping) and isinstance(sobj.get("arrays_sha256"), str):
                        s = sobj["arrays_sha256"].strip().lower()
                        if is_sha256_hex(s) and s not in withheld_cas_shas:
                            cas_shas.add(s)

    # Receipts of runs made by parity-run: no catalog holds those runs, so they travel here.
    receipt_run_set: set[str] = set()
    receipts_exported = False
    for receipt_path in receipt_paths(store.root, record_id):
        data = receipt_path.read_bytes()
        receipt = json.loads(data.decode("utf-8"))
        run_ids = receipt_run_ids(receipt)
        if not run_ids:
            continue
        # A pre-0.24.1 receipt is written under its first run's name, so that it never
        # collides with the single file an importer may already hold.
        safe_first = validate_safe_store_segment(run_ids[0], "run_id")
        rel = _validate_store_rel_path(f"{RECEIPTS_DIR}/{record_id}/{safe_first}.json")
        if receipt_path.parent.name == record_id:
            rel = _validate_store_rel_path(receipt_path.relative_to(store.root).as_posix())
        extra_store_files[rel] = (data, "standalone_receipt")
        receipts_exported = True
        receipt_run_set.update(run_ids)
        for named in (
            receipt.get("declaration_sha256"),
            *(r.get("env_blob_sha256") for r in receipt["runs"] if isinstance(r, Mapping)),
        ):
            if isinstance(named, str) and is_sha256_hex(named) and named not in withheld_cas_shas:
                cas_shas.add(named)

    # Declarations metadata for this record
    decl_dir = store.root / "declarations" / record_id
    if decl_dir.is_dir():
        for meta_file in sorted(decl_dir.glob("*.json")):
            rel = _validate_store_rel_path(meta_file.relative_to(store.root).as_posix())
            extra_store_files[rel] = (meta_file.read_bytes(), "declaration_meta")

    # Collect all run_ids referenced by this record
    all_run_ids: set[str] = set()
    for er in result_obj.get("evidence_runs", ()) or ():
        if isinstance(er, Mapping) and er.get("run_id"):
            all_run_ids.add(str(er["run_id"]))
    for m in manifests:
        if m.get("run_id"):
            all_run_ids.add(str(m["run_id"]))
    for am in ablation_manifests.values():
        if am.get("run_id"):
            all_run_ids.add(str(am["run_id"]))
    for rids in (result_obj.get("grade_inputs", {}).get("cell_runs") or {}).values():
        for rid in rids or ():
            all_run_ids.add(str(rid))
    for rid in result_obj.get("superseded_run_ids", ()) or ():
        all_run_ids.add(str(rid))
    for rid in collect_discrepancy_run_ids(disc_doc_for_runs):
        all_run_ids.add(str(rid))
    for rid in ((result_obj.get("grade_inputs") or {}).get("order_check") or {}).get(
        "run_ids", ()
    ):
        all_run_ids.add(str(rid))
    from bathos.parity.grader_kinds import collect_nc_run_ids

    for rid in collect_nc_run_ids(store, record_id):
        all_run_ids.add(str(rid))
    gi_nc = result_obj.get("grade_inputs") or {}
    if isinstance(gi_nc, Mapping):
        for nc_map_key in ("nc_run_ids_by_use", "first_nc_run_ids_by_use"):
            nc_map = gi_nc.get(nc_map_key)
            if isinstance(nc_map, Mapping):
                for rids in nc_map.values():
                    if isinstance(rids, Sequence) and not isinstance(rids, (str, bytes)):
                        for rid in rids:
                            if str(rid).strip():
                                all_run_ids.add(str(rid).strip())
    for tol in declaration.get("tolerance", ()) or ():
        if isinstance(tol, Mapping) and isinstance(tol.get("basis_evidence"), Mapping):
            b_rid = tol["basis_evidence"].get("run_id")
            if isinstance(b_rid, str) and b_rid.strip():
                safe_brid = validate_safe_store_segment(b_rid.strip(), "basis_run_id")
                if (store.root / "basis_evidence" / f"{safe_brid}.json").is_file():
                    all_run_ids.add(safe_brid)
    for ref in declaration.get("reference", ()) or ():
        if isinstance(ref, Mapping) and ref.get("kind") == "published_values":
            ident = ref.get("identity")
            if isinstance(ident, Mapping) and isinstance(ident.get("transcription_run_id"), str):
                trid = ident["transcription_run_id"].strip()
                if trid:
                    all_run_ids.add(trid)

    supersession_edges = _load_run_supersession_edges(cat_dir)
    relevant_edges = sorted(
        {
            (eid, sid, reason)
            for eid, sid, reason in supersession_edges
            if eid in all_run_ids or sid in all_run_ids
        }
    )
    for eid, sid, _reason in relevant_edges:
        all_run_ids.add(eid)
        all_run_ids.add(sid)

    sorted_run_ids = sorted(all_run_ids)
    runs_by_id = _load_runs_by_id(cat_dir, sorted_run_ids)
    cited = {
        str(er["run_id"])
        for er in result_obj.get("evidence_runs", ()) or ()
        if isinstance(er, Mapping) and er.get("run_id")
    }
    # A run graded as superseded and not found has nothing to send; its edge and its cell
    # evidence travel, so the other side grades it the same way.
    superseded_gone = {
        str(rid)
        for cell in result_obj.get("cells", ()) or ()
        if isinstance(cell, Mapping)
        for rid in cell.get("superseded_runs_not_found") or ()
    } & {eid for eid, _sid, why in relevant_edges if why.strip()}
    unknown = sorted(cited - set(runs_by_id) - receipt_run_set - superseded_gone)
    if unknown:
        raise PortableRecordError(
            f"Evidence run(s) {unknown} of record {record_id!r} are in neither the catalog "
            f"{cat_dir} nor a parity-run receipt in the parity store: the bundle would be "
            "incomplete. Nothing was written."
        )
    for run in runs_by_id.values():
        eb = getattr(run, "env_blob_sha256", None)
        if isinstance(eb, str) and is_sha256_hex(eb.strip().lower()):
            s = eb.strip().lower()
            if s not in withheld_cas_shas:
                cas_shas.add(s)

    # Pin copies and loaded-files records for those runs
    for rid in sorted_run_ids:
        safe_rid = validate_safe_store_segment(rid, "run_id")
        pin_idx = store.root / "pins" / f"{safe_rid}.json"
        if pin_idx.is_file():
            pin_bytes = pin_idx.read_bytes()
            rel = _validate_store_rel_path(f"pins/{safe_rid}.json")
            extra_store_files[rel] = (pin_bytes, "pin_index")
            try:
                p_obj = json.loads(pin_bytes.decode("utf-8"))
                p_sha = p_obj.get("pin_sha256")
                if isinstance(p_sha, str) and is_sha256_hex(p_sha.strip().lower()):
                    s = p_sha.strip().lower()
                    if s not in withheld_cas_shas:
                        cas_shas.add(s)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
        loaded_idx = store.root / "loaded" / f"{safe_rid}.json"
        if loaded_idx.is_file():
            loaded_bytes = loaded_idx.read_bytes()
            rel = _validate_store_rel_path(f"loaded/{safe_rid}.json")
            extra_store_files[rel] = (loaded_bytes, "loaded_index")
            try:
                l_obj = json.loads(loaded_bytes.decode("utf-8"))
                l_sha = l_obj.get("record_sha256")
                if isinstance(l_sha, str) and is_sha256_hex(l_sha.strip().lower()):
                    s = l_sha.strip().lower()
                    if s not in withheld_cas_shas:
                        cas_shas.add(s)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

    # Bounded ledger/ and judgements/ slices up to recorded HWMs ONLY
    grade_inputs = result_obj.get("grade_inputs", {})
    ledger_mark = grade_inputs.get("ledger_high_water_mark")
    judgement_mark = grade_inputs.get("judgement_high_water_mark")

    if ledger_mark is not None:
        if not isinstance(ledger_mark, str) or not ledger_mark.strip():
            raise PortableRecordError(f"Invalid ledger_high_water_mark: {ledger_mark!r}")
        target_key = pair_identity_key(declaration)
        target_pk = pair_key_string(target_key) if target_key[0] else ""
        for entry in read_entries(store.root, up_to=ledger_mark):
            entry_path = _entry_path(store.root, entry.entry_id)
            if not entry_path.is_file():
                raise PortableRecordError(f"Ledger entry file missing: {entry_path}")
            rel = _validate_store_rel_path(entry_path.relative_to(store.root).as_posix())
            extra_store_files[rel] = (entry_path.read_bytes(), "ledger_entry")
            # Include prior declaration blobs on the same pair_key so indexed_prior_count verifies blobs
            if (
                target_pk
                and entry.kind == KIND_DECLARATION
                and entry.pair_key == target_pk
                and entry.declaration_sha256
                and is_sha256_hex(entry.declaration_sha256.strip().lower())
            ):
                s = entry.declaration_sha256.strip().lower()
                if s not in withheld_cas_shas:
                    cas_shas.add(s)
    else:
        # Pre-ledger Ring 0 record: include matching-pair declarations if present so scan matches
        target_key = pair_identity_key(declaration)
        decl_root = store.root / "declarations"
        if target_key[0] and decl_root.is_dir():
            for rec_dir in sorted(decl_root.iterdir()):
                if not rec_dir.is_dir() or rec_dir.name == record_id:
                    continue
                for mf in sorted(rec_dir.glob("*.json")):
                    try:
                        mobj = json.loads(mf.read_text(encoding="utf-8"))
                        dsha = str(mobj.get("declaration_sha256", "")).strip().lower()
                        if is_sha256_hex(dsha):
                            other_decl = tomllib.loads(store.get_bytes(dsha).decode("utf-8"))
                            if pair_identity_key(other_decl) == target_key:
                                rel = _validate_store_rel_path(
                                    mf.relative_to(store.root).as_posix()
                                )
                                extra_store_files[rel] = (mf.read_bytes(), "prior_declaration_meta")
                                if dsha not in withheld_cas_shas:
                                    cas_shas.add(dsha)
                    except Exception:
                        continue

    if judgement_mark is not None:
        if not isinstance(judgement_mark, str) or not judgement_mark.strip():
            raise PortableRecordError(f"Invalid judgement_high_water_mark: {judgement_mark!r}")
        j_root = judgement_root(store.root)
        for entry in read_entries(j_root, up_to=judgement_mark):
            j_path = _entry_path(j_root, entry.entry_id)
            if not j_path.is_file():
                raise PortableRecordError(f"Judgement entry file missing: {j_path}")
            rel = _validate_store_rel_path(j_path.relative_to(store.root).as_posix())
            extra_store_files[rel] = (j_path.read_bytes(), "judgement_entry")

    # Registry manifest + CAS blobs + pinned drift/proving records (WP05e)
    reg_ids: set[str] = set()
    raw_reg_id = (declaration.get("registry") or {}).get("registry_id")
    if isinstance(raw_reg_id, str) and is_sha256_hex(raw_reg_id.strip().lower()):
        reg_ids.add(raw_reg_id.strip().lower())
    if isinstance(dual_display, Mapping):
        dual_sha = dual_display.get("declaration_sha256")
        if isinstance(dual_sha, str) and is_sha256_hex(dual_sha.strip().lower()):
            d_sha_norm = dual_sha.strip().lower()
            if store.has(d_sha_norm):
                try:
                    dual_decl = tomllib.loads(store.get_bytes(d_sha_norm).decode("utf-8"))
                    d_reg_id = (dual_decl.get("registry") or {}).get("registry_id")
                    if isinstance(d_reg_id, str) and is_sha256_hex(d_reg_id.strip().lower()):
                        reg_ids.add(d_reg_id.strip().lower())
                except Exception as exc:
                    logger.debug(
                        "Could not inspect dual declaration %s for registry_id: %s", d_sha_norm, exc
                    )
    for reg_id in sorted(reg_ids):
        reg_manifest_path = store.root / "registries" / reg_id / "manifest.json"
        if not reg_manifest_path.is_file():
            continue
        reg_bytes = reg_manifest_path.read_bytes()
        rel = _validate_store_rel_path(f"registries/{reg_id}/manifest.json")
        extra_store_files[rel] = (reg_bytes, "registry_manifest")
        try:
            reg_manifest = json.loads(reg_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            reg_manifest = None
        if isinstance(reg_manifest, Mapping):
            for sha_key in (
                "surface_sha256",
                "alias_map_sha256",
                "axes_sha256",
                "extraction_config_sha256",
            ):
                raw_s = reg_manifest.get(sha_key)
                if isinstance(raw_s, str) and is_sha256_hex(raw_s.strip().lower()):
                    s_norm = raw_s.strip().lower()
                    if s_norm not in withheld_cas_shas and store.has(s_norm):
                        cas_shas.add(s_norm)

    for did in (grade_inputs.get("drift_run_id"), grade_inputs.get("first_drift_run_id")):
        if isinstance(did, str) and did.strip():
            safe_did = validate_safe_store_segment(did.strip(), "drift_run_id")
            d_path = store.root / "drifts" / f"{safe_did}.json"
            if d_path.is_file():
                rel = _validate_store_rel_path(f"drifts/{safe_did}.json")
                extra_store_files[rel] = (d_path.read_bytes(), "drift_record")

    for pid in (grade_inputs.get("proving_run_id"), grade_inputs.get("first_proving_run_id")):
        if isinstance(pid, str) and pid.strip():
            safe_pid = validate_safe_store_segment(pid.strip(), "proving_run_id")
            p_path = store.root / "proving" / f"{safe_pid}.json"
            if p_path.is_file():
                rel = _validate_store_rel_path(f"proving/{safe_pid}.json")
                extra_store_files[rel] = (p_path.read_bytes(), "proving_record")

    # Negative controls (G23) and explicit basis_evidence (G11) for replay verification
    safe_rec = validate_safe_store_segment(record_id, "record_id")
    nc_dir = store.root / "negative_controls" / safe_rec
    if nc_dir.is_dir():
        for nc_file in sorted(nc_dir.iterdir()):
            if nc_file.is_file():
                rel = _validate_store_rel_path(f"negative_controls/{safe_rec}/{nc_file.name}")
                extra_store_files[rel] = (nc_file.read_bytes(), "negative_control")
    for tol in declaration.get("tolerance", ()):
        if isinstance(tol, Mapping) and isinstance(tol.get("basis_evidence"), Mapping):
            b_rid = tol["basis_evidence"].get("run_id")
            if isinstance(b_rid, str) and b_rid.strip():
                safe_brid = validate_safe_store_segment(b_rid.strip(), "basis_run_id")
                b_path = store.root / "basis_evidence" / f"{safe_brid}.json"
                if b_path.is_file():
                    rel = _validate_store_rel_path(f"basis_evidence/{safe_brid}.json")
                    extra_store_files[rel] = (b_path.read_bytes(), "basis_evidence")

    # T3 bundle index file
    bundle_rel = _validate_store_rel_path(f"bundles/{record_id}.parity.bundle.json")
    extra_store_files[bundle_rel] = (bundle_bytes, "t3_bundle_index")

    # Validity records
    known_run_ids = [rid for rid in sorted_run_ids if rid in runs_by_id]
    validity_by_id: dict[str, ValidityResult] = {}
    if known_run_ids and cat_dir is not None and cat_dir.exists():
        validity_by_id = resolve_validity(known_run_ids, catalog_dir=cat_dir)

    # Weights metadata & optional artifact
    weights_manifest_obj: dict[str, Any] = {
        "present": isinstance(weights_sec, Mapping),
        "included": False,
        "tar_path": None,
        "metadata": None,
    }
    tar_entries: list[tuple[str, bytes]] = []
    manifest_members: list[dict[str, Any]] = []

    def _add_member(
        *,
        tar_path: str,
        data: bytes,
        kind: str,
        store_rel_path: str | None = None,
    ) -> None:
        norm_tp = _validate_tar_member_path(tar_path)
        sha = _sha256_bytes(data)
        tar_entries.append((norm_tp, data))
        manifest_members.append(
            {
                "tar_path": norm_tp,
                "store_rel_path": store_rel_path,
                "kind": kind,
                "sha256": sha,
                "size": len(data),
            }
        )

    if isinstance(weights_sec, Mapping):
        w_meta: dict[str, Any] = {
            "artifact_path": str(weights_sec.get("artifact_path", "")),
            "artifact_sha256": str(weights_sec.get("artifact_sha256", "")).strip().lower(),
            "source_checkpoint_status": str(weights_sec.get("source_checkpoint_status", "")),
        }
        if weights_sec.get("hf_repo") is not None:
            w_meta["hf_repo"] = str(weights_sec["hf_repo"])
        if weights_sec.get("hf_revision") is not None:
            w_meta["hf_revision"] = str(weights_sec["hf_revision"])
        weights_manifest_obj["metadata"] = w_meta
        if include_weights:
            if w_meta["artifact_sha256"] in existing_withheld_shas:
                raise PortableRecordError(
                    "Refusing --include-weights: weights artifact is listed under withheld"
                )
            art_p = _resolve_weights_artifact_path(dpath, w_meta["artifact_path"])
            if not art_p.is_file():
                raise PortableRecordError(
                    f"Weights artifact not found for --include-weights: {art_p}"
                )
            w_bytes = art_p.read_bytes()
            actual_w_sha = _sha256_bytes(w_bytes)
            if actual_w_sha != w_meta["artifact_sha256"]:
                raise PortableRecordError(
                    f"Weights artifact sha256 mismatch: expected {w_meta['artifact_sha256']}, got {actual_w_sha}"
                )
            w_name = _safe_filename(art_p.name, "weights_artifact")
            w_tar_path = f"weights/{w_name}"
            weights_manifest_obj["included"] = True
            weights_manifest_obj["tar_path"] = w_tar_path
            _add_member(tar_path=w_tar_path, data=w_bytes, kind="weights_artifact")

    # Record files
    decl_fname = _safe_filename(dpath.name, "declaration")
    res_fname = _safe_filename(res_p.name, "result")
    rep_fname = _safe_filename(rpath.name, "report")
    _add_member(tar_path=f"record/{decl_fname}", data=raw_decl_bytes, kind="declaration_file")
    _add_member(tar_path=f"record/{res_fname}", data=res_bytes, kind="result_file")
    _add_member(tar_path=f"record/{rep_fname}", data=report_bytes, kind="report_file")

    # Store CAS blobs (excluding withheld)
    for sha in sorted(cas_shas):
        if sha in withheld_cas_shas:
            continue
        blob_bytes = store.get_bytes(sha)
        rel = f"{sha[:2]}/{sha}"
        _add_member(
            tar_path=f"store/{rel}",
            data=blob_bytes,
            kind="cas_blob",
            store_rel_path=rel,
        )

    # The audit the report pins: the importer replays the report with it, whatever it audits itself.
    pinned_audit = report_obj.get("audit")
    audit_sha = pinned_audit.get("audit_sha256") if isinstance(pinned_audit, Mapping) else None
    if isinstance(audit_sha, str) and is_sha256_hex(audit_sha) and audit_sha not in cas_shas:
        audit_bytes, audit_obj = load_pinned_audit(store, record_id, audit_sha)
        if _sha256_bytes(audit_bytes) != audit_sha:  # read from audits/: rebuild the blob
            body = {k: v for k, v in audit_obj.items() if k != "audit_sha256"}
            audit_bytes = (canonical_json(body) + "\n").encode("utf-8")
        rel = f"{audit_sha[:2]}/{audit_sha}"
        _add_member(tar_path=f"store/{rel}", data=audit_bytes, kind="cas_blob", store_rel_path=rel)

    # Extra store files (index files, bounded ledger/judgement parquets)
    for rel in sorted(extra_store_files):
        data, kind = extra_store_files[rel]
        _add_member(
            tar_path=f"store/{rel}",
            data=data,
            kind=kind,
            store_rel_path=rel,
        )

    manifest_members.sort(key=lambda m: m["tar_path"])

    portable_manifest: dict[str, Any] = {
        # A reader that does not know receipts must refuse, not import a record without its runs.
        "schema_version": PORTABLE_SCHEMA_VERSION_RECEIPTS
        if receipts_exported
        else PORTABLE_SCHEMA_VERSION,
        "record_id": record_id,
        "record_sha256": decl_sha,
        "result_sha256": result_sha,
        "report_sha256": report_sha,
        "bundle_sha256": bundle_sha,
        "project_slug": project_slug,
        "exporter_statement": True,
        # Optional keys, so importers that do not know them still read the manifest.
        "exported_by_bathos": current_stamp(str(bathos.__version__)),
        "graded_by_bathos": stamp_of(json.loads(res_bytes.decode("utf-8"))),
        "negative_controls": controls_statement(
            store.root,
            record_id,
            controls_that_count_instead(
                store, record_id, decl_sha, cat_dir, imported_replay_context(res_p, store.root)
            ),
        ),
        "exporter_parity_store": dict(report_obj.get("parity_store", {})),
        "ledger_high_water_mark": ledger_mark,
        "judgement_high_water_mark": judgement_mark,
        "record_files": {
            "declaration": {
                "tar_path": f"record/{decl_fname}",
                "filename": decl_fname,
                "sha256": decl_sha,
            },
            "result": {
                "tar_path": f"record/{res_fname}",
                "filename": res_fname,
                "sha256": result_sha,
            },
            "report": {
                "tar_path": f"record/{rep_fname}",
                "filename": rep_fname,
                "sha256": report_sha,
            },
            "bundle": {
                "tar_path": f"store/{bundle_rel}",
                "filename": f"{record_id}.parity.bundle.json",
                "sha256": bundle_sha,
            },
        },
        "weights": weights_manifest_obj,
        "run_records": [_serialize_run(runs_by_id[rid]) for rid in sorted(runs_by_id)],
        "validity_records": [
            _serialize_validity(validity_by_id[rid]) for rid in sorted(validity_by_id)
        ],
        "run_supersession_edges": [[e, s, r] for e, s, r in relevant_edges],
        "absent": sorted(
            absent_entries, key=lambda x: (str(x.get("section", "")), canonical_json(x))
        ),
        "withheld": withheld_entries,
        "members": manifest_members,
    }
    manifest_bytes = (canonical_json(portable_manifest) + "\n").encode("utf-8")
    tar_entries.append((PORTABLE_MANIFEST_FILENAME, manifest_bytes))
    tar_bytes = _build_deterministic_pax_tar(tar_entries)

    out_p = Path(out_path).resolve()
    atomic_write_bytes(out_p, tar_bytes)
    return {
        "ok": True,
        "record_id": record_id,
        "out_path": str(out_p),
        "tar_sha256": _sha256_bytes(tar_bytes),
        "tar_bytes": len(tar_bytes),
        "bundle_sha256": bundle_sha,
        "member_count": len(manifest_members),
        "withheld_members": len(withheld_entries),
        "absent_members": len(absent_entries),
        "weights_included": bool(weights_manifest_obj["included"]),
        "verified": bool(verify_info.get("verified")),
        **({"not_checked": gaps} if (gaps := verify_info.get("not_checked")) else {}),
    }


def _validate_manifest_structure(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise PortableSecurityError("portable_manifest.json must be a JSON object")
    if manifest.get("schema_version") not in (
        PORTABLE_SCHEMA_VERSION,
        PORTABLE_SCHEMA_VERSION_RECEIPTS,
    ):
        raise PortableSecurityError(
            f"Unsupported portable_manifest schema_version {manifest.get('schema_version')!r}; "
            f"expected {PORTABLE_SCHEMA_VERSION!r} or {PORTABLE_SCHEMA_VERSION_RECEIPTS!r}; "
            "a newer bathos may be needed"
        )
    for req_key in (
        "record_id",
        "record_sha256",
        "result_sha256",
        "report_sha256",
        "bundle_sha256",
        "project_slug",
        "record_files",
        "weights",
        "run_records",
        "validity_records",
        "run_supersession_edges",
        "absent",
        "withheld",
        "members",
    ):
        if req_key not in manifest:
            raise PortableSecurityError(f"portable_manifest.json missing required key {req_key!r}")
    validate_safe_store_segment(str(manifest["record_id"]), "record_id")
    if not isinstance(manifest["project_slug"], str) or not manifest["project_slug"].strip():
        raise PortableSecurityError("portable_manifest.json missing non-empty project_slug")
    for sha_k in ("record_sha256", "result_sha256", "report_sha256", "bundle_sha256"):
        if not is_sha256_hex(str(manifest[sha_k]).strip().lower()):
            raise PortableSecurityError(f"portable_manifest.json invalid {sha_k}")
    if not isinstance(manifest["members"], list):
        raise PortableSecurityError("portable_manifest.json members must be a list")
    if not isinstance(manifest["withheld"], list):
        raise PortableSecurityError("portable_manifest.json withheld must be a list")
    for idx, w in enumerate(manifest["withheld"]):
        if not isinstance(w, Mapping):
            raise PortableSecurityError(f"portable_manifest.json withheld[{idx}] must be an object")
        if not is_sha256_hex(str(w.get("sha256", "")).strip().lower()):
            raise PortableSecurityError(f"portable_manifest.json withheld[{idx}] invalid sha256")
        reason = w.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise PortableSecurityError(
                f"portable_manifest.json withheld[{idx}] missing non-empty reason"
            )
    return manifest


def _stream_verify_tar_to_staging(
    tar_p: Path,
    staging_dir: Path,
) -> tuple[dict[str, Any], dict[str, tuple[Path, str, int]], dict[str, dict[str, Any]]]:
    """Single-pass hardened pre-scan of *tar_p* into *staging_dir* outside ``--parity-store``."""
    if not tar_p.is_file():
        raise PortableRecordError(f"Portable archive not found: {tar_p}")

    seen_names: set[str] = set()
    staged: dict[str, tuple[Path, str, int]] = {}
    manifest_bytes: bytes | None = None

    try:
        with tarfile.open(tar_p, mode="r:") as tf:
            for idx, member in enumerate(tf):
                if not member.isreg() or member.linkname:
                    raise PortableSecurityError(
                        f"Forbidden non-regular tar member {member.name!r} (type={member.type!r})"
                    )
                pax_path = member.pax_headers.get("path") if member.pax_headers else None
                tpath = _validate_tar_member_path(member.name, pax_path=pax_path)
                if tpath in seen_names:
                    raise PortableSecurityError(f"Duplicate tar member: {tpath!r}")
                seen_names.add(tpath)

                if member.size < 0:
                    raise PortableSecurityError(f"Negative tar member size for {tpath!r}")
                fileobj = tf.extractfile(member)
                if fileobj is None:
                    raise PortableSecurityError(f"Unreadable regular tar member: {tpath!r}")

                hasher = hashlib.sha256()
                actual_size = 0
                if tpath == PORTABLE_MANIFEST_FILENAME:
                    if member.size > _MAX_MANIFEST_BYTES:
                        raise PortableSecurityError(
                            f"{PORTABLE_MANIFEST_FILENAME} exceeds max size ({member.size})"
                        )
                    buf = bytearray()
                    while chunk := fileobj.read(_STREAM_CHUNK_BYTES):
                        actual_size += len(chunk)
                        if actual_size > _MAX_MANIFEST_BYTES:
                            raise PortableSecurityError(
                                f"{PORTABLE_MANIFEST_FILENAME} exceeds max size"
                            )
                        hasher.update(chunk)
                        buf.extend(chunk)
                    manifest_bytes = bytes(buf)
                    staged_path = staging_dir / f"m_{idx}.bin"
                    staged_path.write_bytes(manifest_bytes)
                else:
                    staged_path = staging_dir / f"m_{idx}.bin"
                    with staged_path.open("wb") as out_fh:
                        while chunk := fileobj.read(_STREAM_CHUNK_BYTES):
                            actual_size += len(chunk)
                            hasher.update(chunk)
                            out_fh.write(chunk)
                if actual_size != member.size:
                    raise PortableSecurityError(
                        f"Size mismatch for tar member {tpath!r}: header={member.size}, actual={actual_size}"
                    )
                staged[tpath] = (staged_path, hasher.hexdigest(), actual_size)
    except PortableSecurityError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise PortableSecurityError(f"Malformed or unreadable tar archive {tar_p}: {exc}") from exc

    if manifest_bytes is None or PORTABLE_MANIFEST_FILENAME not in seen_names:
        raise PortableSecurityError(f"Archive missing required {PORTABLE_MANIFEST_FILENAME}")
    try:
        manifest_raw = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PortableSecurityError(f"Malformed {PORTABLE_MANIFEST_FILENAME}: {exc}") from exc
    manifest = _validate_manifest_structure(manifest_raw)

    expected_members: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(manifest["members"]):
        if not isinstance(entry, Mapping):
            raise PortableSecurityError(f"portable_manifest.json members[{idx}] must be an object")
        raw_tp = entry.get("tar_path")
        if not isinstance(raw_tp, str):
            raise PortableSecurityError(f"portable_manifest.json members[{idx}] missing tar_path")
        tp = _validate_tar_member_path(raw_tp)
        if tp == PORTABLE_MANIFEST_FILENAME:
            raise PortableSecurityError(
                "portable_manifest.json must not declare itself inside members"
            )
        if tp in expected_members:
            raise PortableSecurityError(f"Duplicate tar_path in manifest members: {tp!r}")
        exp_sha = str(entry.get("sha256", "")).strip().lower()
        if not is_sha256_hex(exp_sha):
            raise PortableSecurityError(f"Manifest member {tp!r} has invalid sha256")
        exp_size = entry.get("size")
        if isinstance(exp_size, bool) or not isinstance(exp_size, int) or exp_size < 0:
            raise PortableSecurityError(f"Manifest member {tp!r} has invalid size {exp_size!r}")
        s_rel = entry.get("store_rel_path")
        if s_rel is not None:
            if not isinstance(s_rel, str):
                raise PortableSecurityError(
                    f"Manifest member {tp!r} store_rel_path must be string or null"
                )
            norm_rel = _validate_store_rel_path(s_rel)
            parts = norm_rel.split("/")
            if (
                len(parts) == 2
                and len(parts[0]) == 2
                and is_sha256_hex(parts[1])
                and (parts[1] != exp_sha or parts[0] != exp_sha[:2])
            ):
                raise PortableSecurityError(
                    f"CAS member {tp!r} path {norm_rel!r} does not match sha256 {exp_sha}"
                )
        expected_members[tp] = dict(entry)

    allowed_names = {PORTABLE_MANIFEST_FILENAME} | set(expected_members)
    extra = sorted(seen_names - allowed_names)
    if extra:
        raise PortableSecurityError(f"Undeclared tar member(s) not listed in manifest: {extra}")
    missing = sorted(allowed_names - seen_names)
    if missing:
        raise PortableSecurityError(f"Manifest member(s) missing from tar archive: {missing}")

    for tp, meta in sorted(expected_members.items()):
        _spath, actual_sha, actual_size = staged[tp]
        exp_sha = str(meta["sha256"]).lower()
        exp_size = int(meta["size"])
        if actual_sha != exp_sha or actual_size != exp_size:
            raise PortableSecurityError(
                f"Member integrity check failed for {tp!r}: "
                f"expected sha256={exp_sha} size={exp_size}, got sha256={actual_sha} size={actual_size}"
            )

    # Verify record_files bindings against manifest top-level hashes
    rf = manifest["record_files"]
    if not isinstance(rf, Mapping):
        raise PortableSecurityError("portable_manifest.json record_files must be an object")
    for rf_key, top_sha_key in (
        ("declaration", "record_sha256"),
        ("result", "result_sha256"),
        ("report", "report_sha256"),
        ("bundle", "bundle_sha256"),
    ):
        rf_entry = rf.get(rf_key)
        if not isinstance(rf_entry, Mapping):
            raise PortableSecurityError(f"portable_manifest.json record_files.{rf_key} missing")
        tp = _validate_tar_member_path(str(rf_entry.get("tar_path", "")))
        if tp not in expected_members:
            raise PortableSecurityError(
                f"record_files.{rf_key} tar_path {tp!r} missing from members"
            )
        if expected_members[tp]["sha256"] != str(manifest[top_sha_key]).lower():
            raise PortableSecurityError(
                f"record_files.{rf_key} sha256 mismatch against {top_sha_key}"
            )

    weights_obj = manifest["weights"]
    if not isinstance(weights_obj, Mapping):
        raise PortableSecurityError("portable_manifest.json weights must be an object")
    if weights_obj.get("included") is True:
        wtp = weights_obj.get("tar_path")
        wmeta = weights_obj.get("metadata")
        if not isinstance(wtp, str) or wtp not in expected_members:
            raise PortableSecurityError(
                "Weights marked included=true but tar_path missing from members"
            )
        if (
            not isinstance(wmeta, Mapping)
            or expected_members[wtp]["sha256"] != str(wmeta.get("artifact_sha256", "")).lower()
        ):
            raise PortableSecurityError(
                "Included weights tar member sha256 does not match weights.metadata"
            )

    return manifest, staged, expected_members


def read_imported_manifest(record_dir: Path | str) -> dict[str, Any] | None:
    """Return the validated portable manifest saved beside an imported record, or ``None``.

    ``None`` means no manifest was saved (records imported before the manifest was kept). A
    manifest that is present but unreadable or invalid raises ``PortableRecordError``.
    """
    path = Path(record_dir) / PORTABLE_MANIFEST_FILENAME
    if not os.path.lexists(path):
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PortableRecordError(f"Failed reading {path}: {exc}") from exc
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PortableRecordError(f"Malformed {path}: {exc}") from exc
    return _validate_manifest_structure(obj)


class _InstallUndo:
    """Remember what an import writes, so that a failed install can be taken back."""

    def __init__(self) -> None:
        self._prior: dict[Path, bytes | None] = {}

    def write(self, path: Path, data: bytes) -> None:
        if path not in self._prior:
            self._prior[path] = path.read_bytes() if path.is_file() else None
        atomic_write_bytes(path, data)

    def undo(self, store_root: Path) -> None:
        """Restore replaced files and delete new ones; new content-addressed blobs stay."""
        for path, old in reversed(list(self._prior.items())):
            is_blob = path.parent.parent == store_root and path.name[:2] == path.parent.name
            try:
                if old is not None:
                    atomic_write_bytes(path, old)
                elif not is_blob:
                    path.unlink(missing_ok=True)
            except OSError as exc:
                logger.error("could not undo a failed import at %s: %s", path, exc)


def _verify_in_scratch_store(
    manifest: Mapping[str, Any],
    staged: Mapping[str, tuple[Path, str, int]],
    expected_members: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], PortableReplayContext]:
    """Run the full report verification on a throwaway copy of the bundle.

    Nothing is installed unless this returns, so a refused bundle, or a process killed while
    checking one, leaves the parity store and ``--out-dir`` untouched.
    """
    with tempfile.TemporaryDirectory(prefix="bth_portable_check_") as tmp_str:
        scratch = Path(tmp_str).resolve()
        store, out = scratch / "store", scratch / "record"
        store.mkdir()
        out.mkdir()

        def place(tar_member: str, dst: Path) -> Path:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(staged[tar_member][0], dst)
            return dst

        for tp, meta in sorted(expected_members.items()):
            if meta.get("store_rel_path") is not None:
                place(tp, store / _validate_store_rel_path(str(meta["store_rel_path"])))
        record: dict[str, Path] = {}
        for key in ("declaration", "result", "report"):
            entry = manifest["record_files"][key]
            record[key] = place(
                str(entry["tar_path"]), out / _safe_filename(str(entry["filename"]), key)
            )
        included = bool(manifest["weights"].get("included"))
        weights: Path | None = None
        if included:
            wtp = str(manifest["weights"]["tar_path"])
            weights = place(
                wtp, out / "weights" / _safe_filename(posixpath.basename(wtp), "weights")
            )
        ctx = portable_replay_context_from_manifest(
            manifest, weights_included=included, weights_local_path=weights
        )
        info = verify_parity_report(
            record["report"],
            result_path=record["result"],
            decl_path=record["declaration"],
            parity_store=store,
            portable_context=ctx,
        )
    return info, ctx


@contextlib.contextmanager
def _import_lock(store_root: Path) -> Iterator[None]:
    """One import into a store at a time, so that one cannot undo what another wrote."""
    store_root.mkdir(parents=True, exist_ok=True)
    with (store_root / IMPORT_LOCK_FILENAME).open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


def _refuse_overwrite(dst: Path, data: bytes, imported_root: Path) -> None:
    """Refuse to replace a file that an import did not write."""
    if not dst.exists() or (dst.is_file() and dst.read_bytes() == data):
        return
    if is_imported_file(dst, imported_root):
        return
    raise PortableRecordError(
        f"Refusing to overwrite {dst}: it differs from the bundle's file and was not written "
        "by an import. Move it, or choose another --out-dir."
    )


def import_portable_record(
    tar_path: Path | str,
    *,
    parity_store: Path | str,
    out_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify and import a portable PAX ``.tar`` record into *parity_store* and verify clean-shell (WP58).

    Never creates evidence runs or mutates any bathos catalog. Refuses invalid/tampered/unsafe
    archives in a single-pass pre-scan before touching *parity_store* or *out_dir*.

    The report is verified on a scratch copy before anything is installed. A failure while
    installing takes back every file written; a process killed while installing can leave
    part of a verified bundle behind.
    """
    store_root = Path(parity_store).resolve()
    require_parity_store(explicit=store_root)
    return _import_portable_record(tar_path, store_root=store_root, out_dir=out_dir)


def _import_portable_record(
    tar_path: Path | str,
    *,
    store_root: Path,
    out_dir: Path | str | None,
) -> dict[str, Any]:
    tar_p = Path(tar_path).resolve()

    with tempfile.TemporaryDirectory(prefix="bth_portable_import_") as tmp_dir_str:
        staging_dir = Path(tmp_dir_str)
        manifest, staged, expected_members = _stream_verify_tar_to_staging(tar_p, staging_dir)

        rf = manifest["record_files"]
        staged_withheld = {
            str(w.get("sha256", "")).strip().lower()
            for w in manifest.get("withheld", ()) or ()
            if isinstance(w, Mapping) and w.get("sha256")
        }
        if staged_withheld:
            staged_metric_shas: set[str] = set()
            for rf_k in ("result", "bundle"):
                sp_path = staged[str(rf[rf_k]["tar_path"])][0]
                try:
                    sp_obj = json.loads(sp_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeDecodeError):
                    sp_obj = {}
                if isinstance(sp_obj, Mapping):
                    for dm in (
                        (sp_obj.get("declared_metrics") or {}).values()
                        if isinstance(sp_obj.get("declared_metrics"), Mapping)
                        else ()
                    ):
                        if isinstance(dm, Mapping) and isinstance(dm.get("sha256"), str):
                            staged_metric_shas.add(dm["sha256"].strip().lower())
                    for ma in sp_obj.get("metric_artifacts") or ():
                        if isinstance(ma, Mapping) and isinstance(ma.get("sha256"), str):
                            staged_metric_shas.add(ma["sha256"].strip().lower())
            overlap_m = sorted(staged_metric_shas & staged_withheld)
            if overlap_m:
                raise PortableRecordError(
                    f"METRIC_ARTIFACT_WITHHELD: portable archive attempts to withhold active metric artifact(s) {overlap_m}"
                )

        record_id = validate_safe_store_segment(str(manifest["record_id"]), "record_id")
        target_out_dir = (
            Path(out_dir).resolve()
            if out_dir is not None
            else (store_root / "imported" / record_id).resolve()
        )
        if out_dir is None and store_root not in target_out_dir.parents:
            raise PortableSecurityError(
                f"Imported record directory escapes parity store: {target_out_dir}"
            )

        # The validated manifest is saved beside the imported report as portable_manifest.json,
        # so the report view and history can say which members were withheld at export. It is
        # written with the record files it describes: a later import of the same record replaces
        # the manifest, and replaces a record file only when the file name is the same. Importing the same bundle twice is idempotent.
        # A record file must not take the manifest's name: the manifest is written after the record
        # files and would silently replace one. Names come from the archive's own manifest.
        for rf_key in ("declaration", "result", "report"):
            rf_name = _safe_filename(str(manifest["record_files"][rf_key]["filename"]), rf_key)
            if rf_name == PORTABLE_MANIFEST_FILENAME:
                raise PortableSecurityError(
                    f"Record file {rf_key} may not be named {PORTABLE_MANIFEST_FILENAME}"
                )
        manifest_dst = target_out_dir / PORTABLE_MANIFEST_FILENAME
        if manifest_dst.is_symlink() or (manifest_dst.exists() and not manifest_dst.is_file()):
            raise PortableSecurityError(
                f"Existing non-file at manifest destination: {manifest_dst}"
            )
        manifest_staged = staged.get(PORTABLE_MANIFEST_FILENAME)
        if manifest_staged is None:
            raise PortableSecurityError(f"Verified archive lost {PORTABLE_MANIFEST_FILENAME}")
        manifest_bytes_v = manifest_staged[0].read_bytes()

        _refuse_unexported_members(manifest, staged, expected_members, record_id)
        verify_info, ctx = _verify_in_scratch_store(manifest, staged, expected_members)

        # Only a verified bundle reaches the store.
        with _import_lock(store_root):
            tx = _InstallUndo()
            try:
                # Pre-check existing immutable / CAS destinations in store_root before writing anything
                store_writes: list[tuple[Path, Path, str]] = []
                for tp, meta in sorted(expected_members.items()):
                    s_rel = meta.get("store_rel_path")
                    if s_rel is None:
                        continue
                    norm_rel = _validate_store_rel_path(str(s_rel))
                    dst = (store_root / norm_rel).resolve()
                    if store_root not in dst.parents:
                        raise PortableSecurityError(f"Store member path escapes store root: {norm_rel!r}")
                    staged_path, exp_sha, _sz = staged[tp]
                    if dst.exists():
                        if not dst.is_file():
                            raise PortableSecurityError(f"Existing non-file at store destination: {dst}")
                        existing_sha = _sha256_bytes(dst.read_bytes())
                        if existing_sha != exp_sha:
                            advice = ""
                            if LEDGER_DIRNAME in Path(norm_rel).parts:
                                advice = (
                                    ". This store's ledger has entries of its own where the "
                                    "bundle's ledger has others (from another store, or from "
                                    "registering an earlier import), so the bundle's entries "
                                    "cannot be added. For records of one exporter store, import "
                                    "them all before registering any; otherwise import into a "
                                    "new store"
                                )
                            raise PortableSecurityError(
                                f"Existing store member {norm_rel!r} conflicts with imported sha256 "
                                f"({existing_sha} != {exp_sha}){advice}"
                            )
                    else:
                        store_writes.append((staged_path, dst, exp_sha))

                rf = manifest["record_files"]
                record_targets: list[tuple[str, Path, bytes]] = []
                for rf_key in ("declaration", "result", "report"):
                    rf_entry = rf[rf_key]
                    fname = _safe_filename(str(rf_entry["filename"]), rf_key)
                    dst_rf = (target_out_dir / fname).resolve()
                    if dst_rf.parent != target_out_dir:
                        raise PortableSecurityError(f"Record file path escapes out_dir: {fname!r}")
                    staged_path, _sha, _sz = staged[str(rf_entry["tar_path"])]
                    record_targets.append((rf_key, dst_rf, staged_path.read_bytes()))

                weights_obj = manifest["weights"]
                weights_included = bool(weights_obj.get("included"))
                if weights_included:
                    wtp = str(weights_obj["tar_path"])
                    wname = _safe_filename(posixpath.basename(wtp), "weights")
                    record_targets.append(
                        (
                            "weights",
                            (target_out_dir / "weights" / wname).resolve(),
                            staged[wtp][0].read_bytes(),
                        )
                    )

                # Outside imported/, a marker says which files an import wrote. A file already there
                # with the same bytes that no import wrote stays the user's own.
                imported_root = store_root / IMPORTED_DIR
                markers: list[tuple[Path, bytes]] = []
                if out_dir is not None:
                    for _key, dst_rf, data in record_targets:
                        _refuse_overwrite(dst_rf, data, imported_root)
                        if not dst_rf.exists() or is_imported_file(dst_rf, imported_root):
                            markers.append(
                                (
                                    dst_rf.with_name(dst_rf.name + IMPORT_MARKER_SUFFIX),
                                    (_sha256_bytes(data) + "\n").encode("utf-8"),
                                )
                            )

                # Install. What marks files as imported goes first and the ledger goes last, so that
                # an install cut short never shows an imported file as this store's own.
                def rank(dst: Path) -> int:
                    top = dst.relative_to(store_root).parts[0]
                    return 2 if top == LEDGER_DIRNAME else 1 if top in ("declarations", "registrations") else 0

                store_writes.sort(key=lambda w: (rank(w[1]), str(w[1])))
                # results/ is listed too: a chained base's result is not this store's grading.
                brought = {
                    str(dst.relative_to(store_root)): sha
                    for _staged, dst, sha in store_writes
                    if rank(dst) or dst.relative_to(store_root).parts[0] == "results"
                }
                if brought:
                    data = (json.dumps({"members": brought}, sort_keys=True) + "\n").encode("utf-8")
                    tx.write(store_root / PROVENANCE_DIR / f"{_sha256_bytes(data)}.json", data)
                for marker, data in markers:
                    tx.write(marker, data)
                for staged_path, dst, _sha in store_writes:
                    if not rank(dst):
                        tx.write(dst, staged_path.read_bytes())
                installed_record_paths: dict[str, Path] = {}
                for rf_key, dst_rf, data in record_targets:
                    tx.write(dst_rf, data)
                    installed_record_paths[rf_key] = dst_rf
                for staged_path, dst, _sha in store_writes:
                    if rank(dst):
                        tx.write(dst, staged_path.read_bytes())
                tx.write(manifest_dst, manifest_bytes_v)
            except BaseException:
                tx.undo(store_root)
                raise

    report_obj = json.loads(installed_record_paths["report"].read_text(encoding="utf-8"))
    result_obj = json.loads(installed_record_paths["result"].read_text(encoding="utf-8"))
    total_cells = len(result_obj.get("cells", []))
    skipped_cells = list(verify_info.get("skipped_cells", []))
    withheld_count = int(verify_info.get("withheld_members", 0))
    # Also include weights withheld entry if present
    manifest_withheld = list(manifest.get("withheld", []))
    if any(w.get("section") == "weights" for w in manifest_withheld):
        withheld_count += sum(1 for w in manifest_withheld if w.get("section") == "weights")
    absent_count = int(verify_info.get("absent_members", 0))

    unrepeatable_checks: list[str] = [
        "evidence runs not re-executed (array comparisons replayed from stored arrays)",
        f"run records and project_slug ({manifest['project_slug']}) read from exporter's statement "
        f"({len(ctx.runs_by_id)} run(s); not verified against a local bathos catalog)",
    ]
    receipt_runs = sum(
        len(receipt_run_ids(r)) for r in read_receipts(store_root, record_id)
    )
    if receipt_runs:
        unrepeatable_checks.append(
            f"{receipt_runs} run(s) made by parity-run read from their ingest receipts "
            "(exporter's statement; no catalog holds them)"
        )
    if weights_obj.get("present") and not weights_included:
        unrepeatable_checks.append(WEIGHTS_NOT_CHECKED)
    if named_withheld := withheld_line(manifest):
        unrepeatable_checks.append(named_withheld)
    unrepeatable_checks.extend(not_pinned_lines(result_obj))
    if skipped_cells:
        unrepeatable_checks.append(
            f"array replay skipped (no replay claimed) for {len(skipped_cells)} cell(s) "
            f"referencing withheld member(s): {', '.join(skipped_cells)}"
        )

    if skipped_cells and total_cells > 0 and len(skipped_cells) >= total_cells:
        replay_statement = (
            f"no array replay claimed for {len(skipped_cells)}/{total_cells} cell(s) "
            f"referencing withheld member(s); runs not re-executed"
        )
    elif skipped_cells:
        replay_statement = (
            f"replayed from stored arrays ({total_cells - len(skipped_cells)}/{total_cells} cell(s); "
            f"no replay claimed for {len(skipped_cells)} withheld cell(s)); runs not re-executed"
        )
    else:
        replay_statement = "replayed from stored arrays; runs not re-executed"

    # The result decides who graded; the manifest is the exporter's statement about it.
    stated = describe(manifest.get("graded_by_bathos"))
    if stated and stated != describe(stamp_of(result_obj)):
        unrepeatable_checks.append(
            f"the manifest says the result was graded by bathos {stated}; "
            "the result itself is what is shown"
        )

    recorded_store = report_obj.get("parity_store", {})
    recorded_store_path = (
        recorded_store.get("path", "") if isinstance(recorded_store, Mapping) else ""
    )
    recorded_store_layer = (
        recorded_store.get("layer", "") if isinstance(recorded_store, Mapping) else ""
    )
    store_statement = (
        f"recorded parity_store path is the exporter's ({recorded_store_path!r}, layer={recorded_store_layer!r}); "
        f"all imported members reside inside importer's store {display_path(str(store_root))!r}"
    )

    return {
        "verified": bool(verify_info.get("verified")),
        "result_verified": bool(verify_info.get("result_verified")),
        "record_id": record_id,
        "parity_store": str(store_root),
        "out_dir": str(target_out_dir),
        "manifest_path": str(manifest_dst),
        "report_path": str(installed_record_paths["report"]),
        "result_path": str(installed_record_paths["result"]),
        "decl_path": str(installed_record_paths["declaration"]),
        "t0": display_badge(report_obj)[0],
        "t1": display_badge(report_obj)[1],
        "graded_by": graded_line(report_obj),
        **(
            {"not_established": note}
            if (
                note := not_established_note(
                    report_obj, report_path=installed_record_paths["report"]
                )
            )
            else {}
        ),
        "run_by": run_by_lines(report_obj),
        "exported_by": _exported_by_line(manifest.get("exported_by_bathos")),
        "t1_sha256": str(verify_info["t1_sha256"]),
        "t2_sha256": str(verify_info["t2_sha256"]),
        "bundle_sha256": str(verify_info["bundle_sha256"]),
        "present_members": int(verify_info.get("present_members", 0)),
        "absent_members": absent_count,
        "withheld_members": withheld_count,
        "withheld_details": list(verify_info.get("withheld_details", [])),
        "skipped_cells": skipped_cells,
        "weights_included": weights_included,
        "run_records_count": len(ctx.runs_by_id),
        "exporter_statement": True,
        "replay_statement": replay_statement,
        "store_statement": store_statement,
        "unrepeatable_checks": unrepeatable_checks,
        "environment_differs": list(verify_info.get("environment_differs", [])),
        "environment_note": verify_info.get("environment_note"),
    }
