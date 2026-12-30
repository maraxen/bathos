---
name: bathos-literature-parity
description: Validating a reimplemented baseline against a published method before trusting it as a claim-tier confound control
when_to_use: "Triggers: literature parity, reimplemented baseline, parity.bth.toml, reference_parity, blind reconstruction, adversarial refutation."
---
# bathos-literature-parity

When you reimplement a method from a published paper — especially one that publishes no reference code — the reimplementation can silently diverge from the described method, confounding any downstream comparison (`[confounds.reference_parity]` in claim-tier language, see **bathos-campaigns**). A unit test cannot catch this: the reimplemented method runs, passes internal checks, and produces plausible numbers. This skill documents bathos's structured validation protocol.

## When to use literature-parity validation

**Use this workflow when:**
- Your project reimplements a method from a peer-reviewed publication
- The original paper publishes no reference code (or the code diverges significantly from the paper text)
- The reimplementation will be compared against the published results or other baselines
- You need to flag the `[confounds.reference_parity]` confound as *controlled* for downstream claim-tier gates

**Outcome:** A graded parity run with verdict PARITY (faithfully reimplemented), PARTIAL (controlled deviations documented), or FAIL (significant discrepancies). The verdict controls whether the F2 conclude-gate, F3 submit-gate, and F4 binding-gate allow downstream campaigns to proceed.

## The 5-phase protocol

The protocol is **operator-driven** (you orchestrate the agents) and **blind-first** (reconstructors see only the paper text, not your code or prior summaries). The steps are:

**Phase 1: Blind reconstruction (N independent agents, default N=3)**
- Each agent independently reconstructs the method from the paper **only**
- Reconstruction follows diverse lenses: mathematical formulation, algorithmic detail, experimental protocol
- Agents record ambiguities they encounter rather than guessing
- No cross-talk; agents do not see each other's work or your code

**Phase 2: Reconcile**
- Compare the N reconstructions; flag disagreements (likely indicating paper ambiguity or misreads)
- Map each reconstructed clause onto your actual code with a verdict (MATCH / DEVIATION / MISSING / AMBIGUOUS)
- Produce a checklist of code-to-paper correspondences

**Phase 3: Adversarial refutation (M independent attacks, default M=3)**
- Each attacker assumes a defect and tries to prove it using different evidence channels
- Channels: statistical correctness, hyperparameter fidelity, algorithmic structure
- Each attacker must state its assumption upfront (honesty-tax); default to "deviation" if evidence is inconclusive
- Goal: find or rule out mechanism-nullifying defects that unit tests missed

**Phase 4: Adjudicate**
- Confirm findings by ≥2-vote or hard evidence (runnable invariant tests you write)
- Rank severity: does this deviation affect the method's core behavior?
- Recommend fixes (code changes to restore parity, or documented deviations)

**Phase 5: Graded verdict**
- Compute grade from evidence: PARITY (all clear), PARTIAL (controlled deviations), FAIL (significant discrepancies)
- Produce an executable **invariant-test spec** — synthetic ground-truth tests that lock in the verdict
  (see AC-15 / AC-20: the tests are registered in the run's `output_paths` and checksummed via SHA; drift is detectable via `bth check`)
- Write a reproduce-the-protocol plan (how to restore your implementation to parity if needed)
- Populate `[confounds.reference_parity]` block for the next campaign

Phase templates (orchestrator-facing agent prompts) are bundled with this skill in `assets/` (`01_reconstruct.md` through `05_verdict.md`).

## Configuration: `parity.bth.toml` vs `<script-stem>.bth.toml`

Two distinct TOML files participate in literature parity:

1. **`parity.bth.toml`** (C2 protocol manifest for `parity_validate()`): declares `paper_pdf`, `impl_paths`, lenses, and hypotheses. A starter is bundled at `assets/parity.bth.toml.template`.
2. **`<script-stem>.bth.toml`** (per-script `bth run` sidecar): declares outcomes, `result_schema`, and optional **`[parity.regime]`** on *both* literature-parity scripts and downstream production experiment scripts. `[parity.regime]` stays independent of `[parity] record` — declaring `[parity.regime]` alone does not trigger Ring 1 capability gates.

### Regime-scoped parity (`[parity.regime]`)

A parity run that passed only on single-chain, designable-only, or unconstrained decoding cannot silently attest a multichain, full-sequence, or fixed-order production campaign. Declare `[parity.regime]` in `<script-stem>.bth.toml` (for both parity and production scripts) and/or `[confounds.reference_parity.regime]` in `claim.bth.toml`:

```toml
[parity.regime]
multichain = true                  # bool axes: multichain, ligand_context, side_chain_context
scored_scope = "all"               # closed enum: "all" (subsumes designable_only) | "designable_only"
decoding_order = "explicit"        # "fixed"/"deterministic" -> "explicit"; "unconstrained"/"random" -> "arbitrary"; "all"/"any" covers all
device = "gpu"                     # "cuda"/"cuda:0"/"rocm" -> "gpu"; specific tags ("h200", "l40s") stay distinct
```

Compatibility is **fail-closed**:
- Missing `[parity.regime]` or an omitted active axis on the attested parity run fails with `scope-differs` when production declares active constraints.
- `bth campaign attest-parity` (F4), `bth claim validate --campaign-id <id>`, `bth campaign conclude` (F2), and `bth sprint-audit` Signal 13 all enforce regime compatibility (downgrading confirmation/sequential campaigns to `confounded` on mismatch).

### `parity.bth.toml` structure

Create a `parity.bth.toml` sidecar alongside the relevant script. A starter is bundled at `assets/parity.bth.toml.template`. Example structure:

```toml
[parity]
paper_pdf              = "path/to/paper.pdf"          # Source of truth (required)
impl_paths             = [
  "src/myproject/method.py",
  "src/myproject/baseline.py"
]                                                      # Your implementation files (required)
reference_code         = null                          # Optional: if the paper published code, path to it
citation_note          = "arXiv:1234.5678 describes the method in §3.2–3.4"
recon_lenses           = [
  "math",
  "algo",
  "protocol"
]                                                      # Default if omitted; customize for your paper
attack_lenses          = [
  "stats",
  "hyper",
  "struct"
]                                                      # Default if omitted
hypotheses             = [
  "core mechanism (coevolution reshuffle) is implemented faithfully",
  "metric readout captures the intended signal"
]                                                      # Your upfront hypotheses about what could go wrong
equivalence_bound      = 0.05                          # Tolerance for numeric equivalence (if applicable)
N                      = 3                             # Number of reconstructors (default 3)
M                      = 3                             # Number of refutation attackers (default 3)
```

**Required fields:** `paper_pdf`, `impl_paths`
**Optional fields (with sensible defaults):** `recon_lenses`, `attack_lenses`, `equivalence_bound`, `N`, `M`, `hypotheses`, `citation_note`, `reference_code`

An executable example of driving `parity_validate()` is bundled at `assets/example_parity_validate.py`.

## Orchestrator-owned re-derivation lock (Constraint 1)

**This is critical and skill-enforced only in v1** (no code-enforced gate):

> After the agents' phases complete, **you (the orchestrator) must independently re-derive the decisive findings using runnable tests.** Never trust an agent's assertion "parity is established"; run your own synthetic-ground-truth invariant tests to confirm.

In practice: if Phase 3 or 4 identifies a potential defect (e.g., "the method is invariant to coevolution signal"), write a `tests/test_<method>_invariants.py` that explicitly tests that claim and run it to failure and success.

**Why this matters:** The Zeinaty 2026 case in `asr` caught a mechanism-nullifying bug via this discipline: the paper's metric readout was mathematically invariant to the core mechanism (it contributed exactly zero to the reported result). Three sprints of unit tests missed this; an invariant-test specification locked in by orchestrator re-derivation found it immediately.

**When the baseline runs against a live or sealed reference in a parity record,** read "Showing that the port ran its own code", "A live reference" and "Input shapes" in **porting-with-parity** (`references/declaring-a-port.md`): what to record so that the cell can pass.

## Integration with claim-tier gates

Once a parity run completes successfully:

1. **Scaffold the confound block** — `bth claim scaffold` (see **bathos-campaigns**) emits a
   `[confounds.reference_parity]` block with reference_paper/reference_metric/reference_value/
   equivalence_bound and an empty `parity_run_id = ""` placeholder. Fill in the metadata fields
   by hand; leave `parity_run_id` empty.
2. **Bind the run — never hand-edit `parity_run_id`** — `bth campaign attest-parity
   <campaign-id> <parity-run-id>` (MCP: `claim_attest_parity`, gate F4). It validates the run is a
   real passing parity run and that its `[parity.regime]` covers `[confounds.reference_parity.regime]`
   plus all active campaign production runs (failing with `regime mismatch (scope-differs)` otherwise),
   then atomically replaces the literal `parity_run_id = ""` placeholder
   and re-anchors the claim's recorded SHA. It works by text-replacing that exact empty string —
   if you fill it in by hand first there is nothing left to bind, and the command refuses with
   "parity_run_id already set or TOML format mismatch."
   A parity *record* (`parity_record = "<id>@<sha12>"`) is refused by the same gate while any required cell is `not_run`: the graded result shows `partial (N not run)`. Run the missing cells, grade and register again (see **parity-report**, step 6).
3. **At campaign conclude** (F2 gate) — the Union Gate reads the parity run's verdict and regime compatibility:
   - PARITY or PARTIAL and `[parity.regime]` compatible → confound marked controlled (`regime_status = "compatible"` or `"not_declared"`); campaign proceeds
   - FAIL, missing/hidden run, SHA drift, or regime `scope-differs` → confound uncontrolled (`regime_status = "scope-differs"` on mismatch); confirmation/sequential campaign downgrades to `confounded`
4. **At campaign submit** (F3 gate) — a reproduction sidecar can declare a prerequisite parity run
   by *script stem*, not run ID — any future passing `literature_parity` run whose command
   contains this stem satisfies the gate:
   ```toml
   [reproduction]
   requires_parity_stem = "parity_validate"  # hard-blocks validation/production if unmet
   ```
5. **Port provenance & clean-room checks (`#2314`, WP22)** — **Parity proves behaviour, never independence.** Sidecars for ported implementations declare top-level `[port_provenance]` (`upstream`, `relationship`, `revision`, UK-spelled `licence`, optional `licence_sha256`, `waiver_reason`, `read_upstream_source`), which is persisted in `Run.metadata`, echoed by `bth cite`, and checked against `[confounds.reference_parity]` in `bth claim validate` / `bth campaign attest-parity`. Python modules with `__provenance__` or port-origin cues must be covered by `[provenance]` in `*.parity.bth.toml` (or `[port_provenance]`) and pass `bth lint` (`PRTY-005`). Clean-room parity declarations keep verifier-only fields in a SHA-256-referenced verifier-only TOML (`bth parity declare --verifier-toml`) with append-only `spec_sha256`.

## Evidence channels and evidence severity

Literature-parity relies on multiple evidence channels working together:

- **C1 (reconstruction parity):** N independent agents converge on the same interpretation of the paper (agreement = higher confidence)
- **C4 (adversarial severity):** M attackers try diverse refutation strategies; if all fail or find only minor deviations, confidence increases
- **D2 (evidence channels):** reconstruction via math, algorithm, protocol; refutation via stats, hyperparameter, structure
- **E1 (reproduction rung):** R0 = text parity only; R1 = numeric equivalence; R2–R4 = partial/full reproducibility with published code
- **D3 (manifest-declared mode):** your `parity.bth.toml` declares whether Mode A (code-published) or Mode B (text-only) applies

## Grading: the cap-lattice ceiling table

The final verdict (PARITY / PARTIAL / FAIL) is **computed automatically** from evidence using a cap-lattice (no human adjudication):

- **Invariant-test failure** → FAIL (no override)
- **Clause-parity % below threshold** → caps to PARTIAL
- **Adversarial survival** — all refutations failed or found only minor issues → boosts toward PARITY
- **Ambiguity load (load-bearing)** — unresolved paper ambiguities in core mechanism → caps to PARTIAL
- **Reproduction rung R2 or worse** (partial reproducibility, missing systems) → caps to PARTIAL

The compute-grade function returns the minimum across all applicable ceilings.

## Related

- **`assets/`** — phase-orchestration prompts (`01_reconstruct.md` through `05_verdict.md`), `parity.bth.toml.template`, and `example_parity_validate.py`
- **bathos-campaigns** — claim-tier `[confounds.reference_parity]` integration, Union Gate
- **AC-16–AC-22** (epic-level acceptance criteria): all parity-related gates and integration points
- **Signal 13** (`bth sprint-audit`): flags a confirmation campaign citing a published-method baseline with uncontrolled `reference_parity`
