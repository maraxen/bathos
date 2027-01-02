# Parity Kinds, Metric Choice, and Negative Controls

Reference for `[[use]]` declarations in `*.parity.bth.toml` (Spec 261123 §3.4, §3.6, §10.1–10.2).

## The Six Parity Kinds (Closed)

Every `[[use]]` declares one closed `parity_kind` (and therefore every cell referencing that use):

| Kind | What it asserts | Mechanical grader evidence |
|---|---|---|
| `bitwise` | Outputs identical byte for byte, same dtype and shape | Full-precision capture on both sides; unsigned-byte equality (`+0` and `-0` differ; NaN payloads compared as bytes); device class recorded |
| `within_tolerance` | Elementwise `abs(a - b) <= atol + rtol * abs(b)` where `b` is reference | `[[tolerance]]` entry for each output dtype with `atol`, `rtol`, and a valid `basis` whose evidence run exists |
| `distributional` | Stochastic outputs are equivalent as distributions within a declared margin | Margin `delta`, independent unit, closed procedure `ci_within_margin` (default NumPy bootstrap) or `tost` (`bathos[stats]`), `alpha`, `n` per side, `multiplicity` |
| `behavioural` | Same decisions: rankings, selections, classifications, accept/reject | Declared decision function (code sha) distinct from any statistic, run by grader on both sides' arrays; decision metric + threshold; `n` of decisions |
| `association` | Paired outputs associated at or above a declared threshold | Statistic (`pearson`, `spearman`, `kendall`, or registered plugin) with impl sha; pairing unit (masks/padding excluded); `min_n >= 3`; interval method; `threshold`; `multiplicity` |
| `approximate` | Deliberately different within a declared trade-off budget | Quality metric + budget, and gained quantity (speed, memory, cost) + measurement; both measured |

### Grading & Kind Rules

- **Built-in elementwise grading:** For `bitwise` and `within_tolerance`, the grader always grades with its built-in elementwise comparison over stored arrays (which is also the gating metric for G23). A `[[use]]`'s `metric` gates only the other four kinds.
- **Three-way verdicts for `distributional`:** `pass` when the equivalence interval lies wholly inside `[-delta, +delta]`; `fail` when wholly outside; `inconclusive` when it straddles the margin or MDE exceeds `delta` without lying wholly outside. Non-rejection of a difference test (`t_test`, `null_difference`) is forbidden.
- **Shape and number type:** each output needs the reference's shape. For `association`, `behavioural`, `distributional` and `approximate`, another shape fails the cell with `shape_mismatch`, whatever the metric says; for `distributional`, the number of samples (first axis) may differ. If a port returns another shape on purpose, name the output in the use: `shape_exceptions = [{ output = "scores", reason = "..." }]`. The result then says so. An elementwise comparison takes no exception: bring the output into the reference's shape inside the recorded call. Another number type (such as float32 for float64) passes if the metric accepts it, with a line under "cannot establish"; elementwise comparisons fail it.
- **Stored masks (built-in metrics):** built-in `distributional` and `association` metrics do not apply masks. A cell that stores an array named like a mask (`mask`, `masks`, `mask_1`, `x_mask`, `pad.mask`, in any case) or the use's `mask_key` for one of them is `inconclusive`, never `pass` or `fail`, because the mask would be counted as data. Remove masked values before storing, or use a declared metric with `mask_key`. An array that is not a mask needs another name.
- **What a `distributional` result covers:** the built-in procedures compare averages only and treat every stored value as independent; `independent_unit` is recorded, not applied. Each such result says so under "Cannot establish". A declared metric gets a line saying Bathos did not check how it counts that unit.
- **Three-way verdicts for `association`:** `pass` when interval lower bound `>= threshold`; `fail` when upper bound `< threshold`; `inconclusive` otherwise (or `statistic_undefined` when `< min_n`, zero variance, or all-tied ranks). A correlation or rank statistic **must** declare `association` (`G10`) — correlation measures association, not agreement, and can never badge `BEHAVIOURAL` or `WITHIN-TOLERANCE`.
- **Multiplicity (`holm` vs `none`):** Required on `distributional`, `association`, and `behavioural` corpus uses with `threshold < 1.0`, with a `judgement_id`. Applies across the record's cells of that use via `bathos.parity.grader_kinds.apply_holm_multiplicity_to_cells`. With `holm`, every graded cell of the use counts, also one that failed, crashed or has a flag; only cells that were not run, not covered or waived do not. So a cell that went wrong never makes the test easier for the others.
- **Non-float evidence (strings, `bool`, `int64`):** Only `bitwise` and `behavioural` apply. Declaring `within_tolerance`, `distributional`, `association`, or `approximate` on identifiers, flags, or `int64` counts fails `G10`. The exception is `approximate` with `quality_metric = "exact_match_rate"` or `"agreement_rate"`, which grades the share of equal labels.
- **Rejections vs crashes:** Outcomes listed in `rejects_with` before results (exception names or exit codes) count as rejections; any unlisted exception, signal, or timeout is `crashed` and never agrees (even with a crash on the other side). Both sides rejecting agrees (rejection reasons are not compared), and the headline names it (`refused by both`); when no counted cell of a use compared an output, its refusal-only cells are `inconclusive`. Without a list (or with an empty one) every `rejected` input counts as `crashed`, whoever wrote the status. An exception is listed by its class name or full name, never by a base class.
- **A recorded call that raised never disappears:** in every kind of use, a raise on either side that is not an agreed rejection fails the cell, whatever the other calls returned, and the result names the exception and the input. See "Disclosing a refusal".
- **Corpus cells (`pooling_rule = "per_input"`):** Allowed only for `bitwise`, `within_tolerance`, and `behavioural`. Declares `corpus_sha256` (sorted unique 64-hex input digests stored before results) and `min_n >= 1`; per-use corpus lists must be pairwise disjoint. `bitwise` and `within_tolerance` require every input to agree (`threshold = 1.0`). `behavioural` may declare `threshold` in `(0, 1]` with `interval = "clopper_pearson"` when `< 1.0` (badge shows `tolerated failing inputs (f of T)`).
- **Partial order ("never report weaker as stronger"):** The grader applies **one** implication only: `bitwise => within_tolerance`. All other pairs are non-implications. If evidence fails the declared kind (or a `bitwise` capture lacks full precision), the cell fails with `kind_shortfall` (`G10`).

## Metric Choice & Recorded Judgements

Each `[[use]]` is a recorded judgement (`step = "choose_metric"`), never an unjudged default or lookup table:
- Required fields on `[[use]]`: `id`, `purpose`, `output_type`, `quantity`, `parity_kind`, `metric`, `negative_control`, `judgement_id`, and `precedent` (`followed` non-empty or `departure_reason` non-empty, `G18`).
- Required fields on the `choose_metric` judgement (`bth judgement add`): `id`, `step`, `subject`, `choice`, `rationale` (non-empty, non-scaffold), `alternatives` (`>= 1` rejected option with `why_set_aside`), `wrong_if` (falsifying observation, non-scaffold), `actor`, and `created_at` (`trace` is optional and defaults to `{}`).

### Example: Candidate-Ranking Use (`association`)

<!-- example:start -->
```toml
[[use]]
id = "rank-designs"
purpose = "Rank candidate sequences per backbone to select the top 10 for synthesis"
output_type = "scores"
quantity = "Per-candidate scalar score vector within one backbone"
parity_kind = "association"
metric = { id = "spearman_rho", impl = "bathos.parity.metrics:spearman@builtin", direction = "higher_is_better" }
pairing_unit = "items"
min_n = 20
interval = "bootstrap_percentile_95"
threshold = { value = 0.98, basis = "Owner-stated: top-10 overlap >= 95% when rho >= 0.98" }
multiplicity = "holm"
negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::swap_score_heads@deadbeef", expect = "fail" }
secondary = [{ id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }]
judgement_id = "jdg_1122334455667788"
precedent = { followed = ["seed_lin_ccc_1989"], departure_reason = "Monotone rank agreement only; scale shift invariant" }
```
<!-- example:end -->

### Example: Deterministic Kernel Check (`within_tolerance`)

<!-- example:start -->
```toml
[[use]]
id = "kernel-logits"
purpose = "Verify forward logit tensor numerical match against reference kernel"
output_type = "logits"
quantity = "Dense float32 logit tensor"
parity_kind = "within_tolerance"
metric = { id = "within_tolerance", impl = "bathos.parity.metrics:within_tolerance@builtin" }
negative_control = { kind = "mutant", impl = "tests/parity/mutants.py::drop_layer_norm@deadbeef", expect = "fail" }
judgement_id = "jdg_2233445566778899"
precedent = { followed = ["seed_bland_altman_1986"], departure_reason = "" }
```
<!-- example:end -->

## Disclosing a refusal: the port refuses, the original does not

A port may refuse, on purpose, an input the original answers. Disclose it; do not drop the input or the call.

1. Give the refused inputs **their own cell** in `[[cell_plan]]`, with `discrepancy_id` naming the entry below. The other cells keep the inputs both sides answer.
2. Before any result, register a `[[discrepancy]]` with `kind = "policy_difference"`, `we_follow = "neither"`, a `reason`, a `format_citation` (a source, version, section and sha256, or `none_found = true` with `searched`), a `reproduction_run_id`, an `our_test_run_id` (a run with a recorded actor or session, without which the cell gets `deviation_unevidenced`), `normal_cell_ids` (a passing cell) and a `judgement_id` (`resolve_discrepancy`, by someone other than the test runner). Late registration fails the cell.
3. In the script, call both sides through `compared_call` on the same input and keep the port's raised record. `write_cell_evidence` still needs a port array for the cell: store a marker of the output's shape (for integer labels, all `-1`). Nothing compares it.
4. The cell is graded `declared_deviation`, and the clause reads `PASSES EXCEPT DECLARED DEVIATIONS (n)`, never plain `PASSES`. The report names the exception and the input.

**Raise your own exception class for a deliberate refusal** (for example `class UnsupportedInput(ValueError)`). Two `ValueError`s cannot be told apart, so a bug would read as your policy. The grader accepts whichever exception was recorded: a reviewer reads the reason against the named exception.

**When a recorded raise fails an honest cell.** After a passing error such as a full disk, record a new run and supersede the old one: `bth supersede add run OLD run NEW "reason"`. A refusal counts as agreed only when both sides got the same input (same digest) and the reference is not sealed: call both through wrappers that take the same arrays, and leave out inputs that a sealed reference does not hold.

In a `per_input` cell, an input stated as rejected with a listed exception instead counts as a failing input against `threshold`, and the result says "the port refused N of T inputs that the reference answered".

## Negative Controls for Uses (G23)

Every `[[use]]` — including any `fallback_use` — must declare a `negative_control` proving the metric and evidence pipeline actually fire when broken:

- **Planted defect in code path:** The defect sits inside the implementation's executed code path and runs through the **same** evidence script/pipeline, not a toy mock.
- **Actor separation (G23):** The negative-control run must be executed by an actor **different from** the `choose_metric` judgement's actor.
- **Recorded run (G23):** The control must cite a completed run of this project and carry the `compared_call` records that produced its arrays; under a sealed reference its reference arrays must equal the dump's members. Call records are written by the caller; they do not prove that the code ran. Full list: the **parity-report** skill, section 5.
- **Which actors differ (G23):** set by `[parity] same_agent_rule` (default `session`).
- **Clean detection (`n_crashed == 0`):** The mutant run must fail the cell's gating metric without crashing (no NaN, Inf, shape mismatch, or unhandled exception counted as detection).
- **Ledger feedback:** A passing G23 negative control populates the metric-choice ledger's `discriminated` field (`WP15`).
- **Behavioural uses:** Name a concrete decision function (e.g. top-k selection by score) and verify that the planted defect flips the decisions below threshold.
