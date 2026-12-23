"""Did a run start after a parity ledger entry was appended? (debt 4439)

Two sources, in this order:

1. The ledger position the run read at launch (``run_order`` metadata, written by ``bth run``
   itself). An entry at or below that position existed when the run started; one above it did not.
   The position counts only when the entry hash at it matches this ledger, so a mark taken in
   another store proves nothing.
2. The two timestamps. They are trusted unless the run or the entry saw its clock step, in which
   case the order is unknown.

A run or entry with neither (every record made before this) is compared by timestamps, as before.
"""

from __future__ import annotations

import functools
import hashlib
import json
import socket
from collections.abc import Callable, Iterable, Mapping, Sequence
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


def _ledger_order(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> str | None:
    facts = run_facts(run)
    # The declaration column is set only by the runner's parity branch, which also owns the facts.
    if not facts or not getattr(run, "declaration_blob_sha256", None) or "mark" not in facts:
        return None
    if facts.get("entry_id") == entry.entry_id and facts.get("entry_hash") == entry.entry_hash:
        return AFTER
    mark = facts.get("mark")
    if mark:
        at_mark = ledger.get(str(mark))
        if at_mark is None or at_mark.entry_hash != facts.get("mark_hash"):
            return None
        return AFTER if entry.entry_id <= str(mark) else BEFORE
    if store_root is not None and facts.get("store") == store_key(store_root):
        return BEFORE
    return None


def run_vs_entry(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry] | None = None,
    store_root: Path | str | None = None,
) -> Order:
    by_ledger = _ledger_order(run, entry, ledger or {}, store_root)
    if by_ledger is not None:
        return Order(by_ledger, by_ledger=True)
    run_jump = _jump(run_facts(run).get("jump_s"))
    entry_jump = _jump(_json_object(entry.payload).get("clock_jump_s"))
    gap = abs((_aware(run.timestamp) - _aware(entry.appended_at)).total_seconds())
    if (run_jump or entry_jump) and gap <= run_jump + entry_jump + JUMP_MARGIN_S:
        seen = f"the run saw a {run_jump} s step" if run_jump else ""
        if entry_jump:
            seen += (" and " if seen else "") + f"the entry's writer saw a {entry_jump} s step"
        return Order(UNKNOWN, reason=f"only timestamps order them, and {seen} in the wall clock")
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
        order = _ordered(run, entry, ledger, store_root)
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
        if by_boot != by_time:
            return UNKNOWN, "the boot clock and the timestamps give opposite orders"
        return by_boot, ""
    jumps = _jump(a.get("jump_s")) + _jump(b.get("jump_s"))
    gap = abs((_aware(later.timestamp) - _aware(earlier.timestamp)).total_seconds())
    if jumps and gap <= jumps + JUMP_MARGIN_S:
        return UNKNOWN, "a run saw its wall clock step and they share no boot clock"
    return by_time, ""


# Reasons met while a check had to answer yes or no. The grade collects them, so an order that
# nothing can establish is shown, and keeps a cell from passing, instead of reading as a plain no.
_NOTES: ContextVar[list[str] | None] = ContextVar("bathos_order_notes", default=None)


def collecting_order_notes(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        token = _NOTES.set([])
        try:
            return fn(*args, **kwargs)
        finally:
            _NOTES.reset(token)

    return wrapper


def note(reason: str) -> None:
    notes = _NOTES.get()
    if notes is not None and reason not in notes:
        notes.append(reason)


def order_notes() -> list[str]:
    return sorted(_NOTES.get() or ())


def _ordered(
    run: Run,
    entry: ParityLedgerEntry,
    ledger: Mapping[str, ParityLedgerEntry],
    store_root: Path | str | None,
) -> Order:
    """:func:`run_vs_entry`, noting an order it cannot establish."""
    order = run_vs_entry(run, entry, ledger, store_root)
    if order.value == UNKNOWN:
        note(
            f"order unknown: run {run.id} and ledger entry {entry.entry_id} ({entry.kind}): "
            f"{order.reason}"
        )
    return order


def strictly_later(later: Run, earlier: Run) -> bool:
    """For supersession: True only when *later* is known to have started after *earlier*."""
    a, b = run_facts(earlier), run_facts(later)
    if a.get("boot_id") and a.get("boot_id") == b.get("boot_id"):
        # One boot of one machine: the boot clock knows the order, whatever the stamps say.
        return _jump(b.get("start_boot_s")) > _jump(a.get("start_boot_s"))
    value, reason = _run_vs_run(earlier, later)
    if value == UNKNOWN:
        note(f"order unknown: supersession of run {earlier.id} by run {later.id}: {reason}")
        return False
    return value == AFTER and _aware(later.timestamp) > _aware(earlier.timestamp)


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


def started_after(run: Run, stamp: datetime) -> bool:
    """True only when *run* is known to have started after the entry stamped *stamp*."""
    ledger, store_root, _ = _view()
    entry = entry_at(stamp)
    if entry is None:
        return _aware(run.timestamp) >= stamp
    return _ordered(run, entry, ledger, store_root).value == AFTER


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
        order = _ordered(run, entry, ledger, store_root)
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
) -> list[str]:
    """Why no pass of this record can rest on its order: what nothing can order.

    Empty for every record without clock facts.
    """
    ledger = {e.entry_id: e for e in ledger_entries}
    entries = [e for e in ledger_entries if e.record_id == record_id and e.kind in _ORDERED_KINDS]
    versions = {e.declaration_sha256 for e in entries if e.kind == KIND_DECLARATION}
    # Negative-control and other supporting runs are compared by time only once there is something
    # to compare them with: a second declaration version, a discrepancy or an attribution.
    if len(versions) > 1 or any(e.kind != KIND_DECLARATION for e in entries):
        runs = {**other_runs, **runs}
    problems: list[str] = []
    for run_id in sorted(runs):
        run = runs[run_id]
        for entry in entries:
            order = run_vs_entry(run, entry, ledger, store_root)
            where = f"run {run_id} and ledger entry {entry.entry_id} ({entry.kind})"
            if order.value == UNKNOWN:
                problems.append(f"order unknown: {where}: {order.reason}")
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
                problems.append(
                    f"order unknown: tolerance basis run {basis_id} and run {run_id}: {reason}"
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
