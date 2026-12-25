"""Required parity cells that never ran (``not_run``): the count a claim or campaign checks.

The grader leaves a required cell ``not_run`` when no run answered it. Stored grades keep that
verdict. Claims and campaigns read the count here and refuse a record that still has one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bathos.parity.schema import DATA_TIER_RANK


def _clause_not_run(clause: Mapping[str, Any]) -> int | None:
    """The coverage axis ``not_run`` count of one clause, or None when it is absent or malformed."""
    axes = clause.get("axes")
    cov = axes.get("coverage") if isinstance(axes, Mapping) else None
    if not isinstance(cov, Mapping):
        return None
    value = cov.get("not_run")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def coverage_not_run_total(result: Mapping[str, Any]) -> int:
    """Sum of the coverage-axis ``not_run`` counts over a graded result's clauses (0 if absent)."""
    total = 0
    for clause in result.get("clauses") or ():
        if isinstance(clause, Mapping):
            total += _clause_not_run(clause) or 0
    return total


def required_not_run(
    result: Mapping[str, Any],
    *,
    badge_min_tier: str = "production_shape",
    has_registered_declaration: bool = True,
) -> tuple[int | None, str]:
    """Count the required cells that never ran in a graded result.

    Returns ``(count, source)``. ``source`` is ``"coverage"`` when every clause carries a valid
    coverage ``not_run`` count (the sum of those). Otherwise it is ``"cells"``: the cells at or above
    ``badge_min_tier`` with verdict ``not_run``, the same filter the grader uses. ``count`` is None
    when the result has neither a count nor cells to decide from.
    """
    clauses = [c for c in (result.get("clauses") or ()) if isinstance(c, Mapping)]
    counts = [_clause_not_run(c) for c in clauses]
    if clauses and all(n is not None for n in counts):
        return sum(n for n in counts if n is not None), "coverage"

    cells = [c for c in (result.get("cells") or ()) if isinstance(c, Mapping)]
    if not cells:
        return None, "undetermined"
    min_rank = DATA_TIER_RANK.get(badge_min_tier, 2)
    n = 0
    for cell in cells:
        if str(cell.get("verdict") or "") != "not_run":
            continue
        if DATA_TIER_RANK.get(str(cell.get("data_tier", "toy")), -1) < min_rank:
            continue
        if bool(cell.get("exploratory", False)) and has_registered_declaration:
            continue
        n += 1
    return n, "cells"
