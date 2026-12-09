---
title: 'Clean-room evidence completion: session binding, spec-review gate, similarity, licence policy, exposure ledger and independence consumption (delta on parity epic 261123 §5)'
description: 'Delta spec on the parity-evidence epic: binds bathos to WP23-25 for isolation and adds the evidence axes the epic leaves open, so a clean_room label cannot attest independence without evidence.'
status: draft
task_id: 261209_clean-room-isolation-evidence
date: '261209'
backlog_ids: ''
adversarial_review: ''
---
# Clean-room evidence completion: session binding, spec-review gate, similarity, licence policy, exposure ledger and independence consumption (delta on parity epic 261123 §5)

## 0. Relation to the parity epic

This is a **delta** on the parity-evidence epic, not a replacement.

- Epic: `~/projects/agentic-parity-paper/.praxia/docs/specs/261123_parity-evidence-standard-epic.md`,
  revision 11, sha256 `7628a315082660d0f2d0d9e4aad2208a7d8b4a1fe17c0bd60975de67d93799d9` (read 2026-12-09).
- Epic §5 already fixes, by owner decision: the levels `L1`, `L2-hook`, `L2-os` and the trace audit `L3`
  (§5.5); the PreToolUse policy hook (WP23, cisternal); the deny policy, marker file, OS layer, canary
  check and deny log (WP24); the trace audit, spec leak scan and similarity scan (WP25); the audit link
  (WP29b); and the PF6 promotion package (WP35b). Owner decisions OD5, OD6, OD7, OD14, OD15 and OD18 stand.
- **This spec changes none of that.** It (a) states the bathos-side contract that consumes those
  packages, and (b) adds the parts §5 leaves open.
- Brainstorm record: contemplex session `588a4b48`, artifact
  `.praxia/docs/specs/261209_design-the-architecture-that-makes-batho.md`. The session ran before the
  epic was located, so its "isolation" ideas are superseded by epic §5.3; its axis structure, runner-up
  steelman and pre-mortem are carried here (§8).

## 1. Problem

bathos v0.20.0 implements only the declaration half of epic §5 (WP22). A `clean_room` label is checked
for shape and internal consistency and then trusted.

| # | Gap | Evidence in bathos | Epic coverage |
|---|---|---|---|
| G1 | Isolation is declared, never evidenced | `deny_policy_sha256`, `level_claimed` are format-checked only (`src/bathos/parity/schema.py:1700-1794`) | Designed (WP23, WP24), not implemented |
| G2 | The clean-room gate is a name | `clean_room_hook` in `GATE_FAMILIES["PF6"]` (`parity/gate_ladder.py:55`) with no implementation; `issue_clean_room` only in `JUDGEMENT_STEPS` (`parity/judgement.py:78`) | Designed (WP24, WP35b), not implemented |
| G3 | Session identities are free strings | disjointness is string inequality (`schema.py:1780-1789`, `parity/declare.py:261`) | Partly: collectors at audit time (§5.4); no binding at declaration time |
| G4 | The functional spec is hashed, not reviewed | `check_spec_sha256_append_only` (`parity/provenance.py:240`) | Partly: a machine leak scan whose findings a person adjudicates (§5.4 item 5); no independent review, no release gate |
| G5 | Leak detection is a comment regex | `find_cleanroom_source_contradictions` (`provenance.py:506`) | Designed (WP25 items 3-5) as supplementary and uncalibrated |
| G6 | Licence is a bare SPDX string | `_SPDX_ID_RE` (`provenance.py:32`); PRTY-005 is `warning` | Only for *references* that are run (OD18 `permitted_use_basis`, `schema.py:2241`); nothing for the implementation's own provenance relationship |
| G7 | No record of who was exposed to which upstream | none | Not covered; §5.4 audits one record's sessions only |
| G8 | Independence is attested from the label alone | `_check_port_provenance_for_claim` accepts `relationship == "clean_room"` with `read_upstream_source != true` (`src/bathos/claim.py:466-520`) | Not covered: §5.5 says the report states the level achieved, but no consumer requires one |

## 2. Scope

**In scope.** The bathos consumer contract for WP23-25 evidence (CR-2); session records (CR-1); the
verifier-only upstream fingerprint (CR-3); the spec-review gate (CR-4); calibration of the similarity
axis (CR-5); the licence and use-contract policy (CR-6); the exposure ledger (CR-7); the assessment record
and its consumption by reports and claims (CR-8); promotion (CR-9).

**Out of scope.** Re-specifying the hook, deny policy, OS layer, canary or collectors (epic §5.3-5.4).
Any legal determination: every output of this spec is evidence or a policy verdict the owner configured,
never a statement of compliance (epic §2.4). Proving absence of model memorisation (epic §5.5): it is
disclosed, never graded.

## 3. Assumptions

| # | Assumption | Status |
|---|---|---|
| A1 | `GATE_FAMILIES` values may hold non-G gate names (`clean_room_hook`, `alias_review`, `union_gate`) | verified, `parity/gate_ladder.py:35-56` |
| A2 | Actor identity for "an actor other than" rules is `same_actor`: shared `dispatch_id`, else shared `session_id`; persons by normalised name; agent ≠ person | verified, `parity/judgement.py:340-358` |
| A3 | `JUDGEMENT_STEPS` is a closed tuple; adding a step is a schema change tied to epic §10.2 | verified, `parity/judgement.py:69-82` |
| A4 | The parity ledger is an append-only hash chain with per-entry files and `verify_chain` | verified by signature only, `parity/ledger.py:319-481`; entry `kind` extensibility **unverified** |
| A5 | `permitted_use_basis` exists on `[[reference]]` and is required when `use_restriction` is set | verified, `parity/schema.py:2241-2248` |
| A6 | Implementer projections exist: `project_implementer_view`, `project_implementer_result`; the redacted discrepancy view carries `implementer_view_sha256` | verified, `parity/provenance.py:139,178`, `parity/discrepancy.py:82` |
| A7 | WP23, WP24, WP25, WP29b, WP35b are unimplemented | verified for bathos and cisternal `src/` by grep on 2026-12-09 (no `cleanroom` module in either); status in other branches **unverified** |
| A8 | Gate mode-state uses `cisternal.shadow` stages `shadow`, `advisory`, `enforce` | verified, `parity/gate_ladder.py:28`, `parity/axes.py:49` |
| A9 | The Claude Code sandbox read-deny qualifies as the OS layer when the canary check passes | taken from epic §5.3 (probes S5, S19); not re-probed here |
| A10 | Session and dispatch ids of a running session are readable by a bathos command at session start on Claude Code | **unverified**; CR-1 AC-1.6 is the probe, and CR-1 does not ship without it |
| A11 | A token k-gram and AST-shape scan can separate ported from independent code at a usable error rate, within and across languages | **unverified**; CR-5 is the experiment, and until it reports the axis cannot pass |

## 4. Architecture: evidence axes

A clean-room record is assessed on five independent axes. Each axis has one of four states.

| State | Meaning |
|---|---|
| `verified` | The axis's checks ran on complete inputs and found nothing |
| `failed` | A check found a violation, or required evidence is missing or does not recompute |
| `not_evaluated` | The check could not run (gate not built, uncalibrated, input absent for a stated reason) |
| `waived` | A person's judgement record accepts a named finding; the judgement id is recorded |

| Axis | Question | Source |
|---|---|---|
| `isolation` | Could the implementer sessions read upstream? | epic level achieved (WP24, WP25) + CR-1, CR-2 |
| `spec_review` | Was the functional spec independently reviewed and released before any implementer session? | CR-4 |
| `similarity` | Is the implementation suspiciously close to upstream? | WP25 item 4 + CR-3, CR-5 |
| `licence` | Does the owner's policy permit this relationship under the upstream's licence or contract? | CR-6 |
| `exposure` | Was any implementer actor previously exposed to this upstream? | CR-7 |

Rules that hold everywhere:

- **R1.** `not_evaluated` is never read as `verified`. A consumer that needs an axis treats
  `not_evaluated` as not satisfied.
- **R2.** The record's clean-room standing is the list of five states plus the epic level achieved. No
  single scalar score is computed.
- **R3.** Every check recomputes from stored inputs by sha256. A stored verdict whose inputs are missing
  is `failed` with reason `evidence_missing`.
- **R4.** Verifier-only material (fingerprint, similarity detail, reference locators) never enters a
  worktree that carries `.bathos-cleanroom.toml`. Implementers receive counts only (OD7).
- **R5.** New gates enter at `shadow` and are promoted by the epic §7.7 procedure (CR-9), except where
  the project has opted in to `enforce` under OD5.

## 5. Work packages

Each package lists acceptance criteria (AC) and negative cases (NC, with the required outcome in
brackets), in the epic's style.

### CR-1 Session records (closes G3)

A **session record** binds a declared session string to an identity that tools can check.

- Stored in the parity store as one ledger entry per event, kind `cleanroom_session`, two events:
  - `open`: `record_id`, `role` (`spec_author` | `spec_reviewer` | `implementer` | `verifier`),
    `surface`, `session_id`, `dispatch_id`, `agent_id`, `parent_session_id`, `model`, `started`,
    `deny_policy_sha256` (implementers), `spec_sha256` in force (implementers).
  - `seal`: `ended`, `transcript_sha256`, `transcript_source_path` (hashed and referenced, not copied,
    pending the owner's OD14 answer for clean-room sessions), `commits[]`.
- `session_key` = sha256 of the canonical JSON of (`surface`, `session_id`, `dispatch_id`).
- `provenance.implementer_sessions[]` and the verifier-only `verifier_sessions[]` keep their string
  form. A string is **bound** when it equals a `session_key` with an `open` entry for that record and
  role. Existing declarations with unbound strings stay valid and readable.
- **Role disjointness** uses `same_actor` over the session records, not string inequality: no actor may
  hold `implementer` together with any other role on the same record.
- **Consequence for grading.** An implementer session that is unbound, or has no `seal`, contributes at
  most `L1` to the isolation axis, labelled `self-reported` (epic §5.2).

AC-1.1 `bth cleanroom session open --record R --role implementer` appends an `open` entry and prints the `session_key`.
AC-1.2 `bth cleanroom session seal <key> --transcript P` appends a `seal` entry with the transcript sha256.
AC-1.3 `bth parity declare` on a record whose `implementer_sessions` are all bound reports `sessions_bound: true`.
AC-1.4 A declaration with legacy free-string sessions validates unchanged and reports `sessions_bound: false`.
AC-1.5 MCP mirror for both commands.
AC-1.6 Probe (blocks the package): on Claude Code, a bathos command run at session start obtains `session_id`, and `dispatch_id` or `agent_id` for a subagent. The probe result is recorded; if an id is not obtainable on a surface, that surface's sessions are unbound.
**NC:** the same `dispatch_id` opened as `implementer` and as `spec_reviewer` [refused, `CLEANROOM_ACTOR_CONFLICT`]; `seal` for an unknown key [refused]; a second `open` for the same key and role [idempotent, no new entry]; a `seal` whose transcript sha256 differs from a prior `seal` [refused, `CLEANROOM_SEAL_CONFLICT`]; an implementer `open` while the record's current `spec_sha256` has no release (CR-4) [refused in `enforce`, logged in `shadow`].

### CR-2 Isolation axis: consuming WP23-25 (closes G1, G2 on the bathos side)

This package is the contract between bathos and the epic's packages. It builds nothing that WP23-25 own.

- **Dependency.** The axis is `not_evaluated` until WP24 (deny log, canary, L2 evidence bundle) and WP25
  (level-achieved computation) exist. This spec does not re-implement them.
- **Derivation.** The axis reads the level achieved from the WP25 audit record. `level_claimed` is never
  used as input. `level_claimed` above the level achieved is `failed` with reason `level_overclaimed`.
- **Addition: workspace content scan.** Epic §5.5 lists "access outside the policy (unlisted mirrors,
  copies)" under "does not prove" for both enforced levels. To narrow it: at implementer `open` and at
  `seal`, a verifier-side command hashes every regular file reachable under the implementer worktree and
  compares raw and normalised file hashes against the upstream fingerprint (CR-3). A match is an
  isolation finding for that session regardless of level. The scan is run by a verifier session from
  outside the worktree, so the fingerprint never enters it (R4).
- **Gate name.** `clean_room_hook` stays the PF6 gate for the hook. This spec adds four PF6 gate names:
  `cleanroom_spec_review`, `cleanroom_similarity`, `cleanroom_licence`, `cleanroom_exposure`. The epic's
  count "six families hold 31 gates" (§7.7) becomes 35 and needs an epic revision (owner item OD-CR4).

AC-2.1 With a WP25 audit record present, `bth cleanroom assess R` reports the isolation axis from it and `level_claimed` beside it.
AC-2.2 `bth cleanroom scan-workspace --record R --session K` writes a scan result (file count, match count, matched path digests) to the verifier-only store and a count-only entry to the ledger.
AC-2.3 The scan result is recomputable: re-running on an unchanged worktree gives the same result sha256.
**NC:** no WP25 audit record [`not_evaluated`, reason `audit_absent`]; `level_claimed = "L2-os"` with achieved `L2-hook` [`failed`, `level_overclaimed`]; a byte-identical copy of an upstream file under a different name in the worktree [finding]; the same file with whitespace and comments changed [finding via normalised hash]; `scan-workspace` invoked with cwd inside a marked worktree [refused]; a worktree file that is unreadable [scan `failed`, never skipped silently].

### CR-3 Upstream fingerprint, verifier-only (supports G1, G5)

`bth cleanroom fingerprint --upstream <checkout> --revision <rev>` writes `cleanroom_fingerprint.v1`:
per-file raw sha256; per-file normalised sha256 (comments and whitespace removed, per language);
winnowed token k-gram hashes; the identifier set; the set of numeric literals with more than three
significant digits.

- **Location is configuration.** Resolved as explicit `--store` > `BTH_CLEANROOM_VERIFIER_STORE`
  (`none` or empty disables) > `[tool.bathos.cleanroom] verifier_store` in the nearest `pyproject.toml`
  > `${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml` > off. No default path. The resolving layer is
  reported. A malformed config file is an error.
- The store is keyed by (normalised upstream identity, revision, fingerprint parameters). Entries are
  written atomically and validated on read.
- The fingerprint's sha256 is recorded in the verifier-only TOML, never in the implementer-visible
  declaration.
- The fingerprint contains upstream identifiers. It is verifier-only material under R4.

AC-3.1 The command writes the fingerprint and prints its sha256 and the deciding config layer.
AC-3.2 Re-running on the same checkout and parameters is a no-op that verifies the stored entry.
AC-3.3 `project_implementer_view` output contains no fingerprint field (test over the full key set).
**NC:** no store configured [refused, names the four layers]; store path resolves inside a git worktree that has `.bathos-cleanroom.toml` [refused]; store path inside another project's data directory [refused]; checkout HEAD differs from `--revision` [refused]; a stored entry whose bytes no longer match its key [`failed` on read, never reused].

### CR-4 Spec-review gate (closes G4)

A functional spec revision may reach an implementer only after an independent review and a person's
release. The epic's leak scan (§5.4 item 5) is the first of three steps; it is not replaced.

1. **Machine scan.** WP25's spec leak scan runs over the spec and the redacted discrepancy view
   (`implementer_view_sha256`, epic §3.14.4), verifier-side. Its output is hashed.
2. **Independent review.** A `spec_reviewer` session (CR-1), disjoint from the spec author and from every
   implementer, fills a `cleanroom_spec_review.v1` record:
   - **Element table.** Every equation, algorithm step, constant, data layout and interface in the spec
     is one row, classified as one of `public_source` (citation with locator: DOI and section, standard
     and clause), `independent_derivation` (derivation included in the spec), `functional_requirement`
     (observable behaviour, no method), or `upstream_expression` (structure, naming, ordering or text
     taken from upstream code).
   - **Checklist.** C1 no code or pseudocode that mirrors upstream control flow; C2 no upstream
     identifiers, file names or line references; C3 every constant has a `public_source` or
     `independent_derivation` row; C4 no row is `upstream_expression`; C5 every `public_source` citation
     resolves and supports the row; C6 material under a restrictive licence or contract (CR-6) is
     flagged.
   - **Positive control.** The review harness gives the reviewer the spec with one **planted leak**
     drawn from a controls corpus (an upstream-style identifier, a mirrored loop, an uncited constant).
     A review that does not flag the planted item is invalid and is recorded as `control_missed`. The
     reviewer is not told a control exists in the dispatch prompt beyond the standing statement that
     reviews are controlled.
3. **Release.** A person's judgement record, step `release_clean_room_spec`, names the `spec_sha256`,
   the scan output sha256 and the review record sha256. Agents may propose; only a person releases
   (as OD18 does for `permitted_use_basis`).

- A new `spec_sha256` entry needs its own review and release.
- `release_clean_room_spec` is a new entry in `JUDGEMENT_STEPS`, which is a closed list tied to epic
  §10.2 (owner item OD-CR3).
- **Axis state.** `verified` when every `spec_sha256` an implementer session worked under has a release
  dated before that session's `started`. `failed` when any implementer session opened under an
  unreleased revision, when a review has `control_missed`, or when C4 has an unwaived row.

AC-4.1 `bth cleanroom spec-review scaffold --record R --spec P` writes a review template with one row per detected element and the checklist.
AC-4.2 `bth cleanroom spec-review validate` checks row classification, citation presence, reviewer disjointness and the control result.
AC-4.3 `bth cleanroom spec-release --record R --spec-sha S --judgement J` appends the release to the ledger.
AC-4.4 `bth cleanroom assess` derives the axis state from ledger entries and session records only.
AC-4.5 The controls corpus ships with at least one planted item per checklist item C1-C3.
**NC:** reviewer shares a `dispatch_id` with the spec author [`CLEANROOM_ACTOR_CONFLICT`]; release judgement whose actor is an agent [refused]; a constant row with no source [C3 fails]; a review that misses the planted leak [`control_missed`, release refused]; an implementer session opened one second before the release timestamp [axis `failed`]; a spec edited after release without a new `spec_sha256` [detected by hash, axis `failed`]; a release naming a review record for a different `spec_sha256` [refused].

### CR-5 Similarity axis: calibration before use (closes G5)

WP25 item 4 defines the scan and calls it supplementary. This package decides when it may count.

- **Calibration experiment**, pre-registered with a bathos sidecar before it runs. Labelled pairs:
  `ported` (modules in the user's projects whose provenance is `ported` or `vendored`, against their
  pinned upstream) and `independent` (implementations of the same published method with no shared
  lineage). The sidecar fixes the metric, the pair list by sha256, and the outcome conditions.
- **Thresholds.** Any cut-off is a choice. The spec fixes none. The calibration reports the score
  distributions for both classes and the owner sets a threshold by judgement record with its basis
  stated (the false-positive and false-negative counts at that threshold on the calibration set).
- **Sample floor.** With fewer than 30 pairs per class the result is reported as descriptive only and
  the axis stays `not_evaluated`. The floor of 30 is the epic §7.7 planted-case floor, reused for
  consistency, not derived from a power calculation.
- **Cross-language pairs** (for example a PyTorch upstream and a JAX implementation) are calibrated
  separately from same-language pairs. A language pair with no calibration is `not_evaluated`.
- **Axis state.** `verified` when the calibrated scan flags nothing; `failed` on an unadjudicated flag;
  `waived` when a person's judgement accepts each flag; `not_evaluated` otherwise.
- Scan detail is verifier-only. The implementer-visible result is a count (OD7).

AC-5.1 The calibration script and sidecar are committed before the run; the run record evaluates its outcome.
AC-5.2 `bth cleanroom assess` reports `similarity: not_evaluated` with reason `uncalibrated` when no threshold judgement exists for the language pair.
AC-5.3 With a threshold judgement, a flag above threshold yields `failed` until adjudicated.
**NC:** 29 pairs in a class [descriptive only; axis `not_evaluated`]; a threshold judgement with no stated basis [refused]; a copied upstream function with identifiers renamed [flag, on the same-language fixture]; a calibration pair list changed after the run [sidecar hash mismatch, calibration void].

### CR-6 Licence and use-contract policy (closes G6)

The policy is the owner's, recorded and applied by tool. It answers "does my stated policy permit this",
never "is this lawful".

- **Policy file** `.bth/cleanroom/licence_policy.toml`, hashed into each assessment. Rows map
  (`licence_or_contract_id`, `relationship`) to `allowed`, `needs_basis` or `blocked`, with an
  `obligations` list (free text entered by the owner, for example attribution or share-alike).
- **No shipped verdicts.** bathos ships the schema and an empty policy. Any pair with no row is
  `needs_basis`. This prevents a default table being read as clearance.
- **Use-contract registry** in the same file: `[[contract]]` with `id`, `kind` (`eula` | `tos` | `dua` |
  `model_licence` | `other`), `text_sha256`, `source`, `obligations`. It covers terms that have no SPDX
  id (weights licences, data-use agreements, API terms).
- **Basis.** `needs_basis` is satisfied by an owner-confirmed `permitted_use_basis` judgement, the
  mechanism OD18 already defines for references, extended here to `[provenance]` module entries and
  run-sidecar `[port_provenance]`.
- `licence_sha256` (hash of the licence text at the pinned revision) is required for every relationship
  other than `inspired` once the gate is in `enforce`.
- **Axis state.** `verified` when every module entry resolves to `allowed`, or `needs_basis` with a
  confirmed basis; `failed` on `blocked`, on a missing basis, or on a missing `licence_sha256` in
  `enforce`.

AC-6.1 `bth cleanroom licence check --record R` prints one row per module entry: id, relationship, policy verdict, basis judgement id.
AC-6.2 The assessment records the policy file sha256.
AC-6.3 Report wording for this axis is "policy verdict"; the strings "compliant", "cleared" and "legal" do not appear in any output of this package (test).
**NC:** no policy file [every entry `needs_basis`]; a `blocked` pair [`failed`]; a basis judgement whose actor is an agent [not accepted]; a contract `id` used in a declaration but absent from the registry [`failed`, `contract_unregistered`]; a licence text whose sha256 changed at a new revision [`needs_basis` again].

### CR-7 Exposure ledger (closes G7)

An actor that has read an upstream may never implement a clean-room version of it. The ledger makes that
checkable across records and time.

- Ledger kind `cleanroom_exposure`: `actor` (person, or agent with `session_id`, `dispatch_id`,
  `agent_id`), `upstream_identity` (normalised repository URL and package names), `revision`,
  `source`, `observed_at`.
- **Exposure is per upstream identity, not per revision.**
- **Sources.** Opening a `verifier` or `spec_author` session for a record (automatic); a WP25 derived
  read-log hit on a denied path or URL; a CR-2 workspace-scan finding; a manual entry by the owner.
- **Lineage rule (conservative).** A session whose `parent_session_id` is exposed is exposed. A
  dispatched implementer therefore needs an orchestrating session that is not exposed to that upstream.
  This is the operational wall: the session that read upstream cannot dispatch the implementer.
- **Persons.** The owner is normally exposed. A person's edits to implementation paths already need a
  judgement under epic §5.4 item 2; the assessment lists them.
- **Model weights.** The implementer `model` is recorded. Memorisation is disclosed in the report as
  not assessed (epic §5.5) and does not create a ledger entry.
- **Axis state.** `verified` when no implementer actor, or ancestor, has an entry for the upstream;
  `failed` otherwise; `waived` by a person's judgement naming the entry.

AC-7.1 `bth cleanroom exposure add|list` and automatic entries from `session open` for `verifier` and `spec_author`.
AC-7.2 Implementer `session open` checks the ledger and the parent chain.
AC-7.3 `bth cleanroom assess` re-checks at assessment time, so exposure recorded after `open` still fails the axis.
**NC:** an implementer whose parent session opened a `verifier` session for the same upstream [refused in `enforce`, `CLEANROOM_EXPOSED`]; the same upstream under a mirror URL listed in the deny policy [same identity, refused]; an unrelated upstream [allowed]; an implementer with no `parent_session_id` on a surface where A10's probe showed parents are not obtainable [axis `not_evaluated`, reason `lineage_unknown`]; a deleted ledger entry [`verify_chain` fails, axis `failed`].

### CR-8 Assessment record and consumption (closes G8)

- `bth cleanroom assess <record>` writes `cleanroom_assessment.v1` to the parity store and a ledger
  entry: the five axis states with reasons, the epic level achieved, input sha256s (audit record, session
  records, review and release, fingerprint, policy file), gate stages, and a fixed residual statement
  ("memorisation by the implementer model is not assessed").
- **Report.** The parity report's provenance section shows the five states and the level achieved beside
  `level_claimed`. The implementer view shows states and counts only.
- **Claims.** `_check_port_provenance_for_claim` (`claim.py:466`) is extended: a claim that sets
  `independent`, `clean_room` or `claims_independence` requires an assessment for the cited record that
  meets the claim's stated requirement. The requirement is declared in
  `[confounds.reference_parity]`: `min_clean_room_level` and `required_axes`. bathos sets no default
  level; a claim that asserts independence without stating the requirement is refused with the list of
  what must be stated (owner item OD-CR1 may set a project default).
- **Legacy.** A `clean_room` record with no assessment is shown as `L1 (legacy, declared)` per OD15, all
  axes `not_evaluated`, and cannot support an independence claim.
- **PRTY-005** moves from `warning` to `error` for `clean_room` records when the PF6 gates reach
  `enforce`.

AC-8.1 The assessment is deterministic: same inputs, same sha256.
AC-8.2 The report shows achieved beside claimed and all five axis states.
AC-8.3 An independence claim citing a record with every required axis `verified` or `waived` and the level met passes the check.
AC-8.4 MCP mirror of `assess`.
**NC:** a required axis `not_evaluated` [claim refused; R1]; an assessment whose stored input sha256 no longer matches the file [`failed`, `evidence_missing`]; a legacy record cited for independence [refused, names the missing assessment]; an independence claim with no `min_clean_room_level` [refused]; gates at `shadow` [the claim check emits a note and does not refuse].

### CR-9 Promotion

Each of the four new PF6 gates is promoted by the epic §7.7 procedure as WP35b does for the hook: a
planted case set with at least 30 positive and 30 negative cases, 5 + 5 confirmed by the owner, a sidecar
with `[outcomes]` committed before the run, and the `cisternal shadow check` decision.

AC-9.1 One pre-registered promotion experiment per gate; its run record evaluates the outcome.
**NC:** 29 positives [refused, `insufficient_labels`]; 4 owner-confirmed negatives [refused].

## 6. Sequencing

| Order | Package | Depends on |
|---|---|---|
| 1 | CR-1 session records | WP22 (done); probe AC-1.6 |
| 1 | CR-6 licence policy | WP22 (done) |
| 2 | CR-7 exposure ledger | CR-1 |
| 2 | CR-3 fingerprint | none |
| 3 | CR-4 spec-review gate | CR-1, CR-7; WP25 leak scan for step 1 (until then step 1 is `not_evaluated` and release is refused in `enforce`) |
| 3 | CR-8 assessment and claim consumption | CR-1; reads whatever axes exist |
| 4 | CR-2 isolation consumer and workspace scan | WP24, WP25, CR-3 |
| 4 | CR-5 similarity calibration | WP25 item 4, CR-3 |
| 5 | CR-9 promotion | each gate built |

CR-1, CR-6, CR-7, CR-8 need nothing from the unbuilt epic packages and remove the unevidenced
independence attestation (G8) on their own: once CR-8 ships, a `clean_room` label alone stops
supporting an independence claim.

## 7. Owner decisions requested

| Id | Decision | Recommendation |
|---|---|---|
| OD-CR1 | Project default for `min_clean_room_level` and `required_axes` on independence claims | No default; each claim states it |
| OD-CR2 | Whether the fingerprint may hold the upstream identifier set, given it is verifier-only | Yes; it is needed for the spec scan |
| OD-CR3 | Add `release_clean_room_spec` to the closed judgement step list (epic §10.2 revision) | Yes |
| OD-CR4 | Epic revision for the PF6 gate count (31 to 35) | Yes |
| OD-CR5 | The conservative lineage rule (exposed parent means exposed child) | Yes; relax only with evidence that a dispatch prompt was leak-scanned |
| OD-CR6 | Clean-room transcript retention (the OD14 question the epic defers to WP25) | Hash and reference, as for judgement sessions |

## 8. Pre-mortem carried from the brainstorm

| Failure | Countermeasure here |
|---|---|
| Gates stay in shadow; label keeps flowing | CR-8 legacy rule and R1: no assessment, no independence claim, independent of gate stage for legacy records |
| Spec review becomes a rubber stamp | CR-4 planted-leak positive control; person-only release; reviewer disjointness by `same_actor` |
| Similarity never calibrated, read as passing | R1; CR-5 `not_evaluated` with reason |
| Implementer reaches upstream through an allowed channel | WP24 deny policy covers installed distributions and caches; CR-2 workspace scan covers copies; residual stated |
| Fingerprint leaks into an implementer worktree | R4; CR-3 store-location refusals; AC-3.3 |
| Policy defaults read as legal clearance | CR-6 ships no verdicts; AC-6.3 wording test |
| Exposure keyed on strings, new session passes | CR-1 `session_key`; CR-7 lineage rule and `lineage_unknown` |

## 9. What an assessment proves, and does not

It proves what each axis's inputs show and what epic §5.5 states for the level achieved. It does not
prove independence in fact, absence of memorisation, or compliance with any licence or contract. The
report never uses "untainted", "compliant" or "cleared".

## Revision log

- r0 (2026-12-09): first draft from brainstorm `588a4b48` and a read of epic §5 at revision 11.
