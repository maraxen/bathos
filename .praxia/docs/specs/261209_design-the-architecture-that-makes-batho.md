---
session_id: "588a4b48"
topic: "Design the architecture that makes bathos clean-room reimplementation evidenced rather than self-declared: isolation evidence, a real clean_room gate, session binding, spec-review gate for extracted math/algorithms, leak and similarity detection, licence/use-contract policy, and a contamination ledger"
task_type: "architectural"
winner: "F. Hybrid, graded as independent evidence axes: bathos owns workspace materialization, the evidence schema and all recomputable checks; harness adapters only launch the sandbox and report; similarity is an independent second line; human approval is reserved for spec release, licence waivers and exposure exceptions; overall clean-room grade is the minimum across axes"
created_at: "2026-12-09T21:58:35.945103+00:00"
---

# Brainstorm: Design the architecture that makes bathos clean-room reimplementation evidenced rather than self-declared: isolation evidence, a real clean_room gate, session binding, spec-review gate for extracted math/algorithms, leak and similarity detection, licence/use-contract policy, and a contamination ledger

## Problem Frame
Frame: a clean_room parity record must not reach a passing grade without machine-checkable evidence of isolation, independent spec review, a similarity screen and a licence-policy verdict. Fixed: Python stdlib-first; content-addressed append-only SLURM-safe records; reuse parity ledger, judgement records, verifier-only TOML, shadow gate ladder; harness coupling only through adapters; evidence not legal conclusions; old declarations stay readable. Negotiable: enforcement location, number of isolation levels, reviewer identity (human vs agent+human), similarity metric and thresholds, single spec vs sequence.

## Idea Pool
- [ai] A. Evidence-bundle architecture: bathos defines a harness-neutral sealed "isolation evidence" record (cleanroom_evidence.v1) that any harness adapter emits per session; a new gate recomputes hashes and grades the level actually evidenced; enforcement itself stays in the harness
- [ai] B. bathos-owned launcher: `bth cleanroom run` builds the implementer workspace itself (projected declaration + spec only), wraps the agent command in bubblewrap with no network and deny-read of upstream, and writes the evidence; bathos is the enforcement point
- [ai] C. Detection-only architecture: no isolation enforcement; rely on post-hoc similarity screening of implementation vs pinned upstream plus spec-text scan, with human review of flagged spans
- [ai] D. Process-attestation architecture: human signs a per-session attestation (T2-32 style human-only approval) that isolation held; bathos stores and chains signatures
- [ai] E. Two-repo architecture: clean-room implementation lives in a separate repository whose CI has no credentials or submodule path to upstream; bathos only records the repo boundary
- [ai] F. Hybrid: bathos-owned workspace materializer and evidence schema (from A+B), harness adapters for sandbox launch, post-hoc similarity as an independent second line (from C), human approval reserved for spec release and waivers (from D)
- [ai] Evidence level is derived by the gate from evidence present, never taken from level_claimed; level_claimed above level_evidenced is a failure
- [ai] Workspace manifest: sha256 list of every file readable in the implementer workspace, checked against a denylist of upstream content hashes (not paths) from the pinned upstream revision
- [ai] Upstream fingerprint set: verifier-side computes per-file and per-function hashes plus token shingles of the pinned upstream once; implementers never see it; used for workspace denylist, similarity and spec scan
- [ai] Session identity = content hash of a session record (harness, dispatch id, transcript sha256, start/end, workspace manifest sha256) instead of a free string
- [ai] Tool-call log audit: adapter exports the list of read/fetch/exec targets; gate fails on any path or URL matching upstream locators from the verifier-only TOML
- [ai] Network-off evidence: record sandbox config (namespace flags, proxy allowlist) and a negative probe result captured inside the session
- [ai] Canary tokens: verifier plants unique markers in the upstream checkout comments; any appearance in implementer output or transcript is proof of leak
- [ai] Spec-review gate: spec_sha256 entries are releasable to implementers only with a spec_review judgement by a reviewer disjoint from extractor and implementers, against a fixed checklist
- [ai] Spec-review checklist: no code/pseudocode mirroring upstream structure, no upstream identifiers, no unexplained magic constants, each equation traced to a public citable source, functional description only, licence-restricted material flagged
- [ai] Spec text machine scan: shingle overlap of the spec against the upstream fingerprint set and an identifier-overlap list, run verifier-side before human review
- [ai] Two-stage spec review: agent reviewer produces findings, human approves release (human-only for release; agents advisory)
- [ai] Abstraction-filtration-comparison record: reviewer classifies each spec element as idea/math/public-domain/expression and the record keeps the classification
- [ai] Similarity screen on the implementation: normalized token k-gram (winnowing) and AST-shape overlap vs upstream, cross-language via identifier and constant overlap; thresholds pre-registered and calibrated on known-independent and known-ported pairs
- [ai] Similarity results are verifier-only; implementers get pass/fail count only, consistent with project_implementer_result
- [ai] Licence policy table: TOML mapping (licence or contract id) x relationship -> allowed / needs_waiver / blocked, with obligations (attribution, share-alike, no-commercial, no-derivatives); project-overridable; hash recorded in the record
- [ai] Use-contract registry: non-SPDX terms (EULAs, model/weights licences, data-use agreements, API ToS) get a local id, text sha256 and a human-entered obligations summary
- [ai] Exposure ledger: append-only record of (actor/session, upstream, revision, what was read, when); an exposed actor is permanently ineligible as implementer for that upstream; checked at session start and at gate time
- [ai] Model-memory contamination disclosure: record implementer model id and a declared "upstream likely in training data" flag with a memorization probe (ask the implementer to reproduce upstream verbatim before work; score overlap)
- [ai] Gate family PF6 implemented as G-codes with shadow -> warn -> enforce ladder; PRTY-005 escalates to error once calibrated
- [ai] Grade cap: clean_room record without evidence is capped as `ported` for independence purposes rather than rejected, preserving behaviour parity while removing the independence attestation
- [ai] Review page: a per-record clean-room audit page showing registered vs evidenced, for human review
- [ai] Backfill: existing clean_room declarations get level_evidenced = "L0-declared" and a debt entry, no rewrite of history
- [user] Steelman of each named approach, no ranking.
- [user] A (evidence bundle, harness enforces): keeps bathos portable across Claude Code, Cursor, SLURM and a human at a keyboard; bathos stays a recorder, which is its identity; evidence schema outlives any sandbox technology.
- [user] B (bathos launcher enforces): the only option where the party grading the evidence also controls what the implementer could read, so evidence cannot be fabricated by a cooperative harness; one code path to test.
- [user] C (detection only): isolation can never be proven for an LLM whose weights may contain upstream; similarity of the output is what a court or licensor actually compares, so spend the effort there.
- [user] D (human attestation): a single researcher is the accountable party in any licence dispute; a signed statement is cheap, legally legible, and works for work done outside any harness.
- [user] E (two repos): physical separation is the classic clean-room wall, is understood by lawyers, and needs almost no new code.
- [user] F (hybrid): no single line holds alone - sandboxes have holes, similarity has false negatives, attestations are self-serving - so stack independent lines and let the gate report which lines held.
- [user] Further ideas:
- [user] Evidence lines are independent axes on the record (isolation, spec_review, similarity, licence, exposure), each graded separately, with the overall clean-room grade the minimum
- [user] Adapter contract is a small JSON schema plus a reference adapter for bubblewrap; bathos ships `bth cleanroom materialize` (workspace build) and `bth cleanroom seal` (evidence write) but not the agent launch
- [user] Verifier-side `bth cleanroom fingerprint` builds the upstream fingerprint set into the verifier-only store
- [user] Record the honest residual: model-weights contamination is disclosed, never claimed absent
- [user] Ready to converge.

## Decision Log
- [MERGE] B. bathos-owned launcher as sole enforcement point: Blast-radius lens: bathos launching agents couples it to harness internals (violates the adapter-only constraint) and breaks on hosts without bubblewrap. But its core insight - the grader must control what the implementer could read - is kept: bathos owns workspace materialization and the manifest, and the gate grades evidence it can recompute rather than trusting adapter assertions. Merged into F as: bathos materializes, adapter only launches and reports.
- [MERGE] C. Detection-only (similarity without isolation): ADR steelman: output similarity is the thing an outside party would compare, and isolation cannot rule out model-memory contamination. Second-order lens: detection alone has false negatives for cross-language ports and gives no process evidence, which is what "clean room" means. Kept as an independent axis in F that can fail a record even when isolation evidence is perfect.
- [REJECT] D. Human attestation as the primary evidence: This is the current state under another name: a self-serving declaration by the party who benefits. Human-only approval is kept only where judgement is irreducible (spec release, licence waivers, exposure exceptions), recorded as judgement records.
- [DEFER] E. Two-repo physical separation: Dependency-graph lens: sound wall but it moves the problem (who had both repos checked out?) without evidencing it, and conflicts with single-repo parity declarations. Compatible with F as one way to satisfy the workspace-manifest check; not required by the spec.
- [MERGE] A. Pure evidence bundle with harness-side enforcement: Second-order lens: if the harness both enforces and reports, the gate verifies hashes of an unverifiable statement (the forcing-beat risk). Its harness-neutral schema is kept; the trust gap is narrowed by bathos-recomputable items (manifest vs upstream fingerprint denylist, transcript scan, canaries) and by naming adapter-asserted fields as lower-trust in the grade.
- [DEFER] Model-memory memorization probe as a gating check: Edge-case lens: a probe can show memorization but cannot show its absence, so gating on it invites false assurance. Keep model id and a disclosed residual on the record; the probe is a later optional evidence line.
- [ACCEPT] INVEST S (Small) failing: five evidence axes in one spec: Override recorded by the autonomous driver, not a human: the spec is an umbrella decomposed into one independently shippable work package per axis, each with at most 8 acceptance criteria and its own shadow gate. Finalized with force=True because the reply loop did not parse the override text.

## Assumptions

## TBDs

## Pre-mortem Record
**User:** Pre-mortem: six months on it failed in one of these ways. (1) Every real record sat at the lowest evidenced level because no adapter was ever written for the harness actually used, so the gate stayed in shadow forever and the clean_room label kept flowing unchanged. (2) The spec-review gate became a rubber stamp: the same model family extracted, reviewed and implemented, the checklist was answered "pass" by default, and a spec containing upstream pseudocode was released. (3) Similarity thresholds were never calibrated for lack of labelled pairs, so the axis was permanently "not evaluated" and treated as passing. (4) The workspace manifest was clean but the implementer fetched upstream through an allowed package index (pip install of the upstream wheel) or recalled it from weights. (5) The verifier-only fingerprint set leaked into an implementer worktree via a shared cache directory. (6) Licence policy table shipped with defaults nobody reviewed and was read as legal clearance. (7) The exposure ledger keyed on session strings, so a new session of the same exposed agent context passed as unexposed.
**AI:** _not recorded_

## Acceptance Criteria
**Given** Frame: a clean_room parity record must not reach a passing grade without machine-checkable evidence of isolation, independent spec review, a similarity screen and a licence-policy verdict. Fixed: Python stdlib-first; content-addressed append-only SLURM-safe records; reuse parity ledger, judgement records, verifier-only TOML, shadow gate ladder; harness coupling only through adapters; evidence not legal conclusions; old declarations stay readable. Negotiable: enforcement location, number of isolation levels, reviewer identity (human vs agent+human), similarity metric and thresholds, single spec vs sequence.
**When** implementing F. Hybrid, graded as independent evidence axes: bathos owns workspace materialization, the evidence schema and all recomputable checks; harness adapters only launch the sandbox and report; similarity is an independent second line; human approval is reserved for spec release, licence waivers and exposure exceptions; overall clean-room grade is the minimum across axes
**Then**
  - [ ] _add specific measurable criteria_
