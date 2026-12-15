# Record Modes, One Clock, and Amendments After Results

Reference for `[parity].mode`, `prior_runs`, `[amendment]`, `M`, and clearing routes V/P/R (`G03`, `G26`, Spec 261123 §3.17).

## One Clock (`results_seen`)

- `[parity].prior_runs` is **required** (may be `[]`). It honestly lists runs on the same implementation and reference executed before the record's first declaration; adding to `prior_runs` later is free.
- **Results exist** (`results_seen = true`) as soon as **any** evidence or pilot run citing the record (`[parity] record = "..."`) has **started**, OR `prior_runs` is non-empty. `results_seen` is always derived by the tool, never hand-declared.

## Record Modes (`confirmatory` vs `exploratory`)

`[parity].mode` is required with no default:

- **`confirmatory`:** Every planned cell counts (`G03` ordering and `G05` anchoring enforced). A `cell_plan` flag `exploratory = true` excludes a cell only if present in the registered declaration.
- **`exploratory`:** Amends freely with `M` empty. Badge begins `EXPLORATORY ·`. Cannot back a paper claim (`C3`), a bathos claim, or a claim-bound campaign (`WP51`).
- **Promoting exploratory to confirmatory:** Changing `mode` from `exploratory` to `confirmatory` after results judges every difference from the registered declaration. Instead, supersede the exploratory record with a fresh `confirmatory` record anchored before any new runs.

## Registered Declaration, Dual Display, and `M`

- **Registered declaration:** The latest declaration version anchored in the ledger before results exist (inherited across `supersedes`; `None` if `prior_runs` was non-empty at first declaration).
- **Badge registration axis:**
  - `REGISTERED` — graded declaration matches registered declaration (or only tightened).
  - `RETROSPECTIVE` — no registered declaration, graded on unchanged first declaration (or standard values).
  - `AMENDED` — judged criteria changed after results (or non-standard first-declaration criteria when retrospective). Triggers dual display alongside the graded result (`as registered: <clauses>` or `as first declared: <clauses>`).

### Criteria vs Free Tightening

- **Judged criteria:** tolerances and `floor_multiple`; thresholds and numeric acceptance parameters (including in `fallback_use` or `max_useful_tolerance`); `metric`, decision function, and `parity_kind`; `cell_plan` (cells, tier, pairing, pooling, `exploratory` flag, `precision_amplification`, `corpus_sha256`, `min_n`, `interval`); `badge_min_tier`, waivers, deviations; `registry_id`, `pool_critical`, `drift_status_max_age_days`; reference sources and revisions.
- **Tightening is free:** smaller tolerances/deltas, stricter thresholds, more cells, higher tiers/`badge_min_tier`, fewer waivers, more `pool_critical` keys, or shorter drift age do not enter `M` (though tightening cannot remove an entry already in `M`).
- **Declaration `[amendment]` vs judgement record:** In `confirmatory` mode after results (or whenever `phase != "pre_results"`), `[amendment]` in `*.parity.bth.toml` requires `reason`, `judgement_id`, and `derived_from_observation` (plus optional `phase = "post_results" | "pre_results"`; `exploratory` or `phase = "pre_results"` requires `reason` with optional `judgement_id`/`derived_from_observation`). The full `observed`, `evidence[]` (`observation_id` + `bears_on`), `why_original_wrong`, and `alternatives` live in the `amend` judgement record. Write amendments via `bth parity amend`.

## Clearing Routes After Results (V / P / R)

Every judged entry enters `M` and leaves **only** when its own clearing route completes:

| Judged change | Route | Clearing requirements & badge qualifier |
|---|---|---|
| Numeric parameter (`tolerance`, `threshold`, `floor_multiple`, `pool_critical`, drift age) | **V** | Value matches a declared reference-only procedure recomputed by the grader (`decomposition_floor` via `sealed_dump.v1` with f32+f64 arms started after the entry, or `reference_repro_floor` between two independent reference runs on registered inputs). Held-out inputs never clear route V. Badge: `amended, re-derived from reference (k)`. |
| Deviation, metric, decision function, or `parity_kind` | **P** | **Independent evidence + held-out confirmation:** (1) `bears_on` binds an observation from a **reference-only run** (loaded-files list present, zero files matching implementation revision hashes, zero inputs from implementation outputs, observation not `refuted`); AND (2) held-out inputs from an **anchored `[holdout]` pool** (unused in any prior run, `>= 2` inputs per cell or `>= 1` for `bitwise`, tagged `confirmation_of = <entry_id>`) are run after the entry, graded on the union of registered + held-out inputs (separate confirmation cell for corpus cells), and the reference-only run reproduces on held-out inputs. Badge: `amended, confirmed on held-out inputs (k)`. |
| Uncontrolled reference revision (`upstream_live` commit/release, regenerated `sealed_dump` at new `upstream_commit`, external `reference_implementation` commit, upstream weights) | **R** | Every in-scope cell is re-run on evidence started **after** the revision change under unchanged criteria. Does not cover dumps re-rolled at the same `upstream_commit`, `own_prior_version`, or owned reference repos. Badge: `amended, re-run under unchanged criteria (k)`. |
| Waiver added; cell removed or de-counted (lower tier, `exploratory = true`, lower `badge_min_tier`); loosening `max_useful_tolerance` | **—** | **Never clears:** remains in `M` permanently (`amendments after results (k)`). |

- **Late deviations (`G26`):** A `declared_deviation` counts only if its discrepancy entry was anchored before results or its route-P clearing is complete; otherwise the cell fails with `deviation_declared_after_results`.
