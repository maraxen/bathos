# Standalone `parity-run` Adapter and Bundle Reference

Reference for third-party `parity-run` execution, adapter manifests (`cli`, `python_callable`, `http`), `--inputs`, `judgements.jsonl`, and `T0`–`T3` verification (WP32, Spec 261123 §9.3–9.5).

## Adapter Manifest Format (`*.toml`)

`parity-run` runs strictly on Unix/POSIX with zero NumPy/bathos dependencies in core mode.

### CLI Adapter (`kind = "cli"`)

```toml
[adapter]
kind = "cli"                       # cli | python_callable | http
instrumentation = "black_box"      # black_box | instrumented
timeout_s = 15.0

[target]
name = "my-port-cli"
argv = ["python3", "targets/my_cli.py"]
commit = "<40-hex git commit>"
executable_sha256 = "<64-hex sha256>"
determinism_reruns = 2

[knobs]
precision = "--precision"
seed = "--seed"

[io]
input_mode = "json_stdin"          # json_stdin | json_file
output_format = "json"             # json | npy | npz | csv | tsv | regex

[io.input_dims]                    # optional: the registry's name = "<input>.<axis>"
items = "x.0"

[env]
version_cmd = ["python3", "--version"]
```

### Python Callable Adapter (`kind = "python_callable"`)

```toml
[adapter]
kind = "python_callable"
instrumentation = "black_box"
timeout_s = 15.0

[target]
name = "ref-callable"
callable = "targets.ref_callable:compute"   # signature: compute(*, inputs, knobs) -> dict
commit = "<40-hex git commit>"
executable_sha256 = "<64-hex sha256>"
determinism_reruns = 2

[knobs]
precision = "--precision"
seed = "--seed"

[io]
output_format = "json"

[env]
version_cmd = ["python3", "--version"]
```

### HTTP Adapter (`kind = "http"`)

```toml
[adapter]
kind = "http"
instrumentation = "black_box"
timeout_s = 15.0

[target]
name = "http-service"
url = "http://127.0.0.1:8080/predict"
method = "POST"                    # default POST; sends JSON {"inputs": ..., "knobs": ...}
headers = { Authorization = "Bearer <token>" }
commit = "<40-hex git commit>"

[io]
output_format = "json"             # json | npy | npz | csv | tsv | regex
```

- Loopback hosts (`127.0.0.1`, `localhost`, `::1`) bypass proxy environment variables automatically.

### `--inputs inputs.json` Resolution Order

When `--inputs inputs.json` is passed to `parity-run run`, each `[[cell_plan]]` cell resolves its inputs in this order:
1. Inline `cell["inputs"]` mapping in the declaration, if present.
2. `inputs_map[cell_id]` (canonical 16-hex `cell_id`), if it is a JSON object.
3. `inputs_map[input_id]` where `input_id` is `cell.input_id`, `cell.input_slice`, or `cell.axis_value.input`.
4. `inputs_map["default"]`, or finally the top-level `inputs_map` itself.

- **Input shapes:** `bth parity ingest` measures them from the bundled inputs, for the bounds of a `production_shape` cell. `[io.input_dims]` in the port's adapter names the axes; without it they are matched by length when only one match is possible, and the result says so. Bundles of `parity-run` 0.1.0 work too; one that an older bathos ingested has no shapes and needs a new run, which then supersedes the old one (`bth parity supersede`, then regrade and register).
- **Which code ran:** `parity-run` starts the port as a separate program, so it records the file it started, if the adapter gives its path (not for `python -m`), and not what that file calls. The result says so under "cannot establish". If the file belongs to the reference's commit or package, or has the same content as the reference's file, the cell fails with `own_path_not_shown`.
- **Frameworks:** a cell counts only if the state of each framework in `[environment] frameworks` is recorded for its side. `parity-run` 0.1.1 records it for `numpy` in a `python_callable`. It does not read the state of `jax` or `torch`, and cannot look into a `cli`, `http` or `wasm` program: it warns at the start, and the cells grade as `inconclusive` with `runtime_partial`. Record these with `compared_call` in a script, or declare no framework for that side. Bundles of 0.1.0 have no such record.
- **Where targets are looked for:** relative files and modules of an adapter are looked for in the folder of its own manifest. For the reference adapter that is new in 0.1.1; a target found only in the port adapter's folder, where 0.1.0 looked, still works.
- **Weights:** `parity-run` does not see which weights the port loads, and the result says so when `[implementation.weights]` is declared.
- **Declaration hash:** `canonical_declaration_sha256` in the printed summary is a hash of the parsed declaration (`declaration_sha256` inside the bundle). It is not the file hash that `bth parity declare` prints.
- **Knob degradation:** Declared `[[cell_plan]]` knobs absent from `[knobs]` become `not_exposed` cells (`not_covered`, accepted by `G09`) rather than silently ignored.
- **Stochastic restriction (`validate_stochastic_uses`):** Checks `[target]` / `[determinism]` `stochastic = true` in the adapter manifest; when `stochastic = true` and `seed_knob` is absent, non-distributional uses (`bitwise`, `numerical`, `structural`, `behavioral`, `semantic`) are refused before running (this check inspects adapter determinism fields, not `[rng].strategy`).

## `judgements.jsonl` Format (Standalone)

Each line in `--judgements judgements.jsonl` is one JSON object matching §10.2 (`trace` is optional and defaults to `{}`):

```json
{"id": "jdg_8a1b2c3d4e5f6789", "step": "choose_metric", "subject": "use_main", "choice": "within_tolerance", "rationale": "Explicit elementwise check against reference benchmark.", "alternatives": [{"option": "l2_norm_relative", "why_set_aside": "Max elementwise bound catches localized regressions."}], "wrong_if": "Fails if reference diverges beyond float32 ULP bound.", "actor": {"kind": "person", "name": "Verifier"}, "trace": {"excerpt_sha256": "<64-hex>", "event_range": [1, 5]}, "created_at": "2026-12-14T10:00:00+00:00"}
```

## Pre-Anchored vs Self-Attested Ordering

- **Pre-anchored (`bth parity declare` before `parity-run`):** `ingest` marks `pre_anchored = true`, `self_attested_ordering = false`. Grading emits a non-provisional result (`PASSES` when all cells and checks pass; `control` qualifier when `[parity].control = true`).
- **Unanchored (`parity-run` without prior `declare`):** `ingest` emits `self_attested_ordering = true`. The bundle remains verifiable and auditable, and the badge carries `PROVISIONAL` + `self-attested ordering`.
- **Ingest invariants:** `parity-run` never writes graded verdicts or metric values into the bundle (`FORBIDDEN_BUNDLE_RESULT_KEYS` are refused at `ingest`); `ingest` also refuses tampered digests, `.npy`/`.npz` mismatches, and schema disagreements between the runner and bathos validators.

## T0–T3 Disclosure Chain

- **T0 / T1:** Compact and expanded badges in `report["badge"]["t0"]` / `["t1"]`. Every `parity` word emitted by report renderers carries a kind qualifier (or `record`/`report`), and `PROVISIONAL` never appears on a passing non-provisional badge.
- **T2:** `parity_report.v1` JSON (`report.parity.report.json`) rendered to Markdown/HTML solely from the report JSON, including `"What this run can and cannot establish"`.
- **T3:** Content-addressed bundle manifest in the parity store verified end-to-end by `bth parity report verify` and `bth parity audit`.
