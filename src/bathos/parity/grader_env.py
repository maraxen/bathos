"""G06 (our code key) and G07 (environment, runtime, git state) for one cell (WP05a part B).

Both checks read only what a run recorded; nothing is resolved or fetched at grade time. The grader
turns the findings into cell flags. Only a ``pass`` cell becomes ``inconclusive`` (reason
``revision_mismatch`` for G06, ``env_partial`` for G07); a ``not_run`` or ``fail`` cell keeps its verdict
and gains the flags. The facts that decided (code keys, loaded-record and pin-copy digests) are recorded in
the cell's ``env_evidence``, and ``grade --verify`` re-reads and compares them.

G06, implemented
- every evidence run carries our code key: the WP56 file-hash key row, found through the deferred pointer
  in the run's ``ours`` compared-call records (``exit_shim.code_key_for``). No pointer, no stored row, a
  ``failed:*`` row, a row with a missing or non-64-hex ``code_digest`` (or ``key`` in ``/3`` records), or a ``coverage`` other than
  ``exit_hook_only`` (the only value WP56 writes): ``code_key_absent``.
- a row with ``scope: main_script_only`` (or the package ``__main__``) does NOT satisfy G06 on its own
  (``code_key_script_scope``). It counts only beside a valid package-scope row of the same run, and then its
  (package, key) pair joins the run's pooled key set (owner ruling D-S). A run with both rows pooled with a run
  that has only the package row gives ``code_key_mismatch``. With no valid package row beside it,
  it is flagged as before.
- pooled runs share one key (``code_key_mismatch``). Our git revision is never compared with a declared commit.
- The key's package is NOT tied to the declaration. The declaration names the implementation
  (``implementation.name``, schema.py:730) but no Python package or entry callable, and none is invented here.
  The package comes from the ``ours`` records' pointers; each must be keyed and pooled runs must agree.

G06, pending (no input is recorded by a run today)
- reference revisions equal the declared ones (commit form and release form); ``chained_record`` sub-rules.

G07, implemented
- ``env_completeness == complete`` on the run row (``env_capture.pool_complete``), for our side;
- for a cell whose pairing is ``live`` (the reference ran in the evidence run; spec §3.3, §6.4 "per side"),
  the manifest's ``ref_env_blob_sha256`` blob must exist and read ``env_completeness == complete``. If every
  reference-side compared-call ``pid`` also appears among the ours-side pids (one process), it may equal our
  own blob; otherwise (or with a missing pid) it must differ from it (``reference_env_is_ours``). A fixture-paired cell has no reference side here (the producer key covers it,
  §3.15.3). A cell with no pairing falls back to the reference kind (the kinds that can be live);
- runtime fields come only from compared-call records, and the frameworks that must be loaded come from the
  DECLARATION (``[environment].frameworks.<side>``, schema.py:1153-1160), not from what the script passed to
  ``compared_call``. A declared framework that the side's process never loaded (``absent``, or not declared by
  the script, so ``not_applicable``) is partial. A script list that disagrees with the declaration is also
  flagged ``framework_declaration_mismatch`` (no extra verdict change);
- a record on a side that runs code with no ``runtime`` block, an empty one, or a ``runtime_complete`` that is
  not true (or that recomputation from the block contradicts) is partial: a missing block is never trusted;
- pooled runs agree on the runtime block, per side;
- a usable git state (a 40-hex ``git_hash``, a provenance source other than ``none``);
- a dirty implementation tree needs a pin snapshot: the run's pin-record copy meets all eight conditions
  (spec §3.11.2). Its snapshot commit is named in the cell's evidence.

G07, pending (inputs not recorded)
- a clean reference checkout (nothing records the reference checkout's dirtiness);
- the stored-patch alternative to a pin snapshot (WP12b, not built);
- unanimity of the static environment fields and ``git_sha`` across pooled runs (only the runtime block is
  compared).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bathos.env_capture import pool_complete
from bathos.parity.compared_call import DECLARABLE_FRAMEWORKS, RUNTIME_FRAMEWORKS
from bathos.parity.exit_shim import ExitShimError, code_key_for
from bathos.parity.pin_copy import PinCopyError, load_pin_copy
from bathos.parity.schema import LIVE_PAIRING_ALLOWED_REFS
from bathos.parity.store import ParityStore
from bathos.schema import Run

REASON_REVISION_MISMATCH = "revision_mismatch"
REASON_ENV_PARTIAL = "env_partial"

FLAG_CODE_KEY_ABSENT = "code_key_absent"
FLAG_CODE_KEY_SCRIPT_SCOPE = "code_key_script_scope"
FLAG_CODE_KEY_MISMATCH = "code_key_mismatch"

FLAG_ENV_INCOMPLETE = "env_incomplete"
FLAG_REF_ENV_INCOMPLETE = "reference_env_incomplete"
FLAG_RUNTIME_PARTIAL = "runtime_partial"
FLAG_RUNTIME_NOT_UNANIMOUS = "runtime_not_unanimous"
FLAG_FRAMEWORK_MISMATCH = "framework_declaration_mismatch"
FLAG_UNKNOWN_FRAMEWORK = "unknown_declared_framework"
FLAG_REF_ENV_IS_OURS = "reference_env_is_ours"
FLAG_GIT_STATE_UNUSABLE = "git_state_unusable"
FLAG_DIRTY_NO_PIN_COPY = "dirty_no_pin_copy"
#: One flag per failing pin condition: ``pin_snapshot_<field>``.
PIN_FLAG_PREFIX = "pin_snapshot_"

#: Informational only: set no verdict by themselves.
INFORMATIONAL_FLAGS = frozenset({FLAG_FRAMEWORK_MISMATCH})

#: Reference kinds that run code in the evidence run: the kinds for which ``pairing = live`` is valid
#: (schema.LIVE_PAIRING_ALLOWED_REFS, spec §3.3). Used only when a cell carries no pairing; see
#: :func:`check_cell`.
REFERENCE_KINDS_THAT_RUN = LIVE_PAIRING_ALLOWED_REFS
#: The only coverage WP56 writes for a code key row.
ACCEPTED_KEY_COVERAGE = "exit_hook_only"

#: Sub-rules of the still-pending codes that this grader applies (recorded in the grade inputs).
PARTIALLY_APPLIED: dict[str, list[str]] = {
    "G06": ["code_key"],
    "G07": [
        "declared_framework_loaded",
        "dirty_pin_snapshot",
        "env_complete",
        "git_state",
        "reference_env_complete",
        "runtime_unanimity",
    ],
}

G06_FLAGS = frozenset({FLAG_CODE_KEY_ABSENT, FLAG_CODE_KEY_SCRIPT_SCOPE, FLAG_CODE_KEY_MISMATCH})

_FULL_SHA = re.compile(r"[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass
class CellEnvFindings:
    """The G06 and G07 findings for one cell. ``flags`` is empty when both pass."""

    g06_flags: list[str] = field(default_factory=list)
    g07_flags: list[str] = field(default_factory=list)
    snapshot_commits: list[dict[str, str]] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)

    @property
    def reasons(self) -> list[str]:
        out: list[str] = []
        if self.g06_flags:
            out.append(REASON_REVISION_MISMATCH)
        if any(f not in INFORMATIONAL_FLAGS for f in self.g07_flags):
            out.append(REASON_ENV_PARTIAL)
        return out

    @property
    def flags(self) -> list[str]:
        out = [*self.reasons, *self.g06_flags, *self.g07_flags]
        return out


def declared_frameworks(declaration: Mapping[str, Any]) -> dict[str, list[str]]:
    """The frameworks the declaration names per side (``[environment].frameworks``), every name as written.

    A name outside ``compared_call.DECLARABLE_FRAMEWORKS`` is kept so :func:`_g07` can fail on it. This is a
    seam: tests that are not about G07 replace it (see ``tests/_parity_env_seed.py``).
    """
    env = declaration.get("environment")
    fws = env.get("frameworks") if isinstance(env, Mapping) else None
    out: dict[str, list[str]] = {"ours": [], "reference": []}
    if isinstance(fws, Mapping):
        for side in out:
            raw = fws.get(side)
            if isinstance(raw, list):
                out[side] = [str(f) for f in raw]
    return out


def reference_env_complete(
    manifest: Mapping[str, Any], store_root: Path | str, ours_env_sha: str | None = None
) -> list[str]:
    """The reference-env flags for one manifest; empty when the reference side's env is complete.

    ``ref_env_blob_sha256`` must name a stored blob that reads ``env_completeness == complete``
    (``reference_env_incomplete`` otherwise). *ours_env_sha* is our own blob digest when the reference ran in
    a separate process: then the reference blob must differ from it, and equal digests give
    ``reference_env_is_ours``. It is None for a same-process run (see :func:`_process_mode`), where one
    environment legitimately serves both sides and the digests may be equal. The env blob schema
    (``env_capture._build``) has no field naming the side, so the process decision comes from the compared-call
    pids, not from the blob.

    A seam, like :func:`declared_frameworks`. Never raises.
    """
    sha = manifest.get("ref_env_blob_sha256")
    if not isinstance(sha, str):
        return [FLAG_REF_ENV_INCOMPLETE]
    if ours_env_sha is not None and sha == ours_env_sha:
        return [FLAG_REF_ENV_INCOMPLETE, FLAG_REF_ENV_IS_OURS]
    try:
        blob = json.loads(ParityStore(store_root).get_bytes(sha).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return [FLAG_REF_ENV_INCOMPLETE]
    if isinstance(blob, Mapping) and pool_complete(blob.get("env_completeness")):
        return []
    return [FLAG_REF_ENV_INCOMPLETE]


def _process_mode(manifests: Sequence[Mapping[str, Any]]) -> str:
    """``same_process`` when every reference-side compared-call record's pid also appears among the run's
    ours-side pids; otherwise ``separate_process``. A missing or non-integer pid on either side, or no
    reference record at all, reads as a separate process (strict).
    """
    ours = _records(manifests, "ours")
    reference = _records(manifests, "reference")

    def _pid(rec: Mapping[str, Any]) -> int | None:
        pid = rec.get("pid")
        return pid if isinstance(pid, int) and not isinstance(pid, bool) else None

    ours_pids = {_pid(r) for r in ours}
    ref_pids = {_pid(r) for r in reference}
    if not reference or None in ours_pids or None in ref_pids:
        return "separate_process"
    return "same_process" if ref_pids <= ours_pids else "separate_process"


def _records(manifests: Iterable[Mapping[str, Any]], side: str) -> list[Mapping[str, Any]]:
    out: list[Mapping[str, Any]] = []
    for m in manifests:
        records = m.get("compared_calls")
        if isinstance(records, list):
            out.extend(r for r in records if isinstance(r, Mapping) and r.get("side") == side)
    return out


def _index_digest(store_root: Path | str, dirname: str, run_id: str, key: str, cache: dict[Any, Any]) -> str | None:
    """The digest an index file ``<store>/<dirname>/<run_id>.json`` names under *key*, or None."""
    ck = ("index", dirname, run_id)
    if ck not in cache:
        try:
            body = json.loads((Path(store_root) / dirname / f"{run_id}.json").read_text(encoding="utf-8"))
            cache[ck] = body if isinstance(body, Mapping) else {}
        except (OSError, ValueError):
            cache[ck] = {}
    value = cache[ck].get(key)
    return value if isinstance(value, str) else None


def our_code_keys(
    manifests: Sequence[Mapping[str, Any]],
    store_root: Path | str,
    run_id: str,
    cache: dict[Any, Any] | None = None,
) -> list[dict[str, Any]]:
    """The code key rows of one run's ``ours`` compared-call records, one per distinct entry package.

    A record whose pointer is not a deferred file-hash pointer, or whose stored row cannot be read,
    gives an ``absent`` row. Stored rows are read once per (run, package) per *cache*. Never raises for a
    missing or malformed record; this is the seam tests replace (see ``tests/_parity_env_seed.py``).
    """
    cache = cache if cache is not None else {}
    rows: dict[str, dict[str, Any]] = {}
    absent = False
    for rec in _records(manifests, "ours"):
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
        ck = ("key", run_id, package)
        if ck not in cache:
            try:
                cache[ck] = code_key_for(store_root, run_id, package)
            except (ExitShimError, ValueError, OSError) as exc:
                cache[ck] = {"status": "absent", "reason": f"unreadable:{type(exc).__name__}"}
        rows[package] = cache[ck]
    out = [{"package": p, **row} for p, row in sorted(rows.items())]
    if absent or not out:
        out.append({"status": "absent", "reason": "no_code_key_pointer"})
    return out


def _row_code_digest(row: Mapping[str, Any]) -> Any:
    """Read ``code_digest`` (loaded_files/4) or legacy ``key`` (loaded_files/3)."""
    return row.get("code_digest") or row.get("key")


def _row_flag(row: Mapping[str, Any]) -> str | None:
    """The G06 flag a key row earns, or None when the row satisfies G06."""
    digest = _row_code_digest(row)
    if row.get("status") != "ok" or not (isinstance(digest, str) and _HEX64.fullmatch(digest)):
        return FLAG_CODE_KEY_ABSENT
    if row.get("coverage") != ACCEPTED_KEY_COVERAGE:
        return FLAG_CODE_KEY_ABSENT
    if row.get("scope") == "main_script_only" or row.get("package") == "__main__":
        return FLAG_CODE_KEY_SCRIPT_SCOPE
    if row.get("scope") != "package":
        return FLAG_CODE_KEY_ABSENT  # a missing or unknown scope cannot pass silently
    return None


def _g06(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    store_root: Path | str,
    cache: dict[Any, Any],
) -> tuple[list[str], dict[str, list[dict[str, Any]]]]:
    flags: list[str] = []
    signatures: set[tuple[tuple[str, str], ...]] = set()
    rows_by_run: dict[str, list[dict[str, Any]]] = {}
    for run_id, manifests in runs:
        rows = our_code_keys(manifests, store_root, run_id, cache=cache)
        rows_by_run[run_id] = rows
        judged = [(row, _row_flag(row)) for row in rows]
        # D-S: a script-scope row counts only beside a valid package-scope row of the same run.
        has_package_row = any(flag is None for _row, flag in judged)
        pairs: list[tuple[str, str]] = []
        for row, flag in judged:
            if flag is None or (flag == FLAG_CODE_KEY_SCRIPT_SCOPE and has_package_row):
                pairs.append((str(row.get("package", "")), str(_row_code_digest(row))))
            else:
                flags.append(flag)  # absent and invalid rows, or a script row with no package row beside it
        if pairs:
            signatures.add(tuple(sorted(pairs)))
    if len(signatures) > 1:
        flags.append(FLAG_CODE_KEY_MISMATCH)
    return sorted(set(flags)), rows_by_run


def _runtime_signature(records: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(
        json.dumps(r["runtime"], sort_keys=True, separators=(",", ":"), default=str)
        for r in records
        if isinstance(r.get("runtime"), Mapping)
    )


def _runtime_block_complete(runtime: Mapping[str, Any]) -> bool:
    """Recompute completeness from the block, strictly: any malformed part reads as incomplete.

    Complete means every framework entry is a mapping, none is ``absent``, and every field is a mapping that
    is neither ``absent`` nor ``failed:*``. (``compared_call._runtime_complete`` assumes well-formed input
    and raises on a malformed one; a grade must not abort on a record.)
    """
    for block in runtime.values():
        if not isinstance(block, Mapping) or block.get("status") == "absent":
            return False
        fields = block.get("fields")
        if fields is None:
            continue
        if not isinstance(fields, Mapping):
            return False
        for fld in fields.values():
            if not isinstance(fld, Mapping):
                return False
            status = fld.get("status")
            if status == "absent" or (isinstance(status, str) and status.startswith("failed:")):
                return False
    return True


def _side_runtime_flags(records: Sequence[Mapping[str, Any]], declared: Sequence[str]) -> set[str]:
    """Runtime findings for one side of one run, against the frameworks the DECLARATION names.

    A framework the declaration names must read ``status == "captured"`` in the record's runtime block
    (``compared_call.runtime_snapshot``); anything else is partial: missing, ``absent``, ``not_applicable``,
    an unknown status, or a non-mapping entry.
    """
    flags: set[str] = set()
    # A side with no record at all is not judged here: ``side_not_invoked`` (evidence.compared_call_findings)
    # already makes that cell inconclusive.
    for rec in records:
        runtime = rec.get("runtime")
        if not isinstance(runtime, Mapping) or not runtime:
            flags.add(FLAG_RUNTIME_PARTIAL)
            continue
        if rec.get("runtime_complete") is not True or not _runtime_block_complete(runtime):
            flags.add(FLAG_RUNTIME_PARTIAL)
        for fw in RUNTIME_FRAMEWORKS:
            block = runtime.get(fw)
            status = block.get("status") if isinstance(block, Mapping) else None
            if fw in declared:
                if status != "captured":
                    flags.add(FLAG_RUNTIME_PARTIAL)
                    if status in (None, "not_applicable"):
                        # The declaration names it, the script did not declare it.
                        flags.add(FLAG_FRAMEWORK_MISMATCH)
            elif status not in (None, "not_applicable"):
                flags.add(FLAG_FRAMEWORK_MISMATCH)
    return flags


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


def _pin_copy(store_root: Path | str, run_id: str, cache: dict[Any, Any]) -> dict[str, Any] | None:
    """The run's pin copy, read once per run per *cache*; None when there is none."""
    ck = ("pin", run_id)
    if ck not in cache:
        try:
            cache[ck] = load_pin_copy(store_root, run_id)
        except (PinCopyError, ValueError, OSError):
            cache[ck] = None
    return cache[ck]


def _g07(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    declared: Mapping[str, Sequence[str]],
    reference_runs_code: bool,
    cache: dict[Any, Any],
) -> tuple[list[str], list[dict[str, str]]]:
    flags: set[str] = set()
    snapshots: list[dict[str, str]] = []
    sides = ("ours", "reference") if reference_runs_code else ("ours",)
    for names in declared.values():
        if any(name not in DECLARABLE_FRAMEWORKS for name in names):
            flags.update({FLAG_UNKNOWN_FRAMEWORK, FLAG_RUNTIME_PARTIAL})
    runtime_by_side: dict[str, set[frozenset[str]]] = {side: set() for side in sides}
    for run_id, manifests in runs:
        run = runs_by_id.get(run_id)
        if run is None:
            flags.add(FLAG_ENV_INCOMPLETE)
            continue
        # getattr: a test double or an older row may lack a field; a missing field reads as not recorded.
        if not pool_complete(getattr(run, "env_completeness", None)):
            flags.add(FLAG_ENV_INCOMPLETE)
        if reference_runs_code:
            own = None if _process_mode(manifests) == "same_process" else getattr(run, "env_blob_sha256", None)
            for m in manifests:
                flags.update(reference_env_complete(m, store_root, own))
        for side in sides:
            records = _records(manifests, side)
            flags.update(_side_runtime_flags(records, declared.get(side, ())))
            runtime_by_side[side].add(_runtime_signature(records))
        raw_hash = getattr(run, "git_hash", None)
        git_hash = raw_hash if isinstance(raw_hash, str) else ""
        if not _FULL_SHA.fullmatch(git_hash) or getattr(run, "git_provenance_source", None) == "none":
            flags.add(FLAG_GIT_STATE_UNUSABLE)
        if getattr(run, "git_dirty", False):
            copy = _pin_copy(store_root, run_id, cache)
            if copy is None:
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


def _evidence(
    runs: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    rows_by_run: Mapping[str, Sequence[Mapping[str, Any]]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    cache: dict[Any, Any],
    reference_runs_code: bool = False,
) -> list[dict[str, Any]]:
    """What decided, per pooled run: the code key rows, the loaded-record digest, the pin-copy digest and,
    where the reference side is checked, the reference env blob digests the run's manifests name."""
    out: list[dict[str, Any]] = []
    for run_id, manifests in runs:
        keys = [
            {
                "package": row.get("package"),
                "status": row.get("status"),
                "code_digest": _row_code_digest(row),
                "scope": row.get("scope"),
                "coverage": row.get("coverage"),
            }
            for row in rows_by_run.get(run_id, ())
        ]
        entry: dict[str, Any] = {
            "run_id": run_id,
            "code_keys": keys,
            "loaded_record_sha256": _index_digest(store_root, "loaded", run_id, "record_sha256", cache),
        }
        run = runs_by_id.get(run_id)
        if getattr(run, "git_dirty", False):
            entry["pin_copy_sha256"] = _index_digest(store_root, "pins", run_id, "pin_sha256", cache)
            pin = _pin_copy(store_root, run_id, cache)
            entry["pin_copy"] = dict(pin) if pin is not None else None  # a copy: the cache is shared
        if reference_runs_code:
            entry["ref_env_blob_sha256"] = sorted(
                {str(m.get("ref_env_blob_sha256")) for m in manifests}
            )
            entry["reference_env"] = _process_mode(manifests)
        out.append(entry)
    return out


def check_cell(
    *,
    usable_manifests: Sequence[Mapping[str, Any]],
    runs_by_id: Mapping[str, Run],
    store_root: Path | str,
    declaration: Mapping[str, Any] | None = None,
    ref_kind: str = "",
    pairing: str | None = None,
    cache: dict[Any, Any] | None = None,
) -> CellEnvFindings:
    """G06 and G07 over the runs that survived G03/G05 and G04 for this cell (dropped runs are not pooled).

    The reference side is checked when the cell's pairing is ``live`` (the reference ran in the evidence
    run); a fixture-paired cell has no reference side here, its producer key covers it (spec §3.15.3). A
    cell that carries no pairing falls back to the reference kind: the kinds that can be live.

    *cache* holds the stored reads for one grade (code key rows, pin copies, index digests), so a run that
    feeds many cells is read once.
    """
    cache = cache if cache is not None else {}
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for m in usable_manifests:
        by_run.setdefault(str(m["run_id"]), []).append(m)
    runs = sorted(by_run.items())
    findings = CellEnvFindings()
    if not runs:
        return findings
    reference_runs_code = pairing == "live" if pairing else ref_kind in REFERENCE_KINDS_THAT_RUN
    findings.g06_flags, rows_by_run = _g06(runs, store_root, cache)
    findings.g07_flags, findings.snapshot_commits = _g07(
        runs,
        runs_by_id,
        store_root,
        declared_frameworks(declaration or {}),
        reference_runs_code,
        cache,
    )
    findings.evidence = _evidence(runs, rows_by_run, runs_by_id, store_root, cache, reference_runs_code)
    return findings
