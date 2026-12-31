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
    return f"{again}, then retire run {run_id} with {_supersede_command(run_id)}"


_FIX_CLOCK = "Run `bth doctor --clock`, fix the clock, then "
#: The one way on from an order that running again cannot establish.
_NEW_VERSION = (
    "Declare a new record version and run its evidence again: give a copy of the declaration a "
    "new record_id, `bth parity declare <new declaration>` (copy a `.discrepancies.bth.toml` "
    "file beside it under the new name, change `prediction_basis` to `pre_results` where it names "
    "an ablation that already ran, and `bth parity discrepancies register` it; record again, "
    "with `bth judgement add`, any judgement that names the old record), `bth run` "
    "each script with its sidecar `[parity]` naming that declaration, `bth parity nc record "
    "<new record_id>` for each control, then `bth parity grade <new declaration>`"
)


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
        return _unknown(
            "the run read another copy or an earlier form of this parity ledger (a synced, "
            "moved or re-created store, or a renamed host) that does not show this entry",
            _retire(run.id, "Run it again against this store"),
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


def started_after_stored(run: Run, stored_at: str) -> str:
    """Where *run* started against cell evidence stored at *stored_at*: after, before or unknown.

    Cell evidence has no ledger position, so only the timestamps can say, under the same rule as
    for a ledger entry: not when the run saw its clock step by about as much as they differ.
    """
    try:
        gap = (_aware(run.timestamp) - _aware(stored_at)).total_seconds()
    except ValueError:
        return UNKNOWN
    jump = _stamp_jump(run_facts(run))
    if jump and abs(gap) <= jump + JUMP_MARGIN_S:
        return UNKNOWN
    return AFTER if gap > 0 else BEFORE


def entry_registered_before(
    entry: ParityLedgerEntry,
    runs: Sequence[Run],
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> bool | None:
    """Whether *entry* precedes every run: False when some run is known not to, None when unknown.

    By timestamps an entry at exactly the first run's start does not precede it (§3.17.3).
    """
    unknown = []
    for run in runs:
        order = run_vs_entry(run, entry, ledger, store_root)
        if order.value == UNKNOWN:
            unknown.append((run, order))
        elif order.value != AFTER or (
            not order.by_ledger and not _aware(entry.appended_at) < _aware(run.timestamp)
        ):
            return False
    for run, order in unknown:
        _note_entry(run.id, entry, order, ledger)
    return None if unknown else True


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


# Why results are held: {reason: (scope, runs named, whether running again clears it)}. A grade
# collects them; a replay starts from the ones its result stored.
_NOTES: ContextVar[dict[str, tuple[str, frozenset[str], bool]] | None] = ContextVar(
    "bathos_order_notes", default=None
)
# A replay's stored notes, added where the live grade's late ones were.
_STORED: ContextVar[tuple[Mapping[str, Any], ...]] = ContextVar("bathos_order_stored", default=())
# "current" until the grade turns to the as-registered result.
_SCOPE: ContextVar[str] = ContextVar("bathos_order_scope", default="current")
# A replay orders as its grade did: the same store key, and no run the grade did not check.
_KEY: ContextVar[str | None] = ContextVar("bathos_order_store_key", default=None)
_ALLOWED: ContextVar[frozenset[str] | None] = ContextVar("bathos_order_run_ids", default=None)


# The current negative controls of the grade.
_CONTROLS: ContextVar[frozenset[str]] = ContextVar("bathos_order_controls", default=frozenset())


def collecting_order_notes(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        notes, key, allowed = _NOTES.set({}), _KEY.set(None), _ALLOWED.set(None)
        cells, scope, stored = _CELL_RUNS.set(()), _SCOPE.set("current"), _STORED.set(())
        controls = _CONTROLS.set(frozenset())
        try:
            return fn(*args, **kwargs)
        finally:
            _CONTROLS.reset(controls)
            _NOTES.reset(notes)
            _KEY.reset(key)
            _ALLOWED.reset(allowed)
            _CELL_RUNS.reset(cells)
            _SCOPE.reset(scope)
            _STORED.reset(stored)

    return wrapper


def as_registered_scope() -> None:
    """From here the grade works on the as-registered result only."""
    _SCOPE.set("as_registered")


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
    """Inside a collecting grade: order as the grade that wrote *result* did, with its notes."""
    check = (result.get("grade_inputs") or {}).get("order_check")
    if isinstance(check, Mapping):
        if check.get("store_key"):
            _KEY.set(str(check["store_key"]))
        _STORED.set(tuple(check.get("notes") or ()))
    _ALLOWED.set(recorded_run_ids(result))


def add_stored_notes() -> None:
    """A replay takes the notes of its grade as given."""
    notes = _NOTES.get()
    for row in _STORED.get():
        if notes is not None:
            ids = frozenset(str(r) for r in row["run_ids"])
            notes[str(row["reason"])] = (str(row["scope"]), ids, bool(row["rerun"]))


def order_pinned(runs: Mapping[str, Run]) -> dict[str, Run]:
    allowed = _ALLOWED.get()
    return {k: v for k, v in runs.items() if allowed is None or k in allowed}


def note(reason: str, run_ids: Iterable[str], *, rerun: bool = False) -> None:
    """Hold a result. *rerun*: running again, as *reason* says, clears it."""
    notes = _NOTES.get()
    ids = frozenset(run_ids)
    allowed = _ALLOWED.get()
    if notes is None or (allowed is not None and not ids <= allowed):
        return
    notes.setdefault(reason, (_SCOPE.get(), ids, rerun))


def _kept_notes(
    cleared: frozenset[str] = frozenset(),
) -> list[tuple[str, str, frozenset[str], bool]]:
    """(reason, scope, runs, rerun), one per run and ending.

    A retired *cleared* run holds nothing that running again clears. While the current result has
    a note that stays, no other step is printed for it: none would clear the result.
    """
    notes = sorted((_NOTES.get() or {}).items())
    stuck = any(scope == "current" and not rerun for _, (scope, _, rerun) in notes)
    kept: dict[tuple[str, frozenset[str], bool], str] = {}
    for reason, (scope, ids, rerun) in notes:
        if rerun and (ids <= cleared or (stuck and scope == "current")):
            continue
        kept.setdefault((scope, ids, rerun), reason)
    return sorted((reason, scope, ids, rerun) for (scope, ids, rerun), reason in kept.items())


def order_notes(cleared: frozenset[str] = frozenset(), *, scope: str = "") -> list[str]:
    """The reasons results are held, of one *scope* or of all."""
    return [r for r, s, _, _ in _kept_notes(cleared) if not scope or s == scope]


def order_check(
    store_root: Path | str,
    runs: Iterable[Run],
    ledger_entries: Iterable[ParityLedgerEntry],
    cleared: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """What a replay needs, or None when no clock fact or note was met (old records keep bytes).

    ``run_ids`` are the runs the grade compared; ``notes`` what it found, taken as given.
    """
    runs = list(runs)
    notes = _kept_notes(cleared)
    if not (
        notes
        or any(run_facts(r) for r in runs)
        or any(_json_object(e.payload).get("clock_jump_s") for e in ledger_entries)
    ):
        return None
    check: dict[str, Any] = {
        "store_key": _grading_key(store_root),
        "run_ids": sorted({r.id for r in runs}),
    }
    if notes:
        check["notes"] = [
            {"reason": r, "scope": s, "run_ids": sorted(ids), "rerun": rerun}
            for r, s, ids, rerun in notes
        ]
    return check


def _where(run_id: str, entry: ParityLedgerEntry) -> str:
    return f"order unknown: run {run_id} and ledger entry {entry.entry_id} ({entry.kind})"


def _first_declaration(entry: ParityLedgerEntry, ledger: Mapping[str, ParityLedgerEntry]) -> bool:
    if entry.kind != KIND_DECLARATION:
        return False
    return not any(
        e.kind == KIND_DECLARATION
        and e.record_id == entry.record_id
        and e.entry_id < entry.entry_id
        for e in ledger.values()
    )


def stays_blocked(run_id: str, cause: str) -> str:
    """The ending for an order that running again cannot establish."""
    return (
        f"{cause}. This stays blocked for this record: running anything again does not change "
        f"when run {run_id} started. {_NEW_VERSION}"
    )


def ending(
    run_id: str,
    entry: ParityLedgerEntry,
    order: Order,
    ledger: Mapping[str, ParityLedgerEntry],
) -> tuple[str, bool]:
    """(text, whether running again clears it): only against the first declaration it does."""
    if _first_declaration(entry, ledger):
        return order.reason, True
    return stays_blocked(run_id, order.cause), False


def note_stays(run_id: str, entry: ParityLedgerEntry, order: Order) -> None:
    """Hold a result for good."""
    note(f"{_where(run_id, entry)}: {stays_blocked(run_id, order.cause)}", (run_id,))


def _note_entry(
    run_id: str, entry: ParityLedgerEntry, order: Order, ledger: Mapping[str, ParityLedgerEntry]
) -> None:
    """Note an evidence run's unknown order. A current control has its own step, noted by
    :func:`order_problems`, whichever check asks about it."""
    if run_id not in _CONTROLS.get():
        text, rerun = ending(run_id, entry, order, ledger)
        note(f"{_where(run_id, entry)}: {text}", (run_id,), rerun=rerun)


def strictly_later(later: Run, earlier: Run) -> bool:
    """True only when *later* is known to have started after *earlier* (supersession)."""
    a, b = run_facts(earlier), run_facts(later)
    if a.get("boot_id") and a.get("boot_id") == b.get("boot_id"):
        # One boot of one machine: the boot clock knows the order, whatever the stamps say.
        return _jump(b.get("start_boot_s")) > _jump(a.get("start_boot_s"))
    value, reason = _run_vs_run(earlier, later)
    if value == UNKNOWN:
        note(
            f"order unknown: supersession of run {earlier.id} by run {later.id}: {reason}. "
            f"{_FIX_CLOCK}run it once more and retire both runs with the new one: "
            f"{_supersede_command(earlier.id)} and {_supersede_command(later.id)}",
            (earlier.id, later.id),
            rerun=True,
        )
    return value == AFTER and _aware(later.timestamp) > _aware(earlier.timestamp)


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


def share_boot_clock(a: Run, b: Run) -> bool:
    """Whether the boot clock of one machine orders the two, and not their stamps alone."""
    boot = run_facts(a).get("boot_id")
    return bool(boot) and boot == run_facts(b).get("boot_id")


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


def started_after(run: Run, stamp: datetime) -> bool | None:
    """Whether *run* started after the entry stamped *stamp*; None when nothing can say."""
    ledger, store_root, _ = _view()
    entry = entry_at(stamp)
    if entry is None:
        return _aware(run.timestamp) >= stamp
    order = run_vs_entry(run, entry, ledger, store_root)
    if order.value == UNKNOWN:
        _note_entry(run.id, entry, order, ledger)
        return None
    return order.value == AFTER


def precedes_runs(stamp: datetime, runs: Iterable[Run]) -> bool | None:
    """Whether the entry stamped *stamp* precedes every one of *runs*; None when unknown."""
    ledger, store_root, _ = _view()
    entry = entry_at(stamp)
    if entry is None:
        return all(stamp < _aware(r.timestamp) for r in runs)
    return entry_registered_before(entry, list(runs), ledger, store_root)


def precedes_results(stamp: datetime, results_start: datetime | None) -> bool | None:
    """Whether the entry stamped *stamp* precedes the record's results; None when unknown."""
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
    unknown = []
    for run in runs:
        order = run_vs_entry(run, entry, ledger, store_root)
        if order.value == UNKNOWN:
            unknown.append((run.id, order))
        elif order.value == BEFORE or (
            not order.by_ledger and not _aware(entry.appended_at) < _aware(run.timestamp)
        ):
            return True
    for run_id, order in unknown:
        note_stays(run_id, entry, order)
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
    controls: frozenset[str] = frozenset(),
    cleared: frozenset[str] = frozenset(),
    basis_only: frozenset[str] = frozenset(),
) -> None:
    """Note what nothing can order among the runs that hold a role in the current result.

    *controls* are the current negative controls. A *cleared* run is one that a later run validly
    superseded: it need not be an evidence run again, but what it showed about a later entry
    stays. A *basis_only* run is compared with the evidence runs, not with ledger entries. Nothing
    is noted for a record without clock facts.
    """
    _CONTROLS.set(controls)
    runs, other_runs = order_pinned(runs), order_pinned(other_runs)
    ledger = {e.entry_id: e for e in ledger_entries}
    entries = [e for e in ledger_entries if e.record_id == record_id and e.kind in _ORDERED_KINDS]
    versions = {e.declaration_sha256 for e in entries if e.kind == KIND_DECLARATION}
    # Negative-control and other supporting runs are compared by time only once there is something
    # to compare them with: a second declaration version, a discrepancy or an attribution.
    compared = runs
    if len(versions) > 1 or any(e.kind != KIND_DECLARATION for e in entries):
        compared = {**other_runs, **runs}
    cells = {str(r) for r in cell_run_ids}
    for run_id in sorted(set(compared) - basis_only):
        for entry in entries:
            order = run_vs_entry(compared[run_id], entry, ledger, store_root)
            if order.value != UNKNOWN:
                continue
            if run_id in controls:
                amended = (
                    " The as-registered result stays blocked for this record."
                    if len(versions) > 1
                    else ""
                )
                note(
                    f"{_where(run_id, entry)}: {order.cause}. {_FIX_CLOCK}record a new control "
                    f"with `bth parity nc record`, which replaces run {run_id}.{amended}",
                    (run_id,),
                    rerun=True,
                )
            elif run_id not in cells:
                note_stays(run_id, entry, order)
            elif not (run_id in cleared and _first_declaration(entry, ledger)):
                _note_entry(run_id, entry, order, ledger)
    runs = {**other_runs, **runs}
    for basis_id in basis_run_ids(declaration):
        if basis_id not in runs:
            continue
        for run_id in sorted(cells & set(runs) - cleared - {basis_id}):
            value, reason = _run_vs_run(runs[basis_id], runs[run_id])
            if value == UNKNOWN:
                again = f"run it again more than {JUMP_MARGIN_S:.0f} s plus the step later"
                note(
                    f"order unknown: tolerance basis run {basis_id} and run {run_id}: {reason}. "
                    f"{_FIX_CLOCK}{_retire(run_id, again)}",
                    (run_id,),
                    rerun=True,
                )


def note_control_order(chosen: str, other: str, recorded_last: bool = False) -> None:
    """Hold the result: which of two controls ran last, and so counts, cannot be told."""
    why = (
        f"{other} was recorded last but is stamped earlier, and they share no boot clock (another "
        "machine, a restart or an older bathos)"
        if recorded_last
        else "a run saw its wall clock step and they share no boot clock"
    )
    note(
        f"order unknown: negative control runs {chosen} and {other}: {why}, "
        f"so which of the two counts is not known. {_FIX_CLOCK}"
        "record a new control with `bth parity nc record`, which replaces both",
        (chosen, other),
        rerun=True,
    )


def apply_order_problems(cells: Iterable[dict[str, Any]], problems: Sequence[str]) -> None:
    """A cell cannot pass while a result has an unresolved order."""
    if not problems:
        return
    for cell in cells:
        # A cell whose only runs were set aside for their order is not "not run".
        dropped_for_order = cell.get("verdict") == "not_run" and FLAG_ORDER_UNKNOWN in cell["flags"]
        if cell.get("verdict") in ("pass", "declared_deviation") or dropped_for_order:
            cell["verdict"] = "inconclusive"
            cell["achieved_kinds"] = []
        if FLAG_ORDER_UNKNOWN not in cell["flags"]:
            cell["flags"].append(FLAG_ORDER_UNKNOWN)
