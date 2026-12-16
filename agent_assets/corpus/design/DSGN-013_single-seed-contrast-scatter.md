+++
id = "DSGN-013"
title = "Comparative and stochastic sidecars require multi-seed or cited dispersion"
severity = "error"
source_check = "check_single_seed_contrast_scatter"
tags = ["design", "statistics", "seeds", "scatter"]
see_also = ["DSGN-007", "DSGN-008"]
+++

Comparative experiment sidecars (declaring `[differential]` or comparative contrast
thresholds against reference values) and sidecars marked `[experiment].stochastic = true`
must report uncertainty unless explicitly marked `[experiment].deterministic = true`.

Comparing single-seed noisy estimates against fixed thresholds invites false confirmations
and false regressions when run-to-run variance is unquantified.

**What to do.** In `[provenance]`, set either `n_seeds >= 2` or cite a dispersion estimate via
`scatter_ref`, `sigma_est`, or `se_est`, or declare `[experiment].deterministic = true` when
the contrast is strictly deterministic.
