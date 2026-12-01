"""G06 (our code key) and G07 (environment, runtime, git state) for one cell (WP05a part B).

Both checks read only what a run recorded; nothing is resolved or fetched at grade time. The grader
turns the findings into cell flags. Only a ``pass`` cell becomes ``inconclusive`` (reason
``revision_mismatch`` for G06, ``env_partial`` for G07); a ``not_run`` or ``fail`` cell keeps its verdict
and gains the flags.

G06, implemented
- every evidence run carries our code key: the WP56 file-hash key row, found through the deferred pointer
  in the run's ``ours`` compared-call records (``exit_shim.code_key_for``). No pointer, no stored row, or a
  ``failed:*`` row: ``code_key_absent``.
- a row with ``scope: main_script_only`` does NOT satisfy G06 (``code_key_script_scope``). PROVISIONAL: the
  owner has not ruled on a key that covers only the run script. It fails closed until a ruling.
- pooled runs share one key (``code_key_mismatch``). Our git revision is never compared with a declared commit.

G06, pending (no input is recorded by a run today; see the report)
- reference revisions equal the declared ones: the commit form (checkout HEAD) and the release form (wheel
  sha256, installed name and version, wheel RECORD hash, executable sha256);
- ``chained_record`` sub-rules.

G07, implemented
- ``env_completeness == complete`` on the run row (``env_capture.pool_complete``);
- runtime fields come only from the compared-call records: a record whose ``runtime_complete`` is not
  true (a declared framework absent, a failed field, or a failed record) is partial; pooled runs agree on
  the runtime block, per side;
- a usable git state (a 40-hex ``git_hash``, a provenance source other than ``none``);
- a dirty implementation tree needs a pin snapshot: the run's pin-record copy meets all eight conditions
  (spec §3.11.2). Its snapshot commit is named in the cell's evidence.

G07, pending (inputs not recorded)
- a clean reference checkout (nothing records the reference checkout's dirtiness);
- the stored-patch alternative to a pin snapshot (WP12b, not built);
- unanimity of the static environment fields and ``git_sha`` across pooled runs (only the runtime block is
  compared here).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.env_capture import pool_complete
from bathos.parity.exit_shim import ExitShimError, code_key_for
from bathos.parity.pin_copy import PinCopyError, load_pin_copy
from bathos.schema import Run

REASON_REVISION_MISMATCH = "revision_mismatch"
REASON_ENV_PARTIAL = "env_partial"

FLAG_CODE_KEY_ABSENT = "code_key_absent"
FLAG_CODE_KEY_SCRIPT_SCOPE = "code_key_script_scope"
FLAG_CODE_KEY_MISMATCH = "code_key_mismatch"

FLAG_ENV_INCOMPLETE = "env_incomplete"
FLAG_RUNTIME_PARTIAL = "runtime_partial"
FLAG_RUNTIME_NOT_UNANIMOUS = "runtime_not_unanimous"
FLAG_GIT_STATE_UNUSABLE = "git_state_unusable"
FLAG_DIRTY_NO_PIN_COPY = "dirty_no_pin_copy"
#: One flag per failing pin condition: ``pin_snapshot_<field>``.
PIN_FLAG_PREFIX = "pin_snapshot_"

G06_FLAGS = frozenset({FLAG_CODE_KEY_ABSENT, FLAG_CODE_KEY_SCRIPT_SCOPE, FLAG_CODE_KEY_MISMATCH})

_FULL_SHA = re.compile(r"[0-9a-f]{40}\Z")


@dataclass
class CellEnvFindings:
    """The G06 and G07 findings for one cell. ``flags`` is empty when both pass."""

    g06_flags: list[str] = field(default_factory=list)
    g07_flags: list[str] = field(default_factory=list)
    snapshot_commits: list[dict[str, str]] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        if self.g06_flags:
            out.append(REASON_REVISION_MISMATCH)
        if self.g07_flags:
            out.append(REASON_ENV_PARTIAL)
        return out

    @property
    def flags(self) -> list[str]:
        return [*self.reasons, *self.g06_flags, *self.g07_flags]


def _our_records(manifests: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    out: list[Mapping[str, Any]] = []
    for m in manifests:
        records = m.get("compared_calls")
        if isinstance(records, list):
            out.extend(r for r in records if isinstance(r, Mapping) and r.get("side") == "ours")
    return out


def our_code_keys(
    manifests: Sequence[Mapping[str, Any]], store_root: Path | str, run_id: str
) -> list[dict[str, Any]]:
    """The code key rows of one run's ``ours`` compared-call records, one per distinct entry package.

    A record whose pointer is not a deferred file-hash pointer, or whose stored row cannot be read,
    gives an ``absent`` row. Never raises for a missing or malformed record; this is the seam tests
    replace (see ``tests/_parity_code_keys.py``).
    """
    rows: dict[str, dict[str, Any]] = {}
    absent = False
    for rec in _our_records(manifests):
        pointer = rec.get("code_key")
        if not (
            isinstance(pointer, Mapping)
            and pointer.get("status") == "deferred"
            and pointer.get("provider") == "file_hash"
            and isinstance(pointer.get("package"), str)
        ):
            absent = True
            continue
        package = str(pointer["package"])
        if package in rows:
            continue
        try:
            rows[package] = code_key_for(store_root, run_id, package)
        except (ExitShimError, ValueError, OSError) as exc:
            rows[package] = {"status": "absent", "reason": f"unreadable:{type(exc).__name__}"}
    out = [{"package": p, **row} for p, row in sorted(rows.items())]
    if absent or not out:
        out.append({"status": "absent", "reason": "no_code_key_pointer"})
    return out


def _g06(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]], store_root: Path | str
) -> list[str]:
    flags: list[str] = []
    signatures: set[tuple[tuple[str, str], ...]] = set()
    for run_id, manifests in runs:
        rows = our_code_keys(manifests, store_root, run_id)
        pairs: list[tuple[str, str]] = []
        for row in rows:
            if row.get("status") != "ok" or not isinstance(row.get("key"), str):
                flags.append(FLAG_CODE_KEY_ABSENT)
            elif row.get("scope") == "main_script_only":
                flags.append(FLAG_CODE_KEY_SCRIPT_SCOPE)
            else:
                pairs.append((str(row.get("package", "")), str(row["key"])))
        if pairs:
            signatures.add(tuple(sorted(pairs)))
    if len(signatures) > 1:
        flags.append(FLAG_CODE_KEY_MISMATCH)
    return sorted(set(flags))


def _runtime_signature(manifests: Sequence[Mapping[str, Any]], side: str) -> frozenset[str]:
    sigs: set[str] = set()
    for m in manifests:
        records = m.get("compared_calls")
        if not isinstance(records, list):
            continue
        for r in records:
            if isinstance(r, Mapping) and r.get("side") == side and "runtime" in r:
                sigs.add(json.dumps(r["runtime"], sort_keys=True, separators=(",", ":")))
    return frozenset(sigs)


def _pin_failures(copy: Mapping[str, Any]) -> list[str]:
    """The pin-snapshot conditions (spec §3.11.2) that the copy fails, by field name."""
    failed: list[str] = []
    if copy.get("dirty") is not True:
        failed.append("dirty")
    if copy.get("snapshot_mode") != "full":
        failed.append("snapshot_mode")
    if copy.get("wip_ref_ok") is not True:
        failed.append("wip_ref_ok")
    if copy.get("run_ref_ok") is not True:
        failed.append("run_ref_ok")
    wip = copy.get("wip_commit")
    if not (isinstance(wip, str) and wip.strip()):
        failed.append("wip_commit")
    for name in ("skipped_paths", "ignored_declared_paths"):
        if copy.get(name):
            failed.append(name)
    if copy.get("unpinned_reason"):
        failed.append("unpinned_reason")
    return failed


def _g07(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
) -> tuple[list[str], list[dict[str, str]]]:
    flags: set[str] = set()
    snapshots: list[dict[str, str]] = []
    runtime_by_side: dict[str, set[frozenset[str]]] = {"ours": set(), "reference": set()}
    for run_id, manifests in runs:
        run = runs_by_id.get(run_id)
        if run is None:
            flags.add(FLAG_ENV_INCOMPLETE)
            continue
        # getattr: a test double or an older row may lack a field; a missing field reads as not recorded.
        if not pool_complete(getattr(run, "env_completeness", None)):
            flags.add(FLAG_ENV_INCOMPLETE)
        for m in manifests:
            records = m.get("compared_calls")
            if not isinstance(records, list):
                flags.add(FLAG_RUNTIME_PARTIAL)
                continue
            for r in records:
                if isinstance(r, Mapping) and r.get("runtime_complete") is not True:
                    flags.add(FLAG_RUNTIME_PARTIAL)
        for side, seen in runtime_by_side.items():
            seen.add(_runtime_signature(manifests, side))
        raw_hash = getattr(run, "git_hash", None)
        git_hash = raw_hash if isinstance(raw_hash, str) else ""
        if not _FULL_SHA.fullmatch(git_hash) or getattr(run, "git_provenance_source", None) == "none":
            flags.add(FLAG_GIT_STATE_UNUSABLE)
        if getattr(run, "git_dirty", False):
            try:
                copy = load_pin_copy(store_root, run_id)
            except (PinCopyError, ValueError, OSError):
                flags.add(FLAG_DIRTY_NO_PIN_COPY)
                continue
            failed = _pin_failures(copy)
            if failed:
                flags.update(PIN_FLAG_PREFIX + name for name in failed)
            else:
                snapshots.append({"run_id": run_id, "wip_commit": str(copy["wip_commit"])})
    if any(len(seen) > 1 for seen in runtime_by_side.values()):
        flags.add(FLAG_RUNTIME_NOT_UNANIMOUS)
    return sorted(flags), sorted(snapshots, key=lambda s: s["run_id"])


def check_cell(
    *,
    usable_manifests: Sequence[Mapping[str, Any]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
) -> CellEnvFindings:
    """G06 and G07 over the runs that survived G03/G05 and G04 for this cell (dropped runs are not pooled)."""
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for m in usable_manifests:
        by_run.setdefault(str(m["run_id"]), []).append(m)
    runs = sorted(by_run.items())
    findings = CellEnvFindings()
    if not runs:
        return findings
    findings.g06_flags = _g06(runs, store_root)
    findings.g07_flags, findings.snapshot_commits = _g07(runs, runs_by_id, store_root)
    return findings
