---
name: bathos-blast-radius
description: Trace which past runs, campaigns, and claims a bug fix implicates — all 7 blast-radius anchors (commit, commit-range, file, dependency, sidecar, input-artifact, instrument with PEP 440 ranges and --where regime predicates), the blast_radius_ledger flag/clear/propagate flow, and the shadow-mode git-hook trigger that calibrates before it ever acts
when_to_use: 'Triggers: bth blast-radius, blast_radius_assess, blast_radius_ledger, shadow-check, install-hook, query blast-status, shadow-log, blast-radius, blast_radius_clear, get_blast_radius_status, blast-status, shadow_trigger.'
---
# bathos-blast-radius

**30-second mental model:** a bug is found or fixed in commit, file, sidecar, input artifact,
or toolchain instrument X — which past runs does that implicate? `bth blast-radius assess`
answers this by evaluating an *anchor* against every catalogued run, sorting matches into
`affected` / `unverifiable` / (implicitly) `unaffected`, and durably recording the first
two in a `blast_radius_ledger` (same append-only, composite-keyed, cool-Parquet+warm-DuckDB
dual-write shape as **bathos-trust-ledger** — read that skill first if you haven't; this
one assumes it). Under Invariant I2 (the Ratchet Invariant), flagging is strictly
load-bearing: `affected` runs are hidden by default and refused at all citation,
registration, conclusion, and graduation gates (`RESULT_AFFECTED`), while `unverifiable`
runs require an explicit `--ack-unverifiable "<rationale>"` (OD-5).

## The seven anchor types

`assess_blast_radius` takes **exactly one** of 7 anchors:

| Anchor | CLI flag | Ancestry / Scope | Match logic |
|---|---|---|---|
| `commit` | `--commit <sha>` | Yes — boundary is `<sha>^` | Changed files = `git diff --name-only <sha>^ <sha>`; a run is `affected` only if its `git_hash` is an ancestor of the boundary (predates the fix) AND touches a changed file |
| `commit_range` | `--commit-range <a..b>` | Yes — boundary is `<a>` | Changed files = `git diff --name-only a..b`. **Two-dot only** — three-dot `a...b` (symmetric-difference) is rejected with a `ValueError`, since its base isn't guaranteed to be an ancestor of its tip |
| `file` | `--files a,b` (comma-separated) | **No** | Any run touching the given path(s) is `affected` regardless of when it ran — there's no commit boundary to compare against |
| `dependency` | `--dependency` | Lockfile hash | Reuses `check_dependency_lock_drift`/`hash_dependency_lock` as-is (whole-lockfile hash, no per-package diff). A run with **no recorded** `dependency_lock_sha256` goes to `unverifiable`, not `unaffected` |
| `sidecar` | `--sidecar <path[#clause] \| sha256>` | Frozen snapshot / live SHA | Matches runs by `sidecar_path` (path-component boundary) or `sidecar_sha256` / `component_sidecar_sha256` prefix. With `#<clause>` (e.g. `exp.bth.toml#outcomes.pass`), verifies the TOML clause against the frozen snapshot (or SHA-verified live file); unreadable/tampered sidecar goes to `unverifiable` |
| `input_artifact` | `--input-artifact <path \| digest \| path@digest>` | Path / digest | Boundary-aware search across `command`/`argv`/sidecar/manifest/metadata. With `path@digest`, missing digest goes to `unverifiable` |
| `instrument` | `--instrument <spec>` (optional `--where <sql>`) | 4-tier version + optional predicate | Resolves package version/commit via `resolve_toolchain_version` (`dependency_provenance`, `metadata`, `uv.lock` at `git_hash`, self-package commit). Supports bare package, exact pins (`pkg@ver`, `pkg==ver`), PEP 440 specifier ranges, or defect IDs (`AMINX-2026-001`, `aminx:AMINX-2026-001`), optionally filtered by `--where` |

`--project <slug>` optionally scopes the scan to one `project_slug` (bathos's
catalog is shared across projects; without this, a run in project B whose command
happens to substring-match a changed filename in project A can get pulled in —
same accepted heuristic-noise tradeoff as below, not a silent bug).

The scan itself is unbounded (`limit=1_000_000` under the hood, not the usual
`list_runs`/`check_runs` default of 50) — `assess` always considers your *entire*
catalog for that anchor/project, not just recent runs.

### Instrument anchors, PEP 440 ranges, defect predicates & `--where`

`--instrument` supports five specifier forms (checked in order):

1. **Scoped defect ID (`pkg:defect_id`):** e.g. `aminx:AMINX-2026-001` — looks up the entry in `.bth/instruments/<pkg>.toml` (or opted-in user registry), evaluates `ECOSYSTEM`/`GIT` ranges and any `[[entries]].predicate` (`condition` DuckDB SQL expression).
2. **Exact pin `@` (`pkg@ver_or_commit`):** e.g. `aminx@0.12.1` or `aminx@a1b2c3d`.
3. **PEP 440 specifiers & exact `==`:**
   - Single non-wildcard `pkg==ver` (e.g. `aminx==0.5.5`, `aminx==a1b2c3d`) preserves exact/commit-prefix matching.
   - Range specifiers (`<`, `<=`, `>`, `>=`, `!=`, `~=`, `===`, comma-separated compounds like `aminx>=0.2.0,<0.5.6`, and wildcard `aminx==0.5.*`) use `SpecifierSet(..., prereleases=True)`.
   - Package extras syntax (`aminx[cuda]<0.5.6`) and malformed identifiers/specifiers are rejected upfront with `ValueError`.
   - Under range specifiers, a missing version (even if a commit SHA is present) or an unparseable version fails closed to `unverifiable` (except all-`===` specifiers, which evaluate raw string equality when `Version(ver)` is unparseable).
4. **Bare defect ID:** e.g. `AMINX-2026-001` across loaded registries.
5. **Bare package name:** e.g. `aminx` — implicates every run recording `aminx`.

**Ad-hoc regime predicates (`--where`):**

- Only valid with `--instrument` (passing `--where` with any other anchor, or passing empty `--where ""`, fails upfront).
- Evaluated **after** Step A (package/version/range/defect match): non-matching package versions always stay `unaffected` (never leaked into `unverifiable` by missing metadata).
- Validated upfront via DuckDB `json_serialize_sql` (`validate_predicate_expr`: rejects syntax errors, multi-statements, `FROM`/`WHERE`/`ORDER BY`/CTEs, and subqueries).
- Column values are resolved across: (1) top-level `Run` fields, (2) `metadata`, (3) `metadata["parity_regime"]`, (4) `metadata["params"]`, and (5) `argv` (`--flag value`, `--flag=value`, and valueless boolean flags like `--multichain --seed 1` -> `"true"`). Dotted paths (e.g. `parity_regime.multichain = true`, `params.lr < 0.01`) are supported via nested dict lookup and DuckDB struct columns.
- **Fail-closed on missing fields:** if a run matched Step A (e.g. `aminx<0.5.6`) but lacks any field referenced by `--where` (or defect `predicate`), it goes to `unverifiable` (OD-2), never silently `unaffected`.
- When `--where` is set, the ledger `anchor_value` is recorded as `"<instrument> [where: <predicate>]"` so filtered sweeps are distinguishable from unfiltered sweeps in `blast_radius_ledger`.

**Dependency provenance (`[provenance] track_packages`):**

For `--instrument` sweeps to resolve dependency versions deterministically without falling back to `unverifiable`, list key toolchain/solver packages in `.bth.toml`:

```toml
[provenance]
track_packages = ["aminx", "ligandmpnn"]
```

Runs executed with `[provenance] track_packages` record exact versions and source commits in `dependency_provenance`. If no runs record the queried package, `assess` emits a coverage warning (`unverified, not clean`).

## Known noise: this is a heuristic, on purpose (v1)

The file-path substring match over-flags: a run can touch a changed file without
ever executing the changed code path. This was the *named, accepted* pre-mortem
risk when the feature was scoped (spec: `.praxia/docs/specs/260826_blast-radius-assessment-skill.md`)
— the v1 mitigation is not precision, it's **auditability**: every match records
its `match_reason` (which file(s) matched, and for commit/commit-range anchors,
the ancestry math) so a human can see *why* something got flagged and judge for
themselves. Don't expect `assess` to be quiet; expect it to be explainable.

## Running an assessment

```bash
bth blast-radius assess --commit abc1234
bth blast-radius assess --commit-range abc1234..def5678
bth blast-radius assess --files scripts/experiments/train.py,src/mymodel/loss.py
bth blast-radius assess --dependency
bth blast-radius assess --sidecar scripts/experiments/train.bth.toml#outcomes.pass
bth blast-radius assess --input-artifact data/split.parquet@sha256:abcd1234ef
bth blast-radius assess --instrument "aminx<0.5.6"
bth blast-radius assess --instrument "aminx>=0.2.0,<0.5.6" --where "parity_regime.multichain = true"
bth blast-radius assess --commit abc1234 --project myproject   # scope to one project
bth blast-radius assess --commit abc1234 --no-flag             # report only, no ledger write
bth blast-radius assess --commit abc1234 --save-unknown        # also record `unknown` runs
```

Output is the full JSON report (`anchor_kind`, `anchor_value`, `changed_files`,
`affected`, `unverifiable`, `unknown`, `unaffected_run_ids`) printed **before** any ledger
write happens — report-then-flag is load-bearing, not incidental (it's the acceptance
criterion that makes shadow-mode's "verdict logged, never applied" pattern trustworthy
elsewhere in this feature too). Unless `--no-flag`, it then:

1. Appends one `blast_radius_ledger` record per `affected`/`unverifiable` run. `unknown`
   runs are recorded only with `--save-unknown`
2. Propagates to campaign-level records (any campaign with ≥1 affected/unverifiable
   member run — more-severe-state-wins: `affected` beats `unverifiable`)
3. Propagates to claim-level records (any campaign with a *registered* claim whose
   union-gate clauses are backed by one of those runs — same covering-run matching
   `run_union_gate` uses; `positive_control` clauses are skipped, out of scope here)

```bash
$ bth blast-radius assess --commit abc1234
{ ... JSON report ... }

Flagged 1 run(s) in blast_radius_ledger.
Flagged 1 campaign(s).
Flagged 1 claim(s), implicated clauses: [['H1', 'H2']]
```

**`unknown` (`--commit` / `--commit-range`).** bathos cannot tell whether the run ran the
changed code without the fix. Either a changed file that might be imported (anything without a
documentation or image suffix) is not named by the run, or the run names a changed file but its
commit neither predates nor contains the fix (a side branch). A clean run from a commit that
contains the fix is `unaffected`. bathos records no imports.

- **By default nothing is recorded.** The report lists `unknown_run_ids` and
  `unknown_changed_files`, and `unknown_notice` (also printed last, on stderr) says so.
  Verdicts, gates and parity cells do not change, and `blast-status` still says `clean`,
  which means only that nothing was recorded.
- **`--save-unknown` (MCP: `save_unknown=true`)** records them. The run is not hidden, but
  reads as `unverifiable`: gates ask for `--ack-unverifiable` and passing parity cells turn
  inconclusive. A recorded `unknown` does not weaken an `affected`/`unverifiable` flag, and
  clearing that flag brings it back (`still_unknown` in the `clear` result); clear again to
  clear the `unknown`. An `unverifiable` match behind an `affected` flag is kept the same way
  (`still_unverifiable`).
- Runs of another project whose commit is not in this repository are never recorded.
- Shadow triggers and the post-commit hook record no `unknown` marks.

**Gotcha — claim-level `entity_id` is a `campaign_id`, not a separate claim id.**
There's no standalone claim identifier anywhere in bathos; a claim is always
resolved via its owning campaign. So `entity_type="claim"` and
`entity_type="campaign"` records for the *same* campaign share the identical
`entity_id` — the composite key `(entity_type, entity_id)` is what tells them
apart. Querying `bth query blast-status campaign <id>` and
`bth query blast-status claim <id>` (same `<id>`) can legitimately return
different states.

## Clearing a flag

```bash
bth blast-radius clear run <run_id> --reason "reproduced with box=6nm, forces unaffected"
bth blast-radius clear campaign <campaign_id> --reason "..."
bth blast-radius clear claim <campaign_id> --reason "..."   # claim entity_id is the campaign_id — see gotcha above
# Optional audit scoping (recorded on the clear ledger entry):
bth blast-radius clear run <run_id> --anchor-kind instrument --anchor-value "aminx<0.5.6 [where: multichain = true]" --reason "verified unaffected"
# Clearing an instrument defect exemption (per-revision):
bth blast-radius clear run <run_id> --anchor-kind dependency_range --anchor-value AMINX-2026-001@r1 --reason "predicate verified clean"
```

One `clear` still clears every `affected` flag on the entity, including another commit's.
The result lists them in `also_cleared` (and on stderr), each with the command that assesses it
again. Read it: if your reason does not cover one, run that command.

Superseded, void and archived runs are not assessed. They are listed in `not_assessed_run_ids`
with a warning; do not report them as unaffected.

Unlike **bathos-trust-ledger**'s `graduate_product`, clearing here is **not**
attestation-gated — it requires only a non-empty `--reason` string.

**Ledger folding vs. `dependency_range` exemption scoping:**
- `fold_blast_radius_state` folds `blast_radius_ledger` at `(entity_type, entity_id)` granularity (latest record wins). Passing `--anchor-kind` / `--anchor-value` on `clear` records those fields on the `"cleared"` ledger entry for auditability.
- Specifically for `anchor_kind = "dependency_range"` in `resolve_validity`, clearances are treated as **per-revision exemptions** keyed by `anchor_value` (`<entry_id>@r<revision>`, e.g. `AMINX-2026-001@r1`). If the defect declaration is amended to revision `r2` (`AMINX-2026-001@r2`), previous exemptions for `r1` do not cover `r2` and the run is re-evaluated.

## Shadow auto-clear verdict — observability only, NEVER auto-applied

Every `affected` run-level record also gets a computed `shadow_verdict`:
`{"kind": "output_sha_still_matches", "verdict": "clean" | "drifted" |
"no_outputs_recorded", "checked_at": ...}`, based on whether the run's catalogued
output files still hash-match what was recorded (the same AC-20 check
`bth check --check-outputs` uses).

**This verdict is stored for later human review and has zero effect on `to_state`.**
A `verdict: "clean"` shadow value does NOT clear the flag and is not read by
`fold_blast_radius_state` at all — it sits alongside the record as data. Get this
backwards in downstream tooling and you'd silently auto-clear real flags on a proxy
signal ("output still matches" ≠ "the bug doesn't apply") — exactly the risk this
was built to avoid.

## Querying state

```bash
bth query blast-status run <run_id>          # clean | affected | unverifiable | unknown | cleared
bth query blast-status campaign <campaign_id>
bth query blast-status claim <campaign_id>    # entity_id is the campaign_id
```

`clean` is the fold's default for "no ledger record at all" — an entity is
implicitly clean until something flags it.

`bth campaign review <campaign_id>` surfaces `blast_radius_status` and
`claim_blast_radius_status` automatically — informational on read, but gating at
`bth campaign conclude`, `bth claim register`, and `bth claim validate`.

## Shadow-mode git-hook trigger (backlog #4555)

Bathos's first-ever OS-level git-hook integration. Calibrates whether an automatic
trigger is reliable enough to trust before it's ever allowed to write anything real.

```bash
bth blast-radius install-hook      # wraps core.hooksPath, chains/symlinks existing hooks
bth blast-radius uninstall-hook    # restores prior core.hooksPath exactly
bth blast-radius shadow-check <sha>  # what the hook runs in the background; safe to call directly
bth query shadow-log --limit 20    # calibration review
```

**Install mechanics:** points `git config core.hooksPath` at `.bth/hooks/` — never
writes into `.git/hooks/` directly, so it never clobbers another tool's hooks. Any
pre-existing `post-commit` is chained to (run first, `|| true`); every other hook
name is symlinked through unchanged. `uninstall-hook` restores the exact prior
`core.hooksPath` value.

**The trigger:** on every commit, a cheap inline shell keyword pre-filter
(`fix`/`fixes`/`fixed`/`bug`/`bugfix`/`hotfix`/`regression`/`patch`,
case-insensitive, hardcoded) checks the commit message. On a match, it spawns
`bth blast-radius shadow-check "$sha"` **detached** — `git commit` is never slowed
down.

**Why "shadow" — never durable, never gating, ever:** `shadow-check` calls
`assess_blast_radius` internally but **never** calls `flag_blast_radius` or either
`propagate_to_*` function. It writes one `entity_type="shadow_trigger"` record
(`entity_id` = commit sha, `to_state="shadow_only"`) — structurally invisible to
every real run/campaign/claim read path. The point is purely calibration: review
`shadow-log` over time to decide whether the trigger is accurate enough to
eventually wire to something real (it currently is not).

## MCP surface

Three tools registered and callable now: `blast_radius_assess`, `blast_radius_clear`
(both write-verb, gated by `@require_write_token`), `get_blast_radius_status`
(read-only, ungated):

- `blast_radius_assess`: accepts `catalog_dir`, `project_root`, `commit`, `commit_range`,
  `files` (comma-separated string), `dependency` (`bool`), `sidecar`, `input_artifact`,
  `instrument`, `where` (`str | None = None`), `project`, `flag`, `token`. Requires
  exactly one of the 7 anchors; returns `{"error": ...}` for malformed anchors or
  invalid `--where` predicates rather than raising.
- `blast_radius_clear`: accepts `catalog_dir`, `entity_type`, `entity_id`, `reason`,
  `anchor_kind`, `anchor_value`, `token`.
- `get_blast_radius_status`: accepts `catalog_dir`, `entity_type`, `entity_id`.

**Note:** unlike most MCP write-verb tools, these do not yet use the typed
`BathosErrorCode` envelope described in **bathos-mcp** — verify current
behavior before assuming full conformance.

## Related

- **bathos-trust-ledger** — the ledger dual-write shape this feature mirrors exactly.
- **bathos-campaigns** — union-gate clauses, claim registration that claim-level propagation reads.
- **bathos-mcp** — MCP error envelope conventions; conformance for these three tools is unverified.
