+++
id = "PREREG-008"
title = "Scope premises must declare provenance and pass sensitivity checks before confirmatory claims"
severity = "warning"
source_check = "check_scope_premises"
tags = ["prereg", "premises", "provenance", "sensitivity"]
see_also = ["PREREG-007", "STAT-006"]
+++

Every scope exclusion or regime restriction in a script sidecar (`[[premises]]` / `[premises.<id>]`,
or `[excluded_levels]` backed by `[[premises]]`) must explicitly record who decided it
(`decided_by`), why (`reason`), what it implies (`consequence`), and whether a sensitivity check
was executed (`sensitivity_check`).

- `decided_by = "owner_ruling"` requires an explicit verbatim `quote` and ISO-8601 `date`
  (`YYYY-MM-DD`). Those fields are disallowed on `agent_default`, `inherited`, and `unverified`
  entries so non-owner defaults cannot masquerade as owner rulings.
- An `owner_ruling` declaring `assumes_premises` on a non-owner premise resolves as
  `conditional_owner_ruling`, never promoting the underlying premise.
- Confirmatory gates (`bth claim register`, `run_union_gate`, and `bth campaign conclude` in
  `confirmation`/`sequential` mode) fail closed whenever any active or inherited effective premise
  (or unbacked `[excluded_levels]`) lacks a passing same-project completed `sensitivity_check` run
  unless an unconditional `owner_ruling` applies.

**What to do.** Declare `[[premises]]` in per-script `<stem>.bth.toml` sidecars (never in
project-root `[project]` `.bth.toml` or artifact files), run a sensitivity check for non-owner
assumptions, and verify with `bth validate-sidecar`, `bth lint`, and `bth check --check-premises`.
