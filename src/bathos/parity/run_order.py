"""Did a run start after a parity ledger entry was appended? (debt 4439)

Two sources, in this order:

1. The ledger position the run read at launch (``run_order`` metadata, written by ``bth run``
   itself). An entry at or below that position existed when the run started; one above it did not
   when the run read this store. The position counts only when the entry hash at it matches this
   ledger. A run that read something else (another copy, a removed ledger, a store since moved or
   a renamed host) cannot show that an entry was absent: if the timestamps say "after", the order
   is unknown.
2. The two timestamps. They are trusted unless the run or the entry saw its clock step, in which
   case the order is unknown.

A run or entry with neither (every record made before this) is compared by timestamps, as before.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import socket
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bathos.parity.ledger import (
    KIND_ATTRIBUTION,
    KIND_DECLARATION,
    KIND_DISCREPANCY,
    ParityLedgerEntry,
)
from bathos.run_clock import RUN_ORDER_KEY
from bathos.schema import Run

AFTER = "after"
BEFORE = "before"
UNKNOWN = "unknown"
FLAG_ORDER_UNKNOWN = "order_unknown"

#: With a seen step and only timestamps: two stamps further apart than the steps seen plus this
#: margin keep their order. A clock wrong by more than that is not protected against.
JUMP_MARGIN_S = 60.0

_ORDERED_KINDS = (KIND_DECLARATION, KIND_DISCREPANCY, KIND_ATTRIBUTION)


@dataclass(frozen=True)
class Order:
    """Where a run stands against an entry: ``after`` means the entry came first."""

    value: str
    by_ledger: bool = False
    reason: str = ""
    #: The part of *reason* that says why, without the next step.
    cause: str = ""


def store_key(store_root: Path | str) -> str:
    """Names one store directory on one host, for a run that found the ledger empty."""
    text = f"{socket.gethostname()}:{Path(store_root).resolve()}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _aware(value: datetime | str) -> datetime:
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _json_object(text: object) -> Mapping[str, Any]:
    try:
        parsed = json.loads(text) if isinstance(text, str) and text else {}
    except ValueError:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def run_facts(run: Run) -> Mapping[str, Any]:
    facts = _json_object(getattr(run, "metadata", None)).get(RUN_ORDER_KEY)
    return facts if isinstance(facts, Mapping) else {}


def _jump(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def timestamp_order(run: Run, entry: ParityLedgerEntry) -> str:
    """The comparison used before this module: a run at the entry's exact instant is after it."""
    return BEFORE if _aware(run.timestamp) < _aware(entry.appended_at) else AFTER


def _grading_key(store_root: Path | str) -> str:
    """The key of the store being graded; a replay uses the one its result recorded."""
    return _KEY.get() or store_key(store_root)


@contextlib.contextmanager
def recorded_store_key(key: object) -> Iterator[None]:
    """Order runs as the grade did that wrote *key* into its result (replay, audit of an import)."""
    token = _KEY.set(key if isinstance(key, str) and key else _KEY.get())
    try:
        yield
    finally:
        _KEY.reset(token)


def _supersede_command(run_id: str) -> str:
    return f'`bth supersede add run {run_id} run <new run id> "<reason>"`'


def _retire(run_id: str, again: str = "run it again") -> str:
    return (
        f"{again}, then retire run {run_id} with {_supersede_command(run_id)} "
        "(for a negative control, record the new run with `bth parity nc record`)"
    )


_FIX_CLOCK = "Run `bth doctor --clock`, fix the clock, then "


def _unknown(cause: str, next_step: str) -> Order:
    return Order(UNKNOWN, reason=f"{cause}. {next_step}", cause=cause)


def _ledger_order(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> Order | None:
    """What the run's recorded ledger position says, or None when the timestamps must answer."""
    facts = run_facts(run)
    # The declaration column is set only by the runner's parity branch, which also owns the facts.
    if not facts or not getattr(run, "declaration_blob_sha256", None) or "mark" not in facts:
        return None
    if facts.get("entry_id") == entry.entry_id and facts.get("entry_hash") == entry.entry_hash:
        return Order(AFTER, by_ledger=True)
    mark = facts.get("mark")
    same_store = store_root is not None and facts.get("store") == _grading_key(store_root)
    if mark:
        at_mark = ledger.get(str(mark))
        if at_mark is not None and at_mark.entry_hash == facts.get("mark_hash"):
            if entry.entry_id <= str(mark):
                return Order(AFTER, by_ledger=True)
            if same_store or not facts.get("store"):
                return Order(BEFORE, by_ledger=True)
    elif same_store:
        return Order(BEFORE, by_ledger=True)
    # What the run read is not this ledger as it stands. Its stamps may still say it came first,
    # which the rule below keeps; they may not turn an entry it did not see into one it did.
    if timestamp_order(run, entry) == AFTER:
        step = _retire(run.id)
        # A sync helps only when this ledger does not hold the run's position yet, and that
        # position is not before the entry.
        if mark and str(mark) not in ledger and entry.entry_id <= str(mark):
            step = (
                "Sync the store the run read (`bth parity sync`) and grade again, or " + step
            )
        else:
            step = step[0].upper() + step[1:]
        return _unknown(
            "the run read another copy or an earlier form of this parity ledger (a synced, "
            "moved or re-created store, or a renamed host) that does not show this entry",
            step,
        )
    return None


def _stamp_jump(facts: Mapping[str, Any]) -> float:
    """How far the run's start stamp was displaced. ``jump_s`` covers the whole run."""
    return _jump(facts.get("stamp_jump_s", facts.get("jump_s")))


def run_vs_entry(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry] | None = None,
    store_root: Path | str | None = None,
) -> Order:
    by_ledger = _ledger_order(run, entry, ledger or {}, store_root)
    if by_ledger is not None:
        return by_ledger
    run_jump = _stamp_jump(run_facts(run))
    entry_jump = _jump(_json_object(entry.payload).get("clock_jump_s"))
    gap = abs((_aware(run.timestamp) - _aware(entry.appended_at)).total_seconds())
    if (run_jump or entry_jump) and gap <= run_jump + entry_jump + JUMP_MARGIN_S:
        seen = f"the run saw a {run_jump} s step" if run_jump else ""
        if entry_jump:
            seen += (" and " if seen else "") + f"the entry's writer saw a {entry_jump} s step"
        wait = f"run it again more than {entry_jump + JUMP_MARGIN_S:.0f} s after that entry"
        return _unknown(
            f"only timestamps order them, and {seen} in the wall clock",
            _FIX_CLOCK + _retire(run.id, wait if entry_jump else "run it again"),
        )
    return Order(timestamp_order(run, entry))


def entry_registered_before(
    entry: ParityLedgerEntry,
    runs: Sequence[Run],
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> bool:
    """True only when *entry* is known to precede every run that produced results.

    By timestamps an entry at exactly the first run's start does not precede it (§3.17.3).
    """
    for run in runs:
        # Supersession may lift this note: the answer here is already the cautious one.
        order = _ordered(run, entry, ledger, store_root, clearable=True)
        if order.value != AFTER:
            return False
        if not order.by_ledger and not _aware(entry.appended_at) < _aware(run.timestamp):
            return False
    return True


def _run_vs_run(earlier: Run, later: Run) -> tuple[str, str]:
    """(order of *later* against *earlier* by start, reason). Boot clock first, then timestamps."""
    a, b = run_facts(earlier), run_facts(later)
    by_time = AFTER if _aware(later.timestamp) >= _aware(earlier.timestamp) else BEFORE
    if a.get("boot_id") and a.get("boot_id") == b.get("boot_id"):
        by_boot = AFTER if _jump(b.get("start_boot_s")) >= _jump(a.get("start_boot_s")) else BEFORE
        # One boot of one machine: the boot clock knows the order, whatever the stamps say.
        return by_boot, ""
    jumps = _stamp_jump(a) + _stamp_jump(b)
    gap = abs((_aware(later.timestamp) - _aware(earlier.timestamp)).total_seconds())
    if jumps and gap <= jumps + JUMP_MARGIN_S:
        return UNKNOWN, "a run saw its wall clock step and they share no boot clock"
    return by_time, ""


# Reasons met while a check had to answer yes or no. The grade collects them, so an order that
# nothing can establish is shown, and keeps a cell from passing, instead of reading as a plain no.
# Each is kept with the runs it names and whether superseding those runs may lift it.
_NOTES: ContextVar[dict[str, tuple[frozenset[str], bool]] | None] = ContextVar(
    "bathos_order_notes", default=None
)
# A replay orders as its grade did: the same store key, and no run the grade did not check.
_KEY: ContextVar[str | None] = ContextVar("bathos_order_store_key", default=None)
_ALLOWED: ContextVar[frozenset[str] | None] = ContextVar("bathos_order_run_ids", default=None)


def collecting_order_notes(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        notes, key, allowed = _NOTES.set({}), _KEY.set(None), _ALLOWED.set(None)
        cells = _CELL_RUNS.set(())
        try:
            return fn(*args, **kwargs)
        finally:
            _NOTES.reset(notes)
            _KEY.reset(key)
            _ALLOWED.reset(allowed)
            _CELL_RUNS.reset(cells)

    return wrapper


def recorded_run_ids(result: Mapping[str, Any]) -> frozenset[str]:
    """Every run id a stored result shows its grade to have used."""
    inputs = result.get("grade_inputs") or {}
    check = inputs.get("order_check")
    if isinstance(check, Mapping):
        return frozenset(str(r) for r in check.get("run_ids") or ())
    found: list[object] = list(result.get("superseded_run_ids") or ())
    for row in result.get("evidence_runs") or ():
        if isinstance(row, Mapping):
            found.append(row.get("run_id"))
    for key in ("cell_runs", "nc_run_ids_by_use", "first_nc_run_ids_by_use"):
        for ids in (inputs.get(key) or {}).values():
            found.extend(ids)
    return frozenset(str(r) for r in found if r)


def pin_replay(result: Mapping[str, Any]) -> None:
    """Inside a collecting grade: order as the grade that wrote *result* did."""
    check = (result.get("grade_inputs") or {}).get("order_check")
    if isinstance(check, Mapping) and check.get("store_key"):
        _KEY.set(str(check["store_key"]))
    _ALLOWED.set(recorded_run_ids(result))


def order_pinned(runs: Mapping[str, Run]) -> dict[str, Run]:
    allowed = _ALLOWED.get()
    return {k: v for k, v in runs.items() if allowed is None or k in allowed}


def note(reason: str, run_ids: Iterable[str], *, clearable: bool = False) -> None:
    notes = _NOTES.get()
    ids = frozenset(run_ids)
    allowed = _ALLOWED.get()
    if notes is None or (allowed is not None and not ids <= allowed):
        return
    old = notes.get(reason)
    notes[reason] = (ids, clearable and (old is None or old[1]))


#: Marks a reason that nothing lifts.
_STAYS = "This stays blocked"


def without_dead_ends(reasons: Sequence[str]) -> list[str]:
    """Drop the next step printed for a run and entry that another reason says stays blocked."""
    stays = {r.split(": ")[1] for r in reasons if _STAYS in r}
    return [r for r in reasons if _STAYS in r or r.split(": ")[1] not in stays]


def noted_run_ids() -> frozenset[str]:
    """Every run a collected reason names."""
    return frozenset(i for ids, _ in (_NOTES.get() or {}).values() for i in ids)


def order_notes(cleared: frozenset[str] = frozenset()) -> list[str]:
    """The collected reasons, less those that superseding the *cleared* runs may lift."""
    return sorted(
        reason
        for reason, (ids, clearable) in (_NOTES.get() or {}).items()
        if not (clearable and ids <= cleared)
    )


def order_check(
    store_root: Path | str,
    runs: Iterable[Run],
    ledger_entries: Iterable[ParityLedgerEntry],
    cleared_run_ids: Iterable[str] = (),
) -> dict[str, Any] | None:
    """What a replay needs, or None when no clock fact or note was met (old records keep bytes)."""
    runs = list(runs)
    noted = {i for ids, _ in (_NOTES.get() or {}).values() for i in ids}
    if not (
        noted
        or any(run_facts(r) for r in runs)
        or any(_json_object(e.payload).get("clock_jump_s") for e in ledger_entries)
    ):
        return None
    check: dict[str, Any] = {
        "store_key": _grading_key(store_root),
        "run_ids": sorted({r.id for r in runs} | noted),
    }
    if cleared := sorted(cleared_run_ids):
        check["cleared_run_ids"] = cleared
    return check


def _where(run_id: str, entry: ParityLedgerEntry) -> str:
    return f"run {run_id} and ledger entry {entry.entry_id} ({entry.kind})"


def _ordered(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
    *,
    clearable: bool = False,
) -> Order:
    """:func:`run_vs_entry`, noting an order it cannot establish."""
    order = run_vs_entry(run, entry, ledger, store_root)
    if order.value == UNKNOWN:
        note(
            f"order unknown: {_where(run.id, entry)}: {order.reason}",
            (run.id,),
            clearable=clearable,
        )
    return order


def known_later(later: Run, earlier: Run) -> bool:
    """True only when *later* is known to have started after *earlier*."""
    a, b = run_facts(earlier), run_facts(later)
    if a.get("boot_id") and a.get("boot_id") == b.get("boot_id"):
        # One boot of one machine: the boot clock knows the order, whatever the stamps say.
        return _jump(b.get("start_boot_s")) > _jump(a.get("start_boot_s"))
    value, _ = _run_vs_run(earlier, later)
    return value == AFTER and _aware(later.timestamp) > _aware(earlier.timestamp)


def strictly_later(later: Run, earlier: Run) -> bool:
    """:func:`known_later` for supersession, noting an order it cannot establish."""
    if known_later(later, earlier):
        return True
    value, reason = _run_vs_run(earlier, later)
    if value == UNKNOWN:
        note(
            f"order unknown: supersession of run {earlier.id} by run {later.id}: {reason}. "
            f"{_FIX_CLOCK}run it once more and retire both runs with the new one: "
            f"{_supersede_command(earlier.id)} and {_supersede_command(later.id)}",
            (earlier.id, later.id),
            clearable=True,
        )
    return False


# The runs of the cell under evaluation, for the tolerance basis check.
_CELL_RUNS: ContextVar[tuple[Run, ...]] = ContextVar("bathos_order_cell_runs", default=())


def set_cell_runs(runs: Iterable[Run]) -> None:
    _CELL_RUNS.set(tuple(runs))


def basis_started_first(basis: Run) -> bool | None:
    """False when *basis* is known to have started after a run of the cell; None outside a cell.

    An order nothing can establish is not a failed basis: :func:`order_problems` holds the cell.
    """
    runs = _CELL_RUNS.get()
    if not runs:
        return None
    return all(_run_vs_run(basis, run)[0] != BEFORE for run in runs if run.id != basis.id)


def run_order(earlier: Run, later: Run) -> tuple[str, str]:
    """(``after``, ``before`` or ``unknown`` for *later* against *earlier*, and why)."""
    return _run_vs_run(earlier, later)


# The g21 and g26 checks hold a ledger stamp, not an order. Their entry points are wrapped in
# order_context, and the functions below read the grade's ledger view from it. Outside a grade
# they compare timestamps, as before.
_CONTEXT: ContextVar[Any] = ContextVar("bathos_order_context", default=None)


def order_context(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        token = _CONTEXT.set(kwargs["grade_context"])  # keyword only: never fall back silently
        try:
            return fn(*args, **kwargs)
        finally:
            _CONTEXT.reset(token)

    return wrapper


def _view() -> tuple[Mapping[str, ParityLedgerEntry], Any, tuple[Run, ...]]:
    ctx = _CONTEXT.get()
    if ctx is None:
        return {}, None, ()
    return {e.entry_id: e for e in ctx.ledger_entries}, ctx.store_root, ctx.results_runs


def entry_at(stamp: datetime) -> ParityLedgerEntry | None:
    """The newest ledger entry carrying *stamp*."""
    ledger = _view()[0]
    found = [e for e in ledger.values() if _aware(e.appended_at) == stamp]
    return max(found, key=lambda e: e.entry_id) if found else None


def started_after(run: Run, stamp: datetime, *, basis: bool = False) -> bool:
    """True only when *run* is known to have started after the entry stamped *stamp*."""
    ledger, store_root, _ = _view()
    entry = entry_at(stamp)
    if entry is None:
        return _aware(run.timestamp) >= stamp
    if basis:
        order = run_vs_entry(run, entry, ledger, store_root)
        if order.value == UNKNOWN:
            # The declaration names a basis run: retiring it changes nothing.
            note(
                f"order unknown: {_where(run.id, entry)}: {order.cause}. To clear this, run the "
                "basis again and name the new run in an amended declaration (after results this "
                "also needs an `amend` judgement)",
                (run.id,),
            )
        return order.value == AFTER
    # Every other caller counts a run only when this is True, so retiring it may lift the note.
    return _ordered(run, entry, ledger, store_root, clearable=True).value == AFTER


def precedes_runs(stamp: datetime, runs: Iterable[Run]) -> bool:
    """True only when the entry stamped *stamp* is known to precede every one of *runs*."""
    ledger, store_root, _ = _view()
    entry = entry_at(stamp)
    if entry is None:
        return all(stamp < _aware(r.timestamp) for r in runs)
    return entry_registered_before(entry, list(runs), ledger, store_root)


def precedes_results(stamp: datetime, results_start: datetime | None) -> bool:
    """True only when the entry stamped *stamp* is known to precede the record's first result."""
    runs = _view()[2]
    if runs:
        return precedes_runs(stamp, runs)
    return results_start is None or stamp < results_start


def result_known_before(
    entry: ParityLedgerEntry,
    runs: Iterable[Run],
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> bool:
    """True when some run is known to have started before *entry* (by timestamps, ties count)."""
    for run in runs:
        order = run_vs_entry(run, entry, ledger, store_root)
        if order.value == UNKNOWN:
            # Unknown reads as "not known before" here, so nothing may lift this note.
            sync = (
                " `bth parity sync` of the store the run read, then grading again, can."
                if "`bth parity sync`" in order.reason
                else ""
            )
            note(
                f"order unknown: {_where(run.id, entry)}: {order.cause}. {_STAYS}: it "
                "cannot be shown that no result existed before this entry, and running again or "
                f"retiring the run does not change when it started.{sync}",
                (run.id,),
            )
        if order.value == BEFORE:
            return True
        if (
            order.value == AFTER
            and not order.by_ledger
            and not _aware(entry.appended_at) < _aware(run.timestamp)
        ):
            return True
    return False


def basis_run_ids(declaration: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for tol in declaration.get("tolerance", []) or []:
        evidence = tol.get("basis_evidence") if isinstance(tol, Mapping) else None
        if isinstance(evidence, Mapping) and evidence.get("run_id"):
            out.append(str(evidence["run_id"]))
    return out


def order_problems(
    *,
    record_id: str,
    declaration: Mapping[str, Any],
    runs: Mapping[str, Run],
    other_runs: Mapping[str, Run],
    cell_run_ids: Iterable[str],
    ledger_entries: Sequence[ParityLedgerEntry],
    store_root: Path | str | None,
    cleared: frozenset[str] = frozenset(),
    basis_only: frozenset[str] = frozenset(),
) -> list[str]:
    """Why no pass of this record can rest on its order: what nothing can order.

    A *cleared* run is one that a later run validly superseded. A *basis_only* run is compared
    with the evidence runs, not with ledger entries: no gate of a grade depends on that order.
    Empty for every record without clock facts.
    """
    runs = {k: v for k, v in order_pinned(runs).items() if k not in cleared}
    other_runs = {k: v for k, v in order_pinned(other_runs).items() if k not in cleared}
    ledger = {e.entry_id: e for e in ledger_entries}
    entries = [e for e in ledger_entries if e.record_id == record_id and e.kind in _ORDERED_KINDS]
    versions = {e.declaration_sha256 for e in entries if e.kind == KIND_DECLARATION}
    # Negative-control and other supporting runs are compared by time only once there is something
    # to compare them with: a second declaration version, a discrepancy or an attribution.
    if len(versions) > 1 or any(e.kind != KIND_DECLARATION for e in entries):
        runs = {**other_runs, **runs}
    problems: list[str] = []
    for run_id in sorted(set(runs) - basis_only):
        run = runs[run_id]
        for entry in entries:
            order = run_vs_entry(run, entry, ledger, store_root)
            if order.value == UNKNOWN:
                problems.append(f"order unknown: {_where(run_id, entry)}: {order.reason}")
    cells = sorted({str(r) for r in cell_run_ids} & set(runs))
    runs = {**other_runs, **runs}
    for basis_id in basis_run_ids(declaration):
        if basis_id not in runs:
            continue
        for run_id in cells:
            if run_id == basis_id:
                continue
            value, reason = _run_vs_run(runs[basis_id], runs[run_id])
            if value == UNKNOWN:
                again = f"run it again more than {JUMP_MARGIN_S:.0f} s plus the step later"
                problems.append(
                    f"order unknown: tolerance basis run {basis_id} and run {run_id}: {reason}. "
                    f"{_FIX_CLOCK}{_retire(run_id, again)}"
                )
    return problems


def apply_order_problems(cells: Iterable[dict[str, Any]], problems: Sequence[str]) -> None:
    """A cell cannot pass while the record has an unresolved order."""
    if not problems:
        return
    for cell in cells:
        # A cell whose only runs were set aside for their order is not "not run".
        dropped_for_order = cell.get("verdict") == "not_run" and FLAG_ORDER_UNKNOWN in cell["flags"]
        if cell.get("verdict") == "pass" or dropped_for_order:
            cell["verdict"] = "inconclusive"
            cell["achieved_kinds"] = []
        if FLAG_ORDER_UNKNOWN not in cell["flags"]:
            cell["flags"].append(FLAG_ORDER_UNKNOWN)
