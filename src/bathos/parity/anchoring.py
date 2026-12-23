"""Declaration lookup for parity-bound runs, and drift (WP19, spec 261123 §7.3 and §3.17).

A sidecar that names a parity record (`[parity] record`, `[parity] declaration`) is anchored by
the sha256 of its declaration file's raw bytes. That pair `(record_id, sha)` must be in the ledger
at or below the high-water mark taken at launch. Matching by sha, not by "newest entry", means a
run names the version whose bytes it was launched with, even after later declares or a revert.

Contract:

- Read only. Never writes the parity store or the ledger, and never takes the ledger lock.
- Never raises. Each failure maps to a reason code (see ``prereg_status``).
- The store is resolved from the declaration file's directory, exactly as ``declare`` resolves it
  (``resolve_start_dir`` of the resolved path). The sidecar's own store is compared and reported as
  ``store_mismatch``; the declaration's store is the one used.
- The high-water mark is taken before the declaration file is read, so a declare that lands while
  the file is hashed is after the mark and is not treated as ledgered before launch.
"""

from __future__ import annotations

import hashlib
import logging
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bathos.parity.ledger import (
    ParityLedgerEntry,
    ParityLedgerError,
    entry_hash_at,
    find_declaration_entry,
    has_record_entry,
    high_water_mark,
)
from bathos.parity.run_order import store_key
from bathos.parity.store import resolve_parity_store, resolve_start_dir
from bathos.prereg_status import (
    REASON_ANCHOR_FAILED,
    REASON_ANCHOR_TIMEOUT,
    REASON_DECLARATION_LEDGERED,
    REASON_DECLARATION_MISSING,
    REASON_DECLARATION_NOT_LEDGERED,
    REASON_DECLARATION_RECORD_MISMATCH,
    REASON_DECLARATION_UNREADABLE,
    REASON_LEDGER_UNREADABLE,
    REASON_NO_LEDGER_ENTRY,
    REASON_NO_PARITY_STORE,
    AnchorDeadlineExceeded,
)

logger = logging.getLogger(__name__)

#: Drift verdicts (`declaration_drift`).
DRIFT_MATCHES = "matches"
#: The record has ledger entries, but this file's bytes are not one of them (an edit, unrecorded).
DRIFT_DRIFTED = "drifted"
DRIFT_NO_LEDGER_ENTRY = "no_ledger_entry"
DRIFT_NO_STORE = "no_store"
#: Missing, unparseable, for another record, or the ledger could not be read.
DRIFT_UNREADABLE = "unreadable"


@dataclass(frozen=True)
class DeclarationLookup:
    """Outcome of looking up a declaration file. ``entry`` is set only on a ledgered match.
    ``sha`` and ``mark`` are kept whenever they are known, even on a failure. ``store_mismatch``
    is True when the sidecar's directory resolves to a different store than the declaration's."""

    reason: str
    sha: str | None
    entry: ParityLedgerEntry | None
    mark: str | None
    store_mismatch: bool = False
    #: debt 4439: what orders the run against later entries. ``store`` is set once the ledger was
    #: read, so an empty mark is told apart from "never looked".
    mark_hash: str | None = None
    store: str | None = None


def anchor_declaration(
    record_id: str,
    declaration_path: Path,
    *,
    parity_store: str | Path | None = None,
    sidecar_dir: Path | None = None,
    check: Callable[[], None] | None = None,
) -> DeclarationLookup:
    """Look up the declaration file's bytes among the record's ledger entries. Never raises.

    ``check`` is called before each ledger read and may raise :class:`AnchorDeadlineExceeded`.
    """
    sha: str | None = None
    mark: str | None = None
    store_mismatch = False
    mark_hash: str | None = None
    store: str | None = None
    try:
        decl = declaration_path.resolve()
        try:
            resolution = resolve_parity_store(
                explicit=parity_store, start_dir=resolve_start_dir(decl)
            )
        except Exception as exc:  # a malformed store config is a recorded status, not a crash
            logger.warning("parity store resolution failed: %s", exc)
            return DeclarationLookup(REASON_NO_PARITY_STORE, None, None, None)
        if resolution.path is None:
            return DeclarationLookup(REASON_NO_PARITY_STORE, None, None, None)
        root = resolution.path
        if sidecar_dir is not None:
            sidecar_res = resolve_parity_store(explicit=parity_store, start_dir=sidecar_dir)
            store_mismatch = sidecar_res.path != root
        # Review item 8: the mark comes first, so a declare that lands while the file is read is
        # after it.
        mark = high_water_mark(root)
        mark_hash = entry_hash_at(root, mark) if mark is not None else None
        store = store_key(root)
        if not decl.is_file():
            return DeclarationLookup(REASON_DECLARATION_MISSING, None, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
        raw = decl.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        try:
            file_record = tomllib.loads(raw.decode("utf-8"))["parity"]["record_id"]
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
            return DeclarationLookup(REASON_DECLARATION_UNREADABLE, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
        if file_record != record_id:
            return DeclarationLookup(
                REASON_DECLARATION_RECORD_MISMATCH, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
        if mark is None:
            return DeclarationLookup(REASON_NO_LEDGER_ENTRY, sha, None, None, store_mismatch, mark_hash=mark_hash, store=store)
        entry = find_declaration_entry(root, record_id, sha, up_to=mark, check=check)
        if entry is not None:
            return DeclarationLookup(REASON_DECLARATION_LEDGERED, sha, entry, mark, store_mismatch, mark_hash=mark_hash, store=store)
        if has_record_entry(root, record_id, up_to=mark, check=check):
            return DeclarationLookup(
                REASON_DECLARATION_NOT_LEDGERED, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
        return DeclarationLookup(REASON_NO_LEDGER_ENTRY, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
    except AnchorDeadlineExceeded:
        return DeclarationLookup(REASON_ANCHOR_TIMEOUT, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
    except ParityLedgerError as exc:
        logger.warning("parity ledger unreadable for %s: %s", record_id, exc)
        return DeclarationLookup(REASON_LEDGER_UNREADABLE, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)
    except Exception as exc:
        logger.warning("declaration lookup failed for %s: %s", record_id, exc)
        return DeclarationLookup(REASON_ANCHOR_FAILED, sha, None, mark, store_mismatch, mark_hash=mark_hash, store=store)


def declaration_drift(
    record_id: str,
    declaration_path: Path,
    *,
    parity_store: str | Path | None = None,
) -> str:
    """Drift verdict for the working declaration, from the same lookup the run anchor uses.

    ``matches`` when the file's bytes are a ledgered version of the record (any version, not only
    the newest: a revert is not drift). ``drifted`` when the record is ledgered but these bytes are
    not. The store is the declaration's, as in :func:`anchor_declaration`. Read only; never raises.
    """
    lookup = anchor_declaration(record_id, declaration_path, parity_store=parity_store)
    if lookup.reason == REASON_DECLARATION_LEDGERED:
        return DRIFT_MATCHES
    if lookup.reason == REASON_DECLARATION_NOT_LEDGERED:
        return DRIFT_DRIFTED
    if lookup.reason == REASON_NO_LEDGER_ENTRY:
        return DRIFT_NO_LEDGER_ENTRY
    if lookup.reason == REASON_NO_PARITY_STORE:
        return DRIFT_NO_STORE
    return DRIFT_UNREADABLE
