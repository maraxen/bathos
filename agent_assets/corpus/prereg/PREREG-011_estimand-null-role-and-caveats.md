+++
id = "PREREG-011"
title = "Declare the scientific [estimand], genuine [[nulls]], and binding decision tables"
severity = "error"
applies_when = "has_estimand = false AND stage_name IN ('validation','ablation','production')"
source_check = "check_estimand_nulls_assumptions"
tags = ["prereg", "estimand", "null-hypothesis", "decision-table"]
see_also = ["STAT-009", "PREREG-001"]
+++

*A caveat with no enforcement power is a caveat that will be overrun.*

Confirmatory scripts must explicitly separate what is being estimated (`[estimand]`) from any
auxiliary null hypothesis (`[[nulls]]`) and commit to distinct actions before running:

- **P1 (`[estimand]`)**: State `quantity` in its final reported form (never a bare intermediate),
  `form` (`scalar | interval | ranking | functional`), and `reported_with` (mandatory for
  `interval`).
- **P2 (Prior check on significance nulls)**: A `[[nulls]]` entry with `role = "significance"`
  requires `prior_on_h0 >= 0.05`. Low-prior nulls must use `role = "calibration"`,
  `"bias_estimate"`, or `"mechanism_probe"`.
- **P3 (No decorative decision tables)**: A `significance` null requires `decision_table` with at
  least 2 rows mapping distinct normalized outcomes to distinct normalized actions (and
  non-residual `[outcomes]` decisions must not collapse to identical actions).
- **P4 (Estimand alignment)**: A `significance` null must either test `[estimand].quantity`
  directly (`matches_estimand = true`) or provide a non-empty `propagation_argument`.

**What to do.** Add `[estimand]` (and `[[nulls]]` for any hypothesis test) to the sidecar before
running confirmatory stages, and verify with `bth validate-sidecar` and `bth lint`.
