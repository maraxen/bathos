+++
id = "DSGN-012"
title = "Track continuous margin burn alongside optimization gains"
severity = "warning"
applies_when = "sidecar_kind = 'benchmark' AND has_benchmark_bounds AND NOT has_ratchet"
source_check = "check_ratchet_checks"
tags = ["design", "benchmark", "ratchet", "headroom"]
see_also = ["DSGN-005", "DSGN-007", "DSGN-009", "STAT-005"]
+++

Binary pass/fail bounds hide accuracy-for-speed trades until the limit cliff is hit: an
optimization run can improve throughput while burning substantial invariant/error headroom
(e.g., moving from 41% to 61% or 89% of a force or drift ceiling) while still appearing to pass.

Declare a `[ratchet]` block with a pinned `baseline_ref` (or `[benchmark].baseline_ref`),
`objective`, and `[ratchet.gates.*]` (or `[breakdown.aggregates.*]` bounds) so bathos tracks
continuous fractional margin utilization $u_g(x)$, limit-span burn $\Delta u_g$, and Pareto
objective-vs-burn trade-offs across runs and campaigns.

**What to do.** Add `[ratchet]` with `max_margin_burn_warn`, `max_margin_burn_gate`, and
`max_utilization_warn`, link a completed non-hidden `baseline_ref`, and justify or remediate any
headroom burn before concluding confirmatory campaigns.
