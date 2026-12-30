"""Which stored negative control counts for one declaration of a record.

The versions of a record share one folder of controls, and its active copy is the control that was
recorded last, for whichever version. So the control of an amendment would hide a bad one of the
declaration before it, and the other way round.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.ledger import KIND_DECLARATION, ParityLedgerEntry, readable_entries
from bathos.parity.run_order import AFTER, BEFORE, UNKNOWN, run_order, run_vs_entry
from bathos.parity.store import validate_safe_store_segment
from bathos.schema import Run

_EARLIER, _OWN, _LATER = -1, 0, 1


def control_run_id(path: Path) -> str:
    """The run that the stored control at *path* names; ``""`` when it cannot be read."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(obj, Mapping):
        return ""
    return str(obj.get("nc_run_id") or obj.get("run_id") or "").strip()


def _by_start(a: Run, b: Run) -> int:
    value, _why = run_order(a, b)
    if value == UNKNOWN:  # a guess, but the grade and its verify make the same one
        value = AFTER if b.timestamp > a.timestamp else BEFORE
    return -1 if value == AFTER else 1


def controls_instead_of_active(
    store_root: Path,
    record_id: str,
    decl_sha: str,
    load_runs: Callable[[Sequence[str]], Mapping[str, Run]],
) -> dict[str, str]:
    """``{file stem of an active control: the run whose control counts instead}``.

    Only for an active control that belongs to another declaration. Then the newest control of
    *decl_sha* counts, or without one the newest of the declarations before it; ``""`` when there
    is neither, and then a grade still uses the active one. A control belongs to the declaration
    its run names, or else to the last one that was declared before the run started. What cannot
    be placed counts for *decl_sha*.
    """
    folder = store_root / "negative_controls" / validate_safe_store_segment(record_id, "record_id")
    if not folder.is_dir():
        return {}
    ledger = {e.entry_id: e for e in readable_entries(store_root)}
    declared = sorted(
        (e for e in ledger.values() if e.record_id == record_id and e.kind == KIND_DECLARATION),
        key=lambda e: e.entry_id,
    )
    position = {str(e.declaration_sha256).lower(): i for i, e in enumerate(declared)}
    decl_sha = decl_sha.lower()
    if decl_sha not in position or len(position) < 2:
        return {}

    def place(run: Run | None) -> int:
        if run is None:
            return _OWN
        owner = str(run.declaration_blob_sha256 or "").lower()
        if owner not in position:
            owner = _declared_before(run, declared, ledger, store_root)
        if owner not in position or owner == decl_sha:
            return _OWN
        return _LATER if position[owner] > position[decl_sha] else _EARLIER

    snapshots: dict[str, dict[str, Path]] = {}
    active: dict[str, str] = {}
    for path in sorted(folder.glob("*.json")):
        run_id = control_run_id(path)
        if run_id and path.name.endswith(f".{run_id}.json"):
            snapshots.setdefault(path.name.removesuffix(f".{run_id}.json"), {})[run_id] = path
        elif run_id:
            active[path.stem] = run_id
    out: dict[str, str] = {}
    for stem, active_id in active.items():
        ids = [active_id, *(r for r in snapshots.get(stem, {}) if r != active_id)]
        runs = load_runs(ids)
        now = place(runs.get(active_id))
        if now == _OWN:
            continue
        held = [runs[r] for r in snapshots.get(stem, {}) if r in runs]
        pool = [r for r in held if place(r) == _OWN]
        if not pool and now == _EARLIER:
            continue
        pool = pool or [r for r in held if place(r) == _EARLIER]
        out[stem] = max(pool, key=functools.cmp_to_key(_by_start)).id if pool else ""
    return out


def _declared_before(
    run: Run,
    declared: Sequence[ParityLedgerEntry],
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path,
) -> str:
    """The declaration in force when *run* started; ``""`` when that cannot be told."""
    for entry in reversed(declared):
        order: Any = run_vs_entry(run, entry, ledger, store_root).value
        if order == AFTER:
            return str(entry.declaration_sha256).lower()
        if order == UNKNOWN:
            return ""
    return ""
