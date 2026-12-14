"""Known-negative admissibility evaluation for structural-invariant checkers (WP26)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import cisternal

STATUS_ADMISSIBLE = "admissible"
STATUS_INADMISSIBLE = "inadmissible"


@dataclass(frozen=True)
class InvariantAdmissibilityResult:
    """Outcome of a separating-pair (known-positive vs known-negative) admissibility check."""

    checker: str
    admitted: bool
    status: str
    reason: str
    known_positive: dict[str, Any] = field(default_factory=dict)
    known_negative: dict[str, Any] = field(default_factory=dict)
    n_crashed: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize admissibility result into a JSON-compatible dictionary."""
        return {
            "checker": self.checker,
            "admitted": self.admitted,
            "status": self.status,
            "reason": self.reason,
            "known_positive": dict(self.known_positive),
            "known_negative": dict(self.known_negative),
            "n_crashed": self.n_crashed,
        }


def _run_arm(check_fn: Callable[[Any], Mapping[str, Any]], arg: Any) -> tuple[dict[str, Any], bool]:
    try:
        out = dict(check_fn(arg))
    except Exception as exc:  # noqa: BLE001 -- crash is recorded, never treated as detection
        return {"verdict": "CRASH", "error": f"{type(exc).__name__}: {exc}"}, True
    return out, False


def evaluate_invariant_admissibility(
    checker_name: str,
    check_fn: Callable[[Any], Mapping[str, Any]],
    *,
    positive_input: Any,
    negative_input: Any,
) -> InvariantAdmissibilityResult:
    """Evaluate separating-pair admissibility for an invariant checker.

    A checker is ``admissible`` iff:
    1. Neither arm crashes (``n_crashed == 0``),
    2. The known-positive arm passes (``PASS`` and not ``FAIL``), AND
    3. The known-negative arm is flagged (``FAIL`` in verdict).

    Any checker whose known-negative is not flagged (or crashes) is ``inadmissible``.
    """
    kp_out, kp_crashed = _run_arm(check_fn, positive_input)
    kn_out, kn_crashed = _run_arm(check_fn, negative_input)
    n_crashed = int(kp_crashed) + int(kn_crashed)

    kp_verdict = str(kp_out.get("verdict", "")).upper()
    kn_verdict = str(kn_out.get("verdict", "")).upper()

    kp_passed = (not kp_crashed) and ("PASS" in kp_verdict) and ("FAIL" not in kp_verdict)
    kn_flagged = (not kn_crashed) and ("FAIL" in kn_verdict)

    if n_crashed > 0:
        admitted = False
        reason = "checker_crashed"
    elif not kp_passed:
        admitted = False
        reason = "known_positive_failed"
    elif not kn_flagged:
        admitted = False
        reason = "known_negative_not_flagged"
    else:
        admitted = True
        reason = "ok"

    status = STATUS_ADMISSIBLE if admitted else STATUS_INADMISSIBLE
    cisternal.emit_event(
        "bathos.invariants.admissibility_evaluated",
        checker=checker_name,
        admitted=admitted,
        status=status,
        reason=reason,
    )
    return InvariantAdmissibilityResult(
        checker=checker_name,
        admitted=admitted,
        status=status,
        reason=reason,
        known_positive=kp_out,
        known_negative=kn_out,
        n_crashed=n_crashed,
    )
