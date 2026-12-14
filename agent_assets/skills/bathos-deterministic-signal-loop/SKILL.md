---
name: bathos-deterministic-signal-loop
description: Iterate, audit, and promote zero-parameter deterministic signals alongside an expensive neural or agentic oracle using bathos campaigns, sidecar [outcomes], catalog queries, blast-radius triage, postmortems, rigor gates, and trust-ledger graduation.
when_to_use: 'Triggers: deterministic signal loop, residual autopsy, zero-parameter signal, fast-path circuit, L1 re-crystallization, selective router, bug vs physics triage, oracle probing, bathos-deterministic-signal-loop.'
---
# bathos-deterministic-signal-loop

Build a fast, auditable, deterministic circuit alongside an expensive neural or agentic oracle by decoupling oracle caching from sub-minute, pre-registered residual-driven signal cycles tracked in `bathos`.

---

## Pre-Loop Setup: Campaign & Claim Framing

Before running signal iterations, anchor the effort in a campaign (see **bathos-campaigns**):

```bash
# Exploratory discovery first, or confirmation once candidate signals are frozen
bth campaign create "deterministic signal circuit" \
  --mode confirmation \
  --question "Which zero-parameter deterministic signals lift cross-regime accuracy over the oracle cache?" \
  --hypothesis "Cross-assay residual autopsies + convex L1 re-crystallization recover a generalizable fast path"
```

- For `confirmation` / `sequential` campaigns, scaffold, validate, and register a `*.claim.toml` **before** running confirmatory ablations (`bth claim scaffold <campaign-id>`, `bth claim validate`, `bth claim register`).
- Include at least one null/confound hypothesis (`H_null_misspec`, `H_confound_composition`) and, when `kill_condition_satisfiable_by_null = true`, a `positive_control = true` Union Gate clause backed by `[differential]` (see **bathos-rigor-gates**).
- If any baseline or reference oracle is a reimplemented published method, establish C2 parity first via **bathos-literature-parity** (`bth campaign attest-parity`) and declare `[port_provenance]` in the run sidecar.

---

## Core Loop (Phases 0–5)

### Phase 0 — Decoupled Caching & Multi-Regime Staging

1. **Cache the expensive oracle once** in a tracked `bth run` registering the cache artifact via `--output-paths` and sidecar `[outputs] roots = [...]`. Run `bth compact` and verify cache integrity with `bth query resolve-pin <run-id> <cache-path>` (`pin.fresh is True`) before downstream CPU cycles consume it (see **bathos-trust-ledger**).
2. **Stage orthogonal evaluation regimes** in one benchmark harness: at least **two orthogonal regimes plus a perturbation/noise stress regime** (e.g., high-throughput screening + synthetic noisy inputs + clean experimental reference) AND a cheap **compositional confound baseline** (e.g., raw token frequencies) to separate genuine structural/physical lift from shortcut calibration.
3. **Target-Distribution Profile Card:** Before choosing a loss, clipping cap, or router threshold, profile each evaluation regime's target distribution (mean, median, skewness, multimodality, physical ceiling, and assay dynamic range). Couple saturation caps strictly to assay geometry (never apply proteolysis dynamic-range caps to unbounded calorimetry) and align convex losses with the target tail structure.
4. **Free-Observable Audit:** Audit every physical or structural observable already present in the input payload (e.g., WT crystal side-chain heavy atoms, `HETATM` ligands/cofactors, and fold-class topology flags) before declaring a representation ceiling or upgrading to a heavier oracle.

### Phase 1 — Zero-Parameter Discipline & Clustered Bootstrap Ablation

1. **Pin every candidate signal** $s_k(x)$ to published constants or clean round scales (`0` fitted parameters) in a committed `<script>.bth.toml` sidecar **before** running:
   ```bash
   bth run --campaign-id <campaign-id> -- uv run --no-sync python3 scripts/experiments/signal_cycle.py --out outputs/cycle_k.json
   ```
2. **Enforce valid sidecar `[outcomes]` and `stage_name`:**
   - Set `stage_name = "ablation"` or `"validation"` once confirming a signal; never cite `stage_name = "spike"` to settle a finding (`SPIKE_TIER_CANNOT_SETTLE`).
   - Write the result payload to `$BTH_RESULTS_PATH` (as well as `--out`) and declare DuckDB SQL `[outcomes]` (`pass`, `marginal`, `fail`, with exactly one `is_residual = true`, using `AND` and `IS NULL` / `IS NOT NULL` rather than chained inequalities or `= NULL`):
     ```toml
     [experiment]
     hypothesis = "S_k improves cross-regime Spearman rho without double-counting earlier atoms"
     stage_name = "ablation"
     claim_discriminates = ["H_signal_lift", "H_null_misspec"]

     [outcomes.pass]
     condition = "delta_ci_low > 0.0 AND cumulative_delta >= 0.0"
     is_residual = false

     [outcomes.marginal]
     condition = "delta_ci_low <= 0.0 AND point_delta > 0.002"
     is_residual = false

     [outcomes.fail]
     condition = "point_delta <= 0.002 OR cumulative_delta < 0.0"
     is_residual = true

     [result_schema]
     point_delta = "float"
     delta_ci_low = "float"
     cumulative_delta = "float"
     ```
3. **Clustered bootstrap + targeted slices:** Test both individually (`Base + S_k`) and cumulatively (`Base + S_1 + ... + S_k`) using **entity-clustered paired bootstrap 95% CIs** plus targeted mechanistic slices. Never pool correlated items within an entity without clustering (see the unit-of-independence check in **bathos-rigor-gates**).
4. **Multi-Metric Distributional Reporting Contract:** Never gate on entity-mean alone; emit `mean`, `median`, `skew_gap` (`median - mean`), `p10`, `IQR`, `frac_inverted`, `pooled`, and `worst_k` entities in `$BTH_RESULTS_PATH`. A large `skew_gap` or high `frac_inverted` flags a localized OOD slice rather than global signal failure.

### Phase 2 — Cross-Dataset Standardized Residual Autopsy

Query the verified run records rather than relying on console text:

```bash
bth find --project <slug> --status complete
bth sql "SELECT id, outcome, exit_code, command FROM runs_current WHERE campaign_id = '<campaign-id>' ORDER BY timestamp"
```

Standardize residuals per entity (`z_pred - z_target`) and slice across four axes:
1. **Token / entity identity** (`wt` / `mut` or class biases).
2. **Context $\times$ entity strata** (local structure $\times$ token type, burial/stakes strata).
3. **Cross-assay sign-agreement filter (`*`):** Prioritize biases sharing the same sign across independent regimes; ignore single-dataset noise.
4. **Extreme disagreement outliers:** Surface entities where cheap deterministic physics strongly outperforms the oracle (or vice versa).

### Phase 3 — Bug-vs-Physics Triage ("Never Patch Around a Bug")

1. **Inspect extreme anomalies as bug hypotheses first** (padding, indexing, coordinate validity, chirality, label alignment).
2. **When an upstream bug is found:**
   - Fix the root cause in code/data.
   - Run `bth blast-radius assess` with the appropriate anchor (`--commit`, `--commit-range`, `--files`, `--instrument`, `--sidecar`, or `--input-artifact`) to durably mark contaminated runs as `affected` or `unverifiable` in `blast_radius_ledger` and propagate to campaigns/claims (see **bathos-blast-radius**):
     ```bash
     bth blast-radius assess --commit <fix-sha> --project <slug>
     bth query blast-status run <prior-run-id>
     ```
   - Refresh affected oracle caches under a new clean `bth run`, re-verify via `bth query resolve-pin`, and re-run the clean autopsy before tuning anything.
3. **Only after verifying clean inputs**, check whether the discrepancy generalizes as a global scaling law across strata (e.g., oracle log-odds temperature vs. physical signal strength).

### Phase 4 — 3-Second Cached Pre-Check

Before authoring a new module, unit test, or full sidecar, you may inspect cached arrays with a 5-line read-only snippet to kill obviously dead transforms in seconds. Per **using-bathos** ("Inline Python is for inspection, not findings"), **never cite numbers from inline Python** — any hypothesis that survives the sanity check moves immediately into a tracked script, committed `.bth.toml` sidecar, and `bth run`.

### Phase 5 — Individual + Cumulative Verdicts, Negative-Result Memory & Postmortems

1. **Enforce cumulative checks:** A signal that helps individually (`+S_k`) can hurt cumulatively if it double-counts an axis already amplified by earlier signals.
2. **Record `Keep`, `Refine`, or `Drop` verdicts** with the *mechanistic* reason every dropped signal failed so dead ends are never re-tested.
3. **Discharge failures and obligations via postmortems:** When a cycle lands outside `pass` (opening `outcome_failed` or `near_bound`) or closes a dead end, scaffold and validate a format-2 postmortem (see **bathos-campaigns** and **bathos-rigor-gates**):
   ```bash
   bth postmortem scaffold <run-id>
   # Fill [fork] (choice, reason, cited, follow_up_run_ids) and discharges = [...]
   bth postmortem validate <path-to-postmortem.toml>
   bth postmortem show <run-id>
   ```
4. **Watch trajectory triggers:** Check `bth stepback status <campaign-id>` and `bth stepback trigger <campaign-id>` so `repeated_marginal`, `near_bound`, or `metric_plateau` triggers prompt a genuine step-back review rather than threshold-creeping.

---

## Composable 3-Layer Deployment & Trust-Ledger Graduation

| Layer | Contents | Learned DOF? | Guarantee & Bathos Gate |
|---|---|---|---|
| **Layer 1: Physical Atoms** | Pure $s_k(x)$ driven by geometry, published scales, or invariants | **0** (unit-tested) | Monotonic sign convention; stamp invariance tests via `bth gate stamp <name> --result pass` + `[confounds.synthetic_recovery]` |
| **Layer 2: Sign-Constrained Combiner** | Non-negative ($w_k \ge 0$), L1-sparse linear/logistic fit over Layer 1 atoms, evaluated strictly cross-assay | **Compass only** $\rightarrow$ snap | L1 exposes double-counting (`w_k -> 0`); weights **re-crystallize** to clean rationals ($\sum w_k s_k$) |
| **Layer 3: Two-Way Selective Router** | Depth-2 deterministic gates + extreme-tail logistic fast path | **2–4 thresholds** | Supports both **(a) early-exit without the oracle** and **(b) bypassing the oracle** on flagged OOD/noisy regimes |

### Annealing vs. Convex Re-Crystallization
- **No annealing needed** when Layers 1–3 stay decoupled: non-negative L1 linear/logistic is strictly convex (solved globally via `L-BFGS-B` in milliseconds) and re-crystallizes via post-hoc consensus snapping.
- **Match loss to router task:** Prefer non-negative L1 **logistic regression on extreme decision tails** (or pure-atom NNLS) over raw L2 MSE on heterogeneous oracle logits, which can over-scale sparse atoms.
- **Use annealing only** if training an *end-to-end differentiable* joint gate + leaf mixture ($T: 1.0 \to 0.05$ plus a verified crispification-gap check).

### Flat-Basin Sensitivity & Prior-Anchored MAP Shrinkage (Layer 2)
- Audit zero-parameter weights with a `[0.5x..2.0x]` 1D sensitivity sweep (flat plateaus confirm robustness; sharp peaks mark sensitive couplings).
- When small-$N$ target-regime labels exist, prefer **Prior-Anchored MAP** ($w \ge 0$, penalty $\frac{\lambda}{2}\|w - w_{\text{phys}}\|_2^2$) over zero-centered or unconstrained regression so low-data regimes shrink gracefully to domain priors instead of collapsing to zero.

### 3-Priority Fail-Closed OOD Hierarchy (Layer 3)
Order deterministic routing strictly as:
1. **Hard forced escalation** (`priority = -1e9`, e.g., transmembrane $\beta$-barrel topology or near-`HETATM` active-site proximity).
2. **Mechanistic oracle-bypass** on known oracle failure strata.
3. **High-SNR tail fast-exit** where the deterministic circuit is strongly confident.

### Low-DOF Optimal Experiment Design (OED) & Audit Firewall
- Use **D-optimal Fisher OED** over the compact Layer-2 feature basis to prioritize informative oracle or experimental evaluations, and **entity-stratified discordant-pair OED** (`max_per_domain=1`) to discriminate competing signal versions with minimal budget.
- Maintain a strict **Audit Firewall**: separate active OED samples from a dedicated **uniform $\epsilon$-audit stream** (e.g., 5% uniform random) used for unbiased error estimation; never audit calibration on actively selected queries.

### Graduating the Distilled Fast Path
Once the distilled circuit / selective router passes cross-assay verification against the frozen oracle cache, graduate it through **bathos-trust-ledger**:
1. Run `bth compact` and verify `bth query resolve-pin <run-id> <artifact-path>` (`fresh == true`).
2. Scaffold, validate, and register an `oracle_match` (or `repro_floor`) attestation:
   ```bash
   bth attestation scaffold oracle_match --label fast-path-v1
   bth attestation validate .bth/attestations/fast-path-v1.attestation.bth.toml
   bth attestation register .bth/attestations/fast-path-v1.attestation.bth.toml --campaign-id <campaign-id>
   ```
3. Promote via `bathos.trust_ledger.graduate_product(...)` and verify `get_trust_state == "promoted"`.

---

## Stopping Criterion & Campaign Conclusion

Exit the zero-parameter discovery loop and escalate unresolved cases to an all-atom / frontier oracle when **both** hold:
1. Marginal zero-parameter lift across orthogonal panels drops below `~+0.002` (with 95% CI spanning zero on non-trivial slices), and
2. Autopsy residuals isolate a **representation ceiling** (e.g., coarse `C_beta` distance proxies cannot distinguish satisfied from unsatisfied buried H-bond networks without explicit side-chain geometry).

Conclude the campaign once all Union Gate clauses, `[review]` coverage entries, obligations, and step-back holds are settled:

```bash
bth campaign review <campaign-id>
bth campaign conclude <campaign-id> --outcome pass
# If concluding negative/falsified on a claim-bound campaign, supply --negative-check:
bth campaign conclude <campaign-id> --outcome no-go \
  --negative-check "ruled out across 3 orthogonal regimes; representation ceiling isolated"
```

---

## Detailed References & Related Skills
- [Worked Case Ledger: Picofold ΔΔG Cycles 0–9](./references/worked-ledger-picofold.md)
- [Oracle Activation Probing, Length-Invariant Distillation & WLC Blueprint](./references/oracle-probing-and-wlc.md)
- **using-bathos** — `bth run`, sidecar `[outcomes]`, `$BTH_RESULTS_PATH`, catalog SQL/find
- **bathos-campaigns** — `bth campaign create/review/conclude`, claim registration, Union Gate, `bth postmortem`
- **bathos-rigor-gates** — `[differential]` positive controls, `bth gate`, unit-of-independence, negative-check hedging, blind reviewer protocol
- **bathos-blast-radius** — `bth blast-radius assess` anchors, `blast_radius_ledger`, Invariant I2 propagation
- **bathos-trust-ledger** — `bth attestation`, `resolve_pin` (`fresh`), `graduate_product` ratchet
- **bathos-literature-parity** — 5-phase C2 parity protocol when reimplementing published baselines/oracles
