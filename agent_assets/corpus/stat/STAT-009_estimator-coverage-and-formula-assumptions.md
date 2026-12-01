+++
id = "STAT-009"
title = "Validate estimates by coverage, tests by power, and probe stated formula assumptions"
severity = "warning"
applies_when = "n_unverified_assumptions > 0"
source_check = "check_estimand_nulls_assumptions"
tags = ["statistics", "coverage", "power", "assumptions", "validation"]
see_also = ["PREREG-011", "STAT-007"]
+++

*Validate estimates by coverage, tests by power. A formula's stated assumption is an unverified
assumption until probed on your data.*

- **P5 (Coverage & power validation)**: Confirmatory interval estimands (`[estimand].form =
  "interval"` or `[result_schema_meta.<col>].uncertainty_kind`) require a catalog-backed
  `coverage_run` (`coverage_run_type = "coverage_validation"`, `n_replicates >= 20`, empirical
  coverage within tolerance of nominal, non-hidden and non-drifted) — `[estimand].coverage_waiver`
  is forbidden on confirmatory sidecars and `bth gate stamp` alone is insufficient. Confirmatory
  `[[nulls]]` with `role = "significance"` require a verified `power_run` or non-placeholder
  `power_basis`.
- **P6 (`[[assumptions]]` ledger)**: Every declared assumption must record `claim`, `source`
  (`file:line` or doc reference), and `status` (`"verified"` with a valid `probe`, or
  `"unverified"`). Confirmatory gates fail closed on unverified assumptions lacking an explicit,
  non-placeholder `waiver`, and unverified sidecar assumptions cannot be laundered as `"tested"`
  in `claim.bth.toml`.

**What to do.** Probe unverified formula assumptions on empirical or synthetic validation data
and link the passing `probe` / `coverage_run` / `power_run` in the sidecar, or record an
explicit `waiver` rationale surfaced in campaign review.
