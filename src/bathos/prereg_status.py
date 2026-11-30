"""Per-run prereg status, recorded for every `bth run` (spec 261123 §7.3, WP19).

Statuses: ``committed`` (the sidecar matches HEAD, and for a parity-bound run the declaration
version is in the ledger), ``uncommitted`` (modified, untracked, not ledgered, or the check timed
out), ``bypassed`` (``--no-sidecar``), ``unverifiable`` (no git repository, or git unavailable).

Every reason is a short code, kept in the run's metadata and event, never in a new column.

Contract:

- Light: stdlib only. Ordinary runs import only this module. A parity-bound run lazily imports
  ``bathos.parity.anchoring`` for the ledger lookup.
- Read only. Never writes the parity store, the ledger, or the sidecar.
- Bounded. The whole evaluation (git and store) runs in one worker thread with a single budget,
  ``[provenance] anchor_timeout_s`` (default 10 s). Past the budget the status is ``uncommitted``
  with reason ``anchor_timeout``, and the run proceeds.
- Never raises. A failure is a recorded status.
- Git is run with every ``GIT_*`` variable removed from the environment (so ``GIT_DIR`` and
  friends cannot point it at another repository) and ``core.useReplaceRefs=false``. A checkout
  with CRLF line endings (``core.autocrlf``) does not match the HEAD blob, so it reads as
  ``uncommitted``: the safe direction.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bathos.sidecar import DEFAULT_ANCHOR_TIMEOUT_S

logger = logging.getLogger(__name__)

PREREG_COMMITTED = "committed"
PREREG_UNCOMMITTED = "uncommitted"
PREREG_BYPASSED = "bypassed"
PREREG_UNVERIFIABLE = "unverifiable"

REASON_NO_SIDECAR_FLAG = "no_sidecar_flag"
REASON_NO_SIDECAR_FILE = "no_sidecar_file"
REASON_SIDECAR_MATCHES_HEAD = "sidecar_matches_head"
REASON_SIDECAR_MODIFIED = "sidecar_modified"
REASON_SIDECAR_UNTRACKED = "sidecar_untracked"
REASON_NO_REPO = "no_git_repository"
REASON_GIT_UNAVAILABLE = "git_unavailable"
REASON_ANCHOR_TIMEOUT = "anchor_timeout"
REASON_ANCHOR_FAILED = "anchor_failed"
REASON_NO_PARITY_STORE = "no_parity_store"
REASON_LEDGER_UNREADABLE = "ledger_unreadable"
REASON_NO_LEDGER_ENTRY = "no_ledger_entry"
REASON_DECLARATION_NOT_LEDGERED = "declaration_not_ledgered"
REASON_DECLARATION_MISSING = "declaration_missing"
REASON_DECLARATION_UNREADABLE = "declaration_unreadable"
REASON_DECLARATION_RECORD_MISMATCH = "declaration_record_mismatch"
REASON_DECLARATION_LEDGERED = "declaration_ledgered"


@dataclass(frozen=True)
class PreregResult:
    """What the run row and its metadata record. The sha fields are None when unknown."""

    status: str
    reason: str
    sidecar_sha256: str | None = None
    declaration_blob_sha256: str | None = None
    ledger_entry_id: str | None = None
    high_water_mark: str | None = None

    def as_metadata(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "sidecar_sha256": self.sidecar_sha256,
            "declaration_blob_sha256": self.declaration_blob_sha256,
            "ledger_entry_id": self.ledger_entry_id,
            "high_water_mark": self.high_water_mark,
        }


def scrubbed_git_env() -> dict[str, str]:
    """The process environment without any GIT_* variable."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(args: list[str], cwd: Path, timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.useReplaceRefs=false", *args],
        cwd=str(cwd),
        env=scrubbed_git_env(),
        capture_output=True,
        timeout=timeout_s,
        check=False,
    )


def _has_git_ancestor(directory: Path) -> bool:
    """A filesystem check, no subprocess: is there a .git (directory or file) at or above?"""
    return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))


def sidecar_commit_state(
    sidecar_path: Path, sidecar_sha256: str, *, timeout_s: float
) -> tuple[str, str]:
    """(status, reason) for the sidecar against HEAD.

    The sidecar sha is the one the runner computed when it read the sidecar. The file is not read
    again here, so a sidecar edited during the run cannot pass as the one that was launched.
    Git is consulted only when a .git exists above the sidecar; otherwise the run is unverifiable.
    """
    directory = sidecar_path.parent
    if not _has_git_ancestor(directory):
        return PREREG_UNVERIFIABLE, REASON_NO_REPO
    try:
        head = _git(["cat-file", "blob", f"HEAD:./{sidecar_path.name}"], directory, timeout_s)
        if head.returncode == 0:
            if hashlib.sha256(head.stdout).hexdigest() == sidecar_sha256:
                return PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD
            return PREREG_UNCOMMITTED, REASON_SIDECAR_MODIFIED
        inside = _git(["rev-parse", "--is-inside-work-tree"], directory, timeout_s)
    except subprocess.TimeoutExpired:
        return PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT
    except OSError:
        return PREREG_UNVERIFIABLE, REASON_GIT_UNAVAILABLE
    if inside.returncode != 0:
        return PREREG_UNVERIFIABLE, REASON_NO_REPO
    return PREREG_UNCOMMITTED, REASON_SIDECAR_UNTRACKED


def _parity_branch(
    sidecar_path: Path,
    sidecar_sha256: str,
    record_id: str,
    declaration: str,
    *,
    budget_s: float,
    parity_store: str | Path | None,
) -> PreregResult:
    # Lazy: only a parity-bound run loads the store and ledger code.
    from bathos.parity.anchoring import anchor_declaration

    lookup = anchor_declaration(
        record_id,
        sidecar_path.parent / declaration,
        start_dir=sidecar_path.parent,
        parity_store=parity_store,
    )
    if lookup.entry is None:
        return PreregResult(
            PREREG_UNCOMMITTED,
            lookup.reason,
            sidecar_sha256,
            lookup.sha,
            None,
            lookup.mark,
        )
    status, reason = sidecar_commit_state(sidecar_path, sidecar_sha256, timeout_s=budget_s)
    return PreregResult(
        status,
        reason,
        sidecar_sha256,
        lookup.sha,
        lookup.entry.entry_id,
        lookup.mark,
    )


def _bounded(
    budget_s: float, work: Callable[[], PreregResult], sidecar_sha256: str | None
) -> PreregResult:
    """Run ``work`` in a daemon thread under one budget. A timed-out worker is abandoned; it only
    reads, so it cannot change the store."""
    results: list[PreregResult] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            results.append(work())
        except BaseException as exc:  # recorded as a status; the run goes on
            errors.append(exc)

    worker = threading.Thread(target=target, name="bth-prereg-status", daemon=True)
    worker.start()
    worker.join(budget_s)
    if worker.is_alive():
        return PreregResult(PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT, sidecar_sha256)
    if errors:
        logger.warning("prereg status evaluation failed: %s", errors[0])
        return PreregResult(PREREG_UNCOMMITTED, REASON_ANCHOR_FAILED, sidecar_sha256)
    return results[0]


def evaluate_prereg(
    *,
    no_sidecar: bool,
    sidecar_path: Path | None,
    sidecar_sha256: str | None,
    parity_record: str = "",
    parity_declaration: str = "",
    budget_s: float = DEFAULT_ANCHOR_TIMEOUT_S,
    parity_store: str | Path | None = None,
) -> PreregResult:
    """The prereg status of one run. Never raises."""
    if no_sidecar:
        return PreregResult(PREREG_BYPASSED, REASON_NO_SIDECAR_FLAG)
    if sidecar_path is None or not sidecar_sha256:
        return PreregResult(PREREG_UNCOMMITTED, REASON_NO_SIDECAR_FILE)

    def work() -> PreregResult:
        if parity_record:
            return _parity_branch(
                sidecar_path,
                sidecar_sha256,
                parity_record,
                parity_declaration,
                budget_s=budget_s,
                parity_store=parity_store,
            )
        status, reason = sidecar_commit_state(sidecar_path, sidecar_sha256, timeout_s=budget_s)
        return PreregResult(status, reason, sidecar_sha256)

    return _bounded(budget_s, work, sidecar_sha256)
