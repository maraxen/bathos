+++
id = "PRTY-007"
title = "Split multi-location code defects instead of writing umbrella discrepancies"
severity = "error"
applies_when = "has_parity = true"
source_check = "check_umbrella_discrepancy"
tags = ["parity", "discrepancy", "attribution", "umbrella-defect"]
see_also = ["PRTY-001", "PRTY-004"]
+++

Every `kind = "code_defect"` entry in `*.discrepancies.bth.toml` must point to a concrete
defect site (`[[discrepancy.locations]]`, enforced via `CODE_DEFECT_NO_LOCATIONS`). Grouping
multiple unrelated defects into a single umbrella discrepancy entry hides which mechanism
causes which failing cell and makes `[[attribution]]` counterfactual ablations ambiguous.

**What to do.**

1. **Declare at least one location:** Give every `code_defect` discrepancy at least one
   `[[discrepancy.locations]]` table naming `source`, `at` (or `locator`), and `says` (or `quote`).
2. **One defect per entry:** Keep `code_defect` entries scoped to a single file/routine site
   (same `source`/file and line span `<= 10`), and avoid citing distinct `file:line` sites inside
   `topic` or `reason`.
3. **Waive genuine coupled multi-site defects explicitly:** If one atomic defect genuinely spans
   non-adjacent sites, record a judgement with `step = "resolve_discrepancy"` (actor distinct from
   the test author) and reference its `judgement_id` on the `[[discrepancy]]` entry.
