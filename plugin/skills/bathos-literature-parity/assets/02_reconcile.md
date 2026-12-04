# Phase 2: Reconcile

**Role**: Compare reconstructions and map them to the actual code.

**Instructions for the orchestrator and reconciliation agent:**

1. **Step 0 — Pre-encoder feature tensor diff (`PRTY-002`, lesson #805)**:
   - Before comparing downstream encoder/decoder activations or sampling KL/JSD, align and diff pre-encoder input and feature tensors (`E`, `V`, `E_idx`, coordinates, chain/residue masks) on identical inputs.
   - Isolates graph/featurization divergences (chain offsets, ligand context, residue masking, tie-breaking) from model-layer differences immediately.

2. **Gather the N reconstructions** from Phase 1.

3. **Compare reconstructions clause by clause**:
   - Where they agree → note it (agreement increases confidence)
   - Where they disagree → the disagreement likely flags a paper ambiguity or a misread
   - Document each disagreement with the source (which reconstruction(s) diverged and why)

4. **Map each reconstructed clause to your actual code** (including full-support & boundary alignment):
   - Read the implementation files specified in `parity.bth.toml`
   - For each reconstructed element (function, loop, hyperparameter choice), find its code equivalent
   - **Full-support teacher-forced alignment (`PRTY-001`)**: when full-sequence NLL or fixed-boundary conditioning applies, verify deterministic teacher-forced $\log p(s_i \mid s_{<i}, X)$ over **all** positions (fixed + designable) under explicit decoding order — never substitute designable-only or sampling-only checks.
   - **Full-construct boundary alignment (`PRTY-003`, lesson #778)**: for assembled sequence/cloning deliverables, verify the full construct domain (fixed flanking codons, linkers, Golden Gate overhangs + designed interior), not interior windows alone.
   - Record the `[parity.regime]` axes (`multichain`, `scored_scope`, `decoding_order`, `device`) actually covered.
   - Assign a verdict: MATCH / DEVIATION / MISSING / AMBIGUOUS
     - **MATCH**: code implements the reconstructed element faithfully
     - **DEVIATION**: code differs intentionally or unintentionally (note the difference)
     - **MISSING**: reconstruction expects something not in the code (e.g., an ablation)
     - **AMBIGUOUS**: paper + reconstruction are unclear; code implements one interpretation

5. **Output format**: A clause checklist with columns:
   - Reconstructed element (with source: which lens, which reconstruction)
   - Code location (file:line or function name)
   - Verdict (MATCH / DEVIATION / MISSING / AMBIGUOUS)
   - Notes (discrepancy details if applicable)

6. **Severity note**: A MISSING or AMBIGUOUS verdict for a *core* mechanism (not a hyperparameter) should be flagged for Phase 3 adversarial refutation.
