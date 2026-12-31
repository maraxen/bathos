"""Read-only data for the parity explorer in ``bathos[viz]`` (spec #4253, Phase 2).

The explorer reads a parity store and returns plain typed dicts. Nothing here writes,
and nothing here imports ``bathos.catalog`` or ``bathos.compact``. Request values are never
turned into paths: each id is validated and then looked up in an index built from the
store's own declaration, registration, import and report files. Parsing, upgrades,
history, diffs and bundle summaries come from the existing ``bathos.parity`` modules.

Several report versions of one record can share a ``record_sha256`` after a regrade. The
highest version is served as ``ok``; older ones are listed as ``superseded``. A report from
``imported/`` never outranks a report or result of this store's own: beside one it is listed
as ``imported`` and not used.

Withheld (WP58) bundle members expose only their ``section``, ``status`` and ``reason``, and
:func:`summarise_parity_bundle_members` never reads their bytes. A present member whose blob
is not in the store is reported as ``unavailable``, with no ids. The history function is the
exception: it calls ``bathos.parity.history.query_parity_history``, which parses each
declaration blob in the store, including one that a sibling ``portable_manifest.json`` lists
as withheld. The history page shows only the parsed scalar fields.

Every public function returns text that is valid UTF-8: lone surrogates from a corrupt
file become ``?`` at one point, :func:`_utf8_safe`, so no page can fail to encode.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import os
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from bathos.errors import ParityStoreError
from bathos.parity.base_gaps import shown_with_base_gaps
from bathos.parity.graded_by import graded_line, run_by_lines
from bathos.parity.headline import control_suffix, qualify, safe_qualifier
from bathos.parity.history import (
    _parse_json_obj,
    _upgrade_if_needed,
    brought_by_import,
    configured_declaration,
    is_imported_file,
    local_record_files,
    other_store_note,
    query_parity_history,
    report_check,
    stale_result_note,
    this_store_results,
)
from bathos.parity.ledger import (
    LEDGER_DIRNAME,
    ParityLedgerError,
    latest_per_record,
    read_entries,
)
from bathos.parity.not_established import not_established_brief
from bathos.parity.portable import not_checked_in_store
from bathos.parity.record_config import discover_record_reports
from bathos.parity.report import (
    REPORT_SCHEMA_VERSION,
    _default_report_path,
    _summarize_t3_members,
)
from bathos.parity.report_diff import diff_parity_report_files
from bathos.parity.schema import STANDARD_VERSION
from bathos.parity.store import (
    LAYER_CLI,
    LAYER_ENV,
    LAYER_PYPROJECT,
    LAYER_XDG,
    ParityStore,
    resolve_parity_store,
    validate_safe_store_segment,
)

MAX_LISTED_RECORDS = 1000
"""Maximum rows returned by :func:`list_parity_records`; the total is reported separately."""

_REPORTS_DIR = "reports"
_REGISTRATIONS_DIR = "registrations"
_DECLARATIONS_DIR = "declarations"
_IMPORTED_DIR = "imported"
_PORTABLE_MANIFEST = "portable_manifest.json"
_REPORT_SUFFIX = ".parity.report.json"
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"\.v(\d+)\.parity\.report\.json$")
_READ_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    RuntimeError,
    AttributeError,
    ParityStoreError,
)
# Sections whose manifest sha is the address of a blob in the store.
_BLOB_SECTIONS = frozenset(
    {"declarations", "inputs", "arrays", "sealed_dumps", "env_blobs", "metric_artifacts"}
)
_COUNT_KEYS = ("present", "absent", "withheld", "metadata_only", "unavailable")


class ParityStoreInfo(TypedDict):
    configured: bool
    source: str
    path: str
    trace: list[str]


class ParityRecordRow(TypedDict):
    status: str  # "ok" | "superseded" | "error" | "no_report" | "conflict" | "imported"
    record_id: str
    record_sha256: str
    file: str
    version: int
    schema_status: str
    tool: str
    reason: str
    verdicts: str  # cell verdict counts of the report, e.g. "fail 1 · pass 2"; "" if none
    verified: bool  # the report's T0-T2 hashes match its contents (checked now, in memory)
    verify_reason: str
    declaration: str  # "newest" | "older" (ledger's newest declaration) | "" (unknown)
    older_note: str  # why this report is for an older declaration; "" otherwise
    conflict: str  # why two different reports claim this version; "" otherwise
    source: str  # "imported" (only reached under imported/) | "local" | ""
    overall: str  # the report's own result, e.g. "INCONCLUSIVE"
    not_established: str  # short note on the report's own "cannot establish" lines; "" if none
    stale: str  # why the report is not of the newest local result
    other_store: str  # the report records a different parity store
    graded_by: str  # "graded by bathos X"; "" when no report was read
    run_by: list[str]  # "run by parity-run X" for each standalone runner behind the report
    not_checked: list[str]  # what an imported record left unchecked, as ``parity import`` words it


class ParityRecordListing(TypedDict):
    status: str  # "ok" | "not_configured" | "error"
    store: ParityStoreInfo
    records: list[ParityRecordRow]
    total: int
    shown: int
    truncated: bool
    reason: str


class TierChainState(TypedDict):
    verified: bool
    reason: str


class ParityReportView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256: str
    version: int
    file: str
    report: dict[str, Any] | None
    tier_chain: TierChainState | None
    reason: str


class ParityHistoryView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found"
    store: ParityStoreInfo
    record_id: str
    count: int
    records: list[dict[str, Any]]
    partial: NotRequired[bool]  # an unreadable file may hold another declaration of this record
    reason: str


class ParityDiffView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256_a: str
    record_sha256_b: str
    version_a: int
    version_b: int
    diff: dict[str, Any] | None
    conflicts: list[str]  # which sides ("A", "B") are one of two reports claiming that version
    unverified: list[str]  # which sides ("A", "B") failed their integrity check
    reason: str


class ParityRecordRowsView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id"
    store: ParityStoreInfo
    record_id: str
    rows: list[ParityRecordRow]
    unattributed: list[ParityRecordRow]
    reason: str


class ParityBundleMember(TypedDict):
    section: str
    status: str
    id: NotRequired[str]
    full_id: NotRequired[str]
    reason: NotRequired[str]


class ParityBundleView(TypedDict):
    status: str  # "ok" | "not_configured" | "error" | "invalid_id" | "not_found" | "ambiguous"
    store: ParityStoreInfo
    record_id: str
    record_sha256: str
    version: int
    bundle_sha256: str
    withheld_overlay: bool
    counts: dict[str, int]
    members: list[ParityBundleMember]
    reason: str


def _utf8_clean(value: Any) -> Any:
    """Replace what UTF-8 cannot encode (lone surrogates) in every string, recursively."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, dict):
        return {_utf8_clean(k): _utf8_clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_utf8_clean(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_utf8_clean(v) for v in value)
    return value


def _utf8_safe[T](fn: Callable[..., T]) -> Callable[..., T]:
    """Single cleaning point for every public function's return value."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        return _utf8_clean(fn(*args, **kwargs))

    return wrapper


_SOURCE_LABELS = {
    LAYER_CLI: "the --parity-store flag",
    LAYER_ENV: "the BTH_PARITY_STORE environment variable",
    LAYER_PYPROJECT: "[tool.bathos.parity] store in pyproject.toml",
    LAYER_XDG: "[parity] store in ~/.config/bathos/config.toml",
}


def store_source_label(source: str) -> str:
    """Name the setting that supplied a resolved store, for the pages and error messages."""
    for layer, label in _SOURCE_LABELS.items():
        if source == layer or source.startswith(layer):
            return label
    return source or "no setting"


def resolve_store_argument(value: str | None) -> str | None:
    """Resolve a ``--parity-store`` value against the current directory, as ``bth view`` does.

    ``None`` stays ``None``. ``"none"`` is returned unchanged and disables the store. An empty
    value is returned unchanged too, but it is not a disable: the data layer treats it as not
    given and resolves the store from BTH_PARITY_STORE and the config files. Any other value
    becomes an absolute path.
    """
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() == "none":
        return text
    if text == "":
        return text
    return str(Path(text).expanduser().resolve())


def _info(configured: bool, source: str, path: str, trace: list[str]) -> ParityStoreInfo:
    return ParityStoreInfo(configured=configured, source=source, path=path, trace=trace)


def _store_dir_problem(path: Path, source: str) -> str | None:
    """Why a configured store directory cannot be used, or None when it can.

    An OS error from the check (an inaccessible parent, an overlong name) is reported as
    text, not raised, so a bad setting gives an error page rather than a server error.
    """
    setting = store_source_label(source)
    try:
        if path.is_dir():
            return None
        if path.exists():
            return f"not a directory: {path} (set by {setting})"
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        return f"cannot access store directory {path}: {reason} (set by {setting})"
    return f"store directory does not exist: {path} (set by {setting})"


def _open_store(
    project_root: Path | str | None, parity_store: Path | str | None
) -> tuple[ParityStore | None, ParityStoreInfo, str, str]:
    """Return ``(store, info, status, reason)``. ``store`` is None unless status is ``ok``."""
    start = Path(project_root).resolve() if project_root is not None else Path.cwd().resolve()
    explicit = str(parity_store).strip() if parity_store is not None else ""
    try:
        res = resolve_parity_store(explicit=explicit or None, start_dir=start)
    except _READ_ERRORS as exc:
        return None, _info(False, "error", "", []), "error", str(exc)
    trace = [f"{layer.name}: {layer.status} ({layer.detail})" for layer in res.trace]
    if res.path is None:
        return (
            None,
            _info(False, res.source, "", trace),
            "not_configured",
            "no parity store configured",
        )
    problem = _store_dir_problem(res.path, res.source)
    if problem is not None:
        return None, _info(True, res.source, str(res.path), trace), "error", problem
    store = ParityStore(res.path)
    if store.root.exists() and not os.access(store.root, os.R_OK | os.X_OK):
        return (
            None,
            _info(True, res.source, str(res.path), trace),
            "error",
            "store directory is unreadable",
        )
    return store, _info(True, res.source, str(res.path), trace), "ok", ""


def _check_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ValueError(f"Invalid {field}: expected 64 lowercase hex characters")
    return value


def _check_version(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("Invalid version: expected a positive integer")
    return value


def _version_from_name(name: str) -> int:
    match = _VERSION_RE.search(name)
    return int(match.group(1)) if match else 1


def _row(
    status: str,
    *,
    file: str,
    record_id: str = "",
    record_sha256: str = "",
    version: int = 0,
    schema_status: str = "",
    tool: str = "",
    reason: str = "",
    verdicts: str = "",
    verified: bool = True,
    verify_reason: str = "",
    declaration: str = "",
    older_note: str = "",
    conflict: str = "",
    source: str = "",
    overall: str = "",
    stale: str = "",
    other_store: str = "",
    graded_by: str = "",
    run_by: Sequence[str] = (),
    not_established: str = "",
) -> ParityRecordRow:
    return ParityRecordRow(
        status=status,
        record_id=record_id,
        record_sha256=record_sha256,
        file=file,
        version=version,
        schema_status=schema_status,
        tool=tool,
        reason=reason,
        verdicts=verdicts,
        verified=verified,
        verify_reason=verify_reason,
        declaration=declaration,
        older_note=older_note,
        conflict=conflict,
        source=source,
        overall=overall,
        not_established=not_established,
        stale=stale,
        other_store=other_store,
        graded_by=graded_by,
        run_by=list(run_by),
        not_checked=[],
    )


def row_state(row: ParityRecordRow) -> str:
    """The one state word for a row, used by every page. Integrity and conflicts come first."""
    status = row["status"]
    if status == "error":
        return "ERROR"
    if status == "no_report":
        return "NO REPORT"
    if status == "imported":
        return "IMPORTED, NOT USED"
    if status == "conflict" or row["conflict"]:
        return "CONFLICT"
    if not row["verified"]:
        return "NOT VERIFIED"
    if row["stale"]:
        return "OUT OF DATE"
    if row["declaration"] == "older":
        return "OLDER DECLARATION"
    if status == "superseded":
        return "SUPERSEDED"
    return "NEWEST READABLE" if row["reason"] else "LATEST"


def row_note(row: ParityRecordRow) -> str:
    """Everything a reader should know about a row besides its state word."""
    parts = [row["reason"]]
    parts.extend([row["stale"], row["other_store"]])
    if not row["verified"] and row["verify_reason"].startswith("older badge format"):
        parts.append(f"Not verified, {row['verify_reason']}. Regrade it to get a current badge.")
    elif not row["verified"]:
        parts.append(
            "Integrity check failed"
            + (f" ({row['verify_reason']})" if row["verify_reason"] else "")
            + ": the report was changed after it was written, or was written by a bathos version "
            "that formats badges differently. Regrade it to tell which."
        )
    parts.extend([row["conflict"], row["older_note"]])
    if row["status"] == "imported":
        parts.append(
            "An imported copy. There is a local report or result for this "
            "declaration, so this one is not used."
        )
    elif row["source"] == "imported":
        parts.append("This report was imported from a bundle.")
    return " ".join(p for p in parts if p)


def _overall_text(view: dict[str, Any]) -> str:
    """The result the report states for its clauses, e.g. ``"INCONCLUSIVE"``."""
    view = shown_with_base_gaps(view)
    found: list[str] = []
    for clause in view.get("clauses") or ():
        axes = clause.get("axes") if isinstance(clause, dict) else None
        result = axes.get("result") if isinstance(axes, dict) else None
        value = str(result.get("value") or "") if isinstance(result, dict) else ""
        value = qualify(value, safe_qualifier(view))
        if value and value not in found:
            found.append(value)
    return "; ".join(found) + (control_suffix(view.get("parity_metadata")) if found else "")


def _verdict_text(view: dict[str, Any]) -> str:
    """Count the cell verdicts of a report, e.g. ``"fail 1 · pass 2"``."""
    cells = view.get("cells")
    if not isinstance(cells, list):
        return ""
    counts: dict[str, int] = {}
    for cell in cells:
        if isinstance(cell, dict):
            verdict = str(cell.get("verdict") or "unknown")
            counts[verdict] = counts.get(verdict, 0) + 1
    return " · ".join(f"{name} {counts[name]}" for name in sorted(counts))


def _glob(directory: Path, pattern: str, rows: list[ParityRecordRow], label: str) -> list[Path]:
    """Sorted glob. An unreadable directory becomes one error row, not an exception.

    ``Path.glob`` swallows permission errors and yields nothing, so readability is checked first.
    """
    if not os.access(directory, os.R_OK | os.X_OK):
        rows.append(_row("error", file=label, reason="store directory is unreadable"))
        return []
    try:
        return sorted(directory.glob(pattern))
    except OSError:
        rows.append(_row("error", file=label, reason="store directory is unreadable"))
        return []


def _read_report(
    path: Path, expected_rids: set[str], version: int
) -> tuple[ParityRecordRow, tuple[str, str] | None]:
    """Parse one candidate report. Returns its row and ``(record_id, sha)`` if usable.

    Error reasons are fixed strings or exception text that names no file contents.
    """
    # A candidate that the declaration or registration names is attributed to its record.
    attributed = next(iter(expected_rids)) if len(expected_rids) == 1 else ""
    if expected_rids and not path.name.endswith(_REPORT_SUFFIX):
        return _row(
            "error",
            file=path.name,
            record_id=attributed,
            version=version,
            reason="not a parity report file",
        ), None
    try:
        obj = _parse_json_obj(path.read_bytes(), source=path.name)
        view, meta = _upgrade_if_needed(obj, own_version=STANDARD_VERSION)
        if view.get("schema_version") != REPORT_SCHEMA_VERSION:
            raise ValueError("not a parity_report.v1 document")
        try:
            rid = validate_safe_store_segment(str(view.get("record_id") or ""), "record_id")
        except ValueError:
            raise ValueError("report has an invalid record_id") from None
        rsha = _check_sha(view.get("record_sha256"), "record_sha256")
    except _READ_ERRORS as exc:
        return _row(
            "error", file=path.name, record_id=attributed, version=version, reason=str(exc)
        ), None
    if expected_rids and rid not in expected_rids:
        return _row(
            "error", file=path.name, version=version, reason="report belongs to a different record"
        ), None
    tool_obj = view.get("tool")
    tool_name = str(tool_obj.get("name") or "") if isinstance(tool_obj, dict) else ""
    tag, verify_reason = report_check(obj)
    verified = not tag
    row = _row(
        "ok",
        file=path.name,
        record_id=rid,
        record_sha256=rsha,
        version=version,
        schema_status=str(meta.get("status") or ""),
        tool=tool_name,
        verdicts=_verdict_text(view),
        overall=_overall_text(view),
        not_established=not_established_brief(view),
        verified=verified,
        verify_reason=verify_reason,
        graded_by=graded_line(view),
        run_by=run_by_lines(view),
    )
    return row, (rid, rsha)


def _unreadable_newer(
    rows: list[ParityRecordRow], record_id: str, newest_readable: int
) -> list[ParityRecordRow]:
    """Unreadable files tied to this record whose version is higher than the newest readable
    one, or unknown (version 0). Their existence means the newest readable version is not
    known to be the newest."""
    return [
        r
        for r in rows
        if r["status"] == "error"
        and r["record_id"] == record_id
        and (r["version"] == 0 or r["version"] > newest_readable)
    ]


def _newest_readable_note(blocking: list[ParityRecordRow]) -> str:
    """Say what is known when a newer version could not be read."""
    named = [
        f"version {v}" if v else "an unidentified version"
        for v in sorted({r["version"] for r in blocking})
    ]
    return "newest readable version; " + ", ".join(named) + " could not be read"


def _same_content(a: Path, b: Path) -> bool:
    """True when both files hold identical bytes. An unreadable file counts as different."""
    try:
        return hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()
    except OSError:
        return False


def _newest_declarations(store: ParityStore) -> tuple[dict[str, str], set[tuple[str, str]], str]:
    """``(newest declaration sha per record, every ledgered (record, sha), problem)``.

    The ledger's append order decides, not the order of files in ``declarations/``. When the
    ledger cannot be read, *problem* says so, and then no report may be called LATEST.
    """
    ledger_dir = store.root / LEDGER_DIRNAME
    try:
        if ledger_dir.is_dir() and not os.access(ledger_dir, os.R_OK | os.X_OK):
            raise ParityLedgerError("ledger directory is not readable")
        entries = read_entries(store.root)
        latest = latest_per_record(entries)
    except Exception as exc:
        return {}, set(), f"the parity ledger could not be read ({type(exc).__name__})"
    listed = {(e.record_id, str(e.declaration_sha256).lower()) for e in entries}
    return {rid: str(e.declaration_sha256).lower() for rid, e in latest.items()}, listed, ""


_INDEX_CACHE: contextvars.ContextVar[dict[tuple[str, str], Any] | None] = contextvars.ContextVar(
    "parity_index_cache", default=None
)


@contextlib.contextmanager
def shared_index() -> Iterator[None]:
    """Build the store index once for all the reads of one page."""
    token = _INDEX_CACHE.set({})
    try:
        yield
    finally:
        _INDEX_CACHE.reset(token)


def _build_index(
    store: ParityStore,
    project_root: Path | str | None = None,
) -> tuple[list[ParityRecordRow], dict[tuple[str, str], list[tuple[int, Path]]]]:
    cache = _INDEX_CACHE.get()
    if cache is None:
        return _build_index_uncached(store, project_root)
    key = (str(store.root), str(project_root))
    if key not in cache:
        cache[key] = _build_index_uncached(store, project_root)
    return cache[key]


def _build_index_uncached(
    store: ParityStore,
    project_root: Path | str | None = None,
) -> tuple[list[ParityRecordRow], dict[tuple[str, str], list[tuple[int, Path]]]]:
    """Index report files. Returns ``(rows, versions)``; versions are ascending by version.

    Candidates come from ``declarations/<rid>/*.json`` (the declaration's report versions),
    ``registrations/*.json`` (versions beside the declaration and the report beside the
    registered result), ``imported/<rid>/*.parity.report.json``, and ``reports/*.json``.
    A declared or registered record with no report yields a ``no_report`` row.
    """
    rows: list[ParityRecordRow] = []
    cands: dict[str, tuple[Path, int, set[str]]] = {}
    known: dict[str, str] = {}
    local: set[str] = set()  # candidate paths reached other than through imported/
    declared: set[tuple[str, str]] = set()  # declared or registered (record, sha)
    decl_paths: dict[str, list[str]] = {}
    result_paths: dict[str, list[str]] = {}
    recorded_results: dict[tuple[str, str], str] = {}

    brought = brought_by_import(store.root)

    def add(path: Path, version: int, expected_rid: str, *, imported: bool = False) -> None:
        if not imported and not is_imported_file(path, store.root / _IMPORTED_DIR):
            local.add(str(path))
        # Records that share a declaration stem discover each other's reports, so keep every claimant.
        _path, _version, expected = cands.setdefault(str(path), (path, version, set()))
        if expected_rid:
            expected.add(expected_rid)

    decl_root = store.root / _DECLARATIONS_DIR
    if decl_root.is_dir():
        for rec_dir in _glob(decl_root, "*", rows, _DECLARATIONS_DIR):
            if not rec_dir.is_dir():
                continue
            try:
                rid = validate_safe_store_segment(rec_dir.name, "record_id")
            except ValueError:
                rows.append(
                    _row("error", file=_DECLARATIONS_DIR, reason="invalid record_id directory")
                )
                continue
            for meta_file in _glob(rec_dir, "*.json", rows, rec_dir.name):
                if meta_file.name == "first.json":
                    continue
                try:
                    meta = _parse_json_obj(meta_file.read_bytes(), source=meta_file.name)
                    dsha = str(meta.get("declaration_sha256") or meta_file.stem).lower()
                    src = None if brought(meta_file) else meta.get("source_path")
                    declared.add((rid, dsha))
                    if src:
                        decl_paths.setdefault(rid, []).append(str(src))
                    found = (
                        discover_record_reports(Path(str(src)), rid)
                        if src and Path(str(src)).is_file()
                        else []
                    )
                except _READ_ERRORS:
                    rows.append(_row("error", file=meta_file.name, reason="unreadable declaration"))
                    continue
                for version, path in found:
                    add(path.resolve(), version, rid)
                known.setdefault(rid, dsha)

    reg_root = store.root / _REGISTRATIONS_DIR
    if reg_root.is_dir():
        for reg_file in _glob(reg_root, "*.json", rows, _REGISTRATIONS_DIR):
            try:
                meta = _parse_json_obj(reg_file.read_bytes(), source=reg_file.name)
                rid = validate_safe_store_segment(
                    str(meta.get("record_id") or reg_file.stem), "record_id"
                )
                known[rid] = str(meta.get("declaration_sha256") or known.get(rid, "")).lower()
                if brought(reg_file):
                    meta = {
                        k: v
                        for k, v in meta.items()
                        if k not in ("decl_path", "result_path", "result_sha256")
                    }
                decl = meta.get("decl_path")
                rsha_reg = str(meta.get("declaration_sha256") or "").lower()
                if rsha_reg:
                    declared.add((rid, rsha_reg))
                    if meta.get("result_sha256"):
                        recorded_results[rid, rsha_reg] = str(meta["result_sha256"]).lower()
                if decl:
                    decl_paths.setdefault(rid, []).append(str(decl))
                if meta.get("result_path"):
                    result_paths.setdefault(rid, []).append(str(meta["result_path"]))
                found = (
                    discover_record_reports(Path(str(decl)), rid)
                    if decl and Path(str(decl)).is_file()
                    else []
                )
                res = meta.get("result_path")
                beside = _default_report_path(Path(str(res)), rid) if res else None
            except _READ_ERRORS:
                rows.append(_row("error", file=reg_file.name, reason="unreadable registration"))
                continue
            for version, path in found:
                add(path.resolve(), version, rid)
            if beside is not None:
                add(beside, _version_from_name(beside.name), rid)

    imp_root = store.root / _IMPORTED_DIR
    if imp_root.is_dir():
        for rec_dir in _glob(imp_root, "*", rows, _IMPORTED_DIR):
            if not rec_dir.is_dir():
                continue
            try:
                rid = validate_safe_store_segment(rec_dir.name, "record_id")
            except ValueError:
                rows.append(_row("error", file=_IMPORTED_DIR, reason="invalid record_id directory"))
                continue
            for path in _glob(rec_dir, f"*{_REPORT_SUFFIX}", rows, rec_dir.name):
                add(path.resolve(), _version_from_name(path.name), rid, imported=True)

    # The declaration the project names, where ``parity report show --record`` looks.
    start = project_root if project_root is not None else Path.cwd()
    imported_rids = (
        {p.name for p in _glob(imp_root, "*", [], _IMPORTED_DIR) if p.is_dir()}
        if imp_root.is_dir()
        else set()
    )
    for rid in sorted(set(known) | imported_rids):
        configured = configured_declaration(rid, start)
        if configured and Path(configured).is_file():
            decl_paths.setdefault(rid, []).append(configured)
            try:
                found = discover_record_reports(Path(configured), rid)
            except _READ_ERRORS:
                continue
            for version, path in found:
                add(path.resolve(), version, rid)

    reports_dir = store.root / _REPORTS_DIR
    if reports_dir.is_dir():
        for path in _glob(reports_dir, "*.json", rows, _REPORTS_DIR):
            if path.name == _PORTABLE_MANIFEST:
                continue
            add(path.resolve(), _version_from_name(path.name), "")

    entries: list[tuple[Path, ParityRecordRow, tuple[str, str]]] = []
    unreadable_local: set[str] = set()
    # The store's own reports first, so that they are the ones kept and served.
    for key_str in sorted(cands, key=lambda k: (k not in local, k)):
        path, version, expected = cands[key_str]
        if not path.is_file():
            continue
        row, key = _read_report(path, expected, version)
        row["source"] = "local" if key_str in local else "imported"
        row["not_checked"] = not_checked_in_store(path, store.root)
        if key is None:
            rows.append(row)
            if key_str in local and row["record_id"]:
                unreadable_local.add(row["record_id"])
        else:
            entries.append((path, row, key))

    # (record, declaration) pairs for which this store has its own report or result.
    own: set[tuple[str, str]] = {key for p, _r, key in entries if str(p) in local}
    own_results: set[tuple[str, str]] = set()
    imp = store.root / _IMPORTED_DIR
    stored_results: list[tuple[str, str]] = []  # (record, sha) of the results in results/
    for path in sorted((store.root / "results").glob("*.json")):
        try:
            obj = _parse_json_obj(path.read_bytes(), source=path.name)
        except _READ_ERRORS:
            continue  # a stray file in results/ names no record
        if not (is_imported_file(path, imp) or brought(path)):
            stored_results.append(
                (str(obj.get("record_id") or ""), str(obj.get("record_sha256") or "").lower())
            )
    own_results.update(stored_results)
    result_files: dict[str, list[tuple[int, Path]]] = {}
    for rid in sorted(set(decl_paths) | set(result_paths) | {k[0] for _p, _r, k in entries}):
        _reports, found_results = local_record_files(
            rid, decl_paths.get(rid, []), result_paths.get(rid, [])
        )
        result_files[rid] = [e for e in found_results if not is_imported_file(e[1], imp)]
        for path in [p for _v, p in result_files[rid]]:
            try:
                obj = _parse_json_obj(path.read_bytes(), source=path.name)
            except _READ_ERRORS:
                unreadable_local.add(rid)
                continue
            if str(obj.get("record_id") or "") == rid:
                own_results.add((rid, str(obj.get("record_sha256") or "").lower()))

    def not_used(path: Path, key: tuple[str, str]) -> bool:
        """True for an imported report beside this store's own report or result."""
        if str(path) in local:
            return False
        if key in own or key in own_results or key[0] in unreadable_local:
            return True
        recorded = recorded_results.get(key)
        if recorded is None:
            return False
        try:
            obj = _parse_json_obj(path.read_bytes(), source=path.name)
        except _READ_ERRORS:
            return False
        return str(obj.get("result_sha256") or "").lower() != recorded

    result_cache: dict[Path, Any] = {}
    try:
        entries_for_results = read_entries(store.root)
    except Exception:  # history reports a damaged ledger; the files still say something
        entries_for_results = []
    newest_decl, listed, ledger_problem = _newest_declarations(store)
    unledgered = {rid for rid, _sha in declared - listed}
    first_path: dict[tuple[str, str, int], Path] = {}
    first_row: dict[tuple[str, str, int], ParityRecordRow] = {}
    clashes: dict[tuple[str, str, int], list[ParityRecordRow]] = {}
    groups: dict[tuple[str, str], list[tuple[int, Path, ParityRecordRow]]] = {}
    for path, row, (rid, rsha) in entries:
        triple = (rid, rsha, row["version"])
        if triple in first_path and _same_content(first_path[triple], path):
            continue  # the same report reached by two routes (e.g. an import beside its source)
        if not_used(path, (rid, rsha)):
            row["status"] = "imported"
            rows.append(row)
            continue
        if triple in first_path:
            clashes.setdefault(triple, []).append(row)
            continue
        first_path[triple] = path
        first_row[triple] = row
        groups.setdefault((rid, rsha), []).append((row["version"], path, row))

    for triple, extra in clashes.items():
        names = sorted([first_row[triple]["file"], *[r["file"] for r in extra]])
        why = f"two different reports claim version {triple[2]}: " + ", ".join(names)
        first_row[triple]["conflict"] = why
        for r in extra:
            r["status"] = "conflict"
            r["conflict"] = why
            rows.append(r)

    versions: dict[tuple[str, str], list[tuple[int, Path]]] = {}
    for key, members in groups.items():
        members.sort(key=lambda m: (m[0], m[1].name))
        versions[key] = [(v, p) for v, p, _r in members]
        blocking = _unreadable_newer(rows, key[0], members[-1][0])
        newest = newest_decl.get(key[0], "")
        for idx, (_v, _p, row) in enumerate(members):
            row["status"] = "ok" if idx == len(members) - 1 else "superseded"
            if idx == len(members) - 1 and blocking:
                row["reason"] = _newest_readable_note(blocking)
            elif idx == len(members) - 1 and (
                ledger_problem or not newest or key[0] in unledgered
            ):
                why = ledger_problem or (
                    "the parity ledger has no entry for a declaration of this record"
                    if newest
                    else "the parity ledger has no entry for this record"
                )
                row["reason"] = f"{why}, so a newer declaration may exist"
            if idx == len(members) - 1 and row["source"] == "local":
                try:
                    report_obj = _parse_json_obj(members[-1][1].read_bytes(), source=row["file"])
                except _READ_ERRORS:
                    report_obj = {}
                row["stale"] = stale_result_note(
                    str(report_obj.get("result_sha256") or ""),
                    this_store_results(
                        store,
                        entries_for_results,
                        key[0],
                        key[1],
                        result_files.get(key[0], []),
                        brought,
                        result_cache,
                    ),
                    key[0],
                    key[1],
                    result_cache,
                )
                row["other_store"] = other_store_note(report_obj, store.root)
            if newest and (key == (key[0], newest) or key in listed):
                row["declaration"] = "newest" if newest == key[1] else "older"
            elif newest:
                row["reason"] = row["reason"] or (
                    f"its declaration is not in this store's ledger; the store's own newest is {newest[:12]}"
                )
            if row["declaration"] == "older":
                row["older_note"] = (
                    "This report grades an earlier declaration of this record. A newer "
                    f"declaration ({newest[:12]}) has been registered"
                    + ("." if (key[0], newest) in groups else " and has no report yet.")
                )
            rows.append(row)

    have = {rid for rid, _sha in versions}
    targets = dict(known)
    targets.update(newest_decl)
    for rid, dsha in sorted(targets.items()):
        if (rid, dsha) in groups:
            continue
        if rid in have and rid not in newest_decl:
            continue  # no ledger entry to say this declaration is newer than the reported one
        why = (
            "the newest declaration of this record has no report yet"
            if rid in have
            else "declared or registered, but no report file was found"
        )
        if (rid, dsha) in own_results:
            why = "a local result exists but no local report file; an imported report is not used"
        if ledger_problem or rid in unledgered:
            gap = ledger_problem or "the parity ledger has no entry for a declaration of this record"
            why += f" ({gap})"
        rows.append(
            _row(
                "no_report",
                file="",
                record_id=rid,
                record_sha256=dsha if _SHA_RE.fullmatch(dsha) else "",
                reason=why,
            )
        )

    rows.sort(
        key=lambda r: (r["record_id"], r["record_sha256"], r["version"], r["file"], r["status"])
    )
    return rows, versions


def _select(
    versions: dict[tuple[str, str], list[tuple[int, Path]]],
    record_id: str,
    record_sha256: str | None,
    version: int | None,
) -> tuple[str, tuple[int, Path] | None, str]:
    """Pick one report version. Returns ``(status, (version, path) or None, reason)``."""
    if record_sha256 is None:
        shas = sorted({sha for rid, sha in versions if rid == record_id})
        if not shas:
            return "not_found", None, f"no report for record {record_id!r}"
        if len(shas) > 1:
            return (
                "ambiguous",
                None,
                "several declarations; pass record_sha256 (" + ", ".join(shas) + ")",
            )
        record_sha256 = shas[0]
    entries = versions.get((record_id, record_sha256))
    if not entries:
        return "not_found", None, f"no report for record {record_id!r} with that record_sha256"
    if version is None:
        return "ok", entries[-1], ""
    for entry in entries:
        if entry[0] == version:
            return "ok", entry, ""
    return "not_found", None, f"no version {version} of that report"


@_utf8_safe
def list_parity_records(
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityRecordListing:
    """List up to :data:`MAX_LISTED_RECORDS` report rows, with the total count for a banner."""
    store, info, status, reason = _open_store(project_root, parity_store)
    if store is None:
        return ParityRecordListing(
            status=status, store=info, records=[], total=0, shown=0, truncated=False, reason=reason
        )
    rows, _versions = _build_index(store, project_root)
    shown = rows[:MAX_LISTED_RECORDS]
    return ParityRecordListing(
        status="ok",
        store=info,
        records=shown,
        total=len(rows),
        shown=len(shown),
        truncated=len(rows) > len(shown),
        reason="",
    )


@_utf8_safe
def list_parity_record_rows(
    record_id: str,
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityRecordRowsView:
    """Every index row of one record, from the uncapped index (no 1000-row limit).

    ``unattributed`` holds the error rows whose file could not be read far enough to name a
    record. Any of them may belong to this record, so the page shows them.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
    except ValueError as exc:
        return ParityRecordRowsView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            rows=[],
            unattributed=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    if store is None:
        return ParityRecordRowsView(
            status=status, store=info, record_id=rid, rows=[], unattributed=[], reason=reason
        )
    rows, _versions = _build_index(store, project_root)
    return ParityRecordRowsView(
        status="ok",
        store=info,
        record_id=rid,
        rows=[r for r in rows if r["record_id"] == rid],
        unattributed=[r for r in rows if r["status"] == "error" and not r["record_id"]],
        reason="",
    )


@_utf8_safe
def load_parity_record_report(
    record_id: str,
    *,
    record_sha256: str | None = None,
    report_version: int | None = None,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityReportView:
    """Load one record's report. Without ``report_version`` the highest version is served.

    ``tier_chain`` states whether T0-T2 verified in memory. T3 and the store are never
    checked here: spec 2.2 forbids implying that they were.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        want = _check_sha(record_sha256, "record_sha256") if record_sha256 is not None else None
        ver = _check_version(report_version)
    except ValueError as exc:
        return ParityReportView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256=str(record_sha256 or ""),
            version=0,
            file="",
            report=None,
            tier_chain=None,
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    view = ParityReportView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256=want or "",
        version=0,
        file="",
        report=None,
        tier_chain=None,
        reason=reason,
    )
    if store is None:
        return view
    _rows, versions = _build_index(store, project_root)
    sel_status, chosen, sel_reason = _select(versions, rid, want, ver)
    if chosen is None:
        view["status"] = sel_status
        view["reason"] = sel_reason
        return view
    chosen_version, path = chosen
    try:
        report = _parse_json_obj(path.read_bytes(), source=path.name)
    except _READ_ERRORS:
        view["status"] = "error"
        view["reason"] = "report could not be read"
        return view
    cells = report.get("cells")
    if not isinstance(cells, list) or not all(isinstance(c, dict) for c in cells):
        view["status"] = "error"
        view["reason"] = "malformed report: cells must be a list of objects"
        return view
    tag, why = report_check(report)
    tier = TierChainState(verified=not tag, reason=why)
    view["status"] = "ok"
    view["record_sha256"] = str(report.get("record_sha256") or "")
    view["version"] = chosen_version
    view["file"] = path.name
    view["report"] = report
    view["tier_chain"] = tier
    return view


@_utf8_safe
def list_parity_record_history(
    record_id: str,
    *,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityHistoryView:
    """Return the chronological versions of one record (``query_parity_history``)."""
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
    except ValueError as exc:
        return ParityHistoryView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            count=0,
            records=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    if store is None:
        return ParityHistoryView(
            status=status, store=info, record_id=rid, count=0, records=[], reason=reason
        )
    try:
        history = query_parity_history(
            record_id=rid,
            parity_store=str(store.root),
            start_dir=Path(project_root) if project_root is not None else None,
        )
    except _READ_ERRORS as exc:
        return ParityHistoryView(
            status="error", store=info, record_id=rid, count=0, records=[], reason=str(exc)
        )
    records = list(history.get("records") or [])
    partial = ""
    if history.get("partial"):
        partial = "PARTIAL: declarations may be missing. Unreadable: " + "; ".join(
            f"{u['path']}: {u['reason']}"
            for u in history.get("unreadable_files") or []
            if u.get("affects_requested")
        )
    note = str(history.get("ledger_note") or "")
    return ParityHistoryView(
        status="ok" if records else "not_found",
        store=info,
        record_id=rid,
        count=len(records),
        records=records,
        partial=bool(history.get("partial")),
        reason=" ".join(p for p in (note, partial) if p)
        if records
        else f"no history for record {rid!r}",
    )


@_utf8_safe
def diff_parity_record_reports(
    record_id: str,
    record_sha256_a: str,
    record_sha256_b: str,
    *,
    version_a: int | None = None,
    version_b: int | None = None,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityDiffView:
    """Diff two report versions of one record with ``diff_parity_report_files``.

    Omitted versions mean the highest version of that declaration. Pass two versions of
    one declaration to compare regrades.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        sha_a = _check_sha(record_sha256_a, "record_sha256_a")
        sha_b = _check_sha(record_sha256_b, "record_sha256_b")
        ver_a = _check_version(version_a)
        ver_b = _check_version(version_b)
    except ValueError as exc:
        return ParityDiffView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256_a=str(record_sha256_a),
            record_sha256_b=str(record_sha256_b),
            version_a=0,
            version_b=0,
            diff=None,
            conflicts=[],
            unverified=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    view = ParityDiffView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256_a=sha_a,
        record_sha256_b=sha_b,
        version_a=0,
        version_b=0,
        diff=None,
        conflicts=[],
        unverified=[],
        reason=reason,
    )
    if store is None:
        return view
    index_rows, versions = _build_index(store, project_root)
    st_a, chosen_a, why_a = _select(versions, rid, sha_a, ver_a)
    st_b, chosen_b, why_b = _select(versions, rid, sha_b, ver_b)
    if chosen_a is None or chosen_b is None:
        view["status"] = st_a if chosen_a is None else st_b
        view["reason"] = why_a if chosen_a is None else why_b
        return view
    view["version_a"], path_a = chosen_a
    view["version_b"], path_b = chosen_b
    try:
        diff = diff_parity_report_files(path_a, path_b)
    except _READ_ERRORS as exc:
        view["status"] = "error"
        view["reason"] = str(exc)
        return view
    for side, sha, (_v, path) in (("A", sha_a, chosen_a), ("B", sha_b, chosen_b)):
        for r in index_rows:
            if r["file"] == path.name and r["record_sha256"] == sha and r["version"] == _v:
                if r["conflict"] and side not in view["conflicts"]:
                    view["conflicts"].append(side)
                if not r["verified"] and side not in view["unverified"]:
                    view["unverified"].append(side)
    view["status"] = "ok"
    view["diff"] = diff
    return view


def _portable_overlay(path: Path, record_id: str, record_sha256: str) -> tuple[dict[str, str], bool]:
    """Read the withheld overlay from a portable manifest beside a report.

    Raises ``ValueError`` when the manifest is malformed. Returns ``({}, False)`` when it
    belongs to another record, so its withheld list is not applied.
    """
    obj = _parse_json_obj(path.read_bytes(), source=_PORTABLE_MANIFEST)
    withheld = obj.get("withheld")
    if not isinstance(withheld, list):
        raise ValueError("portable manifest withheld must be a list")
    owner = obj.get("record_id")
    if not isinstance(owner, str) or not owner:
        raise ValueError("portable manifest has no record_id")
    overlay: dict[str, str] = {}
    for item in withheld:
        if not isinstance(item, dict):
            raise ValueError("portable manifest withheld entry must be an object")
        sha = item.get("sha256")
        reason = item.get("reason")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha.strip().lower()):
            raise ValueError("portable manifest withheld entry has no valid sha256")
        if not isinstance(reason, str):
            raise ValueError("portable manifest withheld entry has no reason")
        overlay[sha.strip().lower()] = reason
    if owner != record_id or obj.get("record_sha256", record_sha256) != record_sha256:
        return {}, False
    return overlay, True


@_utf8_safe
def summarise_parity_bundle_members(
    record_id: str,
    *,
    record_sha256: str | None = None,
    report_version: int | None = None,
    project_root: Path | str | None = None,
    parity_store: Path | str | None = None,
) -> ParityBundleView:
    """Summarise the T3 bundle members of one report, overlaying WP58 withheld reasons.

    A portable manifest beside the report supplies the withheld list. It must be valid and
    belong to this record; otherwise the view is an error, or the overlay is not applied.
    """
    try:
        rid = validate_safe_store_segment(record_id, "record_id")
        want = _check_sha(record_sha256, "record_sha256") if record_sha256 is not None else None
        ver = _check_version(report_version)
    except ValueError as exc:
        return ParityBundleView(
            status="invalid_id",
            store=_info(False, "", "", []),
            record_id=str(record_id),
            record_sha256=str(record_sha256 or ""),
            version=0,
            bundle_sha256="",
            withheld_overlay=False,
            counts={},
            members=[],
            reason=str(exc),
        )
    store, info, status, reason = _open_store(project_root, parity_store)
    view = ParityBundleView(
        status=status,
        store=info,
        record_id=rid,
        record_sha256=want or "",
        version=0,
        bundle_sha256="",
        withheld_overlay=False,
        counts={},
        members=[],
        reason=reason,
    )
    if store is None:
        return view
    _rows, versions = _build_index(store, project_root)
    sel_status, chosen, sel_reason = _select(versions, rid, want, ver)
    if chosen is None:
        view["status"] = sel_status
        view["reason"] = sel_reason
        return view
    chosen_version, path = chosen
    overlay_path = path.with_name(_PORTABLE_MANIFEST)
    try:
        report = _parse_json_obj(path.read_bytes(), source=path.name)
        bundle_sha = _check_sha(report.get("bundle_sha256"), "bundle_sha256")
        manifest = _parse_json_obj(store.get_bytes(bundle_sha), source="bundle manifest")
        overlay: dict[str, str] = {}
        applied = False
        if overlay_path.is_file():
            overlay, applied = _portable_overlay(overlay_path, rid, str(report.get("record_sha256") or ""))
        summary = _summarize_t3_members(manifest, withheld_reasons=overlay)
    except _READ_ERRORS:
        view["status"] = "error"
        view["reason"] = "bundle or portable manifest could not be read"
        return view

    members: list[ParityBundleMember] = []
    for raw in summary["members"]:
        section = str(raw["section"])
        if raw["status"] == "withheld":
            withheld: ParityBundleMember = {"section": section, "status": "withheld"}
            if raw.get("reason"):
                withheld["reason"] = str(raw["reason"])
            members.append(withheld)
            continue
        full = str(raw["full_id"])
        if (
            raw["status"] == "present"
            and section in _BLOB_SECTIONS
            and (not _SHA_RE.fullmatch(full) or not store.has(full))
        ):
            members.append(
                {"section": section, "status": "unavailable", "reason": "blob not in store"}
            )
            continue
        member: ParityBundleMember = {
            "section": section,
            "status": str(raw["status"]),
            "id": str(raw["id"]),
            "full_id": full,
        }
        if raw.get("reason"):
            member["reason"] = str(raw["reason"])
        members.append(member)

    counts = dict.fromkeys(_COUNT_KEYS, 0)
    for member in members:
        counts[member["status"]] = counts.get(member["status"], 0) + 1
    view["status"] = "ok"
    view["record_sha256"] = str(report.get("record_sha256") or "")
    view["version"] = chosen_version
    view["bundle_sha256"] = bundle_sha
    view["withheld_overlay"] = applied
    view["counts"] = counts
    view["members"] = members
    return view


__all__ = [
    "MAX_LISTED_RECORDS",
    "ParityRecordRowsView",
    "list_parity_record_rows",
    "resolve_store_argument",
    "row_note",
    "row_state",
    "store_source_label",
    "ParityBundleMember",
    "ParityBundleView",
    "ParityDiffView",
    "ParityHistoryView",
    "ParityRecordListing",
    "ParityRecordRow",
    "ParityReportView",
    "ParityStoreInfo",
    "diff_parity_record_reports",
    "list_parity_record_history",
    "list_parity_records",
    "load_parity_record_report",
    "summarise_parity_bundle_members",
]
