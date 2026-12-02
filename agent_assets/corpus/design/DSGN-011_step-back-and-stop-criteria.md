+++
id = "DSGN-011"
title = "Stop, step back, or escalate when runs repeat without changing the decision or hypothesis"
severity = "warning"
applies_when = "has_sidecar = true"
source_check = "check_stepback_drift"
tags = ["design", "stepback", "stop-criteria", "s3", "s8"]
see_also = ["HYG-013", "HYG-014", "HYG-007", "DSGN-001"]
+++

Continuing to launch runs when consecutive outcomes never alter the decision
(`evaluate_no_decision_change`), when the same hypothesis/sidecar grinds past run or
spend limits without revision (`evaluate_grind_no_hypothesis`), when target metrics or
outcome thresholds are edited mid-campaign (`evaluate_threshold_edit`), or when array
jobs jump >=4x without clean smaller-scale pilots (`evaluate_scale_up`) wastes compute
and invites goalpost drift.

**What to do.** Inspect `bth stepback brief <campaign_id>` or `bth outcome blockers`,
either design a discriminating `--deciding-check-for` run, open an escalation packet via
`bth escalate create`, or conclude/stop with `stopped_no_decision_change` and explicit
`stop_basis`.
