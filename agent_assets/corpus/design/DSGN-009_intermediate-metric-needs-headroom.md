+++
id = "DSGN-009"
title = "Intermediate-metric screens require an end-metric headroom anchor"
severity = "warning"
applies_when = "has_intermediate_metric AND NOT has_headroom_anchor"
source_check = "check_direction_checks"
tags = ["design", "direction", "headroom"]
see_also = ["DSGN-005", "DSGN-010"]
+++

Optimizing a proxy or intermediate metric (`[direction].metric_role = "intermediate"`) without
measuring oracle-vs-baseline headroom on the downstream end metric (`end_metric`) risks
improving numbers that cannot move the real objective.

Every intermediate-metric screen must declare a distinct `end_metric` and either link a
completed, non-hidden `headroom_run_id` recording `end_metric` with oracle-vs-baseline
provenance, or record an explicit non-placeholder `headroom_waiver` and human
`headroom_waiver_owner`. Waived screens still count toward the `N`-campaign step-back gate.

**What to do.** Run the oracle-vs-baseline headroom check on `end_metric` and set
`[direction].headroom_run_id` before running further screens on the intermediate metric.
