+++
id = "PRTY-001"
title = "Full-sequence scoring requires full-support teacher-forced parity under explicit decoding order"
severity = "warning"
applies_when = "has_parity = true"
source_check = "check_parity_full_support_regime"
tags = ["parity", "regime", "teacher-forcing", "decoding-order"]
see_also = ["PRTY-002", "PRTY-003"]
+++

When a model evaluates full-sequence negative log-likelihood (NLL) or fixed-boundary
conditioning, parity established only on designable positions (`scored_scope = "designable_only"`)
or only via marginal/sampling statistics (`KL`/`JSD` of sampled sequences) does **not** establish
parity for full-sequence scoring.

Fixed-site and boundary tokens still participate in the autoregressive factorization
$\log p(s_i \mid s_{<i}, X)$ under a specific decoding order. A reimplementation can match
designable-only marginals or sample distributions while diverging on fixed-site likelihoods,
conditioning masks, or autoregressive token ordering.

**What to do.**

1. Verify deterministic **teacher-forced** $\log p(s_i \mid s_{<i}, X)$ across **all** positions
   (both fixed and designable), not only designable subsets or sampled rollouts.
2. Pin `[parity.regime]` on both the parity run and production sidecars (and `[confounds.reference_parity.regime]`
   in the claim) with `scored_scope = "all"` and an explicit `decoding_order = "explicit"` (or `"fixed"` / `"deterministic"`).
3. Treat designable-only or sampling-only checks as insufficient for full-sequence NLL parity.
