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

- `[parity]`: `instrumentation = "black_box"`, `mode = "confirmatory"`, `prior_runs = []` (set `control = true` only for a record that compares the reference with itself, such as CLI vs `python_callable`; no claim can rest on such a record).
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

- Ingest every run of a record, one bundle at a time: each keeps its own receipt under `<store>/standalone_runs/<record_id>/`. Ingesting a bundle again changes nothing; a run id that comes back with other content is refused.
- **Replacing a counted run** (a result asks for the cell to be run again): a new run alone pools with the old one. In order: run the cell again (`bth run`, or `parity-run run` then `bth parity ingest`); `bth parity supersede --record <id> --from-run <old> --to-run <new> --reason <why>`, once per old run and only a later run replaces an earlier one; `bth parity regrade --record <id>` (with `--accept-changes --reason` when it lists changes); `bth parity register <declaration> --result-path <new result>`. Superseded runs stay listed in the result and report, so this never hides a failing run; whether to replace one is the user's decision.
- `RUN NOT FOUND` (cell `inconclusive`): the store holds evidence of a run that has no readable receipt and is in no catalog. Ingest that run's bundle again, then regrade. A store ingested with 0.24.0 needs every bundle ingested again. Only if the bundle cannot be had again, run the cell again and supersede the lost run with that new run (an earlier one is refused; `bth parity supersede --record <id> --from-run <lost> --to-run <run> --reason <why>`); this is the user's decision, and the report says "run not found". The record then does not read `prospective` until a new record version.
- `parity-run` cannot make evidence for a `pooling_rule = "per_input"` cell, and `ingest` refuses such a cell. Write it with `write_cell_evidence(per_input=...)`.

- **Binding a live run to its record:** the script's sidecar holds `[parity]` `record = "<record_id>"` and `declaration = "<the .parity.bth.toml>"`. The declaration path is relative to the sidecar's folder; an absolute path is not accepted.
- **Label agreement:** `parity_kind = "bitwise"` asks for every label to be equal. A share of equal labels is `parity_kind = "approximate"` with `quality_metric = "exact_match_rate"`, `quality_budget = <share>`, `gained_quantity`, `gained_measurement` and `metric = { id = "exact_match_rate", impl = "bathos.parity.metrics:compare_bitwise" }`.

**Negative control (`G23`):** Every `[[use]]` requires negative-control evidence from a planted defect executed by an actor distinct from the `choose_metric` actor (`n_crashed == 0`). Record it before grading with `bth parity nc record <record_id> --use-id <id> --run-id <catalog run> --actor '{"kind":"agent","name":"<name>","session_id":"<id>"}' --ours-npz <defective port's outputs> --reference-npz <reference outputs> --compared-calls <records.json>`. The actor is a JSON object (a person is `{"kind":"person","name":"<name>"}`); evidence is required, and corpus uses pass `--per-input` instead.

A control counts only when all of these hold. The result lists each one that does not under `negative_control_problems`, with the reason.

- `--run-id` (and `--nc-run-id`, if given) is a completed, unarchived catalog run of this project.
- `--compared-calls` is a JSON array (or a file of it) of the records that produced the stored arrays. Make them with `from bathos.parity.compared_call import compared_call`: `with compared_call(side="ours") as cc: out = cc.call(port_fn, x)`, then dump `cc.records`. Side `ours` always; side `reference` too unless the reference is a sealed dump.
- Under a sealed reference the control's reference arrays must **always** equal the dump's members, also when a reference call is recorded. They are paired by name, one cell at a time. Read them with `from bathos.parity.sealed_dump import load_sealed_dump_arrays` (it takes a `ParityStore`). A derived reference needs the whole member plus a slice spec, or its own sealed dump.
- The port's arrays differ from the reference and from the port arrays that passed. A control recorded cell by cell (`cell_specs`) is compared with that cell; one that names no cell is compared with every passing cell of the use. So a defect that yields another cell's output (such as an ignored knob) has to be recorded cell by cell.
- No call raised, unless its exception or exit status is listed in the use's `rejects_with`, and `--per-input` is used only where the use is behavioural or declares per-input results.
- A call made under `bth run` is stamped with that run's id; a stamp naming another run is refused. A call without a stamp counts, and the report marks the control "not tied to a run".

To replace a control, record the new run the same way. That clears an `order unknown` on the current control; for every other `order unknown`, follow the printed reason (run it again, or declare a new record version).

Call records are written by the caller; they do not prove that the code ran. `session_id` and a `person` actor are likewise self-declared. A recorded control is never rewritten: to repair one, record it again from a new finished run. A result graded before this rule still verifies if its control counts under it.

**Which actors differ:** `.bth.toml` `[parity] same_agent_rule` = `session` (default: if only one agent has a `dispatch_id`, both need a `session_id` and the two must differ), `require_dispatch_id` (stricter) or `dispatch_only` (looser: that mixed pair counts as different). The grade records the rule, the report shows it, and `--verify` fails if the project's rule has changed since.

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

A claim also needs a result that still verifies: those three commands replay it as `grade --verify` does. After new evidence, a lost run or a bathos upgrade, grade again and register before you cite the record.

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
- **Audits and reports:** a report pins the audit the store held when it was built (`audit.audit_sha256`), or says `not computed`. A later audit does not change it: `report verify`, `export` and `import` use the pinned one, and refuse with `PINNED_AUDIT_MISSING` or `PINNED_AUDIT_EDITED` if it is gone or changed. `report verify` prints a `note:` when the store's current audit is another one and is not ok; report that line with the result.
- **Report file names:** without `--out`, `X.v2.parity.result.json` gives `X.v2.parity.report.json`; an unversioned result gives `<record_id>.parity.report.json`. A file that is the report of another result is not overwritten; name another with `--out`.
- Pass the **result JSON** (or `record_id`) as the positional target of `bth parity audit`, with `--report-path` for T0–T3 chain verification; passing a report file directly as target exits 2.
- Use `bth parity export report.parity.report.json --out bundle.tar --result-path result.parity.result.json --decl-path decl.parity.bth.toml --parity-store <store_dir> --catalog-dir <catalog_dir>` and `bth parity import bundle.tar --parity-store <store_dir>` for portable cross-host verification (`WP58`).
  - Bundles from separately graded projects need one import store each, or one shared grading store.
  - Import every record from one exporter store before registering any of them: a registration adds to this store's ledger, and a later bundle from that store is then refused. Import into a new store instead.
  - On an imported record, `grade --verify`, `report verify`, `report build` and `register` print `unrepeatable:` lines (`not_checked` in `--json`) for what they could not check: weights left out of the bundle, and withheld members. A pass with such a line did not cover them; say so when you cite it. `parity history` and the viz record page show the same. `bth claim validate` and `campaign attest-parity` do not.
  - The same line appears for a result (0.24.1rc1) whose grade did not record the sha256 of its negative-control files and ingest receipts. Later grades record them, and an edited file is refused by name. Then restore the file, or record the control again from a new finished run; grading again alone would accept the edit.
  - A store that imported with bathos 0.24.0 is not repaired by importing again: import into a new store.
  - Export carries the `parity-run` receipts (`portable_record.v1.1`; bathos 0.24.0 refuses such a bundle) and refuses when an evidence run is in neither the catalog nor a receipt. `bth parity sync` pulls the receipts too.
  - Import never writes a catalog. To grade or `--verify` again on the importing machine, also move the catalog runs the record cites (such as negative-control runs) with `bth bundle export <run_id> --include-outputs` and `bth bundle import` (a log-mode catalog). A catalog that is not in log mode, a new one included, is switched first, for every project that uses it: `bth migrate --to-log`, then `bth migrate --to-log --accept-residual <the sha it prints>`; add `--no-scheduler` to both without SLURM.
- Check `bth parity stale <record_id> --parity-store <store_dir> --catalog-dir <catalog_dir> --decl-path decl.parity.bth.toml --result-path result.parity.result.json` and `bth parity readiness <record_id> --bar preprint|submission --parity-store <store_dir> --catalog-dir <catalog_dir> --decl-path decl.parity.bth.toml --result-path result.parity.result.json --report-path report.parity.report.json` before citing a report. Readiness replays the result as `grade --verify` does (criterion C2).
- `bth parity regrade` compares with the registered result (with the newest report beside the declaration when that is its report, or when nothing is registered), and refuses changes without `--accept-changes --reason`. Its `diff=` text names what it compared with, or why it could not.

### 8. Run an independent subagent review (before citing)

After `report.parity.report.json` exists, for confirmatory, pre-publication, claim-backing, amended, custom-metric, discrepancy, attribution-arm, or clean-room records, dispatch a fresh read-only subagent on the final commit SHA with ONLY primary artifacts (`decl.parity.bth.toml`, `result.parity.result.json`, `report.parity.report.json`, `bth parity audit` output, and source diffs) — withholding authoring chat history and advocacy prose. Require an explicit `VERDICT: CLEAR` or `VERDICT: BLOCKED` citing exact `file:line` / `cell_id` evidence, record judgement-step actor/dispatch metadata via `bth judgement add`, and preserve any dissenting findings rather than averaging them out. See [references/parity-cleanroom-and-ledger.md](references/parity-cleanroom-and-ledger.md#independent-subagent-review-protocol-4142).

## Who graded a record

Grades from different bathos versions can differ, so read this line first. `bth parity grade`, the report (Markdown and HTML), `report show`, `parity history` (one line per report version when they differ), `parity import`, the viz pages and the badge (history JSON `badge.graded_by`, and hover text in the viz record list) say:

| Line | Meaning |
|------|---------|
| `graded by bathos 0.24.1` | A release graded it, or a build that looks like one: a local wheel or folder install without a commit. |
| `graded by bathos 0.24.1rc1 (commit abc1234, uncommitted changes)` | An editable or git install. The commit is bathos's own, not the code under test. |
| `…; report built by bathos 0.24.1` | The report was built by another bathos than the one that graded. |
| `…; base chain-a-v1 graded by bathos 0.24.0` | A chained record: who graded the base result, where this store can read it. |
| `graded by an unknown bathos version` | The result or report records no version. A record that was never graded has no line. |
| `run by parity-run 0.1.0` | A second line in the report, `parity import`, history and the viz pages: the standalone runner that produced the evidence. It did not grade. |

The result stores `grader_version`, plus `grader_build` for a build that is not a release. `--verify` keeps the stored build and computes none. An edit to it is refused once the result is registered; a result that is neither registered nor named by a report cannot be checked. A wheel or folder install that is not editable looks like a release and shows the version only. An imported record shows the exporter's grade version. Its imported result is replayed, by `--verify`, `report verify` and `register` too, with the runs and project the exporter's bundle states, as `parity import` did.

## Reading the headline

A passing result says what is missing beside the pass word. The stored clause value stays `PASSES`; the badge, report, history, claim messages, readiness and `bth parity grade` show:

| Headline | Meaning |
|---|---|
| `PASSES (PARTIAL: 2 not run)` | 2 required **cells** have no verdict because they never ran. A bare number means cells. |
| `PASSES (PARTIAL: 2 inputs not run)` | No run wrote a result for 2 inputs of a counted per-input cell. |
| `PASSES (PARTIAL: 1 not run in base chain-a-v1)` | A record further down the `chained_record` chain is partial; the name says which. |
| `PASSES (base chain-a-v1 coverage unknown: regrade)` | A chained record graded before 0.24.1 did not keep what its base missed. Regrade it. Where the base result cannot be read from this store the text says `restore its base result, then regrade`. |
| `PASSES (coverage unknown: regrade)` | A result of 0.24.0 or earlier that can be read two ways about which cells it counted, or the `as registered` side of any dual display graded before 0.24.1. Regrade it. |
| `PASSES (2 inputs refused by the port)` | A passing per-input use tolerated port refusals (`refused by one side` when a 0.24.0 result cannot say which). |
| `PASSES (1 input refused by both)` | Both sides refused it, as `rejects_with` declares: nothing was compared on it. |
| `PASSES (weaker gate stages than shipped: G01)` | The grade read a gate folder that lowers these gates below what bathos ships. |

In a dual display each side counts its own gaps: the `as registered` text names what the registered declaration's run missed, even where an amendment dropped those inputs or cells.

Only what the verdict counts is named: exploratory cells and cells below `badge_min_tier` are not, and waived or not-covered cells are not "not run". A partial record, or one whose coverage (its own or a base's) is unknown, does not satisfy a claim binding or readiness criterion C10. The `PARTIAL` verdict of `bathos-literature-parity` is a different thing (accepted deviations in a literature reproduction).

## Reference Guides (Load on Demand)

- **Adapter manifests (`cli`, `python_callable`, `http`), `inputs.json`, `judgements.jsonl`, and `self-attested ordering` rules** → `references/parity-runner-workflow.md`
- **Choosing a parity kind (6 kinds), metric (`Example` blocks only), or G23 negative control** → `references/parity-kinds-and-metrics.md`
- **Setting a tolerance basis (`decomposition_floor`, `published_precision`, `owner_stated`) or `[rng]` strategy (`C-RNG0`, `injected_stream`)** → `references/parity-tolerances-and-rng.md`
- **Splitting `[[component]]` seams (`C-NP`, first divergence), `[[waiver]]` rules, or `incompatibility` / `precision_amplification` classes** → `references/parity-components-waivers-incompat.md`
- **Choosing `confirmatory` vs `exploratory` mode or amending a parity record after results (routes V/P/R, `[holdout]`)** → `references/parity-modes-and-amendments.md`
- **Issuing clean-room evidence (`L1`, `L2-hook`, `L2-os`, the transcript search) or querying the metric-choice ledger (`bth parity metrics`)** → `references/parity-cleanroom-and-ledger.md`
