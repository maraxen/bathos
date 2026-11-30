"""Declaration lookup for parity-bound runs, and drift (WP19, spec 261123 §7.3 and §3.17).

A sidecar that names a parity record (`[parity] record`, `[parity] declaration`) is anchored by
the sha256 of its declaration file's raw bytes. That pair `(record_id, sha)` must be in the ledger
at or below the high-water mark taken at launch. Matching by sha, not by "newest entry", means a
run names the version whose bytes it was launched with, even after later declares or a revert.

Contract:

- Read only. Never writes the parity store or the ledger, and never takes the ledger lock.
- Never raises. Each failure maps to a reason code (see ``prereg_status``).
- The store is resolved from one input, ``start_dir``, which callers pass the same way for the run
  anchor and for drift.
"""

from __future__ import annotations

import hashlib
import logging
import tomllib
from dataclasses import dataclass
from pathlib import Path

from bathos.parity.ledger import (
    ParityLedgerEntry,
    ParityLedgerError,
    find_declaration_entry,
    has_record_entry,
    high_water_mark,
)
from bathos.parity.store import resolve_parity_store
from bathos.prereg_status import (
    REASON_ANCHOR_FAILED,
    REASON_DECLARATION_LEDGERED,
    REASON_DECLARATION_MISSING,
    REASON_DECLARATION_NOT_LEDGERED,
    REASON_DECLARATION_RECORD_MISMATCH,
    REASON_DECLARATION_UNREADABLE,
    REASON_LEDGER_UNREADABLE,
    REASON_NO_LEDGER_ENTRY,
    REASON_NO_PARITY_STORE,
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
    ``sha`` and ``mark`` are kept whenever they are known, even on a failure."""

    reason: str
    sha: str | None
    entry: ParityLedgerEntry | None
    mark: str | None


def anchor_declaration(
    record_id: str,
    declaration_path: Path,
    *,
    start_dir: Path,
    parity_store: str | Path | None = None,
) -> DeclarationLookup:
    """Look up the declaration file's bytes among the record's ledger entries. Never raises."""
    sha: str | None = None
    mark: str | None = None
    try:
        if not declaration_path.is_file():
            return DeclarationLookup(REASON_DECLARATION_MISSING, None, None, None)
        raw = declaration_path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        try:
            file_record = tomllib.loads(raw.decode("utf-8"))["parity"]["record_id"]
        except (UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError):
            return DeclarationLookup(REASON_DECLARATION_UNREADABLE, sha, None, None)
        if file_record != record_id:
            return DeclarationLookup(REASON_DECLARATION_RECORD_MISMATCH, sha, None, None)
        try:
            resolution = resolve_parity_store(explicit=parity_store, start_dir=start_dir)
        except Exception as exc:  # a malformed store config is a recorded status, not a crash
            logger.warning("parity store resolution failed: %s", exc)
            return DeclarationLookup(REASON_NO_PARITY_STORE, sha, None, None)
        if resolution.path is None:
            return DeclarationLookup(REASON_NO_PARITY_STORE, sha, None, None)
        root = resolution.path
        mark = high_water_mark(root)
        if mark is None:
            return DeclarationLookup(REASON_NO_LEDGER_ENTRY, sha, None, None)
        entry = find_declaration_entry(root, record_id, sha, up_to=mark)
        if entry is not None:
            return DeclarationLookup(REASON_DECLARATION_LEDGERED, sha, entry, mark)
        if has_record_entry(root, record_id, up_to=mark):
            return DeclarationLookup(REASON_DECLARATION_NOT_LEDGERED, sha, None, mark)
        return DeclarationLookup(REASON_NO_LEDGER_ENTRY, sha, None, mark)
    except ParityLedgerError as exc:
        logger.warning("parity ledger unreadable for %s: %s", record_id, exc)
        return DeclarationLookup(REASON_LEDGER_UNREADABLE, sha, None, mark)
    except Exception as exc:
        logger.warning("declaration lookup failed for %s: %s", record_id, exc)
        return DeclarationLookup(REASON_ANCHOR_FAILED, sha, None, mark)


def declaration_drift(
    record_id: str,
    declaration_path: Path,
    *,
    start_dir: Path,
    parity_store: str | Path | None = None,
) -> str:
    """Drift verdict for the working declaration, from the same lookup the run anchor uses.

    ``matches`` when the file's bytes are a ledgered version of the record (any version, not only
    the newest: a revert is not drift). ``drifted`` when the record is ledgered but these bytes are
    not. Read only; never raises.
    """
    lookup = anchor_declaration(
        record_id, declaration_path, start_dir=start_dir, parity_store=parity_store
    )
    if lookup.reason == REASON_DECLARATION_LEDGERED:
        return DRIFT_MATCHES
    if lookup.reason == REASON_DECLARATION_NOT_LEDGERED:
        return DRIFT_DRIFTED
    if lookup.reason == REASON_NO_LEDGER_ENTRY:
        return DRIFT_NO_LEDGER_ENTRY
    if lookup.reason == REASON_NO_PARITY_STORE:
        return DRIFT_NO_STORE
    return DRIFT_UNREADABLE
