+++
id = "PREREG-007"
title = "Outcome conditions must bind only declared [result_schema] columns"
severity = "error"
source_check = "check_outcome_schema_columns"
tags = ["prereg", "outcomes", "schema", "sql"]
see_also = ["PREREG-001", "HYG-005"]
+++

Every column referenced in an `[outcomes.<label>]` SQL `condition` must be declared in
`[result_schema]`, and every condition must parse cleanly in DuckDB against that schema.
A typo or undeclared column in `condition` causes outcome evaluation to fail with a DuckDB
binder error at run end rather than matching the intended branch.

By contrast, undeclared columns in `adversarial_check` are flagged as warnings so auxiliary
checks that inspect extra runtime keys remain non-fatal at lint/validation time while still
surfacing schema mismatches.

**What to do.** Declare every column referenced by `[outcomes.<label>].condition` in
`[result_schema]` (including nested tables for dotted struct references such as
`metrics.loss`), and verify with `bth validate-sidecar` and `bth lint`.
