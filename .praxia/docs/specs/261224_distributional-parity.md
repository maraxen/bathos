---
title: Comparing noisy outputs of a port and its reference
description: Choose several distributional metrics with recorded reasons, count independent units honestly, and give one verdict without cherry-picking.
status: draft
task_id: 261223_s211_0241_release
date: '261224'
backlog_ids: '7437,7438,7439'
adversarial_review: ''
---
# Comparing noisy outputs of a port and its reference

**Status: draft for the owner. No code.** Covers debt 4477 and backlog 7437, 7438 and 7439. File references are to `src/bathos/parity/` at `16a4cd76` unless a path says otherwise.

## Summary

- Today's comparison looks only at averages and counts every array element as an independent sample.
- Agents choose from a baseline set of metrics and may add their own. Each metric gets its own ledger entry.
- Four rules stay hard: count real units, fix metrics and margins first, show everything declared, and say when the sample is too small. The rest is guidance.
- Every metric chosen as a gate must pass. Other metrics are shown but do not decide.
- 0.24.1 adds a warning and refuses stored masks. 0.24.2 brings the new method, in five slices.

## 1. What the code does today

**[V]** = verified by reading the line or by a throwaway probe. **[U]** = unverified. Probe numbers are left out on purpose: none has a registered run behind it.

| Finding | Tag |
|---|---|
| Built-in procedures bound only `mean(ours) - mean(ref)`. The same average with a much narrower spread passes. | [V] `metrics.py:615-750`; probe |
| All arrays both sides share are flattened and joined into one sample, so two different quantities in one cell are mixed. | [V] `grader_kinds.py:3187-3195`; probe |
| `independent_unit` is required free text. Only the schema and the amendment check read it. | [V] `schema.py:1918-1925`, `amendments_g26.py:655`; grep |
| With a few runs of many correlated residues, both false passes and false failures become common. | [V] probe on simulated data |
| **A stored mask is counted as data.** `mask` and `*_mask` arrays are allowed, never applied, and joined to the sample. A large mask turned a clear failure into a pass. | [V] `grader_kinds.py:998`, `:3187`; probe |
| The built-in `association` kind has the same faults: `pairing_unit` is never used, and a mask raised the correlation from near zero to a pass. | [V] `schema.py:1865`; grep; probe |
| The value called `mde` is half the interval width. It is not a minimum detectable effect. | [V] `grader_kinds.py:3998-4009` |
| At the same `alpha`, `ci_within_margin` uses a 1-α interval and `tost` uses 1-2α, so the first is stricter. | [V] cisternal checkout, `numpy_backend.py:951-1042`, `stats_backend.py:33-150` |
| The report's cell table prints only `max_abs_diff`. A distributional cell shows a dash instead of its estimate, interval and sample size. | [V] `report.py:2920-2935` |
| The metric ledger's threshold column never reads `delta`, so the margin is not recorded there. | [V] `metric_ledger.py:214-251` |

No distributional record turned up in `~/.bth`, the paper project or the porting project. I searched only TOML, JSON and JSONL files, so packed stores could still hold some. [U]

### What we can reuse

| Mechanism | Fit |
|---|---|
| One metric per `[[use]]` | Registration writes one metric-ledger entry per use. Judgements and negative controls are also per use. [V] `metric_ledger.py:382`, `grader_core.py:228`, `grader_kinds.py:5110` |
| Declared metrics (#4109) | A project supplies a metric as a package entry point (`bathos.parity_metrics`) or as a file pinned by hash, without changing bathos. [V] `schema.py:640`, `grader_kinds.py:2907` |
| Pass rule for declared metrics | Any value whose interval lies within `±delta` passes, so a log ratio of spreads or a distance already fits. [V] `grader_kinds.py:3884-3892` |
| `pooling_layout = "stack_axis0"` | Keeps runs separate on the first axis, for declared metrics whose arrays have equal shapes. [V] `grader_kinds.py:2841-2882` |
| `choose_metric` judgement | Already requires a rationale, at least one alternative with the reason it was set aside, and `wrong_if`. [V] `judgement.py:83-88`, `:578` |
| `[[check]]` with `kind = "metric"` | Can only weaken a result: a failed check turns `pass` into `contested`. [V] `supplementary.py:920-955` |
| `secondary` on a use | Appears in the skill's example, but no code reads it. [V] grep |

Elsewhere in `~/projects`:

- **cisternal-core** does all the current statistics for bathos, so new shared statistics belong there. [V] `metrics.py:1-6`
- **aminx-ensemble** has a bootstrap over independent units (`metrics/bootstrap.py:27`) and a binned two-sample test (`metrics/twosample.py:65`). Use the design, not the code: its resampling is a Python loop. [V]
- **colliculix** has a paired bootstrap (`metrics.py:128`). **xtrax** has a detectable-difference function (`testing/lanes.py:504`), but it needs JAX. [V]
- **naurmalade's `md-analysis` skill** sets the unit rules for molecular dynamics. We follow it. [V]

## 2. Baseline metrics

A **unit** is one independent repeat, such as a run or a build. With many values per unit, first reduce each unit to one number (its mean, log spread or quantile), then compare those numbers.

| Metric | Detects | Misses | Choose it when | Set it aside when |
|---|---|---|---|---|
| **Location:** difference of means, or of medians | A shifted average | Any change in spread, shape or tails | Almost always | The average has no meaning, e.g. two separate modes |
| **Spread within a unit:** difference in mean log SD | Each run fluctuating too little or too much | Differences between runs; shape | Samplers, simulations | A unit holds one value |
| **Spread between units:** log ratio of SDs across units | Runs agreeing too well or too badly | Shape; what happens inside a run | Users rely on the error bars, or seeds are the product | There are few units |
| **Whole distribution:** energy distance, or 1-D Wasserstein | Shifts, spread and shape together | What kind of change it was; rare tails | Shape matters, or several modes are possible | One number answers the question |
| **Tails:** difference in a high or low quantile, or in the rate beyond a cutoff | Rare large errors | The middle | Decisions use extremes, e.g. top-ranked designs | There are too few units to see the tail |
| **Pairing:** mean and SD of paired differences (limits of agreement), or concordance | Errors on individual inputs that averages hide | Faults common to both sides | Both sides share the input and the noise, or the noise is averaged out per input | Seeds do not correspond across the two sides |

Two warnings:

- **A plain correlation does not show agreement.** It ignores a constant shift or a change of scale (Bland and Altman 1986). Use paired differences or concordance.
- **The same seed number is not shared noise.** Two frameworks turn one seed into different random numbers. Pair by seed only if the same random stream was injected.

### Assumptions, cost and sample size

Unit counts are per side, for about 80% power when the port is truly identical, with 5% one-sided error. They are arithmetic from normal approximations, not simulation results. Slice 1 checks them.

| Metric | Main assumptions | Rough units needed | Cost |
|---|---|---|---|
| Location | Units independent; unit means roughly normal, or many units. Angles need circular statistics | 18 for a margin of 1 between-unit SD; 69 for 0.5 SD | Trivial |
| Spread within a unit | Each unit long enough to estimate its own spread | As for location, using the SD of the log spreads | Trivial |
| Spread between units | Roughly normal unit values; very sensitive to outliers | 19 for a 2-fold ratio; 54 for 1.5-fold; 173 for 1.25-fold | Trivial |
| Whole distribution | The scale of each variable is chosen sensibly | No simple formula; simulate from the probe | Grows with the square of the sample; resampling multiplies it |
| Tails | Enough units beyond the cutoff | For the 95th percentile of normal data, about 4.5 times location | Trivial |
| Pairing | Pairs are real, and are themselves the units | 9 pairs for a margin of 1 SD of the paired difference | Trivial |

Matching the spread between runs is expensive, so say so before someone plans five seeds. Distances cannot be negative and tend to rise when resampled. Always read them beside the reference compared with itself (section 5).

Declared metrics run on one thread for at most 30 seconds and can return only single values. [V] `grader_kinds.py:2978-3024`, `:553-562`. Large distance calculations need subsampling by unit or a built-in version.

### Where metrics live, and how a project adds one

1. **Baseline metrics** become built-ins, computed in cisternal-core and named in `bathos.parity.metrics`.
2. **A project's own metric** uses the existing entry point or pinned file.
3. **New, simpler contract:** the project writes a function that takes values grouped by unit and returns one number. Bathos resamples the units and builds the interval, so the project cannot miscount them by accident.
4. **A metric may still return its own interval,** as today. Bathos then repeats the rows inside each unit and runs it again. If the interval narrows clearly, the metric is counting rows, and the report says so.

## 3. One ledger entry per metric

Reuse the `choose_metric` judgement. Each metric used, deciding or not, gets one:

| Question | Where it goes |
|---|---|
| Why this metric? | `rationale` (exists) |
| What can it not see? | `blind_spots` (**new, optional on read**). Sidecars already use this name. [V] `src/bathos/sidecar.py:854` |
| What was set aside, and why? | `alternatives` (exists) |
| What would show the choice was wrong? | `wrong_if` (exists) |

The judgement record refuses unknown fields, so `blind_spots` needs a small change there. [V] `judgement.py:578-583`. Until then, write "Cannot see: ..." in the rationale. New distributional declarations will need it. Old judgements stay readable.

Example, for a sampler:

> **Choice:** log ratio of within-run spread. **Why:** users draw confidence bands from one run. **Cannot see:** two modes with the same overall spread. **Set aside:** energy distance, because a failure would not say what to fix; it is shown without deciding. **Wrong if:** histograms show a second mode that this metric passes.

**The margin gets its own entry**, using the existing `set_tolerance` step. It holds the value, the rule that produced it, the probe run, the alternatives, who decided, and what they had already seen. This is the cutoff ledger backlog 7438 asks for. The metric ledger must also start recording `delta`.

**Two gaps to close.** A use has one `judgement_id`, taken by the metric choice, so the margin's entry needs its own reference on the use. Entries in `secondary` get no required judgement and no ledger row today, because both work per use. Both must be extended.

**After the results,** `record_metric_outcome` can already mark a choice as wrong or amended. [V] `metric_ledger.py:533`. Later agents then see which choices held up.

## 4. The hard rules

They exist only to keep the result honest.

### Rule 1: the independent unit is really used

The unit must travel with the data. Three ways to carry it:

| Option | For | Against |
|---|---|---|
| One run is one unit | No new data; works for existing runs | Costly when one run draws 100 seeds |
| A label array stored with the outputs | Covered by the same hash; any number of units per run | Label types must be allowed for this one array |
| A field in the evidence manifest | Keeps arrays clean | Can drift from the array order |

**Recommended:** a reserved `unit_id` array. If it is missing, one run counts as one unit, and the report says so. Masks and labels never enter the sample. Exact copies of a unit count once, with a warning.

Bathos cannot prove that units are truly independent. The report states the unit in words so that a reader can object.

### Rule 2: metrics and margins are fixed before the results

The anchored declaration already does this. A metric added later may be shown, marked "added after the results", or used as a `[[check]]`, which can only weaken the verdict. It can never rescue one.

### Rule 3: everything declared or recorded is shown

That includes failures, metrics that could not be computed, and late additions. Bathos cannot show a metric that someone tried privately and did not record. The report says this too.

### Rule 4: a sample that is too small is called descriptive

- **Before the run:** from the probe's spread and the planned units, compute the smallest margin the study could confirm with 80% power. If that is wider than the declared margin, the metric is **descriptive only**: shown, but not able to pass.
- **After the run:** show the smallest confirmable margin again, using the real spread. It explains an inconclusive result. It does not cancel a pass that met the rules.
- **No probe:** the metric can still be graded, but the report says "sample size was not planned".
- Replace today's `mde` with this value under a new name.

## 5. The reference's own noise, and margins

**Run the reference against itself first,** on inputs kept apart from the graded ones. This answers three questions:

1. How much does each metric vary between two sets of reference runs? That is the yardstick.
2. How many units are needed?
3. Does each metric catch a planted defect of the size that matters?

**A margin can come from two places:**

| Source | Strength | Danger |
|---|---|---|
| **The use:** the largest difference that would not change a decision | Means something to the user | May be impossible to test with the units available |
| **The noise:** a stated fraction of the reference's between-unit SD | Always available | A very noisy reference earns a very loose margin |

**Recommended:** the use sets the margin. The noise shows whether that margin can be tested. If nobody can state a use-based margin, a noise-based one is allowed, with its own judgement entry and the label "margin set from the reference's noise".

Three safeguards:

- Take the margin from the SD between units, never from the width of the probe's interval. Otherwise a smaller probe would earn a looser margin.
- If a use-based limit exists, noise never raises the margin above it. The draft `creating-benchmarks` skill has the same rule for exact comparisons (campaign branch, `SKILL.md:53-55`). [V]
- If the reference's noise exceeds the use-based margin, say so. The reference itself may be unfit for that use.

**For distances,** a raw margin means little to a reader. Translate it: "this margin equals the distance caused by shifting the reference by 0.3 kcal/mol". Also show the reference-against-itself distance at the same number of units.

## 6. From several metrics to one verdict

| Option | Good | Bad |
|---|---|---|
| **A. Every deciding metric must pass** | No cherry-picking. No correction for false passes: if any true difference exceeds its margin, that metric must also wrongly pass | More deciding metrics mean more inconclusive results |
| B. Any one may pass, with a correction | Easy to pass | Wrong question: a port with the wrong spread passes on its average |
| C. One main metric, the rest shown | Simple, strong | One blind spot decides everything |
| D. One whole-distribution test | A single number | Hard to explain; weak for tails; margin hard to justify |
| E. An agent weighs all results | Flexible | Not repeatable; invites hindsight |

**Recommended: A, with few deciding metrics.** Statisticians call this an intersection-union test (Berger and Hsu 1996).

- **Pass:** every deciding metric's interval lies inside its margin.
- **Fail:** at least one lies wholly outside.
- **Inconclusive:** anything else, including a deciding metric that is descriptive only.

How it handles the two worries:

- **Cherry-picking:** the deciding set is fixed first, and all of it must pass.
- **False alarms:** a failure needs the whole interval outside the margin, which is rare for a port that is truly within it. The real cost is inconclusive results, so plan units for the whole set, not one metric at a time.

Judgement goes into choosing the deciding set. Start with location and one spread metric. Add a tail, whole-distribution or pairing metric only if the use depends on it. Show the rest.

**In the declaration:** each deciding metric is one `[[use]]`. Shown-only metrics go in `secondary`, which must start to work.

**Most of A exists already.** Within one parity kind, any failed cell makes the result FAILS, and any inconclusive cell makes it INCONCLUSIVE. [V] `axes.py:100-124`, `:233-275`. The `strictness` setting does not weaken this, because the grader never reads it. [V] grep. Two gaps remain:

- A metric that was **never run** leaves the result at PASSES, with only "partial" coverage beside it. [V] `axes.py:275-292`
- Results are grouped **by kind**. A failed `association` metric does not stop the distributional line from saying PASSES. [V] `axes.py:250-256`

So slice 2 adds one rule: deciding uses that share a component and quantity form a group, and the group passes only if every one ran and passed.

**The existing Holm setting** corrects across the cells of one use, not across metrics. [V] `grader_kinds.py:4096-4200`. It still matters if someone quotes single cells as separate claims.

**Limit:** a `fallback_use` holds one use, so it cannot carry several metrics. A stochastic port should declare its distributional uses directly.

## 7. What the reader sees

Per quantity, one plain sentence and then a table. The numbers below are invented.

> **Radius of gyration: inconclusive.** The averages match. The port's runs vary less than the reference's, and there are too few runs to say whether that is within the margin.
> Unit: one run with its own seed. 20 runs of the port, 20 of the reference. Seeds are not shared.

| Question | Port | Reference | Difference (interval) | Margin | Reference against itself | Result |
|---|---|---|---|---|---|---|
| Same average? | 16.2 Å | 16.0 Å | 0.2 (-0.5 to 0.9) | ±2, from the use | 0.3 | Pass |
| Same spread between runs? | 0.9 Å | 1.3 Å | 0.69 times (0.47 to 1.02) | 0.5 to 2 times, from the use | 1.1 times | Inconclusive |
| Same shape? | | | distance 0.08 | none | 0.05 | Shown only |

Below the table:

- **Why these metrics:** one line each, with a link to the ledger entry and its blind spot.
- **What was not checked:** for example, "rare unfolded states were not tested".
- **Smallest margin this study could confirm,** per metric.
- **Both distributions drawn together,** one mark per unit. Never colour alone. Plugins return only single values, so the report draws this from the stored evidence.

**Described deviations (7437)** sit in their own table: input class; covered, refused or changed; size; what it means for a user; who accepted it and when; evidence run. A metric outside its margin links to its row. Accepting a deviation never turns a failure into a pass.

**Ungated measurements (7439)** appear in the same metric table as "shown only". They are never hidden because they look bad. If one looks much worse than the reference against itself, the summary says so and the verdict stays unchanged.

## 8. Skill text (outline) and worked examples

Add a reference page to `porting-with-parity`, linked from stage 4, and correct the kinds table in `parity-report`.

1. What will the output be used for? Which difference would change a decision?
2. What is one independent unit? Test: if I had twice as many of these, would I really know more?
3. Is any noise shared? If unsure, assume not.
4. Run the reference against itself. Look at the plots before choosing.
5. Choose the deciding set. For each candidate, ask what a broken port could do and still pass it.
6. Write the ledger entry for each metric and margin.
7. Plant one defect per deciding metric: a shift for location, a rescaled spread for spread. The existing rule already requires a control per use, run by a different agent.
8. Check the sample size. If it is too small, add units, narrow the question, or call it descriptive.
9. Declare, run, and report everything.

It also carries the section 2 tables and a warning: "no significant difference" is not evidence of a match.

### Example 1: a stochastic sampler

- **Unit:** one run with its own seed. Draws within a run are correlated.
- **Decides:** location of the main observable; spread within a run.
- **Shown:** energy distance, a tail quantile, acceptance rate, spread between runs.
- **Not paired,** unless the same random stream is injected into both sides.
- **Control:** a port with the temperature slightly wrong. The average may survive; the spread should not.

### Example 2: a noisy regressor

- **The unit depends on the claim.** For "the port matches on inputs like these", the unit is the input: average the seeds within each input first. For "the port matches on this one input", the unit is the seed.
- **Decides:** mean and SD of paired differences across inputs, and the paired difference in log seed-to-seed SD. Averaging the seeds hides a wrong noise level, so the last one is needed.
- **Shown:** concordance, worst inputs. Compare the paired SD with the reference against itself after the same averaging.
- **If the claim covers only the averaged prediction,** seed spread need not decide, but list it under "not checked".
- **Related inputs** count as one unit, for example proteins from one family.

### Example 3: molecular dynamics observables

- **Unit:** the build (starting structure and placement), or the run if there is one run per build. Never the frame, the residue or the atom.
- **Follow `naurmalade:md-analysis`:** pool frames and seeds within a build. Seeds are not the sample size for a t-test or TOST. Disagreement between seeds is not a finding.
- **Pair by build** when both sides start from the same builds, and test by flipping signs across builds. With four pairs the smallest possible one-sided p-value is 1/16, so fewer than five pairs can only be descriptive at 5%.
- **Decides:** location of the main observable per build, and its log spread within a build. Without the second, a port with wrong fluctuations passes. **Shown:** per-residue profiles, distribution overlap.
- **Run a positive control** with a known added effect before writing "no difference". Do not call pooled data an equilibrium distribution.

## 9. What to ship

### 0.24.1: a warning and one refusal

**The warning.** The report already prints "Cannot establish" lines from the result, in Markdown and HTML. [V] `report.py:2835-2841`, `:3549-3563`. At grade time, add one line per distributional use and keep any lines from a standalone run (`grader.py:6589-6598`). Print the same text after `bth parity grade`.

Built-in procedures:

> `<use_id>`: this result compares averages only. It does not show that the port and the reference have the same spread, shape or extremes. It treated all `<n_ours>` and `<n_ref>` stored values as independent. The declared unit, "`<independent_unit>`", was not used. If one unit supplied several values, the interval is probably too narrow, and a pass or a fail may be wrong.

Declared metrics:

> `<use_id>`: this result comes from the project's own metric, `<metric_id>`. Bathos did not check that the metric counts "`<independent_unit>`" as the independent unit. See the metric's ledger entry for what it cannot detect.

Do not change the badge text or always print a new line when rendering. The readiness check re-renders old reports and compares them with the stored Markdown, so old reports would look stale. [V] `readiness.py:1086-1106`

**The refusal.** If a cell graded by a built-in distributional or association metric stores a mask, return `inconclusive`:

> `<cell_id>` stores a mask (`<key>`). Built-in metrics do not apply masks and would count it as data. Remove masked values before storing, or use a declared metric with `mask_key`.

This can change a verdict, so it follows the patch-release rule in backlog 7424: list affected records and regrade them.

**Advice until 0.24.2:** store one value per run and one quantity per cell. Declare spread as a second use with a pinned metric.

### 0.24.2: five slices

| Slice | Contents | Done when |
|---|---|---|
| **1. Units** | `unit_id`, reduction to units, copies, masks, descriptive-only rule | A registered simulation shows false passes at or below the stated rate at the margin, with clustered data and few units. It also checks the table in section 2 |
| **2. Metrics** | Baseline set in cisternal-core; the group rule from section 6; unit-resampled intervals; the one-number contract; repeated-rows check | Each metric catches its own planted defect, and its documented blind spot is shown by a test |
| **3. Ledgers** | `blind_spots`; margin entries; `delta` in the metric ledger; working `secondary`; probe link; a warning at declare time when a margin has no probe | Every metric in a test record has an entry, including shown-only ones |
| **4. Report** | Section 7, with the tables for 7437 and 7439 | A reader new to the record can state the unit, what was checked and what was not |
| **5. Skill** | Section 8 | A cold-start agent handles the three examples and catches a planted wrong-spread port |

Slice 1 comes first because every other number depends on it. It also sets how few units resampling can handle. Studies of clustered data report trouble with roughly five to thirty groups (Cameron et al. 2008), so use t-based or sign-flip intervals at small counts unless the simulation supports resampling.

Slice 2 needs a cisternal-core release first.

### Existing records

- They keep their result and the bathos version that graded them. Nothing is regraded silently.
- A regrade under 0.24.2 treats each run as one unit when labels are missing. A record with one run per side becomes descriptive only. That is a real change of verdict, so publish the list of affected records.
- **Raise the declaration schema's minor version.** Unknown fields on a use are accepted silently today [V, probe with a missing-field control], so an older bathos would ignore the unit rules. It already refuses to regrade a newer minor version. [V] `schema.py:378-389`, `grader.py:6973-6981`

## 10. References

Checked against PubMed or the publisher's listing. I read abstracts or search summaries, not full papers.

- Schuirmann 1987, *J Pharmacokinet Biopharm* 15:657-680. Two one-sided tests. According to PubMed, [DOI](https://doi.org/10.1007/BF01068419).
- Bland and Altman 1986, *Lancet* 1:307-310. Limits of agreement; why correlation misleads. PubMed 2868172, [DOI](https://doi.org/10.1016/S0140-6736(86)90837-8).
- Lin 1989, *Biometrics* 45:255-268. Concordance correlation. PubMed 2720055, which lists no DOI.
- Lazic 2010, *BMC Neurosci* 11:5. Counting non-independent values as independent. According to PubMed, [DOI](https://doi.org/10.1186/1471-2202-11-5).
- Berger and Hsu 1996, *Statistical Science* 11:283-319. [DOI](https://doi.org/10.1214/ss/1032280304).
- Székely and Rizzo 2013, *J Stat Plan Inference* 143:1249-1272. Energy distance. [DOI](https://doi.org/10.1016/j.jspi.2013.03.018).
- Cameron, Gelbach and Miller 2008, *Rev Econ Stat* 90:414-427. Inference with few clusters. DOI not checked.

The sample-size formulas and the rise of distances under resampling are textbook knowledge that I did not check against a source. [U]

## 11. Questions for the owner

1. **How do several metrics give one verdict?**
   - **(Recommended)** Every deciding metric must pass; the others are shown.
   - One main metric decides; the others are shown.
   - One whole-distribution test decides.
2. **May a margin come only from the reference's noise?**
   - **(Recommended)** Yes, if no use-based margin exists, with a ledger entry and a visible label.
   - No. Without a use-based margin the result is descriptive only.
   - Yes, freely.
3. **What if unit labels are missing?**
   - **(Recommended)** Count each run as one unit and say so. Honest, but some old records will become descriptive only.
   - Refuse to grade until labels are added.
   - Keep today's counting, with the warning.
4. **Should 0.24.1 also refuse stored masks?**
   - **(Recommended)** Yes. It is a small change, and a mask can turn a failure into a pass today.
   - Only warn, and refuse in 0.24.2.
