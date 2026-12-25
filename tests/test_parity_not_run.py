"""Unit tests for ``bathos.parity.not_run``: the count of required cells that never ran."""

from __future__ import annotations

from typing import Any

from bathos.parity.not_run import coverage_not_run_total, required_not_run


def _clause(n: Any) -> dict[str, Any]:
    cov: dict[str, Any] = {} if n is None else {"not_run": n}
    return {"axes": {"coverage": cov}}


def _cell(tier: str, verdict: str = "not_run", exploratory: bool = False) -> dict[str, Any]:
    return {"verdict": verdict, "data_tier": tier, "exploratory": exploratory}


def test_exactly_one_not_run_counts_as_one() -> None:
    assert required_not_run({"clauses": [_clause(1)]}) == (1, "coverage")
    assert required_not_run({"clauses": [_clause(0)]}) == (0, "coverage")


def test_counts_sum_over_every_clause_not_only_the_first() -> None:
    result = {"clauses": [_clause(2), _clause(3), _clause(0)]}
    assert required_not_run(result) == (5, "coverage")
    assert coverage_not_run_total(result) == 5
    assert coverage_not_run_total({"clauses": [_clause(0), _clause(4)]}) == 4


def test_cells_below_badge_min_tier_are_not_counted() -> None:
    result = {"cells": [_cell("smoke"), _cell("toy"), _cell("production_shape")]}
    assert required_not_run(result, badge_min_tier="production_shape") == (1, "cells")
    assert required_not_run(result, badge_min_tier="toy") == (2, "cells")
    assert required_not_run(result, badge_min_tier="smoke") == (3, "cells")


def test_only_not_run_verdicts_are_counted() -> None:
    result = {"cells": [_cell("production_shape", "pass"), _cell("production_shape")]}
    assert required_not_run(result) == (1, "cells")


def test_exploratory_cells_are_skipped_only_with_a_registered_declaration() -> None:
    result = {"cells": [_cell("production_shape", exploratory=True), _cell("production_shape")]}
    assert required_not_run(result, has_registered_declaration=True) == (1, "cells")
    assert required_not_run(result, has_registered_declaration=False) == (2, "cells")


def test_malformed_clause_count_falls_back_to_cells() -> None:
    result = {
        "clauses": [_clause(2), _clause(None)],
        "cells": [_cell("production_shape")],
    }
    assert required_not_run(result) == (1, "cells")
    bad = {"clauses": [_clause(True)], "cells": [_cell("production_shape")]}
    assert required_not_run(bad) == (1, "cells")
    neg = {"clauses": [_clause(-1)], "cells": [_cell("production_shape")]}
    assert required_not_run(neg) == (1, "cells")


def test_no_count_and_no_cells_is_undetermined() -> None:
    assert required_not_run({"clauses": [_clause(None)]}) == (None, "undetermined")
    assert required_not_run({}) == (None, "undetermined")
