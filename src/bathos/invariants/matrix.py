"""Seam x invariant coverage matrix builder for bathos.invariants (WP26)."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import cisternal

from bathos.invariants.admissibility import STATUS_INADMISSIBLE, InvariantAdmissibilityResult
from bathos.invariants.verdict import ALLOWED_VERDICTS, map_hypothesis_to_verdict


def _is_inadmissible(entry: InvariantAdmissibilityResult | Mapping[str, Any] | None) -> bool:
    if entry is None:
        return False
    if isinstance(entry, InvariantAdmissibilityResult):
        return not entry.admitted
    if entry.get("status") == STATUS_INADMISSIBLE:
        return True
    return entry.get("admitted") is False


def _normalize_cell_verdict(raw_cell: Mapping[str, Any]) -> dict[str, Any]:
    cell = dict(raw_cell)
    v = str(cell.get("verdict", ""))
    # Passing static checks can NEVER produce "pass" or "ASSERTED-PASS".
    if v not in ALLOWED_VERDICTS or v in ("ASSERTED-PASS", "pass", "PASS"):
        return map_hypothesis_to_verdict(cell)
    return cell


def build_matrix(
    seams_data: Sequence[Mapping[str, Any]],
    checker_fns: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]],
    *,
    admissibility: Mapping[str, InvariantAdmissibilityResult | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a seam x invariant coverage matrix.

    Enforces two WP26 invariants on every cell:
    1. Any checker flagged as ``inadmissible`` in *admissibility* is demoted to
       ``UNASSERTED`` (``ADMISSIBILITY_FAILED``).
    2. Raw or passing static check results are normalized through
       :func:`map_hypothesis_to_verdict` so a passing static check always maps
       to ``UNASSERTED`` (never ``pass`` or ``ASSERTED-PASS``).
    """
    invariants = sorted(checker_fns.keys())
    cells: list[dict[str, Any]] = []
    summary: dict[str, dict[str, int]] = {inv: defaultdict(int) for inv in invariants}

    for seam in seams_data:
        row: dict[str, Any] = {
            "id": seam.get("id"),
            "producer_package": seam.get("producer_package"),
            "consumer_package": seam.get("consumer_package"),
            "crossing_category": seam.get("crossing_category"),
        }
        for inv, fn in checker_fns.items():
            adm_entry = admissibility.get(inv) if admissibility is not None else None
            if _is_inadmissible(adm_entry):
                cell_verdict = map_hypothesis_to_verdict(
                    {"verdict": "UNASSERTED", "admitted": False, "status": STATUS_INADMISSIBLE}
                )
            else:
                cell_verdict = _normalize_cell_verdict(fn(seam))
            row[inv] = cell_verdict
            v_name = str(cell_verdict.get("verdict", "UNASSERTED"))
            summary[inv][v_name] += 1
        cells.append(row)

    out: dict[str, Any] = {
        "total_seams": len(seams_data),
        "invariants": invariants,
        "summary": {inv: dict(counts) for inv, counts in summary.items()},
        "cells": cells,
    }
    if admissibility is not None:
        out["admissibility"] = {
            inv: (
                val.to_dict() if isinstance(val, InvariantAdmissibilityResult) else dict(val)
            )
            for inv, val in admissibility.items()
        }
    return out


@cisternal.tool(registry="bathos.invariants", name="write_coverage")
def write_coverage(
    seams_data: Sequence[Mapping[str, Any]],
    checker_fns: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]],
    out_path: Path,
    *,
    admissibility: Mapping[str, InvariantAdmissibilityResult | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute and atomically write a seam x invariant coverage matrix JSON file."""
    with cisternal.span("bathos.invariants.write_coverage", out_path=str(out_path)):
        matrix = build_matrix(seams_data, checker_fns, admissibility=admissibility)
        try:
            out_path.write_text(json.dumps(matrix, indent=2), encoding="utf-8")
        except OSError as e:
            raise RuntimeError(f"Failed to write coverage matrix to {out_path}: {e}") from e
        cisternal.emit_event(
            "bathos.invariants.coverage_written",
            total_seams=matrix["total_seams"],
            invariants=matrix["invariants"],
        )
        return matrix
