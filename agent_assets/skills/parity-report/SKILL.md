---
name: parity-report
description: Standalone third-party parity workflow — declare, parity-run, ingest, grade, verify T0-T3 reports, and audit.
when_to_use: 'Triggers: parity-run, parity report, parity ingest, parity grade, parity audit, *.parity.bth.toml.'
---
# parity-report

Standalone workflow for building, verifying, and auditing a parity evidence report from a third-party port or external implementation using `parity-run` (`bathos-parity-runner`) and `bth parity`.

If the port is not written yet, start with **porting-with-parity**: it covers agreeing the goal, choosing fixtures and planning the benchmark, which this workflow assumes is done.

## End-to-End Workflow (WP32 Pair)

Follow these steps in order. Pre-anchoring (`bth parity declare` before `parity-run`) produces an anchored non-provisional `PASSES` report; running `parity-run` without prior `declare` falls back to `self-attested ordering` (`PROVISIONAL`).

### 1. Author judgements (`choose_metric`, `set_tolerance`)

Every `[[use]]` and `owner_stated` `[[tolerance]]` requires a `JudgementRecord` (`jdg_<16 hex>`). For standalone `parity-run`, write a `judgements.jsonl` file (one JSON object per line with `id`, `step`, `subject`, `choice`, `rationale`, `alternatives` `>= 1`, `wrong_if`, `actor`, `created_at`, and optional `trace`) — `bth parity ingest` imports it automatically. Inside a repo with a parity store, you can also record TOML judgements via `bth judgement add <judgement.toml>` (or `bth judgement add` with no path to print the template).

### 2. Scaffold, configure for live black-box, and build registry (`G08`)

```bash
bth parity scaffold my-port-v1 --out decl.parity.bth.toml
```

`bth parity scaffold` defaults to `instrumentation = "instrumented"`, `[[reference]].kind = "sealed_dump"`, `[[cell_plan]].pairing = "fixture"`, and `[[tolerance]].basis = "owner_stated"`. For live third-party `parity-run` black-box comparisons, override these fields in `decl.parity.bth.toml`:

- `[parity]`: `instrumentation = "black_box"`, `mode = "confirmatory"`, `prior_runs = []` (set `control = true` for reference-vs-itself checks such as CLI vs `python_callable`).
- `[[reference]]`: `kind = "reference_implementation"` (or `"upstream_live"`) with `identity = { commit = ..., repo = ..., entrypoint = ..., executable_sha256 = ... }`.
- `[[cell_plan]]`: `pairing = "live"`, `pooling_rule = "all_runs"`, matching `tolerance_id`.
- `[[tolerance]]`: `basis = "published_precision"` (with `basis_evidence` supplying `source` / `citation` plus `max_atol` / `max_rtol` / `unit` / `decimal_places`, or `run_id` / `dump_sha256` to satisfy G11) or `"owner_stated"` / `"decomposition_floor"`.
- `[environment].pool_critical`: include the standard 15 keys; `[project].slug` in `.bth.toml` must match `[implementation].name` when grading inside a bathos project.

Build and drift-verify the `[registry]` snapshot (`G08`, otherwise grading downgrades to `registry_unverified`). Both `extract` and `build` take `--config extract.toml` (where `extract.toml` declares `repo = "<name>"` so `build` persists the extraction config for `drift`):

```toml
# extract.toml
repo = "my-port"
extract_argparse = true
```

```bash
bth registry extract <checkout> --commit <sha> --config extract.toml --out surface.json --catalog-dir <catalog_dir>
bth registry build --surface surface.json --config extract.toml --parity-store <store_dir>
bth registry drift <registry_id> --checkout <checkout> --parity-store <store_dir> --catalog-dir <catalog_dir>
```

Copy the resulting `registry_id` into `[registry].registry_id` in `decl.parity.bth.toml`, then validate:

```bash
bth parity validate decl.parity.bth.toml
```

Pass `--draft` while placeholders remain; `declare` refuses placeholders.

### 3. Pre-anchor the declaration (`bth parity declare`)

```bash
bth parity declare decl.parity.bth.toml --parity-store <store_dir> --json
```

Place `<store_dir>` **outside** the git checkout (or opt in explicitly with `BTH_ALLOW_IN_REPO_PARITY_STORE=1`). Anchoring records the canonical declaration SHA-256 and `HEAD` commit in the ledger before any evidence run starts (`G03`, `G05`). For `clean_room` records, also pass `--verifier-toml <verifier.toml> --require-verifier-toml`.

Declaring an unchanged file again keeps the commit stored the first time and says so. Nothing needs to change for the report, which takes the measured commit from the evidence runs. To record a new declaration version at the current commit anyway:

```bash
bth parity amend decl.parity.bth.toml --parity-store <store_dir> --reason "<why>"
```

In confirmatory mode after results, also pass `--judgement-id <id>` of a recorded `amend` judgement. Evidence run under the old version must then be run again.

### 4. Write adapter manifests and run `parity-run`

Create an adapter TOML for `ours` and (for live comparison) `reference` (`kind = "cli" | "python_callable" | "http"`), then run:

```bash
parity-run run ours_adapter.toml \
  --declaration decl.parity.bth.toml \
  --reference-adapter ref_adapter.toml \
  --out runner_out \
  --judgements judgements.jsonl \
  --determinism-reruns 2
```

- `parity-run` prints JSON containing `"bundle_dir"` (at `<out>/bundle`).
- Pass `--inputs inputs.json` when cell inputs are externalized by `cell_id` / `input_id`.
- Pass `--resume` to reuse verified unit stamps after an interruption; only modified units re-run.
- Pass `--preview` (requires `bathos-parity-runner[compare]`) for a local check labelled `"preview, not a graded result"` (never ingested as results).
- Run `parity-run extract-cli-help -- <cmd> --help` to discover CLI knob candidates (`extracted='help_text'`).

### 5. Ingest bundle, record G23 negative control, and audit store

```bash
bth parity ingest runner_out/bundle --parity-store <store_dir> --json
bth parity audit --parity-store <store_dir> --json
```

`ingest` verifies the `cisternal-core` unit pack, `.npy`/`.npz` canonical array digests, two-validator schema agreement, and imports judgements and `cell_evidence.v1` into the store.

**Negative control (`G23`):** Every `[[use]]` requires negative-control evidence from a planted defect executed by an actor distinct from the `choose_metric` actor (`n_crashed == 0`). Record it before grading with `bth parity nc record <record_id> --use-id <id> --run-id <catalog run> --actor '{"kind":"agent","name":"<name>","session_id":"<id>"}' --ours-npz <defective port's outputs> --reference-npz <reference outputs>`. The actor is a JSON object (a person is `{"kind":"person","name":"<name>"}`); evidence is required, and corpus uses pass `--per-input` instead.

### 6. Grade and verify replay (`bth parity grade`)

```bash
bth parity grade decl.parity.bth.toml \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --out result.parity.result.json \
  --json

bth parity grade decl.parity.bth.toml \
  --verify \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --out result.parity.result.json \
  --json
```

To anchor the graded result and populate the WP15 metric-choice ledger:

```bash
bth parity register decl.parity.bth.toml \
  --result-path result.parity.result.json \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --json
```

A graded result that says `partial (N not run)` has N required cells that never ran. Stored grades keep that verdict, but a claim or campaign will not accept such a record: `bth campaign attest-parity` refuses it, and `bth claim validate` and `bth campaign conclude` flag it (see **bathos-campaigns**). To clear it, run the missing cells, grade again, and register the new result. `bth parity grade` prints the same count on its `graded …` line.

### 7. Build, verify, render, and audit the T0–T3 report

```bash
bth parity report build result.parity.result.json \
  --decl-path decl.parity.bth.toml \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --out report.parity.report.json \
  --json

bth parity report verify report.parity.report.json \
  --result-path result.parity.result.json \
  --decl-path decl.parity.bth.toml \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --json

bth parity report render report.parity.report.json --format md --out report.md

bth parity audit result.parity.result.json \
  --decl-path decl.parity.bth.toml \
  --report-path report.parity.report.json \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --json
```

- **Which commit the badge names:** `<IMPL>@<rev>` is the commit the counted evidence ran on (result field `grade_inputs.implementation_revision`), not the commit checked out at `declare`. A declared commit that differs appears as `declared at <rev>`, which is not a fault. If commits differ or are missing, `<rev>` reads `mixed` or `undetermined`; a dirty tree keeps the commit it sat on. Each has a risk flag saying why. A `parity-run` commit is the adapter's `[target].commit`, not read from a tree, and is flagged `implementation commit stated by adapter, tree not checked`. A `bth run` commit is the implementation's own (`commit_source = "implementation_checkout"`) when every counted run imported the implementation from the tracked files of one editable checkout, the port's own included; `import_check = "static"` and the flag `implementation commit confirmed without a loaded-files record` mean no parity store recorded what the runs loaded. Otherwise it is that of the checkout holding the run script (`commit_source = "run_script_checkout"`), not confirmed to be the implementation's, and when the declared commit differs the badge says `run-script checkout, declared at <rev>`: read that as "this commit may not be the code under test". For a `black_box` record it is not used and `<rev>` reads `undetermined`. Results graded before this field existed keep the declared commit in their badge; `bth parity regrade` adds the field.
- Pass the **result JSON** (or `record_id`) as the positional target of `bth parity audit`, with `--report-path` for T0–T3 chain verification; passing a report file directly as target exits 2.
- Use `bth parity export report.parity.report.json --out bundle.tar --result-path result.parity.result.json --decl-path decl.parity.bth.toml --parity-store <store_dir> --catalog-dir <catalog_dir>` and `bth parity import bundle.tar --parity-store <store_dir>` for portable cross-host verification (`WP58`).
- Check `bth parity stale <record_id> --parity-store <store_dir> --catalog-dir <catalog_dir> --decl-path decl.parity.bth.toml --result-path result.parity.result.json` and `bth parity readiness <record_id> --bar preprint|submission --parity-store <store_dir> --catalog-dir <catalog_dir> --decl-path decl.parity.bth.toml --result-path result.parity.result.json --report-path report.parity.report.json` before citing a report.

### 8. Run an independent subagent review (before citing)

After `report.parity.report.json` exists, for confirmatory, pre-publication, claim-backing, amended, custom-metric, discrepancy, attribution-arm, or clean-room records, dispatch a fresh read-only subagent on the final commit SHA with ONLY primary artifacts (`decl.parity.bth.toml`, `result.parity.result.json`, `report.parity.report.json`, `bth parity audit` output, and source diffs) — withholding authoring chat history and advocacy prose. Require an explicit `VERDICT: CLEAR` or `VERDICT: BLOCKED` citing exact `file:line` / `cell_id` evidence, record judgement-step actor/dispatch metadata via `bth judgement add`, and preserve any dissenting findings rather than averaging them out. See [references/parity-cleanroom-and-ledger.md](references/parity-cleanroom-and-ledger.md#independent-subagent-review-protocol-4142).

## Reference Guides (Load on Demand)

- **Adapter manifests (`cli`, `python_callable`, `http`), `inputs.json`, `judgements.jsonl`, and `self-attested ordering` rules** → `references/parity-runner-workflow.md`
- **Choosing a parity kind (6 kinds), metric (`Example` blocks only), or G23 negative control** → `references/parity-kinds-and-metrics.md`
- **Setting a tolerance basis (`decomposition_floor`, `published_precision`, `owner_stated`) or `[rng]` strategy (`C-RNG0`, `injected_stream`)** → `references/parity-tolerances-and-rng.md`
- **Splitting `[[component]]` seams (`C-NP`, first divergence), `[[waiver]]` rules, or `incompatibility` / `precision_amplification` classes** → `references/parity-components-waivers-incompat.md`
- **Choosing `confirmatory` vs `exploratory` mode or amending a parity record after results (routes V/P/R, `[holdout]`)** → `references/parity-modes-and-amendments.md`
- **Issuing clean-room evidence (`L1`, `L2-hook`, `L2-os`, the transcript search) or querying the metric-choice ledger (`bth parity metrics`)** → `references/parity-cleanroom-and-ledger.md`
