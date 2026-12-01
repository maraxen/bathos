+++
id = "HYG-011"
title = "Negative verdicts must declare scope, closure_strength, reopen_condition, and variables_never_varied"
severity = "error"
source_check = "check_negative_verdicts"
tags = ["hygiene", "verdicts", "scope", "negative-claims", "addenda"]
see_also = ["HYG-012", "DSGN-001", "PREREG-001"]
+++

A strong negative verdict ("dead end", "null", "failed", "no-go", "information floor")
must never be stated without its exact scope, falsifiable reopen condition, and
held-constant axes — otherwise downstream researchers read a testbed-scoped or
fitter-limited negative as a universal impossibility result.

## Required Fields on Structured Negative Verdicts

1. **`outcome`** (Rule N4): Every `.bth/verdicts/*.toml`, `locked = true`, or
   `schema_version = "1.0"` verdict must declare an explicit non-empty `outcome` so
   omitted keys never silently pass as clean.
2. **`scope`**: Structured table (`n`, `L`, `model`, `regime`, `synthetic_or_real`,
   plus optional domain keys). `scope.n` and `scope.L` reject booleans (`true`/`false`),
   and `scope.synthetic_or_real` must be `"synthetic"`, `"real"`, or `"both"`.
3. **`closure_strength`**: One of `"mechanism"`, `"testbed"`, or `"instrument-caveated"`.
   - `"testbed"` / `"instrument-caveated"` (Rules N1–N2): requires non-empty `scope`,
     non-empty non-placeholder `reopen_condition`, and non-empty `variables_never_varied`
     (use `"none — <reason>"` only when zero axes were held fixed).
   - `"mechanism"` (Rule N3): requires non-empty non-placeholder `mechanism`,
     `reopen_condition`, a determined `failure_class` (never `"undetermined"`), and
     a non-empty non-placeholder `establishing_control`.
4. **Placeholder rejection**: `"TODO"`, `"TBD"`, `"N/A"`, `${...}`, and bare `"none"`
   without `"none — <reason>"` are rejected on `reopen_condition`, `variables_never_varied`,
   `mechanism`, and `establishing_control`.

## Addendum Supersession Banners (`supersedes_claim`)

When a follow-up addendum declares `[addendum]` with `amends = "<parent>"` and
`supersedes_claim = [...]` (or `supersedes = true`) plus an evidence-backed `reason`,
parent verdict files on disk are never mutated. All read, cite, review, and HTML export
paths surface a `SUPERSEDED CLAIM BANNER`, and any active doc/finding/avenue citing the
parent without acknowledgment triggers `superseded_claim_unacknowledged`.

**What to do.** Run `bth verdict validate <path>` (or `bth lint --strict` to audit
legacy fixtures). Fill in `[scope]`, `closure_strength`, `reopen_condition`,
`variables_never_varied`, `failure_class`, and `establishing_control` before locking.
