"""Plugin protocol and ``bathos.invariants`` entry-point loader (WP26).

U1-U4 checkers are loaded as ``bathos.invariants`` plugins; U5 (``superset``)
is retired in favor of the WP10a knob & axis registry (:mod:`bathos.registry`).
"""

from __future__ import annotations

import importlib.metadata
from typing import Any, Protocol, runtime_checkable

from bathos.invariants.admissibility import InvariantAdmissibilityResult

ENTRY_POINT_GROUP = "bathos.invariants"

BUILTIN_PLUGINS: dict[str, str] = {
    "reachability": "bathos.invariants.checkers.reachability:ReachabilityInvariantPlugin",
    "provenance": "bathos.invariants.checkers.provenance:ProvenanceInvariantPlugin",
    "reconstructability": (
        "bathos.invariants.checkers.reconstructability:ReconstructabilityInvariantPlugin"
    ),
    "categorical": "bathos.invariants.checkers.categorical:CategoricalInvariantPlugin",
}

PLUGIN_ALIASES: dict[str, str] = {
    "u1": "reachability",
    "u2": "provenance",
    "u3": "reconstructability",
    "u4": "categorical",
}

RETIRED_INVARIANTS: dict[str, str] = {
    "u5": "bathos.registry",
    "superset": "bathos.registry",
}


@runtime_checkable
class InvariantPlugin(Protocol):
    """Plugin contract for structural-invariant checkers (U1-U4)."""

    @property
    def id(self) -> str:
        """Short invariant identifier (e.g. ``'U1'``)."""
        ...

    @property
    def name(self) -> str:
        """Canonical invariant plugin name (e.g. ``'reachability'``)."""
        ...

    @property
    def description(self) -> str:
        """Human-readable summary of the structural invariant."""
        ...

    def check(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Run the static/structural invariant check and return a hypothesis result."""
        ...

    def admissibility(self, *args: Any, **kwargs: Any) -> InvariantAdmissibilityResult:
        """Run the separating-pair (KP/KN) admissibility check for this invariant."""
        ...


def _instantiate_plugin(loaded: Any) -> InvariantPlugin:
    instance = loaded() if isinstance(loaded, type) else loaded
    if not isinstance(instance, InvariantPlugin):
        raise TypeError(
            f"Loaded invariant plugin {loaded!r} does not satisfy InvariantPlugin protocol"
        )
    return instance


def list_invariant_plugins() -> dict[str, str]:
    """Return discovered ``bathos.invariants`` entry points mapping ``name -> value``.

    Retired U5 / ``superset`` names are excluded; U1-U4 built-ins are always present.
    """
    discovered: dict[str, str] = {}
    eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for ep in sorted(eps, key=lambda item: item.name):
        if ep.name.lower() in RETIRED_INVARIANTS:
            continue
        discovered[ep.name] = ep.value
    for name, target in BUILTIN_PLUGINS.items():
        discovered.setdefault(name, target)
    return discovered


def load_invariant_plugin(name: str) -> InvariantPlugin:
    """Load and instantiate a registered :class:`InvariantPlugin` by *name* or alias (U1-U4)."""
    normalized = name.strip().lower()
    if normalized in RETIRED_INVARIANTS:
        replacement = RETIRED_INVARIANTS[normalized]
        raise LookupError(
            f"Invariant {name!r} (U5) is retired in favor of the WP10a registry ({replacement}); "
            "use bathos.registry.ReferenceSurface / AliasEntry / run_registry_drift instead."
        )

    canonical = PLUGIN_ALIASES.get(normalized, name.strip())
    eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for ep in eps:
        if ep.name == canonical or ep.name.lower() == normalized:
            return _instantiate_plugin(ep.load())

    if canonical == "reachability":
        from bathos.invariants.checkers.reachability import ReachabilityInvariantPlugin

        return ReachabilityInvariantPlugin()
    if canonical == "provenance":
        from bathos.invariants.checkers.provenance import ProvenanceInvariantPlugin

        return ProvenanceInvariantPlugin()
    if canonical == "reconstructability":
        from bathos.invariants.checkers.reconstructability import ReconstructabilityInvariantPlugin

        return ReconstructabilityInvariantPlugin()
    if canonical == "categorical":
        from bathos.invariants.checkers.categorical import CategoricalInvariantPlugin

        return CategoricalInvariantPlugin()

    available = ", ".join(sorted(list_invariant_plugins())) or "<none>"
    raise LookupError(
        f"Unknown invariant plugin {name!r} in group {ENTRY_POINT_GROUP!r}; available: {available}"
    )
