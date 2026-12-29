"""The keys a grader always writes, and the one check that a result still has them.

A key that a newer grader added is absent from an older result, and that is honest. The same key
absent from a result of a grader that always writes it means the file was edited, or written by an
unfinished build. Only the recorded ``grader_version`` tells the two apart, so every reader asks
here: ``--verify``, and everything that prints a headline.

Keys that depend on the evidence (the pinned files, the inputs held) are not listed: ``--verify``
grades again and compares the bytes, which finds any of them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from packaging.version import InvalidVersion, Version

RESULT_SCHEMA = "parity_result.v1"
REPORT_SCHEMA = "parity_report.v1"

#: Dotted path -> the first grader version that always writes it. A path below an optional table
#: (the dual display, a chained base) counts only where that table is present.
ALWAYS_WRITTEN: dict[str, str] = {
    **dict.fromkeys(
        (
            "amendments",
            "bundle_sha256",
            "cell_counts",
            "cells",
            "checks_admissibility",
            "clauses",
            "components",
            "consistency_flags",
            "dirty_evidence_run_ids",
            "dual_display_result",
            "evidence_runs",
            "first_divergence",
            "gates",
            "grade_inputs",
            "has_dirty_evidence_run",
            "ledger_entry_id",
            "parity_store",
            "precedents",
            "prior_records_on_pair",
            "probe_contract_version",
            "record_id",
            "record_sha256",
            "results_seen",
            "schema_version",
            "standard_version",
            "supplementary",
            "grade_inputs.as_of",
            "grade_inputs.cell_runs",
            "grade_inputs.comparison_backend",
            "grade_inputs.drift_result_sha256",
            "grade_inputs.drift_run_id",
            "grade_inputs.evidence_run_ids_filter",
            "grade_inputs.gate_stages",
            "grade_inputs.judgement_high_water_mark",
            "grade_inputs.ledger_high_water_mark",
            "grade_inputs.overlay_hooks",
            "grade_inputs.parity_store",
            "grade_inputs.partially_applied",
            "grade_inputs.proving_result_sha256",
            "grade_inputs.proving_run_id",
            "grade_inputs.target_revisions",
        ),
        "0.24.0",
    ),
    "headline_counts": "0.24.1rc1",
    "dual_display_result.headline_counts": "0.24.1rc1",
    "grade_inputs.implementation_revision": "0.24.1rc1",
    "grade_inputs.same_agent_rule": "0.24.1rc1",
    "grade_inputs.own_path_rule": "0.24.1rc2",
}
#: What a report copies from its result, by the same versions.
_IN_A_REPORT = ("headline_counts", "dual_display_result.headline_counts")


def _writes(version: Any, since: str) -> bool:
    """Whether grader *version* always writes a key added in *since*; an unreadable one does."""
    try:
        return Version(str(version)) >= Version(since)
    except InvalidVersion:
        return True


def _absent(record: Mapping[str, Any], path: str) -> bool:
    *parents, key = path.split(".")
    table: Any = record
    for name in parents:
        table = table.get(name)
        if not isinstance(table, Mapping):
            return False  # an absent table is named itself, or is optional
    return key not in table


def missing_keys(record: Mapping[str, Any], *, by_this_grader: bool = False) -> list[str]:
    """The keys that the grader named in *record* always writes and *record* does not have.

    *record* is a result or a report. Anything else, such as one part of them, has none.
    ``--verify`` accepts only the running version, so it passes *by_this_grader* and asks for
    every key.
    """
    if record.get("schema_version") == REPORT_SCHEMA:
        generator = record.get("generator")  # names the grader of the result
        version = generator.get("version") if isinstance(generator, Mapping) else None
        paths: Any = _IN_A_REPORT
    elif record.get("schema_version") == RESULT_SCHEMA or "grade_inputs" in record:
        version, paths = record.get("grader_version"), ALWAYS_WRITTEN
    else:
        return []
    return [
        p
        for p in paths
        if _absent(record, p) and (by_this_grader or _writes(version, ALWAYS_WRITTEN[p]))
    ]


def name_some(missing: list[str]) -> str:
    """``a, b and 3 more``: at most three of *missing*."""
    more = len(missing) - 3
    return ", ".join(missing[:3]) + (f" and {more} more" if more > 0 else "")
