# Small-Instance Enumeration Diagnostic Reference (`HYG-012`)

When an optimization-based method underperforms a discrete or classical baseline,
evaluating only the optimizer output $x_{\text{opt}}$ confounds two completely different
failure modes:

1. **`objective_limited`**: The surrogate objective $S(x)$ itself assigns its best score to a
   solution $x^*$ that loses on the target metric $E$. Better search will only find a worse
   or equally bad point.
2. **`landscape_limited`**: The surrogate $S(x)$ *does* identify a winning solution $x^*$
   within the feasible set $\mathcal{T}$, but gradient/local search gets trapped or fails
   to reach $x^*$ from standard initializations.

On small instances, **exact enumeration** (or exact global minimization) over $\mathcal{T}$
separates these two classes cleanly before any further heuristic engineering.

---

## 1. Worked Example A: $n = 8$ Exhaustive Tree-Topology Enumeration (10,395 Trees)

For $n = 8$ taxa, the number of unrooted binary trees is:

$$|\mathcal{T}_8| = (2n - 5)!! = 11!! = 10{,}395$$

Every discrete topology $T \in \mathcal{T}_8$ can be scored exhaustively under the
continuous relaxation / surrogate objective $S(T)$ (with exact or converged branch-length
fit per fixed topology — ensuring no fitter start-dependence) and compared against the
reference $T_{\text{ref}}$ (e.g., NJ or the generating true tree) on the target metric $E(T)$
(e.g., `nrf_true` or held-out log-likelihood):

1. Compute $T^* = \arg\min_{T \in \mathcal{T}_8} S(T)$ across all 10,395 topologies.
2. Compute the **objective gap** ($D_{\text{star}}$) comparing $E(T^*)$ to $E(T_{\text{ref}})$
   and check whether $T_{\text{true}}$ ranks #1 under $S$.
3. Run the continuous/heuristic optimizer from $K$ independent random starts (varying
   restarts and model capacity) to measure multi-start reachability $P(\text{reach } T^*)$
   and the **search gap** ($D_{\text{search}} = E(T^*) - E(T_{\text{opt}})$):
   - If $T^*$ loses to $T_{\text{ref}}$ on $E$ (or $T_{\text{true}}$ is systematically
     outranked in $S$ by wrong topologies even under exact branch fits) $\implies$ **`objective_limited`**.
   - If $T^* = T_{\text{true}}$ (or $T^*$ beats $T_{\text{ref}}$ on $E$), yet $P(\text{reach } T^*) \ll 1$
     and $T_{\text{opt}} \neq T^*$ $\implies$ **`landscape_limited`**.
   - If re-scoring fixed topologies with a stronger branch-length fitter flips the ranking
     $\implies$ **`instrument_or_fitter`** (never claim an objective floor on top of a
     start-dependent inner fitter).

---

## 2. Worked Example B: Exact-Optimum $D_{\text{star}} + D_{\text{search}}$ Decomposition (SP-104)

When the surrogate $S(P)$ is convex (or exactly solvable on a small instance, such as the
harmonic extension $L_{UU} P_U = W_{UK} P_K$ on $n = 20$ held-out PDZ leaves), decompose
the total evaluation gap $D_{\text{opt}} = E(x_{\text{ref}}) - E(x_{\text{opt}})$ into:

$$D_{\text{opt}} = \underbrace{\big(E(x_{\text{ref}}) - E(x^*)\big)}_{D_{\text{star}}\text{ (objective)}} + \underbrace{\big(E(x^*) - E(x_{\text{opt}})\big)}_{D_{\text{search}}\text{ (optimizer)}}$$

### Mandatory Pre-Flight Gates (G1–G3)

Before reading any decomposition number:

- **G1 (Exact Reproduction)**: Verify the diagnostic reproduces the prior run's
  optimizer output $x_{\text{opt}}$ (loss relative error $\le 10^{-6}$, per-unit metric
  difference $0.0$, identical baseline $x_{\text{ref}}$, identical script SHA-256).
- **G2 (Reference-Point Identity)**: Verify the reference comparator $x_{\text{ref}}$
  matches the baseline implementation identically across all evaluated units.
- **G3 (Solver Validity)**: Verify $x^*$ satisfies exact optimality and feasibility
  (stationarity residual $\sim 10^{-15}$, simplex/constraint feasibility, and
  $S(x^*) \le S(x)$ for every other point including $x_{\text{opt}}$ and $x_{\text{ref}}$).

### Pre-Registered `eps`-Sensitivity Sweep

Metrics such as held-out `eLnP` depend on a probability floor $\varepsilon$
(e.g., $\varepsilon \in \{10^{-10}, 10^{-4}, 10^{-2}\}$):

- Always run the pre-registered $\varepsilon$ sweep and record if the call flips across floors.
- In SP-104: at $\varepsilon = 10^{-10}$ and $10^{-4}$, $D_{\text{star}} > 0$ significantly
  ($+0.203$ nats, 95% CI $[+0.116, +0.297]$) while $D_{\text{search}} < 0$ ($-0.160$ nats,
  early stopping acts as implicit regularization) $\implies$ **`objective_limited`** with
  qualifier `EPS_SENSITIVE` (because at $\varepsilon = 10^{-2}$, $D_{\text{star}}$ CI spans
  $0$ and the residual gap shifts to $D_{\text{search}}$).

---

## 3. Recording the Diagnostic in `bathos`

Bind the diagnostic run as `establishing_control = "run:<run_id>"` in both the
`format = 2` postmortem (`*.bth.postmortem.toml`) and the structured verdict
(`.bth/verdicts/<id>.toml`), paired with:

- `failure_class` from the closed 6-value enum (`objective_limited`,
  `support_or_constraint_limited`, `gradient_absent`, `landscape_limited`,
  `instrument_or_fitter`, `undetermined`)
- `[scope]` (`n`, `L`, `model`, `regime`, `synthetic_or_real`)
- `closure_strength` (`"mechanism"`, `"testbed"`, or `"instrument-caveated"`)
- `reopen_condition` and `variables_never_varied`

If the separation has not yet been run or a pre-flight gate fails (e.g., start-dependent
fitter), record `failure_class = "undetermined"` with empty `establishing_control`;
linked closure-register avenues will automatically carry `weak_closure = true`.
