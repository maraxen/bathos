+++
id = "PREREG-012"
title = "Paired _invalid outcomes must use DuckDB 3VL-safe negation or an ordered residual catch-all"
severity = "error"
source_check = "check_outcome_derived_negation"
tags = ["prereg", "outcomes", "sql", "null-safety"]
see_also = ["PREREG-007", "PREREG-013"]
+++

When a sidecar declares a `valid` (or `<prefix>_valid`) outcome alongside a matching `invalid`
(or `<prefix>_invalid`) outcome, bare SQL negation such as `NOT (<valid_condition>)` fails under
DuckDB three-valued logic (3VL): when any referenced `[result_schema]` field is absent it binds
as `NULL::<type>`, and `NOT (NULL)` evaluates to `NULL` (falsy), causing both branches to miss
and the run to fall through to `"unknown"` instead of failing closed.

**What to do.** Express the paired `_invalid` branch as either:

1. An unconditional residual catch-all (`condition = "true"` and `is_residual = true`) declared
   after its matching `valid` branch, or
2. An explicit DuckDB 3VL-safe negation: `NOT COALESCE(<valid_condition>, FALSE)` (or
   `COALESCE(NOT (<valid_condition>), TRUE)`).
