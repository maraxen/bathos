# Parity Tolerance Basis and RNG Strategy

Reference for `[[tolerance]]` (`G11`) and `[rng]` (`G14`) in `*.parity.bth.toml` (Spec 261123 §3.7–3.8).

## Tolerance Basis (`[[tolerance]]` & G11)

Every `within_tolerance` cell cites a `[[tolerance]]` matching the output dtype with explicit `atol`, `rtol`, and `basis`:

| Basis | Meaning & requirements |
|---|---|
| `decomposition_floor` | Measured from **reference-only** arms (`upstream-f32` vs `upstream-f64`, per stage). Requires `floor_multiple` (default `4.0`, or per-use override with pre-results judgement) and `basis_evidence` pointing to a terminal basis run that precedes the cell's evidence runs on the ledger and covers the cell's data tier and shape classes (`G11`). The `ours-f32` vs `upstream-f64` arm is diagnostic only and never sets tolerances. |
| `published_precision` | Bound taken from an authoritative published numeric spec or standard (e.g. IEEE-754 precision contract), with `basis_evidence` naming the source. |
| `analytic_bound` | Closed-form error bound derived analytically from the algorithm's arithmetic operations. |
| `owner_stated` | Author-chosen tolerance backed by a `judgement_id` (`step = "set_tolerance"`). Adds the badge qualifier `owner-stated tolerance`. Allowed on `RETROSPECTIVE` records at the `preprint` readiness bar only; **never** accepted at the `submission` bar. |
| `static_error_bound` | Reserved schema value for tool-computed rigorous round-off bounds; the grader currently rejects it as `not_supported` until a provider plugin is registered. |

### Decomposition Floor & `sealed_dump.v1` Rules (`#6924`)

- **Floor formulas:** `floor_atol = max |ref_f32 - ref_f64|`; over elements with `|ref_f64| >= max(floor_atol, eps_dtype)` (else `0.0`), `floor_rtol = max(|ref_f32 - ref_f64| / |ref_f64|)`.
- **G11 bounds:** Grader requires `atol <= floor_multiple * max(floor_atol, eps_dtype)` and `rtol <= floor_multiple * max(floor_rtol, eps_dtype)`. Exceeding either bound fails G11 (`basis_insufficient`) unless switched before results to `owner_stated`.
- **Same-pair basis:** A tolerance or threshold whose basis cites a run on the same implementation-reference pair is flagged `basis_on_same_pair` in the report.
- **`sealed_dump.v1` requirement:** To supply a `decomposition_floor`, a `sealed_dump` reference must use `sealed_dump.v1` (`write_sealed_dump` / `sealed_dump_arm`), include both a `float32` arm and a `float64` arm on identical inputs, and record `input_quantization = "quantized_to_lower_arm"` with bit-exact IEEE-754 widening verified (legacy `.npz` dumps without verified input quantization fail `G11`). Without a float64 arm, the tolerance must use `owner_stated`.

## RNG Strategy (`[rng]` & G14)

Declare `[rng].strategy` at record level (or per use under `[rng.uses.<use_id>]`) from the 4 closed strategies:

1. **`deterministic` (`C-RNG0`, `G14`):**
   - **Global state diff (Python/NumPy/PyTorch):** Asserts global RNG states (`random`, NumPy legacy `RandomState` & default generator, `torch.get_rng_state()`, and `torch.cuda.get_rng_state_all()` when CUDA is loaded) are unchanged around the compared call.
   - **Generator interception & discovery:** Intercepts construction of `numpy.random.default_rng`, `numpy.random.Generator`, `numpy.random.RandomState`, `random.Random`, `torch.Generator`, and `torch.random.fork_rng` during the call, and diffs states of generators reachable from the compared function's module globals, closure cells, `__self__`, and partial arguments. Undeclared draws fail `C-RNG0`.
   - **JAX jaxpr primitive scan:** Scans the compared function's jaxpr recursively through `jit` and `scan` sub-jaxprs for random-bits primitives (`random_bits`, `random_seed`, etc.) outside declared draw sites.
   - **Uncovered paths:** Uninterceptable entropy sources (`os.urandom`, `secrets`, foreign runtimes) are recorded explicitly in `uncovered_paths`.

2. **`injected_stream` (recorders, cursors, scheme mapping):**
   - **Reference recorder:** Captures consumed draws per declared `draw_sites` entry (`id`, `distribution`, `shape`, `dtype`, `side`) into a sealed stream bundle (`sha256` per site). Reference `C-RNG0` verifies `recorded == consumed` per site and all global state advances fall inside declared sites.
   - **Stream-injector cursors:** Our side reads injected arrays via the bathos stream-injector protocol with per-site cursors (`cursor == length` checked on host: `cursor < length` raises `STREAM_UNUSED`; `cursor > length` raises `STREAM_EXHAUSTED`).
   - **JAX traced cursors:** In JAX, a Python counter only advances at trace time and `jit` silently clamps out-of-range reads; always thread traced integer cursors through `jit` / `lax.scan` state carry and return final cursors to host for exact length verification.
   - **Scheme mapping:** Maps **consumed values** (never seeds) from `reference_site` to `our_site` using a declared transform (`identity`, `abs_argsort_order`, `inverse_cdf_categorical`), each unit-tested on toy inputs.

3. **`teacher_forced`:**
   - Feeds the reference's discrete choices directly to our implementation and compares per-step logits or probabilities under `within_tolerance` or `bitwise`.

4. **`distributional_fallback`:**
   - The `rng_scheme` incompatibility class, declared **before results** when stream injection is impossible. The `fallback_use` must declare `parity_kind = "distributional"`. The badge carries `no RNG injection`.
