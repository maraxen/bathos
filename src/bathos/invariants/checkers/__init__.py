"""Built-in structural-invariant checkers (U1-U4) and duplication discovery.

U5 (``superset``) is retired in favor of the WP10a knob & axis registry
(:mod:`bathos.registry`).
"""

from __future__ import annotations

from bathos.invariants.checkers.categorical import (
    DEFAULT_ALPHABET_REGEX,
    DEFAULT_CONVERSION_REGEX,
    DEFAULT_DOCSTRING_HINTS,
    CategoricalInvariantPlugin,
    check_categorical,
    run_categorical_admissibility,
    scan_module_for_declaration,
)
from bathos.invariants.checkers.duplication import SCHEMA_VERSION, check_duplication_candidates
from bathos.invariants.checkers.provenance import (
    DEFAULT_PROVENANCE_TOKENS,
    ProvenanceInvariantPlugin,
    check_provenance,
    run_provenance_admissibility,
)
from bathos.invariants.checkers.reachability import (
    ReachabilityInvariantPlugin,
    check_reachability,
    run_reachability_admissibility,
)
from bathos.invariants.checkers.reconstructability import (
    ReconstructabilityInvariantPlugin,
    check_reconstructability,
    run_reconstructability_admissibility,
)

check_u1 = check_reachability
run_u1_admit = run_reachability_admissibility
check_u2 = check_provenance
check_u3 = check_reconstructability
check_u4 = check_categorical

__all__ = [
    "DEFAULT_ALPHABET_REGEX",
    "DEFAULT_CONVERSION_REGEX",
    "DEFAULT_DOCSTRING_HINTS",
    "DEFAULT_PROVENANCE_TOKENS",
    "SCHEMA_VERSION",
    "CategoricalInvariantPlugin",
    "ProvenanceInvariantPlugin",
    "ReachabilityInvariantPlugin",
    "ReconstructabilityInvariantPlugin",
    "check_categorical",
    "check_duplication_candidates",
    "check_provenance",
    "check_reachability",
    "check_reconstructability",
    "check_u1",
    "check_u2",
    "check_u3",
    "check_u4",
    "run_categorical_admissibility",
    "run_provenance_admissibility",
    "run_reachability_admissibility",
    "run_reconstructability_admissibility",
    "run_u1_admit",
    "scan_module_for_declaration",
]
