"""The headline of a result: one string that says what is missing beside ``PASSES``.

A record never reads as a bare ``PASSES`` (or ``VALID``) while a required cell has no verdict
because it never ran, or while a passing per-input cell tolerated a refusal by the port. The stored
clause value is unchanged, so old records still verify. Every place that shows the value to a person
goes through this module; code that asks whether a record passes uses :func:`is_partial` too.

An input of a passing per-input cell that no run wrote a result for is named the same way.

A result stores what this needs (``headline_counts``, for itself and for its dual display). Only a
result of 0.24.0 or earlier is inferred from its cells, and one that can be read two ways says
``coverage unknown: regrade``. One that lacks a key its grader always writes
(:mod:`bathos.parity.result_keys`) was edited or damaged: it is never a bare pass either.

An input both sides refused, as declared, is counted too: nothing was compared on it.

Waived and not-covered cells are declared gaps. They stay on the coverage axis and are not counted
here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from bathos.parity.output_form import form_problem_texts
from bathos.parity.result_keys import missing_keys, name_some
from bathos.parity.schema import DATA_TIER_RANK

PASS_WORDS = ("PASSES", "VALID")
# The keys a headline reads that a result of an older version does not hold.
BASE_HEADLINE_KEYS = (
    "not_run",
    "gaps",
    "port_refusals",
    "one_side_refusals",
    "both_refusals",
    "relaxed_gates",
)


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


def headline_counts(cells: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What a headline reads from the cells of one evaluation; stored beside its clauses.

    A cell the clauses leave out carries ``counted: false``. A per-input cell may pass without an
    input no run wrote a result for, and with inputs refused; a cell graded from 0.24.1 names the
    ones the port refused (``port_refused_inputs``), an older one only that one side refused.
    """
    counted = [c for c in cells if isinstance(c, Mapping) and c.get("counted", True)]
    missing: set[str] = set()
    by_port: set[str] = set()
    by_one_side: set[str] = set()
    by_both: set[str] = set()
    for cell in counted:
        if cell.get("verdict") in ("waived", "not_covered"):
            continue
        rows = cell.get("per_input_results")
        rows = rows if isinstance(rows, Mapping) else {}
        missing.update(
            str(sha)
            for sha, row in rows.items()
            if isinstance(row, Mapping) and row.get("status") == "missing"
        )
        if cell.get("verdict") not in ("pass", "declared_deviation"):
            continue
        by_both.update(
            str(sha)
            for sha, row in rows.items()
            if isinstance(row, Mapping) and row.get("status") == "both_rejected"
        )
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
    return {
        "counted_cells": [str(c.get("cell_id")) for c in counted],
        "inputs_not_run": len(missing),
        "port_refusals": len(by_port),
        "one_side_refusals": len(by_one_side - by_port),
        # Written only when there is one, so other results keep their bytes.
        **({"both_refusals": len(by_both)} if by_both else {}),
    }


def badge_min_tier(record: Mapping[str, Any]) -> str:
    """The tier *record* counts from, or ``""`` when it does not say."""
    meta = record.get("parity_metadata")
    named = meta.get("badge_min_tier") if isinstance(meta, Mapping) else None
    return str(named or record.get("badge_min_tier") or "")


def has_stored_counts(record: Mapping[str, Any]) -> bool:
    """Whether *record* says itself which cells it counted."""
    return isinstance(record.get("headline_counts"), Mapping) or any(
        "counted" in c for c in record.get("cells") or () if isinstance(c, Mapping)
    )


def own_counts(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """:func:`headline_counts` of *record* itself; ``None`` when nothing can tell.

    Without stored counts or marks, the counted set is one of the tier cuts (with registered
    ``exploratory`` flags dropped or not) whose size is the number of cells the clauses hold. The
    badge's tier fixes the cut when the record names it. Sets that give different counts are not
    chosen between.
    """
    stored = record.get("headline_counts")
    if isinstance(stored, Mapping):
        if "both_refusals" in stored:
            return stored
        # Stored before these were counted: its own cells still say which inputs.
        chosen = {str(i) for i in stored.get("counted_cells") or ()}
        both = headline_counts(
            [
                c
                for c in record.get("cells") or ()
                if isinstance(c, Mapping) and str(c.get("cell_id")) in chosen
            ]
        ).get("both_refusals")
        return {**stored, "both_refusals": both} if both else stored
    if "headline_counts" in record or "headline_counts" in missing_keys(record):
        return None  # damaged or taken out: the cells must not stand in for it
    cells = [c for c in record.get("cells") or () if isinstance(c, Mapping)]
    clauses = _clauses(record)
    total = sum(
        int(cl.get(key) or 0)
        for cl in clauses
        for key in ("required", "deviations", "waived", "not_covered")
    )
    if has_stored_counts(record) or len(cells) <= total:
        return headline_counts(cells)
    registered = any(
        ((cl.get("axes") or {}).get("registration") or {}).get("has_registered_declaration")
        for cl in clauses
    )
    tier = badge_min_tier(record)
    cuts = [DATA_TIER_RANK[tier]] if tier in DATA_TIER_RANK else set(DATA_TIER_RANK.values())
    ranks = [DATA_TIER_RANK.get(str(c.get("data_tier", "toy")), 0) for c in cells]
    found: list[dict[str, Any]] = []
    for cut in cuts:
        for drop_flagged in (False, True) if registered else (False,):
            chosen = [
                cell
                for rank, cell in zip(ranks, cells, strict=True)
                if rank >= cut and not (drop_flagged and cell.get("exploratory"))
            ]
            if len(chosen) == total:
                counts = headline_counts(chosen)
                del counts["counted_cells"]
                if counts not in found:
                    found.append(counts)
    return found[0] if len(found) == 1 else None


def coverage_unknown(record: Mapping[str, Any]) -> bool:
    """Whether *record* cannot say what its own counted cells left out."""
    return own_counts(record) is None


def inputs_not_run(record: Mapping[str, Any]) -> int:
    """Distinct inputs of a counted per-input cell that no run wrote a result for."""
    return int((own_counts(record) or {}).get("inputs_not_run") or 0)


def base_unknown(record: Mapping[str, Any]) -> bool:
    """A chained base stored without its counts (before 0.24.1): nothing says it was complete."""
    base = _chained_base(record)
    return "coverage" in base and "not_run" not in base


def base_gaps(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """What is missing in each link of the chain below *record*, nearest first."""
    base = _chained_base(record)
    if base_unknown(record):
        link = {"record_id": base.get("record_id"), "unknown": True}
        if base.get("absent"):
            link["absent"] = True
        return [link]
    gaps = base.get("gaps")
    if gaps is None and base.get("not_run"):
        gaps = [{"record_id": base.get("record_id"), "not_run": base["not_run"]}]
    return [g for g in gaps or () if isinstance(g, Mapping)]


def is_partial(record: Mapping[str, Any]) -> bool:
    """Whether something required never ran, or cannot be ruled out, along the whole chain."""
    return bool(
        cells_not_run(record)
        or coverage_unknown(record)
        or inputs_not_run(record)
        or base_gaps(record)
        or missing_keys(record)
    )


def partial_reason(record: Mapping[str, Any]) -> str:
    """How a refusal names :func:`is_partial`: nothing is called partial that is only unknown."""
    gaps = base_gaps(record)
    known = any(g.get("not_run") or g.get("inputs_not_run") for g in gaps)
    if cells_not_run(record) or inputs_not_run(record) or known:
        return "is partial"
    if missing := missing_keys(record):
        return f"lacks {name_some(missing)}, which its grader always writes"
    return "has unknown coverage" if coverage_unknown(record) else "has unknown base coverage"


def port_refusals(record: Mapping[str, Any]) -> tuple[int, int, int]:
    """``(by the port, by one side, by both)``: distinct refused inputs of passing cells."""
    return _with_base_refusals(own_counts(record), record)


def _with_base_refusals(
    own: Mapping[str, Any] | None, record: Mapping[str, Any]
) -> tuple[int, int, int]:
    own = own or {}
    base = _chained_base(record)
    return (
        int(own.get("port_refusals") or 0) + int(base.get("port_refusals") or 0),
        int(own.get("one_side_refusals") or 0) + int(base.get("one_side_refusals") or 0),
        int(own.get("both_refusals") or 0) + int(base.get("both_refusals") or 0),
    )


def relaxed_gates(counts: Mapping[str, Any] | None, record: Mapping[str, Any]) -> list[str]:
    """Gates graded weaker than bathos ships them, here or in a chained base."""
    found: set[str] = set()
    for source in (counts or {}, _chained_base(record)):
        found.update(str(g) for g in source.get("relaxed_gates") or ())
    return sorted(found)


def _counted_noun(count: int, unit: str) -> str:
    """``2`` for cells (the owner's form), ``2 inputs`` for anything else."""
    return f"{count} {unit}{'' if count == 1 else 's'}" if unit else str(count)


def headline_qualifier(record: Mapping[str, Any], *, dual: Mapping[str, Any] | None = None) -> str:
    """The text that follows ``PASSES`` for *record*, such as ``" (PARTIAL: 1 not run)"``.

    Empty when nothing is missing. With *dual*, the text is for the dual display: graded under
    another declaration, so it has its own clauses and stored counts, over the same base. The
    record's cells never stand in for them: a cell the amendment removed is not among them.
    """
    if dual is None:
        graded, counts = record, own_counts(record)
    else:
        graded, counts = dual, dual.get("headline_counts")
    inputs = int((counts or {}).get("inputs_not_run") or 0)
    own: list[str] = []
    for count, unit in ((cells_not_run(graded), ""), (inputs, "input")):
        if count:
            own.append(f"{_counted_noun(count, unit)} not run")
    missing = missing_keys(record)
    unknown: list[str] = [] if missing or counts is not None else ["coverage unknown: regrade"]
    for link in base_gaps(record):
        name = f" {link['record_id']}" if link.get("record_id") else ""
        if link.get("unknown"):
            how = "restore its base result, then regrade" if link.get("absent") else "regrade"
            unknown.append(f"base{name} coverage unknown: {how}")
        for key, unit in (("not_run", ""), ("inputs_not_run", "input")):
            count = int(link.get(key) or 0)
            if count:
                own.append(f"{_counted_noun(count, unit)} not run in base{name}")
    parts: list[str] = [f"PARTIAL: {', '.join(own)}"] if own else []
    parts += unknown
    for count, who in zip(
        _with_base_refusals(counts, record), ("the port", "one side", "both"), strict=True
    ):
        if count:
            noun = "input" if count == 1 else "inputs"
            parts.append(f"{count} {noun} refused by {who}")
    if missing:
        parts.append(f"lacks {name_some(missing)}, which its grader always writes: regrade")
    if weak := relaxed_gates(counts, record):
        named = ", ".join(weak) if len(weak) <= 3 else f"{len(weak)} gates"
        parts.append(f"weaker gate stages than shipped: {named}")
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


def control_suffix(parity: Any) -> str:
    """What follows the headline of a control record, given its ``[parity]`` table, else ``""``."""
    is_control = isinstance(parity, Mapping) and parity.get("control") is True
    return " · control record: gives no claim support" if is_control else ""


_NO_CODE_KEY = (
    "the evidence does not identify the code of the port's package. One cause: cc.call was given "
    "a function that is defined in the run script itself. Pass a function of a module that the "
    "script imports, commit it, and run the cell again"
)
_CELL_FLAG_TEXT = {
    "shape_mismatch": (
        "an output of the port has another shape than the reference's, whatever the metric says; "
        "correct the port, or if the shape differs on purpose, name the output and the reason in "
        "shape_exceptions of the use, or of its fallback_use if the cell was graded under that"
    ),
    "code_key_absent": _NO_CODE_KEY,
    "code_key_script_scope": _NO_CODE_KEY,
    "tier_shortfall": (
        "the evidence does not record input_shapes within the registry's bounds for this "
        "data_tier, or the registry has no bounded axis for it; record shapes within the bounds "
        "and run the cell again"
    ),
    "declared_weights_not_used": (
        "the evidence names weights other than [implementation.weights] declares; the "
        "'cannot establish' lines name both"
    ),
    "dump_read_unclear": (
        "the port's call read a file of the sealed dump that holds both the reference's values and "
        "other arrays, such as inputs; the 'cannot establish' line for the cell names the file; "
        "pass the inputs to the port, or store them in a file of their own, and run the cell again"
    ),
    "runtime_partial": (
        "the evidence does not record the state of a framework that [environment] frameworks "
        "declares for that side; pass it to compared_call(frameworks=[...]) in a script. "
        "parity-run records it for numpy only, from 0.1.1 and with a python_callable adapter; "
        "otherwise declare no framework for that side. Then run the cell again"
    ),
    "own_path_not_shown": (
        "the port's call used the reference's code or stored values, or the g24_dispatch witness "
        "that you wrote is malformed or says that the port's code did not run; for the former, the "
        "'cannot establish' line for the cell gives the reason and what to do"
    ),
}


def cell_problem_text(cell: Mapping[str, Any]) -> str:
    """The flags of a cell, with what they mean, and its metric's reason; ``""`` if neither."""
    why = [
        f"{flag}: {_CELL_FLAG_TEXT[flag]}" if flag in _CELL_FLAG_TEXT else str(flag)
        for flag in cell.get("flags") or ()
    ]
    if detail := (cell.get("metric_values") or {}).get("reason"):
        why.append(str(detail))
    return "; ".join([*why, *form_problem_texts(cell)])


def undetermined_commit_note(instrumentation: str) -> str:
    """Why a result names no implementation commit although its declaration names one."""
    if instrumentation == "black_box":
        return (
            "The implementation commit is undetermined because the record is black_box: the "
            "commit of the run script's checkout need not be the code behind the box. Only a "
            "commit that a parity-run bundle states is used."
        )
    return (
        "The implementation commit is undetermined because a counted run has no usable git "
        "state, or no run is counted."
    )
