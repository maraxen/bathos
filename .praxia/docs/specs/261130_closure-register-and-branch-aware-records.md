---
title: 'Closure Register (bth avenue / .bth/closures.toml) and Branch-Aware Records (bth session-start / bth check)'
description: 'Specification for bathos #3350 (P1 Closure Register: bth avenue + .bth/closures.toml with fixed 7-state vocabulary, structured scope, limiting mechanism, reopen guard, and read-time validity integration) and #3351 (P1 Branch-Aware Records: git-object and catalog ancestry checks in bth session-start and bth check, offline/cluster-safe), with clean composition seams for bth finding and future #3352, #3353, #3284.'
status: draft
task_id: 261130_closure-register-and-branch-aware-records
date: '261130'
backlog_ids: '3350,3351'
---
# Spec: Closure Register (`bth avenue` / `.bth/closures.toml`) and Branch-Aware Records (`bth session-start` / `bth check`) (`#3350`, `#3351`)

## Goal

Ship two complementary epistemic-memory safeguards in `bathos`:
1. **Closure Register (`#3350`, `src/bathos/closures.py`, `bth avenue`, `.bth/closures.toml`)**: a versioned, project-local register recording every research avenue under a fixed 7-state vocabulary (`CLOSED-MECHANISM`, `CLOSED-SCOPED`, `VOID`, `COMPARATOR-ONLY`, `POSITIVE`, `UNTESTED`, `PARKED`), structured `scope` (`n`, `model`, `regime`), `limiting_mechanism`, `evidence_strength`, falsifiable `reopen_condition`, linked `run_ids`/`finding_ids`/`verdict_ids`, append-only transition `history`, fail-closed reopen guards, dynamic read-time hidden-run/finding recheck surfacing, and dual CLI/MCP read/write/reopen/validate tools.
2. **Branch-Aware Records (`#3351`, `src/bathos/branch_records.py`, `bth session-start`, `bth check`)**: offline-safe git-object and catalog-ancestry diagnostics that detect unmerged verdict/decision/finding/closure/sidecar files existing on other local (`refs/heads/*`) or remote-tracking (`refs/remotes/origin/*`) branches but absent from `HEAD`, as well as project-scoped catalog runs, campaigns, and doc/finding/closure citations whose `git_hash` / `git_branch` is not an ancestor of `HEAD`, emitting explicit actionable warnings on `bth session-start` and `bth check` without breaking cluster or air-gapped environments.

Together, `#3350` prevents agents from repeatedly re-running dead mechanisms or over-generalizing scoped negative results, while `#3351` prevents branch-local evidence, closures, or stale off-HEAD citations from silently vanishing or masquerading as valid on `HEAD`, while preserving clean, decoupled composition seams for `bth finding` (`src/bathos/findings.py`) and sibling items `#3352`, `#3353`, and `#3284`.

## Non-goals

- Replacing `.bth/findings/*.toml` (`src/bathos/findings.py`), `.bth/charter.toml` (`src/bathos/charter.py`), `.bth/claims/*.claim.toml` (`src/bathos/claim.py`), or `.bth/postmortems/*.bth.postmortem.toml` (`src/bathos/postmortem.py`); `.bth/closures.toml` records **research avenues** and links to existing entities without duplicating or auto-mutating them.
- Modifying `COOL_SCHEMA`, `WARM_SCHEMA`, `CURRENT_SCHEMA_VERSION` (`src/bathos/schema.py`), or `index.db` DDL (`src/bathos/index.py`); `.bth/closures.toml` lives in the git-tracked project workspace alongside `.bth/findings/` and `.bth/charter.toml`, and `#3351` reads existing `runs.git_hash` / `runs.git_branch` columns.
- Executing `git fetch`, `git ls-remote`, or any network operation inside `bth session-start` or `bth check`; `#3351` inspects only local git refs/objects already on disk so offline, air-gapped, and SLURM compute nodes never block or fail on unreachable remotes.
- Running `git` subprocesses or DuckDB queries inside the `<15ms` fast-path `bth-session-start-hook` (`src/bathos/hooks/session_start_hook.py`); all branch-awareness and closure summaries are pre-computed by `bth session-start` (`generate_session_start_cache`) into `<main_root>/.bth/cache/session_start.json`.
- Hard-blocking `bth run`, `bth submit`, `bth campaign conclude`, or existing `bth check` callers on branch-aware warnings or `CLOSED-MECHANISM` avenues by default (both surface structured advisory warnings unless `--strict-branches` is explicitly requested on `bth check`; launch-time gating belongs to future `#3352` / `#3353` / `#3284` if desired).
- Specifying uninspected internal details of `#3352`, `#3353`, or `#3284` (whose debt records live in the unavailable `praxia` Postgres store); instead, this spec defines clean schema, API, and hook boundaries for those items to compose against.
- Modifying `src/bathos/export.py`, `src/bathos/parity/`, or `.praxia/docs/INDEX.md`.

## Design decisions

- **D1. Single versioned `.bth/closures.toml` manifest in `workspace.fs_root` with `flock` + atomic replace.** Storing all avenues in `<fs_root>/.bth/closures.toml` (`# Schema: bathos-closures-v1.0`, `schema_version = "1.0"`, `[[avenues]]` sorted deterministically by `id`) keeps the register git-tracked across branches, diffable in PRs, readable offline without DuckDB, and directly discoverable across branches by `#3351` (`git ls-tree` / `git show <ref>:.bth/closures.toml`), unlike `~/.bth/catalog/` tables which are host-local and shared across unrelated projects. All writes serialize via `fcntl.flock` (`.bth/.closures.lock`, mirroring `campaign_edges.py:358`) around read-modify-write + atomic `os.replace`.
- **D2. Strict 7-state `AVENUE_STATUSES` vocabulary with status-specific required fields and read-time validity overlay.** Lock `AVENUE_STATUSES` to `("CLOSED-MECHANISM", "CLOSED-SCOPED", "VOID", "COMPARATOR-ONLY", "POSITIVE", "UNTESTED", "PARKED")` and `EVIDENCE_STRENGTHS` to `("none", "spike", "exploratory", "calibrating", "confirmatory", "mechanistic-proof")`. Enforce required provenance per status at parse/write time (e.g., `CLOSED-SCOPED` requires non-empty `scope` and `limiting_mechanism` + `reopen_condition`; `CLOSED-MECHANISM` requires `limiting_mechanism` + `reopen_condition` + `evidence_strength in {"exploratory", "calibrating", "confirmatory", "mechanistic-proof"}`). Mirror `findings.py`'s Invariant I4 (`resolve_finding_status`): never mutate stored `status` on disk at read time; instead compute dynamic `effective_validity` (`"valid"` | `"needs_recheck"` | `"unverified"`) and `validity_warnings` when linked `run_ids` resolve via `bathos.validity.resolve_validity` as all hidden or linked `finding_ids` resolve to `"needs-recheck"`, `"superseded"`, or `"refuted"`.
- **D3. Explicit `bth avenue reopen` guard covering status loosening, in-place closure mutations, and `supersedes` re-entry.** Require a non-empty `reopen_reason` (`AvenueReopenReasonRequiredError` / `BathosErrorCode.AVENUE_REOPEN_REASON_REQUIRED`) and append an immutable `{ts, actor, from_status, to_status, reason, prior_limiting_mechanism}` entry to `[[avenues.history]]` (emitting telemetry `avenue.reopened`) whenever: (a) any avenue in `{"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}` transitions to ANY other status (including `CLOSED-MECHANISM -> CLOSED-SCOPED` or `-> VOID`, not only `-> UNTESTED/PARKED/POSITIVE`); (b) an in-place `avenue_update` mutates `limiting_mechanism`, `reopen_condition`, or loosens `scope` on a closed/void avenue (only additive evidence appending to `run_ids`/`finding_ids`/`verdict_ids` is exempt); or (c) `avenue_record` creates a new avenue whose `supersedes` or normalized `title` duplicates an existing closed/void avenue.
- **D4. Decoupled composition with `bth finding`, `supersession.py`, Track B `[premises]`, and future `#3352` / `#3353` / `#3284`.** `bathos.closures` reads `bathos.findings.get_finding` / `list_findings`, `bathos.validity.resolve_validity`, and optionally `bathos.premises.effective_premises` read-only without importing or altering `findings.py` write gates or expanding `supersession.py`'s `VALID_ENTITY_TYPES` (`{"run", "finding", "sidecar", "doc"}`). `AvenueRecord` carries `supersedes: str = ""` (validated against `.bth/closures.toml` for existence and acyclicity), exposes `avenue:<id>` lookup for Track B's `[[premises]]` `source`, and provides typed dataclasses (`AvenueRecord`, `AvenueScope`, `AvenueTransition`, `ClosureValidityReport`), versioned TOML (`schema_version = "1.0"`), and `.bth.toml [branch_awareness]` (registered in `PROJECT_CONFIG_TABLES`) so `#3352`, `#3353`, and `#3284` can consume `list_avenues` / `get_avenue` / `scan_branch_records` without circular dependencies.
- **D5. Fast, bounded, offline-safe branch discovery (`--sort=-committerdate`, pathspec-scoped `ls-tree`, shallow-safe ancestry).** For Class A, `#3351` runs `git for-each-ref --no-merged=HEAD --sort=-committerdate --format=%(refname)%00%(objectname)` over `refs/heads` and configured remotes (`[branch_awareness] include_remotes`, default `["origin"]`), inspects pathspec-scoped `git ls-tree -r --name-only -z <sha> -- <pathspecs>` against `HEAD`'s tree set (pruning `tests/fixtures/**` and `.bth/cache/**`), and handles `TimeoutExpired` via structured `"scan_timed_out"` notices and detached `HEAD` (`head_branch = "(detached)"`) cleanly. For Class B (catalog ancestry), do **not** reuse `blast_radius._is_ancestor` unchanged (`blast_radius.py:415-418` maps `"unknown"`/`"nogit"` to `False` and shallow `rc=1` to `False`); instead inspect `git rev-parse --is-shallow-repository` and `git cat-file -t <sha>` so shallow-clone `rc=1` or missing commits classify as `commit_unresolvable_locally` (advisory) rather than false-positive `non_ancestor_run`, **strictly scoped to `project_slug`** and excluding hidden runs by default (`exclude_hidden=True`).
- **D6. Non-breaking default warning surfacing on `bth check` (`stderr` + JSON) and tail-packed budget safety on `bth session-start`.** Branch-aware findings populate additive JSON keys (`branch_warnings`, `branch_warning_count`, `branch_records`) on `check_tool` and render to `sys.stderr` in `cli_render.render_or_exit` via a dedicated `_print_branch_warning_block` **before** `if error: sys.exit(1)`, leaving exit code `0` unless `--strict-branches` (`strict_branches: bool = False`) is passed or other failures trigger exit `1`. In `session_start.py`, preserve the `test_findings_p2.py` priority invariant (`! ALERT:` < `? NEEDS RECHECK:` < `* SETTLED:` < `o OPEN:`) by packing bounded `~ AVENUE` (max 3 lines) and `~ BRANCH` (max 2 lines) summaries **after `o OPEN:`** and avoiding `! ` prefix collision with `! ALERT:`.

## Functional requirements

- **FR-1**: Implement `.bth/closures.toml` parser, validator, `flock`-guarded atomic writer, and Python API in `src/bathos/closures.py`.
  - **Normative `.bth/closures.toml` schema (`# Schema: bathos-closures-v1.0`)**:
    - Top-level keys: `schema_version = "1.0"` (required on write; default `"1.0"` if omitted only when explicitly valid, reject unknown top-level keys) and `[[avenues]]` (`list[dict]`).
    - Deterministic serialization: acquire `fcntl.flock` on `.bth/.closures.lock` around read-modify-write, write via temp file in `.bth/` + `os.replace`, sorting `[[avenues]]` lexicographically by `id` with `tomlkit` / canonical formatting so diffs stay minimal.
    - Reject duplicate `id`, invalid `id` format (must match `^[a-z0-9][a-z0-9_-]{1,79}$`), unknown keys on `[[avenues]]` / `[avenues.scope]` / `[[avenues.history]]`, invalid `status` outside `AVENUE_STATUSES`, invalid `evidence_strength` outside `EVIDENCE_STRENGTHS`, and `bool` values passed to `scope.n` with `AvenueValidationError`.

| Field | Type | Domain / Constraints | Requirement |
|---|---|---|---|
| `id` | `str` | `^[a-z0-9][a-z0-9_-]{1,79}$`, unique | Required |
| `title` | `str` | Non-empty string | Required |
| `status` | `str` | `{"CLOSED-MECHANISM", "CLOSED-SCOPED", "VOID", "COMPARATOR-ONLY", "POSITIVE", "UNTESTED", "PARKED"}` | Required |
| `scope` | `table` | Keys subset of `{"n", "model", "regime", "notes"}`; `n` is non-negative `int` (not `bool`) or non-empty `str`; others `str` | Required non-empty (`n`, `model`, or `regime`) for `CLOSED-SCOPED`, `COMPARATOR-ONLY`, `POSITIVE`; optional otherwise |
| `limiting_mechanism` | `str` | Non-empty string when required | Required for `CLOSED-MECHANISM`, `CLOSED-SCOPED`, `COMPARATOR-ONLY`, `VOID`; optional otherwise |
| `evidence_strength` | `str` | `{"none", "spike", "exploratory", "calibrating", "confirmatory", "mechanistic-proof"}` | Required (`!= "none"` for `CLOSED-MECHANISM`, `CLOSED-SCOPED`, `COMPARATOR-ONLY`, `POSITIVE`) |
| `reopen_condition` | `str` | Non-empty falsifiable condition when required | Required for `CLOSED-MECHANISM`, `CLOSED-SCOPED`, `COMPARATOR-ONLY`, `PARKED`; optional otherwise |
| `run_ids` | `list[str]` | Distinct non-empty run IDs / unambiguous `>= 8`-char prefixes | Optional, default `[]` (at least one of `run_ids`, `finding_ids`, `verdict_ids` required for `CLOSED-MECHANISM`, `CLOSED-SCOPED`, `POSITIVE`) |
| `finding_ids` | `list[str]` | Distinct non-empty finding IDs or `question_slug`s | Optional, default `[]` |
| `verdict_ids` | `list[str]` | Distinct non-empty verdict / campaign / postmortem / decision refs | Optional, default `[]` |
| `supersedes` | `str` | Optional prior avenue `id` (must exist in `.bth/closures.toml` and be acyclic) | Optional, default `""` |
| `reopen_reason` | `str` | Latest reopen rationale | Optional, default `""` (required on reopen/loosening transition) |
| `created_at` | `str` | ISO-8601 UTC timestamp | Auto-populated on record |
| `updated_at` | `str` | ISO-8601 UTC timestamp | Auto-updated on write |
| `declared_by` | `str` | Actor identifier | Auto-populated from `--declared-by` / `$USER` |
| `history` | `list[table]` | Append-only `{ts, actor, from_status, to_status, reason, prior_limiting_mechanism}` | Auto-appended on status/reopen transition |

  - **Cross-field invariants**:
    - `CLOSED-MECHANISM` requires `evidence_strength in {"exploratory", "calibrating", "confirmatory", "mechanistic-proof"}` (reject `"none"` and `"spike"` with `AvenueValidationError`); `POSITIVE` with `evidence_strength == "spike"` emits an advisory warning, never silently promoted to `"confirmatory"`.
    - When `status` is in `{"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}`, linked `finding_ids` resolving to `"needs-recheck"`, `"superseded"`, or `"refuted"` (`src/bathos/findings.py:53`) or linked `run_ids` resolving via `bathos.validity.resolve_validity` as all hidden cause read-time `effective_validity = "needs_recheck"` without mutating `.bth/closures.toml`.
    - `validate_closures(workspace_root, *, check_links: bool = False, catalog_dir: Path | None = None)` checks schema invariants and `supersedes` existence/acyclicity offline (`check_links=False`), and when `check_links=True` verifies: `finding_ids` via `bathos.findings.get_finding`, `run_ids` via `bathos.query.lookup_run` (resolving `>= 8`-char prefixes unambiguously and failing on `< 8`-char, missing, or ambiguous prefixes before calling `bathos.validity.resolve_validity`), `verdict_ids` (campaign/postmortem/claim/doc refs), and optional `bathos.premises.effective_premises` warnings on linked `run_ids`.

- **FR-2**: Implement `bth avenue` CLI/MCP read/write/reopen/validate tool surface (`src/bathos/closures.py`, `src/bathos/mcp.py`, `src/bathos/cli_cyclopts.py`, `src/bathos/errors.py`).
  - Register 6 dual-wired CLI (`cli_group="avenue"`) and MCP tools in `src/bathos/mcp.py` (listed in BOTH `src/bathos/cli_cyclopts.py` `expected=` and `src/bathos/mcp.py` `_WIRED`):
    1. `avenue_record` (`bth avenue record`, MCP `@require_write_token`): create a new avenue in `.bth/closures.toml` under `flock`; fail closed with `AvenueAlreadyExistsError` (`BathosErrorCode.AVENUE_ALREADY_EXISTS`) if `id` already exists; validate non-empty `supersedes` existence/acyclicity; enforce the reopen guard (`AvenueReopenReasonRequiredError`) if `supersedes` or normalized `title` matches an existing closed/void avenue (`{"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}`); and when `catalog_dir` is readable (or `check_links=True`), reject dangling/unresolvable `run_ids` or `finding_ids` on `CLOSED-MECHANISM` / `CLOSED-SCOPED` with `AvenueValidationError`.
    2. `avenue_update` (`bth avenue update`, MCP `@require_write_token`): update fields/links/status on an existing avenue under `flock`; enforce the reopen guard (`reopen_reason` required -> `AvenueReopenReasonRequiredError`, appended to `history`) on ANY status change out of `{"CLOSED-MECHANISM", "CLOSED-SCOPED", "COMPARATOR-ONLY", "VOID"}` to another status OR on any mutation of `limiting_mechanism`, `reopen_condition`, or `scope` loosening on a closed/void avenue; validate `supersedes` acyclicity and links when `catalog_dir` is readable.
    3. `avenue_reopen` (`bth avenue reopen`, MCP `@require_write_token`): dedicated reopen verb (`id`, `reason` required, optional `status` defaulting to `"UNTESTED"` or `"PARKED"`, optional `scope_note` / `new_run_ids`); refuses missing/blank `reason` with `AvenueReopenReasonRequiredError` naming the stored `limiting_mechanism` and `reopen_condition`, updates `status`, sets `reopen_reason`, and appends to `history` under `flock`.
    4. `avenue_show` (`bth avenue show`, read-only): return full `AvenueRecord` dict including `history`, plus computed `effective_validity`, `validity_warnings` (checking linked `run_ids`, `finding_ids` including `"refuted"`, and `effective_premises` when `bathos.premises` is available). Raises `AvenueNotFoundError` (`BathosErrorCode.AVENUE_NOT_FOUND`) if absent.
    5. `avenue_list` (`bth avenue list`, read-only): list avenues with optional filters (`status`, `strength`, `needs_recheck_only`, `include_untested`), returning counts by status plus per-avenue dynamic `effective_validity`.
    6. `avenue_validate` (`bth avenue validate`, read-only): validate `.bth/closures.toml` schema, `supersedes` acyclicity, and optional `--check-links` resolution; returns `{"ok": bool, "errors": [...], "warnings": [...], "count": int}` (and sets `"error"` when invalid).
  - Add dedicated `BathosErrorCode` values (`AVENUE_NOT_FOUND`, `AVENUE_ALREADY_EXISTS`, `AVENUE_VALIDATION_ERROR`, `AVENUE_REOPEN_REASON_REQUIRED`), `RESOLUTION_HINTS`, `BathosError` subclasses (`AvenueError`, `AvenueNotFoundError`, `AvenueAlreadyExistsError`, `AvenueValidationError`, `AvenueReopenReasonRequiredError`), and `EXCEPTION_TO_CODE` entries in `src/bathos/errors.py`.
  - Wire `validate_closures` into `lint_project` (`src/bathos/linter.py`) when `<project_root>/.bth/closures.toml` exists: emit `IssueSeverity.ERROR` (`issue="closure_invalid"`) on schema/dangling-`supersedes` violations and `IssueSeverity.WARNING` (`issue="closure_needs_recheck"` / `"closure_unlinked_finding"`) on hidden supporting runs or unresolved/refuted linked findings.

- **FR-3**: Implement offline-safe branch-aware file and catalog ancestry detection (`src/bathos/branch_records.py`).
  - **Class A — Off-HEAD branch artifact detection (`scan_branch_artifacts`)**:
    - Resolve git workspace via `git -C <root> rev-parse --show-toplevel`, `HEAD` SHA (`git rev-parse --verify HEAD`), and current branch (`git symbolic-ref --short -q HEAD`, setting `head_branch = "(detached)"` when detached), stripping `_GIT_REPO_LOCATION_ENV_VARS` (`src/bathos/git.py:40-47`). If not a git repo, `git` is missing, or `HEAD` is unborn, return `BranchArtifactScan(git_available=False, reason=..., artifacts=[])` cleanly without raising.
    - Parse optional `.bth.toml [branch_awareness]` (registered in `PROJECT_CONFIG_TABLES` in `src/bathos/stoichiometry.py:47-62`): `include_remotes` (default `["origin"]`), `max_refs` (default `64`), `extra_globs` (default `[]`), and `timeout_s` (default `5.0`).
    - Enumerate unmerged local and configured remote-tracking branches using `git for-each-ref --no-merged=HEAD --sort=-committerdate --format=%(refname)%00%(objectname) refs/heads <refs/remotes/<remote>>...`, skipping symbolic `*/HEAD` pointers, deduplicating identical tip SHAs (noting all matching ref names on each entry), and capping at `max_refs` (emitting a `refs_truncated` advisory notice when exceeded, after prioritizing most recently committed refs).
    - Compute full path sets without glob pathspecs on `git ls-tree` (since `git ls-tree` treats `--` pathspecs as literal prefixes rather than globs and rejects `:(glob)` with exit 128): run `git ls-tree -r --name-only -z HEAD` once to build `head_paths`. For each distinct unmerged tip SHA, run `git ls-tree -r --name-only -z <sha>` (preferring `git diff-tree -r --no-commit-id --name-only -z --diff-filter=A HEAD <sha>` when direct comparison suffices, or set-differencing full `ls-tree -z` output in Python), prune `tests/fixtures/**` and `.bth/cache/**`, and match in Python against the 5 artifact categories (or `extra_globs`), reporting any matching path NOT in `head_paths`:
      - `finding`: `.bth/findings/*.toml`
      - `closure`: `.bth/closures.toml`, `.bth/closures/*.toml`
      - `verdict`: `**/*.bth.postmortem.toml`, `**/*.claim.toml`, `**/*.claim.bth.toml`, `**/*.attestation.bth.toml`, `.bth/charter.toml`, `**/verdicts/*.md`, `**/verdicts/*.toml`
      - `decision`: `.praxia/docs/decisions/**/*.md`, `.bth/docs/**/*.md` (excluding `*/archive/*`)
      - `sidecar`: `**/*.bth.toml` (excluding `.bth.toml` root config, `*.bth.lock.toml`, `*.parity.bth.toml`, `*.discrepancies.bth.toml`, `.bth/log/**`, `.bth/cache/**`, `tests/fixtures/**`)
    - Catch `subprocess.TimeoutExpired` per git subprocess call and record `"scan_timed_out"` in `notices` / `branch_warnings` cleanly without crashing.
    - When `.bth/closures.toml` exists on BOTH `HEAD` and an unmerged branch with differing blob SHA (`git rev-parse <sha>:.bth/closures.toml` != `HEAD:.bth/closures.toml`), parse both TOMLs in memory via `tomllib` (no checkout/disk mutation) and report any `avenue_id` present on the other branch absent from `HEAD` or carrying a different status as a `closure_divergence` warning.
    - Optional `include_history: bool = False` (`--all-history` on `bth check`): run bounded `git log` over `refs/heads` and configured `refs/remotes/<remote>/*` (`--diff-filter=A --not HEAD --max-count=500 --name-only -z --format=`, omitting glob pathspecs and filtering/pruning the `-z` output in Python identically to `scan_branch_artifacts`, respecting `timeout_s`) to surface files added and later deleted on unmerged branches, clearly tagged `deleted_on_branch=True`.
  - **Class B — Off-HEAD catalog ancestry detection (`scan_catalog_branch_ancestry`)**:
    - Determine `project_slug` from `resolve_workspace(project_root).slug` (or explicit `project` filter). If `project_slug` is `None` (unaffiliated directory), skip catalog ancestry scanning with an advisory `"unaffiliated_workspace_skipped"` notice rather than comparing foreign projects' runs against local `HEAD`.
    - Check `is_shallow = (git rev-parse --is-shallow-repository == "true")` once per scan and memoize `git cat-file -t <sha>` + `git merge-base --is-ancestor <sha> HEAD` results per unique SHA within one scan so thousands of runs sharing a few commits incur only O(unique SHAs) subprocess calls.
    - **Runs**: scan project runs (`list_runs(..., project=project_slug, limit=_UNBOUNDED_SCAN_LIMIT)`), skipping hidden validity states (`void`/`superseded`/`archived`/`affected` via `resolve_validity`) by default (`exclude_hidden: bool = True`, recording `excluded_hidden_count` in `notices`; pass `--include-hidden-runs` / `exclude_hidden=False` to inspect hidden runs too). Classify each run's `git_hash`:
      - empty / `"unknown"` / `"nogit"` -> `unverifiable_commit` (not flagged as off-branch; already covered by `UNKNOWN_CODE` in `check_runs`)
      - commit object missing (`git cat-file -t <sha> != "commit"`), OR (`is_shallow == True` and `merge-base --is-ancestor` returns `rc == 1`), OR `rc >= 2` / `TimeoutExpired` -> **`commit_unresolvable_locally`** advisory (never falsely flagging shallow-boundary ancestors as `non_ancestor_run`!)
      - `is_ancestor == True` (`rc == 0`) -> `on_lineage` (even if `run.git_branch != current_branch`, e.g., merged feature branch — no false positive!)
      - `is_shallow == False` and `is_ancestor == False` (`rc == 1` on a locally resolvable commit) -> **`non_ancestor_run`** warning (`run_id`, `git_branch`, `git_hash`, `stage_name`, `outcome`, actionable hint)
    - **Campaigns**: scan `list_campaigns(db, project_slug=project_slug, catalog_dir=catalog_dir)` and inspect active member runs (`campaign_runs` + cool `run.campaign_id`); emit a **`non_ancestor_campaign`** warning for each campaign having >= 1 `non_ancestor_run` member (listing affected `run_ids`, `branches`, `campaign_status`).
    - **Citations**: extend `DocCitations` and `doc_store.extract_doc_citations` (`src/bathos/doc_store.py:380-456`) with `avenue_ids: tuple[str, ...]` (matching `avenue:<id>` and frontmatter `avenues`/`avenue_ids`). Scan active citations on `HEAD` from: (1) tracked decision docs read **at `HEAD`** via `git ls-tree` + `git show HEAD:<path>` (skipping docs whose frontmatter `status in {"superseded", "archived", "void"}`), (2) `.bth/findings/*.toml` (`supporting_runs`), and (3) `.bth/closures.toml` (`run_ids`, `finding_ids`, `verdict_ids`). Whenever a `HEAD` doc/finding/closure cites:
      - a `run_id` or `campaign_id` flagged as `non_ancestor_run` / `non_ancestor_campaign`, OR
      - a `finding_id` / `avenue_id` absent from `HEAD` but discovered in Class A on another branch,
      emit an explicit **`off_head_citation`** warning naming the citing source (`doc_path` / `finding_slug` / `avenue_id`), cited target, and source branch/commit.

- **FR-4**: Integrate closure register highlights and branch-aware warnings into `bth session-start` (`src/bathos/session_start.py`, `src/bathos/mcp.py`).
  - Extend `generate_session_start_cache(catalog_dir=None, workspace_root=None, byte_cap=2048, include_branches=True, include_avenues=True)` (`src/bathos/session_start.py:127`) to:
    1. Read `.bth/closures.toml` (when present) via `list_avenues(..., check_validity=True)` and format up to 3 compact non-`UNTESTED` closure lines (prioritizing `needs_recheck`, `CLOSED-MECHANISM`, `VOID`, `CLOSED-SCOPED`, `COMPARATOR-ONLY`, `POSITIVE`, `PARKED`), avoiding `! ` prefix collision with `! ALERT:`:
       `? AVENUE RECHECK: '<id>' (supporting evidence invalid/hidden)`
       `x CLOSED-MECHANISM: '<id>' (<limiting_mechanism_short>)`
       `~ CLOSED-SCOPED: '<id>' [n=<n>, model=<model>, regime=<regime>]`
    2. Run `scan_branch_records(workspace_root, catalog_dir)` (when `include_branches=True`, respecting `timeout_s` and zero network calls) and format at most 2 compact, grouped branch-awareness lines:
       `~ BRANCH FILES: <k> off-HEAD record(s) on <branch_list> (e.g. <sample_paths>) — run 'bth check'`
       `~ BRANCH RUNS: <n_runs> run(s), <n_campaigns> campaign(s), <n_cites> citation(s) off-HEAD ancestor — run 'bth check'`
    3. Preserve the existing `_pack_within_budget` priority invariant (`! ALERT:` -> `? NEEDS RECHECK:` -> `* SETTLED:` -> `o OPEN:`): pack `alerts`, `needs_recheck`, `settled`, and `open_items` FIRST, then pack bounded `avenue_lines` (max 3 lines) and `branch_lines` (max 2 lines) in the remaining tail budget so branch/avenue summaries can NEVER evict or starve `* SETTLED:` or `o OPEN:` items (`test_ac_p2_08`).
    4. Return additive keys in `generate_session_start_cache` and `session_start_tool` (`branch_warnings`, `branch_warning_count`, `avenue_summary`) alongside `message`, `hookSpecificOutput`, `path`, `byte_count`, and add `project_root: str = ""`, `include_branches: bool = True`, `include_avenues: bool = True` identically to both `session_start_tool` and `mcp_session_start_tool` (`src/bathos/mcp.py:1194-1210`).
    5. Leave `src/bathos/hooks/session_start_hook.py` fast-path cache-reader logic untouched (`<15ms` stdlib-only read of `.bth/cache/session_start.json`).

- **FR-5**: Integrate branch-aware warnings into `bth check` (`src/bathos/mcp.py`, `src/bathos/cli_render.py`).
  - Add `check_branches: bool = True`, `strict_branches: bool = False`, `all_branch_history: bool = False`, and `include_hidden_runs: bool = False` parameters identically to `check_tool` (`src/bathos/mcp.py:2563`) and `mcp_check_tool` (`src/bathos/mcp.py:4769`).
  - When `check_branches=True` (default): run `scan_branch_records(proj_root, cat_dir, include_history=all_branch_history, exclude_hidden=not include_hidden_runs)` and populate additive keys on `check_tool`'s response dict:
    - `branch_records`: full structured dict (`git_available`, `head_sha`, `head_branch`, `is_shallow`, `off_head_files`, `non_ancestor_runs`, `non_ancestor_campaigns`, `off_head_citations`, `unresolvable_commits`, `notices`)
    - `branch_warnings`: `list[str]` of explicit, human-actionable warnings with remediation commands (e.g., `git show <branch>:<path>`, `bth avenue show`, `bth check --status-filter ...`)
    - `branch_warning_count`: `int`
  - Update `src/bathos/cli_render.py:render_or_exit` (`lines 46-57`) to emit `branch_warnings` via a dedicated `_print_branch_warning_block(result["branch_warnings"])` (distinct from `_print_warning_block`'s blast-radius header) to `sys.stderr` **BEFORE** the `if error: ... sys.exit(1)` check, so `branch_warnings` always surface on stderr even when another error or `--strict-branches` triggers exit `1`, while keeping stdout JSON parseable.
  - Preserve default non-blocking behavior (`exit_code == 0` when only `branch_warnings` exist); when `strict_branches=True` and `branch_warning_count > 0`, append to `error_parts` so `result_dict["error"]` is set and CLI exits `1`.
  - When `check_branches=False` or when `proj_root` is non-git (e.g., cluster node without `.git` or missing `git` binary), omit errors cleanly (`branch_warning_count == 0`, `git_available == False` notice) without altering exit codes or existing `results` (`STALE`/`OK`/`DIRTY_RUN`/`UNKNOWN_CODE`).

- **FR-6**: Define clean composition boundaries for `#3352`, `#3353`, and `#3284`.
  - Keep `bathos.closures` and `bathos.branch_records` zero-coupling public library modules with stable, typed return structures (`AvenueRecord.to_dict()`, `BranchRecordsReport.to_dict()`), explicit `.bth.toml [branch_awareness]` extension points (`extra_globs`, `include_remotes`, `max_refs`, `timeout_s`), and `schema_version = "1.0"` forward-compatibility rules.
  - Do not hardcode dependencies on unshipped `#3352`, `#3353`, or `#3284` modules; emit structured telemetry events (`avenue.recorded`, `avenue.updated`, `avenue.reopened`, `branch_records.scanned`) so downstream automation/hooks can observe or trigger on them cleanly.

## Acceptance

- [FR-1] `uv run pytest tests/test_closures.py -k "schema or scope or validation or atomic"`
- [FR-2] `uv run pytest tests/test_closures.py tests/test_cli_closures.py tests/test_errors.py tests/test_linter.py tests/test_mcp_wire_completeness.py tests/test_mcp_signature_contracts.py -k "avenue or closures or errors or wire or signature"`
- [FR-3] `uv run pytest tests/test_branch_records.py -k "off_head_files or ancestor or citations or offline or shallow"`
- [FR-4] `uv run pytest tests/test_findings_p2.py tests/test_branch_records.py tests/test_mcp_signature_contracts.py -k "session_start or branch or signature"`
- [FR-5] `uv run pytest tests/test_checker.py tests/test_cli.py tests/test_branch_records.py tests/test_mcp_signature_contracts.py -k "check or branch"`
- [FR-6] `uv run ruff check src/ tests/ && uv run ty check src/`

## Assumptions

| id | text | load_bearing | status | evidence |
|---|---|---|---|---|
| A1 | `findings.py` stores per-question TOML files in `<fs_root>/.bth/findings/*.toml` (with statuses including `"open"`, `"tentative"`, `"settled"`, `"superseded"`, `"refuted"`, `"needs-recheck"`), resolves hidden-run `needs-recheck` dynamically at read time without mutating disk, and enforces reopen guards via `FindingReopenReasonRequiredError`. | yes | verified | `src/bathos/findings.py:47-135,164-198,219-249` |
| A2 | `session_start.py` builds `<main_root>/.bth/cache/session_start.json` within `byte_cap=2048` in priority order (`! ALERT:` < `? NEEDS RECHECK:` < `* SETTLED:` < `o OPEN:`), and `session_start_hook.py` reads that cache in `<15ms` without running git/DB queries. | yes | verified | `src/bathos/session_start.py:104-164`, `src/bathos/hooks/session_start_hook.py:18-87`, `tests/test_findings_p2.py:351-510` |
| A3 | `check_tool` (`src/bathos/mcp.py:2563`) returns JSON dicts rendered by `cli_render.render_or_exit` (`src/bathos/cli_render.py:35-64`), where `sys.exit(1)` currently executes at line 53 before `_print_warning_block` (`74-84`), so `branch_warnings` must be emitted before `if error:`. | yes | verified | `src/bathos/mcp.py:2562-2749,4767-4792`, `src/bathos/cli_render.py:35-85`, `tests/test_cli.py:217-318` |
| A4 | `Run` stores `git_hash` and `git_branch` in both cool Parquet and warm/index `runs` tables, `Campaign` resolves member runs via `campaign_runs` / `run.campaign_id`, and `doc_store.extract_doc_citations` (`src/bathos/doc_store.py:380-455`) currently extracts `run_ids`/`campaign_ids`/`finding_ids` (requiring additive `avenue_ids`). | yes | verified | `src/bathos/schema.py:201-202`, `src/bathos/campaigns.py:43-61,2367-2387`, `src/bathos/doc_store.py:380-455,482-503` |
| A5 | `blast_radius._is_ancestor` (`src/bathos/blast_radius.py:395-436`) maps `"unknown"`/`"nogit"` and shallow `rc=1` to `False` rather than `unverifiable_commit`/`commit_unresolvable_locally`, so `branch_records.py` needs its own shallow-aware `git rev-parse --is-shallow-repository` + `git cat-file -t` helper while reusing `_GIT_REPO_LOCATION_ENV_VARS` (`src/bathos/git.py:40-63`). | yes | verified | `src/bathos/blast_radius.py:395-436`, `src/bathos/git.py:40-63` |
| A6 | `resolve_validity` (`src/bathos/validity.py:850-857`) resolves 8..35-char prefixes with `LIMIT 1` (ignoring `<8`-char and ambiguous prefixes), so `closures.py` must validate run prefixes unambiguously via `lookup_run` before passing full IDs to `resolve_validity`; all CLI/MCP tools must register identically in `mcp.py`, `cli_cyclopts.py`, and `errors.py`. | yes | verified | `src/bathos/validity.py:840-865`, `src/bathos/cli_cyclopts.py:56-165`, `src/bathos/mcp.py:8886-9004`, `tests/test_mcp_wire_completeness.py:50-113`, `tests/test_errors.py:56-76` |
| A7 | Debt items `#3352`, `#3353`, and `#3284` live in the `praxia` PostgreSQL `tech_debt` store (unavailable in this sandbox), so their exact schemas cannot be inspected here; decoupling via stable JSON/TOML contracts and `.bth.toml` globs keeps composition clean. | no | unverified | `praxia debt list --ids 3350,3351,3352,3353,3284` failed with `connection_failed` (`DATABASE_URL` unset) |

## Prior art

- `src/bathos/findings.py:47-690` — `.bth/findings/*.toml` TOML CRUD, dynamic `resolve_finding_status` (`needs-recheck`), and `FindingReopenReasonRequiredError` reopen guard.
- `src/bathos/campaign_edges.py:356-362` — `fcntl.flock` concurrency serialization pattern (`_edge_write_lock`).
- `src/bathos/charter.py:66-100` — `.bth/charter.toml` workspace-local TOML registry with strict schema validation and deterministic serialization.
- `src/bathos/session_start.py:40-164` & `src/bathos/hooks/session_start_hook.py:18-90` — pre-computed `.bth/cache/session_start.json` within `2048`-byte budget and `<15ms` stdlib-only hook reader.
- `src/bathos/checker.py:45-116` & `src/bathos/mcp.py:2562-2749` — `check_runs`, `check_tool`, and multi-surface diagnostics (`check_outputs`, `check_stoichiometry`, `find_overridden_decision_docs`).
- `src/bathos/cli_render.py:35-85` — `render_or_exit` and `_print_warning_block` stderr warning emission without breaking JSON stdout.
- `src/bathos/blast_radius.py:395-436` & `src/bathos/bearings/packet.py:91-104,339-344` — `git merge-base --is-ancestor` and pinned-config git subprocess helpers.
- `src/bathos/doc_store.py:324-503` — `extract_doc_citations` and `_scan_doc_directories` across `.bth/docs` and `.praxia/docs/decisions`.
- `src/bathos/linter.py:322-437` — `lint_project` extensibility for project-level checks.

## Risks

| Risk | Mitigation |
|---|---|
| `session_start` 2048-byte budget overflows with off-HEAD branch files or many avenues, truncating `* SETTLED:` or `o OPEN:` findings and failing `test_ac_p2_08`. | Pack `~ AVENUE` (max 3 lines, using `? AVENUE RECHECK:` instead of `! `) and `~ BRANCH` (max 2 lines) strictly **after `o OPEN:`** so `! ALERT:` < `? NEEDS RECHECK:` < `* SETTLED:` < `o OPEN:` are never starved, and test ordering invariants in `tests/test_findings_p2.py`. |
| Shared multi-project `~/.bth/catalog/` causes `bth check` in project A to falsely flag project B's runs as `non_ancestor_run` against project A's `HEAD`, or shallow clones trigger false-positive `rc=1` failures. | Filter catalog runs/campaigns by `project_slug`, skip hidden runs by default (`exclude_hidden=True`), check `git rev-parse --is-shallow-repository` + `git cat-file -t` so shallow `rc=1` classifies as `commit_unresolvable_locally`, and skip unaffiliated workspaces with a notice. |
| Large repos or 64 lexicographical refs stall `ls-tree` or silently drop recent unmerged branches, or unreachable `origin` remotes break cluster nodes. | Never invoke `git fetch` or network commands; use `--sort=-committerdate` on `for-each-ref`, pathspec-scope `ls-tree` to artifact directories (pruning `tests/fixtures/**` and `.bth/cache/**`), respect `[branch_awareness]` in `--all-history`, handle `TimeoutExpired` via `"scan_timed_out"` notice, and handle detached/unborn `HEAD` and missing `git` cleanly. |
| Concurrent writes race on `.bth/closures.toml`, or agents bypass reopen discipline via `CLOSED-MECHANISM -> CLOSED-SCOPED`, in-place `limiting_mechanism` mutation, or `avenue_record --supersedes`. | Serialize all `.bth/closures.toml` mutations with `fcntl.flock` + `os.replace`, enforce `reopen_reason` on any status transition out of closed/void OR in-place closure-field mutation OR `supersedes`/duplicate creation over a closed avenue, and validate `supersedes` existence/acyclicity and dangling links. |
| Changing `bth check` exit code or stdout schema breaks existing CLI/MCP tests (`test_cli.py`, `test_mcp_server.py`, `test_mcp_signature_contracts.py`). | Keep `branch_warnings` advisory (exit code `0`) unless `--strict-branches` is passed, emit `branch_warnings` to `stderr` in `cli_render.render_or_exit` before `if error: sys.exit(1)`, keep stdout JSON keys strictly additive, and mirror every new parameter across `check_tool`/`mcp_check_tool` and `session_start_tool`/`mcp_session_start_tool`. |

## Negative Controls & Required Test Matrix

1. **Vocabulary, `supersedes`, & required-field enforcement (`tests/test_closures.py`)**:
   - Reject any `status` outside the 7-member vocabulary (`"CLOSED"`, `"REJECTED"`, `"DONE"`, lowercase `"positive"`) with `AvenueValidationError`.
   - Reject `CLOSED-MECHANISM` lacking `limiting_mechanism`, `reopen_condition`, linked evidence IDs, or with `evidence_strength in {"none", "spike"}`.
   - Reject `CLOSED-SCOPED` lacking `scope` (`n`/`model`/`regime`), or supplying `scope.n = True` (boolean) or `scope.n = -1`.
   - Reject nonexistent or cyclic `supersedes`, `<8`-char or ambiguous `run_ids` prefixes under `check_links=True`, and dangling `run_ids`/`verdict_ids` on `CLOSED-MECHANISM`.
2. **Reopen guard, mutation bypasses, concurrency, & immutable history (`tests/test_closures.py`, `tests/test_cli_closures.py`)**:
   - Attempting `bth avenue reopen <id>`, `bth avenue update <id> --status UNTESTED`, `bth avenue update <id> --status CLOSED-SCOPED` (from `CLOSED-MECHANISM`), in-place mutation of `limiting_mechanism`/`reopen_condition`/`scope` on a closed avenue, OR `bth avenue record --supersedes <closed_id>` with empty/whitespace `reopen_reason` MUST fail with `AvenueReopenReasonRequiredError` (`error_code == "avenue_reopen_reason_required"`, exit 1), leaving `.bth/closures.toml` unmodified.
   - Successful reopen with `--reason "..."` MUST preserve the prior closure entry inside `[[avenues.history]]`; concurrent `record_avenue`/`update_avenue` calls under `flock` lose zero writes.
3. **Read-time hidden-run / refuted-finding validity & non-mutation (`tests/test_closures.py`)**:
   - An avenue with `status = "POSITIVE"` whose `run_ids` are all voided/superseded, or a closed avenue whose linked `finding_ids` resolve to `"needs-recheck"`, `"superseded"`, or `"refuted"`, MUST dynamically report `effective_validity == "needs_recheck"` in `avenue_show` / `avenue_list` / `session_start` while leaving `.bth/closures.toml` bytes on disk unchanged.
4. **Off-HEAD branch files & ancestor-vs-non-ancestor discrimination (`tests/test_branch_records.py`)**:
   - Temp git repo with `.bth/findings/other.toml`, `.bth/closures.toml`, `.praxia/docs/decisions/d.md`, `.bth/claims/c.claim.toml`, and `scripts/experiments/e.bth.toml` committed only on unmerged local branch `feat/x` and `refs/remotes/origin/exp-y`: `bth check` and `bth session-start` MUST report all 5 off-HEAD paths with their branch names (ignoring `tests/fixtures/` and `.bth/cache/`), and `--sort=-committerdate` ensures the newest unmerged branches are never truncated behind 64 older refs.
   - Merged branch commit (`is-ancestor == True`, even with `run.git_branch != HEAD` branch): MUST NOT emit `non_ancestor_run`.
   - Unmerged commit (`is-ancestor == False`, `rc == 1` in non-shallow repo): MUST emit `non_ancestor_run`, `non_ancestor_campaign` (when linked to a campaign), and `off_head_citation` (when cited by a non-superseded decision doc at `HEAD`, finding, or closure, including `avenue:<id>` citations), while leaving `bth check` exit code `0` unless `--strict-branches` is passed (and still printing `branch_warnings` to `stderr` even when `stale_count > 0` or `--strict-branches` exits `1`).
   - Foreign-project run in shared catalog and hidden/voided local runs (by default): MUST NOT be flagged as `non_ancestor_run`.
5. **Offline / cluster / shallow-clone / timeout resilience (`tests/test_branch_records.py`)**:
   - Non-git directory, repo with zero commits (unborn `HEAD`), detached `HEAD`, repo with no `origin` remote, shallow clone (`--depth=1` returning `rc=1` on shallow-boundary ancestor or `rc=128` on missing SHA), `subprocess.TimeoutExpired`, and mocked missing `git` binary MUST all complete `bth session-start` and `bth check` cleanly without raising, false-positiving `non_ancestor_run`, or flipping exit codes to `1`.
6. **Contract & priority preservation (`tests/test_findings_p2.py`, `tests/test_mcp_wire_completeness.py`, `tests/test_mcp_signature_contracts.py`, `tests/test_errors.py`)**:
   - `session_start` output with `! ALERT:`, `? NEEDS RECHECK:`, `* SETTLED:`, `o OPEN:`, plus bounded branch and avenue summaries MUST remain `<= 2048` bytes, never starve `* SETTLED:` or `o OPEN:`, avoid `! ` alert collision, and preserve `! ALERT:` < `? NEEDS RECHECK:` < `* SETTLED:` < `o OPEN:`.
   - Every new `BathosErrorCode` and `Avenue*Error` passes `tests/test_errors.py`; all 6 `avenue_*` tools and updated `check` / `session_start` wrappers pass `test_mcp_wire_completeness.py` and `test_mcp_signature_contracts.py`.

## File Ownership

| Scope | Files | Notes |
|---|---|---|
| Closure register core | `src/bathos/closures.py` (new) | `.bth/closures.toml` schema, validator, `flock` atomic writer, reopen guard, read-time validity & prefix resolution |
| Branch-aware detection engine | `src/bathos/branch_records.py` (new), `src/bathos/doc_store.py`, `src/bathos/stoichiometry.py` | Offline git `for-each-ref --sort=-committerdate` + pathspec `ls-tree`, shallow-safe ancestry, `avenue_ids` in `DocCitations`, `"branch_awareness"` in `PROJECT_CONFIG_TABLES` |
| Errors, linter, rendering | `src/bathos/errors.py`, `src/bathos/linter.py`, `src/bathos/cli_render.py` | `BathosErrorCode.AVENUE_*`, `validate_closures` lint hook, pre-exit stderr `branch_warnings` block |
| Session-start, check, CLI & MCP | `src/bathos/session_start.py`, `src/bathos/mcp.py`, `src/bathos/cli_cyclopts.py` | `session_start` + `check` integration (`check_branches`, `strict_branches`, `all_branch_history`, `include_hidden_runs`), 6 `avenue_*` CLI+MCP tools |
| Tests | `tests/test_closures.py` (new), `tests/test_cli_closures.py` (new), `tests/test_branch_records.py` (new), `tests/test_findings_p2.py`, `tests/test_cli.py`, `tests/test_linter.py` | Unit, CLI, MCP contract, negative-control, concurrency, and offline/shallow/timeout resilience tests |
| Untouched | `src/bathos/hooks/session_start_hook.py`, `src/bathos/schema.py`, `src/bathos/index.py`, `src/bathos/findings.py`, `src/bathos/export.py`, `src/bathos/parity/**`, `.praxia/docs/INDEX.md` | Explicit scope and architectural boundaries |

## Open Questions for Owner Sign-Off

1. **Q1 (`bth run` / `bth submit` gating in `#3352` / `#3353` / `#3284` against `CLOSED-MECHANISM` avenues)**: FR-1 sets the `CLOSED-MECHANISM` evidence floor to `{"exploratory", "calibrating", "confirmatory", "mechanistic-proof"}` (rejecting `"none"` and `"spike"`). Should `#3352`/`#3353`/`#3284` later warn or hard-block `bth run` / `bth submit` when an experiment sidecar references a `CLOSED-MECHANISM` avenue without a reopen record?
2. **Q2 (Modified-on-branch `.bth/findings/*.toml` content divergence vs `.bth/closures.toml`)**: FR-3 inspects content-divergent `.bth/closures.toml` across `HEAD` and unmerged branches (`closure_divergence`) while limiting other categories to files missing from `HEAD`. Should `.bth/findings/*.toml` content divergence on unmerged branches also emit a `finding_divergence` warning, or stay limited to missing-from-`HEAD` findings to keep noise low?
3. **Q3 (`bth check` default exit code for `off_head_citation`)**: FR-5 keeps `branch_warnings` advisory (`exit_code == 0`, stderr warning + JSON keys) by default and gates exit `1` behind `--strict-branches`. Should `off_head_citation` (where a `HEAD` decision doc explicitly cites an unmerged/non-ancestor run) fail `bth check` with exit `1` by default, or remain behind `--strict-branches`?
4. **Q4 (Artifact globs for `#3352`, `#3353`, `#3284`)**: Are there additional project-specific verdict, register, or review file patterns introduced by `#3352`, `#3353`, or `#3284` (beyond `.bth/findings/*.toml`, `.bth/closures.toml`, `*.bth.postmortem.toml`, `*.claim.toml`, `*.attestation.bth.toml`, `.praxia/docs/decisions/**/*.md`, `.bth/docs/**/*.md`, `**/verdicts/*`, and `*.bth.toml` sidecars) that should be included in the built-in `#3351` defaults rather than `.bth.toml [branch_awareness] extra_globs`?

## Tasks

### Task 1: Closure register core (`#3350`, `FR-1`, `FR-2`)
1. Implement `src/bathos/closures.py` (`AvenueRecord`, `AvenueScope`, `AvenueTransition`, `.bth/closures.toml` parser/`flock` atomic writer, 7-state vocabulary, expanded reopen/mutation guard, `supersedes` validation, unambiguous `lookup_run` prefix resolution, and read-time validity integration including `"refuted"` findings).
2. Add `BathosErrorCode.AVENUE_*`, `RESOLUTION_HINTS`, `Avenue*Error` subclasses, and `EXCEPTION_TO_CODE` entries in `src/bathos/errors.py`.
3. Register the 6 dual-wired `avenue_*` CLI/MCP tools in `src/bathos/mcp.py` (`_WIRED`) and `src/bathos/cli_cyclopts.py` (`expected=`), and hook `validate_closures` into `src/bathos/linter.py`.
4. Add unit, CLI, concurrency, and negative-control tests in `tests/test_closures.py` and `tests/test_cli_closures.py`.

### Task 2: Branch-aware file & catalog ancestry engine (`#3351`, `FR-3`)
1. Implement `src/bathos/branch_records.py` (`scan_branch_artifacts`, `scan_catalog_branch_ancestry`, `scan_branch_records`, `.bth.toml [branch_awareness]` config parsing) with `--sort=-committerdate`, pathspec-scoped `ls-tree`, `project_slug` scoping, hidden-run exclusion (`exclude_hidden`), shallow-safe `is-shallow-repository` + `cat-file -t` + memoized `merge-base --is-ancestor`, and `TimeoutExpired` / detached-`HEAD` resilience; add `avenue_ids` to `doc_store.extract_doc_citations` and `"branch_awareness"` to `PROJECT_CONFIG_TABLES` (`src/bathos/stoichiometry.py`).
2. Add unit and negative-control tests in `tests/test_branch_records.py` covering local branches, `origin/*` tracking refs, merged vs unmerged commits, foreign-project isolation, shallow clones (`rc=1`), detached/unborn `HEAD`, timeouts, and missing `git`.

### Task 3: `bth session-start` & `bth check` wiring + contract verification (`FR-4`, `FR-5`, `FR-6`)
1. Wire closure highlights and branch-aware summaries into `src/bathos/session_start.py` (`generate_session_start_cache`, packed strictly after `o OPEN:` without `! ` collision) and `session_start_tool` / `mcp_session_start_tool` (`src/bathos/mcp.py`), preserving `byte_cap` and `test_findings_p2.py` ordering invariants.
2. Wire `check_branches`, `strict_branches`, `all_branch_history`, and `include_hidden_runs` into `check_tool` / `mcp_check_tool` (`src/bathos/mcp.py`) and pre-exit stderr `_print_branch_warning_block` emission into `src/bathos/cli_render.py`.
3. Verify full test, lint, and type-check suites (`tests/test_closures.py`, `tests/test_cli_closures.py`, `tests/test_branch_records.py`, `tests/test_findings_p2.py`, `tests/test_checker.py`, `tests/test_cli.py`, `tests/test_errors.py`, `tests/test_mcp_wire_completeness.py`, `tests/test_mcp_signature_contracts.py`, `ruff`, `ty`).

## Diagram

```mermaid
flowchart LR
  subgraph S3350["#3350 Closure Register (.bth/closures.toml)"]
    AV["bth avenue record / update / reopen / show / list / validate"] --> TOML[".bth/closures.toml (flock + 7 states + history)"]
    TOML --> VAL["Read-time validity + link check (findings.py & validity.py)"]
  end
  subgraph S3351["#3351 Branch-Aware Records (offline-safe)"]
    GIT["git for-each-ref --sort=-committerdate + pathspec ls-tree"] --> SCAN["scan_branch_records()"]
    CAT["Catalog runs/campaigns/HEAD citations + shallow-safe ancestry"] --> SCAN
    TOML --> SCAN
  end
  VAL --> SS["bth session-start (.bth/cache/session_start.json <= 2048B, tail-packed)"]
  SCAN --> SS
  SCAN --> CHK["bth check (pre-exit stderr warnings + JSON, --strict-branches)"]
```
