---
title: 'Pushed-branch provenance gate: refuse a finding run whose code is not on a pushed branch (debt #4272, Phase 1)'
description: 'bth run, bth submit and bth run --bth-on-remote refuse a finding-producing run whose script, sidecar or local imports are not committed and reachable from a remote-tracking ref, and warn for advisory runs. Compute and remote hosts skip the check only on a matching attestation.'
status: draft
task_id: 261221_s210_pushed_gate_parity_explorer
date: '261221'
backlog_ids: '7331'
---

# Spec: pushed-branch provenance gate (Phase 1)

## Goal

bathos refuses to run code that will produce a finding when that code is not on a pushed branch. It serves a researcher whose order-critical script can otherwise survive only in a local `refs/bathos/runs/*` snapshot (debt #4272, backlog #7331). The owner ruling is "refuse unpushed, configurable", refined by the owner decisions under "Design decisions". Line numbers below are from `202e6fbc`.

GitHub PR 280 is open and edits `cli_cyclopts.py`, `mcp.py` and `errors.py`. Locate every change in those three files by symbol name, and re-check the line numbers after PR 280 merges.

## Non-goals

- The stranded-snapshot sweep, rescue branches and lifecycle hooks (see "Deferred (with triggers)").
- Any network call. The check reads local remote-tracking refs, so a branch deleted on the server still counts as pushed until `git fetch --prune`.
- Tamper resistance. The attestation is unsigned and guards against mistakes, as the override flag does.
- Data files, configs, non-Python sourced files, `sys.path` edits and editable installs from other repositories. The closure does not follow them.
- Runs that bypass `bth run`: direct execution under `bathos.decorators.experiment` (`src/bathos/decorators.py:17-72` writes its own run) and callers of `capture_git_provenance` (`src/bathos/runlog/envelope.py:150-189`, no caller inside `src/bathos`).

## Functional requirements

- FR-1: bathos classifies each invocation as `finding`, `advisory` or `none` with the one decision table below.
  The function is `classify(...)` in `src/bathos/pushed_gate.py`. It is pure and needs no git or catalog access.
- FR-2: bathos decides whether code is pushed by comparing files with `HEAD` and testing that a remote-tracking ref contains `HEAD`.
  The procedure is in "A file is pushed only if its bytes are in a pushed HEAD".
- FR-3: bathos finds the repo-local files a Python entry script imports, using only the standard library.
  New module `src/bathos/code_closure.py`, contract in "The closure module takes source roots as input".
- FR-4: bathos applies `no_remote` to a repository with an unborn `HEAD` or no non-symref remote-tracking ref, and refuses a finding entry script that is outside any git repository.
  The second case is `outside_repo` (owner decision 2). Compute and remote hosts differ (FR-7).
- FR-5: `bth run` checks after the dirty-tree refusal and before the pristine worktree is created.
  In `_run_script_impl` this is between the `should_refuse_dirty` block (`src/bathos/runner.py:2416-2457`) and `pristine_ctx = None` / `prepare_pristine_worktree` (`runner.py:2459-2465`).
- FR-6: `bth submit` checks every time before it pushes or contacts the cluster, with or without `--bth-pristine`.
- FR-7: A compute-node or remote run skips the check only when an attestation matches its file contents, class and settings.
- FR-8: `bth run --bth-on-remote` checks on the local machine inside `launch_remote_run`, before any stub record or SSH call.
- FR-9: A project configures the gate under `[run.pushed]`, and an unknown key there stops the run.
- FR-10: bathos records every finding and advisory gate decision, and `bth run` prints one stderr line when such a run proceeds under `no_remote = "warn"`.
  Exemptions are recorded too. The line and its rules are in "Test risk: metadata stays out of assertions, and the gate adds at most one stderr line".
- FR-11: Refusals and the override reach the CLI and MCP surfaces with a stable error code and copy-pasteable commands.
- FR-12: bathos checks a file inside a submodule against the submodule's own commit and remotes.
- FR-13: bathos warns and records, but never refuses, an advisory run.

### BLOCKER 3: one decision table says which runs are findings

`level` comes from the first matching row. Exemption is applied afterwards and does not change `level`.

| Condition | `level` |
|---|---|
| Any finding trigger | `finding` |
| Else any advisory trigger | `advisory` |
| Else a declared `spike` stage | `advisory`, so the exemption is recorded |
| Else | `none`: no git call, no record |

| Exemption (only when `level` is not `none`) | `exempt_reason` |
|---|---|
| Non-empty override reason (`--bth-allow-unpushed-reason`) | `cli:<reason>` |
| Else experiment sidecar with `stage_name_raw == "spike"`, and no sidecar declares a finding stage | `stage:spike` |

| Finding trigger | Condition |
|---|---|
| `stage` | a sidecar has `stage_name_declared` and `gate_stage` in `validation`, `ablation`, `production` |
| `campaign` | `--campaign` / `--campaign-id` given |
| `parity_record` | `sidecar.parity_record` is non-empty |
| `deciding_check` | the `deciding_check_for` argument of the run is non-empty |
| `finding_dir` | the entry script's path, relative to the project config directory, is under a `finding_dirs` entry; `"."` is every script |

| Advisory trigger (owner decision 1) | Condition |
|---|---|
| `benchmark_sidecar` | sidecar kind `BENCHMARK` |
| `validation_sidecar` | sidecar kind `VALIDATION` |
| `unstaged_outcomes` | sidecar kind `EXPERIMENT`, no `stage_name`, non-empty `outcomes` |

| Case | `level` by default |
|---|---|
| `stage_name` = `"smoke"`, a typo, `"confirmatory"` or `"power"` | `finding` |
| `stage_name` = `exploration` or `calibration`, with or without `[observe]`, `[calibrate]`, `[outputs]` or `[outcomes]` | `none`, unless a finding trigger |
| No `stage_name` and no `[outcomes]` | `none`, unless a finding trigger |
| `[debug]` sidecar | `none`, unless a finding trigger |
| `--no-sidecar` with an adjacent sidecar present | same as without the flag; the gate parses the sidecar anyway (`runner.py:2229-2236`) |
| No sidecar, no campaign, no `finding_dirs` match | `none` |
| `[outputs]` or `[observe].outputs` declared | never a trigger on its own |

`gate_stage` is used instead of `epistemic_class`. `_resolve_run_epistemic_class` (`runner.py:869-887`) consults prior runs in the local catalog, so one sidecar could classify differently on the second run or on a compute node.

The original incident is refused by default, by trigger `stage`. `tev_design` commit `45457aada1` restored `scripts/analysis/wave1_stack_g0_masks.bth.toml` from the snapshot, and it declares `stage_name = "validation"`. That sidecar has no `[outputs]` table, and its `[experiment].campaign` key is not the `--campaign` argument.

Testable criterion: `test_classify_table` has one case per row of these tables, and `test_incident_sidecar_refused` runs a copy of that sidecar shape, untracked, under `scripts/analysis/` in a repo with a remote.

### A file is pushed only if its bytes are in a pushed HEAD

One function, `entry_files`, finds the entry files for `bth run`, submit and launch:

1. The script found by `_find_script_path` (`runner.py:595-681`).
2. A `-m <mod>` met by the scan `_find_script_path` uses (wrappers stripped, `uv`, `run` and `python` passed through, value flags consumed), before any script, is searched under cwd, cwd/src, the project base and its src, the repository top and its src, and discovered source roots (`bathos` excluded). Every match adds an entry (r5 recheck 3, 8): a package resolves to its `__main__.py`, and each entry records its package depth from the dotted name, so its `__init__.py` chain is walked to the search root (recheck 6), not to the first gap. In this scan an interpreter named `python3.<n>` counts as `python3`, also after `uv run`. Tests: `test_dash_m_package_and_versioned_python`, `test_dash_m_found_under_project_src_from_a_subdirectory`, `test_dash_m_every_match_is_checked_not_the_first`, `test_dash_m_init_above_a_package_without_init_is_checked`.
3. With neither, every argv token that names an existing file ending in `.py`, `.sh`, `.bash`, `.slurm`, `.R` or `.jl`.

Files under the running package's `bathos/harness_adapters/` are never entry files. If `_find_script_path` returns one, treat the result as `None` and apply rule 3 to the rest of argv, resolved against the run's cwd. A harness run therefore checks the harness file in `harness_argv`; `harness_run.py` is unchanged. A non-Python entry has no auto-bound sidecar.

The sidecar of a `bth run` invocation is `--sidecar`, else the file adjacent to the `_find_script_path` result, else none (`runner.py:2204-2238`). Every `Entry` of the invocation carries it; a `-m` module never adds its own adjacent file. `bth run` and launch classify and check once per invocation.

The checked files are the entry files, each invocation's effective sidecar (FR-6), the `__init__.py` files of each package a `-m` module runs under, walked by the dotted name's depth (r5), and, when `check_imports` is true, the import closure, seeded with the entries and those `__init__.py` files. Symlinks are resolved before files are grouped or hashed, because `ls-tree` holds a link's own blob while `hash-object` follows it. These steps are the pushed check only; the attestation digest is computed separately, without git (FR-7).

1. Group files by the `git rev-parse --show-toplevel` of their own directory.
2. An entry file or sidecar in no git repository is `outside_repo`, whatever `no_remote` says. An imported file in no repository is skipped and listed in `external_files`. A `--sidecar` in another repository is checked in that repository. With no entry file, the only group is the cwd's repository; if the cwd is in none, the outcome is `no_remote`.
3. A group with no `HEAD` (`git rev-parse --verify HEAD` fails) or no non-symref ref under `refs/remotes/` takes the `no_remote` path and skips steps 4, 5 and 7. With no `HEAD` it also skips step 6.
4. Compare `git ls-tree -z HEAD -- <paths>` with `git hash-object --stdin-paths`. Absent from `HEAD` is `untracked`; a different blob is `modified`. Do not use `git status`, which omits ignored and assume-unchanged files.
5. Run `git for-each-ref --contains <HEAD> --format="%(refname)%00%(symref)" refs/remotes[/<remote>]` and drop symref lines. No line left is `head_not_pushed`, also when refs exist only under other remotes. A shallow repository is still `head_not_pushed`, with a `git fetch --unshallow` hint (assumption A7).
6. For each group, walk `git rev-parse --show-superproject-working-tree` upward and require each superproject `HEAD` gitlink to equal the child's `HEAD`, else `gitlink_mismatch`.
7. A finding or advisory run with no entry file must also have no tracked changes (`git status --porcelain --untracked-files=no`), else `dirty_tree`. The record sets `untracked_unchecked`.
8. A failing or timed-out git command (30 s) is `git_error`.

Every git subprocess drops the variables in `_GIT_REPO_LOCATION_ENV_VARS` (`src/bathos/git.py:40-47`).

The outcome is the first that applies:

| Situation | `level = finding` | `level = advisory` |
|---|---|---|
| Any problem, `policy = refuse` | `refused` | `warned` |
| Any problem, `policy = warn` | `warned` | `warned` |
| A `no_remote` group under `no_remote = refuse` (problem `no_remote`, with its hint and override flag) | as row 1 | as row 2 |
| No problem, a `no_remote` group, `no_remote` = `warn` or `off` | `no_remote` | `no_remote` |
| Otherwise | `passed` | `passed` |

`policy = off` makes no git call and records `off` at either level. An exempt run records `exempt` and is not checked.

Remediation depends on the problem. Each repository gets one publish sequence, shared by all its problems (r5 recheck 4): `git -C <repo> add -- <files>` for untracked or modified files, `git -C <repo> commit -m ... -- <files and changed tracked paths>` (never `commit -a`; a renamed or deleted path is committed, not added), then `git -C <repo> push -u <remote> refs/heads/<branch>:refs/heads/<branch>` (r12). With more than 8 paths, and only on a run that will be refused, the commands read a NUL-separated list from the git directory (`--pathspec-from-file`). The remote is `[run.pushed] remote`, else the branch upstream when it is a remote, else `origin`, else the first remote. A push that may be rejected is followed by the line `# if the push is rejected: git -C <repo> fetch <remote>, then rerun`; the rerun then pushes to `bth-run-<sha>`. A detached `HEAD`, or a branch that cannot fast-forward, pushes to `bth-run-<sha>` directly, never forced. A shallow clone adds `fetch --unshallow`. Following the lines in order ends in a passed check, except in a single-branch clone, where pushing a new branch creates no tracking ref. Git-ignored files share one hint and are in no command: a generated module such as `_version.py` should not be force-added, so the hint names the override and `git add -f` for source. Every line of the hint is a `git` command or a `#` comment. `outside_repo` says to move the script into a repository, commit and push. Every refusal except `attestation_conflict` names the override.

### MAJOR: smoke, unborn HEAD, submodules and MCP annotations

- Smoke is not exempt. Do not add `"smoke"` to `CANONICAL_STAGES` or `STAGE_ALIASES`; `gate_stage` (`src/bathos/sidecar.py:764-775`) already maps it to `"validation"`. Criterion: `test_smoke_stage_is_finding`.
- Unborn `HEAD` follows the `no_remote` path. Criterion: `test_unborn_head_follows_no_remote`.
- A submodule path does not false-fail: its files are compared and its `HEAD` tested in the submodule, plus the gitlink walk (step 6). Criteria: `test_submodule_pushed_passes`, `test_submodule_gitlink_mismatch_refused`, `test_entry_inside_submodule_gitlink_mismatch_refused`.
- New parameters on `run_cli_tool` are plain `str` with `""` defaults (`src/bathos/mcp.py`, note above `run_cli_tool.__annotations__`, around line 5589). No `Annotated` or `Literal` in the `def`. Criterion: `test_run_cli_tool_new_params_wire`.

### BLOCKER 2: submit always checks, and hosts skip only on a matching attestation

In `submit()` (`src/bathos/cli_cyclopts.py`) the check runs immediately before `resolve_cluster_config` (line 1527), so before `ensure_remote_catalog_dir` and `push_project` (line 1563). It is outside `if bth_pristine:` (line 1440) and runs with `--no-push-first` too.

- `parse_submit_command` splits the command into segments. A token-list command is one segment. A single-string command (`cluster.py:254-256`) is split on its raw text at unquoted newlines, `;`, `&&`, `||`, `|`, `&`, `(` and `)` (r5 recheck 1). A `$(...)`, `$((...))`, `${...}` or backtick word stays one word, quoted for the tokens; a `bth run` inside a `$(...)` or backtick is a segment of its own. A `$'...'` word is decoded. Redirections (`2>&1`, `>log`, `&>`, `2>/dev/null`) are removed with their targets, unquoted `#` comments and backslash-newlines are dropped, and empty segments are dropped. A `bth run` whose script cannot be read (an unterminated quote, `$(`, backtick or `${`, or a script token holding one of those) carries `unresolved` with its reason. It is then handled by the no-entry rule of the submit bullet below (checked with `entries=[]`, the notice printed, no attestation).
- A segment is a `bth run` segment when `_find_bth_run_idx` (`cluster.py:97`) matches its tokens. Its inner argv is what that `bth run` receives as `script_path` plus arguments: it is the script and its arguments as cyclopts binds them (r5 recheck 7, 11). `bth run` options in `_BTH_RUN_VALUE_OPTS` and `_BTH_RUN_FLAG_OPTS` are read from anywhere before the first `--`; a value option takes the next token or `=value`; `--script-path X` counts as the script; option names accept `_` for `-`; negations (`--no-<flag>`) and list companions (`--empty-*`, `--no-no-*`) are dropped. An unknown option after the script stays in the argv, and everything after `--` is argv. `--sidecar` and `--no-sidecar` are read this way. Tests: `test_submit_table_script_and_sidecar` (30 command lines), `test_submit_inner_argv_matches_bash_and_cyclopts` (a stub `bth` run under bash, bound by the cyclopts app), `test_submit_launcher_round_trip`.
- It classifies each `bth run` segment once, as that invocation: the entries are `entry_files` of the inner argv, and each gets the resulting level and status. In any other segment it classifies each entry script on its own: every `.py` token with an adjacent sidecar (`pairs`), all `existing_py`, `entry_files` of the segment and each `-m` module. Each `--bth-attest PATH` (new, repeatable, for scripts hidden behind a wrapper) is classified on its own.
- It reads `--campaign-id`, `--deciding-check-for` and `--bth-allow-unpushed-reason` from `tokenized_cmd`, not `command`, so single-string commands are seen. `--campaign` is not a `bth run` option (debt 4299): it stays in the script's argv and the gate does not read it (`Segment.campaign` is the `--campaign-id` value only). A campaign or deciding-check value counts for every entry, whether or not it resolves.
- `submit()` also takes `--bth-allow-unpushed-reason`, which covers every entry. An override inside the command counts only when `parse_submit_command` returns exactly one segment and it is a `bth run` segment. Otherwise submit ignores it and prints a note, so one invocation's override never exempts another's script.
- An entry's effective sidecar is the one the node will use. In a `bth run` segment it is the invocation's sidecar: the segment's `--sidecar`; else `submit --sidecar` when `build_submit_command` injects it (`cluster.py:117-134`: the first `bth run` of a token-list command with neither `--sidecar` nor `--no-sidecar`); else the file adjacent to the script. `--no-sidecar` stops only the injection. In other segments it is `submit --sidecar` when the command holds no `bth run`, else the adjacent file. A `--bth-attest` entry uses the adjacent file. The digest uses the effective sidecar. Classification reads it and also `submit --sidecar`.
- It parses each sidecar itself. A sidecar that exists and does not parse blocks the submit with `sidecar_invalid`. The existing `parsed_sidecar` is set to `None` under a broad `except` that only warns, so the gate must not reuse it.
- A refusal prints `BLOCKED [unpushed_run_code]: ...`, the summary line with the first paths, and the remediation, and exits 1. A `warned` result prints one `pushed-gate: ...; submitting anyway (...)` line to stderr and submits. An override or `policy = off` prints that the run was not checked. A `no_remote` result prints one `note:` line to stderr.
- When the tokens hold no `bth run` and either name no code file or name a non-`.py` one, submit notes that the node may not be able to accept an attestation, and that an override must then go on the inner `bth run`.
- A `bth run` segment with no entry file is still classified and checked, with `entries=[]`. It yields no attestation, and submit notes that the node checks alone, refuses where git cannot answer, and that an override must go on the inner `bth run`.
- When `BTH_PUSHED_POLICY` made a finding entry `warned` or `off`, submit notes that the variable is not forwarded and the node may refuse.
- If one relpath gets two different digests (the same script with two sidecars), neither is attested. When either is a finding and `policy = refuse`, the submit is blocked with problem `attestation_conflict`; otherwise it notes the omission. Two results with the same digest merge into one entry with the stronger `level` and the less permissive `status`, in the order `warned`, `off`, `no_remote`, `exempt`, `passed`. An override does not clear `attestation_conflict`. Its message and `resolution_hint` say to submit the two invocations separately, replacing the generic hint.

An attestation is emitted when at least one entry has `level` other than `none`. Other submits keep a byte-identical command. The value is `v1:` followed by base64url of zlib-compressed JSON:

```json
{"v": 1, "entries": {"<relpath>": {"digest": "<sha256>", "level": "finding|advisory",
  "status": "passed|warned|exempt|no_remote|off", "reason": "<exempt reason or empty>",
  "head_sha": "<40 hex or empty>"}}}
```

- There is one entry per entry script whose `level` is not `none`; the scripts of one `bth run` segment share its level and status. Its digest is SHA-256 over, for each digest file in sorted relpath order, `relpath + "\0" + sha256(bytes) + "\n"`.
- Both sides compute the digest with no git call. The base directory is that of the nearest `.bth.toml` above the script; else the nearest ancestor holding `.git` or `.myxcel_provenance.json`; else the script's directory.
- The closure roots are derived from the base: the entry's directory, `_discover_python_source_roots(base)`, the base, `base/src` and `base/scripts`; for `-m`, the cwd first.
- The digest files are the entry, its effective sidecar, the `__init__.py` files of a `-m` module's packages, walked by dotted depth (r5), and every closure file under the base. Closure files outside the base take part in the pushed check only. `myxcel push` copies the project directory, so relpaths agree.

The transport is the environment variable `BTH_PUSHED_ATTESTATION`.

- `build_submit_command` (`src/bathos/cluster.py:229-293`) gains `attestation: str | None = None`. When set, it prefixes `export BTH_PUSHED_ATTESTATION=<value>;\n` to the command it would otherwise return; an `env K=V` prefix would cover only the first command of a compound string (`cluster.py:266-269`). When `None`, output is unchanged.
- `_build_remote_bth_run_shell` (`src/bathos/remote_run.py:382-441`) adds it to `env_prefix`.

A consumer is `bth run` with the variable set. It classifies its own invocation (`level`), then skips its check only if the value decodes with `v == 1`, there is at least one entry file, and every entry file has an attested entry that satisfies all of:

1. `digest` equals the one computed locally.
2. The attested `level` is at least the consumer's: an `advisory` entry never satisfies a `finding` run.
3. For a `finding` run the attested `status` is strong enough for the consumer's own settings: `passed` and `exempt` always; `no_remote` only if `no_remote` is not `refuse`; `warned` and `off` only if `policy` is not `refuse`. An `advisory` run accepts any status.

The commit is recorded, not compared. `head_sha` in the record is the attested, checked commit. `node_sha` is `capture_run_git_state(script, cwd).sha`, else the `git_sha` claimed by the nearest `.myxcel_provenance.json` above the script, else empty. `head_match` is `verified` or `claimed` when the two are equal (by the source of `node_sha`), `differs` when both are non-empty and unequal, and `none` when either is empty. With `differs`, `Run.git_hash` may name a later commit, so readers use `pushed_gate.head_sha`.

A skip records the carried `status` with `checked_by = "attestation"` and never upgrades it. When entries differ, the record takes the first of `warned`, `no_remote`, `off`, `exempt`, `passed` that occurs. The variable stays in the child environment; a nested `bth run` can reuse it only for an identical attested script.

Otherwise the run is not skipped and checks locally. A run with `SLURM_JOB_ID` set or `BTH_REMOTE_LAUNCH=1` does not apply `no_remote` here: `outside_repo`, a run with no entry file whose cwd is in no repository, no commit and no remote-tracking ref are all `unverifiable`, a problem that refuses or warns by the outcome table. There is no unconditional SLURM bypass.

Testable criteria: `test_submit_cli_refuses_unpushed_before_any_push`, `test_cli_submit_sidecar_applies_when_inner_run_says_no_sidecar` (outside enforced directories, `--sidecar X` with stage validation; unpushed, refused for token-list, single-string and no-`bth run` commands; pushed, the digest includes X for token-list and no-`bth run` commands, and the adjacent sidecar, if any, for a single-string `bth run`), `test_submit_gate_same_script_two_sidecars_is_a_conflict` (the override does not clear it and the message does not name the flag), `test_cli_dash_m_module_is_checked` (with and without a `.py` argument, with `pkg/run.bth.toml` present, also through `uv run python -m`), `test_entry_files_rule_three_for_pytest`, `test_cli_single_string_compound_refuses_unpushed_second` (including a backslash continuation and `2>&1`), `test_submit_gate_no_entry_file_notes_and_attests_nothing`, `test_no_entry_outside_git_refuses_under_no_remote_refuse`, `test_same_digest_merge_keeps_the_less_permissive_status`, `test_cli_override_on_second_run_does_not_cover_first` (`a.py` with the flag `&&` `b.py`), `(no test; dropped in r8)`, `test_attestation_weaker_entry_not_skipped` (spike, validation and non-finding), `test_attestation_weaker_entry_not_skipped` (advisory entry, and `warned` entry under `refuse`), `test_node_attestation_skip_and_mismatch` (missing, changed file), `test_node_sha_differs_skips` (copy without `.git`), `test_slurm_without_attestation_no_git_refused`.

### The path table leaves no path silently unchecked

Where a row says refused, an advisory run warns and runs.

| Path | Where it checks | When it skips, or what is not covered |
|---|---|---|
| Local `bth run` (CLI, MCP `run_tool`) | `_run_script_impl`, FR-5 | only on a matching attestation |
| `closing.py:1234`, `harness_run.py:178` | through `run_script` | same as local; harness adapters are never entries |
| Script outside any git repository | local, submit and launch: `outside_repo` | refused unless overridden |
| `bth submit` | `submit()`, before `resolve_cluster_config` | never |
| Compute-node or remote `bth run` | `_run_script_impl` | only on a matching attestation; otherwise `unverifiable` where git cannot answer |
| Inner command on a node that is not `bth run` | submit only | nothing on the node |
| Wrapper script submitted without `--bth-attest` | submit checks the wrapper | the inner finding run has no attested entry, checks on the node, and is refused where the node has no usable git |
| `bth run --bth-on-remote` (CLI and `run_tool`) | `launch_remote_run`, after `_resolve_local_sidecar` and the outputs check, before `_emit_remote_dispatched_stub` (`remote_run.py:491-553`) | never locally |
| Direct `sbatch` or `myxcel submit-job` | the node, with no attestation | refused where the node has no usable git, unless overridden |
| Host running a bathos without this gate | submit or launch side only | the node ignores the variable |
| `bathos.decorators.experiment`, `capture_git_provenance` | not checked | out of scope, listed in Non-goals |

`run_tool` calls `launch_remote_run` directly (`mcp.py` around line 5249), so a check in `run_script` alone would miss it. `launch_remote_run` gains `deciding_check_for` and `allow_unpushed_reason`, which `run_script` and `run_tool` pass. A raw campaign string counts, as in submit. `_build_remote_bth_run_shell` appends `--deciding-check-for` and `--bth-allow-unpushed-reason` to the remote `bth run`, each only when non-empty; a remote bathos without this gate rejects the override flag as unknown.

`_resolve_local_sidecar` returns no sidecar under `--no-sidecar` (`remote_run.py:202-212`), so the launch gate resolves and parses the adjacent sidecar itself. `launch_remote_run` prints the launch's stderr line itself, because the CLI reaches it through `run_tool` without `run_script`. Its result carries an `advisories` list; the `run_tool` remote branch returns it as `warnings` in place of its fixed `[]`, and `run_script` only collects it. Both treat a missing list as empty. A refusal raises `UnpushedRunCodeError`; `run_script` prints the JSON and returns 1, and `run_tool` returns `ok=False`.

With or without `--push-bundle`, the remote skips on a matching attestation and otherwise checks its own refs.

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

`pushed_gate.py` passes the roots listed under BLOCKER 2, using `_discover_python_source_roots` (`src/bathos/pristine.py:373-439`). The pushed check adds the repository root and its `src/` and `scripts/` when they differ from the base. `parity/pins.py` is not changed in Phase 1.

### Configuration has one table and one environment variable

| Key in `[run.pushed]` | Values | Default |
|---|---|---|
| `policy` | `off`, `warn`, `refuse` | `refuse` |
| `no_remote` | `off`, `warn`, `refuse` | `warn` |
| `remote` | remote name, `""` for any | `""` |
| `finding_dirs` | list of relative directory prefixes, normalised; `"."` is every script; an absolute path or a `..` part is refused | `[]` |
| `check_imports` | bool | `true` |

The table is read from the nearest `.bth.toml` above the first entry file, or above the cwd with none. `BTH_PUSHED_POLICY` overrides `policy`; an invalid value stops the run. An unknown key or wrong type raises `PushedGateConfigError` (`invalid_param`), including for `level = none` runs. A `.bth.toml` that is not valid TOML is skipped with an advisory, as the runner already tolerates one (`runner.py:2095-2104`). `load_run_pristine_config` reads only known `[run]` keys (`pristine.py:87-133`), so the new sub-table does not break it.

### Test risk: metadata stays out of assertions, and the gate adds at most one stderr line

A refused run returns before any `Run` exists, so it is recorded only in the `run.preflight_unpushed_refused` event and the advisory list.

For other `finding` or `advisory` runs, `Run.metadata["pushed_gate"]` holds `v`, `level`, `status`, `triggers`, `exempt_reason`, `policy`, `policy_source`, `head_sha`, `node_sha`, `branch`, `remote_ref`, `checked_by` (`local` or `attestation`), `head_match` (`verified`, `claimed`, `differs`, `none`), `problems`, `untracked_unchecked`, `external_files`, `dynamic_sites`, `parse_errors`, `check_imports`, `imports_checked` and `host_attestation` (empty, or on a host `absent`, `mismatch` or `no_entry`). The same object goes to the `run.pushed_gate` event. `none` runs get neither.

The record is written only through `_with_metadata_key`:

- at `Run` construction, around the `initial_meta` string (`runner.py:3573`);
- again beside the `bathos` identity merge after the script's result replaces metadata (`runner.py:4697`), with `preserve_non_dict=True`;
- `"pushed_gate"` joins `_without_metadata_keys` at `runner.py:4424`, so a script cannot forge it, and `_INTERNAL_METADATA_KEYS` (`runner.py:890`).

The final status of the record decides what is printed, the same for both levels:

| Status on `bth run` | stderr | advisory list (`run_advisories_var`) |
|---|---|---|
| `warned` | one line, `pushed-gate: ...` | code `pushed_gate_warn` (finding) or `pushed_gate_advisory` |
| `no_remote` under `no_remote = "warn"` | the one line below | code `pushed_gate_no_remote` |
| `no_remote` under `no_remote = "off"`; `passed` | nothing | nothing |
| `exempt` by spike stage | `pushed-gate: spike stage: this run was not checked` | code `pushed_gate_unchecked` |
| `exempt` by the one-off reason, or `off`, at level `finding` | one line saying the code was not checked | nothing |

The `no_remote` line is this constant, whatever the cause (no commit, no remote-tracking ref, or no entry file and a cwd outside git):

```text
note: pushed-gate: no remote-tracking ref confirms this code is pushed (no_remote = "warn"); running anyway (no_remote = "off" silences this)
```

- It goes to `sys.stderr` with `print`, once per process however many groups are `no_remote`, when the gate lets the run continue. It never goes to stdout, so the JSON result of `bth run` stays parseable. The guard is a flag in `pushed_gate.py` that the autouse fixture in `tests/conftest.py` resets.
- It does not go through `_advise`, which prefixes `WARNING:` (`runner.py:176-182`). The advisory is appended separately.
- A run that skips on an attestation and records `no_remote` prints it too, under the consumer's `no_remote = "warn"`.
- For `--bth-on-remote`, `launch_remote_run` prints it. The remote `bth run` is a separate process and applies the same rules to its own stderr.

A static search of `tests/` for exact stderr assertions and for parsing of combined output found one test that must change. `test_runner_remote_strict_output_binding_and_sidecar_cache` in `tests/test_outputs_remote_binding.py` runs an advisory sidecar with `BTH_REMOTE_LAUNCH=1` and parses `cli_ok.output` (stdout plus stderr) as JSON; the `warned` line breaks it, not the `no_remote` line. It must parse `cli_ok.stdout`. The `"WARNING" not in` assertion in `tests/test_breakdown_sidecar.py` survives the `note:` prefix, while its two exact `warnings` assertions filter out `pushed_gate_no_remote`. The search only pairs a run and an assertion inside one test function.

SLURM tests whose sidecars have `[outcomes]` and no stage (`tests/test_runner_slurm_ingest.py`, `tests/test_runner.py:2729`) become advisory, so they warn and still run.

Testable criteria: `test_no_remote_prints_one_stderr_line` (exactly the line above, once; nothing on stdout; nothing under `no_remote = "off"`), `test_attested_no_remote_prints_one_stderr_line`, `test_attested_no_remote_prints_one_stderr_line`, `(no test; dropped in r8)`, `test_metadata_survives_nondict_result`, `test_exploratory_run_adds_no_metadata`, `test_advisory_unpushed_warns_and_runs`, `test_advisory_outside_git_warns`, `test_advisory_under_policy_off_records_only`.

### Errors reach MCP with their own codes

- `BathosErrorCode.UNPUSHED_RUN_CODE = "unpushed_run_code"`, appended after `BTH_DOCTOR_ERROR` (`src/bathos/errors.py:349`), with a `RESOLUTION_HINTS` entry.
- `EXCEPTION_TO_CODE` gains `UnpushedRunCodeError` and `PushedGateConfigError` (`invalid_param`), and the internal `_GitError` (`internal`, caught inside `check`; r5).
- `unpushed_run_code` joins `refusal_codes` in `run_tool` (`mcp.py`, around line 5456).
- `run_script` and `_run_script_impl` gain `allow_unpushed_reason: str = ""`. `run_tool` and `mcp_run_tool` gain `allow_unpushed_reason`; `run_cli_tool` gains `bth_allow_unpushed_reason`.
- A refused `bth run` prints the summary line and the hint on stderr and one JSON object on stdout: the run result with `ok = false`, `error_code`, `error`, `kinds`, `count`, the first 3 `paths` and `resolution_hint`, and no full record. MCP returns the same object, with `allow_unpushed_reason` in the hint. A direct `run_script` caller prints the object itself, without the hint. The full record is in the `run.preflight_unpushed_refused` event.
- `PushedGateConfigError` is never left to surface as a traceback. `_run_script_impl` prints the same JSON shape with `invalid_param` and returns 1, `submit()` prints `BLOCKED [invalid_param]` and exits 1, and both `run_tool` branches return `ok=False`. The `run_script` remote branch handles it too, because it returns before `_run_script_impl` (`runner.py:1990-2029`).

### Interfaces shared by the tasks

```python
# src/bathos/pushed_gate.py  (all dataclasses frozen)
class Entry:            path: Path; sidecar: Path | None; via_module: bool = False; package_depth: int = 0
                        # Attach a sidecar with dataclasses.replace(entry, sidecar=...); never rebuild an Entry from its fields (that drops package_depth)
def entry_files(argv: Sequence[str], cwd: Path) -> list[Entry]     # Entry.via_module marks a -m module (r5)
class PushedGateConfig: policy: str; no_remote: str; remote: str; finding_dirs: tuple[str, ...]
                        check_imports: bool; policy_source: str; project_dir: Path | None
                        advisories: tuple[str, ...]
def load_config(start: Path) -> PushedGateConfig          # raises PushedGateConfigError
def adjacent_sidecar(script: Path) -> Path | None        # public (r5)
def emit_no_remote_notice() -> bool                      # one stderr line per process (r5)
class Segment:          argv: tuple[str, ...]; is_bth_run: bool; sidecar: str; no_sidecar: bool
                        campaign: str; deciding_check_for: str; allow_unpushed_reason: str; unresolved: str   # r5, r6
def parse_submit_command(command: Sequence[str]) -> list[Segment]   # argv: inner argv, else the segment's tokens; Segment.unresolved: why a bth run script cannot be read (argv then empty)
class Classification:   level: Literal["finding", "advisory", "none"]
                        triggers: tuple[str, ...]; exempt_reason: str   # "" = not exempt
def classify(*, sidecars: Sequence[Sidecar], entries: Sequence[Path], config: PushedGateConfig,
             campaign: str = "", deciding_check_for: str = "",
             override_reason: str = "") -> Classification
# submit calls classify and check once per bth run segment (entries may be empty)
# and once per entry script elsewhere; bth run calls them once per invocation
class Problem:          kind: str; path: str; repo: str; detail: str; hint: str   # hint: runnable commands (r5)
    # untracked modified outside_repo head_not_pushed gitlink_mismatch dirty_tree
    # no_remote unverifiable git_error attestation_conflict
class CheckResult:      status: Literal["passed", "warned", "refused", "no_remote", "off"]
                        head_sha: str; branch: str; remote_ref: str
                        problems: tuple[Problem, ...]; untracked_unchecked: bool
                        external_files: tuple[str, ...]; dynamic_sites: tuple[str, ...]
                        parse_errors: tuple[str, ...]
def check(entries: Sequence[Entry], *, cwd: Path, config: PushedGateConfig,
          level: str, on_host: bool, sidecar: Path | None = None) -> CheckResult
# sidecar: the effective sidecar, checked even with no entries (r5). level "none" returns passed without a check; do not call it.
# The caller applies an exemption and prints the no_remote notice; check does neither (r5).
def entry_digest(entry: Entry, *, cwd: Path, config: PushedGateConfig) -> tuple[str, str]  # relpath, sha256
class Attested:         digest: str; level: str; status: str; reason: str; head_sha: str
def encode_attestation(entries: Mapping[str, Attested]) -> str
def decode_attestation(value: str) -> dict[str, Attested] | None     # None if malformed or v != 1
def match_attestation(value: str, entries: Sequence[Entry], *, cwd: Path, level: str,
                      config: PushedGateConfig) -> dict[str, Attested] | None
def gate_record(classification: Classification, config: PushedGateConfig, *,
                result: CheckResult | None = None,          # a local check
                attested: Mapping[str, Attested] | None = None,   # a skip
                node_sha: str = "", node_sha_source: str = "") -> dict   # the metadata["pushed_gate"] fields
# neither result nor attested: an exempt run, or policy = off
def refusal_payload(record: dict) -> dict   # error_code, error, resolution_hint, pushed_gate

# src/bathos/errors.py
class UnpushedRunCodeError(BathosError):  __init__(message, *, payload: dict | None = None); attribute payload   # refusal_payload() (r5)
class PushedGateConfigError(BathosError)
```

Both subclass `BathosError` (`errors.py:1032`), not `RemoteLaunchError`, which `run_tool` would report as `remote_launch_failed`.

### The test matrix

| Case | Expected under defaults (finding run unless said) | Test |
|---|---|---|
| Pushed, clean | passed | `test_matrix_pushed` |
| Committed, unpushed | refused `head_not_pushed` | `test_matrix_unpushed` |
| Detached `HEAD`, pushed commit / unpushed commit | passed / refused with `git branch` hint | `test_matrix_detached` |
| Dirty, untracked or ignored local import (sibling in `scripts/analysis/`) | refused | `test_matrix_dirty_import` |
| Untracked sidecar, script pushed | refused `untracked` | `test_matrix_untracked_sidecar` |
| Zero remote-tracking refs | runs, status `no_remote` | `test_matrix_no_remote` |
| Unborn `HEAD` | runs, status `no_remote` | `test_unborn_head_follows_no_remote` |
| Script outside git | refused `outside_repo`; runs as `exempt` with a reason | `test_script_outside_git` |
| Submodule pushed / gitlink mismatch | passed / refused | `test_submodule_pushed_passes`, `test_submodule_gitlink_mismatch_refused` |
| `python -m pkg.run cfg.py`, module unpushed | refused | `test_dash_m_with_py_argument_checks_module` |
| Harness run with a campaign | checks the harness file, not the adapter | `test_harness_run_checks_harness_not_adapter` |
| Shallow clone, `HEAD` contained / not contained | passed / refused with unshallow hint | `test_matrix_shallow` |
| Unknown key in `[run.pushed]` | error `invalid_param` | `test_matrix_unknown_config_key` |
| Advisory: unpushed / outside git / `policy = off` | runs, `warned` / `warned` / `off` | `test_advisory_*` |
| Digest in a git repo and in a copy without `.git`, with at least one import | equal | `test_digest_equal_without_git` |
| Local `bth run`, unpushed; `--bth-pristine` names the real branch | refused | `test_local_run_refuses_unpushed`, `test_pristine_keeps_branch` |
| `--bth-on-remote` unpushed, also with `--no-sidecar` | refused, no stub record | `test_launch_refuses_unpushed_before_stub_and_ssh` |
| `--bth-on-remote` with deciding check or override | flags forwarded when set, absent when empty | `test_run_script_on_remote_forwards_the_override` |
| `run_tool(on_remote=...)` unpushed | `ok=False`, no stub record | `test_mcp_refusal_envelope` |
| `run_tool` refusal | `error_code = "unpushed_run_code"` | `test_mcp_refusal_envelope` |
| Override reason given | runs, status `exempt` | `test_override_flag_records_exempt` |
| Submit of `bth run -- python -m pkg.run`, pushed | node digests match the attested ones | `test_cli_dash_m_module_is_checked` |
| Submit of `bth run -- uv run pytest tests/x.py` with `tests/x.bth.toml` | no `attestation_conflict` | `test_entry_files_rule_three_for_pytest` |
| Submit of a multi-line string | one segment per command | `test_cli_single_string_compound_refuses_unpushed_second` |
| Submit of `bth run` with no entry file | checked once, note printed, no attestation | `test_submit_gate_no_entry_file_notes_and_attests_nothing` |
| Compute host, no entry file, no git | refused `unverifiable` | `test_no_entry_outside_git_refuses_under_no_remote_refuse` |
| Record for a local check, a skip and an exempt run | same fields | `test_gate_record_fields_local` |
| `no_remote = "warn"`, run proceeds | one stderr line | `test_no_remote_prints_one_stderr_line` |

Gate test repositories that need a remote use a local bare `origin` and set `GIT_CONFIG_GLOBAL=/dev/null`.

## Acceptance

- [FR-1] `uv run pytest tests/test_pushed_gate.py -k "classify_table or incident_sidecar or smoke_stage"`
- [FR-2] `uv run pytest tests/test_pushed_gate.py -k "matrix or dash_m or harness"`
- [FR-3] `uv run pytest tests/test_code_closure.py`
- [FR-4] `uv run pytest tests/test_pushed_gate.py -k "no_remote or unborn or outside_git"`
- [FR-5] `uv run pytest tests/test_pushed_gate_wiring.py -k "local_run_refuses_unpushed or pristine_keeps_branch"`
- [FR-6] `uv run pytest tests/test_pushed_gate_wiring.py -k "submit"`
- [FR-6] `uv run pytest tests/test_pushed_gate.py -k "parse_submit"`
- [FR-7] `uv run pytest tests/test_pushed_gate_wiring.py -k "attestation or slurm or digest_equal or node_sha"`
- [FR-8] `uv run pytest tests/test_pushed_gate_wiring.py -k "on_remote"`
- [FR-9] `uv run pytest tests/test_pushed_gate.py -k "config"`
- [FR-10] `uv run pytest tests/test_pushed_gate_wiring.py -k "metadata or stderr_line"`
- [FR-10] `uv run pytest tests/test_pushed_gate.py -k "gate_record"`
- [FR-11] `uv run pytest tests/test_pushed_gate_wiring.py -k "mcp_refusal_envelope or override_flag or run_cli_tool_new_params"`
- [FR-11] `uv run pytest tests/test_errors.py tests/test_mcp_wire_completeness.py tests/test_cli_flag_contracts.py`
- [FR-12] `uv run pytest tests/test_pushed_gate.py -k "submodule"`
- [FR-13] `uv run pytest tests/test_pushed_gate.py tests/test_pushed_gate_wiring.py -k "advisory"`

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
| A8 | The myxcel tree verification counts untracked, non-ignored files under declared directories, so a node may have no verified sha | yes | unverified | deferred: read in the installed cisternal tree_manifest.verify_tree, outside this workspace; attestation matching does not depend on it |
| A9 | myxcel push excludes .git and writes .myxcel_provenance.json with git_sha | no | unverified | deferred: sibling repo, exclude layering not traced to the end; if .git is copied the live sha is used, and if the file is absent the node fails closed |
| A10 | launch_remote_run is called directly by run_tool as well as run_script | yes | verified | read: src/bathos/mcp.py:5249; read: src/bathos/runner.py:2003 |
| A11 | env K=V applies to only the first command of a compound single string | yes | verified | read: src/bathos/cluster.py:266-269 |
| A12 | The existing tests that the gate would change are the ones listed in Task 4 | yes | unverified | deferred: static search of tests/, which pairs a run and an assertion only inside one test function, plus reading some tests; no test was run, so the full suite on a remote host settles it |
| A13 | Importing bathos does not import duckdb | yes | verified | read: src/bathos/__init__.py:5-33 |
| A14 | hash-object applies the same clean filters git used at commit (autocrlf, LFS), so clean files do not report modified | no | unverified | deferred: not probed; a false refusal is visible and overridable |
| A15 | Two submit tests with finding sidecars run in a directory outside git and expect success, so owner decision 2 refuses them until they use the fixture | yes | verified | read: tests/test_bth_submit.py:440-510; read: tests/test_bth_submit.py:632-680 |
| A16 | GitState.sha is None unless the hash is 40 hex characters | no | unverified | deferred: read in the installed cisternal provenance/channels.py line 82, outside this workspace |
| A17 | Campaign tests that run python -c with no cwd would be judged against the checkout the suite runs in | yes | verified | read: tests/stepback/test_lifecycle_seams.py:179-187 |
| A18 | Under the default config the existing dirty-tree policy does not refuse a run in a new repository with no commit and untracked files, so the test fixture needs no commit | yes | verified | read: src/bathos/pristine.py:31; read: src/bathos/pristine.py:236-250 |
| A19 | A CLI bth run with --bth-on-remote reaches launch_remote_run through run_tool, not run_script | yes | verified | read: src/bathos/mcp.py:5249 |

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
| Existing workflows with finding sidecars, or with scripts outside git, start failing | `policy = "warn"` in `.bth.toml`, `BTH_PUSHED_POLICY=off`, or the override flag |
| A queued cluster job is refused on the node (wrapper script, direct sbatch, `--no-push-first` with a stale copy, env-only policy) | the refusal names `--bth-attest` and the override; submit prints a note where it can tell |
| A later push that changes a covered file refuses an already queued job | intended |
| Files the digest does not cover (outside the base, dynamic loads, non-Python or data files, `sys.path` edits) may differ from the attested commit | recorded `head_match = differs`; documented |
| Stale remote-tracking refs pass a deleted or force-pushed branch | documented; no network by design |
| Shallow clone gives a false refusal | unshallow hint |
| Tests that patch `subprocess.run` globally intercept the gate's git calls | git runs only for `finding` or `advisory` runs |

## Design decisions

- **D1. Attestation replaces a SLURM bypass.** A compute node often has no `.git`, so the decision travels from the machine that has the refs.
- **D2. Content digests identify the code.** The node's sha is recorded, not compared, so a later unrelated push does not refuse a queued job.
- **D3. gate_stage, not epistemic_class.** The classification must not depend on the local catalog.
- **D4. Declared outputs are not a trigger.** Exploratory runs declare outputs routinely.
- **D5. HEAD itself must be pushed.** Identical file content on an older pushed commit is not accepted by the check; attestation matching is by content.
- **D6. One override flag.** There is no `--bth-pushed-policy`; a one-off exemption must carry a reason.

### Owner decisions (2026-12-21 and 2026-12-22)

- **D7. Owner decision 1, advisory runs.** `[benchmark]` and `[validation]` sidecars, and experiment sidecars with `[outcomes]` but no `stage_name`, warn and are recorded when unpushed, and still run, also under `policy = "refuse"`. A finding trigger still makes the run a full finding. `[debug]` is unchanged.
- **D8. Owner decision 2, scripts outside git.** A finding run whose entry script is outside any git repository is refused (`outside_repo`), overridable with a reason. A repository with no remote or an unborn `HEAD` follows `no_remote`. On a compute or remote host, a finding run with no matching attestation is refused when git there cannot confirm the push; this covers a repository with no commit or no remote-tracking ref, and a run with no entry file outside git. The owner confirmed this host rule on 2026-12-22.
- **D9. Owner answer, one stderr line.** `bth run` prints one line to stderr when a finding or advisory run proceeds under `no_remote = "warn"` (2026-12-22).
- **D10. Owner answer, one extra review pass.** One more review pass of this spec is allowed, limited to the r3 changes (2026-12-22).

### Open questions

| ID | Question | Recommended default (used above) |
|---|---|---|
| Q4 | Should `finding_dirs` default to `["scripts/analysis"]`? | No; the incident is already caught by its stage |

## Deferred (with triggers)

| Deferred item | Reopen when |
|---|---|
| Stranded-snapshot sweep and rescue (`bth stranded`, review BLOCKER 1) | Phase 1 is merged |
| Lifecycle hooks (`[run.hooks]`, review BLOCKER 4) | Phase 2 is merged or a project needs a custom hook |
| Composable managed git hooks (review BLOCKER 5) | a second bathos feature needs a git hook |
| `pyproject.toml` and `~/.bth/config.toml` config layers, per-stage overrides | a project needs a default across repositories |
| Ignore list for generated modules in `[run.pushed]` | a project hits one |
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

### Task 2: config, entry files, classifier, errors, test fixtures (FR-1, FR-6, FR-9)

**Files**: `src/bathos/pushed_gate.py`, `src/bathos/errors.py`, `tests/conftest.py`, `tests/test_pushed_gate.py`
**Gate**: `uv run pytest tests/test_pushed_gate.py tests/test_errors.py`
**Scope estimate**: ~370 LOC

1. Implement `load_config`, `entry_files`, `parse_submit_command` (with `test_submit_every_bth_run_is_a_segment`), `classify` and the two exceptions, with their codes.
2. In `tests/conftest.py`, add an autouse `delenv` of `SLURM_JOB_ID`, `BTH_REMOTE_LAUNCH`, `BTH_PUSHED_ATTESTATION` and `BTH_PUSHED_POLICY` (tests that set them still win).
3. Add the opt-in fixture `no_remote_repo`: `git init -q tmp_path` (no remote, no commit), `monkeypatch.chdir(tmp_path)`, return `tmp_path`.

### Task 3: check, submodules, remediation, digest, attestation (FR-2, FR-4, FR-10, FR-12, FR-13)

**Files**: `src/bathos/pushed_gate.py`, `tests/test_pushed_gate.py`
**Gate**: `uv run pytest tests/test_pushed_gate.py`
**Scope estimate**: ~400 LOC

1. After Tasks 1 and 2, implement `check`, `entry_digest`, attestation encode, decode and match, `gate_record` and `refusal_payload`.

### Task 4: move existing tests onto the fixture (FR-4, FR-10, FR-13)

**Files**: `tests/runlog/test_breakdown_fix_run_campaign.py`, `tests/stepback/test_lifecycle_seams.py`, `tests/test_breakdown_gate.py`, `tests/test_breakdown_sidecar.py`, `tests/test_bth_submit.py`, `tests/test_campaigns.py`, `tests/test_catalog_sync_review_fixes.py`, `tests/test_closing.py`, `tests/test_cluster.py`, `tests/test_cool_campaigns.py`, `tests/test_exit_shim.py`, `tests/test_explore_s4.py`, `tests/test_outputs_remote_binding.py`, `tests/test_parity_6928_capability_skew.py`, `tests/test_parity_audit_supersession_4106.py`, `tests/test_probe_ingest_wp28.py`, `tests/test_runner.py`, `tests/test_s206_audit_store_integrity.py`, `tests/test_sidecar_runner_hardening.py`, `tests/test_validity_gates.py`
**Gate**: `uv run pytest` on the listed files, on a remote host, passes before Task 5 starts
**Scope estimate**: ~80 LOC

Do this after Task 2. The fixture changes no behaviour until the gate is wired. Apply `no_remote_repo` per affected test, not module-wide, and never set `policy = "off"` in `conftest.py`. Fix by kind:

| Kind | Where | Fix |
|---|---|---|
| Finding script in a directory outside git | `test_breakdown_fix_run_campaign`, `test_breakdown_gate`, `test_bth_submit` (validation prerequisite found, submit provenance), `test_cluster` (sha256 pins), `test_campaigns` (union gate), `test_exit_shim` (parity, non-Python), `test_explore_s4`, `test_parity_6928` (single-string wrap, checks 1 and 2), `test_parity_audit_supersession_4106` (store mismatch), `test_probe_ingest_wp28`, `test_runner` (parity regime), `test_s206` (4122), `test_sidecar_runner_hardening` (STAT-005), `test_validity_gates` | use the fixture; a script under another root needs `git init` there |
| Campaign run of `python -c` with no `cwd`, judged against the suite's checkout | `test_runner` campaign tests, `test_lifecycle_seams`, `test_cool_campaigns`, `test_catalog_sync_review_fixes` | use the fixture, which changes into `tmp_path` |
| Exact `warnings` or no-`WARNING` assertions on a legacy-outcome run | `test_breakdown_sidecar` | use the fixture; filter out `pushed_gate_no_remote` |
| Campaign dry run in a project outside git | `test_closing` | `git init -q` in `proj_dir` right after `_init_project_env`, in `test_manifest_campaign_inherited_by_groups_and_dry_run` only |
| `bth run` JSON parsed from stdout plus stderr on a run the gate warns about | `test_outputs_remote_binding` | `json.loads(cli_ok.stdout)` |

Fix any remaining failure of these kinds the same way.

### Task 5: local run, records, MCP and CLI (FR-5, FR-7, FR-10, FR-11, FR-13)

**Files**: `src/bathos/runner.py`, `src/bathos/mcp.py`, `tests/test_pushed_gate_wiring.py`
**Gate**: `uv run pytest tests/test_pushed_gate_wiring.py tests/test_mcp_wire_completeness.py tests/test_cli_flag_contracts.py`
**Scope estimate**: ~350 LOC

1. Wire the check and the attestation consumer at the FR-5 point, with the two stderr lines.
2. Write the metadata at both sites and add the parameters and refusal code.

### Task 6: submit, remote launch and docs (FR-6, FR-7, FR-8)

**Files**: `src/bathos/cli_cyclopts.py`, `src/bathos/cluster.py`, `src/bathos/remote_run.py`, `src/bathos/runner.py`, `src/bathos/mcp.py`, `agent_assets/skills/using-bathos/SKILL.md`, `src/bathos/agent_plugin.json`, `plugin/`, `.claude-plugin/marketplace.json`, `CHANGELOG.md`, `tests/test_pushed_gate_wiring.py`
**Gate**: `uv run pytest tests/test_pushed_gate_wiring.py tests/test_cluster.py tests/test_remote_run.py tests/test_agent_plugin.py`
**Scope estimate**: ~350 LOC

1. Add the submit gate on `parse_submit_command`, `--bth-attest`, the command prefix and the launch gate with its stderr line, forward the two flags, and catch both exceptions in `run_script`.
2. Update the skill and changelog, then regenerate the plugin bundle (`uv run cisternal assets snapshot --out src/bathos/agent_plugin.json`, `uv run bth plugin repo-bundle`) and commit the output.

All tasks land in one pull request. After Task 6, run the full suite on a remote host, inside and outside a SLURM job, not locally.

## Diagram

```mermaid
flowchart TD
  A[Run or submit request] --> B{Finding or advisory? FR-1}
  B -- neither --> C[Run unchanged]
  B -- yes --> D{Matching attestation on this host? FR-7}
  D -- yes --> E[Record carried status, FR-10]
  D -- no --> F[Find imported files, FR-3]
  F --> G{Files match a pushed HEAD? FR-2, FR-4, FR-12}
  G -- yes --> H[Record and run, or attest and send, FR-6, FR-8]
  G -- no, finding --> I[Refuse with git commands, FR-11]
  G -- no, advisory --> J[Warn, record and run, FR-13]
```

## Revision log

- r0: Initial draft (external), reviewed with verdict REVISE_BEFORE_IMPL.
- r1: Phase 1 only. Resolves review BLOCKERs 2 and 3, the Phase 1 MAJORs and the test risks; defers BLOCKERs 1, 4 and 5. Corrects three r0 claims: the incident sidecar has no `[outputs]` table; a refused run has no `Run.metadata`; namespace-package files already resolve by path, so no closure extension is needed for them. Status: pending review.
- r2: Applies round 1 review and the two owner decisions of 2026-12-21. C1 effective sidecar (BLOCKER 2). C2 digest-only matching, sha recorded (BLOCKER 2, D2). The defender's `.hash` is not applied: `GitState.sha` exists (cisternal `provenance/channels.py`) and `.hash` can be the non-sha strings `nogit` or `unknown`. C3 both flags forwarded (path table). C4 settled by owner decision 2 (FR-4, pushed check step 2). C5 per-group checks and gitlink walk (steps 3-6). C6 per-entry attestation (BLOCKER 2). C7 `entry_files`, `-m`, wrapper note (pushed check, BLOCKER 2). C8 adapters excluded (pushed check). C9 env cleanup (Task 2). C10 "Interfaces shared by the tasks". C12 ignored-file hint, Deferred row. C13 tasks split (2, 3). Owner decision 1: advisory class (FR-13, decision table, outcome table, attestation). Owner decision 2: `outside_repo` (FR-4, path table, Task 4). C11 (owner questions Q1, Q3) settled by the two owner decisions. Q1-Q3 removed. Status: pending review.
- r3: Applies round 2 review and the owner answers of 2026-12-22. C7 and C14 `-m` scan, invocation sidecar, submit segments (pushed check, BLOCKER 2, interfaces), with two additions to the proposed text: backslash continuations and redirection `&`. C15 no-entry segment (BLOCKER 2). C16 host `unverifiable` list and D8. C17 corrected test. C18 no override for `attestation_conflict` (BLOCKER 2, remediation). C19 `test_closing` (Task 4). C20 `gate_record` and `refusal_payload(record)` (interfaces, Task 3). Answer 1: D8. Answer 2: FR-10, "Test risk" section, D9, matrix, acceptance, Tasks 4 to 6; the launch now prints its own line, and `test_outputs_remote_binding` joins Task 4. Answer 3: D10. Status: pending review.
- r4: Final check, limited to r3 changes (owner decision D10): challenger verdict REVISE with 0 blocking objections; C7 and C14 to C20 resolved. Applies its replacement text for C21 (inner argv start), C22 (`python3.<n>` and package `-m`), C23 (note guard reset) and C24 (shell comments), and names the two tests it asked for. The challenger saw no need for another pass, so r4 itself was not re-reviewed. Under D10 no blocking problem remains, so implementation may start. Status: accepted for implementation.
- r5: Fix round on the core implementation (commit 01ef5e44), from the NEEDS_WORK review dsp_3144742749796e03 (critical C1-C10, warnings W1-W9, suggestions S1-S5). Changes: `no_remote` is decided from any remote's ref, and `config.remote` narrows only step 5 (C1); `bth run` options are read from anywhere before `--`, and the inner argv drops them, checked against the real cyclopts app (C2, C3); `-m` is found under cwd, cwd/src and discovered roots, in every option spelling (C4); a `-m` package's `__init__.py` files join the check and the digest (C5); git runs with replace refs, grafts and ceiling variables disabled, under `LC_ALL=C`, and an ancestor `.git` with a git error is never `outside` (C6, C7, S4); relative imports resolve from the link and its target (C8); `import_module` with a literal package (C9); a name the OS refuses is not a file, and a parser nest error is a parse error (C10, W7); `finding_dirs` normalised, `.` is every script (W1); `entry_files` returns `Entry` objects (W2); a spike exempts only when no sidecar declares a finding stage (W3); redirections, parentheses and `$'...'` are split correctly (W4); a `no_remote` refusal carries a `no_remote` problem (W5); remediation is one `git -C` publish per repository, quoted and runnable from any directory (W6); attestation decoding is size-capped (S5); the check takes the effective sidecar explicitly (W8); the attested skip keeps its exempt reason (S1); docstrings state the level-none and verified rules (S2); redundant helpers removed and a parity test pins `_scan_script` to `runner._find_script_path` (S3). Named reason: review dsp_3144742749796e03. Recheck round (report dsp_3144742749796e03.3, the final fix round on the same worktree at 78ce7777): the submit splitter keeps substitutions, nested `bth run`s, redirections, parentheses and `$'...'` (finding 1); the closure of a `-m` run is seeded with its package inits in `check` and `entry_digest` (2); `-m` search roots and every match (3, 8); one publish sequence per repository (4); outside-repo no-entry runs refuse under `no_remote = "refuse"` (5); package inits walked by dotted depth (6); option names accept `_` (7); symlinked imports scanned from each directory (9); this spec restored and aligned (10); negations and `--empty-*` dropped (11); `classify` accepts `Entry` (12); dead helpers removed and `_remote_refs` takes no remote (13). `Segment.unresolved` and the `_split_raw` helpers are the only new names. Status: pending re-review; not marked reviewed.
- r6: Task 5 (local run wiring) review conditions. Interfaces now list `Entry.package_depth` and `Segment.unresolved`; the Entry line says to attach a sidecar with `dataclasses.replace`. The "checked files" sentence is repaired. Condition B, as revised by r7: a local `bth run` at level `none` prints nothing for a missing entry file (its arguments are already resolved). A `finding` or `advisory` run with no entry file prints one `note: pushed-gate:` stderr line (text in `runner.py`, `_PUSHED_NO_ENTRY_NOTICE`); it is suppressed when a warned or no_remote line already printed, so a run prints at most one gate line. The text is an implementation choice; the spec gives none. Submit keeps the notice at every level (r7). A `--sidecar` that is not a file already exits 1 before the gate ("sidecar not found"), so the notice cannot fire for it. Status: implementation of Task 5 only.
- r7: Task 6 (submit, remote launch, docs). Condition B is narrowed (see r6). Submit prints a `note: pushed-gate:` line for every `bth run` segment that has no entry file, an unreadable script (`unresolved`), or a sidecar that is not a file, even at level `none`; such a segment gets no attestation. `submit_gate` and `decide_invocation` in `pushed_gate.py` hold the decisions; `cli_cyclopts.submit` prints them. `launch_remote_run` runs the local check once per launch, before the stub and any SSH call, forwards the attestation and both override flags, and returns `advisories`. Status: implementation of Task 6; the test matrix rows for submit, node and launch are in `tests/test_pushed_gate_wiring.py`.
- r8: Review fix round on PR 283 (review dsp_2624358756621932, NEEDS_WORK). C1: `bth submit` passes the raw command to `submit_gate`, so a single-string command is split into segments (a token list with `&&` was one segment). C2: a non-`bth run` segment classifies every entry from `entry_files`, every existing script token and `-m` modules, each with its own adjacent sidecar (BLOCKER 2). W1: the submit-level `--sidecar` is classified even when the inner run says `--no-sidecar`. W3: digests are taken before `check()`; an unreadable entry attests nothing and prints one line. W4: an unparseable adjacent sidecar gives the gate's `sidecar_invalid` refusal, not a traceback. Review item 6: digests before the check. Test names: each feature test name the spec cited that had no function in `tests/` is replaced by the real test that covers the same behaviour; names marked as dropped have no test and are not built. Two CI tests (`test_bth_submit_single_string_parity_wraps_probe`, `test_runner_records_anti_dilution_and_linter_advises_on_composite_sidecar`) gained the `no_remote_repo` fixture: their finding scripts sat outside a repository. Status: pending re-review.
- r9: Smoke-test round on PR 283 (dsp_4a57bd2980686d17, NEEDS_WORK; test file `tests/test_pushed_gate_smoke_round.py`). Refusal output: one stderr summary line, the fix commands once, one compact JSON object on stdout (CLI only; MCP gets the `allow_unpushed_reason` wording from `refusal_payload(surface="mcp")`); the stored record keeps every problem. One publish block per repository. Push hint: `bth-run-<sha>` when the branch cannot fast-forward (never forced), upstream remote else `origin`, no `fetch`; commit hint names its files. Advisory and warned lines are one line each. `check_imports = false` in an uncommitted `.bth.toml` is named on one line; the record carries `check_imports` and `imports_checked`. Override and `policy = off` print one not-checked line; `bth show` repeats it from the stored record (no format change). Shell job: one "not inspected" line naming `--bth-attest`; no-script commands print nothing. Git timeout hint says retry. Config typo names file and line. `bth campaign add` warns on a run whose code was not pushed and does not refuse. Left as is, documented in SKILL: stray same-name module, stage relabel exemption, stale tracking refs. Open: `remote_run` and the submit gate do not yet pass `surface="mcp"`. Status: pending re-review.
- r10: Second review round on PR 283 (review dsp_7c1e4914c077134e, FIX FIRST; tests in `tests/test_pushed_gate_cli.py`, most through the real `bth` program). B1 one short object on stdout and the right flag per caller. B2 `status --porcelain -z --no-renames`; the commit lists every changed path. B3 the fetch line after a push. B4 `pushed_gate` is kept by the log-mode fold, and `campaign add` looks the run up as `bth show` does and returns `warnings`. B5 the discriminability test creates a repository. W1-W2 remote choice. W3 git error text shown; a missing git is not a timeout. W4 config errors name the file and line or the variable, on every surface. W5 one hint for all ignored files. W6 `bth show` names warned, no_remote and unchecked imports; an ignored `.bth.toml` counts as uncommitted; `imports_checked` is true for attested runs. W7 `bth run`, submit and launch share one line builder. W8 `.bash`, `.slurm` and shell-run scripts get the not-inspected note, also next to a `bth run`, unless `--bth-attest` is given. W9 the record carries `host_attestation` (`absent`, `mismatch` or `no_entry`) and the refusal says it cannot verify, without telling a submitted job to submit again. The MCP closing dry-run collects a refusal instead of printing it into the protocol stream. Submit prints hint lines bare so they can be pasted. W10 `campaign add` warns for any level whose status is not `passed`. W11 comments are on their own lines. No status, level or refusal rule changed. The cluster test is `scripts/validation/pushed_gate_cluster.py` (not run). Status: pending re-review.
- r11: Third review round on PR 283 (dsp_7c73855082a38444, FIX FIRST; dsp_806481ab21d6d032; tests in `tests/test_pushed_gate_review2.py`). This replaces the earlier remediation text where they differ. A hint commits only named files, joins its commands with `&&`, never pushes a default branch, counts earlier commits, warns about secrets, adds a tracking fetch in single-branch clones and prints only "finish or abort" during a merge, rebase or cherry-pick. A hint names every new file and treats an existing remote branch as a default branch when `<remote>/HEAD` is unrecorded. `PYTHONPATH` set is a limit. A sidecar beside the script that does not parse is reported. `--bth-on-remote` sends per-file hashes too. A submit override is honoured on the node without comparing bytes. The attestation carries per-file hashes (dropped past 60,000 characters) so a mismatch names files. The record gains `limits` (sys.path edits, dynamic sites, non-Python entry, outside git, outside the project, local-path remote) and `imports_checked` is false for import limits. A sidecar next to the script binds the gate under an unknown launcher. Submit follows a literal `cd` and `-c` strings. The cluster test has four jobs and an `inconclusive` outcome. The default (`refuse`) is unchanged pending that test. Status: pending re-review.
- r12: Re-review dsp_0d3c884cb2b966f2. A push names both sides in full. With `<remote>/HEAD` unrecorded every branch counts as the default one (this replaces r11 on that point). A node run under a submit override records when its bytes differ from the submitted ones. The cluster test records job ids, hosts and the node's bathos commit, keeps node bth calls out of the real `~/.bth`, requires the ignored module to be absent, and cannot reach `pass` in a local rehearsal. A lost attestation is `fail`.
