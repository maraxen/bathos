# Unified Spec: Blast-Radius Range+Regime Sweeps (`#3833`), Regime-Scoped Parity Attestation (`#3831`), and Parity Rule Cards / C2 Rubric (`#3832`)

**Status:** Approved (Rev 3 — Adversarially Converged via `#515`/`#517`; Wave A–C Execution Authorized)
**Baseline:** `bathos` `main` @ `15bb592a1a914c0bf93fae049257b86c5fceab2a` (`v0.18.0`, held per `#6924`–`#6928` Decision A1)
**Origins:** Praxia debts `#3833`, `#3831`, `#3832` (from `261203_aminx-ligandmpnn-crosschain-edges`, `tev #3827`, Praxia lessons `#805` & `#778`), extending `#2686`, `#2946`, `#2322`

---

## §0 Shared Invariants & Plugin Bundle Sync (`#3831`–`#3833`)

1. **Additive, fail-closed compatibility:** Existing `--instrument` exact/defect-ID sweeps (`#2686`), pre-existing `[parity]` sidecars/claims lacking `[parity.regime]`, and existing `agent_assets/corpus/` rule cards keep identical semantics unless the new opt-in fields/flags are used (except pre-existing malformed callers, which raise).
2. **Plugin bundle sync (`tests/test_agent_plugin.py`):** Every wave that modifies `agent_assets/skills/**` MUST regenerate:
   - `src/bathos/agent_plugin.json` via `uv run cisternal assets snapshot --out src/bathos/agent_plugin.json`
   - `plugin/` + `.claude-plugin/marketplace.json` via `uv run bth plugin repo-bundle`
   and pass `tests/test_agent_plugin.py`. Do NOT bump `pyproject.toml` version (`0.18.0`) and NEVER touch `src/bathos/export.py` or `~/.bth/catalog`.
3. **Ordered PR Waves:**
   - **Wave A (`#3833`):** PEP 440 specifier ranges + ad-hoc `--where` regime predicates + full 7-anchor CLI/MCP wiring on `bth blast-radius` + `bathos-blast-radius` skill docs (+ this spec doc).
   - **Wave B (`#3831`):** `[parity.regime]` parsing, `Run.metadata["parity_regime"]` persistence across BOTH `compact.py` AND `runlog/fold_runs.py`, canonical regime compatibility checks in `validate_claim`, `attest_parity` (F4), `parity_confound_check` (F2), `conclude_campaign`, `sprint_audit` Signal 13, `authoring/` models+renderer, and `bathos-literature-parity` + `bathos-campaigns` skill docs.
   - **Wave C (`#3832`):** `PRTY-001`..`PRTY-003` corpus rule cards backed by real `check_parity_*` functions in `src/bathos/linter.py` (satisfying the 1:1 `tests/test_corpus.py:226-246` bijection), `has_parity` in `CONTEXT_COLUMNS` + `build_context` (`corpus.py`), C2 literature-parity templates, and `bathos-rigor-gates` cross-path equivalence docs.

---

## §1 `#3833` — PEP 440 Ranges & Ad-Hoc Regime Predicates on `bth blast-radius --instrument`

### 1.1 Instrument Specifier Resolution (`src/bathos/blast_radius.py:960-1002`)
Extend `_resolve_instrument_spec(instrument: str, project_root: Path)` return shape to:
`(pkg: str, target_version: str | None, specifier: SpecifierSet | None, defect_entry: Any | None)`.

Dispatch precedence for `val = instrument.strip()`:
1. **Scoped defect ID (`pkg:defect_id`):** Contains `:` and not `://` -> preserve existing lookup in `.bth/instruments/<pkg>.toml` / user registry.
2. **Exact pin `@` (`pkg@ver_or_commit`):** Split on `@`, reject empty pkg/ver with `ValueError`, return `(pkg, ver, None, None)`.
3. **Specifier expressions & `===` (`pkg<op><spec>[,<op><spec>...]`):**
   - Detect earliest PEP 440 operator token (`===`, `~=`, `<=`, `>=`, `!=`, `<`, `>`, `==`) at index `>= 1` (`pkg` left side, `spec_str` right side including operator).
   - **Single `==` without wildcards or commas** (e.g. `aminx==0.5.5`, `aminx==a1b2c3d`): preserve exact `target_version = rhs` (`(pkg, rhs, None, None)`) so existing SHA-prefix/non-PEP fallback works unchanged.
   - **Arbitrary `===`, `~=`, `<=`, `>=`, `!=`, `<`, `>`, compound commas `,`, or `==` with `*` wildcard** (e.g. `aminx<0.5.6`, `aminx==0.5.*`, `aminx>=0.2.0,<0.5.6`, `aminx===0.5.5`):
     - Reject `[extras]` clearly (`"[" in pkg or "]" in pkg` -> `ValueError("package extras syntax '[...]' is not supported in --instrument; pass the distribution name cleanly")`).
     - Validate `pkg` matches `^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$` (else `ValueError`, rejecting e.g. `---<0.5`).
     - Validate `spec_obj = SpecifierSet(spec_str, prereleases=True)` eagerly so malformed specifiers (e.g. `aminx<>0.5`, `aminx>=`, `aminx<0.5.6,`) raise `ValueError` immediately before scanning runs.
     - Use `prereleases=True` on `spec_obj.contains(..., prereleases=True)`: for arbitrary-equality `===` (when `Version(ver)` raises `InvalidVersion` and all specifier clauses use `===`), evaluate `spec_obj.contains(ver, prereleases=True)` directly on `str`; otherwise parse `Version(ver)` first (`InvalidVersion` -> `"unverifiable"`).
4. **Bare defect ID lookup** across loaded registries (existing behavior).
5. **Bare package name** `(val, None, None, None)` — validate non-empty identifier without stray operator tokens, matching any run recording `val`.

### 1.2 Upfront Predicate Validation & Safe Evaluation (`src/bathos/version_resolver.py`, `src/bathos/blast_radius.py`)
Add `where: str | None = None` to `_assess_instrument_run` and `assess_blast_radius`.

1. **Upfront AST validation (`validate_predicate_expr(condition: str) -> list[str]` in `src/bathos/version_resolver.py`):**
   - Mirror `check_sanity_expr` (`src/bathos/sidecar.py:4206-4235`): run `SELECT json_serialize_sql(?)` with `"SELECT (" + condition + ")"`, check `not parsed.get("error")`, require `len(statements) == 1`, `node.get("type") == "SELECT_NODE"`, `len(node.get("select_list", [])) == 1`, `(node.get("from_table") or {}).get("type") == "EMPTY"`, `node.get("where_clause") is None`, AND fail on subquery nodes.
   - In `assess_blast_radius`:
     - If `where is not None`: require `anchor_kind == "instrument"` (else `ValueError("--where is only supported with --instrument")`).
     - Strip `where_clean = where.strip()`; if empty -> raise `ValueError("where predicate must be non-empty when provided")`.
     - Validate syntax via `validate_predicate_expr(where_clean)`; raise `ValueError` upfront if invalid.
2. **Hardened `extract_predicate_columns` & `evaluate_predicate` (`src/bathos/version_resolver.py:376-510`):**
   - Handle **multi-part / dotted `COLUMN_REF`** (`column_names = ["parity_regime", "multichain"]` or `a.b`): DuckDB parses `parity_regime.multichain` as struct/table dereference, so extract `"parity_regime.multichain"` and in `evaluate_predicate` either register a `pa.StructArray` column for `"parity_regime"` (containing all extracted nested subkeys) OR rewrite/alias the `COLUMN_REF` span to an internal safe column name in the temporary `_run_row` query, paired with nested lookup across `metadata["parity_regime"]` / `metadata["params"]` (alongside bare-key lookup in top-level `run`, `metadata`, `metadata["parity_regime"]`, `metadata["params"]`, `argv`).
   - Handle **0-column constant predicates** (`cols == []`, e.g. `--where "true"`): register a 1-row dummy PyArrow table `pa.Table.from_pydict({"_dummy": [1]})` instead of `from_pydict({})` (which builds a 0-row table causing `SELECT (true)` to return `None` -> `(False, None)`).
   - Fix **`_get_run_field` boolean argv flag parsing** (`version_resolver.py:460-461`): if `tok == f"--{field}"` and the next token is absent OR starts with `"-"` (unless matching negative number regex `^-\d+(?:\.\d+)?$`), treat `--flag` as a valueless boolean flag (`"true"`) instead of consuming the next flag token (e.g. `--multichain --seed 1` must NOT assign `"--seed"` to `multichain`).
   - Fix `extract_predicate_columns` silent error swallowing: keep backwards-compatible behavior only for valid parsed SQL, raising on malformed SQL when `validate_predicate_expr` is called.
3. **Uniform per-run evaluation order in `_assess_instrument_run`:**
   - **Step A (Package & version/range/defect match first):**
     - `defect_entry`: range check (unmatched -> `"unaffected"`; range evaluation failure -> `"unverifiable"`), then `defect_entry.predicate` (`pred_err` -> `"unverifiable"`, `not pred_match` -> `"unaffected"`).
     - `specifier`: missing `ver` (even if `commit` present) -> `"unverifiable"`; for arbitrary-equality `===` (`all(s.operator == "===" for s in specifier)`), evaluate `specifier.contains(ver, prereleases=True)` directly on `str` when `Version(ver)` raises `InvalidVersion`; for all other specifiers, `InvalidVersion` -> `"unverifiable"`; `not specifier.contains(..., prereleases=True)` -> `"unaffected"`.
     - `target_version`: keep existing exact/commit matching (`unaffected` / `unverifiable` / match).
     - bare `pkg`: matches any run recording `pkg` (`v_source != "unknown"` / `(ver or commit)`).
   - **Step B (`--where` filter applied uniformly across ALL matched branches above):**
     - Only executed when Step A matched (so non-matching package versions ALWAYS return `"unaffected"`, never leaked into `"unverifiable"` or `"affected"` by missing `--where` metadata).
     - Evaluate `evaluate_predicate(where_clean, run)`:
       - `pred_err` (including `missing predicate field: ...`) -> **fail-closed `"unverifiable"`** with `reason` stating matched package/range/version and `pred_err`.
       - `not pred_match` -> `"unaffected"`.
       - `pred_match` -> `"affected"` with `reason` naming exact version/commit, matched range/defect/target, AND `where_clean`.
4. **Ledger `anchor_value` & clear/fold scoping clarity:**
   - When `where` is provided on `assess_blast_radius`, set `anchor_value = f"{instrument.strip()} [where: {where_clean}]"` so `blast_radius_ledger` records distinguish filtered sweeps from unfiltered sweeps on audit (`anchor_value` unchanged when `where is None`).
   - Note explicitly (correcting Rev 1): `fold_blast_radius_state` (`blast_radius.py:232-284`) folds at `(entity_type, entity_id)` granularity (`to_state = "cleared"` clears the run's ledger state, while recording `anchor_kind` and `anchor_value` on the clear entry for auditability; only `anchor_kind = "dependency_range"` Exemptions are per-entry in `validity.py:1157`).

### 1.3 Full CLI & MCP Alignment (`src/bathos/mcp.py`)
Update both `blast_radius_assess_tool` (`cli_group="blast-radius", cli_name="assess"`, `L2500`) and `mcp_blast_radius_assess_tool` (`L5998`):
- Add `sidecar: str = ""`, `input_artifact: str = ""`, `instrument: str = ""`, `where: str | None = None`.
- Keep `files: str = ""` comma-separated so existing CLI/MCP signature contracts stay backward-compatible.
- Validate `n = sum(bool(x) for x in (commit, commit_range, files, sidecar, input_artifact, instrument)) + int(dependency)` `== 1` (listing all 7 anchors in the error message).
- Pass `where=where` verbatim when `where is not None` (never collapsing explicit `--where ""` to `None`), forwarding `sidecar=sidecar or None, input_artifact=input_artifact or None, instrument=instrument or None, where=where`.
- Also add `anchor_kind: str = ""`, `anchor_value: str = ""` to `blast_radius_clear_tool` (`L2588`) and `mcp_blast_radius_clear_tool` (`L6030`), forwarding `anchor_kind=anchor_kind or None, anchor_value=anchor_value or None` into `clear_blast_radius_flag` (resolving pre-existing CLI/MCP/skill drift).

### 1.4 Skill Docs (`agent_assets/skills/bathos-blast-radius/SKILL.md`)
Document all 7 anchors (`commit`, `commit_range`, `file`, `dependency`, `sidecar`, `input_artifact`, `instrument`), PEP 440 ranges (`aminx<0.5.6`), `--where` ad-hoc predicates (with nested `parity_regime` fields and fail-closed `unverifiable` on missing fields), defect predicates, `clear --anchor-kind/--anchor-value` audit scoping, `[provenance] track_packages`, and updated MCP tool args.

---

## §2 `#3831` — Regime-Scoped Parity Attestation (`[parity.regime]` on F2/F4 + `sprint-audit`)

### 2.1 Sidecar `[parity.regime]` & Durable Persistence Across Legacy + Log Mode (`sidecar.py`, `runner.py`, `fold_runs.py`)
1. **`src/bathos/sidecar.py`:**
   - Add `"regime"` to `PARITY_SIDECAR_KEYS` (`L956`), and update `tests/test_sidecar_parity_binding.py:99-107` to match the sorted allowed keys string.
   - Add `parity_regime: dict[str, Any] = field(default_factory=dict)` to `Sidecar` (`L602+`), verifying `Sidecar.from_declaration()` round-trips it cleanly.
   - Preserve the `sidecar.py:1606-1611` invariant ("Reading never fails on it... Only genuinely malformed TOML raises"): parse `"regime"` inside `[parity]` leniently on read:
     - Store valid normalized key/value pairs (`bool`, `int`, `float`, `str`, list of scalars) on `sidecar.parity_regime`; record non-dict/invalid `regime` entries in `sidecar.parity_regime_error: str = ""` and log a warning on read rather than raising `SidecarError` in `parse_sidecar`.
     - Sidecars with ONLY `[parity.regime]` (no `[parity] record`) have `parity_record == ""` and `parity_binding_error == ""`, avoiding Ring 1 `WP19`/`#6928` capability gates.
     - Reject invalid `parity_regime_error` or malformed `[parity.regime]` strictly during `validate_sidecar` (`validate.py`) and `runner.py` preflight for `confirmatory` runs (warning in `exploratory`).
2. **`src/bathos/runner.py`:**
   - Add `"parity_regime"` to `_INTERNAL_METADATA_KEYS` (`L507`).
   - Persist `dict(sidecar.parity_regime)` in `initial_meta["parity_regime"]` and unconditionally merge `metadata = _with_metadata_key(metadata, "parity_regime", sidecar.parity_regime)` at `L3472+`. Preserve `_with_metadata_key`'s existing non-dict pass-through contract (`runner.py:594-613`) for unrelated callers, and use a dedicated targeted helper (mirroring `_merge_prereg_anchor` at `L577-591`) so `parity_regime` still survives even if script result JSON is non-dict/string.
3. **`src/bathos/runlog/fold_runs.py` (BLOCKING fix from Round 1):**
   - Update `fold_run()` (`L638`) from `for ep_key in ("epistemic_outcome", "deciding_check_for"):` to `for ep_key in ("epistemic_outcome", "deciding_check_for", "parity_regime"):` so log-mode `index.db` / `Run.metadata` preserves `parity_regime` identically to legacy `compact.py`!

### 2.2 Canonical Regime Schema & Compatibility Rules (`src/bathos/claim.py`)
Define `canonicalize_regime(raw: Mapping[str, Any]) -> dict[str, Any]` and `check_regime_compatibility(prod_regime: Mapping[str, Any], parity_regime: Mapping[str, Any] | None) -> tuple[bool, list[str]]`:

- **Axis normalization & subsumption:**
  - **Boolean capability flags** (`multichain`, `ligand_context`, `side_chain_context`):
    - Production `True` requires parity `True`. Absent or `False` in parity fails closed with `f"{axis}: production=True requires parity=True (got {p_val!r})"`.
    - Production `False` or absent requires nothing.
  - **`scored_scope`** (closed enum `{"all", "designable_only"}`):
    - Validate values belong to `{"all", "designable_only"}` (invalid value -> mismatch / validation error).
    - `"all"` subsumes `{"all", "designable_only"}`; `"designable_only"` covers ONLY `"designable_only"`. Absence in parity fails closed whenever production sets `scored_scope`.
  - **`decoding_order`** (scalar or list of strings, trimmed/lowercased):
    - Map synonyms `"fixed"`, `"deterministic"` -> `"explicit"`; `"unconstrained"`, `"random"` -> `"arbitrary"`.
    - Coverage: `"all"` or `"any"` covers all orders; list `[a, b, ...]` covers union of its normalized tokens; `"explicit"` covers ONLY `"explicit"`; `"arbitrary"` covers ONLY `"arbitrary"`. Production setting `"explicit"` fails against parity `"arbitrary"` or missing `decoding_order`. Production setting `"arbitrary"` against parity `"explicit"` also fails unless parity declares `["arbitrary", "explicit"]` or `"all"`/`"any"` (distinct order regimes must match or both be explicitly declared).
  - **`device`** (scalar or list of strings, trimmed/lowercased):
    - Normalize `"cuda"`, `"cuda:<idx>"`, `"rocm"`, `"rocm:<idx>"` -> `"gpu"` (so `"cuda"` matches `"gpu"` cleanly, while specific model tags like `"h200"`, `"l40s"`, `"a100"` stay distinct; a parity run declaring `device = "gpu"` covers `"gpu"`, `"cuda"`, while specific model mismatch like `"h200"` vs `"l40s"` or `"gpu"` vs `"cpu"` fails unless parity lists both).
    - `"cpu"` matches only `"cpu"`. Parity list `["cpu", "gpu"]` covers both `"cpu"` and `"gpu"`.
  - **Set-valued `prod_regime`** (produced when multi-run aggregation sees multiple distinct scalar values across campaign member runs):
    - Represented internally as `frozenset` / sorted `list` of normalized values; compatible iff **every** production value is covered by parity's value(s).
  - **Custom axes:** Any other key declared in `prod_regime`:
    - `bool`: `True` requires `True`.
    - collection (`list`/`tuple`/`set`): every production element must appear in parity's scalar/collection value.
    - scalar (`str`/`int`/`float`): exact match (case-insensitive for `str`) or membership in parity's collection.
- **Fail-closed omission rules:**
  - If `prod_regime` has no active constraints (empty after dropping `False` booleans): return `(True, [])` (full backwards compatibility).
  - If `prod_regime` has active constraints and `parity_regime` is `None` or `{}`: return `(False, ["attested parity run declares no [parity.regime] covering active production axes: ..."])`.
  - If `parity_regime` is non-empty (`{multichain = true}`) yet **omits** an active production axis (`scored_scope = "all"` or `device = "gpu"`), **fail closed** per-axis: `f"{axis}: omitted in parity [parity.regime] (production requires {req!r})"`.

### 2.3 Campaign & Claim Integration (`claim.py`, `campaigns.py`, `sprint_audit.py`, `authoring/`)
1. **`resolve_production_regime(confound, *, db=None, catalog_dir=None, campaign_id=None)`:**
   - Starts from `[confounds.reference_parity.regime]` (if present on `confound`).
   - When `campaign_id` is given: gathers member run IDs via `union_campaign_member_ids` (cool Parquet + warm DB, matching `claim.py:671-674`), excludes hidden runs (`resolve_validity`), `_NON_VERDICT_OUTCOMES` (`claim.py:2411-2412`), AND `parity_run_type == "literature_parity"` runs.
   - Reads `metadata["parity_regime"]` across remaining production runs and merges conservatively:
     - Booleans: `any(True)` -> `True`.
     - `scored_scope`: `"all"` dominates `"designable_only"`.
     - `decoding_order`, `device`, custom scalars/lists: accumulate distinct normalized requirements as a sorted list/set checked element-wise by `check_regime_compatibility`.
   - Also computes `partial_coverage: bool` if a campaign mixes production runs declaring `parity_regime` with sibling production runs omitting it (surfaced in `regime_mismatches` / informational note so silent omitted sibling runs are visible).
2. **`attest_parity` (`src/bathos/claim.py:1470+`):**
   - Harden SQL lookup (`claim.py:1552-1567`): check exact `id = ?` first, else escaped LIKE (`LIKE ? ESCAPE '\'`), raise `ValueError` on ambiguous multi-row prefix matches, and pass the resolved full `run_id` into `resolve_validity`.
   - Extract `parity_regime` from `metadata_json`; run `check_regime_compatibility(resolve_production_regime(..., campaign_id=full_id), parity_regime)`; on failure raise `ValueError` naming `"regime mismatch (scope-differs)"` and exact uncovered axes.
3. **`parity_confound_check` (`src/bathos/claim.py:1744+`):**
   - Signature: `parity_confound_check(claim_path: Path, db: duckdb.DuckDBPyConnection | None = None, *, campaign_id: str | None = None) -> dict`.
   - Use the same hardened run lookup helper as `attest_parity` (exact `id = ?` first, else escaped `LIKE ? ESCAPE '\'`, fail closed to `"uncontrolled"` on ambiguous multi-row prefix matches, keep `resolved_run_id` expanded even in the pre-`output_metadata` fallback query, and check `resolve_validity([str(resolved_run_id)], cat_dir or ws_root or Path.cwd(), db=db)` so hidden/superseded runs become `"uncontrolled"`).
   - Resolve `cat_dir = _infer_catalog_dir(db, None, ws_root)` (`L1831`) **before** calling `resolve_production_regime(confound, db=db, catalog_dir=cat_dir, campaign_id=campaign_id)` so `union_campaign_member_ids` sees cool-tier fragments.
   - Populate `confound_info["regime_status"]` (`"not_declared" | "compatible" | "scope-differs"`) and `confound_info["regime_mismatches"]` (`list[str]`).
   - When `status` would be `"controlled"` or `"controlled-by-protocol"`, if `not ok`, downgrade `confound_info["status"] = "uncontrolled"` with `regime_status = "scope-differs"`.
4. **`validate_claim` (`src/bathos/claim.py:288,368-444`), `conclude_campaign` (`campaigns.py:2179`), `sprint_audit` (`sprint_audit.py:1096`), `mcp.py` (`claim_validate`):**
   - Add `campaign_id: str | None = None` to `validate_claim` and `claim_validate_tool` (`mcp.py:7246`).
   - Forward `catalog_dir=catalog_dir` into `resolve_production_regime(...)` inside `validate_claim`. When `campaign_id` is omitted, inspect `campaigns` by exact normalized `claim_path` match ONLY when unambiguous (never loose `LIKE '%name'`); if unlinked (e.g. `author_claim` temp file), check `[confounds.reference_parity.regime]` cleanly (validating `regime` field types even when `parity_run_id == ""`). Inside `author_claim` (`src/bathos/authoring/write.py:264`), forward `workspace_root=root` and `campaign_id=campaign_id` to `validate_claim`.
   - `conclude_campaign` (`campaigns.py:2179`) passes `campaign_id=full_id` and prints `regime_status` / `regime_mismatches` before downgrading to `"confounded"`.
   - `sprint_audit` Signal 13 (`sprint_audit.py:1096`) passes `campaign_id=cid` and appends `regime_mismatches` detail into anomalies.
5. **Claim authoring support (`src/bathos/authoring/models.py`, `render.py`, `write.py`):**
   - Add `reference_parity_regime: dict[str, bool | str | int | float | list[str]] | None = Field(default=None, description="...")` to `ConfoundPayload` (`models.py:117+`) — stays flat inside `ConfoundPayload` (no extra nested Pydantic model, preserving schema depth bounds) and counts toward `has_reference_parity`.
   - Render `[confounds.reference_parity.regime]` subtable cleanly in `_confound_lines` (`render.py:72+`, quoting strings/booleans/lists deterministically).
   - Also check `authoring/write.py:226-232`: allow `[confounds.reference_parity.regime]` subtable cleanly on `parse_claim` & write/validation.
6. **Skills:** Update `agent_assets/skills/bathos-literature-parity/SKILL.md` and `agent_assets/skills/bathos-campaigns/SKILL.md` (distinguishing `<stem>.bth.toml` vs `parity.bth.toml`).

---

## §3 `#3832` — `bth ref` Rule Cards, C2 Parity Rubric & Multi-File `bth gate` Docs

### 3.1 Corpus Rule Cards & Matching Linter Checks (`agent_assets/corpus/parity/`, `src/bathos/linter.py`, `src/bathos/corpus.py`)
Because `tests/test_corpus.py:226-246` enforces a strict 1:1 bijection between shipped card `source_check`s and `^def (check_\w+)` functions in `src/bathos/linter.py`, add 3 shipped cards in `agent_assets/corpus/parity/` paired 1:1 with 3 real advisory (`WARNING`/`INFO`) `check_*` functions wired into `lint_project` (`src/bathos/linter.py`):

1. **`PRTY-001_full-support-teacher-forced-parity.md`** -> `source_check = "check_parity_full_support_regime"` (`severity = "warning"`, `applies_when = "has_parity = true"`):
   - Card rule: disallows designable-only or marginal/sampling-only parity when full-sequence NLL or fixed-boundary conditioning is used; requires deterministic teacher-forced `log p(s_i | s_{<i}, X)` over all positions (fixed + designable) under explicit decoding order.
   - `check_parity_full_support_regime` in `linter.py`: scans parity sidecars / `[confounds.reference_parity]` + experiment sidecars declaring `[parity.regime]` or full-sequence scoring (`scored_scope`, `decoding_order`, `multichain`); emits `WARNING` referencing `PRTY-001` if a full-sequence scoring sidecar declares `scored_scope = "designable_only"` or lacks explicit `decoding_order` / `[parity.regime]`.
2. **`PRTY-002_pre-encoder-feature-tensor-diff-first.md`** -> `source_check = "check_parity_preencoder_feature_diff"` (`severity = "info"`, `applies_when = "has_parity = true"`):
   - Card rule: prescribes comparing pre-encoder input/feature tensors (`E, V, E_idx`) as Step 0 of parity debugging before downstream activations or sampling KL/JSD (`lesson #805`).
   - `check_parity_preencoder_feature_diff` in `linter.py`: emits `INFO` advisory citing `PRTY-002` when a parity-tagged script lacks a pre-encoder feature-diff note/check reference in `verification` / `notes` / `assumptions`, matching existing `DSGN`/`STAT` `INFO` card conventions cleanly.
3. **`PRTY-003_full-boundary-deliverable-verification.md`** -> `source_check = "check_parity_full_boundary_deliverable"` (`severity = "warning"`, `applies_when = "sidecar_kind in ('experiment', 'validation')"`):
   - Card rule: requires verifying assembled cloning/sequence deliverables over the full construct domain (fixed flanking codons, linkers, Golden Gate overhangs + designed interior), never interior design windows alone (`lesson #778`).
   - `check_parity_full_boundary_deliverable` in `linter.py`: checks validation/experiment sidecars referencing assembly/overhang/flanking/cloning keywords without full-boundary verification notes/assertions and emits `WARNING` citing `PRTY-003`.

**`CONTEXT_COLUMNS` & `build_context` (`src/bathos/corpus.py:53-84,296-345,462-470`):**
- Add `has_parity: "bool — script sidecar declares [parity] / [parity.regime] or literature_parity"` to `CONTEXT_COLUMNS` and initialize `"has_parity": False` at `corpus.py:296-327`.
- Inspect raw TOML (`tomllib.loads`) for `has_parity` **before** calling `sc = parse_sidecar(Path(sidecar_path))` at `corpus.py:337` (not at `L462-470` — `[parity]`-only TOML raises `SidecarError` in `parse_sidecar` at `sidecar.py:1467-1469` and would otherwise return early at `L340` leaving `has_parity = False`!). Update `tests/test_corpus.py` with tests covering `PRTY-001`..`PRTY-003` + `has_parity` applicability (including a `[parity]`-only sidecar!).

### 3.2 C2 Protocol Assets & `bathos-rigor-gates` Multi-File Gate Docs
- **`agent_assets/skills/bathos-literature-parity/assets/`:**
  - `02_reconcile.md`: Step 0 pre-encoder feature diff (`E, V, E_idx`) + full-support alignment (fixed + designable positions, explicit decoding order, full deliverable boundary).
  - `03_refute.md`: mandatory fixed-boundary/regime attack checks (`multichain`, fixed-site NLL, full-construct boundary, explicit decoding order).
  - `05_verdict.md`: C2 parity rubric gate checklist (`PRTY-001`..`PRTY-003` + `[parity.regime]` match).
  - `parity.bth.toml.template`: clarify this is the C2 `parity_validate` template vs `<script-stem>.bth.toml` `[parity.regime]`.
- **`agent_assets/skills/bathos-rigor-gates/SKILL.md`:**
  - Replace hardcoded `"20 shipped rule cards"` (`L215`) cleanly so future card additions stay accurate (e.g. "shipped rule cards across design, hygiene, prereg, stat, and parity domains").
  - Document multi-file `bth gate` cross-path equivalence guards (`guards = ["src/pkg/features.py", "src/pkg/ligand_features.py", "tests/test_feature_equivalence.py"]`), explicitly warning that `paths_changed_since` diffs committed/tracked paths via `git diff --quiet <sha> -- *guards` (`src/bathos/git.py:118-126`) so newly added guard files must be tracked & committed before `bth gate stamp`.
