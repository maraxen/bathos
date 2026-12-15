---
name: parity-report
description: Standalone third-party parity workflow — declare, parity-run, ingest, grade, verify T0-T3 reports, and audit.
when_to_use: "Triggers: parity-run, parity report, parity ingest, parity grade, parity audit, *.parity.bth.toml."
---
# parity-report

Standalone workflow for building, verifying, and auditing a parity evidence report from a third-party port or external implementation using `parity-run` (`bathos-parity-runner`) and `bth parity`.

## End-to-End Workflow (WP32 Pair)

Follow these seven stages in order. Pre-anchoring (`bth parity declare` before `parity-run`) produces an anchored non-provisional `PASSES` report; running `parity-run` without prior `declare` falls back to `self-attested ordering` (`PROVISIONAL`).

### 1. Author judgements (`choose_metric`, `set_tolerance`)

Every `[[use]]` and `owner_stated` `[[tolerance]]` requires a `JudgementRecord` (`jdg_<16 hex>`). For standalone `parity-run`, write a `judgements.jsonl` file (one JSON object per line with `id`, `step`, `subject`, `choice`, `rationale`, `alternatives` `>= 1`, `wrong_if`, `actor`, `trace`, `created_at`) — `bth parity ingest` imports it automatically. If operating inside a repo with a parity store, you can also record TOML judgements via `bth judgement add <judgement.toml>` (or `bth judgement add` with no path to print the template).

### 2. Scaffold and validate the declaration (`*.parity.bth.toml`)

```bash
bth parity scaffold my-port-v1 --out decl.parity.bth.toml
# Edit [parity], [implementation], [[reference]], [registry], [[use]], [[tolerance]], [[cell_plan]], [environment]
bth parity validate decl.parity.bth.toml
```

- Pass `--draft` to `bth parity validate` while placeholders remain; `declare` refuses placeholders.
- Ensure `[parity].prior_runs = []` (or list prior runs honestly), `[parity].mode = "confirmatory"`, and `[environment].pool_critical` includes the standard 15 keys.
- When grading inside a project with `.bth.toml`, ensure `[project].slug` matches `[implementation].name` (otherwise runs flag `wrong_project_run`).
- For reference-vs-itself control checks (e.g. CLI adapter vs Python callable adapter on the same reference), set `[parity].control = true`.

### 3. Pre-anchor the declaration (`bth parity declare`)

```bash
bth parity declare decl.parity.bth.toml --parity-store <store_dir> --json
```

Place `<store_dir>` **outside** the git checkout (or opt in explicitly with `BTH_ALLOW_IN_REPO_PARITY_STORE=1`). Anchoring records the canonical declaration SHA-256 and `HEAD` commit in the ledger before any evidence run starts (`G03`, `G05`). For `clean_room` records, also pass `--verifier-toml <verifier.toml> --require-verifier-toml`.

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

### 5. Ingest the bundle and audit the store

```bash
bth parity ingest runner_out/bundle --parity-store <store_dir> --json
bth parity audit --parity-store <store_dir> --json
```

`ingest` verifies the `cisternal-core` unit pack, `.npy`/`.npz` canonical array digests, two-validator schema agreement, and imports judgements and `cell_evidence.v1` into the store.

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

If registering the graded result into the durable ledger and WP15 metric-choice ledger, run:

```bash
bth parity register decl.parity.bth.toml \
  --result-path result.parity.result.json \
  --parity-store <store_dir> \
  --catalog-dir <catalog_dir> \
  --json
```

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

- Pass the **result JSON** (or `record_id`) as the positional target of `bth parity audit`, with `--report-path` for T0–T3 chain verification; passing a report file directly as target exits 2.
- Use `bth parity export <record_id> --out bundle.tar` and `bth parity import bundle.tar --parity-store <store_dir>` for portable cross-host verification (`WP58`).
- Check `bth parity stale <record_id>` and `bth parity readiness <record_id> --bar preprint|submission` before citing a report.

## Reference Guides (Load on Demand)

- **Adapter manifests (`cli`, `python_callable`, `http`), `inputs.json`, `judgements.jsonl`, and `self-attested ordering` rules** → `references/parity-runner-workflow.md`
- **Choosing a parity kind (6 kinds), metric (`Example` blocks only), or G23 negative control** → `references/parity-kinds-and-metrics.md`
- **Setting a tolerance basis (`decomposition_floor`, `published_precision`, `owner_stated`) or `[rng]` strategy (`C-RNG0`, `injected_stream`)** → `references/parity-tolerances-and-rng.md`
- **Splitting `[[component]]` seams (`C-NP`, first divergence), `[[waiver]]` rules, or `incompatibility` / `precision_amplification` classes** → `references/parity-components-waivers-incompat.md`
- **Choosing `confirmatory` vs `exploratory` mode or amending a parity record after results (routes V/P/R, `[holdout]`)** → `references/parity-modes-and-amendments.md`
- **Issuing clean-room evidence (`L1`, `L2-hook`, `L2-os`, `L3`) or querying the metric-choice ledger (`bth parity metrics`)** → `references/parity-cleanroom-and-ledger.md`
