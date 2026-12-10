+++
id = "PREREG-014"
title = "Reference planned_* schema columns instead of bare integer literals in outcomes"
severity = "error"
source_check = "check_outcome_plan_literals"
tags = ["prereg", "outcomes", "sql", "campaigns"]
see_also = ["PREREG-001", "PREREG-007"]
+++

When `[result_schema]` declares `planned_*` columns (such as `planned_units`, `planned_units_min`,
or `planned_units_max` emitted from a planner-written `plan.json` bound via `inputs_sha256`),
hardcoding a bare integer cell count in `[outcomes]` (for example `units_checked == 72`) silently
drifts out of sync whenever the campaign plan refines or expands.

**What to do.** Compare `units_checked` (and any other plan-tracked counter) against the declared
`planned_*` schema column (or column-derived arithmetic such as `2 * planned_units`) instead of a
hardcoded positive integer literal, keeping zero-emptiness guards (`units_checked > 0`) as needed.
