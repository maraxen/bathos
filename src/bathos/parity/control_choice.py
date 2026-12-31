"""Which stored negative control counts for one declaration of a record.

The versions of a record share one folder of controls, and its active copy is the control that was
recorded last, for whichever version. So the control of an amendment would hide a bad one of the
declaration before it, and the other way round.

The rule, for each named control of a use: of the controls of this declaration, the one whose run
started last counts; the order of recording is not stored. Without one, the newest of the
declarations before it counts. A control whose run is lost cannot be placed. It counts, and so the
use has no control that holds, when it was recorded last, or when this declaration has no other
and a later declaration's was recorded last. The control recorded last also counts when its run
cannot be ordered against a declaration (the clock was set in between): the grade then holds the
result and names it, which it could not do for a control that was passed over. The grade also holds
the result when the control recorded last is one of this declaration and only the time stamps say
that another started after it: the clocks of two machines can differ.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.ledger import KIND_DECLARATION, ParityLedgerEntry, readable_entries
from bathos.parity.run_order import (
    AFTER,
    BEFORE,
    UNKNOWN,
    run_order,
    run_vs_entry,
    share_boot_clock,
)
from bathos.parity.store import validate_safe_store_segment
from bathos.schema import Run

_EARLIER, _OWN, _LATER = -1, 0, 1
LoadRuns = Callable[[Sequence[str]], Mapping[str, Run]]
#: ``(file stem, run chosen, other run, why nothing orders the two)``.
OnUnknown = Callable[[str, str, str, str], None]


def control_stem(use_id: str, nc_id: str | None = None) -> str:
    """The file stem of one control's active copy."""
    return use_id.replace("/", "_") + (f"__{nc_id.replace('/', '_')}" if nc_id else "")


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


def stored_controls(store_root: Path, record_id: str) -> dict[str, tuple[str, list[str]]]:
    """``{file stem: (run of the active copy, every run with a stored copy)}`` of a record."""
    folder = store_root / "negative_controls" / validate_safe_store_segment(record_id, "record_id")
    active: dict[str, str] = {}
    held: dict[str, list[str]] = {}
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        run_id = control_run_id(path)
        if run_id and path.name.endswith(f".{run_id}.json"):
            held.setdefault(path.name.removesuffix(f".{run_id}.json"), []).append(run_id)
        elif run_id:
            active[path.stem] = run_id
    return {s: (rid, list(dict.fromkeys([rid, *held.get(s, ())]))) for s, rid in active.items()}


def controls_instead_of_active(
    store_root: Path,
    record_id: str,
    decl_sha: str,
    load_runs: LoadRuns,
    *,
    among: Mapping[str, Iterable[str]] | None = None,
    active_counts: bool = False,
    on_unknown: OnUnknown | None = None,
) -> dict[str, str]:
    """``{file stem of an active control: the run whose control counts instead}``.

    ``""`` when only a later declaration has a control: a grade then still uses the active one. A
    control belongs to the declaration its run names, or else to the last one that was declared
    before the run started. What cannot be placed so counts for *decl_sha*.

    *among* gives the run ids that a result lists per use. Then the answer has every control, and
    is chosen from those runs only: what the result was graded with, whatever came later.
    *active_counts* is for a bundle that does not say which controls count (0.24.1rc3 and before).
    *on_unknown* is told of the run chosen and another of this declaration when nothing orders the
    two but timestamps that a clock step made uncertain, or that contradict the order of recording.
    """
    ledger = {e.entry_id: e for e in readable_entries(store_root)}
    declared = sorted(
        (e for e in ledger.values() if e.record_id == record_id and e.kind == KIND_DECLARATION),
        key=lambda e: e.entry_id,
    )
    position = {str(e.declaration_sha256).lower(): i for i, e in enumerate(declared)}
    decl_sha = decl_sha.lower()
    if active_counts and among is None and (decl_sha not in position or len(position) < 2):
        return {}
    position.setdefault(decl_sha, len(declared))

    def place(run: Run) -> int:
        owner = str(run.declaration_blob_sha256 or "").lower()
        if owner not in position:
            owner = _declared_before(run, declared, ledger, store_root)
        if owner not in position or owner == decl_sha:
            return _OWN
        return _LATER if position[owner] > position[decl_sha] else _EARLIER

    def newest(runs: Sequence[Run], stem: str = "", active: str = "") -> str:
        chosen = max(runs, key=functools.cmp_to_key(_by_start))
        for other in runs:
            if on_unknown is None or other is chosen:
                continue
            order, why = run_order(other, chosen)
            if order == BEFORE:  # three runs can go round in a circle: two clocks order them
                why = "the boot clock and the time stamps of the runs do not agree"
            elif order == AFTER and other.id == active and not share_boot_clock(other, chosen):
                why = (
                    f"{other.id} was recorded last but is stamped earlier, and they share no boot "
                    "clock (another machine, a restart or an older bathos)"
                )
            if why:
                on_unknown(stem, chosen.id, other.id, why)
        return chosen.id

    def unordered(run: Run) -> bool:
        # A run that names a later declaration came after it, whatever the clock says. One that
        # names an earlier one may still have run after this one was declared.
        owner = str(run.declaration_blob_sha256 or "").lower()
        if position.get(owner, -1) > position[decl_sha]:
            return False
        return any(
            run_vs_entry(run, entry, ledger, store_root).value == UNKNOWN for entry in declared
        )

    def counts(stem: str, active: str, ids: Sequence[str], runs: Mapping[str, Run]) -> str:
        last = place(runs[active]) if active in runs else None
        if active in ids and (last is None or (active_counts and last == _OWN)):
            return active
        if active in ids and active in runs and unordered(runs[active]):
            return active
        placed: dict[int, list[Run]] = {}
        for run_id in ids:
            if run_id in runs:
                placed.setdefault(place(runs[run_id]), []).append(runs[run_id])
        lost = sorted(r for r in ids if r not in runs)
        if _OWN in placed:
            return newest(placed[_OWN], stem, active)
        if active_counts and active in ids and last == _EARLIER:
            return active
        if lost and not active_counts and last != _EARLIER:
            return lost[-1]
        if _EARLIER in placed:
            return newest(placed[_EARLIER], stem)
        return newest(placed[_LATER], stem) if among is not None and _LATER in placed else ""

    out: dict[str, str] = {}
    listed = [(control_stem(use), {str(r) for r in ids}) for use, ids in (among or {}).items()]
    for stem, (active, held) in stored_controls(store_root, record_id).items():
        ids = held
        if among is not None:
            mine = [rids for use, rids in listed if stem == use or stem.startswith(f"{use}__")]
            ids = [r for r in held if any(r in rids for rids in mine)]
        if not ids or (among is None and ids == [active] and len(position) < 2):
            continue
        chosen = counts(stem, active, ids, load_runs(list(dict.fromkeys([active, *ids]))))
        if chosen if among is not None else chosen != active:
            out[stem] = chosen
    return out


def controls_statement(
    store_root: Path, record_id: str, instead: Mapping[str, str]
) -> dict[str, dict[str, Any]]:
    """What a bundle says about its controls: which one counts, and which it holds.

    The importer cannot work it out: the bundle's ledger ends at the grade, so a declaration made
    later is not in it, and a control of that declaration would look like one of this.
    """
    return {
        stem: {"counts": instead.get(stem, active), "holds": sorted(held)}
        for stem, (active, held) in stored_controls(store_root, record_id).items()
    }


def stated_controls(value: Any) -> dict[str, tuple[str, frozenset[str]]] | None:
    """A bundle's statement, read; ``None`` when it has none. ``ValueError`` when it is not one."""
    if value is None:
        return None
    if isinstance(value, Mapping) and all(
        isinstance(c, Mapping)
        and isinstance(c.get("counts"), str)
        and isinstance(c.get("holds"), list)
        and all(isinstance(r, str) for r in c["holds"])
        for c in value.values()
    ):
        return {str(s): (c["counts"], frozenset(c["holds"])) for s, c in value.items()}
    raise ValueError("negative_controls does not say which control counts and which it holds")


def controls_instead_of_active_in_import(
    store_root: Path, record_id: str, stated: Mapping[str, tuple[str, frozenset[str]]]
) -> dict[str, str]:
    """`controls_instead_of_active` as the exporter answered it.

    A control that the bundle did not hold was recorded in this store, and it counts.
    """
    out: dict[str, str] = {}
    for stem, (active, held) in stored_controls(store_root, record_id).items():
        chosen, holds = stated.get(stem, (active, frozenset[str]()))
        local = [r for r in held if r not in holds]
        chosen = (active if active in local else local[-1]) if local else chosen
        if chosen != active:
            out[stem] = chosen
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
