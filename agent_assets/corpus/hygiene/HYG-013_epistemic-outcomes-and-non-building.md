+++
id = "HYG-013"
title = "Epistemic outcomes require structured metadata and downstream non-building"
severity = "error"
source_check = "check_epistemic_outcomes"
tags = ["hygiene", "epistemic", "abstain", "stop", "non-building"]
see_also = ["HYG-014", "DSGN-011", "HYG-011"]
+++

The three bathos-exclusive epistemic outcome labels — `undecidable_with_this_data`,
`escalated`, and `stopped_no_decision_change` — record trajectory dispositions rather than
verdicts. User sidecars must never declare them under `[outcomes.*]`, and emitting or
recording them fails closed without concrete structural metadata:

- **`undecidable_with_this_data`**: requires concrete `deciding_check` and quantified
  `deciding_check_cost` (`{estimate > 0, unit}` or numeric string + unit), rejecting
  placeholders or generic hedges (`"more data"`, `"check more data"`, `"low"`, `cost=0`).
- **`escalated`**: requires an existing valid `open` packet `.bth/escalations/<id>.toml`.
- **`stopped_no_decision_change`**: requires `[stop_basis]` with concrete `decision`,
  non-empty `remaining_options`, and mechanistic `why_unchanged`.

Downstream runs (`bth run`, `bth submit`), claims (`bth claim register`/`validate`), and
substantive campaign conclusions inside an unresolved blocker's `blocked_scope` are
refused until a scope-linked `--deciding-check-for` run discharges `undecidable_with_this_data`,
a human chair resolves the escalation packet, or the hypothesis/sidecar changes on a stopped line.

**What to do.** Run `bth outcome blockers` to inspect active blockers, run
`bth run --deciding-check-for <run_id> ...` for the missing discriminating check, or
revise the sidecar hypothesis before resuming.
