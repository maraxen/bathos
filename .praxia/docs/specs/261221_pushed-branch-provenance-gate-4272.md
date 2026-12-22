---
title: 'Pushed-branch provenance gate: refuse a finding run whose code is not on a pushed branch (debt #4272, Phase 1)'
description: 'bth run, bth submit and bth run --bth-on-remote refuse a finding-producing run whose script, sidecar or local imports are not committed and reachable from a remote-tracking ref. Compute and remote hosts skip the check only on a matching attestation.'
status: draft
task_id: 261221_s210_pushed_gate_parity_explorer
date: '261221'
backlog_ids: '7331'
---

# Spec: pushed-branch provenance gate (Phase 1)

## Goal

bathos refuses to run code that will produce a finding when that code is not on a pushed branch. It serves a researcher whose order-critical script can otherwise survive only in a local `refs/bathos/runs/*` snapshot (debt #4272, backlog #7331). The owner ruling is "refuse unpushed, configurable". Line numbers below are from `202e6fbc`.

GitHub PR 280 is open and edits `cli_cyclopts.py`, `mcp.py` and `errors.py`. Locate every change in those three files by symbol name, and re-check the line numbers after PR 280 merges.

## Non-goals

- The stranded-snapshot sweep, rescue branches and lifecycle hooks (see "Deferred (with triggers)").
- Any network call. The check reads local remote-tracking refs, so a branch deleted on the server still counts as pushed until `git fetch --prune`.
- Tamper resistance. The attestation is unsigned and guards against mistakes, as the override flag does.
- Data files, configs, non-Python sourced files, `sys.path` edits and editable installs from other repositories. The closure does not follow them.
- Runs that bypass `bth run`: direct execution under `bathos.decorators.experiment` (`src/bathos/decorators.py:17-72` writes its own run) and callers of `capture_git_provenance` (`src/bathos/runlog/envelope.py:150-189`, no caller inside `src/bathos`).

## Functional requirements

- FR-1: bathos classifies each invocation as finding-producing or not with the one decision table below.
  The function is `classify(...)` in `src/bathos/pushed_gate.py`. It is pure and needs no git or catalog access.
- FR-2: bathos decides whether a finding run's code is pushed by comparing files with `HEAD` and testing that a remote-tracking ref contains `HEAD`.
  The procedure is in "A file is pushed only if its bytes are in a pushed HEAD".
- FR-3: bathos finds the repo-local files a Python entry script imports, using only the standard library.
  New module `src/bathos/code_closure.py`, contract in "The closure module takes source roots as input".
- FR-4: bathos applies the `no_remote` setting when there is no commit or no non-symref remote-tracking ref.
  An unborn `HEAD`, a directory outside git and a repository with zero `refs/remotes/*` take the same path, except on compute and remote hosts (FR-7).
- FR-5: `bth run` checks after the dirty-tree refusal and before the pristine worktree is created.
  In `_run_script_impl` this is between the `should_refuse_dirty` block (`src/bathos/runner.py:2416-2457`) and `pristine_ctx = None` / `prepare_pristine_worktree` (`runner.py:2459-2465`).
- FR-6: `bth submit` checks every time before it pushes or contacts the cluster, with or without `--bth-pristine`.
- FR-7: A compute-node or remote run skips the check only when an attestation matches its `HEAD` and its file contents.
- FR-8: `bth run --bth-on-remote` checks on the local machine inside `launch_remote_run`, before any stub record or SSH call.
- FR-9: A project configures the gate under `[run.pushed]`, and an unknown key there stops the run.
- FR-10: bathos records every finding run's gate decision, including exemptions, and prints nothing to stderr for the no-remote case.
- FR-11: Refusals and the override reach the CLI and MCP surfaces with a stable error code and copy-pasteable commands.
- FR-12: bathos checks a file inside a submodule against the submodule's own commit and remotes.

### BLOCKER 3: one decision table says which runs are findings

Rows are evaluated top to bottom. The first matching row in the first group wins.

| Condition | Result |
|---|---|
| Non-empty override reason (`--bth-allow-unpushed-reason`) and at least one trigger below | exempt, `exempt_reason = "cli:<reason>"` |
| Experiment sidecar with declared `stage_name_raw == "spike"` and at least one trigger below, or spike alone | exempt, `exempt_reason = "stage:spike"` |
| At least one trigger below | finding |
| Otherwise | not a finding: no git call, no record |

| Trigger id | Condition |
|---|---|
| `stage` | a sidecar has `stage_name_declared` and `gate_stage` in `validation`, `ablation`, `production` |
| `campaign` | `--campaign` / `--campaign-id` resolved to a campaign |
| `parity_record` | `sidecar.parity_record` is non-empty |
| `deciding_check` | the `deciding_check_for` argument of the run is non-empty |
| `finding_dir` | the entry script's path, relative to the project config directory, is under a `finding_dirs` entry |

| Case | Finding by default? |
|---|---|
| `stage_name` = `"smoke"`, a typo, `"confirmatory"` or `"power"` | yes, `gate_stage` returns `"validation"` or the alias resolves to it |
| `stage_name` = `exploration` or `calibration`, with or without `[observe]`, `[calibrate]` or `[outputs]` | no, unless another trigger |
| `stage_name` = `spike` | no refusal, exemption recorded |
| No `stage_name` key (legacy sidecar), even with `[outcomes]` | no, unless another trigger (open question Q1) |
| `[benchmark]`, `[validation]` or `[debug]` sidecar kind | no, unless another trigger (Q1) |
| `--no-sidecar` with an adjacent sidecar present | same as without the flag; the runner parses the sidecar anyway (`runner.py:2229-2236`) |
| No sidecar, no campaign, no `finding_dirs` match | no |
| `[outputs]` or `[observe].outputs` declared | never a trigger on its own |

`gate_stage` is used instead of `epistemic_class`. `_resolve_run_epistemic_class` (`runner.py:869-887`) consults prior runs in the local catalog, so one sidecar could classify differently on the second run or on a compute node.

The original incident is refused by default, by trigger `stage`. `tev_design` commit `45457aada1` restored `scripts/analysis/wave1_stack_g0_masks.bth.toml` from the snapshot, and it declares `stage_name = "validation"`. The `scripts/analysis/` location and the sidecar's outputs play no part: that sidecar has no `[outputs]` table, and its `[experiment].campaign` key is not the `--campaign` argument.

Testable criterion: `test_classify_table` has one case per row of the three tables, and `test_incident_sidecar_refused` runs a copy of that sidecar shape, untracked, under `scripts/analysis/` in a repo with a remote.

### A file is pushed only if its bytes are in a pushed HEAD

The entry files are the script found by `_find_script_path` (`runner.py:595-681`). If it returns `None`, use the module file for `-m <mod>`; otherwise every argv token that names an existing file ending in `.py`, `.sh`, `.bash`, `.slurm`, `.R` or `.jl`. A non-Python entry has no auto-bound sidecar, so it is a finding only through `campaign`, `deciding_check`, `finding_dir` or an explicit `--sidecar`.

The checked files are the entry files, the sidecar in use (adjacent or `--sidecar`) and, when `check_imports` is true, the import closure. Symlinks are resolved before files are grouped or hashed, because `ls-tree` holds a link's own blob while `hash-object` follows it.

The steps below are the pushed check only. The attestation digest is computed separately, without git (FR-7), and for every status, including `no_remote`, `off` and `exempt`.

1. The gate repository is `git rev-parse --show-toplevel` from the first entry file's directory, or from the run's cwd when there is no entry file.
2. If there is no repository, no `HEAD` (`git rev-parse --verify HEAD` fails) or no non-symref ref under `refs/remotes/`, apply `no_remote` and stop.
3. Group files by the toplevel of their own directory. For each group compare `git ls-tree -z HEAD -- <paths>` with `git hash-object --stdin-paths`. Absent from `HEAD` is `untracked`; a different blob is `modified`. Do not use `git status`, which omits ignored and assume-unchanged files.
4. An entry file or sidecar in no git repository is `outside_repo`. An imported file that resolves outside every repository is skipped and listed in `external_files`. A `--sidecar` in another repository is checked in that repository.
5. Run `git for-each-ref --contains <HEAD> --format="%(refname)%00%(symref)" refs/remotes[/<remote>]` and drop symref lines. No line left is `head_not_pushed`. If remote-tracking refs exist but none under the configured `remote`, that is also `head_not_pushed`.
6. A finding run with no entry file must also have no tracked changes (`git status --porcelain --untracked-files=no`), else `dirty_tree`. Untracked files are not checked on this path, and the record says so (`untracked_unchecked`).
7. A shallow repository with `head_not_pushed` is still refused, with a `git fetch --unshallow` hint. This can be a false refusal (assumption A7).
8. A failing or timed-out git command (30 s) is `git_error` and counts as a problem.

Every git subprocess drops the variables in `_GIT_REPO_LOCATION_ENV_VARS` (`src/bathos/git.py:40-47`). Any problem gives `refused` under `policy = "refuse"` and `warned` under `warn`.

Remediation text depends on the problem. `untracked` or `modified` prints `git add -- <files>` (`git add -f` for ignored files), `git commit` and `git push -u <remote> <branch>`. `head_not_pushed` on a branch prints the push and `git fetch <remote>`. A detached `HEAD` prints `git branch <new-branch> <sha>` then the push. Every refusal names `--bth-allow-unpushed-reason`.

### MAJOR: smoke, unborn HEAD, submodules and MCP annotations

- Smoke is not exempt. Do not add `"smoke"` to `CANONICAL_STAGES` or `STAGE_ALIASES`. `gate_stage` (`src/bathos/sidecar.py:764-775`) already maps it to `"validation"`. Criterion: `test_smoke_stage_is_finding`.
- Unborn `HEAD` follows the `no_remote` path (step 2). Criterion: `test_unborn_head_follows_no_remote`.
- A submodule path does not false-fail. Its files are compared in the submodule (step 3), its `HEAD` must be in the submodule's remote refs, and the superproject's `HEAD` gitlink for that path must equal the submodule `HEAD` (else `gitlink_mismatch`). Apply this recursively for nested submodules. A submodule with no remote-tracking ref applies `no_remote`. Criterion: `test_submodule_pushed_passes` and `test_submodule_gitlink_mismatch_refused`.
- New parameters on `run_cli_tool` are plain `str` with `""` defaults (`src/bathos/mcp.py`, note above `run_cli_tool.__annotations__`, around line 5589). No `Annotated` or `Literal` in the `def`. Criterion: `test_run_cli_tool_new_params_wire`.

### BLOCKER 2: submit always checks, and hosts skip only on a matching attestation

In `submit()` (`src/bathos/cli_cyclopts.py`) the check runs immediately before `resolve_cluster_config` (line 1527), so before `ensure_remote_catalog_dir` and `push_project` (line 1563). It is outside `if bth_pristine:` (line 1440) and runs with `--no-push-first` too.

- It classifies every script, each with its own sidecar: all `pairs`, all `existing_py`, other code-file tokens, and each `--bth-attest PATH` (new, repeatable, for scripts hidden behind a wrapper).
- It reads `--campaign`, `--campaign-id`, `--deciding-check-for`, `--sidecar` and `--bth-allow-unpushed-reason` from `tokenized_cmd`, not `command`, so single-string commands are seen. `submit()` also takes `--bth-allow-unpushed-reason`.
- It parses each sidecar itself. A sidecar that exists and does not parse blocks the submit with `sidecar_invalid`. The existing `parsed_sidecar` is set to `None` under a broad `except` that only warns, so the gate must not reuse it.
- A `--campaign` value that does not resolve still counts as the `campaign` trigger, as `submit()` already falls back to the raw string.
- A refusal prints `BLOCKED [unpushed_run_code]: ...` with the remediation and exits 1. A `no_remote` result prints one `note:` line to stderr.
- When a command has no code-file token, or the entry is only visible inside a shell string, submit prints a note that the node cannot accept an attestation for it. An override for such a job must be passed to the inner `bth run`.

An attestation is emitted only when at least one script is finding-producing or exempt. Non-finding submits keep a byte-identical command.

The attestation is `v1:` followed by base64url of zlib-compressed JSON:

```json
{"v": 1, "head_sha": "<40 hex or empty>", "status": "passed|warned|exempt|no_remote|off",
 "reason": "<exempt reason or empty>", "entries": {"<relpath>": "<digest>"}}
```

- There is one entry per entry script. Its digest is SHA-256 over, for each digest file in sorted relpath order, `relpath + "\0" + sha256(bytes) + "\n"`.
- Both sides compute the digest with no git call, so a node without `.git` gets the same value. The base directory is that of the nearest `.bth.toml` above the script; else the nearest ancestor holding `.git` or `.myxcel_provenance.json`; else the script's directory.
- The closure roots are derived from the base: the entry's directory, `_discover_python_source_roots(base)`, the base, `base/src` and `base/scripts`; for `-m`, the cwd first.
- The digest files are the entry, its sidecar, and every closure file under the base. Closure files outside the base take part in the pushed check only. `myxcel push` copies the project directory, so relpaths agree.

The transport is the environment variable `BTH_PUSHED_ATTESTATION`.

- `build_submit_command` (`src/bathos/cluster.py:229-293`) gains `attestation: str | None = None`. With `None`, output is unchanged.
- A token-list command joins the variable to the `env` prefix.
- A single-string command uses `export <env_pairs> <attestation>;\n<body>` and no `env` prefix, with or without the capability probe. `env K=V cd x && bth run ...` would set the variable for `cd` only (`cluster.py:266-269`).
- `_build_remote_bth_run_shell` (`src/bathos/remote_run.py:382-441`) adds it to `env_prefix`.

A consumer is `bth run` with the variable set. It skips its own check only if all of these hold:

1. The value decodes and `v == 1`.
2. `HEAD` matches. The node's sha is `capture_run_git_state(script, cwd).sha`. If that is unavailable (no `.git` and the myxcel tree verification failed), use the unverified `git_sha` claimed by the nearest `.myxcel_provenance.json` (`cisternal.provenance.record.read_sidecar`). A sha that differs from `head_sha` is a mismatch, with no fallback.
3. An empty `head_sha` matches only a node with no sha at all, and only for status `exempt`, `no_remote` or `off`.
4. Every entry file of this invocation has an `entries` digest equal to the one computed locally. A finding run with no entry file never matches.

A skip records the carried `status` with `checked_by = "attestation"`, and never upgrades it to `passed`. The variable is left in the child environment; a nested `bth run` can reuse it only for an identical attested script.

Otherwise the run is not skipped and checks locally. A run with `SLURM_JOB_ID` set or `BTH_REMOTE_LAUNCH=1` does not apply `no_remote` in this fallback: no repository, no commit or no remote-tracking ref is `unverifiable`, which refuses under `refuse` and warns under `warn`. There is no unconditional SLURM bypass.

Testable criterion: `test_submit_refuses_unpushed_without_pristine`, `test_build_submit_command_attestation_forms`, `test_node_attestation_skip_and_mismatch` (missing, wrong sha, changed file) and `test_slurm_without_attestation_no_git_refused`.

### The path table leaves no path silently unchecked

| Path | Where it checks | When it skips, or what is not covered |
|---|---|---|
| Local `bth run` (CLI, MCP `run_tool`) | `_run_script_impl`, FR-5 | never, except a valid attestation |
| `closing.py:1234`, `harness_run.py:178` | through `run_script` | same as local |
| `bth submit` | `submit()`, before `resolve_cluster_config` | never |
| Compute-node `bth run` | `_run_script_impl` in compute context | only on a matching attestation |
| Inner command on a node that is not `bth run` | submit only | nothing on the node |
| Wrapper script submitted without `--bth-attest` | submit checks the wrapper | the inner finding run has no entry, checks on the node, and is refused where the node has no usable git |
| `bth run --bth-on-remote` (CLI and `run_tool`) | `launch_remote_run`, after `_resolve_local_sidecar` and the outputs check, before `_emit_remote_dispatched_stub` (`remote_run.py:491-553`) | never locally; the remote `bth run` skips only on a matching attestation |
| Direct `sbatch` or `myxcel submit-job` | the node, with no attestation | refused where the node has no usable git, unless overridden |
| Host running a bathos without this gate | submit or launch side only | the node ignores the variable |
| `bathos.decorators.experiment`, `capture_git_provenance` | not checked | out of scope, listed in Non-goals |

`run_tool` calls `launch_remote_run` directly (`mcp.py` around line 5249), so a check in `run_script` alone would miss it. `launch_remote_run` gains `deciding_check_for` and `allow_unpushed_reason` parameters. Its `_resolve_local_sidecar` returns no sidecar under `--no-sidecar` (`remote_run.py:202-212`), so the launch gate resolves and parses the adjacent sidecar itself; otherwise the local side would see no finding while the remote side does. The launch result carries an `advisories` list, which the `run_tool` remote branch returns as `warnings` in place of its fixed `[]`. It raises `UnpushedRunCodeError` carrying the payload; `run_script` catches it (prints the JSON, returns 1) and the `run_tool` handler returns `ok=False`.

With `--push-bundle` the remote `HEAD` equals the local one and the attestation matches. Without it, a different remote `HEAD` makes the remote check its own refs.

### The closure module takes source roots as input

`src/bathos/code_closure.py` imports only the standard library: no `duckdb`, `bathos.parity` or `bathos.pristine`.

```python
compute_closure(entries: Sequence[Path], *, roots: Sequence[Path], follow_imports: bool = True)
    -> ClosureResult(files, external_files, dynamic_sites, parse_errors)
```

- It follows `import`, `from ... import` (`from a import b` looks up both `a` and `a.b`; relative imports resolve from the importing file's directory) and literal `import_module("x")` / `__import__("x")`, and includes the `__init__.py` of each ancestor package.
- A module is looked up as `root/a/b.py` and `root/a/b/__init__.py` in every root, and every match is included.
- Cycles end by a visited set. A syntax error is listed in `parse_errors`; the file stays checked and the run is not refused for it.
- Non-literal dynamic loads are listed in `dynamic_sites` and do not refuse. The call names are a copy of `_DYNAMIC_CALLS` (`src/bathos/parity/pins.py:87-97`).

`pushed_gate.py` passes the roots listed under FR-7, using `_discover_python_source_roots` (`src/bathos/pristine.py:373-439`). The pushed check adds the repository root and its `src/` and `scripts/` when they differ from the base. `parity/pins.py` is not changed in Phase 1.

### Configuration has one table and one environment variable

| Key in `[run.pushed]` | Values | Default |
|---|---|---|
| `policy` | `off`, `warn`, `refuse` | `refuse` |
| `no_remote` | `off`, `warn`, `refuse` | `warn` |
| `remote` | remote name, `""` for any | `""` |
| `finding_dirs` | list of relative directory prefixes | `[]` |
| `check_imports` | bool | `true` |

The table is read from the nearest `.bth.toml` above the entry script. `BTH_PUSHED_POLICY` overrides `policy`; an invalid value stops the run. An unknown key or wrong type raises `PushedGateConfigError` (`invalid_param`), including for non-finding runs. A `.bth.toml` that is not valid TOML is skipped with an advisory, as the runner already tolerates one (`runner.py:2095-2104`). `load_run_pristine_config` reads only known `[run]` keys (`pristine.py:87-133`), so the new sub-table does not break it.

`policy = "off"` still records finding runs, with status `off`.

### Test risk: metadata and warnings stay out of existing assertions

A refused run returns before any `Run` exists, so it is recorded only in the `run.preflight_unpushed_refused` event and the advisory list.

For other finding or exempt runs, `Run.metadata["pushed_gate"]` holds `v`, `status`, `triggers`, `exempt_reason`, `policy`, `policy_source`, `head_sha`, `branch`, `remote_ref`, `checked_by` (`local` or `attestation`), `head_match` (`verified`, `claimed`, `none`), `problems`, `external_files`, `dynamic_sites` and `parse_errors`. The same object goes to the `run.pushed_gate` event. Non-finding runs get neither.

The record is written only through `_with_metadata_key`:

- at `Run` construction, around the `initial_meta` string (`runner.py:3573`);
- again beside the `bathos` identity merge after the script's result replaces metadata (`runner.py:4697`), with `preserve_non_dict=True`;
- `"pushed_gate"` joins `_without_metadata_keys` at `runner.py:4424`, so a script cannot forge it, and `_INTERNAL_METADATA_KEYS` (`runner.py:890`).

On `bth run`, the `no_remote` warning is never printed to stderr. It is appended to `run_advisories_var` when a collector exists (code `pushed_gate_no_remote`), and recorded in the event and metadata. A `warned` status, which only a configured `warn` policy produces, uses `_advise`.

Testable criterion: `test_no_remote_warning_silent_on_stderr`, `test_metadata_survives_nondict_result` and `test_non_finding_run_adds_no_metadata`.

### Errors reach MCP with their own codes

- `BathosErrorCode.UNPUSHED_RUN_CODE = "unpushed_run_code"`, appended after `BTH_DOCTOR_ERROR` (`src/bathos/errors.py:349`), with a `RESOLUTION_HINTS` entry.
- `EXCEPTION_TO_CODE` gains `UnpushedRunCodeError` and `PushedGateConfigError` (`invalid_param`).
- `unpushed_run_code` joins `refusal_codes` in `run_tool` (`mcp.py`, around line 5456).
- `run_script` and `_run_script_impl` gain `allow_unpushed_reason: str = ""`. `run_tool` and `mcp_run_tool` gain `allow_unpushed_reason`; `run_cli_tool` gains `bth_allow_unpushed_reason`.
- A refusal prints one JSON object to stderr with `error_code`, `error`, `resolution_hint` and `pushed_gate`, appends the advisory and exits 1.
- `PushedGateConfigError` is never left to surface as a traceback. `_run_script_impl` prints the same JSON shape with `invalid_param` and returns 1, `submit()` prints `BLOCKED [invalid_param]` and exits 1, and both `run_tool` branches return `ok=False`.

### The test matrix

| Case | Expected under defaults (finding run) | Test |
|---|---|---|
| Pushed, clean | passed | `test_matrix_pushed` |
| Committed, unpushed | refused `head_not_pushed` | `test_matrix_unpushed` |
| Detached `HEAD`, pushed commit / unpushed commit | passed / refused with `git branch` hint | `test_matrix_detached` |
| Dirty, untracked or ignored local import (sibling in `scripts/analysis/`) | refused | `test_matrix_dirty_import` |
| Untracked sidecar, script pushed | refused `untracked` | `test_matrix_untracked_sidecar` |
| Zero remote-tracking refs | runs, status `no_remote` | `test_matrix_no_remote` |
| Unborn `HEAD` | runs, status `no_remote` | `test_unborn_head_follows_no_remote` |
| Submodule pushed / gitlink mismatch | passed / refused | `test_submodule_pushed_passes`, `test_submodule_gitlink_mismatch_refused` |
| Shallow clone, `HEAD` contained / not contained | passed / refused with unshallow hint | `test_matrix_shallow` |
| Unknown key in `[run.pushed]` | error `invalid_param` | `test_matrix_unknown_config_key` |
| Digest in a git repo and in a copy without `.git`, with at least one import | equal | `test_digest_equal_without_git` |
| Local `bth run`, unpushed; `--bth-pristine` names the real branch | refused | `test_local_run_refuses_unpushed`, `test_pristine_keeps_branch` |
| `--bth-on-remote` unpushed, also with `--no-sidecar` | refused, no stub record | `test_on_remote_refuses_before_stub` |
| `run_tool(on_remote=...)` unpushed | `ok=False`, no stub record | `test_run_tool_on_remote_refuses_without_stub` |
| `run_tool` refusal | `error_code = "unpushed_run_code"` | `test_mcp_refusal_envelope` |
| Override reason given | runs, status `exempt` | `test_override_flag_records_exempt` |

Test repositories use a local bare `origin` and set `GIT_CONFIG_GLOBAL=/dev/null`.

## Acceptance

- [FR-1] `uv run pytest tests/test_pushed_gate.py -k "classify_table or incident_sidecar or smoke_stage"`
- [FR-2] `uv run pytest tests/test_pushed_gate.py -k "matrix"`
- [FR-3] `uv run pytest tests/test_code_closure.py`
- [FR-4] `uv run pytest tests/test_pushed_gate.py -k "no_remote or unborn"`
- [FR-5] `uv run pytest tests/test_pushed_gate_wiring.py -k "local_run_refuses_unpushed or pristine_keeps_branch"`
- [FR-6] `uv run pytest tests/test_pushed_gate_wiring.py -k "submit"`
- [FR-7] `uv run pytest tests/test_pushed_gate_wiring.py -k "attestation or slurm or digest_equal"`
- [FR-8] `uv run pytest tests/test_pushed_gate_wiring.py -k "on_remote"`
- [FR-9] `uv run pytest tests/test_pushed_gate.py -k "config"`
- [FR-10] `uv run pytest tests/test_pushed_gate_wiring.py -k "metadata or silent_on_stderr"`
- [FR-11] `uv run pytest tests/test_pushed_gate_wiring.py -k "mcp_refusal_envelope or override_flag or run_cli_tool_new_params"`
- [FR-11] `uv run pytest tests/test_errors.py tests/test_mcp_wire_completeness.py tests/test_cli_flag_contracts.py`
- [FR-12] `uv run pytest tests/test_pushed_gate.py -k "submodule"`

## Assumptions

| id | text | load_bearing | status | evidence |
|----|------|--------------|--------|----------|
| A1 | The dirty-tree refusal ends before the pristine worktree is prepared, so a check between them sees the real branch | yes | verified | read: src/bathos/runner.py:2416-2465 |
| A2 | gate_stage is pure and maps a declared non-canonical stage to validation | yes | verified | read: src/bathos/sidecar.py:764-775 |
| A3 | The sidecar is parsed even under --no-sidecar | yes | verified | read: src/bathos/runner.py:2229-2236 |
| A4 | _find_script_path returns None for -m and for non-.py files | yes | verified | read: src/bathos/runner.py:595-681 |
| A5 | git status omits ignored and assume-unchanged files, while ls-tree against hash-object detects both | yes | unverified | deferred: probed 261221 with git 2.43.0 in a temp repo (both status outputs empty, blobs differed); no spike.json, this task writes one file; test_matrix_dirty_import locks it |
| A6 | A superproject ls-tree lists only a gitlink, not files inside the submodule, and for-each-ref --contains lists origin/HEAD as a symref | yes | unverified | deferred: probed 261221 with git 2.43.0; locked by the submodule and matrix tests |
| A7 | After fetch --depth 1 a pushed older HEAD can be reported as not contained | no | unverified | deferred: probed 261221 with git 2.43.0 (0 refs contained it) |
| A8 | The myxcel tree verification counts untracked, non-ignored files under declared directories, so a node may have no verified sha | yes | unverified | deferred: read in the installed cisternal tree_manifest.verify_tree, outside this workspace; FR-7 step 2 handles both outcomes |
| A9 | myxcel push excludes .git and writes .myxcel_provenance.json with git_sha | no | unverified | deferred: sibling repo, exclude layering not traced to the end; if .git is copied the live sha is used, and if the file is absent the node fails closed |
| A10 | launch_remote_run is called directly by run_tool as well as run_script | yes | verified | read: src/bathos/mcp.py:5249; read: src/bathos/runner.py:2003 |
| A11 | env K=V applies to only the first command of a compound single string | yes | verified | read: src/bathos/cluster.py:266-269 |
| A12 | Existing SLURM tests that could meet the gate use no finding trigger | yes | unverified | deferred: tests/test_runner.py:2304-2318 and tests/test_outputs_remote_binding.py:85-91 are legacy sidecars, the other hits are campaign_id None; the search was by keyword, so the full suite on the remote settles it |
| A13 | Importing bathos does not import duckdb | yes | verified | read: src/bathos/__init__.py:5-33 |
| A14 | hash-object applies the same clean filters git used at commit (autocrlf, LFS), so clean files do not report modified | no | unverified | deferred: not probed; a false refusal is visible and overridable |
| A15 | In the submit tests, a finding sidecar sits in a directory outside git, so the gate allows it with status no_remote | yes | unverified | deferred: tests not run; tests/test_bth_submit.py patches push_project and submit_job, not subprocess |

## Prior art

- `src/bathos/pristine.py`: cleanliness refusal and pristine worktree (#4134, #4146). It checks local `HEAD` only.
- `src/bathos/parity/pins.py`: AST closure at lines 970-1008 and 1137-1415. The module imports `duckdb`, so it is not imported by the runner.
- `src/bathos/git_pin.py`: `pin_run` writes `refs/bathos/runs/*`, which nothing pushes.

Queries:
- Read of the cited symbols in `runner.py`, `cli_cyclopts.py`, `remote_run.py`, `cluster.py`, `sidecar.py`, `pristine.py`, `mcp.py`, `errors.py`, `git.py`, `parity/pins.py`.
- grep for `run_script(`, `launch_remote_run(`, `submit_job(`, `pin_run(` in `src/bathos`.

## Risks

| Risk | Mitigation |
|------|-----------|
| Existing workflows with finding sidecars start failing | `policy = "warn"` in `.bth.toml`, `BTH_PUSHED_POLICY=off`, or the override flag |
| A queued cluster job is refused on the node (wrapper script, direct sbatch, `--no-push-first` with a stale copy) | the refusal names `--bth-attest` and the override; the path table documents each case |
| Stale remote-tracking refs pass a deleted or force-pushed branch | documented; no network by design |
| Shallow clone gives a false refusal | unshallow hint |
| Tests that patch `subprocess.run` globally intercept the gate's git calls | git runs only for finding or exempt runs |
| A gate repository that is absent lets a script outside git run with only a `no_remote` record | open question Q3 |

## Design decisions

- **D1. Attestation replaces a SLURM bypass.** A compute node often has no `.git`, so the decision travels from the machine that has the refs.
- **D2. Content digests back the sha.** A sha alone does not show that the node's files are the checked ones, and the node's sha may be only a claim.
- **D3. gate_stage, not epistemic_class.** The classification must not depend on the local catalog.
- **D4. Declared outputs are not a trigger.** Exploratory runs declare outputs routinely.
- **D5. HEAD itself must be pushed.** Identical file content on an older pushed commit is not accepted; it keeps the rule and the attestation simple.
- **D6. One override flag.** There is no `--bth-pushed-policy`; a one-off exemption must carry a reason.

### Open questions

| ID | Question | Recommended default (used above) |
|---|---|---|
| Q1 | Are legacy sidecars with `[outcomes]`, and `[benchmark]` or `[validation]` sidecar kinds, findings? | No in Phase 1; projects add `finding_dirs`. Saying yes adds one trigger and needs `tests/test_runner.py:2702` updated |
| Q2 | Is a `git_sha` claimed by `.myxcel_provenance.json`, plus matching digests, enough to count as matching HEAD? | Yes; otherwise array jobs that write untracked files are refused |
| Q3 | Should a finding script outside any git repository be refused rather than take `no_remote`? | Keep `no_remote`; set `no_remote = "refuse"` to tighten |
| Q4 | Should `finding_dirs` default to `["scripts/analysis"]`? | No; the incident is already caught by its stage |

## Deferred (with triggers)

| Deferred item | Reopen when |
|---|---|
| Stranded-snapshot sweep and rescue (`bth stranded`, review BLOCKER 1) | Phase 1 is merged |
| Lifecycle hooks (`[run.hooks]`, review BLOCKER 4) | Phase 2 is merged or a project needs a custom hook |
| Composable managed git hooks (review BLOCKER 5) | a second bathos feature needs a git hook |
| `pyproject.toml` and `~/.bth/config.toml` config layers, per-stage overrides | a project needs a default across repositories |
| Sharing the closure with `parity/pins.py` | either copy needs a fix |

### Phase 2 must not repeat the sweep's delta error (BLOCKER 1)

- A diff of each snapshot against its parent misses files added in an ancestor, including a clean-tree pin that points at `HEAD` (`git_pin.py`, `pin_run`).
- Partition commits with `rev-list --stdin` over non-symref tips, without `--remotes` or `--branches` flags that re-add symrefs.
- For each orphaned commit list the full tree (`ls-tree -r -z`). Decide reachability by objects in `rev-list --objects` of branches and remotes, not by tip trees. Handle merges per parent; a root commit needs `--root`.
- `is_finding` is not a catalog column; join on `stage_name`, `campaign_id`, `outcome` with a left join.
- Rescue must not build a partial tree under `--limit`, and `update-ref` needs an all-zero old value when creating a ref.

### Phase 3 hooks must run before the detach (BLOCKERs 4 and 5)

- Every refusing pre-run hook runs in the preflight block, after the dirty-tree return and before `prepare_pristine_worktree`, never after `pin_run`.
- Post-run hooks run after the subprocess and before `_stepback_after_run` (`runner.py:2061`), using the durable root; the pristine worktree is already removed there.
- `install_managed_hooks` overwrites same-named hooks and `uninstall_managed_hooks` deletes the whole directory (`git_hooks.py:157-230`). `blast_radius_install_hook_cmd` must register a feature snippet, one dispatcher is rendered per hook name, and the directory is removed only when no feature remains.

## Fixer Tasks

### Task 1: closure module (FR-3)

**Files**: `src/bathos/code_closure.py`, `tests/test_code_closure.py`
**Gate**: `uv run pytest tests/test_code_closure.py`
**Scope estimate**: ~220 LOC

1. Implement the contract, including a test that importing the module loads neither `duckdb` nor `bathos.parity`.

### Task 2: config, classifier, check, attestation, errors (FR-1, FR-2, FR-4, FR-9, FR-12)

**Files**: `src/bathos/pushed_gate.py`, `src/bathos/errors.py`, `tests/test_pushed_gate.py`
**Gate**: `uv run pytest tests/test_pushed_gate.py tests/test_errors.py`
**Scope estimate**: ~700 LOC

1. Implement the config loader, `classify`, the check, remediation text, and attestation encode, decode and match.
2. Add the error code and exception entries.

### Task 3: local run, records, MCP and CLI (FR-5, FR-10, FR-11, FR-7)

**Files**: `src/bathos/runner.py`, `src/bathos/mcp.py`, `tests/test_pushed_gate_wiring.py`
**Gate**: `uv run pytest tests/test_pushed_gate_wiring.py tests/test_mcp_wire_completeness.py tests/test_cli_flag_contracts.py`
**Scope estimate**: ~350 LOC

1. Wire the check and the attestation consumer at the FR-5 point.
2. Write the metadata at both sites and add the parameters and refusal code.

### Task 4: submit, remote launch and docs (FR-6, FR-7, FR-8)

**Files**: `src/bathos/cli_cyclopts.py`, `src/bathos/cluster.py`, `src/bathos/remote_run.py`, `src/bathos/runner.py`, `src/bathos/mcp.py`, `agent_assets/skills/using-bathos/SKILL.md`, `src/bathos/agent_plugin.json`, `plugin/`, `.claude-plugin/marketplace.json`, `CHANGELOG.md`, `tests/test_pushed_gate_wiring.py`
**Gate**: `uv run pytest tests/test_pushed_gate_wiring.py tests/test_bth_submit.py tests/test_cluster.py tests/test_remote_run.py tests/test_parity_6928_capability_skew.py tests/test_agent_plugin.py`
**Scope estimate**: ~350 LOC

1. Add the submit gate, `--bth-attest`, the command forms and the launch gate, and pass the two new arguments from `run_script` to `launch_remote_run`, catching `UnpushedRunCodeError`.
2. Update the skill and changelog, then regenerate the plugin bundle (`uv run cisternal assets snapshot --out src/bathos/agent_plugin.json`, `uv run bth plugin repo-bundle`) and commit the output.

Run the full suite on a remote host, not locally.

## Diagram

```mermaid
flowchart TD
  A[Run or submit request] --> B{Finding run? FR-1}
  B -- no --> C[Run unchanged]
  B -- yes --> D{Valid attestation on this host? FR-7}
  D -- yes --> E[Record carried status, FR-10]
  D -- no --> F[Find imported files, FR-3]
  F --> G{Files match a pushed HEAD? FR-2, FR-4, FR-12}
  G -- yes --> H[Record and run, or attest and send, FR-6, FR-8]
  G -- no --> I[Refuse with git commands, FR-11]
```

## Revision log

- r0: Initial draft (external), reviewed with verdict REVISE_BEFORE_IMPL.
- r1: Phase 1 only. Resolves review BLOCKERs 2 and 3, the Phase 1 MAJORs and the test risks; defers BLOCKERs 1, 4 and 5. Corrects three r0 claims: the incident sidecar has no `[outputs]` table; a refused run has no `Run.metadata`; namespace-package files already resolve by path, so no closure extension is needed for them. Status: pending review.
