"""U3: Artifact reconstructability invariant checker plugin."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import cisternal

from bathos.invariants.admissibility import (
    InvariantAdmissibilityResult,
    evaluate_invariant_admissibility,
)


@cisternal.tool(registry="bathos.invariants", name="check_reconstructability")
def check_reconstructability(
    to_dict: Callable[[Any], dict],
    from_dict: Callable[[dict], Any],
    fixture: Any,
) -> dict[str, Any]:
    """Assert round-trip serialization preserves representation and object equality."""
    with cisternal.span("bathos.invariants.check_reconstructability"):
        try:
            serialized = to_dict(fixture)
            reconstructed = from_dict(serialized)
            reserialized = to_dict(reconstructed)

            fidelity = serialized == reserialized
            obj_equality = fixture == reconstructed if hasattr(fixture, "__eq__") else fidelity

            passed = fidelity and obj_equality
            res = {
                "verdict": "RECONSTRUCTABILITY-HYPOTHESIS-PASS"
                if passed
                else "RECONSTRUCTABILITY-HYPOTHESIS-FAIL",
                "fidelity": passed,
                "object_equality": obj_equality,
            }
            cisternal.emit_event(
                "bathos.invariants.reconstructability_evaluated",
                verdict=res["verdict"],
                fidelity=fidelity,
            )
            return res
        except Exception as e:
            res = {
                "verdict": "RECONSTRUCTABILITY-HYPOTHESIS-FAIL",
                "error": str(e),
            }
            cisternal.emit_event(
                "bathos.invariants.reconstructability_evaluated",
                verdict=res["verdict"],
                error=str(e),
            )
            return res


def run_reconstructability_admissibility() -> InvariantAdmissibilityResult:
    """Run separating-pair admissibility for U3 artifact reconstructability."""
    return evaluate_invariant_admissibility(
        "reconstructability",
        lambda pair: check_reconstructability(pair[0], pair[1], pair[2]),
        positive_input=(lambda x: {"val": x}, lambda d: d["val"], "fixture"),
        negative_input=(lambda x: {"val": x}, lambda _d: "corrupted", "fixture"),
    )


@dataclass(frozen=True)
class ReconstructabilityInvariantPlugin:
    """U3 plugin: artifact reconstructability."""

    id: str = "U3"
    name: str = "reconstructability"
    description: str = "Assert serialize/deserialize round-trip fidelity on target artifacts."

    def check(
        self,
        to_dict: Callable[[Any], dict],
        from_dict: Callable[[dict], Any],
        fixture: Any,
    ) -> dict[str, Any]:
        """Run U3 reconstructability check."""
        return check_reconstructability(to_dict, from_dict, fixture)

    def admissibility(self) -> InvariantAdmissibilityResult:
        """Run U3 separating-pair admissibility check."""
        return run_reconstructability_admissibility()
