"""Per-run prereg status, recorded for every `bth run` (spec 261123 §7.3, WP19).

Statuses: ``committed`` (the sidecar matches HEAD, and for a parity-bound run the declaration
version is in the ledger), ``uncommitted`` (modified, untracked, not ledgered, outside the
repository, or the check timed out), ``bypassed`` (``--no-sidecar``), ``unverifiable`` (no git
repository, or git unavailable).

Every reason is a short code, kept in the run's metadata and event, never in a new column.

Contract:

- Light: stdlib only. Ordinary runs import only this module. A parity-bound run lazily imports
  ``bathos.parity.anchoring`` for the ledger lookup.
- Read only. Never writes the parity store, the ledger, or the sidecar.
- Bounded, for real. One deadline (``[provenance] anchor_timeout_s``, default 10 s) covers every
  git child and every ledger read of one evaluation. A git child runs in its own process group and
  is killed at the deadline; the ledger lookup checks the deadline before each entry read. On
  expiry the caller returns ``uncommitted`` / ``anchor_timeout`` and cancels the worker, which then
  stops at its next check and returns nothing the run uses.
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
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

#: Default total budget for run-start anchoring (git plus store), `[provenance] anchor_timeout_s`.
DEFAULT_ANCHOR_TIMEOUT_S: float = 10.0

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
#: The declaration path, after symlinks and `..`, leaves the repository (or the sidecar's directory
#: when there is no repository). Nothing is read from it.
REASON_DECLARATION_OUTSIDE_REPO = "declaration_outside_repo"
#: Parse-time binding errors (sidecar.parity_binding_error), reported at launch.
REASON_RECORD_INVALID = "record_invalid"
REASON_DECLARATION_ABSOLUTE = "declaration_absolute"


class AnchorDeadlineExceeded(TimeoutError):
    """The evaluation's budget ran out, or the caller cancelled it."""


class _Deadline:
    """One monotonic budget for one evaluation, plus a cancel flag the caller sets on timeout."""

    def __init__(self, budget_s: float) -> None:
        self._at = time.monotonic() + budget_s
        self.cancelled = threading.Event()

    def remaining(self) -> float:
        return self._at - time.monotonic()

    def check(self) -> None:
        if self.cancelled.is_set() or self.remaining() <= 0:
            raise AnchorDeadlineExceeded("anchoring budget exhausted")


@dataclass(frozen=True)
class PreregResult:
    """What the run row and its metadata record. The sha fields are None when unknown."""

    status: str
    reason: str
    sidecar_sha256: str | None = None
    declaration_blob_sha256: str | None = None
    ledger_entry_id: str | None = None
    high_water_mark: str | None = None
    store_mismatch: bool = False
    #: debt 4439 (see bathos.parity.run_order). Not part of the anchor metadata.
    ledger_entry_hash: str | None = None
    mark_hash: str | None = None
    store: str | None = None

    def order_witness(self) -> dict[str, object] | None:
        """The ledger position read at launch, or None when no ledger was read."""
        if self.store is None:
            return None
        return {
            "entry_id": self.ledger_entry_id,
            "entry_hash": self.ledger_entry_hash,
            "mark": self.high_water_mark,
            "mark_hash": self.mark_hash,
            "store": self.store,
        }

    def as_metadata(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason": self.reason,
            "sidecar_sha256": self.sidecar_sha256,
            "declaration_blob_sha256": self.declaration_blob_sha256,
            "ledger_entry_id": self.ledger_entry_id,
            "high_water_mark": self.high_water_mark,
            "store_mismatch": self.store_mismatch,
        }


def scrubbed_git_env() -> dict[str, str]:
    """The process environment without any GIT_* variable."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Kill the child and everything in its process group (it was started in a new session)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _run_git(args: list[str], cwd: Path, deadline: _Deadline) -> subprocess.CompletedProcess[bytes]:
    """Run git under the evaluation's deadline. On expiry the child's group is killed and reaped.

    Raises OSError when git cannot start, and AnchorDeadlineExceeded when the budget ends first.
    """
    deadline.check()
    proc = subprocess.Popen(
        ["git", "-c", "core.useReplaceRefs=false", *args],
        cwd=str(cwd),
        env=scrubbed_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=max(deadline.remaining(), 0.001))
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.communicate()  # reap, and drain the pipes
        raise AnchorDeadlineExceeded("git exceeded the anchoring budget") from None
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _has_git_ancestor(directory: Path) -> bool:
    """A filesystem check, no subprocess: is there a .git (directory or file) at or above?"""
    return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))


def _repo_root(directory: Path, deadline: _Deadline) -> Path | None:
    """The repository top-level above ``directory``, or None when there is none (no git call)."""
    if not _has_git_ancestor(directory):
        return None
    try:
        top = _run_git(["rev-parse", "--show-toplevel"], directory, deadline)
    except OSError:
        return None  # git cannot start: the caller falls back to the sidecar's directory
    if top.returncode != 0:
        return None
    return Path(top.stdout.decode("utf-8").strip())


def sidecar_commit_state(
    sidecar_path: Path, sidecar_sha256: str, *, deadline: _Deadline
) -> tuple[str, str]:
    """(status, reason) for the sidecar against HEAD.

    ``sidecar_sha256`` is the sha of the bytes the sidecar was parsed from (sidecar.source_sha256).
    The file is not read again here, so a sidecar edited during the run cannot pass as the one that
    was launched. Git is consulted only when a .git exists above the sidecar; otherwise the run is
    unverifiable.
    """
    directory = sidecar_path.parent
    if not _has_git_ancestor(directory):
        return PREREG_UNVERIFIABLE, REASON_NO_REPO
    try:
        head = _run_git(["cat-file", "blob", f"HEAD:./{sidecar_path.name}"], directory, deadline)
        if head.returncode == 0:
            if hashlib.sha256(head.stdout).hexdigest() == sidecar_sha256:
                return PREREG_COMMITTED, REASON_SIDECAR_MATCHES_HEAD
            return PREREG_UNCOMMITTED, REASON_SIDECAR_MODIFIED
        inside = _run_git(["rev-parse", "--is-inside-work-tree"], directory, deadline)
    except AnchorDeadlineExceeded:
        return PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT
    except OSError:
        return PREREG_UNVERIFIABLE, REASON_GIT_UNAVAILABLE
    if inside.returncode != 0:
        return PREREG_UNVERIFIABLE, REASON_NO_REPO
    return PREREG_UNCOMMITTED, REASON_SIDECAR_UNTRACKED


def _leaves(root: Path, declaration: str, sidecar_dir: Path) -> bool:
    """True when the declaration, after `..` and symlinks, lies outside ``root``.

    Compares real paths on both sides, so a symlink inside the repository that points outside is
    refused, and a `..` that stays inside is allowed.
    """
    real_decl = os.path.realpath(sidecar_dir / declaration)
    real_root = os.path.realpath(root)
    return not (real_decl == real_root or real_decl.startswith(real_root + os.sep))


def _parity_branch(
    sidecar_path: Path,
    sidecar_sha256: str,
    record_id: str,
    declaration: str,
    *,
    deadline: _Deadline,
    parity_store: str | Path | None,
) -> PreregResult:
    # Lazy: only a parity-bound run loads the store and ledger code.
    from bathos.parity.anchoring import anchor_declaration

    sidecar_dir = sidecar_path.parent
    root = _repo_root(sidecar_dir, deadline) or sidecar_dir
    if _leaves(root, declaration, sidecar_dir):
        return PreregResult(PREREG_UNCOMMITTED, REASON_DECLARATION_OUTSIDE_REPO, sidecar_sha256)
    lookup = anchor_declaration(
        record_id,
        sidecar_dir / declaration,
        parity_store=parity_store,
        sidecar_dir=sidecar_dir,
        check=deadline.check,
    )
    if lookup.entry is None:
        return PreregResult(
            PREREG_UNCOMMITTED,
            lookup.reason,
            sidecar_sha256,
            lookup.sha,
            None,
            lookup.mark,
            lookup.store_mismatch,
            mark_hash=lookup.mark_hash,
            store=lookup.store,
        )
    status, reason = sidecar_commit_state(sidecar_path, sidecar_sha256, deadline=deadline)
    return PreregResult(
        status,
        reason,
        sidecar_sha256,
        lookup.sha,
        lookup.entry.entry_id,
        lookup.mark,
        lookup.store_mismatch,
        ledger_entry_hash=lookup.entry.entry_hash,
        mark_hash=lookup.mark_hash,
        store=lookup.store,
    )


def _bounded(
    budget_s: float,
    work: Callable[[_Deadline], PreregResult],
    sidecar_sha256: str | None,
) -> PreregResult:
    """Run ``work`` in a daemon thread under one deadline. On expiry the caller cancels it and
    returns at once; the worker's result is discarded, so it cannot reach the run row."""
    deadline = _Deadline(budget_s)
    results: list[PreregResult] = []
    errors: list[BaseException] = []

    def target() -> None:
        try:
            results.append(work(deadline))
        except BaseException as exc:  # recorded as a status; the run goes on
            errors.append(exc)

    worker = threading.Thread(target=target, name="bth-prereg-status", daemon=True)
    worker.start()
    worker.join(budget_s)
    if worker.is_alive():
        deadline.cancelled.set()
        return PreregResult(PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT, sidecar_sha256)
    if errors:
        if isinstance(errors[0], AnchorDeadlineExceeded):
            return PreregResult(PREREG_UNCOMMITTED, REASON_ANCHOR_TIMEOUT, sidecar_sha256)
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
    parity_binding_error: str = "",
    budget_s: float = DEFAULT_ANCHOR_TIMEOUT_S,
    parity_store: str | Path | None = None,
) -> PreregResult:
    """The prereg status of one run. Never raises.

    ``sidecar_sha256`` must be the sha of the bytes the sidecar was parsed from
    (``Sidecar.source_sha256``). A ``parity_binding_error`` from the read-back parse makes the run
    ``uncommitted`` with that reason, without any store or git work.
    """
    if no_sidecar:
        return PreregResult(PREREG_BYPASSED, REASON_NO_SIDECAR_FLAG)
    if sidecar_path is None or not sidecar_sha256:
        return PreregResult(PREREG_UNCOMMITTED, REASON_NO_SIDECAR_FILE)
    if parity_binding_error:
        return PreregResult(PREREG_UNCOMMITTED, parity_binding_error, sidecar_sha256)

    def work(deadline: _Deadline) -> PreregResult:
        if parity_record:
            return _parity_branch(
                sidecar_path,
                sidecar_sha256,
                parity_record,
                parity_declaration,
                deadline=deadline,
                parity_store=parity_store,
            )
        status, reason = sidecar_commit_state(sidecar_path, sidecar_sha256, deadline=deadline)
        return PreregResult(status, reason, sidecar_sha256)

    return _bounded(budget_s, work, sidecar_sha256)
