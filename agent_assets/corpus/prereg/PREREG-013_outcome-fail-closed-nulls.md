+++
id = "PREREG-013"
title = "Outcome conditions must fail closed when [result_schema] fields are NULL"
severity = "error"
source_check = "check_outcome_fail_closed_nulls"
tags = ["prereg", "outcomes", "sql", "null-safety"]
see_also = ["PREREG-007", "PREREG-012"]
+++

At evaluation time, any `[result_schema]` column omitted from a partial or refusal result payload
binds to `NULL::<type>` in DuckDB. Pass-direction outcomes that default missing values to truthy
(for example `COALESCE(optional_ok, true)` or an unguarded `a > 0 OR b > 0` where `TRUE OR NULL`
evaluates to `TRUE`) silently fail open when a field is absent. Conversely, `_invalid` or residual
branches that fail to match on `NULL` fall through to `"unknown"`.

**What to do.** Ensure every pass-direction outcome evaluates falsy when all schema fields are
`NULL` and under single-column `NULL` ablation of every referenced field (add explicit
`IS NOT NULL` guards around `OR` clauses and avoid truthy `COALESCE` defaults), and ensure
`_invalid`/residual branches catch all-NULL and partially ablated rows.
