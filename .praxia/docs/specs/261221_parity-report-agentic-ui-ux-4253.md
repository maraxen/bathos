---
title: 'Parity report agentic UI/UX standard (debt #4253)'
description: 'Dual-audience parity report design: problem-first triage, linked records, progressive disclosure, and the bathos[viz] parity explorer. Phase 1 shipped in PR 279; Phase 2 is Sprint 210 tracks b1 and b2.'
status: draft
task_id: 261221_s210_pushed_gate_parity_explorer
date: '261221'
backlog_ids: '7332'
---

# Parity Report Agentic UI/UX Standard (Spec `#4253`)

**Status:** Revised against adversarial review (`task-12476`) — ready for round-2 review & user sign-off
**Tracked in:** Praxia Debt `#4253` (extends `#4153` Stage 5 in `PR #271` / `7de1d6e6`, `WP30a` `#6839`, and `WP30b` `report_diff.py`)
**Baseline Verified On:** `origin/main` (`87977ca2`) + Stage 5 `feat/s208-w1b-report` (`7de1d6e6`)
**Applies to:** `src/bathos/parity/report.py`, `src/bathos/parity/badge.py`, `src/bathos/cli_cyclopts.py`, `src/bathos/mcp.py`, `src/bathos/viz/` (`bathos[viz]`), and optional `maraxiom` review-page bridges

---

## 1. Purpose & Baseline Gap Statement

On `origin/main` (`87977ca2`) + Stage 5 (`7de1d6e6`):
- `WP30a` (`parity_report.v1` + `parity_bundle.v1`) and `WP30b` (`report_diff.py`, `bth parity report diff`, `parity_report_diff` MCP) establish the cryptographic **T0–T3** verification model and structured report diffing.
- Stage 5 (`#4153`, `PR #271`) upgrades `render_t1` / `split_t1_groups` (`verdict ‖ risk ‖ provenance`), `what_this_run_can_and_cannot_establish`, Markdown/HTML `<details>` traceability sections (`Discrepancies`, `Tolerances`, `Waivers`, `Amendments`, `Components`, `Environment & Runs`, `Audit & T3 Bundle`), `_cell_waiver_id`, and ID columns in the Cell Verdict Matrix.

However, Stage 5 achieves **flat structural completeness**, not **human or agentic UI/UX**:
1. Large reports mix failing/problem cells with potentially dozens of passing cells in one table, without L1 problem-first triage.
2. Matrix IDs (`tolerance_ref`, `evidence_run_ids`, `discrepancy_ids`, `waiver_id`) are plain text rather than bidirectional navigable links; the matrix uses pastel fill colours (`_VERDICT_COLORS`) without paired symbols; L0 still displays raw 64-char SHA hashes (`T2 Body SHA-256`, `T3 Bundle SHA-256`).
3. HTML lacks machine-readable `data-bth-*` semantics or a compact JSON navigation index, and `bth parity report render --format md|html` forces agents to ingest the full report (with **zero** progressive section/cell inspection tool in CLI or MCP, and **zero** parity explorer routes in `bathos[viz]`'s single-route `GET /` `create_app`).

---

## 2. Architectural Invariant: Cryptographic Truth vs. UI/WP58 Projection

1. **Pure Projection Principle (Byte-Identical T2 Guarantee):**
   - `T2` (`parity_report.v1`) and `t2_sha256 = sha256(canonical_report_bytes(report_body))` MUST remain **100% free of UI/layout keys, resolved URLs, short hashes, and mutable T3/WP58 member status overlays**.
   - As proven by WP58 (`tests/test_parity_portable.py::test_nc_withheld_member_verifies_chain_and_skips_only_referencing_cell`), embedding `t3_members` into T2 breaks `verify_parity_report` rebuilds. All interactive UI state and T3 summaries stay purely in the rendered projection (`render_report_*` / `viz`).
   - Regression gate: add a test asserting `canonical_report_bytes(report)` before and after `render_report_html(report)` / `render_report_markdown(report)` is byte-identical, and `render_report_html(report)` accepts a **report dict alone** with zero disk reads (`parity_store` never touched when `t3_manifest=None`).
2. **Cryptographic Claim Honesty (T0–T2 vs. T3/WP58):**
   - `verify_report_tier_chain_in_memory(report)` verifies **T0 → T1 → T2 only** (`t2_sha256`, `t1_sha256`, badge text parity) — it never reads the parity store or T3 bundle.
   - L3 MUST explicitly distinguish:
     - **JSON-only render (`t3_manifest=None`):** `"Badge & T2 Body Chain: VERIFIED IN-MEMORY · T3 Store & Bundle Members: NOT CHECKED (JSON-only render)"`
     - **Store + WP58 overlay render:** WP58 withholding keeps `bundle_sha256` byte-identical in T3 and records withheld digests in `portable_manifest.json` (`withheld[]`, loaded into `PortableReplayContext.withheld_reasons`). Therefore:
     - Rendering `_summarize_t3_members(t3_manifest, *, withheld_reasons=...)` MUST overlay `withheld_reasons` onto `status == "present"` items cleanly in memory (never mutating T2 or T3 CAS blobs) so withheld members show `"withheld"` + `reason`.
     - L3 MUST NOT display **"Store + WP58 Verified"** unless full `verify_parity_report(report_path, result_path=..., decl_path=..., parity_store=..., catalog_dir=..., portable_context=...)` actually ran and passed. When `--include-t3` loads only `t3_manifest` (+ optional `portable_manifest.json`) without running `verify_parity_report`, L3 MUST label it `"Badge & T2 Verified In-Memory · T3 Manifest Shown (unverified against companion inputs)"`.
     - `bathos[viz]` MUST **refuse to serve CAS bytes** for any SHA in `withheld_shas`.
3. **Package Dependency & Renderer Lint Boundaries:**
   - `pyproject.toml:226-242` (`[tool.importlinter]`) forbids `["jax", "torch", "xtrax", "affigit", "affigit_core", "affigit_wire", "maraxiom"]` across `source_modules = ["bathos"]` (`lint-imports KEPT`). Phase 1–2 stays inside `bathos` stdlib + optional `bathos[viz]` (lazy-imported inside CLI commands); Phase 3 `maraxiom` bridges live on the `maraxiom` side or an optional adapter package outside `bathos`, keeping `lint-imports` unbroken.
   - **Generated-Chrome `lint_rendered_text` Compliance:** Matching `_generated_report_lint_issues` (`report.py:2153-2162`), generated UI chrome / headers / badge projections / `<summary>` labels MUST pass `lint_rendered_text(..., checks_pending=...)` (e.g., never emit bare `"parity"` without `"record"` / `"report"` / allowed kind word, nor bare `PASSES`/`VALID` without `PROVISIONAL` when checks are pending), while author prose (`waiver.reason_text`, `discrepancy.reason`, etc.) stays out of scope so existing valid reports keep rendering.

---

## 3. Dual-Audience Contract (Human + Agentic Consumer)

### 3.1 Human Reviewer Affordances
- **Cognitive-Load Split (Intrinsic vs. Extraneous):**
  - *Promoted above the fold:* L1 "What This Run Can & Cannot Establish" (when non-empty), non-empty Risk/Caveat flags, and a problem-first **Cell Spotlight** surfacing non-passing cells before the full matrix.
  - *Collapsed / omitted when clean / truncated:* Clean Risk box is omitted completely; full T2 traceability tables live in annotated `<details>` drawers; raw 64-char SHA hex strings move out of L0/table cells into `<= 12`-char pills (`title="<64-hex>"` + accessible copy/expand fallback).
- **Okabe-Ito Palette + Text/Symbol Redundancy (All 8 `bathos.parity.schema.VERDICTS`):**
  Every cell verdict pill pairs high-contrast colour with a distinct text label and glyph:
  1. `pass` — `#009E73` / `#dff5e1` (`✓ pass`)
  2. `fail` — `#D55E00` / `#fde0e0` (`✗ fail`)
  3. `inconclusive` — `#E69F00` / `#ffe5cc` (`? inconclusive`)
  4. `contested` — `#CC79A7` / `#f3d9fa` (`⚡ contested`)
  5. `not_covered` — `#F0E442` / `#fff3cd` (`○ not_covered`)
  6. `not_run` — `#7F7F7F` / `#f0f0f0` (`– not_run`)
  7. `waived` — `#56B4E9` / `#e6ecf5` (`⊘ waived`)
  8. `declared_deviation` — `#0072B2` / `#e0f2fe` (`Δ declared_deviation`)
- **Clipboard Fallback on `file://` & Print Expansion:**
  Because `navigator.clipboard` frequently rejects on `file://` origins, every short-SHA pill either links to `#l3-hashes` or toggles a lightweight inline selectable `<code>` full-hash reveal on click (zero clipboard dependency). Under `@media print`, filter controls hide and `<details>` drawers expand cleanly (via print JS listener `beforeprint`/`afterprint` + CSS print rules so archival PDFs preserve expanded L1/L2/L3 evidence).

### 3.2 Agentic Consumer Affordances
- **Terminology Separation (`--layer L0|L1|L2|L3`, NEVER `--tier`):**
  UI progressive disclosure uses **`L0`–`L3`** and CLI `--layer` (`--disclosure`) so it never collides with cryptographic `T0`–`T3`.
- **Mandatory DOM Attributes (`data-bth-*`) on HTML & `bathos[viz]`:**
  - Record root: `data-bth-record-id`, `data-bth-t1-sha256` (`badge.t1_sha256`), `data-bth-t2-sha256` (`badge.t2_sha256`), `data-bth-t3-sha256` (`report["bundle_sha256"]`)
  - Layers: `data-bth-layer="L0|L1|L2|L3"`
  - Entities: `data-bth-entity="cell|tolerance|discrepancy|waiver|amendment|evidence-run|reference|chained-record|judgement|t3-member"` + `data-bth-id="<raw_canonical_id>"` + optional `data-bth-verdict` / `data-bth-status`.
- **Collision-Resistant, CSS-Safe Anchor Encoding (`_bth_anchor(prefix, raw_id)`):**
  Because `record_id` (`^[a-z0-9][a-z0-9._-]{2,80}$`) can contain dots (which break CSS `#a.b` selectors!) and tolerance/discrepancy/waiver selectors can contain spaces, `:`, `/`, `#`, every entity anchor uses:
  - Format: `bth-<prefix>-<safe_ascii_slug>-<sha256(raw_id)[:8]>` where `<safe_ascii_slug>` replaces `[^A-Za-z0-9_-]` with `-` (collapsed, max 24 chars), guaranteed disjoint from reserved section IDs (`bth-sec-top`, `bth-sec-triage`, `bth-sec-matrix`, `bth-sec-t3-bundle`).
  - Prefix table: `cell`, `tol`, `disc`, `waiver`, `amend`, `run`, `ref`, `chain`, `jdg`, `t3m`.
  - **Single Canonical ID Owner:** Each entity ID owns **at most one `id="..."` attribute in the DOM**. If a failing cell appears in both the L1 Spotlight and the L2 Cell Matrix, the L2 Matrix row owns `id="bth-cell-..."` and the L1 Spotlight row uses `<a href="#bth-cell-...">` (`id="bth-spot-cell-..."`).
- **Mandatory Escaped Navigation Index (`<script type="application/json" id="bth-report-nav">`):**
  Always emitted cleanly in HTML (never optional) using `viz/html.py`-style JSON escaping (`.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")`) to prevent `</script>` breakout. Note: top-level index keys avoid bare `"parity"` (use `"report_meta"`, `"verdict_counts"`, `"anchors"`, `"problem_cells"`).
- **Progressive CLI & MCP Read API Under Existing `bth parity report` Group:**
  - CLI: `bth parity report show [<report_path> | --record <id>] [--layer L0|L1|L2|L3|all] [--section triage|cells|tolerances|discrepancies|waivers|amendments|lineage|uses|shared_stages|metric_ledger|provenance|components|environment|hashes] [--cell <id>] [--only-problems] [--with-links] [--parity-store <dir> --include-t3] [--portable-manifest <path>] [--verify --result-path <p> --decl-path <d> --catalog-dir <c>] [--json]`
    - Supports both Markdown/terminal projection and `--json` using `_emit_parity_cli_error` cleanly (matching `report build/verify`, unlike bare stderr in `report render`). When `--include-t3` is passed, loads `t3_manifest` from store and (if `--portable-manifest` or sibling `portable_manifest.json` is given) overlays `withheld[]` onto `_summarize_t3_members`; `--verify` additionally runs `verify_parity_report(...)` (requiring companion inputs) before allowing L3's Verified banner.
  - MCP (`src/bathos/mcp.py`, explicitly registered on **both `bathos` and `bathos-cli`** registries — noting `parity_report_diff` today is on `bathos` only):
    - `parity_report_show(report_path="", record="", decl_path="", layer="L1", section="", cell_id="", only_problems=False, with_links=True, include_t3=False, portable_manifest="", parity_store="", verify=False, result_path="", catalog_dir="", project_root="")` returning the standard flattened envelope (`ok`, `error`, `error_code`, `resolution_hint` + top-level report slice keys matching `mcp_parity_report_diff_tool`, NO nested `"payload"` wrapper), strictly resolving paths inside `project_root` / allowed store layers. *(Follow-up parity note: add `parity_report_build`, `parity_report_verify`, `parity_report_render` MCP parity tools if desired outside UI/UX scope.)*

---

## 4. Linked-Record Navigation & Real T2 Data Shapes

Every link uses **only fields present in real `parity_report.v1`** (never invented fields):

| Link Edge | Real Field(s) in `parity_report.v1` | Offline Single-File HTML Target | Live `bathos[viz]` Server Target |
|---|---|---|---|
| Cell → Tolerance | `cell.tolerance_ref` (`str \| None`) | `#bth-tol-...` (opens `Tolerances` drawer + scrolls) | `#bth-tol-...` + inline threshold popover |
| Cell → Discrepancies | `cell.discrepancy_ids[]` (`discrepancies` is `{"entries": [...], ...}` or legacy `str`) | `#bth-disc-...` + bidirectional `linked_cell_ids` `#bth-cell-...` links | `#bth-disc-...` + linked cell filter |
| Cell → Waiver | `_cell_waiver_id(cell, waivers, instrumentation=...)` matching `[[waiver]]` (`cell_selector`, `reason_code`, `reason_text`, `judgement_id`) | `#bth-waiver-...` (keyed by canonical `id \|\| judgement_id \|\| index`) | `#bth-waiver-...` + judgement card |
| Cell → Evidence Run | `cell.evidence_run_ids[]` → `environment.evidence_runs[]` (+ `cell.pin_set`) | `#bth-run-...` in L2 Environment & Runs (`status`, `outcome`, `validity_state`, `git_dirty`); `cell.pin_set` (`incomparable_reasons`, `reference`, `weights`, `inputs`, `code_key`, plus `staleness` overlays) linked on `#bth-cell-...` / Staleness drawer | `/runs/<run_id>` (new `bathos[viz]` route projecting catalog run via `viz/data.py`) |
| Discrepancy / Waiver / Amendment → Judgement Ref | `judgement_id` (`jdg_[0-9a-f]{16}`) carried on `discrepancies.entries[]` (with `judge_actor`), `waivers[]` (`cell_selector`, `reason_code`, `reason_text`), and `amendments[]` (`amendment_id`, `clearing_state`, `evidence_class`) | `#bth-jdg-...` / `#bth-disc-...` / `#bth-waiver-...` / `#bth-amend-...` showing the owning object's recorded fields (since T2 does not embed standalone judgement objects) | `/parity/judgements/<judgement_id>` CAS/ledger JSON inspector |
| Report → Reference | `references[]` (`id`, `kind`, `identity`) + `tool.repo` | `#bth-ref-...` (`git_sha`, `upstream_live`, etc.; clickable external `<a>` **only** if `urllib.parse.urlparse(s)` parses `scheme == "https"` and valid `netloc` — never `http:`, `file:`, `javascript:`, `data:`, or `//evil`) | `#bth-ref-...` + clickable HTTPS remote link |
| Chained Record Lineage | `references[kind="chained_record"]` (`identity.base_record`) + top-level `report["chained_base"]` (`base_reading`/`result`/`coverage`/`assurance`/`freshness`) | `#bth-chain-...` showing inherited 5-axis floor & pinned base digest recorded in T2 | `/parity/records/<base_record_id>` linking to base report in parity store |
| Prior Record Count → Diff | `report["prior_records_on_pair"]` (non-negative `int` only in T2!) | Displays count summary in L0/L2 (`format_prior_records_on_pair`); no cross-record diff in single-file JSON-only HTML | `/parity/records/<record_id>/history` querying parity store / catalog (`limit <= 1000`) -> `/parity/records/<record_id>/diff/<a>..<b>` via existing `diff_parity_report_files()` (`WP30b`) |
| T3 Member Status (Opt-In) | External `t3_manifest` + `portable_withheld_reasons` overlay (`verify_parity_report` / `--include-t3`) | `#bth-sec-t3-bundle` showing `present` / `absent` / `withheld` + `reason` + referencing cells | `/parity/records/<record_id>/bundle` (inspects present CAS metadata; **refuses bytes for any `withheld` digest**) |

---

## 5. Four-Layer Progressive Disclosure (L0–L3) & Budgets

1. **L0 — Compact Headline Strip (`data-bth-layer="L0"`):**
   - Renders projected verdict headline (`<= 4` top-level pills: Overall Verdict, Evidence Level, Integrity State, Standard/Probe Versions), compact `12`-char `T1` hash pill (`title=<64-hex>`), plus compact `<details>`/"Full T0/T1 badge" toggle so verbatim cryptographic badge strings remain one click away without blowing the L0 pill budget.
2. **L1 — Triage & Epistemic Caveats (`data-bth-layer="L1"`):**
   - **"What This Run Can & Cannot Establish"** callout (rendered when non-empty).
   - **Risk & Caveat Box** (auto-rendered & expanded **only** when `split_t1_groups(t1)["risk"]` or dirty runs / unmeasured discrepancies / unverified registry exist; **omitted completely on clean runs**).
   - **Problem-First Cell Spotlight:** surfaces cells whose verdict is in `{"fail", "contested", "inconclusive", "not_covered", "not_run", "waived", "declared_deviation"}` — i.e., **non-`pass` cells** — grouped first by blocking problems (`fail`, `contested`, `inconclusive`, `not_covered`, `not_run`) then non-passing exceptions (`waived`, `declared_deviation`), linking down to `#bth-cell-...`, `#bth-tol-...`, `#bth-waiver-...`, `#bth-disc-...`. When all cells are `pass`, renders a single positive summary line.
3. **L2 — Traceability Drawers & Full Cell Matrix (`data-bth-layer="L2"`):**
   - Filterable **Full Cell Verdict Matrix** (progressively collapsible when passing rows become large; configurable `--collapse-passing-after N`, default heuristic `25` marked non-normative until validated on E1/E3 fixtures).
   - Ordered `<details>` drawers preserving **all Stage 5 / WP30a T2 sections** (zero content regression) with live count/status pills in `<summary>`:
     1. `Tolerances & Thresholds (k)`
     2. `Discrepancies (k)`
     3. `Waivers & Non-Covered Cells (k)`
     4. `Amendments & Dual-Display Lineage (k)`
     5. `References, Uses & Chained Ancestor Floor (k)` (`references[]`, `uses[]`, `chained_base`)
     6. `Components & Input Classes (k)` (`component_details`, `consistency_flags`, `input_classes`)
     7. `Shared Stages, Metric Ledger & Provenance (k)` (`shared_stages`, `metric_ledger`, `provenance`)
     8. `Environment, Evidence Runs & Staleness (k)` (`environment.evidence_runs`, `cell.pin_set` `incomparable_reasons` + pin objects, `staleness`)
4. **L3 — Cryptographic Verification & Forensics (`data-bth-layer="L3"`):**
   - Full verbatim `T0` / `T1` strings, full 64-hex hashes (`badge.t1_sha256`, `badge.t2_sha256`, `report["bundle_sha256"]`), explicit verification-state banner (**In-Memory T0–T2 Verified Only** vs **T3 Manifest Unverified** vs **Full `verify_parity_report` Store+WP58 Verified**), optional `(t3_manifest, portable_withheld_reasons)` table, and `bth parity report verify` CLI snippet.

### 5.1 Security, Determinism & UX Invariants
- **Inline Script & Strict CSP:** Because HTML `<details>` elements do **not** open natively on CSS `:target` without JavaScript, HTML embeds one small deterministic vanilla `<script>` (~2 KB) for: (a) auto-opening enclosing `<details>` when jumping to `#bth-*` (`hashchange` + load), (b) client-side verdict/input-class filtering, (c) copy/expand full-SHA toggle, and (d) `beforeprint` drawer expansion. `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-<digest>'; object-src 'none'; base-uri 'none'">` (exact SHA-256 computed dynamically over the deterministic script text; zero external network requests!). Without JS, all L0/L1 content, L3 `<details>`, `<summary>` manual expansion, and `#bth-report-nav` JSON index remain 100% readable.
- **No Unescaped Raw Input:** All string interpolations pass `_e` (`html.escape(..., quote=True)`), all URLs pass strict `https://` `urlparse`, and `<script id="bth-report-nav">` applies `viz/html.py` escaping. Tests MUST assert `</script><script>alert(1)</script>`, `javascript:alert(1)` in `identity.repo`, and duplicate/dot IDs cannot inject markup or break navigation.

---

## 6. Phased Delivery & Locked Decisions

- **Phase 1 (`bathos` core + `report.py` + `cli_cyclopts.py` + `mcp.py`):**
  - Upgrade `render_report_html` / `render_report_markdown` with L0–L3 layout, all-8 Okabe-Ito verdict pills + glyphs, collision-resistant `#bth-*` anchors, single ID ownership, mandatory escaped `#bth-report-nav`, SHA-hashed CSP + small progressive JS, `lint_rendered_text` compliance, and byte-identical `render_report_html(report)` zero-disk guarantee.
  - Add `bth parity report show` + dual-registered `parity_report_show` MCP (`--layer L0|L1|L2|L3`, `--section`, `--cell`, `--only-problems`, `--with-links`, `--parity-store`, `--include-t3`, `--portable-manifest`, `--verify --result-path --decl-path --catalog-dir`, `--json`, `project_root`, flattened standard MCP envelope).
- **Phase 2 (`bathos[viz]` optional extra):**
  - Extend `src/bathos/viz/` (`server.py` + templates) with read-only parity routes (`/parity`, `/parity/records/<id>`, `/parity/records/<id>/diff/<a>..<b>`, `/runs/<run_id>`), capped at `1000` records matching `bth view`, explicit parity-store resolution helper cleanly separated from `catalog.py`/`compact.py`, and strict refusal to serve withheld WP58 CAS blobs.
- **Phase 3 (Optional `maraxiom` Review Bridge):**
  - Author `mrx review` bridge/recipes on the `maraxiom` side reading exported verified tables for heavy numerical/residue diagnostic plots without adding any `bathos -> maraxiom` dependency (`lint-imports KEPT`).

**Locked Choices for Owner Confirmation (Defaults Ready):**
1. **Inline JS + CSP Hash:** Tiny CSP-hashed vanilla JS (~2 KB, zero external deps) for `<details>` anchor auto-open, filtering, SHA reveal, and print expansion, with full zero-JS `<details>` readability fallback.
2. **Phase 2 Explorer Host:** `bathos[viz]` hosts multi-record parity exploration & `WP30b` diffs (Phase 2), with `maraxiom` bridging reserved for scientific plot review pages (Phase 3).
3. **CLI Command Placement & Opt-In T3/Verify:** `bth parity report show` + `parity_report_show` MCP using `--layer L0|L1|L2|L3`, opt-in `--include-t3` + `--portable-manifest` (overlays WP58 `withheld[]`), and `--verify` (companion inputs -> full `verify_parity_report` before L3 Verified banner), keeping `render` pure JSON by default.
