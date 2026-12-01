+++
id = "HYG-012"
title = "Classify negative outcomes with failure_class, establishing_control, and enumeration diagnostics"
severity = "warning"
source_check = "check_failure_taxonomy"
tags = ["hygiene", "verdicts", "postmortem", "taxonomy", "closures"]
see_also = ["HYG-011", "DSGN-001", "DSGN-005"]
+++

Before revising an algorithm, objective, or hypothesis after a negative result, classify
*why* it failed using the closed 6-value `failure_class` taxonomy and bind the
`establishing_control` that isolated that cause — or honestly mark `failure_class = "undetermined"`
so linked closure avenues are flagged `weak_closure = true` instead of fabricating precision.

## Closed 6-Value `failure_class` Taxonomy

| `failure_class` | Meaning | `establishing_control` requirement |
|---|---|---|
| `objective_limited` | Exact optimum of the objective fails on target metric ($D_{\text{star}}$ unfavorable) | Required non-placeholder run/diagnostic ref |
| `support_or_constraint_limited` | Parameterization or feasible support excludes/starves the target family | Required non-placeholder run/diagnostic ref |
| `gradient_absent` | Discrete step stop-gradiented or Jacobian vanishes identically | Required non-placeholder run/diagnostic ref |
| `landscape_limited` | Target optimum exists and scores well ($D_{\text{star}}$ favorable), but search fails to reach it ($D_{\text{search}}$ unfavorable) | Required non-placeholder run/diagnostic ref |
| `instrument_or_fitter` | Measurement instrument, baseline parity, or inner fitter is start-dependent/defective | Required non-placeholder run/diagnostic ref |
| `undetermined` | Separation not yet established or confounded | Empty allowed; marks linked closures `weak_closure = true` |

## Small-Instance Enumeration Diagnostic (`objective_limited` vs `landscape_limited`)

On small instances where exact enumeration or exact convex/global solution over the
feasible set $\mathcal{T}$ is tractable, compute the exact minimizer of the surrogate
objective $S(x)$:

$$x^* = \arg\min_{x \in \mathcal{T}} S(x)$$

Compare $x^*$ against the reference $x_{\text{ref}}$ and the optimizer output
$x_{\text{opt}}$ on the held-out target evaluation metric $E$:

- **If $D_{\text{star}}$ is unfavorable** ($E(x^*)$ loses to $E(x_{\text{ref}})$):
  classify as **`objective_limited`**. More optimizer power, restarts, or tuning cannot
  fix an objective whose exact global optimum loses.
- **If $D_{\text{star}}$ is favorable, yet $D_{\text{search}} = E(x^*) - E(x_{\text{opt}}) > 0$**
  (or multi-start reach probability $P(\text{reach } x^*) \ll 1$ across restarts/capacities):
  classify as **`landscape_limited`**. The target optimum exists in $\mathcal{T}$, so
  better optimization, initialization, or continuation can help.

See `agent_assets/docs/enumeration-diagnostic-reference.md` for worked examples
($n = 8$ 10,395-tree enumeration and SP-104 $D_{\text{star}} + D_{\text{search}}$ decomposition).

**What to do.** Declare `failure_class` and `establishing_control` in `format = 2`
postmortems (`*.bth.postmortem.toml`) and `.bth/verdicts/*.toml`. Never mark an avenue
`CLOSED-MECHANISM` when linked evidence is `failure_class = "undetermined"` (`closure_weak_undetermined`).
