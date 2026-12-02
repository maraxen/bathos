+++
id = "HYG-014"
title = "Escalation packets require concrete options, anti-decoy scope, and human chair resolution"
severity = "error"
source_check = "check_escalation_packets"
tags = ["hygiene", "escalation", "human-chair", "blocked-scope"]
see_also = ["HYG-013", "HYG-007", "DSGN-011"]
+++

When a research line reaches an impasse requiring human or chair decision, an escalation
packet must be recorded under `.bth/escalations/<id>.toml` (`schema_version = "1.0"`) with:

- A concrete `decision_question`, non-empty `what_was_tried`, and `evidence_paths`
- At least two concrete `[[options]]` with matching quantified `[cost_per_option]` entries
- A valid `recommendation` and evidence-backed `recommendation_basis`
- A non-placeholder `[blocked_scope]` declaring affected selectors (`campaigns`, `stems`,
  `claims`, `hypotheses`, `run_ids`, `paths`)

While `status = "open"`, `effective_blocked_scope` always auto-unions the packet's own
`campaign_id`, `run_ids`, and linked `escalated` stems so decoy selectors cannot bypass
the hold. Resolution (`open -> resolved`) is strictly human/chair-only via interactive CLI
`bth escalate resolve` and is unconditionally refused over MCP and autonomous agent sessions.

**What to do.** Create or repair packets with `bth escalate create` / `bth escalate validate`,
and ask the human chair to resolve open packets via `bth escalate resolve <packet_id>`.
