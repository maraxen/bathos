---
name: using-bathos
description: Experiment tracking with bathos — run tracking, sidecar pre-registration, controls discipline, catalog queries. Use when writing or editing a .bth.toml sidecar or its [outcomes], running `bth run` or `bth submit`, citing or verifying a run (outcome, catalog, `bth sql`, `bth find`, `bth compact`), or deciding whether a metric can be trusted (synthetic positive/negative controls).
when_to_use: "Triggers: bth run, sidecar, .bth.toml, [outcomes], pre-registration, bth compact, bth find, catalog, controls, stage_name, bth init, bth check, bathos, bth, experiment, run, outcomes, compact, init, lint."
---
# using-bathos

bathos (`bth`) is a standalone experiment tracking CLI for researchers running 10+ projects across local and SLURM cluster environments. It tracks script runs, pre-registers hypotheses via sidecars, syncs results to/from clusters, and provides rich query and reporting interfaces.

This skill covers the daily-driver workflow: installation, run tracking, sidecar pre-registration, controls discipline, and catalog queries. For cluster submission and sync, campaigns and claim-tier rigor, literature-parity validation, or MCP tool integration, see the sibling skills listed under **Related** below.

## Core Concepts

**Run** — A single script execution tracked in the catalog. Fields: `id`, `project_slug`, `command`, `argv`, `git_hash`, `git_branch`, `timestamp`, `duration_s`, `exit_code`, `status`, `output_paths`, `tags`, `outcome`, `sidecar_sha256`, `campaign_id`, `slurm_job_id`, `slurm_array_task_id`, postmortem metadata. Dirty runs (with uncommitted changes) get a real snapshot commit via a throwaway index rather than a hash of a possibly-nonexistent tree; remote/cluster dirty runs bundle provenance home via `outputs/provenance/`.

**Sidecar** — A `.bth.toml` file alongside a script that pre-registers hypothesis, expected outcome conditions (DuckDB SQL), and result schema. Enforced by default at `bth run` time (use `--no-sidecar` to bypass, logs `BYPASSED`).

**Outcome** — Evaluated at run-end by matching result JSON against DuckDB SQL conditions in the sidecar. Values: `pass`, `marginal`, `fail`, `error`, plus any custom label you declare. One outcome must be marked `is_residual = true`. A non-zero exit code does **not** automatically force `outcome='error'`: if the script still emitted a result payload containing every declared `[result_schema]` field, that payload is evaluated as usual and the honest pre-registered label (e.g. `fail`) is recorded — a script that signals its own fail/marginal branch by exiting non-zero after writing results is not the same thing as an infrastructure crash. The one exception is a payload that evaluates to `pass`: that is **never** recorded as `pass` despite a non-zero exit — it is recorded as `error` with a reason noting both facts, since a crashed process is never a pass regardless of what its payload claims. A non-zero exit with no result, a partial result, or no sidecar at all keeps the plain `error` / `exit_code=N` behavior. **Freshness (debt #1977 CRITICAL):** on the non-zero-exit path only, a result payload from a fallback source (the `<script_stem>.bth-results.json` file adjacent to the script, or a single registered `--out` JSON) is trusted only if its mtime is at or after the moment this run's subprocess was spawned — neither fallback file is removed before a run, so either can otherwise be a stale leftover from an earlier invocation adopted by a crash that wrote nothing new. The primary `$BTH_RESULTS_PATH` channel is always fresh (its path is unique per run id) and is never subject to this check; the zero-exit path is also unaffected and still trusts all three sources regardless of age. **Unknown-on-crash (debt #1977 HIGH):** if a fresh, complete payload evaluates to `unknown` (no `[outcomes]` condition matched) after a non-zero exit, it is recorded as `outcome='error'` with reason `exit_code=N; no outcome condition matched`, not `outcome='unknown'` with an empty reason. Any other honest non-pass label recorded on a non-zero exit always carries `outcome_error_reason = "exit_code=N"`, so the crash fact stays queryable.

**Campaign** — A named group of related runs. Accessible via `bth campaign` subcommands; queries via `campaign_id` field. See **bathos-campaigns** for campaign, claim-tier, postmortem, and lineage workflows.

**Catalog** — Tiered Parquet + DuckDB store at `~/.bth/catalog/` (or `.bth.toml` `[project].catalog_dir`). Cool tier (per-run fragments) → compacted to warm tier (DuckDB database) → optionally archived to cold tier (partitioned Parquet).

**@bth.experiment** — An alternative Python-embedding entry point to provenance capture. Decorate a function with `@bth.experiment` (`bathos.decorators`) to get the same provenance capture as `bth run`, without a CLI invocation. Silently no-ops with a warning if `BTH_PROJECT_SLUG` is unset.

## Discipline: pre-register, run as `bth`, verify by the record

*(Moved here from the global `~/.claude/CLAUDE.md` bullet "STAGE EVERY EXPERIMENT WITH BATHOS" on 2026-10-16, at the user's direction; the global file keeps only a three-line core: pre-register before the run, use `bth` never `uv run bth`, verify by the run record never by exit code. The text below keeps the global bullet's wording, failure modes, measurements and dates. Merged with `~/.claude/rules/BATHOS.md`.)*

### The sidecar is a PRE-registration, not a receipt

Any run that will produce a finding (a number, a breakdown, a statistic, a pass/fail, anything that could end up in a doc, a deck, a ledger claim or a decision) gets a tracked script plus a `.bth.toml` sidecar **written and committed before the run**, stating the hypothesis and the `[outcomes]` pass/fail criteria. Then `bth run` (local) or `bth submit` (cluster).

Writing the sidecar after seeing the numbers is the failure this rule exists to stop: outcome criteria chosen post-hoc always pass. If an exploratory run has already happened, say so explicitly and re-run under a sidecar before citing a single number from it.

Promote findings to a ledger **claim** (`bth claim`) rather than citing a dated doc; dated docs are an append-only log and go stale (see **bathos-campaigns**).

### Verify the measurement pipeline on synthetic ground truth first — positive AND negative control

When introducing or first using a metric/eval function, run a sanity-check on synthetic ground truth before trusting it for any research conclusion. A positive control that can only pass is not a check. Pair it with a **negative** control that must fail, or the instrument is untested.

- Measured 2026-09-25: a six-site ligation fidelity model scored a lone junction at 1.000 — trivially, by construction — and only a deliberately cross-reactive pair at 0.728 proved it fires at all.
- Example: if a function claims `small T → sharp softmax`, test it — feed one-hot logits, call with `temperature=0.01`, and assert `max(output) > 0.9`. If the assertion fails, the temperature convention is inverted. These checks take 30 seconds. **They would have caught the SP-0.6 `update_seq` temperature-inversion bug** — `softmax(logits * 0.01)` silently uniformized posteriors instead of sharpening them, costing 2+ hours across four runs before it was traced.
- **Heuristic:** if you have falsified 3+ research hypotheses in a row and each falsification yields numerically suspicious results (everything uniform, metrics agree by coincidence), stop and verify the measurement pipeline against synthetic invariants. The probability that "every hypothesis was wrong" drops sharply with each falsification — the measurement is probably broken.
- For the post-Union-Gate version (instrument-sensitivity positive controls, synthetic-recovery gates) see **bathos-rigor-gates**.

### Run it as `bth`, NOT `uv run bth`

The project-pinned bathos (0.4.1) **silently skips sidecar enforcement** under `uv run bth` — it exits 0 and tracks nothing, which is indistinguishable from a clean tracked run.

### Pick the invocation that gets the PROJECT venv

`bth run --script-path foo.py` (as of the 2026-09 builds) prepends bathos's OWN interpreter (its isolated uv-tool Python), so any script importing project-local packages dies with ModuleNotFoundError. Use the wrapped form instead:

```bash
bth run --project-slug <slug> -- uv run --no-sync python3 scripts/foo.py --args
```

`--no-sync` because bare `uv run` silently re-syncs and reverts hand-installed wheels.

**Current-code check, 2026-10-16 (read from the source, not from a memory note).** Two older claims are superseded, one in each direction:

1. *The wrapped form does bind the script and its adjacent sidecar.* `_find_script_path` (`src/bathos/runner.py:122`) walks `uv run --no-sync python3 scripts/foo.py` and returns `scripts/foo.py`: `run`/`python`/`python3` are passthrough tokens (`runner.py:189`), and a valueless flag such as `--no-sync` advances by exactly one token (`runner.py:197-202`, from commit a5ea72a4, 2026-09-25; test `tests/test_runner.py:1862`). The result feeds `resolve_sidecar` / `parse_sidecar` (`runner.py:847-850`). Behind an `env`/`timeout`/`nice`/`taskset` prefix the script is also found (`runner.py:130-132`, commit 4d7f7823, 2026-10-14, debt #2725); if no script can be bound but a sidecar-governed `.py` is named in argv, `bth run` now prints a stderr `WARNING ... SKIPPED` (`runner.py:816-830`, via `_unbound_enforced_scripts`, `runner.py:211`). A praxia measurement of 260926 recorded the wrapped form attaching no sidecar (`script_path` was `"uv"`, `outcome=unknown`) while `--script-path` evaluated the pre-registered outcome. That is **not reproducible against current source**; the likeliest explanation is an install that predated a5ea72a4, but the installed build was not recorded, so it is unproven. Keep the posture it taught: after any wrapped run, confirm the record's `outcome` is not `unknown` before citing it.
2. *`--script-path` no longer always uses bathos's own interpreter.* `_bare_script_argv` (`src/bathos/mcp.py:1788`, commit 58813250, 2026-10-14, debt #2236) runs a bare `.py` as `uv run --no-sync python <script>` when the working directory has a `.venv` and `uv` is on PATH (`mcp.py:1801`); only otherwise does it fall back to bathos's interpreter, and it then says so on stderr (`mcp.py:1810`). A `pyproject.toml` without a `.venv` does not count. So the ModuleNotFoundError above applies to builds before 2026-10-14, or to a cwd with no `.venv`.

### Entrypoint must be a `.py` file path — never `x.py::fn` (`#3333`)

`runner.py` (`_find_script_path`) only binds a sidecar when it finds an existing file token ending in `.py` (`candidate.exists() and candidate.suffix == ".py"`), and `run_tool` only invokes `_bare_script_argv` when `script_path.endswith(".py")`. Passing an entrypoint spec like `modal run scripts/train.py::main` or `x.py::fn` fails both checks: the token's suffix is `.py::main` and the literal path does not exist on disk, so **no sidecar attaches (`sidecar_mode=""`, `outcome="unknown"`)** — or execution fails with `FileNotFoundError`.

```bash
# ✓ Correct — pass the .py file path and dispatch via script flags/subcommands
bth run --project-slug <slug> -- uv run --no-sync python3 scripts/train.py --fn main

# ✗ Wrong — x.py::fn is not a .py file path; sidecar lookup silently misses
bth run --project-slug <slug> -- modal run scripts/train.py::main
```

### Verify a run by its RECORD, never by exit code or console text

Resolve the returned id and check its `outcome` actually evaluated:

```bash
bth sql "SELECT id, status, outcome, exit_code, command FROM runs_current WHERE id LIKE '<prefix>%'"
```

Spot-check that its claimed paths resolve. A script emitting confident, schema-valid, entirely fabricated output exits 0.

- **In log mode a finished run is visible at once; only a legacy catalog needs `bth compact`.** A catalog is in log mode once `~/.bth/catalog/cutover.json` exists (the real catalog since 2026-10-16). There, `bth run` appends its events to the project log and, as its last step, folds them into the derived index `index.db` (skipped on SLURM or with `BTH_NO_INGEST=1`). `sql`/`show`/`find`/`ls` read that index, so no compact is needed. Measured 2026-10-16 (B4, run `27fffb85-ba69-4b21-8208-b51e50b446f9`, pass): 20 of 20 just-finished runs visible to all six readers, p95 CLI read 0.96 s, run-end ingest median 1.8 s. If a run still looks missing in log mode, `bth compact` runs the same ingest on demand and reports `ingest_ran`/`quarantined`; it never creates `bathos.db`, and `--force-rebuild` is refused. **Never delete `index.db` directly** to trigger a rebuild: doing so drops cross-project, `imported`, and `import-staging` segments if any project roots are out of current discovery scope. Use `bth compact --rebuild-index` instead, which verifies run/event/project counts against the existing `index.db` before swapping (override only intentionally with `--allow-data-loss`). Other catalogs (a remote or an old install without `cutover.json`) are still tiered: `bth run` writes the cool tier, the warm `bathos.db` only updates on `bth compact`, and a run finished seconds ago is invisible until then.
  - Measured 2026-09-25 (legacy catalog): a run was unretrievable by `bth show` for minutes, then appeared on its own; a later one stayed invisible past 20 s and `bth compact` made it visible. **Nothing was ever lost.** Do not file a data-loss bug off a probe taken right after a write.
- **`bth find` takes FILTERS, not a search term** (`--project`, `--since`, `--status`, `--tags`, `--output-file`). `bth find <script-name>` matches nothing and returns `{"runs": [], "count": 0}` — that is malformed usage, not a missing run. Likewise `bth ls` is not newest-first unless you pass `--since`.

### Record which build of a dependency ran: `track_packages` (0.13.0a7, debt #2946)

`git_hash`, `script_sha256` and `dependency_lock_sha256` describe the project. They cannot say which aminx commit executed: the lockfile hash only says "something drifted", and `importlib.metadata.version()` reports the installed distribution even when a vendored or source copy on `sys.path` shadows it. Opt in per project or per sidecar:

```toml
# .bth.toml (or a sidecar)          # or pyproject.toml
[provenance]                         # [tool.bathos]
track_packages = ["aminx"]           # track_packages = ["aminx", "scikit-learn:sklearn"]
```

Lists from all three places are combined. A malformed value refuses the run. Each run then records a `dependency_provenance` JSON column with flat keys per package: `<pkg>_version`, `<pkg>_wheel_sha256` plus `<pkg>_wheel_sha256_source` (`direct_url`, `wheel_file` (the local wheel, checked against the installed RECORD), or `uv.lock`), `<pkg>_source_commit` (PEP 610 `vcs_info`, an editable checkout's `HEAD` with `-dirty` if modified, or a `+g<sha>` version label), `<pkg>_module_path`, `<pkg>_module_in_dist`, and `probe_python` / `probe_status`. `<pkg>` is the name lowercased with `-`/`.` as `_`. A value that cannot be established is the literal `"unknown"`, never guessed. The probe runs the script's own interpreter (rebuilt from argv: `python ...`, `uv run ... python ...`, a python shebang, behind `env`/`timeout`) and resolves modules with `find_spec`, so it imports nothing.

```bash
bth sql "SELECT id, json_extract_string(dependency_provenance, '\$.aminx_source_commit'),
         json_extract_string(dependency_provenance, '\$.aminx_module_in_dist') FROM runs_current"
```

`<pkg>_module_in_dist = false` (also printed as a stderr warning) means the recorded version describes code that did not execute. Do not cite that run's dependency identity. A plain wheel install has no source commit (`unknown`) unless the wheel carries one. Keep a pin record (e.g. tev_design's `AMINX_PIN.md`) for that half.

### `bth --version` cannot tell you whether an install is current

It prints pyproject's `version` field, which is not bumped between releases — 0.13.0a4 reports identically at the tag and 9 commits past it, on every machine. bathos **is on PyPI** (0.13.0a1–a5 as of 2026-10-01), but dev installs come from a local dir or a git rev, where the same version string covers many commits. To know what an install actually has, grep the installed code. Same trap as aminx `__version__`.

The wrapped-command fix is the guard `script_path.endswith(".py")` in `mcp.py` (`src/bathos/mcp.py:1887`). Locate the installed `mcp.py` through the tool venv's own import system, not by guessing a `site-packages` path:

```bash
F=$("$(uv tool dir)/bathos/bin/python" -I -c 'import importlib.util as u; print(u.find_spec("bathos.mcp").origin)')
grep -nF 'endswith(".py")' "$F"      # a hit = the guard is installed
```

Verified 2026-10-16 on a machine where `bth` is an editable install of `~/projects/bathos` (`$F` resolves to `~/projects/bathos/src/bathos/mcp.py`, hit at line 1887). The older form, `grep -q 'endswith(".py")' $(ls -d ~/.local/share/uv/tools/bathos/lib/python*/site-packages/bathos)/mcp.py`, works only for a PyPI or wheel install: for an editable install `site-packages/bathos/` holds only `agent_assets/` and there is no `mcp.py` there to grep. Note that this guard is the 2026-09 `.py` check; the later `_bare_script_argv` behaviour above (commit 58813250) is a separate, newer marker (`grep -nF '_bare_script_argv' "$F"`).

### Inline Python is for inspection, not findings

Ephemeral inline `uv run python3 <<PY` is for inspection that produces **no finding** only — `ls`/`wc`/schema peeks. Anything that yields a number someone might cite is a tracked script plus sidecar. The full boundary is in `~/.claude/rules/ephemeral_scripts.md`.

## Installation

```bash
uv tool install bathos
bth --version
```

`bth --version` does not prove the install is current — see "`bth --version` cannot tell you whether an install is current" above.

## Project Initialization

```bash
bth init --slug myproject --slurm-partition mit_normal
```

Creates `.bth.toml` and initializes catalog. Defines project slug (required for all other commands), cluster remote, and SLURM defaults.

## Run Tracking

### Basic Tracking

```bash
bth run -- uv run --no-sync python scripts/experiments/train_model.py --epochs 10 --out outputs/result.json
```

(Run it as `bth`, never `uv run bth`, and prefer `uv run --no-sync`: see **Discipline** above.) Runs script, captures git state, and records run in catalog with auto-generated UUID.

### With Metadata

```bash
bth run \
  --output-paths outputs/result.json \
  --tags experiment:baseline \
  --tags date:2026-06-01 \
  --campaign-id my-campaign-id \
  -- uv run python scripts/train.py
```

**Options:**
- `--output-paths PATH` — Register output file path (can repeat)
- `--tags TAG` — Add tag (can repeat)
- `--campaign-id ID` — Associate with campaign
- `--agent-mode collaborative|autonomous` — Mark collaborative (human-in-loop) or autonomous runs
- `--derived-from RUN_ID` — Link lineage to parent run
- `--no-sidecar` — Bypass sidecar enforcement (logs `BYPASSED`)
- `--allow-stale` — Run anyway despite the sidecar's `[status] stale = true` flag; without it, `bth run` refuses to execute a script marked stale
- `--component-id ID` / `--component-sidecar-sha256 SHA` — Bind this run to an xtrax composition-node/StageBundle slot (cross-tool bridge; niche)

Exit code is script's exit code.

## Output Path Convention

Output JSON files registered with `bth run --output-paths` must **never** be in ephemeral directories (`/tmp`, `/var/tmp`, or `$TMPDIR`). Bathos catalogs these paths as durable references; a temp-dir path will be lost on reboot or system cleanup, making the catalog entry unreproducible.

Non-JSON files (PNG, SVG, PDF figures) are equally valid `--output-paths` targets; bathos stores them in `output_paths` as opaque file references alongside result JSON. Repeat the flag for each path.

```bash
# ✓ Correct — persistent project-relative path
bth run --output-paths outputs/run_abc.json -- uv run python scripts/experiments/train.py

# ✗ Wrong — /tmp is ephemeral; catalog entry becomes invalid after reboot
bth run --output-paths /tmp/result.json -- uv run python scripts/experiments/train.py
```

Smoke-test validation runs (pre-flight checks before a real run) should be executed **directly**, not via `bth run`, so they are not tracked:

```bash
# ✓ Correct — smoke test run directly, not cataloged
uv run python scripts/experiments/train.py --smoke --out /tmp/test.json

# Then the real tracked run uses a persistent path
bth run --output-paths outputs/run_abc.json -- uv run python scripts/experiments/train.py
```

## Output Tiering: warm, cold and mirror copies of a run's files

*(bathos main after the 0.13.0a7 tag (config from PR #130, complete with #138, 2026-10-25); the a7 release has none of it. Spec `.praxia/docs/specs/261023_output-tiering.md`. First used on the denxity r6/r7 outputs, 2026-10-25,
run `84b7fae2`: 888 files, 4 runs, cold + mirror verified.)*

A run's files live in its worktree, and the run record holds their sha256. Output tiering gives those files verified
copies so the worktree can go: one zstd tar + manifest per run on a **cold** host, the same bytes on a **mirror**
host, and a **warm** restore into a fresh local directory. The run record stays the source of truth for the hashes;
every copy is checked against it.

**1. Get a reference set.** A copy covers only the files in the run's reference hashes.

- *New runs:* declare every file and directory the script writes in the sidecar. At run end bathos hashes everything
  under the roots, uncapped:
  ```toml
  [outputs]
  roots = ["outputs/validation/my_run.json", "outputs/validation/my_run_cells"]
  ```
  Declare resume and cell directories too. A `--resume-dir` outside every root is never hashed, and `bth lint` warns
  about it (`undeclared_resume_dir`, below). A run that declares `[outputs]` is closed to `adopt`; fix a mistake with a
  new run.
- *Runs that predate the standard:* adopt the files their record does not cite. Paths already recorded with the same
  bytes are skipped; different bytes refuse (`run_end_conflict`, re-run instead).
  ```bash
  bth outputs adopt <run> --root outputs/validation/r6_cells --reason "resume dir, not in output_paths" --dry-run
  bth outputs adopt <run> --root outputs/validation/r6_cells --reason "resume dir, not in output_paths"
  bth outputs adopt <run> --retract <eid> --reason "wrong root"     # withdraws an earlier adopt event
  ```
- `bth outputs hash <run>` re-hashes the live files against the reference set (`match` / `drift` / `missing`, per
  file). Read-only.

**2. Pick the hosts.** There are no default locations. The cold and mirror legs each resolve a myxcel profile name:
`--profile` / `--mirror` > `$BTH_COLD_PROFILE` / `$BTH_MIRROR_PROFILE` > `[tool.bathos.outputs] cold_profile` /
`mirror_profile` in the nearest `pyproject.toml` > `[outputs]` in `${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml`
> off (`no_cold_root`, naming every layer checked). `none` or empty at any layer turns the leg off. The profile's
`~/.config/myxcel/<name>.toml` must set `host` and an absolute `cold_root`. **A host without SLURM** (titanix) also
needs `cold_verify_ssh_max_bytes` set high, or every archive over 2 GiB comes back `unverifiable` forever.

**3. Write the copies.**
```bash
bth cold <run> --profile engaging --mirror titanix --dry-run   # file list, bytes, destinations; writes nothing, no ssh
bth cold <run> --profile engaging --mirror titanix
bth cold --all-uncopied --profile engaging --mirror titanix    # current project: completed runs with no verified copy
```
Each leg builds the archive, checks every member against the reference set, uploads to a per-attempt partial name,
commits without overwriting (`ln && rm`), and verifies. A final that already exists with different content is
`archive_conflict`, never an overwrite. A rerun after an interruption resumes: an existing, matching pair is reused.
`lock_held` after a crash: rerun with `--break-lock` (removes the lock only, never a partial or a final).
`--clean-partials` removes this run's leftover `*.partial-*` files and needs myxcel's `cold ls` / `rm-partial`
(myxcel #42); without them it refuses `myxcel_capability_gap` and the partials are named in the output instead.
`bth outputs where <run>` lists the recorded copies and the config layer that chose each one.

**4. Restore and re-verify.**
```bash
bth warm <run> --to ~/scratch/restore/r6        # <dir> must not exist; staged, hashed, then renamed into place
bth verify --tier outputs --run-id <run> --strict
```
`warm` fetches from the first `verified` copy, checks both sha256s before opening the tar, requires the member set to
equal the manifest, and hashes every file against the manifest and the reference set before publishing. `verify`
re-reads each cold/mirror copy and checks cold and mirror agree; `--tier all` does **not** include `outputs` (it
needs the network). Its CLI JSON nests the counts under `outputs_report` (`n_verified`, `n_failed`,
`n_unverifiable`, per-run `verdict`).

**The three states** (every copy, every check): `verified` — the bytes were re-read and matched; `failed` — read and
did not match; `unverifiable` — could not be read (host down, SLURM path on a host without SLURM). `unverifiable`
never turns into either of the others. `verify` exits 1 on any `failed`, and on `unverifiable` only with `--strict`.

**Supersede, the rollback.** bathos never deletes a copy and never deletes warm files. To replace a bad or
half-committed cold pair (`archive_conflict detail=half_committed`):
```bash
bth cold <run> --profile engaging --supersede --reason "half-committed after a crash"
```
It takes the remote lock, renames whichever final files exist to `run-<id>.superseded-<utc>.*` (still findable in
`bth outputs where`), records `output_copy.superseded`, and lets a fresh `bth cold` write the pair again.

**Branch on `error_code`, never on exit status.** Every refusal exits 1 with a JSON `error_code`: `no_reference_hashes`,
`outputs_drifted`, `no_cold_root`, `archive_conflict`, `myxcel_capability_gap`, `lock_held`, `warm_target_exists`,
`warm_mismatch`, `no_verified_copy`, `run_end_conflict`, `adopt_closed`, `root_outside_worktree`. Every command
takes a unique run-id prefix. A migration of real outputs belongs in a tracked script + sidecar like any other
finding (the r6/r7 one: denxity `scripts/validation/migrate_output_tiers_r6r7.py`, with a negative control and
pre/post hashes of the originals).

## Run Provenance Stays Out of the Working Tree

*(Spec `.praxia/docs/specs/261026_provenance-out-of-working-tree.md`, debt #3049. On this branch; not in the 0.13.0a7 release.)*

`bth run` used to leave a new untracked `<sidecar-stem>.<run_id>.bth.lock.toml` beside the sidecar on every run and
modify a tracked `.bth/refs/manifest.jsonl`; the next run's `git_dirty` then read true from bathos's own bookkeeping.

- **Where the lock goes.** `lock_location = "git"` (default): a commit under `refs/bathos/locks/<run_id>` in the
  sidecar's repo (not cwd's). `run.manifest_path` is a `git:<common-dir>#refs/bathos/locks/<run_id>:<relpath>` URI;
  read it with `bathos.lock_ref.read_lock_text(run.manifest_path, run.id, run.sidecar_path)`, never `open()`.
  `manifest_sha256` is unchanged. No repo, a sentinel git hash (`nogit`, `unknown`, empty), a sidecar outside the repo,
  or a failed ref write falls back to `<lock_dir>/<project_slug>/<run_id>.bth.lock.toml` (default `<catalog_dir>/locks`);
  `run.lock_written` records `ref_error`. `lock_location = "tree"` keeps the old in-tree file.
- **Settings** `lock_location`, `lock_dir`, `ignore_outputs` resolve: argument, `BTH_LOCK_LOCATION` / `BTH_LOCK_DIR` /
  `BTH_IGNORE_OUTPUTS`, `cwd/.bth.toml [provenance]`, `[tool.bathos.provenance]` in `pyproject.toml`,
  `~/.bth/config.toml [provenance]`, default. A malformed file or invalid value raises; `BTH_LOCK_DIR=none` disables the
  fallback directory. Cluster jobs read `.bth.toml`, since `_bth_env.sh` exports none of the env vars.
- **Ignores.** Each run adds only the missing lines of `/.bth/refs/manifest.jsonl`, `/.bth/refs/.manifest.lock`,
  `/.bth/log/` and `/outputs/provenance/` to `.git/info/exclude`, in the script's repo and in cwd's. Lock files are
  deliberately not ignored. `ignore_outputs = true` also ignores `/outputs/`; `bth init` puts `outputs/` in the
  `.gitignore` of new projects only.
- **`bth lock`** (dry-run unless `--apply`; MCP mirrors take a required `project_root` and a write token):
  `materialize --run-id X` writes the ref's lock byte-for-byte at its G19 path so it can be committed **(do this before
  committing evidence that praxia G19/G31 will check)**; `relocate` classifies in-tree locks (tracked: keep; untracked
  matching the catalog: safe to delete; never deletes) and gives each a ref; `untrack` stages `git rm --cached` of a
  tracked `manifest.jsonl` / `.manifest.lock` only and prints the G31 and merge caveats; `push` / `fetch` move
  `refs/bathos/locks/*` between clones. Errors: `lock_not_found`, `index_dirty`, `lock_ref_write_failed`.
- **Limits.** A tracked manifest still dirties every run until `untrack` plus a commit. Locks no longer travel with
  commits or `bth sync`/rsync by default (use `push`/`fetch`, or `materialize`). A record synced from another host is
  unverifiable until its repo has the ref (`verify_run_manifest_detail` reason `lock_unlocatable`).

## Sidecar Pre-Registration

Every script in `scripts/experiments/` and `scripts/benchmarks/` should have a sidecar `.bth.toml` declaring hypothesis and expected outcomes.

**Hard enforcement is path-gated, and fail-open for any directory not named.** `bth run` refuses to launch a script with a missing, invalid, hash-drifted or stale sidecar ONLY when the script is under a built-in enforced directory (`experiments`, `benchmarks`, `validation`). A script anywhere else (e.g. `scripts/method/`, `scripts/release/`) still gets its outcome evaluated when a sidecar binds, but a missing or drifted sidecar does NOT stop the run: it records `sidecar_mode=""` and exits 0. A project that keeps tracked experiment scripts elsewhere adds its directories in the project's `.bth.toml` (additive to the built-ins):

```toml
[enforcement]
dirs = ["scripts/method", "scripts/release"]
```

An entry without `/` is a directory NAME matched at any depth below the project root (`release` also gates `vendor/release/` and `data/release/`; prefer a prefix when that matters); an entry with `/` is a project-root-relative PREFIX (`scripts/method` does not match `scripts/methodology`). Matching is case-sensitive, like the built-ins. An invalid `[enforcement]` block (non-list `dirs`, empty/absolute/`..` entries, unknown keys, or TOML that does not parse but mentions `enforcement`) refuses the run with `invalid_param` instead of being ignored, so a typo cannot silently leave the gate off. A `.bth.toml` that does not parse and never mentions `enforcement` keeps bathos's long-standing tolerance: it is logged and no setting is applied. `--no-sidecar` remains the explicit, recorded bypass (`sidecar_mode='bypassed'`).

Limits worth knowing. (1) The project is the NEAREST `.bth.toml` above the script, as everywhere else in bathos: a nested `.bth.toml` without `[enforcement]` hides an outer one's dirs, and a worktree that has no `.bth.toml` of its own (untracked or ignored there) inherits its parent checkout's, whose project-root-relative prefixes will not match paths under the worktree directory. Track `.bth.toml` so every worktree has its own. (2) The built-in directories are checked first and never read the project config, so a broken config does not affect `scripts/experiments/` scripts but does affect a configured dir such as `scripts/method/`. (3) The runner refuses before writing any run record, exactly as it does for other gate failures.

### Experiment Sidecar Format

```toml
[experiment]
hypothesis = "NVT with dt=0.5fs maintains ±5K temperature stability over 50ps"

[outcomes.pass]
condition = "temp_std < 5"
is_residual = false

[outcomes.marginal]
condition = "temp_std >= 5 AND temp_std < 10"
is_residual = false

[outcomes.fail]
condition = "temp_std >= 10"
is_residual = true

[result_schema]
temp_mean = "float"
temp_std = "float"
n_steps = "int"

# Nested structs (#3327) are supported as [result_schema.<group>] sub-tables:
# [result_schema.metrics]
# loss = "float"         # reference in conditions as metrics.loss < 0.1
```

**Key Rules:**
- Outcome `condition` fields are DuckDB SQL fragments evaluated on result JSON
- Exactly one outcome must have `is_residual = true`
- `result_schema` declares all columns referenced by outcome conditions. Nested TOML sub-tables such as `[result_schema.metrics]` map to DuckDB `STRUCT(...)` columns and are referenced with dotted names (`metrics.loss < 0.1`). **Caveat:** on a non-zero-exit run, completeness checking (`_result_schema_complete`) counts only top-level scalar fields and skips nested sub-tables, so declare at least one top-level scalar field if you rely on non-zero-exit outcome evaluation.
- No Python-style chained comparisons: use `AND` instead of `0.4 <= x < 0.7`
- **Use `IS NULL` / `IS NOT NULL`, never `= null` / `!= null` / `<> null` (`#3327`):** in SQL, `col = NULL` and `col != NULL` always evaluate to `NULL` (never `TRUE`), so an outcome condition using `= null` silently fails to match; `bth validate-sidecar` explicitly rejects `= NULL` / `!= NULL` / `<> NULL` operators. In result JSON, `null` values for declared `[result_schema]` fields are also rejected by `--result` validation.

**How outcome evaluation actually finds your result JSON** — `bth run` reads it from, in order:
1. `$BTH_RESULTS_PATH` — an env var `bth run` sets for the subprocess. **This is the
   reliable mechanism; write your result dict here.**
2. `<script_stem>.bth-results.json` adjacent to the script (fallback).
3. A single registered `--output-paths` JSON path (fallback) — only used when *exactly one*
   `--output-paths` path ends in `.json`; with zero or multiple candidates this is skipped
   rather than guessing, and outcome stays `unknown`.

Writing only to `--output-paths` and never to `$BTH_RESULTS_PATH` is a common mistake that
silently leaves `outcome='unknown'` for every run, even when the run completes
successfully and the sidecar conditions would otherwise evaluate to `pass`. Prefer
writing to both:

```python
import json
import os

result = {"temp_mean": 300.5, "temp_std": 2.3, "n_steps": 1000}

with open(args.out, "w") as f:
    json.dump(result, f)

results_path = os.environ.get("BTH_RESULTS_PATH")
if results_path:
    with open(results_path, "w") as f:
        json.dump(result, f)
```

### Benchmark Sidecar Format

```toml
[benchmark]
baseline_ref = "run_abc123"
metric = "ns_per_day"
regression_threshold = 0.05
target = "> 50 ns/day on pi_so3"

[outcomes.pass]
condition = "ns_per_day >= 50"
decision = "accept benchmark"
reasoning = "meets the target"
is_residual = false

[outcomes.fail]
condition = "ns_per_day < 50"
decision = "investigate regression"
reasoning = "below the target"
is_residual = true

[result_schema]
ns_per_day = "float"
system = "str"
n_atoms = "int"
```

### Scaffold a Template

```bash
bth new-experiment my_experiment
bth new-experiment my_experiment --force  # overwrite existing files
```

Creates `scripts/experiments/my_experiment.py` and `scripts/experiments/my_experiment.bth.toml` skeleton. `name` is a positional argument — `bth new-experiment --name my_experiment` fails with "no such option". (MCP mirror: `new_experiment` tool.)

### Validate Sidecar

```bash
bth validate-sidecar scripts/experiments/train.bth.toml
bth validate-sidecar scripts/experiments/train.bth.toml --campaign-id my-campaign-id  # also cross-checks claim_discriminates/claim_isolates against the campaign's registered claim
bth validate-sidecar scripts/experiments/train.bth.toml --result outputs/result.json  # also validates an emitted result JSON against [result_schema] (incl. nested structs) and [outcomes] (#3327)
```

Checks TOML syntax, schema completeness, DuckDB condition validity (including rejecting `= NULL` / `!= NULL`), and residual outcome presence; with `--result`, verifies payload types, rejects `null` values in declared fields, and reports `matched_outcome`. Prints `field: message` for each error and exits 1 if invalid; prints `✓ <path> is valid` on success. (MCP mirror: `validate_sidecar` with optional `campaign_id` and `result`.)

Note: `bth check` (see **Query and Inspect** below) is a *different* command — it checks already-recorded runs for git-drift against current HEAD, it does not validate sidecars.

## Distributional Breakdown: worst-case aggregates, `[breakdown]`, amendments and forks

A verdict that rests on a maximum, minimum or peak over many units (an `e_max_placement`
against a 0.5 A bound) says nothing about how many units produced it. In lathex bth 78db9e04 the
maximum came from 1 binder of 24 (median 0.004 A) and nothing in the sidecar had asked. The rule
is **warn everywhere, refuse only where the run is cited** (entry into a claim-bound campaign).

```toml
[breakdown]
unit = "binder"
# waive = "reason"      # alternative to aggregates; keep it directly under [breakdown],
                        # before any sub-table, and write it BEFORE the run

[breakdown.aggregates.e_max_placement]     # a key ending in * is a prefix: "e_max_*"
direction = "max"                          # "max" | "min"
bound = 0.5                                # optional; enables n_over and near_bound
margin = 0.05                              # optional absolute band; default 10% of bound
```

The run emits, and `[result_schema]` must declare, `<col>__worst_unit` (str), `__second`,
`__median` (float), `__n_units`, and with a `bound`, `__n_over` (int, units strictly beyond it).
Read `n_over`, `second` and `median` before the maximum. Prefix keys expand over float columns
without `__`, so a prefix never matches its own summary columns.

- **Detection.** `bth run` prints to stderr (and the MCP `run` tool returns in `warnings`) an
  `aggregate_uncovered` advisory for a float column named `*max*`/`*min*`/`*worst*`/`*peak*` that
  an outcome condition or `[observe].sanity` reads with no `[breakdown]`. `bth lint` raises
  `AGGREGATE_WITHOUT_BREAKDOWN` (rule card STAT-005); `bth validate-sidecar` warns. A column the
  heuristic misses (a derived ratio) opts in with `[result_schema_meta.<col>] aggregate = true`.
- **Emission check.** A clean run whose label names a non-residual outcome but lacks the summary
  columns warns (`breakdown_incomplete`); the outcome is unchanged. An exploratory run reads its
  `tentative_outcome`. Residual, `error` and `invalid_measurement` runs owe nothing.
- **Refusal where cited.** `bth run --campaign`, `bth campaign add`, `bth claim register` and
  `bth campaign conclude` on a claim-bound campaign raise `BreakdownRefused` (error codes
  `breakdown_missing`, `sidecar_unverifiable`) when a member's **run-time** sidecar leaves an
  aggregate uncovered or its summary columns missing. A waiver or `[breakdown]` added afterwards
  never passes; the run-time sidecar is the frozen `run.started` declaration, a live file whose
  sha256 still matches, or the pinned git ref. `--force` and `force_verdict` do not bypass.
  Exploration campaigns only warn. Compaction never refuses; register and conclude backstop it.
- **`near_bound` obligation (default ON).** A clean run with a `bound` where exactly one of at
  least two units is over it (`single_unit`), or the value lies within `margin` of the bound
  (`margin`; the 10% default is arbitrary, set it from the instrument's noise floor), opens
  `run_<fullid>_near_bound` and prints an advisory. It never blocks a run and also opens for
  exploratory runs. Opt out with `BTH_OBLIGATION_NEAR_BOUND=0` or `[obligations] near_bound =
  false`; that silences only the run-time open, because claim-bound conclude recomputes it.
- **Discharge.** `bth postmortem scaffold` writes a `format = 2` postmortem with an empty `[fork]`
  and a commented checklist of open ids (it never fills `discharges`). Name the id in
  `discharges`, fill `[fork]` (`choice` = stop | extend | replicate | breakdown | escalate, a
  non-empty `reason`, `cited`, `follow_up_run_ids`; `stop` cannot be `cited = true`), then
  `bth postmortem validate <path>`: that is what discharges, and the response lists `discharged` and
  `not_discharged` with reasons (the postmortem must be for that run, or campaign-scoped with it
  as a member). Claim-bound conclude requires the discharging file to still hold a valid `[fork]`
  with `cited = true`; if the run was first closed by an internal `cited = false` record, validate a
  newer postmortem and it re-points the obligation (`superseded_by_paths`).
- **`[[amendments]]` (format 2 postmortems).** Later evidence about a verdict, for example the
  per-unit analysis run: `analysis_run_id`, `amends_run_id` (required when campaign-scoped), `kind`
  (`distributional_outlier` | `reanalysis` | `correction`), `outlier_units`, `effect`
  (`verdict_unchanged` | `verdict_contextualized` | `verdict_changed`), `note`. An unresolvable
  `analysis_run_id`, one equal to the amended run, an outlier amendment with no units, and
  `verdict_changed` with no `verdict_override` are errors. Amendments never change `runs.outcome`;
  only `verdict_override` does. They render in `bth postmortem show` and `bth campaign review`
  under a banner, drift or not.

## Controls Discipline (v0.11.0)

### Stage Classification

Every experiment sidecar can declare a `stage_name` field (default: `"exploration"`) to classify the maturity and intent of the run. Canonical values are advisory — non-canonical values are logged as a warning and coerced to `"exploration"` at parse time.

**Canonical stages:**
- `exploration` — hypothesis generation, parameter sensitivity, proof-of-concept (default)
- `calibration` — tuning hyperparameters before validation; outcome refinement
- `validation` — testing hypothesis with controlled parameters; reproducibility required
- `ablation` — isolating contributions of components
- `production` — final tested run ready for publication
- `spike` (`T0_spike`) — rapid technical probe or feasibility check before formal pre-registration. **Iron Law:** a `spike` run CANNOT settle a finding. Attempting to settle a finding supported only by `spike` runs is refused with `SPIKE_TIER_CANNOT_SETTLE`.

**Stage aliases:**
- `confirmatory` is recognized as an alias for `validation`.
- `power` is recognized as an alias for `production`.

```toml
[experiment]
hypothesis = "..."
stage_name = "validation"  # or "confirmatory", "production", "spike", etc.
```

Non-canonical values (e.g., `"pilot"`, `"final"`) trigger a warning and are coerced to `"exploration"`:
```
WARNING: Invalid stage_name 'pilot' in scripts/experiments/train.bth.toml; must be one of {'exploration', 'calibration', 'validation', 'ablation', 'production', 'spike', 'confirmatory', 'power'}. Coercing to 'exploration'.
```

### Novel Flag

Mark a run as novel (a new claim, not reproduction of prior work) with the `novel` flag:

```toml
[experiment]
hypothesis = "..."
novel = true
```

Setting `novel = true` satisfies Tier-1 lint requirements for validation/production experiments (see Lint Checks below).

### Reproduction Block

Declare reproduction metadata (optional `[reproduction]` block) to link your experiment to prior work or control runs:

```toml
[reproduction]
reproduces_paper = "doi:10.1234/example"    # DOI or citation string (or "")
reproduces_run = "run_abc123"               # Bathos run UUID (or "")
tolerance_pct = 5.0                         # Allowed deviation in outcome metrics (optional)
requires_pass_stem = "baseline_train"       # Script stem that must pass first (optional)
```

**Fields:**
- `reproduces_paper` — DOI or full citation if this experiment reproduces published work. Leave empty if not reproducing a paper.
- `reproduces_run` — Bathos run UUID if this experiment reproduces a prior bathos run. Leave empty if not reproducing a bathos run.
- `tolerance_pct` — Allowed percentage deviation in outcome metrics when comparing to the reproduced reference. Optional; omit if not doing quantitative reproduction.
- `requires_pass_stem` — Script stem (e.g., `"baseline_train"`) that must have at least one passing run before this script can be submitted. Enforced at `bth submit` time. Optional; omit if no prerequisite.

### Controls Block

Declare which outcome labels count as "control arm success" and "control arm failure" (optional `[controls]` block):

```toml
[controls]
positive_outcome = ["pass"]
negative_outcome = ["fail", "marginal"]
```

**Fields:**
- `positive_outcome` — List of outcome labels that indicate the control arm succeeded (e.g., `["pass"]`).
- `negative_outcome` — List of outcome labels that indicate the control arm failed (e.g., `["fail", "marginal"]`).

The control block is declarative; it feeds Sprint Audit Signal 9 (see below).

**Which labels count as a pass for e-values, the Union Gate and the citation check.** A residual or reserved label never does, and neither does `fail` or a label listed in `[controls] negative_outcome`. A label listed in `[controls] positive_outcome` does, whatever its name. So do `null_rejected` and `h0_rejected`, also with a prefix (`strong_null_rejected`), but not a negated one (`non_null_rejected`, `not_h0_rejected`). A stored run is judged by the sidecar it ran with: later edits to the file do not count, and if that declaration is lost a warning names the run and the label rules apply (a changed file can only make the verdict stricter). Otherwise a declared outcome counts as a pass unless its name says otherwise (`fail`, `failed`, `marginal`, `invalid`, `error`, `unknown`, `rejected`, `falsified`, `no_go`, or a `_fail`, `_failed`, `_invalid`, `_rejected` suffix). So names such as `not_supported`, `no_effect`, `null_result` or `unstable` **count in favour of the hypothesis** unless you list them in `negative_outcome`. A run that failed to complete never does. A finished run with a non-pass label contradicts a Union Gate clause it discriminates.

### bth submit Gate

Two separate gate mechanisms protect experimental discipline (see **bathos-cluster** for `bth submit` itself):

**1. Run-time gate** (`gate_check()` in `bth run`) — happens automatically at run start, validates sidecar presence, hash, and first-of-kind properties. Does NOT touch `stage_name`, `novel`, or `[reproduction]` fields.

**2. Submit-time gate** (at `bth submit`) — keyed ONLY on `[reproduction].requires_pass_stem`. Operates in two modes:

**Hard gate for validation/production:**
- If `requires_pass_stem` is set AND `stage_name` is in `("validation", "production")`, **exit with error** if no passing run of that script stem exists.
- Error code: `REPRODUCTION_PREREQUISITE_UNMET`

```bash
$ bth submit --preset gpu -- bth run --project-slug <slug> -- uv run --no-sync python3 scripts/validate.py
REPRODUCTION_PREREQUISITE_UNMET: no passing run of 'baseline_train' found
# Exit 1 — submission blocked
```

**Advisory warning for exploration/calibration:**
- If `requires_pass_stem` is set AND `stage_name` is in `("exploration", "calibration")`, **warn but continue**.

```bash
$ bth submit --preset gpu -- bth run --project-slug <slug> -- uv run --no-sync python3 scripts/calibrate.py
WARNING: no passing run of 'baseline_train' found (advisory for calibration stage)
# Exit 0 — submission proceeds
```

**Silent skip:**
- If `[reproduction]` block is absent or `requires_pass_stem` is empty, gate is skipped silently.

### `[requires]`, `[budget]` and the preflight gate

Experiment sidecars may declare a precondition on an artifact and a wall-time budget. `artifact` and `probe_record` resolve from the project root (the outermost `.bth.toml` within the git repository, else the git root), not from the sidecar's directory, and a match that resolves outside the project root (symlink escape) is unmet. `bth preflight <script>` checks them; `bth submit` runs the same check before pushing or queueing and fails closed on any error in it. `bth run` checks them in enforced directories through `gate_check`.

```toml
[requires]
workload = "jax"
artifact = "outputs/profiling/run_*.json"    # glob relative to the project root (where .bth.toml sits)
json_key = "git_sha"           # dotted path into the artifact JSON
must_equal = "HEAD"            # a literal, or "HEAD" (a short-sha prefix of HEAD matches)
reject_suffixes = ["-dirty", "-unverified"]   # the default
hint = "Run scripts/experiments/make_probe.py at the current commit first"

[requires.waiver]              # reasoned opt-out of [requires] only; [budget] is still checked
reason = "pilot run, not cited"

[budget]
per_unit_s = 4.0
record_per_unit_key = "timing.per_unit_s"   # dotted path into the probe record
probe_record = "outputs/profiling/probe.json"   # relative to the project root
tolerance = 0.5                             # per_unit_s may not undershoot the measured value by more
```

Severity: an unmet requirement **blocks** at `validation`, `ablation` or `production` stage once enforcement is active, and **warns** otherwise. A sidecar with no `stage_name` resolves to exploration and only warns. Enforcement is active from a date set in the project's `.bth.toml`:

```toml
[gate]
requires_enforce_after = 2026-11-01   # TOML date or "YYYY-MM-DD"; unset means warn-only
```

A malformed `[gate]` value fails closed. A JAX script with no `[requires]` table only warns; profile one unit with `xtrax profile` and cite it.

Exit codes for `bth preflight`: 0 pass or warn (and pass for a script outside an enforced directory, as `gate_check` does), 1 block, 2 the script or its sidecar is missing in an enforced directory. `--json` prints `{"status", "error_code", "errors", "hint", "waiver_reason"}`. `--sidecar PATH` names the sidecar explicitly.

`bth submit` scans every `.py` token of the command for an adjacent `<stem>.bth.toml`. When enforcement is active and no sidecar can be found (no `.py` in the command, as with `bash run.sh` or `python -m x`, or an enforced-directory script without one), submit blocks; pass `--sidecar PATH`. Without enforcement it warns and continues.


#### JAX workloads: the launch gate

`bth new-experiment <stem> --workload jax` scaffolds the sidecar with a live `[requires]` table: `artifact = "outputs/profiling/<stem>/*.json"`, `json_key = "git_sha"`, `must_equal = "HEAD"`, and a hint naming the profiling command. The `[budget]` table ships commented, because zero placeholders fail validation by design. The scaffold validates as written, and `bth preflight` on it reports unmet (no record yet) as a warning.

The loop: profile one unit at production shapes with `xtrax profile --fn <module>:<unit> --shapes "<name>=(<dims>)f32" --extent-axis <name> --n-units <N> --out outputs/profiling/<stem>` (see the `xtrax-probing` skill), commit the record, copy `est. wall per unit s` and `est. total wall s` into `[budget]` and uncomment it, then `bth preflight <script>`. Use `[requires.waiver] reason = "..."` only for a pilot that will not be cited; `[budget]` is still checked.

Enforcement follows the same rule as the rest of the gate: unmet blocks at `validation`, `ablation` or `production` once `[gate] requires_enforce_after` is reached, and warns everywhere else. Until that date is set, the gate warns.

#### Non-JAX workloads: production-shape profiling & vectorized-vs-loop check (`#2789`)

Before committing a sidecar or submitting a multi-minute run (PyTorch, NumPy, SciPy, Rust/Cython, or Python pipelines), apply the same staging discipline:

1. **Profile a tracked probe at production shapes** — Run a short probe using real batch/sequence/grid dimensions on the target device and record a JSON probe artifact (e.g. `outputs/profiling/<stem>/probe.json`) containing `git_sha`, `per_unit_s` (seconds per unit/sample/step), estimated total wall time (`est_wall_s`), the setup/compile/device/host-Python time split, and the recompile or graph-break count (`torch.compile` / kernel cache misses).
2. **Pin `[requires]` and `[budget]` in the sidecar** — Point `[requires].artifact` at the probe JSON (`json_key = "git_sha"`, `must_equal = "HEAD"`) and `[budget].probe_record` + `[budget].per_unit_s` at the measured per-unit cost (`bth preflight <script>` validates that `[budget].per_unit_s` does not underestimate the recorded probe).
3. **Verify vectorized-vs-loop equivalence before scaling** — Whenever code iterates over single inputs (samples, molecules, chains, grid points), implement a batched/vectorized form and assert numerical equivalence against the scalar/loop reference on synthetic inputs (`np.allclose` / `torch.allclose` with explicit `rtol`/`atol`) before benchmarking or queueing. Record the loop-vs-batched speedup in the probe artifact and never submit an unvectorized per-item Python loop where a batched form exists.

### Lint Checks

#### Tier-1 (Error)

**`check_novel_or_reproduces_declared`** — Enforces reproducibility documentation for validation/production runs.

Triggered by: `bth lint` (Tier-1 block)

**Rule:** Any experiment with `stage_name` in `{"validation", "production"}` must have either:
- `[reproduction]` block with non-empty `reproduces_paper` or `reproduces_run`, OR
- `novel = true`

**Example violations:**
```toml
[experiment]
hypothesis = "Testing X"
stage_name = "validation"
# ✗ FAIL: No [reproduction] block, no novel=true
```

**Fixes:**
```toml
# Option 1: Declare reproduction
[experiment]
hypothesis = "Testing X"
stage_name = "validation"

[reproduction]
reproduces_paper = "doi:10.1234/example"

# Option 2: Declare as novel
[experiment]
hypothesis = "Testing X"
stage_name = "validation"
novel = true
```

#### Tier-2 (Warning)

**`check_bypass_trend`** — Flags increasing use of `--no-sidecar` (tracked as `sidecar_mode='bypassed'`).

Triggered by: `bth lint` (Tier-2 advisory)

Warns if latest week's bypass rate is higher than prior week's.

**`check_canonical_stage_names`** — Flags non-canonical `stage_name` values already in the warm catalog.

Triggered by: `bth lint` (Tier-2 advisory)

Example:
```
WARNING: Non-canonical stage_name 'pilot' in warm catalog (1 run). Consider renaming to one of: exploration, calibration, validation, ablation, production
```

**`check_undeclared_resume_dirs`** (`undeclared_resume_dir`) — Flags this project's runs whose argv passed
`--resume-dir` / `--out-dir` (either `--flag v` or `--flag=v`) a directory under none of the run's declared
`[outputs] roots` and not adopted. Reads the run record only, so it fires whether or not the directory still exists.
Such a directory has no reference hashes, so `bth cold` cannot copy it (see **Output Tiering**). Fix: add it to
`[outputs] roots` for future runs; `bth outputs adopt` it for a run that predates the standard.

Triggered by: `bth lint` (Tier-2 advisory; scoped to the current project's slug, capped at 50)

### Sprint Audit Signals

Run sprint audit to check project health across controls:

```bash
bth sprint-audit
```

This section covers Signals 9 and 10 (controls-discipline-relevant); the audit computes 14 signals total — Signals 1-8 and 11/13/14 cover error/bypass rates, outcome entropy, claim registration, and stale-script backlog, and aren't documented in this skill (Signal 12 is covered in **bathos-campaigns**).

#### Signal 9: control_arm_rate

**Definition:** Fraction of all runs in the project with outcome labels matching the pattern `ctrl_%` (e.g., `ctrl_pass`, `ctrl_fail`).

**Status values:**
- **OK** if `control_arm_rate > 0.0` (at least some control runs exist)
- **WARNING** if `control_arm_rate == 0.0` AND validation/production runs exist (no control runs despite having main runs)
- **INFO** if no runs exist or catalog unavailable

**Usage:** Not based on `[controls]` sidecar block presence; it scans actual outcome values across the catalog.

```bash
$ bth sprint-audit
Signal 9 (control_arm_rate): control_arm_rate=12.5% (5/40 runs with ctrl_* outcome)
Status: OK
```

#### Signal 10: submit_bypass_rate

**Definition:** Fraction of validation/production cluster runs (those with `slurm_job_id` populated) that **lack** a matching submit-provenance record.

Provenance stored at: `~/.bth/catalog/submits/<project_slug>/**/*.parquet`

**Status values:**
- **OK** if `submit_bypass_rate <= 5%` (0.05)
- **WARNING** if `submit_bypass_rate > 5%` (more than 1 in 20 V/P jobs lack provenance)
- **INFO** if no validation/production cluster runs exist

**Usage:** Detects when jobs are submitted outside `bth submit` workflow (e.g., raw `sbatch`), bypassing provenance tracking.

```bash
$ bth sprint-audit
Signal 10 (submit_bypass_rate): submit_bypass_rate=3.0% (1/34 validation/production cluster runs without provenance)
Status: OK
```

### Before binding a claim, audit any review pages (maraxiom projects)

If this project shows run results to a reviewer on a maraxiom review page, run `mrx review audit` (for example `mrx review audit --campaign <campaign_id>`; over MCP the tool is `review_audit`) BEFORE `bth claim register` and BEFORE `bth campaign add` of a shown run into a claim-bound campaign.

Why: bathos does not check timing. `claim register` records the claim path and sha256 and emits `campaign.claim_bound`; it does not compare that time with when a run was first looked at. A run that a person saw on a page and that is then added to a claim-bound campaign is a laundering path (the hypothesis can be chosen after the data was seen). The audit finds it from the review ledger.

This is a manual pre-step: bathos does not enforce it. A pre-bind hook that would let the audit refuse the bind is tracked in maraxen/bathos#104.

Exit 3 (`LAUNDERING` over MCP) means do not bind and do not add. Fix the pre-registration or re-run; never override by editing the ledger. The command needs `MRX_REVIEW_ROOT` or a configured review root. It is read-only: exit 3 on a hit, exit 2 on a refusal.

## Query and Inspect

### List Recent Runs

```bash
bth ls --limit 20 --since 7d
bth ls --status completed --project myproject
bth ls --include-superseded
```

Shows table of recent runs (project, command, outcome, duration, timestamp). By default, filters out hidden runs (`void`, `affected`, `superseded`, and `archived`). Pass `--include-superseded` to display all rows including invalidated/superseded runs.

### Show Run Details

```bash
bth show abc123-uuid
bth show abc12345                               # unambiguous UUID prefix lookup (#3333)
bth show abc123-uuid --include-superseded
```

Full run metadata, git state, outcome, sidecar hash, postmortem status, validity state, and distance-from-present calculation. Accepts a full run UUID or an unambiguous UUID prefix (exact match preferred; raises an explicit ambiguity error if multiple runs share the prefix; returns a clear not-found error if zero runs match). Refuses to display a hidden run by default with a resolution hint (`RESULT_HIDDEN`); pass `--include-superseded` to inspect details of a void or superseded run.

### The Seven Validity States & Distance-From-Present (D6)

Every run in bathos resolves to one of 7 canonical validity states:
1. `current` — clean toolchain, active valid evidence, not superseded or archived.
2. `suspect` — matches an instrument defect range with `severity="suspect"`, an inferred defect match (`version_source == "inferred-from-commit"` under OD-1 with `hide_inferred = false`), or has a missing predicate field under OD-2. Requires `--ack-suspect "<rationale>"` at gates.
3. `unverifiable` — dependency provenance cannot be verified against lockfiles. Requires `--ack-unverifiable "<rationale>"` at gates under OD-5.
4. `void` — produced by an instrument defect matching a range with `severity="void"` (or `hide_inferred = true`). Hidden by default; strictly refused at gates (`RESULT_VOID`).
5. `affected` — implicated by an active blast-radius ledger entry (`commit`, `commit_range`, `file`, `dependency_range`). Hidden by default; strictly refused at gates (`RESULT_AFFECTED`).
6. `superseded` — replaced by a successor run via `supersession_edges` (`bth supersede add`). Hidden by default; strictly refused at gates (`RESULT_SUPERSEDED`).
7. `archived` — script or output artifacts have been archived via `bth archive-sweep` or `archive_artifact`. Hidden by default; strictly refused at gates (`RESULT_ARCHIVED`).

**Distance-from-present calculation (D6):**
Displayed in `bth show <id>` to assess the recency and independent corroboration of a run:
- `months_since_run` — integer elapsed months since run execution (`(now - timestamp).days // 30`).
- `superseded_count` — count of successor runs or findings superseding this run in `supersession_edges`.
- `reproduction_count` — count of independent completed runs meeting all 5 reproduction conditions (Spec §1.4.C.3):
  1. `R'.timestamp > R.timestamp` (strictly newer execution)
  2. `R'.status == 'completed'`
  3. `R'` resolves to `validity.state == 'current'` (clean toolchain, not hidden)
  4. `R'.sidecar_sha256 == R.sidecar_sha256` (non-null, exact identical sidecar specification)
  5. `R'.outcome == R.outcome`, where `R.outcome` is not in `NEUTRAL_OUTCOME_LABELS` (`{"", "unknown", "observed", "invalid_measurement", "error", "collected", "recorded", "reaped", "unassigned"}`).

### Check Git-Drift Validity

```bash
bth check
bth check --status-filter STALE
bth check --check-outputs
```

Compares each recorded run's git hash against current HEAD, reporting `OK` / `STALE` / `DIRTY_RUN` / `UNKNOWN_CODE`. `--check-outputs` additionally verifies registered output files still exist and re-checks their SHA against the recorded hash. Exits 1 if any run is `STALE` or has drift. Not a sidecar validator — see `bth validate-sidecar` above.

### Find Runs by Condition

```bash
bth find --project myproject --status completed
bth find --tags experiment:baseline --tags date:2026-06-01
bth find --slurm-job 12345678
bth find --output-file "outputs/run_*.json"
bth find --include-superseded
```

**Options:** `--project`, `--since` (e.g. `7d`, `24h`), `--status`, `--tags` (repeatable), `--slurm-job`, `--output-file` (glob against registered output paths). By default, `bth find` filters out hidden runs (`void`, `affected`, `superseded`, `archived`); pass `--include-superseded` to search unmuted history. There is **no `--filter` and no `--limit`** — these are fixed equality/glob filters and every match is printed. For an arbitrary DuckDB `WHERE` clause, use `bth sql` instead:

```bash
bth sql "SELECT * FROM runs_current WHERE outcome='pass' AND project_slug='myproject'"
```

### Run Arbitrary SQL: `runs_current` vs `runs` (OD-3)

```bash
bth sql "SELECT outcome, COUNT(*) FROM runs_current WHERE project_slug='myproject' GROUP BY outcome"
```

Query catalog directly. Useful for analytics and audits.

**Targeting `runs_current` by default (OD-3):**
Always query `runs_current` for active findings, summaries, and decisions. `runs_current` is a view created on read connections that filters out hidden rows (`void`, `affected`, `superseded`, and `archived`).

The underlying table `runs` contains the full, unmuted history of all executions. When querying `runs` directly, if hidden rows exist in the catalog, bathos emits a warning notice to stderr:
```
Query targets unmuted history via table 'runs' (N void/affected/superseded/archived runs present). Query 'runs_current' for current results, or pass --include-superseded (alias: --allow-hidden) to suppress this notice.
```
In FastMCP (`run_sql`), `"notice"` and `"hidden_count"` are attached to the response dictionary unless `include_superseded=True` or `allow_hidden=True`. Pass `--include-superseded` (or `--allow-hidden`) when you explicitly want full unmuted history without a warning.

## Catalog Management

### Compact Cool Tier → Warm Tier

```bash
bth compact
bth compact --strict          # exit non-zero if any cool fragment is corrupt (CI/automation)
bth compact --rebuild-index   # log mode: safely rebuild index.db with run/event count checks
bth compact --force-rebuild   # legacy mode only: rebuild bathos.db from cool fragments
```

In log mode (`cutover.json` present) this instead folds new log events into `index.db` (the same ingest `bth run` does at its end) and never touches `bathos.db`. Use `--rebuild-index` (never manual `rm index.db`) to rebuild `index.db` from all discovered project, `imported`, and `import-staging` segments with fail-closed count verification against the existing index. In a legacy catalog it merges per-run Parquet fragments into the DuckDB database. Automatic (banner shown) on `bth ls` if fragmentation is high. A corrupt/unreadable fragment is skipped and reported by default rather than aborting compaction catalog-wide (`bth repair --tier cool` quarantines it); `--strict` restores the old hard-fail behavior.

### Archive Old Runs

```bash
bth archive --project myproject --dry-run   # preview
bth archive --project myproject --archive-dir ~/backups/archive
```

Exports warm-tier runs to cold-tier partitioned Parquet (by project/year/month, default root `~/.bth/archive`) plus a manifest. There is **no `--before` age filter and no `--out` file target** — `archive` exports every run for `--project` (default: all projects); `--dry-run` shows counts without writing. Requires a warm catalog (`bth compact` first).

**Not the same as** the stale-script archive gate (`bth archive-artifact`/`bth restore`) — see "Stale-Script Archive Gate" below.

### Stale-Script Archive Gate

Distinct from `bth archive` above (catalog cold-tier export). A sidecar's `[status] stale = true`
blocks `bth run` unless `--allow-stale` is passed (see Run Tracking Options). `bth archive-artifact`
moves the stale script's tracked bytes into a git-notes-backed ledger for exact later recovery via
`bth restore`.

### Migrate Schema

```bash
bth migrate                      # scans and migrates ALL projects' cool fragments
bth migrate --project myproject  # scope to runs/myproject/ only
bth migrate --dry-run            # preview without writing
```

Upgrades cool-tier Parquet fragments to the current schema. Run after updating bathos. Note: `bth compact` does **not** require this to run first — it already tolerates old-schema fragments on its own.

### Catalog Maintenance & Repair

```bash
bth verify --tier cool        # read-only diagnostic: cool | warm | archive | all
bth repair --tier cool --dry-run
bth repair --tier cool --apply
```

`bth verify` diagnoses catalog integrity issues (sentinel files, corrupt fragments, warm/cool
mismatches) without changing anything. `bth repair` fixes what `verify` finds: sentinel cleanup,
corrupt-fragment quarantine, and (with `--acknowledge-warm-loss`) rebuilding a corrupted warm DB
from cool fragments (`--from-warm` for the reverse direction). MCP mirrors: `repair_scan`, `repair`.

### Project Subdirectories (v0.4+)

```bash
bth migrate-to-project-subdirs
```

Reorganizes flat catalog to per-project subdirectories (`runs/<slug>/run_<uuid>.parquet`). Enables per-project filtering in `bth sync`.

## Visualization (v0.5+)

### Local Dashboard

```bash
bth view
bth view --port 9000 --project myproject --no-open
```

Opens FastAPI dashboard (default: `http://localhost:8080`; `--port`/`--host` override, `--no-open` skips auto-launching a browser, `--project` scopes to one project) with interactive run browser, campaign summaries, outcome histograms.

### Static HTML Export

```bash
bth export --html --out ~/reports/report.html
```

Generates self-contained HTML report of all runs. Warns if > 5 MB.

## Linting and Validation

### Lint Catalog and Scripts

```bash
bth lint
```

Tier-1 checks: missing sidecars, schema violations, outcome condition validity.
Tier-2 checks: adversarial conditions (always true/false), unbound columns, drift detection.

### Linting in Agent Mode

Scripts run with `--agent-mode` enforce stricter validation and flag adversarial conditions.

## Project Configuration (`.bth.toml`)

```toml
[project]
slug = "myproject"
root = "."
catalog_dir = "~/.bth/catalog"

[slurm]
remote = "engaging"
preset = "gpu"
project = "myproject"

[remotes.engaging]
host = "engaging"
path = "~/projects/myproject"
```

## Key Rules

- **Always use `uv run python`** in sbatch scripts, never bare `python` (cluster nodes have no global python)
- **Pass a `.py` file path, never `x.py::fn`** — `runner.py` only binds a sidecar to an existing `.py` file token (`#3333`)
- **Use `IS NULL` / `IS NOT NULL`, never `= null`** in outcome conditions, and validate nested `[result_schema.*]` structs + JSON payloads with `bth validate-sidecar --result <json>` (`#3327`)
- **Verify sidecar before submission** — run `bth validate-sidecar <path>` to validate outcome conditions; `bth check` checks *recorded runs* against current git HEAD, it does not validate sidecars
- **Result schema must include all outcome columns** — if `condition = "metric >= 0.9"`, declare `metric = "float"` in `[result_schema]`
- **Exactly one residual outcome** — one outcome must have `is_residual = true` for gate evaluation
- **No `--no-sidecar` in production** — bypassing logs `BYPASSED` and breaks pre-registration discipline
- **Test measurement pipeline on synthetic data** — verify metrics work before trusting research conclusions, with a positive AND a negative control (see **Discipline** above)
- **Pre-register before the run; run as `bth`; verify by the record** — the three-line core of the **Discipline** section
- **Postmortem colocated with script** — `<script>.bth.postmortem.toml` alongside `<script>.py` (see **bathos-campaigns**)

## Typical Workflow

```bash
# 1. Initialize project
bth init --slug myproject --slurm-partition mit_normal

# 2. Create experiment
bth new-experiment baseline_training
# Edit scripts/experiments/baseline_training.py and .bth.toml

# 3. Validate locally
bth validate-sidecar scripts/experiments/baseline_training.bth.toml
uv run python scripts/experiments/baseline_training.py --smoke --out /tmp/test.json  # NOT via bth run — smoke outputs are ephemeral, not tracked

# 4. Run locally or submit to cluster (see bathos-cluster for bth submit)
bth run -- uv run --no-sync python scripts/experiments/baseline_training.py --out outputs/run.json
# Then verify by the RECORD (outcome != unknown), `bth compact` only on a legacy (no cutover.json) catalog

# 5. Query results
bth sql "SELECT * FROM runs_current WHERE outcome='pass' AND project_slug='myproject'"

# 6. Export report
bth export --html --out ~/reports/latest.html
```

## Instrument Defect & Estimand Registries (v0.14+)

Catalog known upstream package defects and estimand changes retroactively without mutating immutable run records.

### Registry Locations & Precedence (OD-4)

- **User-Global Registry**: `${XDG_CONFIG_HOME:-~/.config}/bathos/instruments/<pkg>.toml` (opted into via `.bth.toml` `[instruments] use_user_registry = true` or `pyproject.toml` `[tool.bathos.instruments] use_user_registry = true`). Never uses `~/.bth/instruments/`.
- **Project-Local Registry**: `<main_root>/.bth/instruments/<pkg>.toml`.
- **Precedence**: Project-local entries override user-global entries with the same `id`.

### Declaring Defects

```bash
bth instrument declare-defect aminx AMINX-2026-001 \
  --introduced 0.12.0 --fixed 0.12.4 \
  --severity void \
  --summary "Zero-division error in solvent radius calculation"
```
MCP mirrors: `defect_declare(...)` and `defect_list(...)`.

### Inferred Matches and `hide_inferred` (OD-1)

When a run's dependency provenance lacks an exact wheel/commit hash, bathos infers version from git commit timestamps (`version_source == "inferred-from-commit"`). Inferred matches cap at `suspect` by default (never voided silently). To force inferred matches to void, declare `hide_inferred = true` in the defect definition.

### Missing Predicate Fields (OD-2)

When a defect includes a DuckDB SQL `predicate` (e.g. `sample_s > 1`), bathos validates that all referenced columns exist in the run record, metadata, or argv. If any field is missing, resolves to `suspect` with reason `"missing predicate field: <f>"`, never silent non-match (`current`), never `void` when `hide_inferred = false`.

## Findings Register & Current Beliefs (v0.14+)

Track durable research findings and open questions in `.bth/findings/<slug>.toml` to prevent circling and regression.

### Scaffolding & Creating Findings

```bash
# Create tentative finding backed by exploratory runs
bth findings create solvent-bound "What is the solvent density limit?" \
  "Limit is 1.42 g/cm^3" --status tentative --supporting-runs run_1234abcd

# Settle a finding (requires at least one active confirmatory run)
bth findings create solvent-bound "What is the solvent density limit?" \
  "Limit is 1.42 g/cm^3" --status settled --supporting-runs run_confirmatory_uuid
```
MCP mirrors: `finding_create`, `finding_get`, `finding_list`.

### Rules & Gates

1. **Settling Gate:** Settling requires at least one active, completed confirmatory run (`validation`/`production`/`confirmatory`). `spike` runs CANNOT settle a finding (`SPIKE_TIER_CANNOT_SETTLE`).
2. **Dynamic Downgrade:** If all supporting runs become hidden (`void`, `affected`, `superseded`, `archived`) or suspect, the finding automatically downgrades to `needs-recheck` at read time.
3. **Reopen Guard (OD-6 / m3-4):** Scaffolding or creating a finding for a question that is already `settled` requires `--reopen-reason "<rationale>"`, else refused with `FINDING_REOPEN_REASON_REQUIRED`.
4. **Supersession Edges:** Replace outdated findings or runs with `bth supersede add finding old_slug finding new_slug --reason "..."` (MCP: `supersede_edge_add`).
5. **SessionStart Hook:** `bth-session-start-hook` (MCP: `session_start`) injects current beliefs and degraded findings (`needs-recheck`) directly into agent context on session launch (<50ms, byte-capped at 2KB).

## Batch Archive Sweep, Doc Store & Telemetry Rotation (v0.14+)

### Batch Archive Sweep
Reclaim workspace disk space by archiving stale scripts and uncataloged outputs:
```bash
# 1. Preview candidates and generate proposal
bth archive-sweep --dry-run --age-days 90

# 2. Apply proposal (atomic commit + catalog archive update)
bth archive-sweep --apply --proposal .bth/archive_proposals/sweep_<id>.json

# 3. Restore archived artifacts
bth restore --item-id <id>
```
MCP mirrors: `archive_sweep` and `restore`. Guard: If proposal diverges or working tree is dirty, apply fails with `ARCHIVE_PROPOSAL_STALE`. Restore refuses with `RESTORE_CONFLICT` if workspace files have untracked modifications.

### 5-Layer Doc Store Resolution Chain
Resolves documents across `.bth/docs` vs explicit `.praxia/docs` `.tar.zst` + `.md` manifest pairs, providing durable retrieval for research documentation.

### Telemetry Rotation
Rotate raw diagnostic JSONL logs in `~/.bth/catalog/logs/` into `.jsonl.zst`:
```bash
bth telemetry rotate --max-size-mb 10 --max-age-days 30
```
MCP mirror: `telemetry_rotate`.

## Literature-Review Cross-Checks, `claims JSONL` & Coverage Probes (`#2346`)

When grounding hypotheses, thresholds (`source = "lit:<ref>"`), or baseline comparisons in prior literature, treat extracted claims as unverified until cross-checked against primary sources and probed for coverage gaps:

1. **Maintain a `claims.jsonl` audit ledger** — Record one JSON object per extracted claim with stable `claim_id`, primary `ref` (DOI, arXiv ID, or run UUID), `quoted_claim` (or verbatim figure/table location), `scope_conditions` (system, metric definition, replica/independence unit, regime limits), `bears_on` (hypothesis/confound ID), and `disposition` (`supports` | `contradicts` | `scope-differs`). Never cite a summary number or abstract headline without verifying scope and units in the primary paper.
2. **Cross-check sidecar `[review]` entries** — Declare targeted `[[review.literature]]` (`ref`, `claim`, `bears_on`, `disposition`, `checked`) and `[[review.implementation]]` (`source`, `commit`, `what_was_checked`, `bears_on`, `disposition`) blocks in your sidecar (see **bathos-rigor-gates**). Remember that sidecar `[review]` reaches tier `C1` only (`C2` requires the 5-phase **bathos-literature-parity** audit), and a `supports` entry whose hypothesis is disfavored at conclude time opens a `citation_contradicted` obligation.
3. **Run coverage probes before concluding or citing** —
   - Check claim-entity coverage via `bth claim validate` and the Review Coverage Gate: every `[[hypotheses]]` and `[[confounds]]` ID must have at least one `C1` `covering_id` across the campaign's sidecars (`empty_slate` is never treated as covered).
   - Probe your `claims.jsonl` against the active hypotheses/confounds to flag uncovered IDs, unverified `lit:<ref>` thresholds missing `scope_conditions`, and single-source claims with no contradicting check.
   - Use the `capability_probe` MCP tool to verify runtime support (`seed_live`, `stats_battery_live`) before relying on statistical or seed-floor rigor gates.

## Code & Port Parity Verification (`#2323`)

When porting an algorithm, kernel, or baseline across languages or frameworks (e.g. PyTorch → JAX, reference repo → custom implementation), do not rely on a single ad-hoc smoke value. Structure parity verification around explicit oracle, layer, equivalence, and coverage dimensions (**a parity number is only as wide as the layer it called**):

1. **Declare `parity_kind` (equivalence relation) upfront** — State which equivalence relation the test asserts so tolerances and pass criteria are falsifiable:
   - `exact_bitwise` / `exact_deterministic`: identical outputs under fixed inputs and pinned RNG/seed (e.g. `repro_floor` attestation).
   - `numeric_tolerance`: outputs agree within explicit `equivalence_bound` / `rtol` + `atol` bounds (e.g. floating-point kernel/port parity, `oracle_match` attestation).
   - `distributional` / `statistical`: stochastic methods where single draws diverge; compare pooled/multi-seed ensemble distributions and effect sizes rather than single-seed trajectories.
   - `behavioral` / `structural`: rank ordering, symmetries, or qualitative regime transitions hold when raw scales differ.
2. **Non-record `[parity]` sidecar scope (`#2322`)** — For script sidecars that do not bind a full parity record (`[parity].record`), declare:
   - `comparison_kind = "reference" | "self_consistency" | "golden_pin"` (only `reference` runs may attest `[confounds.reference_parity]`; `self_consistency` and `golden_pin` are refused by `bth campaign attest-parity` and `bth claim validate`).
   - `oracle` (required when `comparison_kind = "reference"`, e.g. `"pkg.mod:fn@commit"`).
   - `layer_under_test = "kernel" | "module" | "model" | "pipeline" | "api" | "cli"` (never claim CLI/pipeline parity from a `kernel`/`module`/`model`-only check).
3. **Oracle coverage** — Compare against a frozen, independent reference oracle (hashed inputs/outputs, `oracle_match` attestation via `bth attestation scaffold oracle_match`, or **bathos-literature-parity** for published methods), never against expectations derived solely from the port itself.
4. **RNG & seed coverage** — Reconcile PRNG algorithms, draw order, seed-splitting semantics (`torch.Generator` vs `numpy.random` vs `jax.random.PRNGKey`), and dtype/broadcasting rules before asserting deterministic parity; pass `--bth-seed` (`$BTH_SEED`) explicitly when pinning seeds.
5. **Knob & branch coverage** — Sweep every configuration knob, optional regularizer, boundary condition, and normalization mode (pairing load-bearing knobs with `[differential]` pre-flight checks) so an inert or dead-wired flag cannot pass parity under default settings.
6. **Port provenance & clean-room discipline (`#2314`, WP22)** — **Parity proves behaviour, never independence.** Whenever a script or module ports, adapts, vendors, or re-implements upstream code:
   - Declare **`[port_provenance]`** in `<script-stem>.bth.toml` (never inside `[provenance]`, which holds runtime keys like `track_packages`, `env_capture`, `probe_timeout_s`, `shim_hash_budget_s`, `anchor_timeout_s`, `derived_from_observation`): set `upstream`, `relationship` (`vendored | ported | derived | inspired | clean_room`), `revision`, and UK-spelled SPDX `licence` (or `waiver_reason`), plus optional `licence_sha256` and `read_upstream_source`.
   - Python modules carrying `__provenance__` (either `Provenance(...)` or dict literal) are scanned zero-import by `bth lint` (`PRTY-005`) and must match the repo's `*.parity.bth.toml` `[provenance]` or sidecar `[port_provenance]`.
   - For `clean_room` parity declarations (`*.parity.bth.toml`), store `verifier_sessions`, `live_reference`, and `[[component]].reference_seam` in a separate verifier-only TOML referenced by `verifier_only_toml_sha256` (pass `--verifier-toml` / `--require-verifier-toml` to `bth parity declare`), keep `spec_sha256` strictly append-only across superseded declarations, never set `read_upstream_source = true`, and never cite upstream files/lines inside clean-room source.

## PyTorch / ML Device-Placement Sanity Checks (`#2177`)

Device mismatches and silent CPU fallbacks invalidate benchmarks and cause hard-to-diagnose cluster failures. Check device placement explicitly in every ML experiment or benchmark script:

1. **Always pass explicit `map_location` in `torch.load`** — Never call `torch.load(path)` without `map_location` (use `torch.load(path, map_location="cpu", weights_only=True)` or `map_location=device`). Loading a CUDA-saved checkpoint without `map_location` crashes on CPU-only nodes (`Attempting to deserialize object on a CUDA device`) or silently allocates onto `cuda:0` on multi-GPU/SLURM nodes.
2. **Run a CPU-vs-GPU sanity check before scaling up** — Before submitting large GPU jobs (`bth submit --preset gpu`), compare forward outputs, loss values, and gradients on a small synthetic batch between CPU and GPU (within expected fp32/bf16 tolerance) and assert every parameter, buffer, and batch tensor resides on the target device (`next(model.parameters()).device == batch.device`).
3. **Fail fast on unexpected device fallback and record device provenance** — If a run requires GPU, assert `torch.cuda.is_available()` explicitly instead of silently falling back to CPU, and record the resolved device, dtype, and AMP precision in `[result_schema]` so a CPU-fallback run cannot be misread as a GPU benchmark.

## Clean-room sessions and independence claims (spec 261209)

- A claim that asserts independence (`independent`, `clean_room` or `claims_independence` on a confound or its `reference_parity`) is refused with `no_assessment` until a clean-room assessment exists. `bth cleanroom assess` is not built yet, so do not write such a claim; parity proves behaviour, never independence.
- Register each clean-room session: run `bth cleanroom session open --record R --role ROLE --session-id S [--dispatch-id D] ...` **before** dispatching the session (an implementer `open` reads the worktree and must precede its first change), and `bth cleanroom session seal <key> --record R --role ROLE --segment N --transcript P` after it ends. `seal` prints nothing new on a repeat unless it fills missing evidence.
- If a sealed session is not `bound`, repeat `seal` with `--dispatch-records <project>/.praxia/dispatches.jsonl`.

## Pushed-branch gate: unpushed code is refused (#4272)

- A finding run is refused when its code is not on a pushed branch. A finding is a `validation`, `ablation` or `production` stage (or a smoke or unknown stage), a campaign, a parity record, a deciding check, or a script in a finding directory. The gate covers local `bth run`, `bth submit` and `bth run --bth-on-remote`. Advisory runs warn and run.
- A refused `bth run` prints one JSON object on stdout (`ok`, `error_code`, `error`, `kinds`, `count`, `paths`, `resolution_hint`). stderr has one summary line (`pushed-gate: refused, not pushed: <first paths> (+N more)`) and the hint. MCP returns the same short object, without a full record.
- Fix: read the hint's `#` lines, then paste it. Its git commands are on one `&&` line per repository, so a failed commit pushes nothing. It commits only the files it names; other uncommitted changes are listed for you to decide. Check new files for secrets, and note how many earlier commits go out with the push. With more than 8 files the commands read a list file in the git directory (`--pathspec-from-file`). Then rerun.
- A hint never pushes `main`, `master` or the remote's default branch: from those, a detached HEAD or a diverged branch it pushes a new `bth-run-<sha>` branch. When `<remote>/HEAD` is not recorded (usual after `git remote add`), every branch is treated the same way (`git remote set-head <remote> -a` records it). Any other branch is pushed with both sides named (`refs/heads/<b>:refs/heads/<b>`), so `push.default` cannot redirect it. Nothing is forced. In a single-branch clone it adds a `git fetch` of that branch. The remote is `[run.pushed] remote`, else the branch's upstream, else `origin`, else the first one. A wrong `remote` name is reported.
- During a merge, rebase or cherry-pick the hint is only `finish or abort it, then rerun`.
- Git-ignored files get one hint and no publish commands: override once, set `check_imports = false` or `policy = warn`, or `git add -f` them if they are source.
- Override once with a reason: `bth run --bth-allow-unpushed-reason '<why>' -- ...` (MCP: `allow_unpushed_reason`). On `bth submit` the flag covers every entry, and the node then does not compare their bytes; inside a submitted command it counts only when that command is one `bth run`. The run records `status = exempt` and the reason.
- Policy: `[run.pushed]` in `.bth.toml` sets `policy` (`refuse`, `warn` or `off`), `no_remote`, `remote`, `finding_dirs` and `check_imports`. `BTH_PUSHED_POLICY` overrides it locally and is not forwarded to submitted nodes. A config error names the file and line, or the variable.
- `bth submit` checks every `bth run` and every `.py` script in the submitted command before it pushes, with or without `--bth-pristine`. A `bth run` segment with no entry file, an unreadable script, or a sidecar that is not a file gets a note and no attestation. A shell script is not read: submit names it and you add `--bth-attest <script.py>` for each finding run inside it (the note is omitted when any `--bth-attest` is given).
- `bth submit` follows a literal `cd` and reads the string of `bash -c` or `bash -lc`. A script named through a variable is not read, and the node refuses a finding run there.
- A node skips the check only when an attestation matches its file bytes, class and settings (or carries your submit override); otherwise it checks itself. Where it cannot, the refusal says `cannot verify on this host` and names files that differ or are only on the node (a push never deletes a moved file).
- Printed lines for a run that proceeds: `pushed-gate: not pushed (...); running anyway (policy = ...)` (`submitting anyway` on submit), or `... not pushed; advisory run, not blocked`. An override or `policy = off` prints `this run was not checked`. `check_imports = false` in an uncommitted or ignored `.bth.toml` prints that imports are not checked. `bth show` says when a run was not checked, warned, had no remote-tracking ref or did not check imports, and prints the limits of a pass. `campaign add` of a run that did not record `passed`, or has no record, warns and still adds it. `bth ls` does not show the gate state.
- Limits of a pass, shown by `bth show`: imports reached only through `sys.path` edits or `PYTHONPATH` (not detected: `from sys import path`, `.pth` files, editable installs), dynamic import sites, non-Python scripts (a shell script calling other files), files outside git, imports outside the project directory (not compared on a node), and a remote that is a local path, such as a clone of a local directory.
- Left as is: a stray untracked module with the same name as an imported module refuses the run (commit or remove it). A spike-stage sidecar that is uncommitted can relabel a stage as exempt. Stale remote-tracking refs are accepted. A script inside a quoted command of `bth run` is not checked, and the run says so. Under a launcher `bth run` does not know, a sidecar next to the script binds the gate; if it does not parse, the run says nothing was checked from it.
- Known gaps are tracked in debt 4306.

## Related

- **bathos-cluster** — SLURM submission (`bth submit`), catalog sync (`bth sync`), remote profiles
- **bathos-campaigns** — campaigns, figure manifests, lineage/citation, postmortems, claim-tier pre-registration, signal discrimination and probe design
- **bathos-literature-parity** — validating a reimplemented baseline against a published method
- **iterating-deterministic-signals**: improving a rule, filter or scoring function in pre-registered cycles, with held-out cases, controls and stop rules
- **porting-with-parity** — start here before writing any port, reimplementation or accelerated version: goal agreed with the user, reference analysis, target docs, golden fixtures and fair benchmarks, then the port
- **parity-report** — standalone third-party parity declaration, `parity-run`, `ingest`, `grade`, `report`, and `audit` workflow; run that skill's independent subagent review before citing a confirmatory, claim-backing, or amended parity record
- **bathos-blast-radius** — trace which past runs a bug fix/commit implicates
- **bathos-mcp** — MCP tool error envelope and integration contract
- **Writing a `bth run` / `bth submit` command line, an `[outcomes]` condition, or choosing `--output-paths`** → `references/run-invocation-rules.md` (`--` placement, `uv run python`, DuckDB-valid conditions, `bth sync` ownership, campaigns, `--no-sidecar`)
- **Choosing a parity kind (6 kinds), metric (`Example` blocks only), or G23 negative control** → `references/parity-kinds-and-metrics.md`
- **Setting a tolerance basis (`decomposition_floor`, `published_precision`, `owner_stated`) or `[rng]` strategy (`C-RNG0`, `injected_stream`)** → `references/parity-tolerances-and-rng.md`
- **Splitting `[[component]]` seams (`C-NP`, first divergence), `[[waiver]]` rules, or `incompatibility` / `precision_amplification` classes** → `references/parity-components-waivers-incompat.md`
- **Choosing `confirmatory` vs `exploratory` mode or amending a parity record after results (routes V/P/R, `[holdout]`)** → `references/parity-modes-and-amendments.md`
- **Issuing clean-room evidence (`L1`, `L2-hook`, `L2-os`, the transcript search) or querying the metric-choice ledger (`bth parity metrics`)** → `references/parity-cleanroom-and-ledger.md`
- **AGENTS.md** (bathos repo): bathos architecture, schema versions, backlog
- **Global rules**: `~/.claude/rules/ephemeral_scripts.md` — inline vs tracked scripts (the synthetic-ground-truth rule formerly in `~/.claude/rules/BATHOS.md` is folded into **Discipline** above)
