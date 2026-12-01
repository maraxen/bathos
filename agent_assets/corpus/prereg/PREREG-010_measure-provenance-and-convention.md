+++
id = "PREREG-010"
title = "Declare measure provenance and match borrowed threshold conventions to what the run computes"
severity = "warning"
applies_when = "has_unprovenanced_lit_threshold = true"
source_check = "check_measure_provenance"
tags = ["prereg", "measure-provenance", "conventions", "thresholds"]
see_also = ["PREREG-001", "DSGN-005"]
+++

A numeric threshold borrowed from the literature (`source = "lit:..."`) or benchmark
`regression_threshold_basis = "lit:..."` is only valid under the exact convention and
definitions used by its source. Importing a threshold from one definition (for example an AF3
PAE cutoff) onto a differently normalized metric computed by your script silently corrupts the
decision boundary.

- Record `defining_source`, `convention` (and `convention_version`), `measures`,
  `question_needs`, and `blind_spots` on `[result_schema_meta.<col>]`.
- Declare `threshold_convention` (and optional `threshold_convention_version`) on
  `[outcomes.<label>]` or `regression_threshold_convention` on `[benchmark]`, matching the
  referenced column's `[result_schema_meta.<col>].convention`.
- Each referenced column is checked individually so provenance on an unrelated column never
  masks an unprovenanced `lit:` threshold on another.

**What to do.** Populate `[result_schema_meta.<col>]` provenance fields and set matching
`threshold_convention` on any outcome or benchmark threshold citing `lit:...`, then verify with
`bth lint --strict-measures` or `bth check --check-measures --strict-measures`.
