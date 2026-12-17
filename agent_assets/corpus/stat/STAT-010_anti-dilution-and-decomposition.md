+++
id = "STAT-010"
title = "Composite sidecars require anti-dilution tracking and orthogonal decomposition"
severity = "warning"
source_check = "check_anti_dilution_and_decomposition"
tags = ["statistics", "dilution", "decomposition", "factors"]
see_also = ["STAT-005", "STAT-006"]
+++

When a sidecar declares multiple `[factors.declared_levels]` axes or multiple
`[breakdown.aggregates]` metrics, passing composite aggregates can mask diluted unit
coverage (`n_units_informative / n_units < 0.5`) or degenerate sub-components.

**What to do.** Emit `n_units` and `n_units_informative` (or structured `per_<factor>` /
`per_component` breakdowns) at runtime, and isolate orthogonal axes via
`[experiment].claim_isolates` or `per_<factor>` outputs rather than collapsing distinct
code seams into a single undifferentiated pass threshold.
