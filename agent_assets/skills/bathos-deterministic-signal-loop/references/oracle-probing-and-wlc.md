# Oracle Activation Probing, Length-Invariant Distillation & WLC Blueprint

Architectural reference for distilling symbolic/deterministic folding rules and variable-length operators from Pairformer trunks (AF3 / Boltz / Protenix) under Bathos tracking (`bth run`, `[differential]`, `bth gate`, and `oracle_match` attestations).

---

## 1. Where to Probe (Pairformer Trunk, Not Diffusion)
- **Skip the Diffusion module:** Continuous $SE(3)$ coordinate denoising and side-chain packing belong to deterministic Distance Geometry + rotamer packability.
- **Probe fixed-dimension Pairformer activations (`single` $s_i^{(\ell)} \in \mathbb{R}^{c_s}$, `pair` $z_{ij}^{(\ell)} \in \mathbb{R}^{c_z}$):** Channels $(c_s, c_z)$ stay constant regardless of chain length $L$, and triangle updates/attention act directly as constraint propagators.
- **Cache trunk activations under `bth run --output-paths`** and verify with `bth compact` + `bth query resolve-pin` so downstream probe regressions share one immutable activation cache.
- **2-Step Concept-to-Rule Bridge:**
  1. **Counterfactual concept probes:** Run salient contrast pairs (1-residue $\beta$-register shifts, loop indels, core-breaking point mutants, metamorphic pairs like RfaH or GA98/GB98, full vs. ablated MSA) and fit sparse linear SVM or L1-logistic probes on $z_{ij}^{(\ell)}$ (or $\Delta z_{ij}^{(\ell)}$) across trunk checkpoints ($\ell \in \{4, 16, 32, 48\}$) to recover concept directions $v_c$ ("Pairformer logit lens"). Pair salient counterfactuals with `[differential]` positive-control checks in `.bth.toml` (**bathos-rigor-gates**).
  2. **Deterministic regression & causal patching:** Regress $v_c^\top z_{ij}^{(\ell)}$ back onto purely deterministic Layer-1 predicates (via Layer-2 non-negative L1 models), and verify causality by ablating/patching $v_c$ at block $\ell$ during inference so memorized homologue bystanders are discarded.

---

## 2. Solving Variable Length $L$ (5 Mechanisms)

1. **Relative Pair & Multi-Scale Node Predicates:** Sliding-window filter banks ($w \in \{5, 7, 11\}$) + relative pair features ($\log|i-j|$, diagonal $\pm 2$ complementarity, intervening Pro/Gly breakers, APC-MI) allow one fixed-dim probe to run identically on any $L$. Stamp unit-tested invariants with `bth gate stamp <gate-name> --result pass` (**bathos-rigor-gates**).
2. **Segment-Level Lifting ($S \ll L$):** Pool $z_{ij}^{(\ell)}$ over typed SS segment pairs $(A, B)$ — anti-diagonal max (antiparallel $\beta$), main-diagonal max (parallel $\beta$ / coiled-coil), block max (helix packing) — absorbing loop indels cleanly.
3. **Distilling the Update Operator (Unrolled 2–3 Step Message Passing):**
   - *Step 0:* Early-block local scorer ($p_{ij}^{(0)}$ distilled from $z_{ij}^{(4)}$).
   - *Step 1:* Deterministic length-invariant propagation (diagonal register conv, sparse top-$K$ triangle closure, $\beta$ H-bond valency caps).
   - *Step 2:* Late-block refined scorer over `[pair_features, Step-1 outputs]` (distilled from $z_{ij}^{(32..48)}$).
4. **Heterogeneous Anchor-Conditioned Worm-Like Chain (WLC) + Sparse 3-Body Correction (Sub-$O(L^3)$ Alternative):**
   - *Heterogeneous WLC prior ($O(L)$ prefix scan):* Segment-dependent persistence length $\ell_p(k)$ (loops $4\text{–}8\text{ Å}$, helices/strands $\gg 30\text{ Å}$) gives closed-form bending stiffness and Jacobson–Stockmayer loop-closure entropy ($\sim \frac{3}{2} k_B T \ln L_{\text{eff}}$).
   - *Anchor-conditioned cooperative zipping ($O(L \cdot |\mathcal{A}|)$):* Pinning sparse high-confidence anchors $\mathcal{A}$ shrinks effective contour distance for nearby pairs via Sherman–Morrison updates on Gaussian effective resistance $R_{\text{eff}}(i, j) = (\Gamma^+)_{ii} + (\Gamma^+)_{jj} - 2(\Gamma^+)_{ij}$.
   - *Sparse 3D correction ($O(S^3)$ segments or $O(L K^2)$ anchors):* Corrects excluded volume/crowding, 3D chirality ($\beta\alpha\beta$ right-handedness, non-crossing strands), and same-side vs. opposite-side rigid-body 3-body orientation, checked downstream by DG + side-chain packing.
5. **Length-Normalized Abstention & Domain Partitioning:** Gate abstention via algebraic connectivity (Fiedler $\lambda_2$) / per-segment rigidity rather than raw contact count, and partition $L > 200$ chains into rigid communities for conditioned AF3 linker handoff.

---

## 3. Minimal Kill-Test (20–30 Exemplars, $L = 40\text{–}250$)
1. **Cross-length transfer:** Fit a fixed-dim probe on $z_{ij}^{(\ell)}$ from $L < 100$ chains and test frozen on $L > 180$ (declared in sidecar `[outcomes]` with domain-clustered bootstrap CIs).
2. **Trunk explanatory frontier:** Track $R^2$ / AUROC of deterministic pair + diagonal-register + WLC + sparse closure features predicting $v_c^\top z_{ij}^{(\ell)}$ across $\ell = 4, 16, 32, 48$ to pinpoint the exact block where deterministic reasoning saturates. When graduating distilled operators, attest against the frozen oracle output via `bth attestation scaffold oracle_match` (**bathos-trust-ledger**).
