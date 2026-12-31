"""Parity record history query, revision diff, and schema-upgrade view reader (WP47).

Implements Spec 261123 §3.15.4, §3.15.5, and §12.2 WP47:
- ``query_parity_history`` lists immutable parity record versions in chronological
  order with badges, ``standard_version``, ``probe_contract_version``, and schema
  upgrade labels when older-major records are read through registered upgraders.
- Refuses unknown newer major versions everywhere.
- ``diff_parity_history`` resolves two revisions from history and produces a
  deterministic report diff plus explicit pass-to-fail regression detection.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import tomllib
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from packaging.version import Version

from bathos import __version__
from bathos.errors import ParityRecordConfigError
from bathos.parity.badge import (
    display_badge,
    format_reference_qualifier,
    pins_headline,
    render_t0,
    render_t1,
)
from bathos.parity.base_gaps import shown_with_base_gaps
from bathos.parity.graded_by import graded_line, run_by_lines
from bathos.parity.headline import control_suffix, safe_qualifier, safe_record_headline
from bathos.parity.ledger import (
    KIND_DECLARATION,
    KIND_REGISTRATION,
    LEDGER_DIRNAME,
    ParityLedgerEntry,
    ParityLedgerError,
    read_entries,
)
from bathos.parity.not_established import not_established_brief
from bathos.parity.own_path import stored_own_path_lines
from bathos.parity.pathdisplay import display_path
from bathos.parity.record_config import (
    discover_record_reports,
    discover_record_results,
    load_record_config,
)
from bathos.parity.report import (
    REPORT_SCHEMA_VERSION,
    ParityReportVerifyError,
    canonical_report_bytes,
    verify_report_tier_chain_in_memory,
)
from bathos.parity.report_diff import diff_parity_reports
from bathos.parity.schema import (
    STANDARD_VERSION,
    SchemaVersionError,
    check_schema_version,
    get_probe_contract_version,
    get_record_upgrader,
    get_schema_upgrader,
    implementation_revision_block,
    measured_revision_token,
    parse_semver,
    resolve_authoritative_reference_from_list,
    upgrade_record_view,
)
from bathos.parity.store import (
    ParityStore,
    require_parity_store,
    resolve_start_dir,
)
from bathos.parity.superseded_note import superseded_line

HISTORY_SCHEMA_VERSION = "parity_history.v1"
HISTORY_DIFF_SCHEMA_VERSION = "parity_history_diff.v1"

_PASSING_CELL_VERDICTS = frozenset({"pass", "declared_deviation"})
_FAILING_CELL_VERDICTS = frozenset({"fail", "contested", "inconclusive", "not_run", "not_covered"})


class ParityHistoryError(ValueError):
    """Raised when parity history query or revision diff fails."""


def _parse_json_obj(raw: bytes | str, *, source: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ParityHistoryError(f"Malformed JSON in {source}: {exc}") from exc
    if not isinstance(obj, Mapping):
        raise ParityHistoryError(f"Expected JSON object in {source}")
    return dict(obj)


def _read_file_bytes(path: Path, *, source: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ParityHistoryError(f"Failed reading {source}: {exc}") from exc


def _read_store_bytes(store: ParityStore, sha: str, *, source: str) -> bytes:
    try:
        return store.get_bytes(sha)
    except (OSError, ValueError) as exc:
        raise ParityHistoryError(f"Failed reading {source}: {exc}") from exc


def _read_toml_bytes(raw: bytes, *, source: str) -> dict[str, Any]:
    try:
        obj = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityHistoryError(f"Malformed TOML in {source}: {exc}") from exc
    if not isinstance(obj, Mapping):
        raise ParityHistoryError(f"Expected TOML table in {source}")
    return dict(obj)


IMPORTED_DIR = "imported"
IMPORT_MARKER_SUFFIX = ".imported"
# One file per import, listing the store members that import added (path and sha256).
PROVENANCE_DIR = "import_provenance"
_REPORT_SUFFIX = ".parity.report.json"
_RESULT_SUFFIX = ".parity.result.json"


def _name_version(name: str) -> int:
    match = re.search(r"\.v(\d+)\.parity\.(?:report|result)\.json$", name)
    return int(match.group(1)) if match else 1


def is_imported_file(path: Path, imported_root: Path) -> bool:
    """True when *path* came from a bundle rather than from this store's own grading.

    That is a file under ``imported/``, or one written by ``parity import --out-dir``, which
    leaves a marker holding its sha256. A later local regrade under the same name differs
    from the marker and counts as local.
    """
    if path.resolve().is_relative_to(imported_root.resolve()):
        return True
    marker = path.with_name(path.name + IMPORT_MARKER_SUFFIX)
    try:
        if not marker.is_file():
            return False
        return marker.read_text(encoding="utf-8").strip() == hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, UnicodeDecodeError):
        return True  # it was imported and cannot be shown to have changed since


def _import_members(store_root: Path) -> tuple[dict[Path, str], str]:
    """``({path: sha256} of every imported member, the list file that cannot be read or "")``."""
    members: dict[Path, str] = {}
    record = store_root / PROVENANCE_DIR
    try:
        for record in sorted((store_root / PROVENANCE_DIR).glob("*.json")):
            for rel, sha in json.loads(record.read_text(encoding="utf-8"))["members"].items():
                members[store_root / rel] = str(sha)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return members, str(record)
    return members, ""


def unreadable_import_list(store_root: Path) -> str:
    """The import list of *store_root* that cannot be read, or ``""``."""
    return _import_members(store_root)[1]


def brought_by_import(store_root: Path) -> Callable[[Path], bool]:
    """A test for "this store file was added by an import, and has not changed since".

    Paths named inside such a file are the exporter's, so nothing is read through them. If
    the list of imported files cannot be read, every ledger, declaration and registration
    file is treated as imported.
    """
    brought, unreadable = _import_members(store_root)

    def is_brought(path: Path) -> bool:
        if unreadable:
            return True
        sha = brought.get(path)
        if sha is None:
            return False
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest() == sha
        except OSError:
            return True

    return is_brought


# record id, declaration sha, file sha, verdict counts, grading time
ResultSummary = tuple[str, str, str, str, datetime | None]

# Grading times closer than this do not order two results: a machine clock can step (42 s was
# seen on a WSL2 host), so a later grade can record an earlier time.
CLOCK_MARGIN = timedelta(seconds=60)


def _graded_at(obj: Mapping[str, Any]) -> datetime | None:
    """``grade_inputs.as_of`` with its time zone, or ``None`` if it cannot be compared.

    A date without a time (``--as-of 2026-12-05``) is midnight UTC.
    """
    try:
        text = str(obj["grade_inputs"]["as_of"])
        when = datetime.fromisoformat(text)
    except (KeyError, TypeError, ValueError):
        return None
    if when.tzinfo is not None:
        return when
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return when.replace(tzinfo=UTC)


def _summarise_result(path: Path) -> ResultSummary | None:
    """What the stale check needs from one result file, or ``None`` if it cannot be read."""
    try:
        return _summarise_bytes(path.read_bytes())
    except OSError:
        return None


def _summarise_bytes(raw: bytes) -> ResultSummary | None:
    try:
        obj = json.loads(raw.decode("utf-8"))
        rid = str(obj.get("record_id") or "")
        sha = str(obj.get("record_sha256") or "").lower()
        cells = [str(c.get("verdict") or "unknown") for c in obj.get("cells") or ()]
    except (ValueError, AttributeError, TypeError, RecursionError):
        return None
    counts = ", ".join(f"{v} {cells.count(v)}" for v in sorted(set(cells)))
    counts += safe_qualifier(obj)  # "pass 2" alone would hide what never ran
    return rid, sha, hashlib.sha256(raw).hexdigest(), counts, _graded_at(obj)


# version, path, verdict counts, grading time
Rival = tuple[int, Path, str, datetime | None]


def stored_result_files(
    store_root: Path, record_id: str, brought: Callable[[Path], bool]
) -> list[tuple[int, Path]]:
    """``(version, path)`` of this store's ``results/`` files that may be results of *record_id*.

    Imported files are left out. A file that cannot be read is kept only if it is named for
    the record: any other name says nothing about this record.
    """
    imported_root = store_root / IMPORTED_DIR
    named = re.compile(re.escape(record_id) + r"(\.v\d+)?(\.parity)?(\.result)?\.json")
    return [
        (_name_version(path.name), path)
        for path in sorted((store_root / "results").glob("*.json"))
        if not (is_imported_file(path, imported_root) or brought(path))
        and (named.fullmatch(path.name) or _summarise_result(path) is not None)
    ]


#: The summary of a registered result whose bytes the store never kept: no result, not a
#: damaged one. A real summary always has a file sha256.
NOT_STORED: ResultSummary = ("", "", "", "", None)

NOT_STORED_TEXT = (
    "this store does not hold the bytes of the registered result (bathos before 0.23.0 did "
    "not store them) and holds no result that it graded since. Run `bth parity regrade` for "
    "this record, which writes a new result version, then register that file with "
    "`bth parity register`"
)


#: Starts the note on a result that a later version and a later grading time both show is newer.
NEWER_RESULT = "OUT OF DATE: this store has a newer result"


def only_not_stored(paths: Sequence[tuple[int, Path]], cache: Mapping[Path, Any]) -> bool:
    """True when every entry of *paths* is a registered result the store never kept."""
    return bool(paths) and all(cache.get(path) == NOT_STORED for _v, path in paths)


def _graded_since(
    store: ParityStore,
    path: Path,
    registration: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry],
    declaration_sha: str,
) -> bool:
    """True when this store graded the result at *path* after *registration* was appended.

    By ledger position: the result records the newest entry its grade read, and the entry's
    hash shows that it was this ledger. Clock times do not decide.
    """
    try:
        obj = json.loads(path.read_bytes())
        inputs = obj["grade_inputs"]
        mark = str(inputs["ledger_high_water_mark"])
        held = ledger.get(mark)
        return (
            held is not None
            and held.entry_hash == inputs["ledger_high_water_hash"]
            and mark >= registration.entry_id
            and str(obj["record_id"]) == registration.record_id
            and str(obj["record_sha256"]).lower() == declaration_sha
            and not other_store(obj, store.root)
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def _since_registration(
    store: ParityStore, entries: Iterable[ParityLedgerEntry], record_id: str, declaration_sha: str
) -> Callable[[Path], bool]:
    """Whether a result file was graded here after the latest registration of this version."""
    ledger = {e.entry_id: e for e in entries}
    registrations = [
        e
        for e in ledger.values()
        if e.kind == KIND_REGISTRATION
        and e.record_id == record_id
        and e.declaration_sha256.lower() == declaration_sha
    ]
    latest = max(registrations, key=lambda e: e.entry_id, default=None)
    return lambda path: latest is not None and _graded_since(
        store, path, latest, ledger, declaration_sha
    )


def registered_result(
    store: ParityStore,
    entries: Iterable[ParityLedgerEntry],
    record_id: str,
    declaration_sha: str,
    others: Iterable[tuple[int, Path]],
    brought: Callable[[Path], bool],
    cache: dict[Path, ResultSummary | None],
) -> list[tuple[int, Path]]:
    """The result last registered in this store from its own grading, as ``[(version, path)]``.

    The store keeps the registered bytes, so this result still counts after its file was
    overwritten, for example by a grade into another store. The entry is then the store's
    blob, and *cache* receives its summary (the blob may be packed). While the file still
    holds the result, or once this store graded that file again no earlier, the entry is the
    file. A later registration replaces an earlier one, even when its bytes are missing.
    Damaged bytes count as a result that cannot be read. Bytes the store never kept are no
    result: a result among *others* graded here since then stands alone, else the entry is
    the blob's path with :data:`NOT_STORED`. One whose result was graded in another store,
    or that an import added, is not this store's own.
    """
    entries = list(entries)
    latest: Mapping[str, Any] | None = None
    registration: ParityLedgerEntry | None = None
    for entry in entries:
        if (
            entry.kind != KIND_REGISTRATION
            or entry.record_id != record_id
            or entry.declaration_sha256.lower() != declaration_sha
            or brought(store.root / LEDGER_DIRNAME / f"entry_{entry.entry_id}.parquet")
        ):
            continue
        try:
            payload = json.loads(entry.payload)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, Mapping) and payload.get("result_sha256"):
            latest, registration = payload, entry
    if latest is None:  # a store whose registration has no ledger entry
        meta = store.root / "registrations" / f"{record_id}.json"
        try:
            obj = json.loads(meta.read_bytes())
        except (OSError, ValueError, RecursionError):
            return []
        if (
            not isinstance(obj, Mapping)
            or str(obj.get("declaration_sha256") or "").lower() != declaration_sha
            or not obj.get("result_sha256")
            or brought(meta)
        ):
            return []
        latest = obj

    sha = str(latest["result_sha256"]).lower()
    path = Path(str(latest.get("result_path") or ""))
    version = _name_version(path.name)
    try:
        blob = store.blob_path(sha)
    except ValueError:
        return []
    summary: ResultSummary | None = None
    held = True
    try:
        held = store.has(sha)
        if held:
            raw = store.get_bytes(sha)
            if other_store(json.loads(raw), store.root):
                return []
            summary = _summarise_bytes(raw)
    except (OSError, ValueError, AttributeError, RecursionError):
        pass  # a damaged blob counts as a result that cannot be read
    if _holds_or_replaces(store, path, sha, summary):
        return [(version, path)]
    if not held:
        ledger = {e.entry_id: e for e in entries}
        if registration is not None and any(
            _graded_since(store, other, registration, ledger, declaration_sha)
            for _v, other in others
        ):
            return []
        summary = NOT_STORED
    cache[blob] = summary
    return [(version, blob)]


def _holds_or_replaces(
    store: ParityStore, path: Path, sha: str, registered: ResultSummary | None
) -> bool:
    """True when *path* still holds the registered bytes, or this store wrote it again since."""
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == sha:
            return True
        if registered is None or other_store(json.loads(raw), store.root):
            return False
        summary = _summarise_bytes(raw)
    except (OSError, ValueError, AttributeError, RecursionError):
        return False
    if summary is None or summary[:2] != registered[:2]:
        return False
    when, before = summary[4], registered[4]
    return when is not None and before is not None and when >= before


def this_store_results(
    store: ParityStore,
    entries: Iterable[ParityLedgerEntry],
    record_id: str,
    declaration_sha: str,
    beside: Iterable[tuple[int, Path]],
    brought: Callable[[Path], bool],
    cache: dict[Path, ResultSummary | None],
) -> list[tuple[int, Path]]:
    """Every result this store knows as its own for one declaration of a record.

    The files *beside* the declaration, those in ``results/``, and the registered one.
    Claims, history, the explorer and ``report show`` all decide from this list.
    """
    imported_root = store.root / IMPORTED_DIR
    files = [
        entry for entry in beside if not is_imported_file(entry[1], imported_root)
    ] + stored_result_files(store.root, record_id, brought)
    return files + registered_result(
        store, entries, record_id, declaration_sha, files, brought, cache
    )


def unordered_results(
    report_sha: str,
    results: Iterable[tuple[int, Path]],
    record_id: str,
    declaration_sha: str,
    cache: dict[Path, ResultSummary | None],
) -> tuple[list[tuple[int, Path]], list[Rival], list[Path]]:
    """``(unreadable, rivals, untimed)``: what may be newer than the graded result.

    The graded result must beat every other result of this declaration twice: a higher file
    version, and a grading time later by more than ``CLOCK_MARGIN``. Neither alone orders
    them, because a plain ``grade`` rewrites version 1 after a regrade and the clock can
    step. A file that cannot be read has no time: a higher version of the graded result
    settles it, except for version 1, which a plain ``grade`` may have rewritten since.
    *untimed* are the results of the declaration with no grading time that can be compared.
    """
    found: list[tuple[int, Path, str, str, datetime | None]] = []
    unreadable: list[tuple[int, Path]] = []
    for version, path in {p: (v, p) for v, p in results}.values():
        if path not in cache:
            cache[path] = _summarise_result(path)
        summary = cache[path]
        if summary is None or summary == NOT_STORED:
            unreadable.append((version, path))
            continue
        rid, sha, file_sha, counts, when = summary
        if rid != record_id or (declaration_sha and sha != declaration_sha):
            continue
        found.append((version, path, file_sha, counts, when))
    graded = [f for f in found if f[2] == report_sha.lower()]
    top, _path, _sha, _counts, when = max(
        graded, key=lambda f: f[0], default=(0, Path(), "", "", None)
    )
    rivals = [
        (v, path, counts, other)
        for v, path, sha, counts, other in found
        if sha != report_sha.lower()
        and not (v < top and when and other and when - other > CLOCK_MARGIN)
    ]
    return (
        sorted(
            u for u in unreadable if u[0] == 1 or u[0] >= top or cache[u[1]] == NOT_STORED
        ),
        sorted(rivals, key=lambda r: r[:2]),
        sorted(path for _v, path, _sha, _counts, other in found if other is None),
    )


def unordered_remedy(unreadable: Sequence[tuple[int, Path]], untimed: Sequence[Path]) -> str:
    """What to do about the files :func:`unordered_results` returned."""
    if unreadable:
        names = ", ".join(display_path(str(path)) for _v, path in unreadable)
        return f"Restore or remove {names}"
    remedy = "run `bth parity regrade` for this record, at least 60 seconds after the last grade"
    if untimed:
        names = ", ".join(display_path(str(path)) for path in untimed)
        remedy += f"; first move aside {names} (no grading time that can be compared)"
    return remedy


def _registered_file_note(
    store: ParityStore,
    slot: Mapping[str, Any],
    record_id: str,
    decl_sha: str,
    entries: Sequence[ParityLedgerEntry],
    brought: Callable[[Path], bool],
    imp_root: Path,
) -> str:
    """Says that the file a registration names no longer holds a registered result, or ``""``."""
    from bathos.parity.registered import not_registered_note, register_command, registered_results

    path = Path(slot["result_path"])
    if not path.is_file() or is_imported_file(path, imp_root):
        return ""
    registered = registered_results(store, record_id, decl_sha, entries=entries, brought=brought)
    if not registered:
        return ""
    return not_registered_note(
        store,
        registered,
        hashlib.sha256(_read_file_bytes(path, source=str(path))).hexdigest(),
        path,
        register_command(slot["decl_path"] or "<declaration>", path, store.root),
    )


def stale_result_note(
    report_sha: str,
    results: Iterable[tuple[int, Path]],
    record_id: str,
    declaration_sha: str,
    cache: dict[Path, ResultSummary | None],
    graded_since_registration: Callable[[Path], bool] | None = None,
) -> str:
    """Why a report may not be the report of the newest local result, or ``""``.

    *results* are this store's own result files as ``(version, path)``; the rule is
    :func:`unordered_results`. A report whose graded result is not among them is out of date.
    """
    results = list(results)
    unreadable, rivals, untimed = unordered_results(
        report_sha, results, record_id, declaration_sha, cache
    )
    if only_not_stored(unreadable, cache):
        return f"OUT OF DATE or unknown: {NOT_STORED_TEXT}."
    if unreadable:
        unreadable = [u for u in unreadable if cache[u[1]] != NOT_STORED]
        version, path = unreadable[0]
        return (
            f"OUT OF DATE or unknown: a local result (version {version}, "
            f"{display_path(str(path))}) cannot be read, so this report may not grade the newest "
            f"result. {unordered_remedy(unreadable, untimed)}"
        )
    if not rivals:
        return ""
    graded = [
        (version, summary[4])
        for version, path in results
        if (summary := cache.get(path)) is not None and summary[2] == report_sha.lower()
    ]
    top, when = max(graded, key=lambda g: g[0], default=(0, None))
    version, path, counts, latest = max(rivals, key=lambda r: r[:2])
    # The highest version must also be clearly the last one graded, ahead of this report's and of
    # every other rival: registering it then clears the note.
    if (
        when
        and latest
        and not unreadable
        and version > top
        and latest - when > CLOCK_MARGIN
        and all(v > top and t and (v == version or latest - t > CLOCK_MARGIN) for v, *_, t in rivals)
    ):
        newest = display_path(str(path))
        return (
            f"{NEWER_RESULT} (version {version}: "
            f"{counts or 'no cells'}) than the one this report grades. Build its report with "
            f"`bth parity report build {newest} --decl-path <declaration>` and register it with "
            f"`bth parity register <declaration> --result-path {newest}`"
        )
    listed = "; ".join(sorted({f"version {v}: {counts or 'no cells'}" for v, _p, counts, _w in rivals}))
    shown = ""
    if graded_since_registration is not None and not unreadable:  # the row is registered
        newest = max(rivals, key=lambda r: r[0])[1]
        if graded_since_registration(newest):
            # Registering it settles the order; another regrade would only add one.
            return (
                f"OUT OF DATE or unclear: this store has a local result ({listed}) graded "
                "after the registered one. This row shows the registered report: register the "
                "newer result to clear this, with `bth parity register <declaration> "
                f"--result-path {display_path(str(newest))}`"
            )
        shown = ". This row shows the registered report: after the regrade, register the new result"
    return (
        f"OUT OF DATE or unclear: this store has a local result ({listed}) that "
        "this report does not grade, and the file versions and grading times do not show "
        f"that the graded result is newer; {unordered_remedy(unreadable, untimed)}{shown}"
    )


def _older_badge_version(raw: Mapping[str, Any]) -> str:
    """The older bathos version whose T1 wording explains a failed badge check, or ``""``.

    Only when the body hash matches, the stored T1 matches its own hash, and the stored T0
    says what this version would say apart from the T1 reference.
    """
    try:
        badge = raw["badge"]
        body = {k: v for k, v in raw.items() if k != "badge"}
        h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
        t1, h1 = str(badge["t1"]), str(badge["t1_sha256"])
        if badge["t2_sha256"] != h2 or hashlib.sha256(t1.encode("utf-8")).hexdigest() != h1:
            return ""
        if render_t1(body, h2) == t1:
            return ""
        version = str(body["generator"]["version"])
        if Version(version) >= Version(__version__):
            return ""
        same = str(badge["t0"]) == render_t0(body, h1)
    except (KeyError, TypeError, ValueError, AttributeError, SchemaVersionError, RecursionError):
        return ""
    return version if same else ""


def report_check(raw: Mapping[str, Any]) -> tuple[str, str]:
    """``("", "")`` for a report whose badge checks out, else ``(tag, reason)``."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            verify_report_tier_chain_in_memory(raw)
    except (ParityReportVerifyError, KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        older = _older_badge_version(raw)
        if older:
            return "OLDER BADGE FORMAT", (
                f"older badge format: written by bathos {older}, whose badge wording differs; "
                "the report body hash matches"
            )
        return "NOT VERIFIED", str(exc)
    return "", ""


def other_store(graded: Mapping[str, Any], store_root: Path) -> str:
    """The parity store a report or result records, if it is not *store_root*; else ``""``."""
    meta = graded.get("parity_store")
    path = str(meta.get("path") or "") if isinstance(meta, Mapping) else ""
    return "" if path in (str(store_root), display_path(str(store_root))) else path


def other_store_note(report: Mapping[str, Any], store_root: Path) -> str:
    """Say when a report records a different parity store from the one being read."""
    path = other_store(report, store_root)
    return f"this report was graded in another store: {path}" if path else ""


def configured_declaration(record_id: str, start_dir: Path | str | None) -> str:
    """The declaration the project's ``[parity.records.<id>]`` names, or ``""``.

    This is where ``parity report show --record`` looks, and an import can leave the store
    holding only the exporter's paths.
    """
    try:
        cfg = load_record_config(record_id, start_dir=start_dir)
    except (ParityRecordConfigError, OSError):
        return ""
    return str(cfg.declaration) if cfg is not None and cfg.declaration is not None else ""


def local_record_files(
    record_id: str,
    decl_paths: Sequence[str],
    result_paths: Sequence[str] = (),
) -> tuple[list[tuple[int, Path]], list[tuple[int, Path]]]:
    """``(reports, results)`` on this host beside a declaration or a registered result.

    Each entry is ``(version, path)``, ascending. The caller checks that a file's own
    record id and declaration match, and whether it was imported (:func:`is_imported_file`).
    """
    reports: dict[Path, int] = {}
    results: dict[Path, int] = {}
    for decl in decl_paths:
        try:
            if not decl or not Path(decl).is_file():
                continue
            for ver, p in discover_record_reports(Path(decl), record_id):
                reports[p.resolve()] = ver
            for ver, p in discover_record_results(Path(decl), record_id):
                results[p.resolve()] = ver
        except (OSError, ValueError):
            continue
    for raw in result_paths:
        if not raw:
            continue
        res = Path(raw)
        if res.name.endswith(_RESULT_SUFFIX):
            sibling = res.parent / f"{res.name[: -len(_RESULT_SUFFIX)]}{_REPORT_SUFFIX}"
        else:
            sibling = res.parent / f"{record_id}{_REPORT_SUFFIX}"
        if res.is_file():
            results.setdefault(res.resolve(), _name_version(res.name))
        if sibling.is_file():
            reports.setdefault(sibling.resolve(), _name_version(sibling.name))
    def ordered(found: dict[Path, int]) -> list[tuple[int, Path]]:
        return sorted(((v, p) for p, v in found.items()), key=lambda e: (e[0], str(e[1])))

    return ordered(reports), ordered(results)


def ledger_gap_note(gaps: set[str]) -> str:
    """Say which records have a declaration or registration that the ledger does not list."""
    if not gaps:
        return ""
    return (
        "the parity ledger has no entry for a declared or registered version of "
        f"{', '.join(sorted(gaps))}; the ledger may be missing or damaged, so history may be "
        "incomplete or out of order and a newer declaration may exist"
    )


@dataclass(frozen=True)
class _Unreadable:
    """One store artifact that could not be read, with the record it is tied to (if any).

    ``record_id`` is empty when the file could not be tied to a record (for example malformed
    JSON), so it might belong to any record and is treated as relevant to every filtered query.
    """

    path: str
    kind: str
    record_id: str
    reason: str
    error: Exception

    def public(self, *, affects: bool) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "record_id": self.record_id or None,
            "reason": self.reason,
            "affects_requested": bool(affects),
        }


def _validate_report_shape(obj: Mapping[str, Any], *, source: str) -> None:
    """Refuse report fields the history view reads as objects but that are not objects."""
    meta = obj.get("parity_metadata")
    if meta is not None and not isinstance(meta, Mapping):
        raise ParityHistoryError(f"parity_metadata in {source} must be an object")


_EXPECTED_READ_ERRORS = (ParityHistoryError, SchemaVersionError, OSError, ValueError)


def _unreadable_from_error(
    path: Path | str, kind: str, record_id: str, exc: Exception
) -> _Unreadable:
    # An error that is not a read or shape failure is a code fault, so its type is named.
    reason = str(exc) if isinstance(exc, _EXPECTED_READ_ERRORS) else f"{type(exc).__name__}: {exc}"
    return _Unreadable(path=str(path), kind=kind, record_id=record_id, reason=reason, error=exc)


def _split_unreadable(
    skips: list[_Unreadable], wanted: set[str]
) -> tuple[list[dict[str, Any]], int]:
    """Entries that may belong to *wanted* (empty: every record), and a count of the others.

    Each path appears once.
    """
    mine: dict[str, dict[str, Any]] = {}
    other: set[str] = set()
    for s_ in skips:
        if not wanted or not s_.record_id or s_.record_id in wanted:
            mine.setdefault(s_.path, s_.public(affects=True))
        else:
            other.add(s_.path)
    return list(mine.values()), len(other - set(mine))


def _reference_release_label(ref: Mapping[str, Any]) -> str:
    ident = ref.get("identity")
    if not isinstance(ident, Mapping):
        return ""
    for key in ("version", "commit", "upstream_commit", "base_record", "artifact_sha256", "dump_sha256", "doi", "accession"):
        val = ident.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _matches_reference(references: Sequence[Mapping[str, Any]], target: str) -> bool:
    want = target.strip()
    if not want:
        return True
    for ref in references:
        if not isinstance(ref, Mapping):
            continue
        if str(ref.get("id") or "").strip() == want:
            return True
        ident = ref.get("identity")
        if isinstance(ident, Mapping):
            for k in ("package", "repo", "base_record", "doi", "accession"):
                val = str(ident.get(k) or "").strip()
                if val == want or (k == "base_record" and val.startswith(f"{want}@")):
                    return True
    return False


def _report_versions(
    reports: Sequence[tuple[int, Path, dict[str, Any], dict[str, Any], bytes]],
    results: Sequence[tuple[int, Path, dict[str, Any], dict[str, Any], bytes]],
) -> list[dict[str, Any]]:
    """Who graded each local report version (a result stands in where there is no report)."""
    found: dict[int, str] = {}
    for version, _p, obj, _m, _raw in [*results, *reports]:
        found[version] = graded_line(obj)
    return [{"report_version": v, "graded_by": found[v]} for v in sorted(found)]


def _shown_badge(
    report: Mapping[str, Any] | None, badge: Mapping[str, Any] | None, graded_by: str
) -> dict[str, Any] | None:
    """*badge* with the T0 and T1 a person should read."""
    if badge is None:
        return None
    shown = dict(badge)
    shown["graded_by"] = graded_by
    if report is not None and isinstance(report.get("badge"), Mapping):
        try:
            shown["t0"], shown["t1"] = display_badge(report)
        except (AttributeError, KeyError, TypeError, ValueError):
            shown["t0"] = shown["t1"] = "(badge not shown: this report cannot be rendered)"
    return shown


def _shown_t0(report: Mapping[str, Any]) -> str:
    """The T0 a note quotes, under the headline rule; a report that cannot be rendered quotes none."""
    try:
        t0 = display_badge(report)[0]
    except (AttributeError, KeyError, TypeError, ValueError):
        return "(badge not shown: this report cannot be rendered)"
    return t0 or "(no badge)"


def _synthesize_report_from_result(
    *,
    result_obj: Mapping[str, Any],
    declaration: Mapping[str, Any],
    result_sha256: str,
) -> dict[str, Any]:
    """Build a deterministic ``parity_report.v1`` body + badge from a graded result + declaration."""
    raw_parity = declaration.get("parity")
    parity_sec: Mapping[str, Any] = raw_parity if isinstance(raw_parity, Mapping) else {}
    raw_impl = declaration.get("implementation")
    impl_sec: Mapping[str, Any] = raw_impl if isinstance(raw_impl, Mapping) else {}
    refs = list(declaration.get("reference") or ())
    raw_gi = result_obj.get("grade_inputs")
    gi: Mapping[str, Any] = raw_gi if isinstance(raw_gi, Mapping) else {}
    raw_target_revs = gi.get("target_revisions")
    target_revs: Mapping[str, Any] = raw_target_revs if isinstance(raw_target_revs, Mapping) else {}
    impl_rev = str(target_revs.get("implementation") or impl_sec.get("revision") or "0" * 40)
    impl_rev_block = implementation_revision_block(result_obj)
    if impl_rev_block is not None:
        impl_rev = measured_revision_token(impl_rev_block)
    cells = list(result_obj.get("cells") or ())
    evaluated = [c for c in cells if isinstance(c, Mapping) and c.get("evidence_level") not in (None, "none")]
    if evaluated and all(c.get("evidence_level") == "reexecuted" for c in evaluated):
        ev_level = "reexecuted"
    elif evaluated:
        ev_level = "self_reported"
    else:
        ev_level = "none"

    tols = list(declaration.get("tolerance") or ())
    has_owner_tol = any(isinstance(t, Mapping) and t.get("basis") == "owner_stated" for t in tols)
    in_house_only = bool(refs) and all(isinstance(r, Mapping) and r.get("in_house") is True for r in refs)
    std_ver = str(result_obj.get("standard_version") or STANDARD_VERSION)
    raw_probe = result_obj.get("probe_contract_version")
    probe_ver = (
        raw_probe.strip()
        if isinstance(raw_probe, str) and raw_probe.strip()
        else get_probe_contract_version()
    )

    body: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "standard_version": std_ver,
        "probe_contract_version": probe_ver,
        "record_id": result_obj["record_id"],
        "record_sha256": result_obj["record_sha256"],
        "result_sha256": result_sha256,
        **({"implementation_revision": dict(impl_rev_block)} if impl_rev_block is not None else {}),
        "parity_metadata": {
            "prong": parity_sec.get("prong"),
            "layer_under_test": parity_sec.get("layer_under_test", "model"),
            "instrumentation": parity_sec.get("instrumentation", "instrumented"),
            "mode": parity_sec.get("mode", "confirmatory"),
            "strictness": parity_sec.get("strictness"),
            "badge_min_tier": parity_sec.get("badge_min_tier", "toy"),
            "control": bool(parity_sec.get("control", False)),
            "in_house_only": in_house_only,
            "has_owner_stated_tolerance": has_owner_tol,
            "reference_self_reported": any(
                isinstance(c, Mapping) and c.get("reference_source") == "evidence_bundle"
                for c in cells
            ),
            "weights_attested_only": False,
            "has_dirty_evidence_run": bool(result_obj.get("has_dirty_evidence_run", False)),
            "dirty_evidence_run_ids": list(result_obj.get("dirty_evidence_run_ids") or ()),
        },
        "tool": {
            "name": impl_sec.get("name", "unknown"),
            "repo": impl_sec.get("repo", ""),
            "revision": impl_rev,
            "licence": impl_sec.get("licence", ""),
            "third_party": bool(impl_sec.get("third_party", False)),
        },
        "references": refs,
        **(
            {"reference_set": dict(declaration["reference_set"])}
            if isinstance(declaration.get("reference_set"), Mapping)
            else {}
        ),
        "cells": cells,
        "cell_counts": dict(result_obj.get("cell_counts") or {}),
        "clauses": list(result_obj.get("clauses") or ()),
        "dual_display_result": result_obj.get("dual_display_result"),
        "gates": list(result_obj.get("gates") or ()),
        "amendments": result_obj.get("amendments", []),
        "prior_records_on_pair": int(result_obj.get("prior_records_on_pair") or 0),
        "evidence_level": ev_level,
        "bundle_sha256": result_obj.get("bundle_sha256") or ("0" * 64),
    }
    if result_obj.get("grader_version"):
        # Which keys the headline may miss depends on it.
        body["generator"] = {
            "name": "bathos",
            "version": str(result_obj["grader_version"]),
            "schema": REPORT_SCHEMA_VERSION,
        }
    raw_cb = gi.get("chained_base")
    if isinstance(raw_cb, Mapping):
        body["chained_base"] = dict(raw_cb)
    if isinstance(result_obj.get("headline_counts"), Mapping):
        body["headline_counts"] = dict(result_obj["headline_counts"])

    if pins_headline(body):
        body["headline"] = safe_record_headline(body)

    h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(body, h1)
    full = dict(body)
    full["badge"] = {
        "t0": t0,
        "t1": t1,
        "t1_sha256": h1,
        "t2_sha256": h2,
    }
    return full


def _upgrade_if_needed(
    obj: Mapping[str, Any],
    *,
    own_version: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply §3.15.4 version checks and registered upgraders, returning ``(obj, meta)``."""
    raw_ver: Any = obj.get("standard_version")
    if raw_ver is None and isinstance(obj.get("parity"), Mapping):
        raw_ver = obj["parity"].get("schema_version")
    if raw_ver is None:
        return dict(obj), {"status": "compatible", "label": None, "upgraded": False, "upgraded_from": None}

    sv_res = check_schema_version(raw_ver, own_version=own_version)
    ver_str = str(raw_ver)
    if sv_res.status == "unknown_newer_major":
        raise SchemaVersionError(sv_res.warning or f"Unsupported newer major version {ver_str!r}")
    if sv_res.status == "older_major_upgrade_needed":
        d_maj, _, _ = parse_semver(ver_str)
        has_upgrader = (get_record_upgrader(d_maj) or get_schema_upgrader(d_maj)) is not None
        upgraded, _res = upgrade_record_view(obj, own_version=own_version, require_upgrader=False)
        if has_upgrader:
            label = str(upgraded.get("schema_label") or f"upgraded from {ver_str}")
            return upgraded, {
                "status": "older_major_upgraded",
                "label": label,
                "upgraded": True,
                "upgraded_from": ver_str,
            }
        return upgraded, {
            "status": "older_major_upgrade_needed",
            "label": "upgrade-needed",
            "upgraded": False,
            "upgraded_from": ver_str,
        }
    if sv_res.status == "newer_minor_warning":
        upgraded, _ = upgrade_record_view(obj, own_version=own_version, require_upgrader=False)
        return upgraded, {
            "status": "newer_minor_warning",
            "label": "newer-minor-read-only",
            "upgraded": False,
            "upgraded_from": None,
        }
    return dict(obj), {"status": "compatible", "label": None, "upgraded": False, "upgraded_from": None}


def _scan_json_artifacts(
    store: ParityStore,
    *,
    own_version: str,
    skips: list[_Unreadable],
) -> tuple[
    dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]],
    dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]],
    dict[tuple[str, str], tuple[dict[str, Any], str, dict[str, Any]]],
    dict[str, str],
]:
    """Scan ``store/reports``, ``store/results`` and ``store/imported/*`` for report and result JSON.

    An artifact that cannot be read is appended to *skips* and left out; the scan goes on.
    """
    reports_by_key: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    imported_by_key: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    results_by_key: dict[tuple[str, str], tuple[dict[str, Any], str, dict[str, Any]]] = {}
    schema_notes: dict[str, str] = {}

    candidates: list[tuple[Path, str]] = []
    imp_root = store.root / IMPORTED_DIR
    rec_dirs: list[Path] = []
    try:
        if imp_root.is_dir():
            rec_dirs = [imp_root / n for n in sorted(os.listdir(imp_root))]
    except OSError as exc:
        skips.append(_unreadable_from_error(imp_root, "report", "", exc))
    for rec_dir in rec_dirs:
        try:
            if not rec_dir.is_dir():
                continue
            found = [rec_dir / n for n in sorted(os.listdir(rec_dir)) if n.endswith(_REPORT_SUFFIX)]
            candidates.extend((p, "report") for p in found if p.is_file())
        except OSError as exc:
            skips.append(_unreadable_from_error(rec_dir, "report", rec_dir.name, exc))
    brought = brought_by_import(store.root)
    for sub, kind in (("reports", "report"), ("results", "result")):
        d = store.root / sub
        if d.is_dir():
            candidates.extend(
                (p, kind)
                for p in sorted(d.glob("*.json"))
                if p.name != "portable_manifest.json" and not (kind == "result" and brought(p))
            )
    # One report is kept per record and declaration (imported and own apart): the last one read.
    # Order by the version in the file name, so v10 wins over v2.
    candidates.sort(key=lambda c: (_name_version(c[0].name), str(c[0])))

    for p, kind in candidates:
        try:
            raw_bytes = _read_file_bytes(p, source=str(p))
            obj = _parse_json_obj(raw_bytes, source=str(p))
        except ParityHistoryError as exc:
            skips.append(_unreadable_from_error(p, kind, "", exc))
            continue
        # A JSON object with no record_id key at all is not a record (for example a stray
        # index.json): skip it, as before. A record_id that is present but not a string
        # cannot be attributed and is reported below.
        if "record_id" not in obj:
            if p.name.endswith((_REPORT_SUFFIX, _RESULT_SUFFIX)):
                owner = p.parent.name if p.parent.parent == imp_root else ""
                exc_m = ParityHistoryError(f"No record_id in {p}")
                skips.append(_unreadable_from_error(p, kind, owner, exc_m))
            continue
        # Only a string names a record; anything else cannot be attributed.
        raw_rid = obj.get("record_id")
        rid_raw = raw_rid.strip() if isinstance(raw_rid, str) else ""
        try:
            obj_up, meta = _upgrade_if_needed(obj, own_version=own_version)
            if kind == "report" or obj_up.get("schema_version") == REPORT_SCHEMA_VERSION:
                _validate_report_shape(obj_up, source=str(p))
        except (ParityHistoryError, SchemaVersionError, TypeError, ValueError, KeyError) as exc:
            skips.append(_unreadable_from_error(p, kind, rid_raw, exc))
            continue
        if obj_up.get("schema_version") == REPORT_SCHEMA_VERSION:
            meta = {**meta, "raw": obj}
        rid = rid_raw
        rsha = str(obj_up.get("record_sha256") or "").strip().lower()
        if not rid:
            skips.append(
                _unreadable_from_error(p, kind, "", ParityHistoryError(f"No record_id in {p}"))
            )
            continue
        key = (rid, rsha)
        if meta.get("label"):
            schema_notes[f"{rid}:{rsha}"] = str(meta["label"])
        if kind == "report" or obj_up.get("schema_version") == REPORT_SCHEMA_VERSION:
            target = imported_by_key if is_imported_file(p, imp_root) else reports_by_key
            earlier = target.get(key)
            version = _name_version(p.name)
            if (
                earlier is not None
                and earlier[1]["version"] == version
                and (earlier[0] != obj_up or earlier[1].get("rival"))
            ):
                meta = {**meta, "rival": True}
            target[key] = (obj_up, {**meta, "version": version})
        else:
            res_sha = hashlib.sha256(raw_bytes).hexdigest()
            if not is_imported_file(p, imp_root):
                results_by_key[key] = (obj_up, res_sha, meta)

    return reports_by_key, imported_by_key, results_by_key, schema_notes


def _parity_metadata_mode(rep_obj: Mapping[str, Any] | None) -> str:
    meta = (rep_obj or {}).get("parity_metadata")
    return str(meta.get("mode") or "") if isinstance(meta, Mapping) else ""


def _imported_withheld(
    store: ParityStore, rec_id: str, decl_sha: str, skips: list[_Unreadable]
) -> list[dict[str, Any]]:
    """Withheld members of an imported record version, from the manifest saved at import.

    Records imported before the manifest was saved have none; the list is empty. A manifest
    for another declaration does not apply to this version.
    """
    from bathos.parity.portable import (
        PORTABLE_MANIFEST_FILENAME,
        PortableRecordError,
        read_imported_manifest,
    )

    if not rec_id or rec_id in (".", "..") or "/" in rec_id or "\\" in rec_id:
        return []
    rec_dir = store.root / IMPORTED_DIR / rec_id
    try:
        manifest = read_imported_manifest(rec_dir)
    except (OSError, ValueError, PortableRecordError) as exc:
        skips.append(
            _unreadable_from_error(rec_dir / PORTABLE_MANIFEST_FILENAME, "manifest", rec_id, exc)
        )
        return []
    if manifest is None or str(manifest.get("record_sha256") or "").lower() != decl_sha:
        return []
    return [dict(w) for w in manifest.get("withheld") or () if isinstance(w, Mapping)]


def _imported_weights_note(store: ParityStore, rec_id: str, decl_sha: str) -> list[str]:
    """``parity import``'s weights line for an import that holds no weights to hash.

    Withheld members are listed on their own, by :func:`_imported_withheld`.
    """
    from bathos.parity.portable import (
        WEIGHTS_NOT_CHECKED,
        PortableRecordError,
        read_imported_manifest,
        weights_not_checked,
    )

    if not rec_id or rec_id in (".", "..") or "/" in rec_id or "\\" in rec_id:
        return []
    rec_dir = store.root / IMPORTED_DIR / rec_id
    try:
        manifest = read_imported_manifest(rec_dir)
    except (OSError, ValueError, PortableRecordError):
        return []  # _imported_withheld already says the manifest cannot be read
    if manifest is None or str(manifest.get("record_sha256") or "").lower() != decl_sha:
        return []
    return [WEIGHTS_NOT_CHECKED] if weights_not_checked(rec_dir, manifest) else []


def _read_local(
    found: Sequence[tuple[int, Path]],
    *,
    kind: str,
    record_id: str,
    declaration_sha: str,
    own_version: str,
    skips: list[_Unreadable],
) -> tuple[list[tuple[int, Path, dict[str, Any], dict[str, Any], bytes]], bool]:
    """The files that belong to this version, and whether any file could not be read."""
    out: list[tuple[int, Path, dict[str, Any], dict[str, Any], bytes]] = []
    unreadable = False
    for ver, path in found:
        try:
            raw = _read_file_bytes(path, source=str(path))
            parsed = _parse_json_obj(raw, source=str(path))
            obj, meta = _upgrade_if_needed(parsed, own_version=own_version)
            if kind == "report":
                _validate_report_shape(obj, source=str(path))
                meta = {**meta, "raw": parsed}
        except (ParityHistoryError, SchemaVersionError, OSError, ValueError, TypeError, KeyError) as exc:
            skips.append(_unreadable_from_error(path, kind, record_id, exc))
            unreadable = True
            continue
        if str(obj.get("record_id") or "") == record_id and (
            not declaration_sha or str(obj.get("record_sha256") or "").lower() == declaration_sha
        ):
            out.append((ver, path, obj, meta, raw))
    return out, unreadable


def _collect_versions(
    store: ParityStore,
    *,
    own_version: str,
    start_dir: Path | str | None = None,
) -> tuple[list[dict[str, Any]], list[_Unreadable], list[tuple[str, str]]]:
    """Collect and order every parity record version in *store*.

    Returns ``(records, unreadable, unledgered)``; the last lists ``(record_id, sha)`` pairs
    that are declared or registered but have no ledger entry. A version or artifact that cannot be read is listed in
    *unreadable* and left out of *records*; the ledger is store-wide and still fails the whole call.
    """
    skips: list[_Unreadable] = []
    reports_by_key, imported_by_key, results_by_key, _notes = _scan_json_artifacts(
        store, own_version=own_version, skips=skips
    )

    entries_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def _ensure_slot(rec_id: str, decl_sha: str) -> dict[str, Any]:
        key = (rec_id, decl_sha)
        if key not in entries_by_key:
            entries_by_key[key] = {
                "record_id": rec_id,
                "declaration_sha256": decl_sha,
                "entry_id": "",
                "timestamp": "",
                "supersedes": "",
                "pair_key": "",
                "decl_path": None,
                "decl_paths": [],
                "result_path": None,
                "result_sha256": "",
                "head_commit": "",
                "stamp": {},
                "registered": False,
                "grade_run_id": None,
            }
        return entries_by_key[key]

    ledger_dir = store.root / LEDGER_DIRNAME
    try:
        if ledger_dir.is_dir() and not os.access(ledger_dir, os.R_OK | os.X_OK):
            raise ParityLedgerError(f"ledger directory is not readable: {ledger_dir}")
        ledger_entries = read_entries(store.root)
    except Exception as exc:  # a damaged entry can raise more than ParityLedgerError
        raise ParityHistoryError(f"Failed reading parity ledger in {store.root}: {exc}") from exc

    brought = brought_by_import(store.root)
    ledgered: set[tuple[str, str]] = set()
    declared: set[tuple[str, str]] = set()
    for le in ledger_entries:
        if le.kind not in (KIND_DECLARATION, KIND_REGISTRATION):
            continue
        try:
            payload = json.loads(le.payload) if le.payload else {}
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        ledgered.add((le.record_id, le.declaration_sha256.lower()))
        slot = _ensure_slot(le.record_id, le.declaration_sha256.lower())
        if not slot["entry_id"] or le.entry_id < slot["entry_id"]:
            slot["entry_id"] = le.entry_id
        ts = str(payload.get("registered_at") or payload.get("declared_at") or le.appended_at or "")
        if ts and (not slot["timestamp"] or le.kind == KIND_REGISTRATION):
            slot["timestamp"] = ts
        if le.supersedes:
            slot["supersedes"] = le.supersedes
        if le.pair_key:
            slot["pair_key"] = le.pair_key
        if payload.get("head_commit"):
            slot["head_commit"] = str(payload["head_commit"])
        if not brought(ledger_dir / f"entry_{le.entry_id}.parquet"):
            slot["decl_paths"] += [str(payload[k]) for k in ("source_path", "decl_path") if payload.get(k)]
            if payload.get("source_path"):
                slot["decl_path"] = str(payload["source_path"])
            if payload.get("decl_path"):
                slot["decl_path"] = str(payload["decl_path"])
            if payload.get("result_path"):
                slot["result_path"] = str(payload["result_path"])
            if payload.get("result_sha256"):
                slot["result_sha256"] = str(payload["result_sha256"]).lower()
        if payload.get("grade_run_id"):
            slot["grade_run_id"] = str(payload["grade_run_id"])
        if le.kind == KIND_REGISTRATION:
            slot["registered"] = True
            slot["stamp"] = {
                k: payload[k] for k in ("grader_version", "grader_build") if payload.get(k)
            }

    decl_root = store.root / "declarations"
    if decl_root.is_dir():
        for rec_dir in sorted(decl_root.iterdir()):
            if not rec_dir.is_dir():
                continue
            rec_id = rec_dir.name
            for meta_file in sorted(rec_dir.glob("*.json")):
                if meta_file.name == "first.json":
                    continue
                try:
                    meta = _parse_json_obj(
                        _read_file_bytes(meta_file, source=str(meta_file)), source=str(meta_file)
                    )
                except ParityHistoryError as exc:
                    skips.append(_unreadable_from_error(meta_file, "declaration_meta", rec_id, exc))
                    continue
                dsha = str(meta.get("declaration_sha256") or meta_file.stem).strip().lower()
                declared.add((rec_id, dsha))
                slot = _ensure_slot(rec_id, dsha)
                if brought(meta_file):
                    meta = {k: v for k, v in meta.items() if k != "source_path"}
                if meta.get("source_path"):
                    slot["decl_paths"].append(str(meta["source_path"]))
                if not slot["timestamp"] and meta.get("declared_at"):
                    slot["timestamp"] = str(meta["declared_at"])
                if not slot["decl_path"] and meta.get("source_path"):
                    slot["decl_path"] = str(meta["source_path"])
                if not slot["head_commit"] and meta.get("head_commit"):
                    slot["head_commit"] = str(meta["head_commit"])

    reg_root = store.root / "registrations"
    if reg_root.is_dir():
        for reg_file in sorted(reg_root.glob("*.json")):
            try:
                rmeta = _parse_json_obj(
                    _read_file_bytes(reg_file, source=str(reg_file)), source=str(reg_file)
                )
            except ParityHistoryError as exc:
                skips.append(_unreadable_from_error(reg_file, "registration", "", exc))
                continue
            rec_id = str(rmeta.get("record_id") or reg_file.stem).strip()
            dsha = str(rmeta.get("declaration_sha256") or "").strip().lower()
            if not rec_id or not dsha:
                skips.append(
                    _unreadable_from_error(
                        reg_file,
                        "registration",
                        rec_id,
                        ParityHistoryError(f"Registration in {reg_file} has no declaration_sha256"),
                    )
                )
                continue
            declared.add((rec_id, dsha))
            slot = _ensure_slot(rec_id, dsha)
            slot["registered"] = True
            if brought(reg_file):
                continue
            if rmeta.get("decl_path"):
                slot["decl_paths"].append(str(rmeta["decl_path"]))
            if not slot["result_sha256"] and rmeta.get("result_sha256"):
                slot["result_sha256"] = str(rmeta["result_sha256"]).lower()
            if not slot["result_path"] and rmeta.get("result_path"):
                slot["result_path"] = str(rmeta["result_path"])
            if not slot["decl_path"] and rmeta.get("decl_path"):
                slot["decl_path"] = str(rmeta["decl_path"])
            if not slot["timestamp"] and rmeta.get("registered_at"):
                slot["timestamp"] = str(rmeta["registered_at"])

    for (rec_id, dsha) in sorted(set(reports_by_key) | set(imported_by_key) | set(results_by_key)):
        _ensure_slot(rec_id, dsha)

    imp_root = store.root / IMPORTED_DIR
    result_cache: dict[Path, ResultSummary | None] = {}
    records: list[dict[str, Any]] = []
    for key, slot in entries_by_key.items():
        rec_id, decl_sha = key
        where = str(store.root)
        try:
            decl_obj: dict[str, Any] | None = None
            decl_meta: dict[str, Any] = {
                "status": "compatible",
                "label": None,
                "upgraded": False,
                "upgraded_from": None,
            }

            if decl_sha and len(decl_sha) == 64 and store.has(decl_sha):
                where = str(store.blob_path(decl_sha))
                parsed_decl = _read_toml_bytes(
                    _read_store_bytes(store, decl_sha, source=f"declaration blob:{decl_sha[:12]}"),
                    source=f"declaration blob:{decl_sha[:12]}",
                )
                decl_obj, decl_meta = _upgrade_if_needed(parsed_decl, own_version=own_version)
            elif slot["decl_path"] and Path(slot["decl_path"]).is_file():
                where = str(slot["decl_path"])
                raw_d = _read_file_bytes(Path(slot["decl_path"]), source=str(slot["decl_path"]))
                if not decl_sha or hashlib.sha256(raw_d).hexdigest() == decl_sha:
                    parsed_decl = _read_toml_bytes(raw_d, source=str(slot["decl_path"]))
                    decl_obj, decl_meta = _upgrade_if_needed(parsed_decl, own_version=own_version)

            res_obj: dict[str, Any] | None = None
            res_sha = str(slot["result_sha256"] or "")
            res_meta: dict[str, Any] = {
                "status": "compatible",
                "label": None,
                "upgraded": False,
                "upgraded_from": None,
            }
            if res_sha and len(res_sha) == 64 and store.has(res_sha):
                where = str(store.blob_path(res_sha))
                raw_r = _parse_json_obj(
                    _read_store_bytes(store, res_sha, source=f"result blob:{res_sha[:12]}"),
                    source=f"blob:{res_sha[:12]}",
                )
                res_obj, res_meta = _upgrade_if_needed(raw_r, own_version=own_version)
            elif key in results_by_key:
                res_obj, res_sha, res_meta = results_by_key[key]
            elif (
                slot["result_path"]
                and Path(slot["result_path"]).is_file()
                and not is_imported_file(Path(slot["result_path"]), store.root / IMPORTED_DIR)
            ):
                where = str(slot["result_path"])
                rpath = Path(slot["result_path"])
                raw_bytes = _read_file_bytes(rpath, source=str(rpath))
                cand = _parse_json_obj(raw_bytes, source=str(rpath))
                if str(cand.get("record_id") or "") == rec_id and (
                    not decl_sha or str(cand.get("record_sha256") or "").lower() == decl_sha
                ):
                    res_obj, res_meta = _upgrade_if_needed(cand, own_version=own_version)
                    res_sha = hashlib.sha256(raw_bytes).hexdigest()

            # An imported report never stands in for this store's own report or result.
            rep_entry = reports_by_key.get(key)
            imported_entry = imported_by_key.get(key)
            rep_obj: dict[str, Any] | None = rep_entry[0] if rep_entry is not None else None
            rep_meta: dict[str, Any] = (
                dict(rep_entry[1])
                if rep_entry is not None
                else {
                    "status": "compatible",
                    "label": None,
                    "upgraded": False,
                    "upgraded_from": None,
                }
            )

            decl_paths = list(slot["decl_paths"])
            configured = configured_declaration(rec_id, start_dir)
            if configured:
                decl_paths.append(configured)
            found_reports, found_results = local_record_files(
                rec_id, decl_paths, [slot["result_path"] or ""]
            )
            beside_imports = [e for e in found_reports if is_imported_file(e[1], imp_root)]
            found_reports = [e for e in found_reports if e not in beside_imports]
            found_results = [e for e in found_results if not is_imported_file(e[1], imp_root)]
            if imported_entry is None and beside_imports:
                read, _bad = _read_local(
                    beside_imports, kind="report", record_id=rec_id, declaration_sha=decl_sha,
                    own_version=own_version, skips=skips,
                )
                if read:
                    imported_entry = (read[-1][2], read[-1][3])
            local_reports, bad_report = _read_local(
                found_reports, kind="report", record_id=rec_id, declaration_sha=decl_sha,
                own_version=own_version, skips=skips,
            )
            local_results, bad_result = _read_local(
                found_results, kind="result", record_id=rec_id, declaration_sha=decl_sha,
                own_version=own_version, skips=skips,
            )
            notes: list[str] = []
            # The report beside the registered result is the registered version's report.
            if rep_obj is None and slot["result_path"]:
                registered = local_record_files(rec_id, [], [slot["result_path"]])[0]
                for _v, p, obj, meta, _raw in local_reports:
                    if registered and p == registered[0][1]:
                        rep_obj, rep_meta = obj, meta

            # From here on nothing is read from a file: a failure is in building this version.
            where = f"{store.root} (building record {rec_id!r})"
            report_source = "local" if rep_obj is not None else ""
            imported_result = str(imported_entry[0].get("result_sha256") or "") if imported_entry else ""
            own_result = bool(res_sha and imported_entry and res_sha != imported_result)
            if rep_obj is None and res_obj is None and local_reports:
                _v, _p, rep_obj, rep_meta, _raw = local_reports[-1]
                report_source = "local"
                if res_sha and str(rep_obj.get("result_sha256") or "") != res_sha:
                    notes.append("the recorded result is missing; this report grades another one")
            if rep_obj is None and res_obj is None and local_results:
                _v, _p, res_obj, res_meta, raw = local_results[-1]
                res_sha = hashlib.sha256(raw).hexdigest()
                own_result = bool(imported_entry and res_sha != imported_result)
            has_local = bool(local_reports or local_results or bad_report or bad_result or own_result)
            if rep_obj is None and imported_entry is not None and not has_local:
                rep_obj, rep_meta = imported_entry[0], dict(imported_entry[1])
                report_source = "imported"
            if rep_obj is None and res_obj is not None and decl_obj is not None:
                rep_obj = _synthesize_report_from_result(
                    result_obj=res_obj,
                    declaration=decl_obj,
                    result_sha256=res_sha or ("0" * 64),
                )
                report_source = "local_result"
            if rep_obj is None and imported_entry is not None:
                notes.append(
                    "an imported report exists but is not used: there is a local result "
                    "or report for this version, and it could not be shown"
                )
            elif (
                report_source != "imported"
                and imported_entry is not None
                and imported_entry[0] != rep_obj
            ):
                t0 = _shown_t0(imported_entry[0])
                notes.append(f"an imported report for this version is not used: {t0}")
            if report_source != "imported" and local_reports:
                newest_version, _p, newest, _m, _raw = local_reports[-1]
                if newest != rep_obj:
                    t0 = _shown_t0(newest)
                    notes.append(
                        "this row does not show the newest local report beside the declaration "
                        f"(version {newest_version}): {t0}"
                    )

            check, stale = "", ""
            if rep_obj is not None and report_source != "local_result":
                check, why = report_check(rep_meta.get("raw") or rep_obj)
                if check:
                    notes.insert(0, f"this report failed its integrity check, do not rely on the badge ({why})")
            if rep_obj is not None and report_source != "imported":
                graded = str(rep_obj.get("result_sha256") or "")
                registered = slot["registered"] and graded == slot["result_sha256"]
                stale = stale_result_note(
                    str(rep_obj.get("result_sha256") or ""),
                    this_store_results(
                        store, ledger_entries, rec_id, decl_sha, found_results, brought, result_cache
                    ),
                    rec_id,
                    decl_sha,
                    result_cache,
                    graded_since_registration=_since_registration(
                        store, ledger_entries, rec_id, decl_sha
                    )
                    if registered
                    else None,
                )
                if stale:
                    if registered and stale.startswith(NEWER_RESULT):
                        stale += ". This row shows the registered report"
                    notes.insert(0, stale)
                elsewhere = (
                    other_store_note(rep_obj, store.root) if report_source == "local" else ""
                )
                if elsewhere:
                    notes.append(elsewhere)

            if slot["registered"] and slot["result_path"]:
                changed = _registered_file_note(
                    store, slot, rec_id, decl_sha, ledger_entries, brought, imp_root
                )
                if changed:
                    notes.append(changed)

            # Merge upgrade/version metadata across declaration, result, and report views
            eff_meta = next(
                (m for m in (rep_meta, res_meta, decl_meta) if m.get("upgraded") or m.get("label")),
                decl_meta,
            )

            raw_parity_sec = (decl_obj or {}).get("parity")
            parity_sec: Mapping[str, Any] = raw_parity_sec if isinstance(raw_parity_sec, Mapping) else {}
            raw_impl_sec = (decl_obj or {}).get("implementation")
            raw_rep_tool = (rep_obj or {}).get("tool")
            impl_sec: Mapping[str, Any] = (
                raw_impl_sec
                if isinstance(raw_impl_sec, Mapping)
                else (raw_rep_tool if isinstance(raw_rep_tool, Mapping) else {})
            )
            refs = list((decl_obj or {}).get("reference") or (rep_obj or {}).get("references") or ())
            rset = (
                (decl_obj or {}).get("reference_set")
                if isinstance((decl_obj or {}).get("reference_set"), Mapping)
                else ((rep_obj or {}).get("reference_set") if isinstance((rep_obj or {}).get("reference_set"), Mapping) else None)
            )
            auth_ref = resolve_authoritative_reference_from_list(refs, rset) if refs else {}
            ref_qual = format_reference_qualifier(refs, reference_set=rset, headline=True) if refs else ""

            raw_gi = (res_obj or {}).get("grade_inputs")
            gi: Mapping[str, Any] = raw_gi if isinstance(raw_gi, Mapping) else {}
            raw_target_revs = gi.get("target_revisions")
            target_revs: Mapping[str, Any] = raw_target_revs if isinstance(raw_target_revs, Mapping) else {}
            impl_rev = str(
                target_revs.get("implementation")
                or impl_sec.get("revision")
                or slot["head_commit"]
                or ""
            )
            impl_rev_block = implementation_revision_block(res_obj or {})
            if impl_rev_block is not None:
                impl_rev = measured_revision_token(impl_rev_block)

            std_ver = str(
                (rep_obj or {}).get("standard_version")
                or (res_obj or {}).get("standard_version")
                or parity_sec.get("schema_version")
                or STANDARD_VERSION
            )
            raw_probe = (rep_obj or {}).get("probe_contract_version") or (res_obj or {}).get("probe_contract_version")
            probe_ver = (
                raw_probe.strip()
                if isinstance(raw_probe, str) and raw_probe.strip()
                else get_probe_contract_version()
            )

            badge_obj = (rep_obj or {}).get("badge") if isinstance((rep_obj or {}).get("badge"), Mapping) else None
            if badge_obj is not None and eff_meta.get("label") and eff_meta.get("upgraded"):
                # Preserve canonical badge hashes while exposing the upgrade label on the view
                pass

            # A synthesized report does not name its grader: its result does. With neither on
            # disk, the registration still does.
            stamped = res_obj if report_source == "local_result" else (rep_obj or res_obj)
            stamped = stamped or slot["stamp"]
            # Declared or amended and never graded: there is no grade to name.
            graded = bool(rep_obj or res_obj or slot["registered"])
            graded_by = graded_line(stamped) if graded else None
            run_by = run_by_lines(rep_obj or {})

            # Withheld members describe the imported bundle, so show them only with its report.
            from_import = report_source == "imported" or (
                imported_entry is not None and imported_entry[0] == rep_obj
            )
            if rep_meta.get("rival"):
                notes.append(
                    "two different reports claim the version shown; do not rely on this badge"
                )
            control = control_suffix(parity_sec or (rep_obj or {}).get("parity_metadata"))
            if control:
                notes.append(control.removeprefix(" · "))
            withheld = _imported_withheld(store, rec_id, decl_sha, skips)
            unchecked: list[str] = []
            if not from_import:
                withheld = []
            else:
                unchecked = _imported_weights_note(store, rec_id, decl_sha)
            records.append(
                {
                    "revision": f"{rec_id}@{decl_sha[:12]}" if decl_sha else rec_id,
                    "record_id": rec_id,
                    "declaration_sha256": decl_sha,
                    "declaration_sha12": decl_sha[:12],
                    "result_sha256": res_sha,
                    "entry_id": slot["entry_id"],
                    "timestamp": slot["timestamp"],
                    "tool": str(impl_sec.get("name") or ""),
                    "implementation_revision": impl_rev,
                    "references": refs,
                    "reference_id": str(auth_ref.get("id") or ""),
                    "reference_kind": str(auth_ref.get("kind") or ""),
                    "reference_release": _reference_release_label(auth_ref),
                    "reference_qualifier": ref_qual,
                    "mode": str(
                        parity_sec.get("mode")
                        or _parity_metadata_mode(rep_obj)
                        or ""
                    ),
                    "registered": bool(slot["registered"]),
                    "supersedes": slot["supersedes"] or str(parity_sec.get("supersedes") or ""),
                    "standard_version": std_ver,
                    "probe_contract_version": probe_ver,
                    "schema_status": eff_meta["status"],
                    "schema_label": eff_meta["label"],
                    "upgraded": bool(eff_meta["upgraded"]),
                    "upgraded_from": eff_meta["upgraded_from"],
                    "badge": _shown_badge(
                        shown_with_base_gaps(rep_obj, store.root) if rep_obj else rep_obj,
                        badge_obj,
                        graded_by or "",
                    ),
                    "graded_by": graded_by,
                    "run_by": run_by,
                    "report_versions": _report_versions(local_reports, local_results),
                    "headline": safe_record_headline(
                        shown_with_base_gaps(rep_obj or res_obj or {}, store.root)
                    )
                    + control,
                    **(
                        {"not_established": brief}
                        if (brief := not_established_brief(rep_obj or res_obj or {}))
                        else {}
                    ),
                    "rival": bool(rep_meta.get("rival")),
                    "clauses": list((rep_obj or res_obj or {}).get("clauses") or ()),
                    "withheld": withheld,
                    **({"not_checked": unchecked} if unchecked else {}),
                    **(
                        {"cannot_establish": own_path}
                        if (
                            own_path := stored_own_path_lines(rep_obj or {})
                            or stored_own_path_lines(res_obj or {})
                        )
                        else {}
                    ),
                    "report_source": report_source,
                    "report_note": "; ".join(notes),
                    "report_check": check,
                    "report_stale": bool(stale),
                    "_report_obj": rep_obj,
                    "_shown_obj": rep_obj or res_obj or {},
                    "_decl_path": str(slot.get("decl_path") or ""),
                }
            )
        except (
            ParityHistoryError,
            SchemaVersionError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
        ) as exc:
            # One version with a wrong-typed or unreadable field must not break the others.
            skips.append(_unreadable_from_error(where, "version", rec_id, exc))
            continue

    records.sort(
        key=lambda r: (
            0 if r["entry_id"] else 1,
            r["entry_id"],
            r["timestamp"],
            r["record_id"],
            r["declaration_sha256"],
        )
    )
    return records, skips, sorted(declared - ledgered)


def evidence_note(parity_store: Path | str | None, catalog_dir: Path | str | None) -> str:
    """What a listing does not show: whether the evidence of its records is still there."""
    options = "".join(
        f" --{flag} {shlex.quote(str(value))}"
        for flag, value in (("parity-store", parity_store), ("catalog-dir", catalog_dir))
        if value
    )
    return (
        "This list does not check the stored evidence of a record: "
        f"`bth parity grade <declaration> --verify{options}` does."
    )


def query_parity_history(
    *,
    tool: str = "",
    reference: str = "",
    record_id: str = "",
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    start_dir: Path | None = None,
    own_version: str = STANDARD_VERSION,
) -> dict[str, Any]:
    """Query immutable parity record versions in chronological order (WP47)."""
    eff_start = resolve_start_dir(start_dir) if parity_store is None else start_dir
    store, store_res = require_parity_store(explicit=parity_store, start_dir=eff_start)
    all_records, skips, unledgered = _collect_versions(
        store, own_version=own_version, start_dir=start_dir
    )

    want_tool = tool.strip()
    want_ref = reference.strip()
    want_rec = record_id.strip()

    # Nothing readable at all: fail, naming the artifact that may hold the requested record.
    # Otherwise return what is readable and list every unreadable artifact beside it.
    if not want_rec and not all_records and skips:
        first = skips[0]
        if isinstance(first.error, (ParityHistoryError, SchemaVersionError)):
            raise first.error
        raise ParityHistoryError(f"No readable parity record; {first.path}: {first.reason}") from first.error
    affecting = [
        s_ for s_ in skips if (not want_rec) or not s_.record_id or s_.record_id == want_rec
    ]
    if want_rec and affecting and not any(r["record_id"] == want_rec for r in all_records):
        names = "; ".join(f"{s_.path} ({s_.reason})" for s_ in affecting)
        raise ParityHistoryError(
            f"No readable parity record {want_rec!r}: unreadable file(s) may belong to it: {names}"
        ) from affecting[0].error

    filtered: list[dict[str, Any]] = []
    for rec in all_records:
        if want_tool and rec["tool"] != want_tool:
            continue
        if want_rec and rec["record_id"] != want_rec:
            continue
        if want_ref and not _matches_reference(rec.get("references") or (), want_ref):
            continue
        public = {k: v for k, v in rec.items() if not k.startswith("_")}
        if note := superseded_line(
            rec.get("_shown_obj") or {},
            parity_store=store.root,
            catalog_dir=catalog_dir,
            decl_path=rec.get("_decl_path") or None,
        ):
            public["superseded_note"] = note
        filtered.append(public)

    unreadable, other_count = _split_unreadable(skips, {want_rec} if want_rec else set())
    return {
        "schema_version": HISTORY_SCHEMA_VERSION,
        "standard_version": own_version,
        "probe_contract_version": get_probe_contract_version(),
        "parity_store": {"path": str(store.root), "layer": store_res.source},
        "filters": {
            "tool": want_tool or None,
            "reference": want_ref or None,
            "record_id": want_rec or None,
        },
        "count": len(filtered),
        "records": filtered,
        "unreadable_files": unreadable,
        "partial": bool(unreadable),
        "unreadable_other_records": other_count,
        "ledger_note": ledger_gap_note(
            {rid for rid, _sha in unledgered if not want_rec or rid == want_rec}
        ),
        "evidence_note": evidence_note(parity_store, catalog_dir) if filtered else "",
    }


def _resolve_history_revision(
    rev: str,
    records: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any]:
    token = rev.strip()
    if not token:
        raise ParityHistoryError("Revision identifier must not be empty")

    matches: list[Mapping[str, Any]] = []
    if "@" in token:
        rid_part, sha_part = token.split("@", 1)
        rid_clean = rid_part.strip()
        sha_norm = sha_part.strip().lower()
        if not rid_clean or not re.fullmatch(r"[0-9a-f]{1,64}", sha_norm):
            raise ParityHistoryError(
                f"Malformed revision identifier {rev!r}; expected <record_id>@<sha_prefix>"
            )
        matches = [
            r
            for r in records
            if r["record_id"] == rid_clean and r["declaration_sha256"].startswith(sha_norm)
        ]
    else:
        exact_rid = [r for r in records if r["record_id"] == token]
        if exact_rid:
            matches = exact_rid
        else:
            norm = token.lower()
            entry_norm = token.lstrip("#")
            if entry_norm.isdigit():
                padded = f"{int(entry_norm):012d}"
                matches = [r for r in records if r["entry_id"] == padded or r["entry_id"] == entry_norm]
            if not matches and len(norm) >= 6:
                matches = [
                    r
                    for r in records
                    if r["declaration_sha256"].startswith(norm)
                    or str(r.get("implementation_revision") or "").lower().startswith(norm)
                ]

    if not matches:
        raise ParityHistoryError(f"Revision {rev!r} not found in parity history")
    if len(matches) > 1:
        revs = [str(m["revision"]) for m in matches[:5]]
        raise ParityHistoryError(
            f"Revision {rev!r} is ambiguous ({len(matches)} matches: {revs}); pass <record_id>@<sha12>"
        )
    rec = matches[0]
    if rec.get("_report_obj") is None:
        raise ParityHistoryError(f"Revision {rec['revision']!r} has no graded result or report to diff")
    return rec


def _detect_regressions(diff: Mapping[str, Any]) -> list[dict[str, Any]]:
    regressions: list[dict[str, Any]] = []
    for vc in diff.get("verdict_changes") or ():
        if not isinstance(vc, Mapping):
            continue
        v_from = str(vc.get("from") or "")
        v_to = str(vc.get("to") or "")
        if v_from in _PASSING_CELL_VERDICTS and v_to in _FAILING_CELL_VERDICTS:
            regressions.append(
                {
                    "kind": "cell_verdict_regression",
                    "cell_id": vc.get("cell_id"),
                    "component_id": vc.get("component_id"),
                    "use_id": vc.get("use_id"),
                    "from": v_from,
                    "to": v_to,
                }
            )
    for cc in diff.get("clause_axis_changes") or ():
        if not isinstance(cc, Mapping):
            continue
        axes = cc.get("axes")
        if not isinstance(axes, Mapping):
            continue
        res_ax = axes.get("result")
        if not isinstance(res_ax, Mapping):
            continue
        r_from = str(res_ax.get("from") or "")
        r_to = str(res_ax.get("to") or "")
        from_ok = r_from.startswith(("PASSES", "VALID"))
        to_bad = r_to in ("FAILS", "CONTESTED", "INCONCLUSIVE", "NO RESULT")
        if from_ok and to_bad:
            regressions.append(
                {
                    "kind": "clause_result_regression",
                    "clause_id": cc.get("clause_id"),
                    "from": r_from,
                    "to": r_to,
                }
            )
    return regressions


def diff_parity_history(
    rev_a: str,
    rev_b: str,
    *,
    tool: str = "",
    reference: str = "",
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    start_dir: Path | None = None,
    own_version: str = STANDARD_VERSION,
) -> dict[str, Any]:
    """Compare two parity record revisions in history and report regressions (WP47)."""
    _ = catalog_dir
    eff_start = resolve_start_dir(start_dir) if parity_store is None else start_dir
    store, store_res = require_parity_store(explicit=parity_store, start_dir=eff_start)
    all_records, skips, unledgered = _collect_versions(
        store, own_version=own_version, start_dir=start_dir
    )

    want_tool = tool.strip()
    want_ref = reference.strip()
    pool = [
        r
        for r in all_records
        if (not want_tool or r["tool"] == want_tool)
        and (not want_ref or _matches_reference(r.get("references") or (), want_ref))
    ]

    try:
        rec_a = _resolve_history_revision(rev_a, pool)
        rec_b = _resolve_history_revision(rev_b, pool)
    except ParityHistoryError as exc:
        asked = {t.strip().partition("@")[0] for t in (rev_a, rev_b) if "@" in t}
        near = [s_ for s_ in skips if not asked or not s_.record_id or s_.record_id in asked]
        if near:
            names = ", ".join(sorted({s_.path for s_ in near}))
            raise ParityHistoryError(f"{exc}; unreadable file(s) may hold it: {names}") from exc
        raise
    for rev, rec in ((rev_a, rec_a), (rev_b, rec_b)):
        _rid, sep, sha = rev.strip().partition("@")
        if sep and len(sha.strip()) >= 12:
            continue
        entry = rev.strip().lstrip("#")
        if entry.isdigit() and rec["entry_id"] in (entry, f"{int(entry):012d}"):
            continue
        blockers = [s_ for s_ in skips if not s_.record_id or s_.record_id == rec["record_id"]]
        if blockers:
            names = ", ".join(sorted({s_.path for s_ in blockers}))
            raise ParityHistoryError(
                f"Revision {rev!r} cannot be resolved safely: unreadable file(s) may hold another "
                f"match: {names}. Pass <record_id>@<sha12>."
            )
    wanted = {rec_a["record_id"], rec_b["record_id"]}
    unreadable, other_count = _split_unreadable(skips, wanted)
    rep_a = rec_a["_report_obj"]
    rep_b = rec_b["_report_obj"]

    diff = diff_parity_reports(rep_a, rep_b)
    regressions = _detect_regressions(diff)
    return {
        **diff,
        "history_schema_version": HISTORY_DIFF_SCHEMA_VERSION,
        "parity_store": {"path": str(store.root), "layer": store_res.source},
        "rev_a": {k: v for k, v in rec_a.items() if k != "_report_obj"},
        "rev_b": {k: v for k, v in rec_b.items() if k != "_report_obj"},
        "regressions": regressions,
        "has_regressions": bool(regressions),
        "unreadable_files": unreadable,
        "partial": bool(unreadable),
        "unreadable_other_records": other_count,
        "ledger_note": ledger_gap_note({rid for rid, _sha in unledgered if rid in wanted}),
    }


__all__ = [
    "HISTORY_DIFF_SCHEMA_VERSION",
    "HISTORY_SCHEMA_VERSION",
    "ParityHistoryError",
    "diff_parity_history",
    "query_parity_history",
]
