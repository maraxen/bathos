---
title: 'Ergonomic human-only CLI for confirmatory campaign gates (T2-32 / OWNER / commit-bound attestation)'
description: Specification for bathos Track C (#3633): wire-, file-, and git-compatible T2-32 campaign approval workflow (bth campaign approve / bth approve), OWNER identity bootstrap/verification, multi-SHA-256 bind: notes, annotated approval tags, human-only non-agent enforcement (no MCP mutation tool), read-only status inspection (bth campaign approval-status + MCP mirror), and integration hooks for bathos.closing (#6871) and team roles (#3324).
status: draft
task_id: 261130_human-campaign-approval-cli
date: '261130'
backlog_ids: ''
adversarial_review: ''
---
# Spec: Ergonomic human-only CLI for confirmatory campaign gates (T2-32 / `OWNER` / commit-bound attestation)

## Goal

Ship a first-class, human-only interactive campaign approval and read-only inspection workflow in `bathos` (`bth campaign approve`, `bth approve`, and `bth campaign approval-status` + read-only MCP `campaign_approval_status`) for technical debt `#3633`. It eliminates copy-pasted multi-KB shell blocks while remaining **100% wire-, file-, and git-compatible** with `aminx-ensemble`'s D21/AE-78/R8-02 approval machinery (`aminx_ensemble/campaign/approval.py`, `scripts/remote/approval_bind.py`) and `xtrax.loop.campaign_approval_gate` (`T2-32`), enforcing a non-interactive/MCP-bypass guard and `OWNER` git audit trail (`%ae%x00%ce`), surfacing Track B `[premises]` restrictions to the human signer, and exposing clean integration seams for `bathos.closing` (`#6871`) and team-composition roles (`#3324`).

## Non-goals

- Replacing or changing `bth gate stamp` / `bth gate status` (`src/bathos/gate.py`), which own BP-2 synthetic-recovery gates (`.bth/synthetic_recovery_ledger.json`).
- Exposing any executable MCP mutation tool (`campaign_approve` or similar) or non-interactive CLI bypass (`--yes`, `--force-non-interactive`, `--chair-token`) for T2-32 approvals — agents may generate `.request.toml` drafts and query read-only `campaign_approval_status`, never author or commit `<batch>.gates.toml`, `OWNER`, or approval tags.
- Defending against a local OS process running under the human owner's own UID/PTY forging `git config` or `env -u` (which requires OS user isolation or SSH/GPG commit/tag signature verification; see Open Question Q4).
- Modifying files in `aminx-ensemble`, `xtrax`, or `.praxia/docs/INDEX.md` or anything under `src/bathos/parity/`.
- Replacing `aminx-ensemble`'s declarative `campaigns/*.toml` schema (`aminx_ensemble.campaign.schema`) with `bathos`'s `index.db` `Campaign` table; `bathos` reads declarative campaign/request/gate files in-repo while optionally cross-linking matching `campaign_id` rows in `index.db`.
- Implementing the full `#3324` people/roles registry (`project_status.toml` / `awaiting` ledger) inside this track; this spec provides only the `resolve_owner_identity()` seam and read-only `owner`/`awaiting` fields.

## Functional requirements

- FR-1: **Exact Wire, File, and Git Contract Compatibility (`T2-32` / `OWNER` / `bind:` / Annotated Tag).**
  `src/bathos/approval.py` MUST read and emit artifacts byte- and schema-compatible with `aminx_ensemble.campaign.approval`, `scripts/remote/approval_bind.py`, and `xtrax.loop.campaign_approval_gate`:
  - **Repository layout** (paths relative to `repo_root`, configurable via `.bth.toml [campaign.approval]` with `aminx-ensemble` defaults):
    - Requests: `<approvals_dir>/<batch>.request.toml` (default `campaigns/approvals/<batch>.request.toml`).
    - Gates directory: `<approvals_dir>/gates/` (default `campaigns/approvals/gates/`).
    - Owner file: `<approvals_dir>/gates/OWNER`, strictly a single non-empty line `Name <email@example.com>` with a valid `<email>` address (reject multi-line files or missing `<email>`, never falling back to raw file contents), committed in git with last commit author and committer emails (`%ae`, `%ce`) equal to `<owner_email>`.
    - Gate ledger: `<approvals_dir>/gates/<batch>.gates.toml`.
    - Campaign declarations: `<campaigns_dir>/*.toml` (default `campaigns/*.toml`, optional when verifying directly from a `.request.toml` + explicit campaign path).
  - **`.request.toml` schema**:
    - Top-level: `batch: str`, `requested_at: str` (ISO-8601 UTC), `ttl_days: float` (reject `bool`, non-finite, or `<= 0`).
    - Array of tables `[[campaign]]`: `campaign_id: str`, `commit: str` (40-hex full SHA of `approved_commit` `C`), `campaign_sha256: str`, `sidecars: list[str]`, `sidecar_sha256: list[str]`, `script_sha256: list[str]` (from sidecar `script_path`/`script` only; `[]` when empty), `targets_sha256: str` (comma-separated 64-hex or `"none"`), `inputs_sha256: str` (comma-separated 64-hex or `"none"`), `proposed_note: str` (matching `aminx_ensemble.campaign.approval.format_bind_note` byte-for-byte, writing `script_sha256=` when `script_sha256` is empty, without injecting `layout[*].script` hashes into `script_sha256`; accept both `""` and `"none"` on read), `[campaign.budget]` (`n_members`, `node_profile`, `expected_wall_time`), and `[campaign.outcomes.<sidecar_rel>.<outcome_name>]` (preserving nested held outcomes verbatim).
  - **`<batch>.gates.toml` schema**:
    - Array of tables `[[gates]]`, strictly **1** `id = "T2-32"` entry per `event_ref == campaign_id` (rule R10-05; 0 raises `ApprovalMissingError` / alias `NoMatchingApprovalError`, >1 raises `ApprovalDuplicateError` / alias `DuplicateApprovalError`):
      - `id = "T2-32"`
      - `event_ref = "<campaign_id>"`
      - `attested_at = "<ISO-8601 UTC>"` (refuse future-dated timestamps `> now + 10m`)
      - `ttl_days = <float>` (must be present, not `bool`, finite, `> 0`)
      - `attested_by = "<Name <email>>"` (must match `OWNER` string or `<owner_email>`)
      - `note = "bind: campaign_sha256=...; sidecar_sha256=...; script_sha256=...; targets_sha256=...; inputs_sha256=...; approved_commit=..."`
  - **Commit-binding & identity verification (`verify_campaign_approval`)**:
    - Reject immediately if `XTRAX_FRESHNESS_SKIP_TTL` or `XTRAX_FRESHNESS_SKIP_PROBE` is set in `os.environ`.
    - Require `returncode == 0` on ALL git subprocess calls (`rev-parse`, `cat-file`, `merge-base`, `diff`, `log`, `status`), failing closed on any nonzero git error.
    - Parse `OWNER` (single line `Name <email>`) and verify via NUL-delimited `git log -1 --format=%ae%x00%ce` (fixing `approval.py`'s whitespace-split hazard) that both `OWNER` and `<batch>.gates.toml` were last committed by `owner_email` (author AND committer) and that the entire `<approvals_dir>/gates/` directory (`OWNER` and `<batch>.gates.toml`) has no uncommitted working-tree or index modifications against `HEAD` (when checking `HEAD`).
    - Verify `approved_commit` (`C`) is a full 40-hex commit SHA (`^[0-9a-f]{40}$` and `git cat-file -t C == "commit"`), is an ancestor of target commit `R` (`git merge-base --is-ancestor C R` with `rc == 0`), and `git diff --no-renames --name-status C R` (`rc == 0`) touches **only**: `<approvals_dir>/<batch>.request.toml` (`A`/`M`), `<approvals_dir>/gates/<batch>.gates.toml` (`A`/`M`), sibling batch files `<approvals_dir>/<other>.request.toml` (`A`/`M`) / `<approvals_dir>/gates/<other>.gates.toml` (`A`/`M`) (so sequential multi-batch approvals on a shared branch do not break earlier batches verified against `HEAD`), and `<approvals_dir>/gates/OWNER` **strictly add-only (`A`)** when `OWNER` did not exist at `C` — forbidding any modification/deletion (`M`/`D`/`R`/`T`) of `OWNER` or any file outside `<approvals_dir>/`, AND verifying via NUL-delimited `git log --format=%ae%x00%ce C..R -- <approvals_dir>/gates/` that EVERY commit touching `<approvals_dir>/gates/` in `C..R` was authored and committed by `owner_email`.
    - Resolve git symlinks at `C` via `_canonical_repo_path_at_commit` *before* `git cat-file blob C:<canon>` (fixing `approval_bind.py:280-285` symlink mismatch), recompute SHA-256 digests from git blobs at `C` for campaign TOML, declared sidecars, sidecar scripts, and every `layout[*].script`, and for `targets`/`inputs` hash from git blobs at `C` when tracked at `C` (falling back to working-tree files only when untracked/gitignored, failing closed if any declared `targets`/`inputs` file is missing). When verifying launch/approval against a live checkout, confirm working-tree files match `C` identically across campaign TOML, declared sidecars, sidecar scripts, targets, inputs, and every `layout[*].script`.
    - Enforce `now <= attested_at + timedelta(days=ttl_days)` (or explicit `check_time` in `[att_time, att_time + ttl_days]` for historical run-record verification).
  - **Annotated git tag**:
    - Format `<tag_prefix>/<batch>` (default `ae-approved/<batch>`, configurable via `.bth.toml [campaign.approval] tag_prefix` or `--tag-prefix`), created as an annotated tag (`git tag -a`) authored/committed as `OWNER` pointing to the approval commit.

- FR-2: **Core Verification, Request Building, and `.bth.toml` Config (`src/bathos/approval.py`, `src/bathos/config.py`).**
  Implement a clean, library-first module `src/bathos/approval.py` usable by CLI, `bathos.closing`, and downstream repos:
  - Expose `parse_request_toml(path)`, `parse_gates_toml(path)`, `parse_bind_note(note)`, `format_bind_note(...)`, `resolve_owner_identity(repo_root, approvals_dir)`, `verify_campaign_approval(...)`, `verify_batch_approval(...)`, `inspect_approval_status(...)`, `bootstrap_owner(...)`, and `approve_batch_request(...)`.
  - Support optional `[campaign.approval]` config in `.bth.toml` (loaded via `ProjectConfig` or helper in `src/bathos/config.py`, validating unknown keys fail-closed and registering `"campaign"` in `PROJECT_CONFIG_TABLES`): `approvals_dir` (default `"campaigns/approvals"`), `campaigns_dir` (default `"campaigns"`), `tag_prefix` (default `"ae-approved"`), and `default_ttl_days` (default `30.0`).
  - Provide `build_approval_request(...)` (library function for generating `.request.toml` drafts; agents may generate `.request.toml`, never `gates/` or `OWNER` files) so bathos-native projects without `aminx-ensemble` can also emit compliant `<batch>.request.toml` files without touching `gates/`.

- FR-3: **Human-Only Interactive Approval CLI (`bth campaign approve` and `bth approve`).**
  Register `bth campaign approve <target>` (with top-level CLI alias `bth approve <target>`, mirroring `bth import` -> `bth bundle import` in `src/bathos/cli_cyclopts.py:171-173`):
  - **Target resolution**: `<target>` accepts either a path to a `.request.toml` file (e.g. `campaigns/approvals/aflf.request.toml`) or a bare batch name (e.g. `aflf` -> `<approvals_dir>/aflf.request.toml`).
  - **Human-only pre-flight guards (fail closed BEFORE any prompt or mutation)**:
    1. Reject if ANY agent/autonomous environment variable in `APPROVAL_AGENT_ENV_VARS` is non-empty (union of `bathos.stepback.escalation.AGENT_ENV_VARS` — `BTH_AGENT_MODE`, `CLAUDE_AGENT`, `CLAUDE_AGENT_ID`, `AGENT_NAME`, `SUBAGENT_ID`, `ANTIGRAVITY_AGENT` — plus `CLAUDE_CODE_SESSION_ID`, `BTH_AGENT_SESSION`, `CODEX_CI`, `CURSOR_AGENT`, `OPENCODE_AGENT`), OR if `XTRAX_FRESHNESS_SKIP_TTL` / `XTRAX_FRESHNESS_SKIP_PROBE` is set.
    2. Require real interactive terminal (`sys.stdin.isatty() and sys.stdout.isatty()`, injectable only via an internal non-CLI `interactive_tty` / `prompt_fn` test parameter in `approve_batch_request()`). Provide **no** `--yes`, `--force`, `--non-interactive`, or `--chair-token` flag to bypass interactive confirmation.
    3. Refuse if git index has ANY staged changes, if `<approvals_dir>/gates/` has any uncommitted/untracked files, or if working tree is dirty outside `<approvals_dir>/<batch>.request.toml` (only the target batch's `.request.toml` may be newly drafted/untracked/modified before approval).
    4. Check/bootstrap `OWNER`:
       - If `<approvals_dir>/gates/OWNER` exists: verify it is single-line `Name <email>`, clean against `HEAD`, committed in git with `%ae%x00%ce == owner_email`, and verify current `git config user.name` and `git config user.email` match `OWNER` email (refusing with `ApprovalOwnerMismatchError` on mismatch).
       - If `OWNER` does not exist: refuse by default unless `--bootstrap-owner` is passed (or human confirms explicit bootstrap prompt showing `git config user.name` and `user.email`), then write `Name <email>` to `<approvals_dir>/gates/OWNER` and include it in the `OWNER`-authored commit.
    5. Verify every `[[campaign]]` block in `<batch>.request.toml`: `approved_commit` (`C`) is a valid 40-hex commit and ancestor of `HEAD`, `diff C..HEAD` satisfies the FR-1 `<batch>`-only allowlist (forbidding `OWNER` modification and sibling batch tampering), every SHA-256 (`campaign`, `sidecars`, `scripts`, `targets`, `inputs`, `layout[*].script`) recomputed from `C` AND working tree matches `.request.toml` and `proposed_note` (refusing on any drift with `ApprovalBindingMismatchError`), and no existing `T2-32` entry for the same `campaign_id` already exists in `<batch>.gates.toml`: if `len(matching) > 1`, fail with `ApprovalDuplicateError` regardless of `--renew`; if `len(matching) == 1`, fail unless `--renew` is passed (which replaces that single `campaign_id` entry in-place while preserving other campaigns in the batch).
  - **Interactive summary & typed confirmation**:
    - Parse `Sidecar.premises` (via `bathos.sidecar.parse_sidecar`) from the bound sidecar blobs at `C` (and `effective_premises` when matching `campaign_id` runs exist in catalog).
    - Render a clear human-readable summary showing: batch name, `OWNER` identity, `approved_commit` (`C`) vs `HEAD`, requested `ttl_days` (or `--ttl-days` override) + computed expiry UTC timestamp, and for each `[[campaign]]`: `campaign_id`, `[campaign.budget]` (`n_members`, `node_profile`, `expected_wall_time`), verbatim held `[campaign.outcomes]` clauses (`condition`, `decision`, `is_residual`), any declared/effective `[premises]` entries (prominently warning on non-`owner_ruling`, `conditional_owner_ruling`, `inherited`, and unrun / `"not run"` `sensitivity_check` entries so the human never signs blind to scope exclusions), and verified SHA-256 bindings (`campaign`, `sidecars`, `scripts`, `targets`, `inputs`).
    - Require typed confirmation equal to `approve <batch>` (or the exact `<batch>` string; bare `<Enter>`, `y`, or EOF aborts without mutating disk or git).
  - **Atomic commit, tag, verification, and optional push**:
    - Unless `--dry-run` is passed: write `<batch>.gates.toml` atomically (preserving unrelated entries in the batch file when `--renew` updates one campaign), stage `<batch>.gates.toml` plus `<batch>.request.toml` (if untracked/modified) and `OWNER` (if bootstrapped), run `git commit --only` with `GIT_AUTHOR_NAME`/`GIT_AUTHOR_EMAIL`/`GIT_COMMITTER_NAME`/`GIT_COMMITTER_EMAIL` set to `OWNER` (leaving the working tree clean), create annotated tag `<tag_prefix>/<batch>` (or `<tag_prefix>/<batch>-r<N>` on `--renew` when `<tag_prefix>/<batch>` already exists so historical tag audits stay immutable, unless `--force-tag` is explicitly passed) as `OWNER`, run `verify_batch_approval` end-to-end on the resulting `HEAD`, and push branch + tag **only** when `--push` is explicitly passed (`--remote <name>`, default `origin`).

- FR-4: **Zero Executable MCP Mutation Surface.**
  `src/bathos/mcp.py` MUST NOT define, register, or wire any approval mutation tool (`campaign_approve`, `approve_campaign`, `bootstrap_owner`, etc.) in either `"bathos"` or `"bathos-cli"` registries. Only the hand-written CLI command in `src/bathos/cli_cyclopts.py` performs approval writes, guarded by `tests/test_approval.py` AST inspection verifying no MCP tool name or `@cisternal.tool` mutates `gates/` or `OWNER`.

- FR-5: **Read-Only Inspection View (`bth campaign approval-status` + MCP `campaign_approval_status`).**
  Register `campaign_approval_status_tool` (`registry="bathos-cli"`, `cli_group="campaign"`, `cli_name="approval-status"`) and `mcp_campaign_approval_status_tool` (`registry="bathos"`, `name="campaign_approval_status"`, `@traced_tool`), wired into both `src/bathos/cli_cyclopts.py` (`expected=`) and `src/bathos/mcp.py` (`_WIRED expected=`):
  - Accepts `project_root: str = ""`, `batch: str = ""`, `campaign_id: str = ""` (and `--json` / rendered output via `cli_render`).
  - Scans `<approvals_dir>/*.request.toml`, `<approvals_dir>/gates/*.gates.toml`, `<approvals_dir>/gates/OWNER`, `<campaigns_dir>/*.toml`, and `<tag_prefix>/*` tags read-only (zero writes, zero git mutations).
  - Classifies each batch/campaign into `{pending, active, expired, drifted, invalid, unrequested}` with explicit reasons (`drifted_paths`, `mismatched_digests`, `expires_at`, `days_remaining`, `tag_present`, `owner`, `awaiting`, plus `scope_premises` / `unrun_sensitivity_count` parsed from bound sidecars).

- FR-6: **`bathos.closing` (`#6871`) and Team Roles (`#3324`) Integration Seams.**
  - Implement `closing_approval_checker(ctx: ClosingApprovalContext, *, commit_or_tag: str | None = None) -> ApprovalCheckResult` and `make_closing_approval_checker(*, commit_or_tag: str | None = None) -> ApprovalChecker` in `src/bathos/approval.py`, matching `src/bathos/closing.py` (PR #182 `ApprovalChecker.__call__(self, ctx: ClosingApprovalContext) -> ApprovalCheckResult | bool | str | None`):
    - Extract `repo_root = ctx.project_root or resolve_workspace().fs_root`, `group = ctx.group`, and `timestamps = [r.timestamp for r in ctx.matched_runs if r.timestamp is not None]`. Resolve target commit `R`: if `commit_or_tag` is provided, resolve `R` from it; otherwise verify against each distinct `run.git_hash` across `ctx.matched_runs` (failing closed with `ApprovalCheckResult(ok=False, ...)` if any matched run lacks `git_hash` or has `git_dirty=True`), falling back to `HEAD` when `ctx.matched_runs` is empty.
    - **PR #182 `min_runs = 0` alignment**: `verify_closing` (`src/bathos/closing.py:927-948,1001`) skips `approval_checker` completely (`status="skipped_empty_optional"`, `approval_checked=False`) when `group.min_runs == 0 and len(ctx.matched_runs) == 0`. When `closing_approval_checker(ctx)` or `verify_campaign_approval(...)` is invoked directly with `len(timestamps) == 0`, skip per-run timestamp TTL checks while still verifying `T2-32`, `OWNER`, `C..R` allowlist, and SHA-256 bindings at `R`.
    - If `group.campaign` is set: verify `T2-32` approval binding at `R`, `OWNER` commit `%ae%x00%ce`, `C..R` diff allowlist, `campaign`/`sidecar`/`layout` blob SHA-256s, and per-run timestamp TTL for every matched run timestamp; return `ApprovalCheckResult(ok=False, reason=..., details={"error_code": ...})` on refusal.
    - If `group.campaign` is omitted and `group.sidecar` is set: fail closed (`ApprovalCheckResult(ok=False, ...)`) if any approval-bound campaign at `R` names that sidecar (mirroring `approval_bind.py` bypass prevention).
  - Expose `resolve_owner_identity(repo_root, approvals_dir)` returning an `OwnerIdentity(name, email, raw, source="owner_file")` dataclass and populate `"awaiting": owner.raw` on `pending` items in `approval-status` so `#3324` can later map `OWNER` into the project team/role registry without changing `OWNER` file syntax or `T2-32` schemas.

- FR-7: **Error Taxonomy & Structured Telemetry (`src/bathos/errors.py`, `src/bathos/telemetry.py`).**
  Add dedicated `BathosErrorCode` members, non-empty `RESOLUTION_HINTS`, `BathosError` subclasses, and 1-to-1 `EXCEPTION_TO_CODE` entries in `src/bathos/errors.py` (passing `tests/test_errors.py`) per the canonical table below:
  - `CampaignApprovalError(BathosError)` -> `BathosErrorCode.CAMPAIGN_APPROVAL_ERROR` (`"campaign_approval_error"`)
  - `ApprovalAgentRefusedError(CampaignApprovalError)` -> `BathosErrorCode.CAMPAIGN_APPROVAL_AGENT_REFUSED` (`"campaign_approval_agent_refused"`)
  - `ApprovalMissingError(CampaignApprovalError)` (module alias `NoMatchingApprovalError = ApprovalMissingError`) -> `BathosErrorCode.CAMPAIGN_APPROVAL_MISSING` (`"campaign_approval_missing"`)
  - `ApprovalDuplicateError(CampaignApprovalError)` (module alias `DuplicateApprovalError = ApprovalDuplicateError`) -> `BathosErrorCode.CAMPAIGN_APPROVAL_DUPLICATE` (`"campaign_approval_duplicate"`)
  - `ApprovalBindingMismatchError(CampaignApprovalError)` (module alias `BindingMismatchError = ApprovalBindingMismatchError`) -> `BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED` (`"campaign_approval_drifted"`)
  - `ApprovalOwnerMismatchError(CampaignApprovalError)` (module alias `OwnerMismatchError = ApprovalOwnerMismatchError`) -> `BathosErrorCode.CAMPAIGN_APPROVAL_OWNER_MISMATCH` (`"campaign_approval_owner_mismatch"`)
  - `ApprovalExpiredError(CampaignApprovalError)` -> `BathosErrorCode.CAMPAIGN_APPROVAL_EXPIRED` (`"campaign_approval_expired"`)
  - (`bathos.closing._invoke_approval_checker` maps `ApprovalCheckResult(ok=False)` and `ClosingApprovalError` onto `BathosErrorCode.CLOSING_APPROVAL_FAILED` from PR #182.)
  Emit structured telemetry events (`approval.approved`, `approval.refused`, `approval.owner_bootstrapped`, `approval.status_checked`) with zero secret/token payloads.

- FR-8: **Acceptance Tests & Negative Controls (`tests/test_approval.py`, `tests/test_cli_approval.py`).**
  Ship offline `tmp_path` git-repo unit and CLI tests covering positive end-to-end approval + tag + verify + renew (`-r2` vs `--force-tag`) + `--dry-run` + `approval-status` + `closing_approval_checker` (`ClosingApprovalContext` + `verify_closing` `min_runs=0` skipped vs direct empty-timestamp check) flows AND planted negative controls proving fail-closed refusal on: (a) each `APPROVAL_AGENT_ENV_VARS` env var, (b) non-TTY stdin/stdout, (c) empty/wrong typed confirmation, (d) unverified/mismatched/uncommitted/multi-line/`<email>`-less `OWNER`, dirty `gates/`, or wrong `%ae`/`%ce`, (e) drifted `campaign`/`sidecar`/`script`/`targets`/`inputs`/`layout[*].script` (including symlinks at `C`), missing declared `targets`/`inputs`, post-`C` edit outside `<approvals_dir>/`, or `C..R` mutating `OWNER` or sibling `<other>.request.toml`/`<other>.gates.toml`, (f) expired, future-dated, or `bool` `ttl_days`, (g) duplicate `T2-32` entries (including under `--renew`), (h) `XTRAX_FRESHNESS_SKIP_*`, nonzero `git diff` rc, or short/non-commit `C`, (i) non-binding campaign/omitted `--campaign` bypass attempt on approval-bound sidecar, and (j) AST check confirming zero MCP approval mutation tools.

## Acceptance

- [FR-1] `uv run pytest tests/test_approval.py -k "wire_compat or bind_note or t2_32 or owner_commit_identity or annotated_tag"`
- [FR-2] `uv run pytest tests/test_approval.py -k "request_toml or config_approval or build_request"`
- [FR-3] `uv run pytest tests/test_cli_approval.py -k "approve_happy or renew or bootstrap_owner or dry_run or non_tty or agent_env or wrong_confirm"`
- [FR-4] `uv run pytest tests/test_approval.py tests/test_mcp_wire_completeness.py -k "no_mcp_approval_mutation or wire"`
- [FR-5] `uv run pytest tests/test_approval.py tests/test_cli_approval.py tests/test_mcp_signature_contracts.py tests/test_cli_flag_contracts.py -k "approval_status or signature or flag"`
- [FR-6] `uv run pytest tests/test_approval.py tests/test_closing.py -k "closing_approval_checker or min_runs_zero or owner_identity"`
- [FR-7] `uv run pytest tests/test_errors.py tests/test_approval.py -k "error_code or resolution_hint or telemetry"`
- [FR-8] `uv run pytest tests/test_approval.py tests/test_cli_approval.py && uv run ruff check src/ tests/ && uv run ty check src/`

## Assumptions

| id | text | load_bearing | status | evidence |
|----|------|--------------|--------|----------|
| A1 | `aminx-ensemble` uses `campaigns/approvals/<batch>.request.toml`, `campaigns/approvals/gates/OWNER`, `campaigns/approvals/gates/<batch>.gates.toml` (`T2-32`), `bind:` notes (with empty `script_sha256=` when no sidecar script is declared and separate `layout[*].script` checks), and annotated tags `ae-approved/<batch>`. | yes | verified | `/home/marielle/projects/aminx-ensemble/src/aminx_ensemble/campaign/approval.py:115-136,405-432,584-603`, `scripts/remote/approval_bind.py:257-305`, `campaigns/approvals/gates/` |
| A2 | `xtrax.loop.campaign_approval_gate.assert_campaign_approved` parses `[[gates]]` entries with `id == "T2-32"`, `event_ref == campaign_id`, `attested_at`, `ttl_days`, `attested_by`, and `note`. | yes | verified | `/home/marielle/projects/xtrax/src/xtrax/loop/campaign_approval_gate.py:53-146` |
| A3 | `bathos` already uses `AGENT_ENV_VARS` + `sys.stdin.isatty()` in `src/bathos/stepback/escalation.py` and attaches CLI-only commands directly onto wired cyclopts groups (`@app["blast-radius"].command`) without registering MCP tools. | yes | verified | `src/bathos/stepback/escalation.py:30-98`, `src/bathos/cli_cyclopts.py:604-666` |
| A4 | `src/bathos/closing.py` (`#6871`, PR #182) defines `ApprovalChecker.__call__(self, ctx: ClosingApprovalContext) -> ApprovalCheckResult \| bool \| str \| None`, skips `approval_checker` (`status="skipped_empty_optional"`) when `grp.min_runs == 0 and count == 0`, and invokes `approval_checker` when `count > 0`. | yes | verified | `origin/feat/closing-min-runs-dryrun:src/bathos/closing.py:89-112,701-728,927-948,1001` |
| A5 | `#3324` (`people/roles/awaiting`) is open with no shipped implementation yet; `OWNER` remains the authoritative git-identity anchor until `#3324` lands. | no | verified | `praxia debt list --ids 3324` |

## Prior art

- `/home/marielle/projects/aminx-ensemble/src/aminx_ensemble/campaign/approval.py`: `write_batch_approval_request`, `assert_single_approval`, `parse_bind_note`, `format_bind_note`, `assert_campaign_approved` (working-tree + `HEAD` verification).
- `/home/marielle/projects/aminx-ensemble/scripts/remote/approval_bind.py`: stdlib-only `launch` and `check` verifier using `git cat-file blob`, NUL-delimited `%ae%x00%ce` commit-identity check, symlink-safe `_canonical_repo_path_at_commit`, and `layout[*].script` verification.
- `/home/marielle/projects/xtrax/src/xtrax/loop/campaign_approval_gate.py`: upstream `T2-32` `GateEntry` schema and `evaluate_freshness` TTL semantics.
- `origin/feat/closing-min-runs-dryrun:src/bathos/closing.py`: `ClosingApprovalContext`, `ApprovalCheckResult`, `ApprovalChecker`, `_invoke_approval_checker`, and `verify_closing` `min_runs = 0` empty-group handling.
- `src/bathos/stepback/escalation.py` and `src/bathos/charter.py`: `AGENT_ENV_VARS` and `sys.stdin.isatty()` human-only CLI guard pattern in `bathos`.
- `src/bathos/gate.py`: existing BP-2 synthetic-recovery gate ledger (`.bth/synthetic_recovery_ledger.json`), kept separate from T2-32 campaign approvals.
- `src/bathos/cli_cyclopts.py:171-173,604-666`: CLI-only subcommand attachment on wired cyclopts groups (`@app["blast-radius"].command`) and top-level command aliases (`bth import`).

## Risks

| Risk | Mitigation |
|---|---|
| An autonomous agent invokes `bth campaign approve` via MCP/non-interactive shell or writes `<batch>.gates.toml` / `OWNER` directly. | Refuse all `APPROVAL_AGENT_ENV_VARS` + non-TTY stdin/stdout, provide zero `--yes`/`--chair-token` bypass, require typed batch confirmation, expose zero MCP mutation tool (enforced by AST test), verify git commit `%ae%x00%ce == OWNER`, and document local same-UID PTY/`git config` limits honestly (pointing to optional SSH/GPG signing in Q4). |
| `C..R` `<approvals_dir>/` allowlist permits mutating `OWNER` or sibling `<other>.request.toml` / `<other>.gates.toml` batches, or dirty `gates/` leaks into `HEAD` checks. | Restrict `C..R` `git diff --no-renames --name-status` (`rc == 0`) strictly to `<approvals_dir>/<batch>.request.toml`, `<approvals_dir>/gates/<batch>.gates.toml`, and add-only (`A`) `OWNER` when absent at `C`; require all of `<approvals_dir>/gates/` to be clean against `HEAD`. |
| `approval.py`'s space-separated `git log --format=%ae %ce`, empty `script_sha256=`, unchecked `git diff` rc, symlink mismatch, or missing `targets`/`inputs` diverges or fails open. | Use NUL-delimited `%ae%x00%ce`, preserve `script_sha256=` parity on write while accepting `""` and `"none"` on read, require `rc == 0` on all git commands + 40-hex `commit` `C`, resolve symlinks at `C` before `cat-file blob`, reject multi-line/`<email>`-less `OWNER` and `bool` `ttl_days`, and fail closed on missing declared `targets`/`inputs`. |
| Running `bth campaign approve` sweeps unrelated staged files into the approval commit or leaves `.request.toml` dirty. | Refuse upfront if git index has any staged changes, `gates/` is dirty, or working tree is dirty outside `<approvals_dir>/<batch>.request.toml`; commit `<batch>.gates.toml` (+ `<batch>.request.toml` if modified/untracked, + `OWNER` if bootstrapped) via `git commit --only -- <files>`. |
| Re-approving an expired/drifted batch appends a duplicate `T2-32` entry or overwrites historical `--tag` audit trails. | Reject pre-existing duplicates (`len > 1`) even under `--renew`, update a single matching `[[gates]]` entry in-place with `--renew`, and default renewal tags to `<tag_prefix>/<batch>-r<N>` unless `--force-tag` is passed. |
| `closing_approval_checker` signature or `min_runs = 0` semantics mismatch `src/bathos/closing.py` (PR #182). | Match `ApprovalChecker(ctx: ClosingApprovalContext) -> ApprovalCheckResult` directly, align `verify_closing` `min_runs = 0, count = 0` skip semantics, and exercise `verify_closing(..., approval_checker=closing_approval_checker)` in `tests/test_closing.py`. |

## Design decisions

- **D1. Attach `bth campaign approve` directly in `cli_cyclopts.py`, never in `bathos.mcp`.** Registering `@app["campaign"].command(name="approve")` (plus top-level `app.command(..., name="approve")` alias) in `src/bathos/cli_cyclopts.py` mirrors `@app["blast-radius"].command` and `bth import`, guaranteeing `bth campaign approve` never appears in FastMCP's tool registry or `test_mcp_wire_completeness.py`'s `_WIRED` set while keeping `bth campaign approval-status` dual-wired read-only.
- **D2. Non-interactive/MCP guard + `OWNER` git audit trail (honest threat model).** Unlike `require_human_chair` (which accepts `~/.bth/chair_token` for Level-3 step-back), `bth campaign approve` refuses `APPROVAL_AGENT_ENV_VARS` AND non-TTY stdin/stdout unconditionally and rejects any non-interactive override, enforcing non-interactive/MCP separation and explicit `OWNER` `%ae%x00%ce` attribution (while acknowledging that defending against a local OS process sharing the owner's UID/PTY requires OS isolation or optional SSH/GPG commit/tag signing).
- **D3. Adopt `approval_bind.py`'s stricter `git cat-file blob` and `%ae%x00%ce` verification while preserving `aminx_ensemble` wire parity.** Verification checks committed blobs at `approved_commit` (`C`) (with symlink resolution at `C` before `cat-file blob`) as well as working-tree parity at launch/approve time, uses NUL-delimited `%ae%x00%ce`, enforces `rc == 0` on all git checks, forbids `OWNER` / sibling-batch tampering in `C..R`, preserves `script_sha256=` + separate `layout[*].script` verification parity with `aminx_ensemble.campaign.approval`, and surfaces Track B `[premises]` to the human signer.
- **D4. Non-destructive in-place `--renew` with immutable historical tags by default.** Because R10-05 forbids duplicate `T2-32` entries per `campaign_id`, re-approving a batch requires `--renew` (failing closed if duplicates already exist), updating matching `campaign_id` `[[gates]]` entries in `<batch>.gates.toml` in-place and creating `<tag_prefix>/<batch>-r<N>` unless `--force-tag` is passed.
- **D5. Complete 1-to-1 `BathosErrorCode` & `EXCEPTION_TO_CODE` taxonomy.** Every approval exception raised in `src/bathos/approval.py` subclasses `CampaignApprovalError(BathosError)` and maps 1-to-1 in `EXCEPTION_TO_CODE` (`CAMPAIGN_APPROVAL_ERROR`, `CAMPAIGN_APPROVAL_AGENT_REFUSED`, `CAMPAIGN_APPROVAL_MISSING`, `CAMPAIGN_APPROVAL_EXPIRED`, `CAMPAIGN_APPROVAL_DRIFTED`, `CAMPAIGN_APPROVAL_OWNER_MISMATCH`, `CAMPAIGN_APPROVAL_DUPLICATE`), with `NoMatchingApprovalError` / `DuplicateApprovalError` / `BindingMismatchError` / `OwnerMismatchError` defined as aliases of those mapped classes and `ClosingApprovalContext` failures mapped via `ApprovalCheckResult` (`CLOSING_APPROVAL_FAILED`).
- **D6. Configurable `.bth.toml [campaign.approval]` with `aminx-ensemble` zero-config defaults.** Defaulting `approvals_dir = "campaigns/approvals"`, `campaigns_dir = "campaigns"`, and `tag_prefix = "ae-approved"` makes existing `aminx-ensemble` repositories work with zero configuration while letting future `bathos` projects customize directories or tag prefixes.

## Open Questions

1. **Q1 (`bathos` `index.db` campaign cross-linking):** Should `bth campaign approve` / `bth campaign approval-status` optionally record/display a link to `index.db` `campaigns` rows (e.g. emitting a `campaign.approval_verified` runlog event or displaying `index.db` campaign status alongside `campaigns/*.toml`), or remain strictly repo-file/git-only so approvals stay stateless across machines?
2. **Q2 (`OWNER` bootstrap default vs separate commit):** When `OWNER` is missing and `--bootstrap-owner` is used, FR-1 requires `OWNER` to be add-only (`A`) if created in `C..R` or committed before `C`. Is committing `OWNER` (add-only) and `<batch>.gates.toml` together in one human-authored commit acceptable, or should `--bootstrap-owner` always create a dedicated `chore(gates): register OWNER` commit first?
3. **Q3 (`#3324` precedence once team roles land):** When `#3324` introduces per-project roles in `project_status.toml`, should `campaigns/approvals/gates/OWNER` remain the sole hard authority for `T2-32` (with `#3324` providing advisory `awaiting` / sanity cross-checks), or should `T2-32` eventually check a project-level role?
4. **Q4 (Optional SSH/GPG signature verification via `.bth.toml [campaign.approval]`):** Should a follow-up opt-in setting (e.g., `allowed_signers_file` / `require_signed_commits = true` verifying `git verify-commit` / `git verify-tag`) be supported so projects wanting cryptographic protection against local same-UID PTY/`git config` spoofing can enforce SSH/GPG signatures on `OWNER`, `<batch>.gates.toml`, and `<tag_prefix>/<batch>`?

## Fixer Tasks

### Task 1: Core approval verification, request parser, `OWNER` bootstrap, and config (`FR-1`, `FR-2`, `FR-7`)

**Files**: `src/bathos/approval.py`, `src/bathos/config.py`, `src/bathos/stoichiometry.py`, `src/bathos/errors.py`

### Task 2: Human-only `bth campaign approve` / `bth approve` CLI (with `[premises]` surfacing) and `bth campaign approval-status` CLI+MCP (`FR-3`, `FR-4`, `FR-5`)

**Files**: `src/bathos/cli_cyclopts.py`, `src/bathos/mcp.py`, `src/bathos/cli_render.py`

### Task 3: `bathos.closing` (`#6871`) approval hook, `#3324` owner seam, and full positive + negative-control tests (`FR-6`, `FR-8`)

**Files**: `src/bathos/closing.py`, `tests/test_approval.py`, `tests/test_cli_approval.py`, `tests/test_closing.py`, `tests/test_errors.py`

## Diagram

```mermaid
flowchart LR
  Req[".request.toml + C + held outcomes + premises"] --> Guards["Human-only guards: no agent env, TTY, clean gates/"]
  Guards --> Verify["Verify OWNER + C ancestor + C..HEAD batch allowlist + SHA-256 blobs"]
  Verify --> Prompt["Interactive summary (budget, outcomes, premises) + typed batch confirmation"]
  Prompt --> Commit["Atomic write gates.toml + commit as OWNER + immutable/versioned tag"]
  Commit --> PostCheck["verify_batch_approval + optional --push"]
  PostCheck --> Readers["bth campaign approval-status & bathos.closing (#6871)"]
```
