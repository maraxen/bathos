+++
id = "HYG-010"
title = "Closure register entries must pass schema, supersedes, and validity checks"
severity = "error"
source_check = "check_closures"
tags = ["hygiene", "closures", "avenue"]
see_also = ["PREREG-005", "HYG-007"]
+++

The project-local closure register `.bth/closures.toml` tracks research avenues under the
7-state vocabulary (`CLOSED-MECHANISM`, `CLOSED-SCOPED`, `VOID`, `COMPARATOR-ONLY`,
`POSITIVE`, `UNTESTED`, `PARKED`). Schema violations, invalid `scope` or `evidence_strength`
combinations, and dangling or cyclic `supersedes` chains invalidate the register (`closure_invalid`),
while hidden supporting runs or refuted/superseded linked findings require re-evaluation
(`closure_needs_recheck` / `closure_unlinked_finding`).

**What to do.** Run `bth avenue validate --check-links` to inspect exact schema or link errors.
Fix invalid fields in `.bth/closures.toml` via `bth avenue update`, or explicitly reopen a
stale/invalidated avenue using `bth avenue reopen <id> --reason "..."` with updated evidence.
