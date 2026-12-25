"""The headline of a result: one string that says what is missing beside ``PASSES``.

A record never reads as a bare ``PASSES`` (or ``VALID``) while a required cell has no verdict
because it never ran, or while a passing per-input cell tolerated a refusal by the port. The stored
clause value is unchanged, so old records still verify. Every place that shows the value to a person
goes through this module; code that asks whether a record passes uses :func:`is_partial` too.

An input of a passing per-input cell that no run wrote a result for is named the same way.

Waived and not-covered cells are declared gaps. They stay on the coverage axis and are not counted
here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.schema import DATA_TIER_RANK

PASS_WORDS = ("PASSES", "VALID")
# The keys a headline reads that a result of an older version does not hold.
BASE_HEADLINE_KEYS = ("not_run", "gaps", "port_refusals", "one_side_refusals")


def is_pass_value(value: str) -> bool:
    return str(value).startswith(PASS_WORDS)


def _clauses(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [c for c in (record.get("clauses") or ()) if isinstance(c, Mapping)]


def _chained_base(record: Mapping[str, Any]) -> Mapping[str, Any]:
    base = record.get("chained_base")
    if not isinstance(base, Mapping):
        inputs = record.get("grade_inputs")
        base = inputs.get("chained_base") if isinstance(inputs, Mapping) else None
    return base if isinstance(base, Mapping) else {}


def cells_not_run(record: Mapping[str, Any]) -> int:
    """Required cells of *record* with no verdict because they never ran."""
    total = 0
    for clause in _clauses(record):
        coverage = (clause.get("axes") or {}).get("coverage") or {}
        total += int(coverage.get("not_run") or 0)
    return total


def counted_cells(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The cells the verdict counts; nothing else belongs in the headline.

    A result of 0.24.1 marks a cell the clauses leave out with ``counted: false``. An older one
    does not: the set is then the tier cut (and registered ``exploratory`` flags) whose size is the
    number of cells the clauses hold. If no single set fits, every cell is taken.
    """
    cells = [c for c in record.get("cells") or () if isinstance(c, Mapping)]
    if any("counted" in c for c in cells):
        return [c for c in cells if c.get("counted", True)]
    clauses = _clauses(record)
    total = sum(
        int(cl.get(key) or 0)
        for cl in clauses
        for key in ("required", "deviations", "waived", "not_covered")
    )
    if len(cells) <= total:
        return cells
    registered = any(
        ((cl.get("axes") or {}).get("registration") or {}).get("has_registered_declaration")
        for cl in clauses
    )
    ranks = [DATA_TIER_RANK.get(str(c.get("data_tier", "toy")), 0) for c in cells]
    fits: list[list[int]] = []
    for cut in sorted(set(DATA_TIER_RANK.values())):
        for drop_flagged in (False, True) if registered else (False,):
            chosen = [
                i
                for i, cell in enumerate(cells)
                if ranks[i] >= cut and not (drop_flagged and cell.get("exploratory"))
            ]
            if len(chosen) == total and chosen not in fits:
                fits.append(chosen)
    return [cells[i] for i in fits[0]] if len(fits) == 1 else cells


def inputs_not_run(record: Mapping[str, Any]) -> int:
    """Distinct inputs of a counted per-input cell that no run wrote a result for.

    A pass threshold can tolerate them, so the cell may pass without them.
    """
    missing: set[str] = set()
    for cell in counted_cells(record):
        if cell.get("verdict") in ("waived", "not_covered"):
            continue
        rows = cell.get("per_input_results")
        for sha, row in (rows if isinstance(rows, Mapping) else {}).items():
            if isinstance(row, Mapping) and row.get("status") == "missing":
                missing.add(str(sha))
    return len(missing)


def base_unknown(record: Mapping[str, Any]) -> bool:
    """A chained base stored without its counts (before 0.24.1): nothing says it was complete."""
    base = _chained_base(record)
    return "coverage" in base and "not_run" not in base


def base_gaps(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """What is missing in each link of the chain below *record*, nearest first."""
    base = _chained_base(record)
    if base_unknown(record):
        return [{"record_id": base.get("record_id"), "unknown": True}]
    gaps = base.get("gaps")
    if gaps is None and base.get("not_run"):
        gaps = [{"record_id": base.get("record_id"), "not_run": base["not_run"]}]
    return [g for g in gaps or () if isinstance(g, Mapping)]


def is_partial(record: Mapping[str, Any]) -> bool:
    """Whether something required never ran, or cannot be ruled out, along the whole chain."""
    return bool(cells_not_run(record) or inputs_not_run(record) or base_gaps(record))


def partial_reason(record: Mapping[str, Any]) -> str:
    """How a refusal names :func:`is_partial`: nothing is called partial that is only unknown."""
    gaps = base_gaps(record)
    unknown = bool(gaps) and all(g.get("unknown") for g in gaps)
    if unknown and not (cells_not_run(record) or inputs_not_run(record)):
        return "has unknown base coverage"
    return "is partial"


def port_refusals(record: Mapping[str, Any]) -> tuple[int, int]:
    """``(refused by the port, refused by one side)``: distinct inputs tolerated by passing cells.

    A cell graded from 0.24.1 names the inputs the port refused (``port_refused_inputs``). An older
    cell records only that one side refused an input the other answered, not which side.
    """
    by_port: set[str] = set()
    by_one_side: set[str] = set()
    for cell in counted_cells(record):
        if cell.get("verdict") not in ("pass", "declared_deviation"):
            continue
        rows = cell.get("per_input_results")
        rows = rows if isinstance(rows, Mapping) else {}
        named = cell.get("port_refused_inputs")
        if named is not None:
            by_port.update(str(s) for s in named)
            continue
        for sha, row in rows.items():
            status = row.get("status") if isinstance(row, Mapping) else None
            if status == "in_scope_refused":
                by_port.add(str(sha))
            elif status == "rejection_mismatch":
                by_one_side.add(str(sha))
    base = _chained_base(record)
    return (
        len(by_port) + int(base.get("port_refusals") or 0),
        len(by_one_side - by_port) + int(base.get("one_side_refusals") or 0),
    )


def _counted_noun(count: int, unit: str) -> str:
    """``2`` for cells (the owner's form), ``2 inputs`` for anything else."""
    return f"{count} {unit}{'' if count == 1 else 's'}" if unit else str(count)


def headline_qualifier(
    record: Mapping[str, Any], *, clauses: Sequence[Mapping[str, Any]] | None = None
) -> str:
    """The text that follows ``PASSES`` for *record*, such as ``" (PARTIAL: 1 not run)"``.

    Empty when nothing is missing. *clauses* replaces the record's clauses for the not-run count
    (the dual display is graded under another declaration).
    """
    counted = record
    if clauses is not None:
        # A dual display is graded under another declaration: its own totals say what it counts.
        counted = {
            **record,
            "clauses": list(clauses),
            "cells": [
                {k: v for k, v in c.items() if k != "counted"}
                for c in record.get("cells") or ()
                if isinstance(c, Mapping)
            ],
        }
    own: list[str] = []
    for count, unit in ((cells_not_run(counted), ""), (inputs_not_run(counted), "input")):
        if count:
            own.append(f"{_counted_noun(count, unit)} not run")
    unknown: list[str] = []
    for link in base_gaps(record):
        name = f" {link['record_id']}" if link.get("record_id") else ""
        if link.get("unknown"):
            unknown.append(f"base{name} coverage unknown: regrade")
        for key, unit in (("not_run", ""), ("inputs_not_run", "input")):
            count = int(link.get(key) or 0)
            if count:
                own.append(f"{_counted_noun(count, unit)} not run in base{name}")
    parts: list[str] = [f"PARTIAL: {', '.join(own)}"] if own else []
    parts += unknown
    for count, who in zip(port_refusals(counted), ("the port", "one side"), strict=True):
        if count:
            noun = "input" if count == 1 else "inputs"
            parts.append(f"{count} {noun} refused by {who}")
    return f" ({', '.join(parts)})" if parts else ""


def qualify(value: str, qualifier: str) -> str:
    """*value* with *qualifier* when it is a pass; any other value unchanged."""
    return f"{value}{qualifier}" if is_pass_value(value) else value


# A reader that must not fail on a damaged file shows this, never a bare pass.
UNAVAILABLE = " (headline not available)"


def safe_qualifier(record: Mapping[str, Any]) -> str:
    """:func:`headline_qualifier`, or :data:`UNAVAILABLE` for a record too damaged to count."""
    try:
        return headline_qualifier(record)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return UNAVAILABLE


def safe_record_headline(record: Mapping[str, Any]) -> str:
    """:func:`record_headline`, or ``"NO RESULT"`` with a note for a damaged record."""
    try:
        return record_headline(record)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return "NO RESULT" + UNAVAILABLE


def record_headline(record: Mapping[str, Any]) -> str:
    """The one string for a whole record: its weakest clause value, qualified."""
    clauses = _clauses(record)
    if not clauses:
        return "NO RESULT"
    value = str(((clauses[0].get("axes") or {}).get("result") or {}).get("value") or "NO RESULT")
    return qualify(value, headline_qualifier(record))
