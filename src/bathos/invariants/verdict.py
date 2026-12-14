"""Hypothesis-to-Verdict mapping for structural invariants (WP26).

Static checks that pass NEVER map to ``pass`` or ``ASSERTED-PASS`` — they map to
``UNASSERTED`` (``unasserted``) with ``status="HYPOTHESIS-PASS"`` so static checks
cannot launder dynamic runtime proof.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import cisternal

VERDICT_ASSERTED_FAIL = "ASSERTED-FAIL"
VERDICT_UNASSERTED = "UNASSERTED"
VERDICT_PENDING_NEXT_ROUND = "PENDING-NEXT-ROUND"
VERDICT_NA = "N/A-with-reason"

# Kept in ALLOWED_VERDICTS for schema compatibility; static checks never emit ASSERTED-PASS.
ALLOWED_VERDICTS = {
    "ASSERTED-PASS",
    VERDICT_ASSERTED_FAIL,
    VERDICT_UNASSERTED,
    VERDICT_PENDING_NEXT_ROUND,
    VERDICT_NA,
}


def normalize_verdict_label(verdict: str) -> str:
    """Return canonical lowercase verdict label (e.g. ``'UNASSERTED'`` -> ``'unasserted'``)."""
    return str(verdict).strip().lower()


def map_hypothesis_to_verdict(
    checker_output: Mapping[str, Any],
    countersigned_na: bool = False,
    na_reason: str | None = None,
) -> dict[str, Any]:
    """Translate a checker hypothesis result into a coverage matrix cell dict.

    - Explicit failures (``FAIL``) map to ``ASSERTED-FAIL``.
    - Passing static checks (``PASS`` / ``pass`` / ``OK``) map to ``UNASSERTED``
      (``unasserted``), NEVER ``pass`` or ``ASSERTED-PASS``.
    - Inadmissible checkers (``admitted=False`` or ``status == 'inadmissible'``)
      map to ``UNASSERTED`` with ``reason="ADMISSIBILITY_FAILED"``.
    """
    raw = dict(checker_output)
    raw_verdict = str(raw.get("verdict", ""))
    upper_verdict = raw_verdict.strip().upper()
    admitted = bool(raw.get("admitted", True)) and raw.get("status") != "inadmissible"

    if countersigned_na:
        cisternal.emit_event("bathos.invariants.verdict_countersigned_na", reason=na_reason)
        return {
            "verdict": VERDICT_NA,
            "reason": na_reason or "Explicitly countersigned non-applicable",
            "raw": raw,
        }

    if not admitted:
        cisternal.emit_event(
            "bathos.invariants.verdict_admissibility_failed", raw_verdict=raw_verdict
        )
        return {
            "verdict": VERDICT_UNASSERTED,
            "reason": "ADMISSIBILITY_FAILED",
            "admissibility": "inadmissible",
            "raw": raw,
        }

    if "FAIL" in upper_verdict:
        return {
            "verdict": VERDICT_ASSERTED_FAIL,
            "details": raw,
        }

    if "PASS" in upper_verdict or upper_verdict == "OK":
        cisternal.emit_event(
            "bathos.invariants.static_hypothesis_demoted_to_unasserted",
            raw_verdict=raw_verdict,
        )
        return {
            "verdict": VERDICT_UNASSERTED,
            "status": "HYPOTHESIS-PASS",
            "details": raw,
        }

    if raw.get("unavailable", False) or upper_verdict == "UNAVAILABLE":
        cisternal.emit_event("bathos.invariants.surface_unavailable", details=raw)
        return {
            "verdict": VERDICT_UNASSERTED,
            "reason": "SURFACE_UNAVAILABLE",
            "details": raw,
        }

    cisternal.emit_event("bathos.invariants.unrecognized_hypothesis_state", raw_verdict=raw_verdict)
    return {
        "verdict": VERDICT_UNASSERTED,
        "reason": "UNRECOGNIZED_HYPOTHESIS_STATE",
        "details": raw,
    }
