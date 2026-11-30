"""Run-start declaration anchoring (WP19, spec 261123 §7.3 and §3.17).

When a sidecar names a parity record (`[parity] record`), the run records WHICH declaration
version was in force at launch (its ledger entry's `declaration_sha256`, the same content hash
`bth parity declare` wrote for the blob) and whether the sidecar was committed. A later declare
cannot change the recorded version, because the lookup is bounded by the ledger high-water mark
taken at launch.

Contract:

- Read only. Never writes the parity store or the ledger, and never takes the ledger lock, so a
  concurrent declare cannot stall a run.
- Never raises. Any failure becomes the recorded status `uncommitted`, and the run proceeds.
- Ordinary runs (no `[parity] record`) never call this module; their columns stay null.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

from bathos.parity.ledger import ParityLedgerEntry, high_water_mark, latest_per_record, read_entries
from bathos.parity.store import resolve_parity_store

logger = logging.getLogger(__name__)

#: The sidecar matches HEAD and the record has a ledger entry (§7.3). The only status that can
#: back a confirmatory cell.
PREREG_COMMITTED = "committed"
#: Sidecar modified, untracked or staged-but-unlike-HEAD, or no ledger entry for the record (§7.3).
PREREG_UNCOMMITTED = "uncommitted"
#: No git repository and no verified manifest (§7.3). The manifest half waits on WP12b.
PREREG_UNVERIFIABLE = "unverifiable"

_GIT_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class RunAnchor:
    """What the run row records at launch. ``declaration_blob_sha256`` is None when no version
    of the record was in force (no ledger entry, or no store)."""

    prereg_status: str
    declaration_blob_sha256: str | None
    reason: str


def _version_in_force(store_root: Path, record_id: str) -> ParityLedgerEntry | None:
    """The newest ledger entry for ``record_id`` at the high-water mark read now.

    Bounding the read by the mark taken here means a declare that lands afterwards is not
    visible to this run, which is the point of anchoring.
    """
    mark = high_water_mark(store_root)
    if mark is None:
        return None
    return latest_per_record(read_entries(store_root, up_to=mark)).get(record_id)


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _sidecar_git_state(sidecar_path: Path) -> str:
    """``no_repo``, ``untracked`` (no blob at HEAD), ``modified`` (differs from HEAD) or ``clean``."""
    path = sidecar_path.resolve()
    top = _git(["rev-parse", "--show-toplevel"], path.parent)
    if top is None or top.returncode != 0:
        return "no_repo"
    root = Path(top.stdout.decode("utf-8").strip())
    rel = path.relative_to(root).as_posix()
    head = _git(["show", f"HEAD:{rel}"], root)
    if head is None or head.returncode != 0:
        return "untracked"
    if head.stdout != path.read_bytes():
        return "modified"
    return "clean"


def anchor_run(
    record_id: str,
    sidecar_path: Path,
    *,
    parity_store: str | Path | None = None,
) -> RunAnchor:
    """Anchor one run of ``sidecar_path`` to the declaration version of ``record_id`` in force now."""
    try:
        return _anchor(record_id, sidecar_path, parity_store=parity_store)
    except Exception as exc:  # anchoring must never fail or hang the run; the failure is recorded
        logger.warning("parity anchoring failed for %s: %s", record_id, exc)
        return RunAnchor(PREREG_UNCOMMITTED, None, f"anchoring failed: {type(exc).__name__}")


def _anchor(
    record_id: str,
    sidecar_path: Path,
    *,
    parity_store: str | Path | None,
) -> RunAnchor:
    resolution = resolve_parity_store(explicit=parity_store, start_dir=sidecar_path.parent)
    if resolution.path is None:
        return RunAnchor(PREREG_UNCOMMITTED, None, f"no parity store ({resolution.source})")
    entry = _version_in_force(resolution.path, record_id)
    if entry is None:
        return RunAnchor(PREREG_UNCOMMITTED, None, "no ledger entry for this record")
    sha = entry.declaration_sha256
    state = _sidecar_git_state(sidecar_path)
    if state == "no_repo":
        return RunAnchor(PREREG_UNVERIFIABLE, sha, "no git repository and no verified manifest")
    if state == "clean":
        return RunAnchor(PREREG_COMMITTED, sha, "sidecar matches HEAD")
    return RunAnchor(PREREG_UNCOMMITTED, sha, f"sidecar is {state}")


#: The working declaration file hashes to the version in force (§7.3).
DRIFT_MATCHES = "matches"
#: The working declaration file differs from the blob the ledger holds for the version in force
#: (an edit after declare, before or after a run).
DRIFT_DRIFTED = "drifted"
DRIFT_NO_LEDGER_ENTRY = "no_ledger_entry"
DRIFT_NO_STORE = "no_store"
DRIFT_UNREADABLE = "unreadable"


def declaration_drift(
    record_id: str,
    declaration_path: Path,
    *,
    parity_store: str | Path | None = None,
) -> str:
    """Compare the working declaration with the ledgered version in force (§7.3: drift is compared
    against the committed blob). Read-only; never raises.

    The hash is the raw-bytes sha256 that ``declare`` stores, so an edit of any byte is drift.
    """
    try:
        resolution = resolve_parity_store(explicit=parity_store, start_dir=declaration_path.parent)
        if resolution.path is None:
            return DRIFT_NO_STORE
        entry = _version_in_force(resolution.path, record_id)
        if entry is None:
            return DRIFT_NO_LEDGER_ENTRY
        digest = hashlib.sha256(declaration_path.read_bytes()).hexdigest()
        return DRIFT_MATCHES if digest == entry.declaration_sha256 else DRIFT_DRIFTED
    except Exception as exc:
        logger.warning("declaration drift check failed for %s: %s", record_id, exc)
        return DRIFT_UNREADABLE
