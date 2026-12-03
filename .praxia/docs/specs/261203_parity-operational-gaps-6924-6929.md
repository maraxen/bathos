# Parity Operational Gaps Spec & Implementation Plan (`#6924`–`#6929`)

**Date:** 2026-12-03
**Revision:** Rev 3 (converged across 3 adversarial rounds: `#489`/`#490`, `#492`/`#493`, `#495`/`#496`)
**Status:** Approved (Owner Decisions A1–A4 Locked; Wave 1–6 Execution Authorized)
**Scope:**
- `bathos` (`maraxen/bathos`, base `main` @ `e8336af3`, post-`#3701` unified `env_capture`/`envcap_probe` and post-WP02/WP04): Praxia `#6924`, `#6925`, `#6926`, `#6927`, `#6928`
- `agentic-parity-paper` (`spec/r11-draft` @ `bf3d065`): Praxia `#6929`

**Evidence Grounding:**
- `aminx-ensemble` ProDiT-321M (`#6919`, worktree `.claude/worktrees/wt-prodit-stage4` @ `47096e71`):
  - `oracles/_dumpfmt.py` (hand-rolled `.npz` + `MANIFEST.sha256` + `provenance.json`)
  - `oracles/prodit/dump_goldens.py` (`_run_real_arms` using `f32`-quantized inputs upcast to `f64`, `_default_dtype_guard`, `torch.backends.cuda.matmul.allow_tf32 = False`, `torch.use_deterministic_algorithms(True, warn_only=True)`)
  - `scripts/parity/prodit_321m.parity.bth.toml` (prospective declaration authored before Equinox weight conversion, forced to omit `[implementation.weights]` and use zero/pending placeholders)
- `aminx-ensemble` `AE-30b` (`b0_tier1`, SLURM `31380321`, Bathos `003bd0fa` vs `a0_tier1`):
  - 100% AST-identical `aminx@b0852ef1` vs `aminx-ensemble@c2c79cb7` with identical `leaf_hash` (`bf1c1ff4...`), `jax 0.10.2`, H200, and `jax.default_matmul_precision("highest")` diverged by 9–31 float32 ULPs (`7.1e-6..2.55e-5` on `aux`, tripping 8-ULP `atol`) because `--xla_gpu_deterministic_ops=true` was unset, while CPU fp32 `score` matched `0.000000` on 8/10 inputs (`scripts/move_parity/tier1_goldens.py:106-132`).
- `agentic-parity-paper/.praxia/docs/audits/261130_ring1-batch1-dispatch-record.md:95-112` (version `0.18.0` unbumped from Ring 0 through Ring 1 `a3078df1`, and owner decision on `tests/test_agent_plugin.py` PyPI pin constraint) and Decision D-R (`19dbd72`: pre-anchoring runs are not evidence).

---

## 0. Cross-Cutting Invariants

1. **Stdlib-only producer/recorder/hook modules (Spec §8.2):** `bathos/parity/npy_stdlib.py`, `bathos/parity/evidence.py`, `bathos/parity/compared_call.py`, `bathos/parity/sealed_dump_writer.py`, `bathos/runtime_info.py`, `bathos/envcap_probe.py`, and `bathos/prereg_status.py` **MUST NEVER** import `numpy`, `jax`, or `torch` (nor anything pulling in `duckdb`, `pyarrow`, or `cisternal`).
   - Specifically: move `DEFAULT_ANCHOR_TIMEOUT_S = 10.0` from `src/bathos/sidecar.py:454` into `src/bathos/prereg_status.py` (re-exported by `sidecar.py`), eliminating the existing transitive `prereg_status -> sidecar -> duckdb` import chain. Add `bathos.prereg_status`, `bathos.runtime_info`, and `bathos.parity.sealed_dump_writer` to fresh-interpreter `sys.modules` isolation tests.
   - Define `SealedDumpError` inside stdlib-only `src/bathos/parity/sealed_dump_writer.py` and re-export it from `src/bathos/parity/sealed_dump.py`.
2. **`gitleaks`-safe digest naming (`#3795`):** Any new JSON/TOML field holding a 64-hex SHA-256 digest **MUST NOT** contain `key` in its field name (use `producer_digest`, `code_digest`, `dump_sha256`, `artifact_sha256`; never `producer_key` or `key`).
3. **Never initialize accelerators passively:** Runtime inspection of `jax` and `torch` reads only from already-imported `sys.modules["jax"]` / `sys.modules["torch"]` and never triggers backend or CUDA context initialization.
4. **Backward compatibility with existing parity results (`--verify` & `revision11`):** No existing stored `parity_result.v1` artifact is invalidated for Ring 0/1 `--verify` replay; additive per-run provenance fields (`bathos_commit`, `bathos_version`) are emitted only when present in recorded inputs, and environment fields remain governed by `ENVIRONMENT_STORE_KEYS` / `ENVIRONMENT_BACKEND_KEYS` (`schema.py:1228-1229`).
5. **Fail closed on gating surfaces:** Placeholder detection (`#6927`), IEEE-754 input quantization verification & `compute_sealed_dump_floor` (`#6924`), `float64` `torch_default_dtype` (`#6925`), GPU determinism & TF32 on tight-ULP/bitwise cells (`#6926`), and capability skew (`#6928`) fail loudly at the earliest safe boundary rather than failing open.

---

## 1. `#6924` — `WP49` `sealed_dump` Producer Writer & `f32`/`f64` Input-Quantization Contract

### 1.1 Problem Statement
`src/bathos/parity/sealed_dump.py` currently supports only single-blob `.npz` ingest and reading (`ingest_sealed_dump`, `load_sealed_dump_arrays`, `load_sealed_dump_manifest`). There is no bathos-native producer API (`write_sealed_dump`), forcing scripts like `dump_goldens.py` to roll custom `_dumpfmt.py` (`MANIFEST.sha256` + `provenance.json` + multiple `.npz` files), leaving:
- multi-case key collisions if flattened (`f32_block_00_out` across `case_03` and `case_04`),
- no uniform binding of `producer_run_id`, `upstream_repo`, `upstream_commit`, `producer_script_sha256`, `weights_sha256`, `env_blob_sha256`, `runtime`, or `producer_digest`,
- no enforcement of the §3.7 `f32`/`f64` input-quantization contract (where `|ref_f32 - ref_f64|` must measure the pure arithmetic floor on bit-exact widened `f32` inputs rather than different `f64` draws).

### 1.2 Module & API Surface

- **Stdlib-only module `src/bathos/parity/sealed_dump_writer.py`** (never imports `numpy`, `jax`, or `torch`):
  - Owns `SealedDumpError`, `SEALED_DUMP_SCHEMA = "sealed_dump.v1"`, `SINGLE_CASE_BUNDLE_FILENAME = "arrays.npz"`, and `INPUT_QUANTIZATION_MODES = frozenset({"quantized_to_lower_arm", "unquantized_distinct", "single_arm"})`.
  - Harden `npy_stdlib.decode_npz()` to reject duplicate zip entry names (raising `ValueError` / `SealedDumpError` on malformed archives with repeated `<member>.npy` entries so `decode_npz` and `numpy.load` can never diverge).
  - `SealedDumpWriteResult` (frozen dataclass): `dump_sha256`, `manifest`, `manifest_path`, `case_bundle_sha256s`, `out_dir`, `input_quantization`.
  - `@contextmanager def sealed_dump_arm(arm_name: str, *, frameworks: Sequence[str] | None = None) -> Iterator[dict[str, Any]]`:
    Executes caller body, then captures `runtime_snapshot(frameworks)` immediately before exiting the context and stores it in the yielded dict (`{"arm": arm_name, "runtime": ..., "runtime_complete": ...}`).
    **Outer-wrapper ordering invariant:** Any dtype/precision context guard (`torch.set_default_dtype(torch.float64)`, `jax.default_matmul_precision(...)`) MUST wrap **outside** `with sealed_dump_arm(...)`, so the guard is still active when `runtime_snapshot()` runs at context exit.
  - `def verify_exact_ieee754_widening(low: RawArray, high: RawArray, *, label: str = "") -> None`:
    Pure-stdlib check using `coerce_to_raw_array` + `struct`:
    1. Shapes must match identically (`low.shape == high.shape`) and be non-empty.
    2. `(low.dtype, high.dtype)` must be in `{("<f4", "<f8"), ("<f2", "<f8"), ("<f2", "<f4")}`. (Note: `bfloat16` is unsupported in `npy_stdlib.DTYPE_SPECS`; if encountered, raise `SealedDumpError` rather than silently skipping.)
    3. For each element in C-order, unpack both scalars via `struct.unpack`. Verify:
       - If `math.isnan(low_val)`: `math.isnan(high_val)` must be `True`.
       - Else: `high_val == low_val` **AND** `math.copysign(1.0, high_val) == math.copysign(1.0, low_val)` (preserving `-0.0` vs `+0.0`).
    4. Any mismatch raises `SealedDumpError` naming element index, `(low_val, high_val)`, and `label`.
  - `def write_sealed_dump(...) -> SealedDumpWriteResult`:
    ```python
    def write_sealed_dump(
        *,
        store: ParityStore | Path | str,
        upstream_repo: str,
        upstream_commit: str,
        producer_script: Path | str,
        arrays: Mapping[str, Any] | None = None,
        cases: Mapping[str, Mapping[str, Any]] | None = None,
        producer_run_id: str | None = None,
        weights_sha256: str | None = None,
        env_blob_sha256: str | None = None,
        frameworks: Sequence[str] | None = None,
        runtime: Mapping[str, Any] | None = None,
        arm_runtimes: Mapping[str, Mapping[str, Any]] | None = None,
        input_quantization: str | None = None,
        input_pairs: Sequence[Mapping[str, str]] | None = None,
        out_dir: Path | str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SealedDumpWriteResult:
    ```
    Rules:
    1. Exactly one of `arrays` or `cases` must be non-empty.
    2. **Key safety:** Every `case_name` and `array_key` (after stripping optional trailing `.npy`) must pass `validate_safe_store_segment(...)` (rejecting empty strings, `/`, `\`, `..`, leading `.`, NUL, and whitespace) and must not collide after `.npy` stripping.
    3. **Producer metadata validation:**
       - `upstream_repo` and `upstream_commit` must be non-empty strings failing placeholder checks (no all-zero or low-entropy commits).
       - `producer_script` must be an existing file; compute `producer_script_sha256` and store display path via `path_for_record(...)`.
       - If `weights_sha256` or `env_blob_sha256` is supplied, validate 64-hex lowercase non-placeholder SHA-256.
       - Default `producer_run_id` to:
         `os.environ.get("BTH_CHILD_RUN_ID", "").strip() or os.environ.get("BTH_RUN_ID", "").strip() or None`
         (matching `runner.py:2690-2692`, which exports `BTH_CHILD_RUN_ID` to `bth run` children). If non-None, validate via `validate_safe_store_segment` and reject sentinel IDs (`pending*`, `run_0000`).
       - Runtime resolution: normalize `arm_runtimes` keys (`f64`/`float64`/`fp64` -> `float64`, `f32`/`float32`/`fp32` -> `float32`, `f16`/`float16`/`fp16` -> `float16`); capture `runtime_snapshot(frameworks)` if `runtime` is None and `frameworks` is given.
    4. **Write-time `#6925` guard:** If normalized `arm_runtimes` has a `"float64"` arm whose `torch` block has `status == "captured"`, require `fields["default_dtype"] == {"status": "captured", "value": "torch.float64"}`; otherwise raise `SealedDumpError` immediately.
    5. **Quantization verification:**
       - `input_pairs` entries have `{"case": str | None, "lower_key": str, "higher_key": str}` (`"case"` required in `cases` mode, forbidden/None in `arrays` mode).
       - If `input_pairs` is non-empty: `input_quantization` defaults to `"quantized_to_lower_arm"`, must be in `{"quantized_to_lower_arm", "unquantized_distinct"}`, and rejects `"single_arm"`.
       - If `input_pairs` is empty/None: `input_quantization` defaults to `"single_arm"`; explicitly setting `"quantized_to_lower_arm"` with empty `input_pairs` raises `SealedDumpError` (prevents claiming verified quantization with zero checked pairs).
       - `"quantized_to_lower_arm"` runs `verify_exact_ieee754_widening` on every pair and records `input_quantization = {"mode": "quantized_to_lower_arm", "verified": True, "floor_eligible": True, "pairs": [...]}`.
       - `"unquantized_distinct"` records `{"mode": "unquantized_distinct", "verified": False, "floor_eligible": False, "pairs": [...]}`.
    6. **Bundle storage & logical member naming:**
       - In `arrays` mode, store one case entry (`case_mode = "single"`, `bundle_filename = "arrays.npz"`), logical member keys `<array_key>`.
       - In `cases` mode, store each case under `<case_name>.npz` (`case_mode = "multi"`), logical member keys `<case_name>/<array_key>`.
    7. **Canonical `sealed_dump.v1` manifest & `gitleaks`-safe `producer_digest`:**
       - `producer["producer_digest"]` = `sha256` over canonical JSON of `{upstream_repo, upstream_commit, producer_script_sha256, weights_sha256, sorted_case_bundle_digests, input_quantization_mode, runtime_snapshot_fields}`. Field name `producer_digest` avoids `gitleaks` false positives.
       - Canonical manifest (no self-hash inside it) is written via `store.put_bytes(...)` -> `dump_sha256`.
       - Cache envelope written to `<store>/sealed_dumps/<dump_sha256>.json`: `{"dump_sha256": dump_sha256, "manifest": <manifest>}`.
    8. **Optional `out_dir` export:** Writes each `<case>.npz` (or `arrays.npz` for `arrays` mode), `sealed_dump.manifest.json` (canonical bytes whose SHA-256 == `dump_sha256`), and `MANIFEST.sha256` covering every `.npz` file AND `sealed_dump.manifest.json`.

- **Loader, Directory Ingest & Floor Computation (`src/bathos/parity/sealed_dump.py`):**
  - Magic-byte dispatch in `load_sealed_dump_arrays(store, dump_sha256)` and `load_sealed_dump_manifest(store, dump_sha256)`:
    - Always read `blob = store.get_bytes(norm_sha)` and assert `sha256(blob) == norm_sha`.
    - `blob.startswith(b"PK\x03\x04")`: preserve Ring 0 raw `.npz` behavior identically (using `<store>/sealed_dumps/<norm_sha>.json` legacy envelope).
    - `blob.startswith(b"{")`: parse `sealed_dump.v1` manifest **directly from the content-addressed store blob** (never trust cached JSON without matching the store blob bytes!). Re-verify every case `.npz` (`bundle_sha256`), every member `canonical_digest`/`dtype`/`shape` via `decode_npz`, and return `{logical_key: np.ndarray}` (`load_sealed_dump_arrays`) or manifest + computed flat `"members"` view + `"dump_sha256": norm_sha` (`load_sealed_dump_manifest`).
  - `def ingest_sealed_dump_dir(dump_dir: Path | str, *, expected_sha256: str, store: ParityStore) -> dict[str, Any]`:
    Reads `sealed_dump.manifest.json` in `dump_dir`, validates SHA-256 == `expected_sha256`, validates all `case_name` segments via `validate_safe_store_segment`, requires `MANIFEST.sha256` (if present) to list and match `sealed_dump.manifest.json` AND every referenced `<case>.npz`/`arrays.npz` bundle, ingests every `.npz` verifying `bundle_sha256` + member digests, stores canonical manifest bytes, and writes cache envelope `<store>/sealed_dumps/<sha>.json`.
  - `def compute_sealed_dump_floor(store: ParityStore, dump_sha256: str, *, case: str | None = None, stem_pairs: Sequence[tuple[str, str]] | None = None) -> dict[str, Any]`:
    1. **Fail closed on legacy raw `.npz`:** If the dump blob is `PK\x03\x04` (legacy raw `.npz` without `sealed_dump.v1` `input_quantization` proof), **raise `SealedDumpError("legacy_npz_unverified_input_quantization")`**!
    2. Require `manifest["schema_version"] == "sealed_dump.v1"` AND `input_quantization["mode"] == "quantized_to_lower_arm"` AND `input_quantization["verified"] is True` AND `input_quantization["floor_eligible"] is True`; else raise `SealedDumpError("input_quantization_confounded")`.
    3. Verify every `f32_<stem>` / `f64_<stem>` (or explicit `stem_pairs`) output tensor has matching partner (raise `SealedDumpError` on any unpaired arm output unless listed in non-output `input_keys`), identical shapes, valid widening dtype pair (`eps_low` from lower arm: `float32 = 2**-23`, `float16 = 2**-10`), and 100% finite elements (raise `SealedDumpError` on NaN/inf).
    4. Exact per-tensor & overall formulas (in `float64`):
       - `floor_atol = max(|a_low - a_high|)`
       - `significant_mask = |a_high| >= max(floor_atol, eps_low)`
       - `floor_rtol = max(|a_low - a_high| / |a_high|)` over `significant_mask`, else `0.0` if `significant_mask` is empty (elements below `floor_atol` are already bounded by `floor_atol` and cannot blow up `floor_rtol` when `a_high ~ 0`).

### 1.3 Grader Integration
- Multi-case `prodit_321m.parity.bth.toml` cells map `reference_members = { block_00_out = "case_03_denoiser_1ubq/f32_block_00_out", ... }` seamlessly.
- G11 (`basis = "decomposition_floor"`) calls `compute_sealed_dump_floor` whenever `basis_evidence` cites a `sealed_dump` ref, rejecting legacy `.npz` or unverified/unquantized dumps as `fail` (`basis_insufficient` + `input_quantization_confounded`).

---

## 2. `#6925` — `WP12c` `torch_default_dtype` Capture & `float64` Silent-`float32` Fallback Guard

### 2.1 Problem Statement
In `bjing2016/ProDiT@2de7036f` (`openprot/model/gmha.py:64-87`), helpers allocate `torch.linspace(...)` in the global default dtype; calling `model.to(torch.float64)` silently computes `float32` RoPE/sinusoidal frequencies unless `torch.set_default_dtype(torch.float64)` is active around execution (`dump_goldens.py:_default_dtype_guard`).

### 2.2 `_read_torch()`, `_read_jax()`, and Real-PyTorch Verification
Update `src/bathos/parity/compared_call.py`:
- Extend `_RUNTIME_FIELDS`:
  ```python
  _RUNTIME_FIELDS: dict[str, tuple[str, ...]] = {
      "jax": (
          "x64_enabled",
          "default_matmul_precision",
          "xla_flags",
          "platform",
          "device_kind",
          "default_device",
      ),
      "torch": (
          "deterministic_algorithms",
          "deterministic_algorithms_warn_only",
          "tf32_matmul",
          "tf32_cudnn",
          "default_dtype",
          "cuda_initialized",
          "device_kind",
      ),
      "numpy": (),
  }
  ```
- Implement `_read_torch()` (stdlib-only via `sys.modules["torch"]`, never initializes CUDA):
  - `deterministic_algorithms`: `bool(mod.are_deterministic_algorithms_enabled())`.
  - `deterministic_algorithms_warn_only`: `bool(mod.is_deterministic_algorithms_warn_only_enabled())`; if `AttributeError` on PyTorch `< 2.0`, return `{"status": "not_applicable", "reason": "attr_unavailable"}`.
  - `tf32_matmul` & `tf32_cudnn` (PyTorch 2.9+ deprecation-safe precedence):
    - First inspect `getattr(mod.backends.cuda.matmul, "fp32_precision", None)` / `getattr(mod.backends.cudnn, "fp32_precision", None)` (or `conv.fp32_precision`): if string, `"tf32"` -> `True`, `"ieee"`/`"highest"` -> `False`.
    - Else read `mod.backends.cuda.matmul.allow_tf32` / `mod.backends.cudnn.allow_tf32` inside `warnings.catch_warnings()` (suppressing PyTorch 2.9+ deprecation warnings without mutating process filters globally!).
  - `default_dtype`: `_scrub(str(mod.get_default_dtype()), "default_dtype")` -> e.g. `"torch.float32"`, `"torch.float64"`.
  - `cuda_initialized`: `bool(mod.cuda.is_initialized())` (guaranteed non-initializing in PyTorch).
  - `device_kind`:
    - If `cuda_init is True`: `_scrub(str(mod.cuda.get_device_name(mod.cuda.current_device())), "device_kind")` -> `{"status": "captured", "value": ...}`.
    - If `cuda_init is False`: `{"status": "not_applicable", "reason": "cuda_not_initialised"}` (so CPU-only runs stay `runtime_complete = True`).
- Add `default_device` to `_read_jax()`:
  - Read `dev = getattr(mod.config, "jax_default_device", None)`. If `dev is None`: `{"status": "not_applicable", "reason": "unset"}`; else `_scrub(str(getattr(dev, "platform", dev)), "default_device")`. Does not initialize any backend.
- **Verification milestone:** Run `uv run --extra torch pytest tests/test_parity_compared_call.py` checking every attribute against real `torch`, remove `UNTESTED AGAINST REAL TORCH` comment (`compared_call.py:198-202`), and set `out["torch"]["attribute_names"] = "verified_against_real_torch"`. Update stub fixtures in `tests/test_parity_compared_call.py:111-128`.
- **Outer-wrapper invariant:** Document prominently in `compared_call`, `sealed_dump_arm`, and spec §6.1 that `torch.set_default_dtype` / `jax.default_matmul_precision` / `jax.default_device` guards MUST wrap outside `cc.call(...)` and `sealed_dump_arm(...)`. Provide optional stdlib helper `@contextmanager def torch_default_dtype_guard(torch_mod, dtype)` in `compared_call.py`.

### 2.3 Schema & Grader G07 `float64` Silent-`float32` Guard
- **Schema (`src/bathos/parity/schema.py`):** Add `"torch_default_dtype"` to `STANDARD_POOL_CRITICAL_1_0_0`. Keep existing declarations without it G01-valid (`pool_critical` is an explicit `list[str]`).
- **Grader interface (`src/bathos/parity/grader_env.py` & `grader.py`):**
  - Update `grader_env.check_cell(...)` signature with backward-compatible optional kwargs:
    ```python
    def check_cell(
        *,
        usable_manifests: Sequence[Mapping[str, Any]],
        runs_by_id: Mapping[str, Run],
        store_root: Path | str,
        declaration: Mapping[str, Any] | None = None,
        ref_kind: str = "",
        pairing: str | None = None,
        cache: dict[Any, Any] | None = None,
        plan_cell: Mapping[str, Any] | None = None,
        declared_kind: str | None = None,
        dump_sha256: str | None = None,
    ) -> CellEnvFindings:
    ```
    Pass `plan_cell=plan_cell`, `declared_kind=declared_kind`, `dump_sha256=...` at `grader.py:1315-1323`. Existing tests calling `check_cell` without these kwargs degrade safely (inspecting manifest array descriptors and `tolerance_ref`).
  - Factor tolerance matching (`_select_tolerance`) into a shared helper imported by both `grader.py` and `grader_env.py` so both agree identically on `applies_to` and `dtype` aliases.
- **Two cleanly separated dtype predicates:**
  1. `cell_requires_float64(plan_cell, declaration, usable_manifests) -> bool` (used ONLY by `#6925`):
     True if matched tolerance `dtype` normalizes to `float64`, OR `plan_cell["knob_setting"].get("dtype")` normalizes to `float64`, OR (when neither sets a dtype, e.g., `bitwise`) any array descriptor in `usable_manifests` (`ours_arrays` or `reference_arrays`) has normalized dtype `"<f8"`.
  2. `cell_tolerance_spec_for_gpu(...)` (used ONLY by `#6926`):
     Resolves `(tol_dtype, atol, rtol)` strictly from the cell's matched tolerance against compared array dtypes (never conflating knob `float64` onto a `float32` tolerance).
- **G07 enforcement (`src/bathos/parity/grader_env.py`):**
  - `FLAG_TORCH_DEFAULT_DTYPE_MISMATCH = "torch_default_dtype_mismatch"`
  - `FLAG_TORCH_DEFAULT_DTYPE_ABSENT = "torch_default_dtype_absent"`
  - Add `"torch_default_dtype"` to `PARTIALLY_APPLIED["G07"]`.
  1. **Live torch (`"torch" in declared_frameworks[side]`):** When `cell_requires_float64` is True, every compared-call record on `side` MUST carry `torch.fields.default_dtype == {"status": "captured", "value": "torch.float64"}`. Missing/non-captured -> `FLAG_TORCH_DEFAULT_DTYPE_ABSENT`; wrong value -> `FLAG_TORCH_DEFAULT_DTYPE_MISMATCH` -> `env_partial`.
  2. **`sealed_dump.v1` reference (`ref_kind == "sealed_dump"` and `"torch" in declared_frameworks["reference"]`):**
     When `cell_requires_float64` is True:
     - Inspect the dump's store entry. If legacy `PK\x03\x04` raw `.npz`, skip cleanly (preserve Ring 0 backward compatibility).
     - For `sealed_dump.v1`, resolve arm from leaf key (`ref_key.rsplit("/", 1)[-1]` starting with `f64_` -> normalized `float64` arm in `arm_runtimes`; also match normalized `arm_runtimes["float64"]` when `reference_members` is omitted; fall back to `producer["runtime"]` only for single-arm dumps).
     - **Fail closed:** Require `torch.status == "captured"` and `default_dtype == {"status": "captured", "value": "torch.float64"}`. Missing/absent/`not_applicable` `torch` block -> `FLAG_TORCH_DEFAULT_DTYPE_ABSENT`; wrong value -> `FLAG_TORCH_DEFAULT_DTYPE_MISMATCH` -> `env_partial`.

---

## 3. `#6926` — `G07`/`WP12c` Deterministic GPU Ops & TF32 Check on `bitwise` / Tight-ULP Cells

### 3.1 Problem Statement
In `AE-30b`, 100% AST-identical JAX code (`leaf_hash` `bf1c1ff4...`) on H200 with `jax.default_matmul_precision("highest")` failed an 8-ULP `atol` check (diverging 9–31 float32 ULPs) because `XLA_FLAGS` omitted `--xla_gpu_deterministic_ops=true`, while CPU fp32 `score` matched `0.000000`. Existing G07 captures runtime fields but never verifies GPU determinism or TF32 flags on tight-ULP or `bitwise` GPU cells.

### 3.2 Exact GPU Detection, Flag Parsers, and Anti-Spoofing (in `grader_env.py`)

1. **GPU side detection (per compared-call record, multi-device accurate):**
   - `is_jax_gpu(runtime_block)`:
     First check `fields.get("default_device")`: if `status == "captured"` and `value` is non-empty, return `str(value).strip().lower() in {"gpu", "cuda", "rocm"}` (so `with jax.default_device(cpu_device):` in mixed CPU/GPU scripts like `tier1_goldens.py:122` returns `False`, and non-GPU accelerators like TPU are not misclassified as GPU). Otherwise check `fields.get("platform")`: GPU iff `status == "captured"` and `str(value).strip().lower() in {"gpu", "cuda", "rocm"}`.
   - `is_torch_gpu(runtime_block)`:
     - If `fields.get("cuda_initialized")` has `status == "captured"`: return `value is True`.
     - Else if `fields.get("device_kind")` has `status == "captured"` and non-empty value: return `"cpu" not in str(value).lower()`.
     - **Pre-`#6926` legacy fallback (`cuda_initialized` & `device_kind` both missing):** cross-check the run's static `env_blob` (`accelerators.driver.status == "captured"` or non-empty `scheduler.fields.SLURM_JOB_GPUS` / `SLURM_GPUS_ON_NODE`). If GPU hardware was present on a tight-ULP/`bitwise` cell, emit `FLAG_GPU_RUNTIME_UNVERIFIED = "gpu_runtime_unverified"` (`env_partial`, `inconclusive` on `pass`) so pre-`#6926` torch GPU records fail closed instead of silently passing!
2. **`xla_gpu_deterministic_ops_enabled(xla_flags: str | None) -> bool`:**
   - None/empty -> `False`.
   - Split via `shlex.split` (fallback `.split()` on `ValueError`).
   - Left-to-right **last-flag-wins**:
     `--xla_gpu_deterministic_ops`, `--xla_gpu_deterministic_ops=true|1` -> `True`;
     `--xla_gpu_deterministic_ops=false|0`, `--noxla_gpu_deterministic_ops` -> `False`;
     also handle space-separated `--xla_gpu_deterministic_ops true|false|1|0`.
3. **Post-launch `XLA_FLAGS` anti-spoofing (`#489` #9):**
   Compare launch-time `env_blob["env"]["values"].get("XLA_FLAGS")` against `compared_call` `runtime.jax.fields.xla_flags`: for `ours` (and same-process `reference`), read from `run.env_blob_sha256` (or `env_blob_inline`); for `live` `reference` with `_process_mode(manifests) == "separate_process"`, read from the manifest's `ref_env_blob_sha256` blob. If `compared_call` reports `--xla_gpu_deterministic_ops=true` while the corresponding launch-time `env_blob` did not enable it (script mutated `os.environ["XLA_FLAGS"]` after JAX backend initialization!), emit `FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH = "xla_flags_mutated_post_launch"` AND `FLAG_GPU_NONDETERMINISTIC_OPS` (`env_partial`).
4. **JAX TF32 risk:** On `float32` / `bitwise` GPU cells, require `default_matmul_precision` `status == "captured"` and `str(val).strip().lower() in {"highest", "float32"}`.
5. **Torch GPU determinism & TF32 (fail closed on missing `warn_only`):**
   - Strict determinism satisfied iff:
     `deterministic_algorithms == {"status": "captured", "value": True}` **AND**
     (`deterministic_algorithms_warn_only == {"status": "captured", "value": False}` OR (`status == "not_applicable"` and `reason == "attr_unavailable"` for PyTorch `< 2.0`)).
     Missing, `absent`, or `value is True` -> `FLAG_GPU_NONDETERMINISTIC_OPS`.
   - TF32 disabled iff `tf32_matmul == {"status": "captured", "value": False}` AND `tf32_cudnn == {"status": "captured", "value": False}`.

### 3.3 Non-Arbitrary, `eps_dtype`-Grounded Tight-ULP Thresholds

IEEE-754 machine epsilons: `float16 = 2**-10 (~9.77e-4)`, `bfloat16 = 2**-7 (~7.81e-3)`, `float32 = 2**-23 (~1.192e-7)`, `float64 = 2**-52 (~2.220e-16)`.
- `TIGHT_ULP_EPS_MULTIPLE = 100.0` (catches `AE-30b` 8-ULP `~9.5e-7` and any sub-`1.19e-5` `float32` cell while leaving `1e-4` model tolerances untouched).
- `TF32_RTOL_ATOL_FLOOR = 1e-2` (10× TF32 unit roundoff `2**-10 ≈ 9.77e-4`).
- `ATOL_ZERO_RTOL_TIGHT_CEILING = 1e-3` (closes the `atol=0, rtol=1e-3` `AND` loophole).
- **Predicates (evaluated only on resolved `(tol_dtype, atol, rtol)`; if tolerance is missing, `grader.py` already fails `tolerance_missing`):**
  - `requires_gpu_deterministic_ops(declared_kind, tol_dtype, atol, rtol)`:
    - `True` if `declared_kind == "bitwise"`.
    - For `declared_kind == "within_tolerance"`:
      - If `tol_dtype` is integer/bool (`int*`, `uint*`, `bool`): `True` iff `atol == 0 and rtol == 0`.
      - If `tol_dtype` is floating (`float16`, `bfloat16`, `float32`, `float64`, `complex*`): `True` iff `(atol <= 100.0 * eps(tol_dtype) and rtol <= 100.0 * eps(tol_dtype))` **OR** `(atol == 0 and rtol <= ATOL_ZERO_RTOL_TIGHT_CEILING)`.
  - `requires_gpu_tf32_disabled(declared_kind, tol_dtype, atol, rtol)`:
    - `True` if `declared_kind == "bitwise"`, OR (`declared_kind == "within_tolerance"` and `tol_dtype in {"float32", "complex64"}` and `max(atol, rtol) < TF32_RTOL_ATOL_FLOOR`).

### 3.4 Verdict & Reporting Semantics (Coherent with G07)
- Flags: `FLAG_GPU_NONDETERMINISTIC_OPS = "gpu_nondeterministic_ops"`, `FLAG_GPU_TF32_ENABLED = "gpu_tf32_enabled"`, `FLAG_GPU_RUNTIME_UNVERIFIED = "gpu_runtime_unverified"`, `FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH = "xla_flags_mutated_post_launch"`.
- Add `"gpu_determinism"` and `"gpu_tf32"` to `PARTIALLY_APPLIED["G07"]`.
- `pass` + any G07 flag -> downgraded to `inconclusive` (`env_partial`); `fail` + any G07 flag -> keeps `fail` and surfaces diagnostic flag(s) in `result.json` & T2 report. Applies to both live sides and `sealed_dump.v1` GPU producers.

---

## 4. `#6927` — `WP03a`/`WP04` Prospective Pre-Conversion Weights & Strict Placeholder Refusal

### 4.1 Part A: Pre-Conversion Source-Weight Pinning (`pending_conversion`)

1. **Separated status vocabularies (`src/bathos/parity/schema.py`):**
   ```python
   WEIGHTS_CHECKPOINT_STATUSES_GRADABLE = frozenset(
       {"rederived", "attested_only", "attested_only_source_deleted"}
   )
   WEIGHTS_CHECKPOINT_STATUSES = WEIGHTS_CHECKPOINT_STATUSES_GRADABLE | {"pending_conversion"}
   ```
   - `grader.py:186`, `report.py:32,400,911`, `badge.py:18,298`, and `schema.py:1425` (`validate_result_structure`) ALL check against **`WEIGHTS_CHECKPOINT_STATUSES_GRADABLE`** so `"pending_conversion"` can NEVER enter a graded result, report, or badge!
2. **`[implementation.weights]` validation (`schema.py` & `src/bathos/schemas/parity_declaration.v1.json`):**
   - If `source_checkpoint_status == "pending_conversion"`:
     - Required: `attested_source_checkpoint` (non-empty str), `attested_source_checkpoint_sha256` (valid non-placeholder 64-hex sha256).
     - Optional: `weights_lock_path`, `weights_lock_sha256` (64-hex), `source_leaf_hash` (64-hex), `hf_repo`, `hf_revision`, `provenance_note`.
     - Forbidden: `artifact_path`, `artifact_sha256` (`G01_FORBIDDEN_FIELD`).
   - If `source_checkpoint_status in WEIGHTS_CHECKPOINT_STATUSES_GRADABLE`:
     - Required: `artifact_path`, `artifact_sha256`, `source_checkpoint_status`.
     - Optional: `attested_source_checkpoint`, `attested_source_checkpoint_sha256`, `weights_lock_path`, `weights_lock_sha256`, `source_leaf_hash`, `manifest_path`, `conversion_script`, `conversion_script_sha256`, `conversion_command`, `hf_repo`, `hf_revision`, `provenance_note`.
   - Update `src/bathos/schemas/parity_declaration.v1.json:53-66` with Draft 2020-12 `if/then/else` matching those two branches and listing all optional fields cleanly.
3. **Grader hard gate (`grader.py:_verify_implementation_weights`):**
   Unconditionally raise `ParityGradeError` whenever `[implementation.weights].source_checkpoint_status == "pending_conversion"`, directing the user to complete weight conversion and run `bth parity amend`.
4. **Pre-results `amend` (`phase = "pre_results"`) with anti-bypass gate & zero test regression (`schema.py`, `amend.py`, `grader.py`):**
   - Keep `schema.py:1207-1209` (`reason`, `judgement_id`, `derived_from_observation` required on confirmatory `[amendment]`) **100% unchanged** when `[amendment].phase` is absent or `"post_results"`, preserving `tests/test_parity_schema.py:388-395` AND keeping post-results confirmatory amendments strictly locked down.
   - Add closed optional field `[amendment].phase` in `{"pre_results", "post_results"}` (default `"post_results"`): when `phase == "pre_results"`, `validate_declaration` requires non-empty `reason`, while `judgement_id` and `derived_from_observation` are optional.
   - **Matching JSON Schema update (`src/bathos/schemas/parity_declaration.v1.json:202-206`):** Update `"amendment"` with `"required": ["reason"]`, explicit `"properties"` (`"phase": {"type": "string", "enum": ["pre_results", "post_results"]}`, `"reason"`, `"judgement_id"`, `"derived_from_observation"`), and Draft 2020-12 conditional constraint (`if` `phase == "pre_results"` -> require `["reason"]`; `else` -> require `["reason", "judgement_id"]`) so `jsonschema.validate(decl, parity_declaration.v1.json)` matches `validate_declaration()` for both pre-results and post-results amendments!
   - In `amend.py`:
     - When `results_seen is True` in `confirmatory` mode: refuse `phase = "pre_results"` and require a valid WP14 `amend` judgement (`judgement_id` + non-empty `observed` / `derived_from_observation`).
     - When `results_seen is False`: emit `[amendment].phase = "pre_results"` unless a complete post-results `amend` judgement was explicitly supplied (if a `judgement_id` is passed pre-results, validate it exists, is non-superseded, and has non-empty rationale, without requiring `observed`).
   - **Anti-bypass gate in `grader.py`:** When grading a confirmatory declaration carrying `[amendment].phase == "pre_results"`, verify `not first_has_prior_runs` AND (`results_start is None` or `graded_decl_entry.appended_at < results_start`). If any run started before (or `prior_runs` existed before) this version was ledgered, raise `ParityGradeError` (`"pre_results amendment cannot apply after results exist"`).
   - **Verified `registration` axis interaction:** When `v1` (`pending_conversion`) is declared, converted, and pre-results amended to `v2` (`rederived`) before any run starts, `registered_declaration_sha` returns `v2`, so `v2`'s `registration` axis evaluates cleanly to **`prospective`**. (`dual_display_result` at `grader.py:1696` remains untouched for PR 1 to preserve `test_parity_grader_core.py:477`; see Open Decision #3 for whether WP55/r12 should suppress `dual_display_result` when `registration == "prospective"` per §3.17.3 L1794.)

### 4.2 Part B: Strict Placeholder Refusal vs `validate --draft`

- **`detect_placeholders(data: Mapping[str, Any]) -> list[ValidationIssue]` (`schema.py`, code `G01_PLACEHOLDER`):**
  1. **Low-entropy / sentinel hex digests** on hash, commit, and `supersedes` fields (`registry.registry_id`, `reference[*].identity.{dump_sha256, upstream_commit, commit, artifact_sha256, dataset_sha256, base_result_sha256, weights_sha256}`, `implementation.weights.{artifact_sha256, attested_source_checkpoint_sha256, weights_lock_sha256, source_leaf_hash, conversion_script_sha256, hf_revision}`, `cell_plan[*].corpus_sha256`, `tolerance[*].basis_evidence.dump_sha256`, and 12-hex suffix of `parity.supersedes`):
     Reject if:
     - `len(set(h)) == 1` (`0000...`, `ffff...`, `1111...`, `aaaa...`),
     - starts or ends with `"0"*8` (catches `000...0001`, `abc...00000000`),
     - consists of repeating 2-, 4-, or 8-char hex motifs (e.g., `deadbeef*8`, `1234*16`),
     - contains 8+ sequential hex chars (`01234567`, `abcdef01`).
  2. **Sentinel `judgement_id` / `permitted_use_basis`** across `use`, `cell_plan[*].incompatibility.fallback_use`, `use[*].precision_amplification.fallback_use`, `tolerance`, `waiver`, `amendment`, `reference`: reject `^jdg_0{12,}[0-9a-f]{0,4}$`.
  3. **Pending / sentinel tokens on structured pin/binding fields ONLY** (never scanned on free-text prose `purpose`, `quantity`, `reason_text`, `provenance_note`):
     Scanned fields: `reference[*].identity.{producer_run_id, producer_record_id, transcription_run_id, base_record, commit, upstream_commit, repo, package, entrypoint}`, `implementation.repo`, `implementation.weights.{artifact_path, attested_source_checkpoint, hf_repo}`, `use[*]` + both `fallback_use` shapes (`.metric.impl`, `.negative_control.impl`, `.decision_function`), `tolerance[*].basis_evidence.run_id`.
     Refused tokens:
     - Token/prefix/suffix matches `(?:^|[:/@._-])(pending|todo|tbd|fixme|changeme|placeholder|unknown)(?:$|[:/@._-])`, `@deadbeef`, `<[^>]+>` angle-bracket template placeholders (e.g. `<sha256>`, `<run>`),
     - Run-ID-specific sentinels (`^run_0+$`, `^synthetic$` on run ID fields only — never matching substring `"synthetic"` in repos/filenames!),
     - Scaffold URLs (`github.com/example`, `example.com`, `example.org`).
- **`validate_declaration(data, *, allow_draft: bool = False)`:** Default strict (`allow_draft=False`); `allow_draft=True` skips `detect_placeholders`.
- **CLI / API:**
  - `bth parity validate <path> [--draft] [--json]`: strict by default (`G01_PLACEHOLDER` hint points to `--draft`); `--draft` checks structural G01/G02 + prints/returns `placeholders`.
  - `bth parity declare` and `bth parity amend`: always `allow_draft=False` (no `--draft` flag).
  - MCP note: `mcp.py` has no `parity_validate_tool` or `parity_declare_tool`; Wave 1 keeps `parity_amend_tool` strict and adds no new MCP tools.
- **Test-suite migration scope:** `rg` across `tests/` found **19** parity test/helper files using `0*64`/`1*40`/`a*40`/`jdg_0000`/`@deadbeef`/`example.com` literals plus 50+ `render_declaration_scaffold()` calls (including `tests/test_parity_schema.py:417`, which will assert `--draft` passes `render_declaration_scaffold()` while strict `validate`/`declare` refuse it). Update synthetic test fixtures to realistic non-sentinel digests/IDs.

---

## 5. `#6928` — `WP12a`/`WP19` `bathos_commit` & Parity Capability Stamp Against Cluster Version Skew

### 5.1 Stdlib-Only Identity & Capability Registry (`src/bathos/runtime_info.py`)
Zero imports from `duckdb`, `pyarrow`, `cisternal`, `numpy`, `jax`, or `torch`:
- `PARITY_RING = 1`
- `PARITY_CAPABILITIES = ("parity_amend_wp04", "parity_anchoring_wp19", "parity_audit_wp02", "parity_compared_call_wp12c", "parity_env_capture_wp12a", "parity_exit_shim_wp56", "parity_gpu_determinism_g07", "parity_sealed_dump_v1", "parity_strict_declare_wp03a", "parity_torch_dtype_g07")`
- `BathosIdentity` (`version`, `commit`, `commit_dirty`, `commit_source`, `parity_ring`, `capabilities`, `.to_dict()`).
- `get_bathos_identity()` (`@lru_cache(maxsize=1)`):
  1. Attempt `importlib.metadata.distribution("bathos")` (catch `PackageNotFoundError` cleanly so `PYTHONPATH=src` falls through to step 3!).
  2. If `direct_url.json` has `vcs_info.commit_id` (`uv tool install git+...` on clusters) -> `commit_source="direct_url_vcs"`, `commit_dirty=False`.
  3. Else if `direct_url.json` has `dir_info.editable` **OR** `PackageNotFoundError`: locate git root above `Path(direct_url_file_path)` or `Path(__file__).resolve()`, run bounded (`timeout=2.0`, scrubbed `GIT_*` env, `start_new_session=True`) `git rev-parse HEAD` & `git status --porcelain --untracked-files=no` -> `commit_source="editable_git"`.
  4. Else -> `commit=None`, `commit_dirty=None`, `commit_source="wheel_release"`. Never raises.

### 5.2 Stamping Across `envcap_probe`, `env_capture`, `runner`, and `grader`
1. **`src/bathos/envcap_probe.py`:** In `probe_mode == "all"`, add `_bathos_dist_facts()` (never imports `bathos`!): inspect BOTH `importlib.util.find_spec("bathos")` AND `importlib.metadata.distribution("bathos")`, recording `installed`, `dist_installed`, `version`, `direct_url`, `module_path`, `module_in_record`, and `editable_git_commit` (running git only if `module_path` is editable/under a git tree).
2. **`src/bathos/env_capture.py`:** Add top-level `"bathos"` group in `parts`:
   ```python
   child_bathos = (
       state.get("bathos")
       if isinstance(state, dict) and "bathos" in state
       else {"status": probe_status}
   )
   parts["bathos"] = {
       "status": "captured",
       "launcher": get_bathos_identity().to_dict(),
       "child": child_bathos,
   }
   ```
   Do **NOT** add `bathos.*` to `POOL_CRITICAL_STATIC`.
3. **`src/bathos/runner.py`:**
   - Put `bathos_id = get_bathos_identity().to_dict()` into `initial_meta["bathos"]`.
   - At `runner.py:3268+` (where script result JSON replaces `metadata`), **unconditionally** merge `_with_metadata_key(metadata, "bathos", bathos_id)` back for ALL runs (parity and non-parity alike), so `Run.metadata["bathos"]` survives script result writes and `env_capture = "off"`.
4. **`src/bathos/parity/grader.py`:**
   In `evidence_runs_summary` (`grader.py:1648-1665`), extract `bathos_commit` and `bathos_version` from the **recorded** run's `run.metadata["bathos"]` / `env_blob["bathos"]["launcher"]` and include them in `evidence_runs[i]` **ONLY when non-None** — leaving pre-`#6928` `result.json` outputs byte-identical under `--verify`.

### 5.3 3-Layer Fail-Fast Cluster Skew Defense
1. **`bth capability-probe` CLI + extended `capability_probe_tool` (`capability.py`, `cli_cyclopts.py`, `mcp.py`):**
   - Add `BathosErrorCode.CAPABILITY_SKEW = "capability_skew"` AND its mandatory `RESOLUTION_HINTS` entry in `src/bathos/errors.py:264`.
   - Add `--require-parity-ring`, `--require-capabilities`, `--require-commit`, `--json` to `bth capability-probe` (`cli_cyclopts.py`). **DuckDB isolation:** when ANY `--require-*` flag is passed (including from SLURM wrappers), short-circuit via `runtime_info.get_bathos_identity()` WITHOUT importing `bathos.index` or opening `bathos.db`.
2. **`bth submit` pre-launch guard (`src/bathos/cluster.py`, `src/bathos/cli_cyclopts.py`):**
   - Update `cli_cyclopts.discover_submit_sidecars` (`cli_cyclopts.py:880-907`) to tokenize single-string shell commands via `shlex.split` before scanning for `.py` tokens, so single-string `bth submit` invocations never skip parity sidecar detection.
   - Update `cluster.py:build_submit_command` when a parity-bound sidecar (`[parity].record` set) is detected:
     - Derive the probe executable from the command's leading `bth` (`.../bth`) or `<python> -m bathos` token when present, else `bth`.
     - Build `<probe_cmd> capability-probe --require-parity-ring <N> --require-capabilities <csv>[ --require-commit <sha>]`.
     - **Fix shell `env` and `;`/`||` precedence:**
       - For multi-token commands: emit `<probe_cmd> && env <env_pairs> <shlex.join(tokens)>` (so `env` binds to the wrapped command, NOT to `capability-probe`).
       - For single-string shell commands: group `body` and apply `export` inside `{ ... }` (omitting `export` when `env_pairs` is empty) so `;` / `||` never bypass the `&&` gate and `BTH_LOG_MODE=1`/`BTH_PROJECT_ID` reach all inner commands:
         `<probe_cmd> && {\nexport <env_pairs>;\n<body>\n}` (or `<probe_cmd> && {\n<body>\n}` when `env_pairs` is empty).
   - Pre-`#6928` stale remote `bth` (`0.18.0`) lacks `capability-probe` and fails immediately (<0.5s, exit 2) BEFORE running Python/JAX/CUDA.
3. **`bth run` fail-fast gate (`src/bathos/sidecar.py`, `src/bathos/runner.py`):**
   - Extend `PARITY_SIDECAR_KEYS` (`sidecar.py:952`) to `frozenset({"record", "declaration", "min_parity_ring", "required_capabilities", "allow_child_version_skew"})`.
   - Default required ring = `1` and capabilities = `PARITY_CAPABILITIES` for any parity-bound sidecar (`sidecar.parity_record` set, unless `--no-sidecar`); allow env overrides `BTH_REQUIRE_PARITY_RING`, `BTH_REQUIRE_PARITY_CAPABILITIES`, `BTH_REQUIRE_BATHOS_COMMIT`.
   - **Check 1 (pre-probe, pre-spawn):** Validate `get_bathos_identity()` against required ring/capabilities/commit. On failure, refuse immediately with `BathosErrorCode.CAPABILITY_SKEW` and actionable install command.
   - **Check 2 (post-probe, pre-child-script spawn on parity-bound runs):**
     - If `sidecar.parity_record` is set and `epistemic_class == "confirmatory"`, refuse `env_capture = "off"` unless capture runs cleanly (`runner.py:2169` already enforces capture on non-exploratory runs; refuse explicit `--no` bypasses).
     - Inspect `env_capture.blob["bathos"]["child"]` (never assuming `installed == False` when `_run_probe` failed!). If child `bathos` IS present (`installed == True` via `distribution` OR `find_spec`):
       - Require non-shadowed provenance unless editable commit matches launcher (`module_in_record is False` and commit != launcher -> refuse `CAPABILITY_SKEW`).
       - When launcher has a known commit, resolve child's commit (`direct_url.vcs_info.commit_id` or `editable_git_commit`) and **fail fast if child's commit is `None` (e.g., stale Ring 0 `0.18.0` wheel!) OR differs from launcher's commit**.
       - Reject `[parity].allow_child_version_skew = true` in `confirmatory` mode (only allowed for exploratory/compat tests).

---

## 6. `#6929` — `agentic-parity-paper` (`spec/r11-draft`) Coherence Edits

Exact section-by-section edits to `/home/marielle/projects/agentic-parity-paper/.praxia/docs/specs/261123_parity-evidence-standard-epic.md` (currently `bf3d065`):

| Target Section | Anchor Line(s) in `bf3d065` | Spec Change Required | Corresponding `bathos` Ticket |
|---|---|---|---|
| **§3.2** Schema & Weights | L403–411, L453–473 | Document `source_checkpoint_status = "pending_conversion"` (requires `attested_source_checkpoint` + `attested_source_checkpoint_sha256`, forbids `artifact_path`/`artifact_sha256`, refused at `bth parity grade` until amended; pre-results `amend` uses `phase = "pre_results"` gated strictly before `results_start`). Document strict placeholder refusal in `validate`/`declare`/`amend` vs `bth parity validate --draft`. | `#6927` |
| **§3.3 & §3.7** `sealed_dump` & Floors | L559, L1008–1014 | Document `sealed_dump.v1` manifest (`write_sealed_dump` stdlib writer, multi-case `<case>/<array_key>` keys, `producer_digest`, legacy raw `.npz` compatibility) and mandatory `input_quantization = "quantized_to_lower_arm"` bit-exact IEEE-754 widening contract for any `decomposition_floor` (refusing legacy `.npz` and unquantized dumps). | `#6924` |
| **§3.17.5** V procedure (`floor_rtol`) | L1862–1867 | Refine `floor_rtol` denominator rule to mask `|a_high| >= max(floor_atol, eps_low)` (preventing `floor_rtol` blowup inside the absolute-noise regime when `|a_high| ~ 0`). | `#6924` |
| **§3.11.1 & §3.11.2 G07** | L1225–1234, L1266 | Add `torch_default_dtype` guard on `float64` cells (live + `sealed_dump.v1`, flags `torch_default_dtype_mismatch` / `torch_default_dtype_absent`) and GPU determinism + TF32 checks on GPU `bitwise` / tight-ULP cells (`gpu_nondeterministic_ops`, `gpu_tf32_enabled`, `gpu_runtime_unverified`, `xla_flags_mutated_post_launch` -> `env_partial`). | `#6925`, `#6926` |
| **§6.1, §6.2 & §6.4** Env Capture & Pool-Critical | L2119–2174, L2189, L2219–2242 | Document outer-wrapper ordering on `compared_call`/`sealed_dump_arm` (§6.1), update JAX (`default_device`) & Torch (`deterministic_algorithms_warn_only`, `default_dtype`, `cuda_initialized`, `device_kind`) fields (§6.2), add `torch_default_dtype` to §6.4 default `pool_critical`, and add non-pool-critical `bathos` launcher/child identity group. | `#6925`, `#6926`, `#6928` |
| **§7.3** Anchoring & Cluster Skew | L2273–2299 | Add cluster version-skew protection (`bathos_commit` in env blob & `Run.metadata`, `bth capability-probe`, `bth submit` pre-launch check, `bth run` `CAPABILITY_SKEW` refusal), referencing Decision D-R. | `#6928` |
| **§12.2 & §12.4** Package Specs | L3603–4839, L5100+ (`WP03a` L3603, `WP04` L3655, `WP12a` L3987, `WP12c` L4012, `WP19` L4144, `WP49` L4828) | Add acceptance & negative-control (NC) cases for `#6924`–`#6928`. | `#6924`–`#6928` |
| **§15 & §16** Decisions & Changelog | L5449+ | Record draft owner decisions and `r11`/`r12` changelog entries. | `#6929` |

---

## 7. Implementation Plan (Ordered PR Waves & Verification Matrix)

Execution starts only after owner sign-off on this converged spec.

| Wave | PR Target | Tickets | Primary Files (`bathos` / `paper`) | Verification & Acceptance Gate |
|---|---|---|---|---|
| **Wave 1** | `bathos` PR 1 | `#6927` (`WP03a`/`WP04`) | `src/bathos/parity/schema.py`, `src/bathos/schemas/parity_declaration.v1.json`, `src/bathos/parity/declare.py`, `src/bathos/parity/amend.py`, `src/bathos/parity/grader.py`, `src/bathos/parity/report.py`, `src/bathos/parity/badge.py`, `src/bathos/cli_cyclopts.py`, `src/bathos/mcp.py` (`parity_amend_tool`), **19** test/helper fixture files + scaffold callers | `uv run pytest tests/test_parity_*.py`; pre-results `pending_conversion -> rederived` `amend` yields `prospective`; post-results `phase="pre_results"` blocked by both `amend` and `grader`; `render_declaration_scaffold()` passes `--draft`, fails strict `validate`/`declare` |
| **Wave 2** | `bathos` PR 2 | `#6925` + `#6926` (`WP12c`/`G07`) | `src/bathos/parity/compared_call.py`, `src/bathos/parity/schema.py`, `src/bathos/parity/grader_env.py`, `src/bathos/parity/grader.py`, `tests/test_parity_compared_call.py`, `tests/test_parity_grader_g06_g07.py` | Unit tests + **mandatory real-PyTorch run** (`uv run --extra torch pytest tests/test_parity_compared_call.py`) verifying every `_read_torch()` attribute + `default_dtype` + `AE-30b` regression test + `default_device=cpu` mixed test + post-launch `XLA_FLAGS` mutation NC |
| **Wave 3** | `bathos` PR 3 | `#6924` (`WP49` + G07 dump checks) | `src/bathos/parity/sealed_dump_writer.py` (new, stdlib-only), `src/bathos/parity/npy_stdlib.py` (dup-entry check), `src/bathos/parity/sealed_dump.py`, `src/bathos/parity/grader_env.py`, `src/bathos/parity/grader.py`, `tests/test_parity_sealed_dump.py` | Stdlib-only isolation test (`sealed_dump_writer.py` without `numpy`/`jax`/`torch`), IEEE-754 widening NCs (`-0.0`, NaN, unquantized difference), `compute_sealed_dump_floor` refuses legacy `.npz`, multi-case ProDiT fixture + `sealed_dump.v1` G07 `torch_default_dtype` checks |
| **Wave 4** | `bathos` PR 4 | `#6928` (`WP12a`/`WP19`) | `src/bathos/runtime_info.py` (new, stdlib-only), `src/bathos/prereg_status.py` (`DEFAULT_ANCHOR_TIMEOUT_S`), `src/bathos/capability.py`, `src/bathos/errors.py`, `src/bathos/envcap_probe.py`, `src/bathos/env_capture.py`, `src/bathos/runner.py`, `src/bathos/cluster.py`, `src/bathos/sidecar.py`, `src/bathos/cli_cyclopts.py`, `src/bathos/mcp.py`, `src/bathos/parity/grader.py`, tests | Editable + fake-VCS `direct_url.json` tests, fresh-interpreter `prereg_status` + `runtime_info` stdlib-only tests, `bth run` metadata preservation, `bth submit` wrapper `env` & `;`/`||` tests + single-string sidecar discovery, child Ring 0 wheel refusal NC, full `ruff check src tests`, `ty check src`, `uv run pytest` |
| **Wave 5** | Cross-Host Deploy | `#6924`–`#6928` | Local `uv tool install --force .`, `titanix`, `engaging` via `myxcel` `quicktest` SLURM job | `bth capability-probe --json` reports identical `bathos_commit` & `parity_ring = 1` across local, `titanix`, and `engaging` |
| **Wave 6** | `agentic-parity-paper` PR 5 | `#6929` | `/home/marielle/projects/agentic-parity-paper/.praxia/docs/specs/261123_parity-evidence-standard-epic.md` | Spec edits verified against landed `bathos` PRs 1–4 |

---

## 8. Owner Decisions (Locked 2026-12-03)

1. **A1 (`release/v0.19.0`):** Held (`release-v019` retired) until Waves 1–4 (`#6924`–`#6928`) land; use `#6928` `bathos_commit` + `PARITY_CAPABILITIES` across clusters in the meantime, preserving the 2026-11-30 `test_agent_plugin.py` PyPI-pin rule.
2. **A2 (`#6926` tight-ULP threshold):** Locked at `TIGHT_ULP_EPS_MULTIPLE = 100.0` (plus `atol == 0 and rtol <= 1e-3`, and `atol == 0 and rtol == 0` for integer/bool) in G07 for deterministic GPU ops enforcement.
3. **A3 (`dual_display_result` on pre-results amendments):** Keep `grader.py:1696` unchanged in Wave 1 (preserving `tests/test_parity_grader_core.py:477`); defer suppressing `"as first declared:"` on prospective pre-results amendments (`registration == "prospective"`) to WP55 / `r12`.
4. **A4 (Execution authorization):** Authorized to proceed directly through Waves 1–6 (`#6927` -> `#6925`+`#6926` -> `#6924` -> `#6928` -> cross-host deploy -> `#6929`).

---

## 9. Adversarial Review Resolution Log

### Round 1 (`#489` `challenger-rigor-6924`, `#490` `challenger-coh-6924`) — All 28 Items Resolved in Rev 2
- **`#489` #1 (BLOCKING):** `compute_sealed_dump_floor` now refuses legacy `PK\x03\x04` `.npz` dumps (`SealedDumpError("legacy_npz_unverified_input_quantization")`).
- **`#489` #2 (MAJOR):** Defined `floor_rtol` over `|a_high| >= max(floor_atol, eps_low)` (0.0 if empty), added non-finite/shape/unpaired-stem refusals, aligned §3.17.5 in `#6929`.
- **`#489` #3 (MAJOR):** Default `producer_run_id` now reads `BTH_CHILD_RUN_ID` first (`runner.py:2692`), falling back to `BTH_RUN_ID`.
- **`#489` #4, `#490` #3, #9 (MAJOR/MINOR):** Moved `SealedDumpError` to stdlib-only `sealed_dump_writer.py`, hardened `npy_stdlib.decode_npz` against duplicate zip entries, required `validate_safe_store_segment` on keys/cases, pinned `"arrays.npz"` filename, required `MANIFEST.sha256` coverage of `.npz` + `sealed_dump.manifest.json`, and made `load_sealed_dump_manifest` verify canonical store blob bytes directly.
- **`#489` #5 (MAJOR):** Multi-case `sealed_dump.v1` leaf-key extraction (`rsplit("/", 1)[-1]`), full `fp64`/`float64`/`f64` arm alias normalization, and fail-closed `FLAG_TORCH_DEFAULT_DTYPE_ABSENT` when `torch` block is omitted/non-captured in `sealed_dump.v1`.
- **`#489` #6, `#490` #4 (MAJOR):** Split `cell_requires_float64` from `#6926`'s matched tolerance dtype, updated `grader_env.check_cell` signature + `grader.py:1315-1323` call site, shared `_select_tolerance`, corrected Wave 2 test path to `tests/test_parity_grader_g06_g07.py`.
- **`#489` #7 (MINOR):** Defined PyTorch 2.9+ `fp32_precision` -> `tf32` precedence with scoped warning suppression, documented outer-wrapper ordering on `sealed_dump_arm`.
- **`#489` #8 (BLOCKING):** Fixed `warn_only` fail-open (`status == "captured" and value is False` only) and added `FLAG_GPU_RUNTIME_UNVERIFIED` via `env_blob` cross-check for pre-`#6926` torch records.
- **`#489` #9 (MAJOR):** Added `default_device` to `_read_jax()` for mixed CPU/GPU scripts (`tier1_goldens.py:122`) and added `FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH` cross-check against launch-time `env_blob`.
- **`#489` #10 (MAJOR):** Guarded `eps()` against integer/bool dtypes (`atol == 0 and rtol == 0`) and closed the `atol=0, rtol<=1e-3` loophole.
- **`#489` #11, `#490` #1 (BLOCKING):** Preserved `schema.py:1207-1209` (`test_parity_schema.py:388-395`) and introduced gated `[amendment].phase = "pre_results"` enforced by `amend.py` and `grader.py` against `results_start`; flagged `dual_display_result` nuance in §8 Q3.
- **`#489` #12, `#490` #2 (BLOCKING):** Isolated `WEIGHTS_CHECKPOINT_STATUSES_GRADABLE` across `grader.py`, `report.py`, `badge.py`, and `schema.py:1425`, and specified `parity_declaration.v1.json` Draft 2020-12 `if/then/else` schema.
- **`#489` #13–14, `#490` #5, #7 (MAJOR/MINOR):** Hardened `detect_placeholders` (`supersedes`, fallback uses, patterned hex, separator-aware tokens, scoped `synthetic`), updated test blast radius to 19 files, clarified `mcp.py` scope.
- **`#490` #3 (MAJOR):** Moved `DEFAULT_ANCHOR_TIMEOUT_S` into `prereg_status.py` to remove `duckdb` import from stdlib-only contract.
- **`#489` #15–16, `#490` #5, #6, #8 (BLOCKING/MAJOR/MINOR):** Fixed `bth submit` wrapper `env` precedence & `{ ... }` grouping & executable detection + `discover_submit_sidecars` `shlex.split`, closed `bth run` Check 2 Ring 0 wheel fail-open + `child={"status": probe_status}` + `PARITY_SIDECAR_KEYS` + `RESOLUTION_HINTS[CAPABILITY_SKEW]` + DuckDB-free `bth capability-probe --require-*` + unconditional `runner.py` metadata preservation + conditional `evidence_runs[]` fields for `--verify` byte-invariance.
- **`#490` #10 (MINOR):** Refined §6 citation ranges (`§3.17.5`, `§6.1`, `L3603–4839`).

### Round 2 (`#492` `challenger-coh-6924`, `#493` `challenger-rigor-6924`) — All 3 Items Resolved in Rev 3
- **`#492` #1, `#493` #1 (MAJOR):** Updated `src/bathos/schemas/parity_declaration.v1.json:202-206` `"amendment"` schema with `phase` (`"pre_results" | "post_results"`) and Draft 2020-12 `if/then/else` so pre-results `[amendment]` omitting `judgement_id` passes `jsonschema.validate(...)` while post-results/omitted still requires `["reason", "judgement_id"]`.
- **`#493` #2 (MINOR):** Narrowed `is_jax_gpu` on `default_device` to `str(value).strip().lower() in {"gpu", "cuda", "rocm"}` (matching `platform`, so TPU is not misclassified as GPU); clarified `FLAG_XLA_FLAGS_MUTATED_POST_LAUNCH` cross-checks `ref_env_blob_sha256` for `separate_process` `live` references; omitted `export` line inside `{ ... }` when `env_pairs` is empty.

### Round 3 (`#495` `challenger-rigor-6924`, `#496` `challenger-coh-6924`) — Converged `[APPROVE]`
- Both challengers issued unconditional `[APPROVE]` with zero remaining `[CHALLENGE]` items.
