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

PASS_WORDS = ("PASSES", "VALID")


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


def inputs_not_run(record: Mapping[str, Any]) -> int:
    """Distinct inputs of a per-input cell that no run wrote a result for.

    A pass threshold can tolerate them, so the cell may pass without them.
    """
    missing: set[str] = set()
    for cell in record.get("cells") or ():
        if not isinstance(cell, Mapping) or cell.get("verdict") in ("waived", "not_covered"):
            continue
        rows = cell.get("per_input_results")
        for sha, row in (rows if isinstance(rows, Mapping) else {}).items():
            if isinstance(row, Mapping) and row.get("status") == "missing":
                missing.add(str(sha))
    return len(missing)


def _base_uncounted(base: Mapping[str, Any]) -> bool:
    """A partial base graded before its not-run cells were counted: they cannot be ruled out."""
    return base.get("coverage") == "partial" and "not_run" not in base


def is_partial(record: Mapping[str, Any]) -> bool:
    """Whether something required never ran, in *record* or in the base it is chained to."""
    base = _chained_base(record)
    return bool(
        cells_not_run(record)
        or inputs_not_run(record)
        or base.get("not_run")
        or base.get("inputs_not_run")
        or _base_uncounted(base)
    )


def port_refusals(record: Mapping[str, Any]) -> tuple[int, int]:
    """``(refused by the port, refused by one side)``: distinct inputs tolerated by passing cells.

    A cell graded from 0.24.1 names the inputs the port refused (``port_refused_inputs``). An older
    cell records only that one side refused an input the other answered, not which side.
    """
    by_port: set[str] = set()
    by_one_side: set[str] = set()
    for cell in record.get("cells") or ():
        if not isinstance(cell, Mapping):
            continue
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


def headline_qualifier(
    record: Mapping[str, Any], *, clauses: Sequence[Mapping[str, Any]] | None = None
) -> str:
    """The text that follows ``PASSES`` for *record*, such as ``" (PARTIAL: 1 not run)"``.

    Empty when nothing is missing. *clauses* replaces the record's clauses for the not-run count
    (the dual display is graded under another declaration).
    """
    counted = record if clauses is None else {**record, "clauses": list(clauses)}
    base = _chained_base(record)
    missing: list[str] = []
    for count, unit, where in (
        (cells_not_run(counted), "", ""),
        (inputs_not_run(record), "input", ""),
        (int(base.get("not_run") or 0), "", " in base"),
        (int(base.get("inputs_not_run") or 0), "input", " in base"),
    ):
        if count:
            noun = f" {unit}{'' if count == 1 else 's'}" if unit else ""
            missing.append(f"{count}{noun} not run{where}")
    if _base_uncounted(base):
        missing.append("base is partial")
    parts: list[str] = [f"PARTIAL: {', '.join(missing)}"] if missing else []
    for count, who in zip(port_refusals(record), ("the port", "one side"), strict=True):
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
