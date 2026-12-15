# Component Splitting, Waivers, and Incompatibility Classes

Reference for `[[component]]` (`G13`, `G17`), `[[waiver]]` (`G01`), and `incompatibility` / `precision_amplification` (`G10`) (Spec 261123 §3.4–3.5, §3.10).

## Component Splitting & First Divergence (`[[component]]`)

Declare hierarchical components with `id`, `parent` (`""` for root), `kind` (`system | model | module | layer | kernel | stage | function`), execution `order`, `seam`, and `reference_seam` (verifier-only in clean-room records).

1. **No inferred verdicts:** A composite parent's verdict is never inferred from its children, nor a child's from its parent. Every claimed component runs its own evidence cells.
2. **Consistency flags** per `(use_id, knob_setting, axis_value)`:
   - `masked_divergence` — a composite parent passes while a declared descendant fails.
   - `unlocated_divergence` — a composite parent fails while every declared child passes.
3. **First diverging component (`G17`):** Depth-first post-order walk by `order` (children before composite parent) on the same input, knob setting, and RNG stream; returns the first component in the slice with verdict `fail` under its declared kind (`not_defined` if no component carries cells of that use). **Admissibility (`G17`):** `first_divergence` is valid only after a passed localisation control (a perturbation planted at a known component is reported as that component).
4. **Nondegeneracy checks before comparison:** Each captured tensor is checked for expected shape, dtype, reference finiteness, and non-constancy. An all-zero or constant array (`numel > 1`) or scalar (`numel == 1`) constant across `n > 1` distinct inputs marks the cell `inconclusive` (`degenerate_capture`), unless `allow_constant = true` with a matching `expected_value` is declared. Two all-zero outputs must never pass parity.
5. **Capture without perturbation (`C-NP`, `G13`):**
   - Required on every `instrumented` record (`black_box` has root only).
   - Capture uses non-perturbing sinks (`xtrax` `Sink` / `jax.debug.callback` — never taps — or PyTorch `register_forward_hook` copying outputs and returning `None`).
   - Grader compares canonical digests of two capture-off runs against capture-on at the highest declared data tier: if capture-off twice is bitwise equal, capture-on must be bitwise equal; otherwise it must lie within the use's `[[tolerance]]` (`c_np_within_repro_floor`), else all component cells become `inconclusive` (`c_np_failed`).

## Waivers (`[[waiver]]` & G01)

Every `[[waiver]]` requires `cell_selector`, `reason_code`, `reason_text`, and `judgement_id` (`step = "waive_cell"`).

- **Allowed `reason_code` values:**
  - Partial/structural scope: `out_of_scope` (used when deliberately covering a subset of a system's components/knobs), `reference_unavailable`, `refused_by_design`, `not_exposed`.
  - Alias-map equivalence codes: `identical`, `semantic`, `divergence`, `exclusion`, `extension`, `io_only`, `device`, `checkpoint_derived`, `visualization`, `training_only`, `internal`, `no_op`, `duplicate`.
- **Gate G01 & accounting:** Reasonless or judgementless waivers fail validation (`G01`). Waived cells remain in the report's plan total, are excluded from the badge's required/passing denominators, and display `waived (k)`.
- **Refused knobs:** A `refused` knob with a proving test grades `waived` (`refused_by_design`, labelled `"refused by design"`); without a proving test it grades `not_covered` (never `pass`).
- **Post-results rule (strict):** A waiver added **after results exist** never clears `M` (§3.17.5); the registered result keeps the cell's measured verdict (`fail` / `not_run` / etc.).

## Incompatibility Classes & Fallback Uses (`G10`)

When a structural mismatch prevents meeting the primary parity kind, a `[[cell_plan]]` entry may declare `incompatibility = { class, evidence, fallback_use }` **before results** (`evidence` is a run ID or `file:line`; `fallback_use` is a full `[[use]]` of the fallback kind, optional only for `reference_defect`).

- **Closed classes:** `rng_scheme`, `float_precision`, `device_backend`, `operation_ordering`, `algorithm_substitution`, `convention`, `reference_defect` (must cite a `*.discrepancies.bth.toml` entry), or `other:<text>`.
- **Post-results prohibition:** Declaring an `incompatibility` fallback after results fails `G10`. A post-results change of `parity_kind` is a route-P amendment badged under the new kind with no fallback-from clause.
- **Badge & counting:** The cell is graded and badged under `fallback_use` (e.g. `DISTRIBUTIONAL (fallback from BITWISE: rng_scheme)` plus `incompatibility declared (k)`), and never counts toward the original kind.
- **`precision_amplification` (measurement-triggered fallback):** A `within_tolerance` use only may declare `precision_amplification = { fallback_use, max_useful_tolerance }` before results (`fallback_use` of kind `distributional` or `behavioural`; `max_useful_tolerance` is a dtype-keyed table such as `{ float32 = { atol = ..., rtol = ... } }`). Unlike unconditional `float_precision`, the grader measures `floor_atol` / `floor_rtol` on the reference `float32` vs `float64` arms: only if `max(floor_atol, eps_dtype) > max_atol` or `max(floor_rtol, eps_dtype) > max_rtol` does the cell switch to `fallback_use`. Requires a reference `float64` basis run meeting `G11`. Loosening `max_useful_tolerance` after results never clears `M`.
