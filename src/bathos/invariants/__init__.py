"""Structural-invariant audit package folded in from redsox (WP26).

Provides:
- WP02 hash-chained findings ledger (:class:`FindingsLedger`, :func:`emit_findings`)
- Hypothesis-to-verdict mapping (:func:`map_hypothesis_to_verdict`) where passing
  static checks always map to ``UNASSERTED`` (``unasserted``), never ``pass``
- Seam x invariant coverage matrix (:func:`build_matrix`, :func:`write_coverage`)
- Known-negative admissibility (:func:`evaluate_invariant_admissibility`)
- U1-U4 invariant checkers as ``bathos.invariants`` plugins; U5 retired in favor of
  :mod:`bathos.registry` (WP10a).
"""

from __future__ import annotations

from bathos.invariants.admissibility import (
    STATUS_ADMISSIBLE,
    STATUS_INADMISSIBLE,
    InvariantAdmissibilityResult,
    evaluate_invariant_admissibility,
)
from bathos.invariants.checkers import (
    CategoricalInvariantPlugin,
    ProvenanceInvariantPlugin,
    ReachabilityInvariantPlugin,
    ReconstructabilityInvariantPlugin,
    check_categorical,
    check_duplication_candidates,
    check_provenance,
    check_reachability,
    check_reconstructability,
    check_u1,
    check_u2,
    check_u3,
    check_u4,
    run_categorical_admissibility,
    run_provenance_admissibility,
    run_reachability_admissibility,
    run_reconstructability_admissibility,
    run_u1_admit,
    scan_module_for_declaration,
)
from bathos.invariants.config import InvariantsConfig, RedsoxConfig, load_config
from bathos.invariants.findings import FindingsLedger, emit_findings
from bathos.invariants.guard import (
    FORBIDDEN_PROJECT_TOKENS,
    SiblingParityLeakRefusal,
    check_source_portability,
    enforce_no_sibling_parity_leak,
)
from bathos.invariants.matrix import build_matrix, write_coverage
from bathos.invariants.plugins import (
    BUILTIN_PLUGINS,
    ENTRY_POINT_GROUP,
    RETIRED_INVARIANTS,
    InvariantPlugin,
    list_invariant_plugins,
    load_invariant_plugin,
)
from bathos.invariants.seams import SeamExplosionError, SeamExplosionReport, derive_seams
from bathos.invariants.verdict import (
    ALLOWED_VERDICTS,
    VERDICT_ASSERTED_FAIL,
    VERDICT_NA,
    VERDICT_PENDING_NEXT_ROUND,
    VERDICT_UNASSERTED,
    map_hypothesis_to_verdict,
    normalize_verdict_label,
)

__all__ = [
    "ALLOWED_VERDICTS",
    "BUILTIN_PLUGINS",
    "ENTRY_POINT_GROUP",
    "FORBIDDEN_PROJECT_TOKENS",
    "RETIRED_INVARIANTS",
    "STATUS_ADMISSIBLE",
    "STATUS_INADMISSIBLE",
    "VERDICT_ASSERTED_FAIL",
    "VERDICT_NA",
    "VERDICT_PENDING_NEXT_ROUND",
    "VERDICT_UNASSERTED",
    "CategoricalInvariantPlugin",
    "FindingsLedger",
    "InvariantAdmissibilityResult",
    "InvariantPlugin",
    "InvariantsConfig",
    "ProvenanceInvariantPlugin",
    "ReachabilityInvariantPlugin",
    "ReconstructabilityInvariantPlugin",
    "RedsoxConfig",
    "SeamExplosionError",
    "SeamExplosionReport",
    "SiblingParityLeakRefusal",
    "build_matrix",
    "check_categorical",
    "check_duplication_candidates",
    "check_provenance",
    "check_reachability",
    "check_reconstructability",
    "check_source_portability",
    "check_u1",
    "check_u2",
    "check_u3",
    "check_u4",
    "derive_seams",
    "emit_findings",
    "enforce_no_sibling_parity_leak",
    "evaluate_invariant_admissibility",
    "list_invariant_plugins",
    "load_config",
    "load_invariant_plugin",
    "map_hypothesis_to_verdict",
    "normalize_verdict_label",
    "run_categorical_admissibility",
    "run_provenance_admissibility",
    "run_reachability_admissibility",
    "run_reconstructability_admissibility",
    "run_u1_admit",
    "scan_module_for_declaration",
    "write_coverage",
]
