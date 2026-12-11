---
title: 'Clean-room evidence completion: session binding, spec-review gate, similarity, licence policy, exposure ledger and independence consumption (delta on parity epic 261123 §5)'
description: 'Delta spec on the parity-evidence epic: binds bathos to WP23-25 for isolation and adds the evidence axes the epic leaves open, so a clean_room label cannot attest independence without evidence.'
status: draft
task_id: 261209_clean-room-isolation-evidence
date: '261209'
artifact_url: https://claude.ai/artifact/8LuM7kUBhyq7b95mpXSK8y
backlog_ids: ''
adversarial_review: 'round 1: challenger dsp_b1f854c1cccd55d1 (6 blocking), defender dsp_7b0212d6f8714e1d; round 2: challenger dsp_eb9b694b20225c10 (4 blocking), defender dsp_b1668c8122a988e9; round 3: challenger dsp_45e3bf847200b6dd (3 blocking), defender dsp_c52f30e9dd1a5873; round 4: challenger dsp_6a143dcb982a7c44 (5 blocking), defender dsp_459ec5be72da9660; round 5: challenger dsp_80335600869484c2 (2 blocking, 15 warning), no defender; r5 applies the 2 blocking fixes without re-review and listed the warnings as open; r6 resolves those 14 items (section 10); round 6 (targeted at r5 and r6): challenger dsp_ff32b5221f43ccb9 (1 blocking, 12 warning, 2 suggestion), defender dsp_ef3ea01368359378 conceded all 15 (4 in part); r7 applies them (section 11). round 7 (targeted at r7): challenger dsp_4ce52e20dfc1742b (1 blocking, 9 warning, 2 suggestion), defender dsp_c3f5e5bc97d7ae45 conceded all 12 (3 in part); r8 applies them (section 12). round 8 (targeted at r8): challenger dsp_93851762f2f77304, verdict CONVERGED (0 blocking, 2 warning, 3 suggestion); r9 applies those five by direct edit, with no defender round (section 13). CONVERGED at round 8. round 9 (targeted at r9, r10 and r11): challenger dsp_e68fdc5d60759eb7, verdict NEEDS_WORK (4 blocking, 6 warning, 1 suggestion), every blocking objection in the r11 actor-identity change; defender dsp_9691e50831c1c30d conceded 10 (7 in part), rebutted none, and C9-11 needed no change; r12 applies them (section 15). round 10 (targeted at the CR-1 identity rules of r12): challenger dsp_62e87e4ca342918f, verdict NEEDS_WORK (2 blocking, 8 warning, 1 suggestion); defender dsp_e13dfd303f62a622 conceded all 11 (5 in part); r13 applies them (section 16) and removes the parent fields, the chain walk and one reason code. round 11 (short check of r13's identity rules): challenger dsp_a01a2dafb82b25bb, verdict NEEDS_WORK (1 blocking, 1 warning, 1 suggestion), all three applied by direct edit as r14 with no defender round (section 17); its checks A to G otherwise held. r14 is not re-reviewed. r15 reformats the document to spec template v1 and changes no rule. high-level review: oracle on Fable dsp_9ff30fd38235ad63, PROCEED_WITH_CHANGES (2 blocking, 7 warning, 2 suggestion); r16 applies it (section 18)'
---
# Clean-room evidence completion: session binding, spec-review gate, similarity, licence policy, exposure ledger and independence consumption (delta on parity epic 261123 §5)

## Goal

bathos today checks a `clean_room` provenance label for shape and then trusts it. This spec makes the
label carry evidence on five axes (isolation, spec review, similarity, licence policy and exposure), so
that a claim of independence from an upstream implementation cannot rest on the label alone. It serves
a researcher who reimplements published methods and must show, to themselves and to a reader, what
was and was not done to keep the reimplementation separate from the original code. It is a delta on
parity epic 261123 section 5 and consumes that epic's isolation packages without changing them.

## Non-goals

- Re-specifying the hook, deny policy, OS layer, canary or collectors (epic §5.3-5.4).
- Any legal determination. Every output is evidence or a verdict under a policy the owner wrote, never
  a statement of compliance (epic §2.4).
- Patents and trade secrets.
- Whether an extracted equation or algorithm is idea or protected expression. CR-4 records a reviewer's
  classification and a person's release. The releasing person owns that call. CR-6 gives only the
  owner's policy verdict for handing the spec to an implementer (`spec_derived_use`).
- Checking that `obligations` in the licence policy are met. They are the owner's notes, printed and
  labelled "not checked".
- The reuse terms of the papers and documents cited in `public_source` rows.
- Absence of model memorisation (epic §5.5): disclosed, never graded.

## Functional requirements

Each requirement is one work package of section 5, which holds its rules, acceptance criteria (AC)
and negative cases (NC).

- FR-1: bathos records each clean-room session in the parity ledger, with its role, its git state and the collector evidence that ties it to a real session (CR-1).
- FR-2: bathos computes the isolation state and the level achieved for a record from its session chain and, when they exist, the WP25 audit records and a workspace scan (CR-2).
- FR-3: `bth cleanroom fingerprint` writes a fingerprint of an upstream checkout that only a verifier may read (CR-3).
- FR-4: An implementer may be given a functional spec only after a machine scan, a review by a reviewer who has not read upstream, a paired control review and a release by a person (CR-4).
- FR-5: The similarity axis counts only for a language pair whose scan was calibrated by a pre-registered experiment (CR-5).
- FR-6: bathos applies the owner's licence and use-contract policy file to each upstream of a record and reports the verdict as policy, never as law (CR-6).
- FR-7: bathos keeps a ledger of which sessions and persons were exposed to which upstream, and treats an implementer whose lineage holds a matching entry as exposed (CR-7).
- FR-8: `bth cleanroom assess` writes one reproducible assessment per record, and a claim of independence is refused at every gate stage unless a current assessment covers the run with isolation verified or waived by a person (CR-8).
- FR-9: Each new clean-room gate is promoted from shadow by a pre-registered experiment on planted cases (CR-9).
- FR-10: The gate stage loader reads the five clean-room gate names, and a gate with no mode-state file reads as `shadow` with finding `gate_unconfigured` (AC-8.7).

## Acceptance

One test file per requirement. Its tests are that work package's AC and NC lists in section 5. None
of these files exists at the base commit, so each command fails there.

- [FR-1] `uv run pytest tests/test_cleanroom_session.py -q`
- [FR-2] `uv run pytest tests/test_cleanroom_isolation.py -q`
- [FR-3] `uv run pytest tests/test_cleanroom_fingerprint.py -q`
- [FR-4] `uv run pytest tests/test_cleanroom_spec_review.py -q`
- [FR-5] `uv run pytest tests/test_cleanroom_similarity.py -q`
- [FR-6] `uv run pytest tests/test_cleanroom_licence.py -q`
- [FR-7] `uv run pytest tests/test_cleanroom_exposure.py -q`
- [FR-8] `uv run pytest tests/test_cleanroom_claim.py -q`
- [FR-9] `uv run pytest tests/test_cleanroom_promotion.py -q`
- [FR-10] `uv run pytest tests/test_cleanroom_gate_stages.py -q`

## Assumptions

Every row is something the design builds on, so each is marked load-bearing. The evidence cell
holds what was read or probed, and where. None is yet a spike record in the evidence ledger, so
`praxia spec lint --check-evidence` reports these rows; the default lint does not read them.

| id | text | load_bearing | status | evidence |
|----|------|--------------|--------|----------|
| A1 | `GATE_FAMILIES` values may hold non-G gate names | yes | verified | verified, `parity/gate_ladder.py:35-56` |
| A2 | `same_actor`: shared `dispatch_id`, else shared `session_id`; persons by normalised name; agent ≠ person. An orchestrator with no `dispatch_id` and its dispatched child are different actors | yes | verified | verified, `parity/judgement.py:340-358` |
| A3 | `issue_clean_room` is an existing judgement step usable for release; `JUDGEMENT_STEPS` is not extended | yes | verified | verified, `parity/judgement.py:69-82`; epic line 3367 |
| A4 | The parity ledger is an append-only hash chain; `kind` is a free string; `append_entry` requires `kind`, `record_id`, `declaration_sha256`, `pair_key`, `payload`; `verify_chain` detects gaps and hash breaks but not a truncated tail | yes | verified | verified by the round-1 reviewers, `parity/ledger.py:319-359,481-492` |
| A5 | `permitted_use_basis` exists on `[[reference]]` only; `licence_sha256` exists on run-sidecar `[port_provenance]` only (`sidecar.py:508`, `validate.py:4340`), not on record `[provenance]` module entries | yes | verified | verified, `parity/schema.py:2241-2248` |
| A6 | Implementer projections and `implementer_view_sha256` exist | yes | verified | verified, `parity/provenance.py:139,178`, `parity/discrepancy.py:82` |
| A7 | WP23, WP24, WP25, WP29b, WP35b are unimplemented | yes | verified | verified for bathos and cisternal `src/` by grep on 2026-12-09; other branches **unverified** |
| A8 | Gate stages are `shadow`, `advisory`, `enforce` | yes | verified | verified, `parity/gate_ladder.py:28`, `parity/axes.py:49` |
| A9 | The Claude Code sandbox read-deny qualifies as the OS layer when the canary check passes | yes | not re-probed | taken from epic §5.3 (S5, S19); not re-probed |
| A10 | A bathos command can read the running session's `session_id`, and `dispatch_id` or `agent_id`, on Claude Code | yes | probed, true in part | probed 2026-12-10 on Claude Code 2.1.341, **true in part**. A shell command in a top-level session reads its `session_id` from `CLAUDE_CODE_SESSION_ID`. A shell command in a subagent reads the same variable and gets its **parent's** `session_id`; no variable carries an `agent_id` or `dispatch_id`. A subagent's transcript records carry the parent's `sessionId` and its own `agentId`. Other surfaces not probed |
| A11 | A token k-gram and AST-shape scan separates ported from independent code at a usable error rate | yes | unverified | **unverified**; CR-5 is the experiment; cross-language may never calibrate |
| A12 | An implementer session cannot read the verifier store or write the ledger | yes | unverified | **unverified**, and false at `L1`; true only where WP24's deny policy lists those roots and the canary passes (CR-3) |
| A13 | All roles run as the same OS user, so file permissions separate nothing | yes | stated | stated; this is why R4 relies on the deny policy, not on modes |
| A14 | A session cannot forge another session's ids in a collector record | yes | probed, true in part | probed 2026-12-10, **true only under the sandbox**. Praxia dispatch records (`.praxia/dispatches.jsonl`) are written by a hook outside the session, as plain JSONL with no hash chain. From a sandboxed worktree session and from its subagent, that file, the subagent report directory and the transcript directory are not writable (`test -w`). A session whose working directory is the main checkout, or one allowed to run unsandboxed shell commands, could write them; that was not attempted. So these collectors are forgeable at `L1` and protected only where the deny policy lists them (R4). Record fields, read 2026-12-10: a `mint` record holds the dispatching `session_id`, the `dispatch_id` and the prompt's sha256; a `join` record holds the `dispatch_id`, the `agent_id` and `meta_path`, the path of the harness's meta file for that agent. Neither holds a spawn depth or a parent agent |
| A15 | The WP25 audit record will expose at least `level_achieved`, `l3`, `findings[]`, `sessions[]` (each a (`session_id`, `agent_id`) pair, with an empty `agent_id` for a top-level session), each session's working directory, and its own sha256 | yes | unverified | **unverified**, WP25 is unbuilt; the field names are to be fixed in WP25's own spec |
| A16 | An archived implementer transcript contains the prompt text, and the spec text or a marker from which the spec sha256 can be recomputed | yes | probed, true in part | probed 2026-12-10 on one subagent transcript, **true for the prompt, false for the spec text**. The first transcript record holds the prompt as one string, and its sha256 equals the `prompt_sha256` the dispatch hook wrote in its own record. The spec reaches the session through file-read results that carry line-number prefixes and paging, so its sha256 cannot be recomputed. CR-4 therefore uses a marker line in the prompt. Top-level implementer transcripts and other surfaces not probed |
| A17 | One authoritative ledger on a filesystem with atomic link | yes | verified | verified as the ledger's own stated requirement, `parity/ledger.py:29,362-410` |
| A18 | A gate with no mode-state file can be treated as `shadow` | yes | verified in part | verified in part, read 2026-12-10: a missing stage defaults to `shadow` for G codes (`parity/axes.py:71`), but the loader keeps only feature names that match the G-code pattern (`parity/gate_ladder.py:345-349`), so the five clean-room gate names are not loaded today. AC-8.7 is the loader extension |
| A19 | A run record carries `git_hash` and `git_dirty`, taken from the checkout the executed script lives in; `bth run` does not require a clean tree, and `git_hash` may be `"unknown"` | yes | verified | verified by the round-3 defender, `git.py:66-78`, `checker.py:26,98-102` |
| A20 | `git ls-tree -r --full-tree <commit> -- <paths>` treats each path literally (no wildcard), matches only at directory boundaries, lists entries in tree order whatever the argument order, and prints nothing with exit 0 for a path that does not exist | yes | verified | verified by a throwaway probe on git 2.43.0, 2026-12-09; AC-1.7 makes it a test |
| A21 | `[implementation]` on a parity record has no path field today (`name`, `repo`, `licence`, `loads_trained_parameters`, `weights`; `revision` is forbidden) and does not reject an unknown key | yes | verified | verified by the round-4 defender, `parity/schema.py:2147-2184` |
| A22 | A run-sidecar `[port_provenance]` entry names its module by a string (`module`) and has no path field | yes | verified | verified, read 2026-12-10, `sidecar.py:499-511`; both `module` and `upstream` default to the empty string, and the top-level block counts as an entry only when `upstream` or `relationship` is set (`claim.py:483`) |
| A23 | The judgement store can report whether a judgement id is still effective | yes | verified | verified, read 2026-12-10, with one correction. Judgements are an append-only hash chain of their own at `<store>/judgements`, separate from the parity ledger (`parity/judgement.py:812-814, 1014-1053`), so a new judgement adds no entry of a kind `scope_head_entry_id` tracks. `superseded_by(store, id)` returns the id of the record that supersedes a judgement, or `None` (`:871-881`). A superseding record must have the same step and subject, and a record can be superseded once (`:971-986`). `validate_recorded_judgement` refuses a superseded judgement by default (`:884-909`). **There is no void or retraction**: the only way a judgement stops being effective is supersession |
| A24 | The WP25 leak scan output is deterministic and lists its flags in a fixed order | yes | unverified | **unverified**, WP25 is unbuilt; to be fixed in WP25's own spec. Blocks adjudication of spec-scan flags (CR-4 step 4) |
| A25 | The harness's meta file for a subagent (`agent-<id>.meta.json`, beside its transcript) tells a subagent dispatched by a top-level session from one dispatched by another subagent | yes | verified | verified on Claude Code 2.1.341, 2026-12-10. One session holds 212 depth-1 and 16 depth-2 meta files, and no depth-1 file has `parentAgentId`. A nested dispatch was then probed once: the inner subagent gets its own `mint` and `join` record; its `mint` carries the **top-level** `session_id`, exactly as a depth-1 dispatch does, so a `mint` record alone cannot tell depth 1 from depth 2; its meta file reads `spawnDepth` 2 and a `parentAgentId` equal to the outer subagent's `agent_id`. **Unverified:** other Claude Code versions, other surfaces, and that a depth-1 meta file always carries `spawnDepth`. CR-1 trusts only `spawnDepth` 1 with no `parentAgentId`. `parentAgentId` is deliberately not used to corroborate a nested parent: that needs the outer's `join` record, which exists only if the outer was dispatched with a header, and then the outer must itself be corroborated, which brings chain walking back. A gap is fail-safe; a wrong corroboration is not |
| A26 | A new judgement with the same step and subject as an earlier one can be recorded without `supersedes` | yes | verified | verified, read 2026-12-10, `parity/judgement.py:971-975`: `_check_append` returns before any step or subject check when `supersedes` is empty. So a waiver can be granted again after a withdrawal (§4) |
| A27 | A top-level transcript is told from a subagent's by its records | yes | verified | verified, read 2026-12-10 on two top-level and two subagent transcripts (one of them nested). Every record of a subagent transcript has a top-level `agentId`, and most have a top-level `isSidechain` of true. A top-level transcript has no record with a top-level `agentId` and none with `isSidechain` true; `agentId` does appear nested, inside the result of an agent launch, so a search for the bare key is wrong. Each file carries one `sessionId`. **Unverified:** other versions and surfaces |
| A28 | A `join` record's `agent_id` is the `agentId` in the subagent's transcript records and in its meta file name; dispatch records for a worktree session are in the primary checkout's `.praxia/` | yes | verified | verified by read, 2026-12-10: `dispatches.jsonl:306` against the transcript it names, and this worktree session's own records. Observed at `dispatches.jsonl:304-306`: a dispatch id with a `mint` record and no `join`, the real `join` standing under a second `mint`; CR-1 treats that as not `bound`. **Unverified:** that WP25's `sessions[]` will use the same `agent_id` (A15) |

## Prior art

- `~/projects/agentic-parity-paper/.praxia/docs/specs/261123_parity-evidence-standard-epic.md` section 5: the isolation levels, the policy hook, the deny policy, the trace audit and the promotion package (WP23, WP24, WP25, WP29b, WP35b). Designed there, not built; this spec consumes them (section 0).
- `src/bathos/parity/provenance.py`: the WP22 clean-room declaration, `check_spec_sha256_append_only` and the comment scan `find_cleanroom_source_contradictions`.
- `src/bathos/parity/schema.py:1700-1794`: format checks on `deny_policy_sha256`, `level_claimed` and `implementer_sessions`.
- `src/bathos/parity/judgement.py`: `same_actor`, the `issue_clean_room` step and the append-only judgement chain, all reused.
- `src/bathos/parity/ledger.py`: the hash-chained parity ledger that the new entry kinds are appended to.
- `src/bathos/parity/gate_ladder.py`: `GATE_FAMILIES["PF6"]` and the stage loader that FR-10 extends.
- `src/bathos/claim.py:466-534`: `_check_port_provenance_for_claim`, the check that FR-8 changes.
- `.praxia/docs/specs/261209_design-the-architecture-that-makes-batho.md`: the brainstorm record this spec was derived from.

Queries:
- `rg -n 'clean_room|cleanroom' src/bathos` and the same in cisternal's `src/` (2026-12-09; A7).
- `rg -n 'port_provenance|claims_independence|reference_parity' src/bathos/claim.py`
- `rg -n 'implementer_sessions' src/bathos/parity`
- `rg -n 'load_parity_gate_stages' src/bathos`
- A read-only count of claim files under `~/projects` that assert independence (2026-12-10; D6).

## Risks

Carried from the brainstorm's pre-mortem. Each line is a way this could fail, then what the spec does about it.

- Gates stay in shadow; label keeps flowing. Countermeasure: R5 and CR-8: isolation `verified` or person-waived at every stage, or no claim; R7 wording otherwise.
- Spec review becomes a rubber stamp. Countermeasure: CR-4 control review in a separate session; person-only release; lineage disjointness; limit stated.
- Similarity never calibrated, read as passing. Countermeasure: R1; CR-5 `not_evaluated` with reason.
- Implementer reaches upstream through an allowed channel. Countermeasure: WP24 deny policy; CR-2 scan as a floor; residual stated.
- Fingerprint leaks into an implementer session. Countermeasure: R4; CR-3 deny roots and canary; `verifier_store_not_denied` caps isolation at `L1` and sets similarity `not_evaluated`.
- Policy defaults read as legal clearance. Countermeasure: CR-6 ships no verdicts; AC-6.3 wording test.
- Exposure keyed on strings, new session passes. Countermeasure: R8: lineage from collectors only; `registered`-only is `lineage_unknown`, never `verified`.
- A run cites someone else's verified record. Countermeasure: CR-8 coverage by content: the run's tree under the attested `paths` must equal the sealed tree.
- A waiver outlives the evidence it covered. Countermeasure: §4: a waiver is bound to the latest seal and to the full reason set, and a new one makes the assessment stale.

## Design decisions

The owner confirmed each of these on 2026-12-10. The `OD-CR` id in each title is the name the
rest of the spec uses.

- **D1. OD-CR2: Whether the fingerprint may hold the upstream identifier set, given R4.** Decided: Yes; the spec scan needs it.
- **D2. OD-CR4: Epic revision for the PF6 gate count (31 to 35).** Decided: Yes.
- **D3. OD-CR5: The conservative lineage rule.** Decided: Yes.
- **D4. OD-CR6: Copy implementer transcripts into the parity store at `seal`; hash and reference for other roles (the OD14 question the epic defers to WP25).** Decided: Copy for implementers.
- **D5. OD-CR9: Carve isolation out of shadow-first: an independence claim is refused at every gate stage unless it has a current assessment covering the run, with isolation `verified` or waived by a person.** Decided: Yes.
- **D6. OD-CR10: `claim validate` reports already-registered independence claims with no assessment; no grandfathering.** Decided: Yes. A read-only scan on 2026-12-10 found 157 claim files in 23 projects under `~/projects`, none asserting independence, so nothing is flagged today.
- **D7. OD-CR12: Allow a person with an exposure entry to give waivers, including for their own exposure, shown as `waiver_by_exposed_person: true`.** Decided: Yes; a single researcher has no one else to waive.
- **D8. OD-CR13: Add `[implementation] paths` to the parity record schema; independence is attested only for code under those paths.** Decided: Yes.
- **D9. OD-CR14: Allow a person to waive a named workspace-scan match (`scan_match`), for example an identical licence text.** Decided: Yes; otherwise one shared boilerplate file ends the record.
- **D10. OD-CR15: A repeat `seal` with the same transcript sha256 may append `collector_evidence` once, when the stored evidence is not complete and the new reading is (CR-1).** Decided: Yes; otherwise a `seal` run where the dispatch records cannot be read ends the record.
- **D11. OD-CR16: Build the claim refusal `no_assessment` in the first slice, before `assess` exists.** Decided: Yes. Until order 3 of section 6 is built, no claim that asserts independence can be registered; none exists today (OD-CR10 count).
- **D12. OD-CR17: How the first implementer session's starting tree is treated.** Decided: an empty path is allowed at `open`; a starting tree that already holds files carries the waivable isolation gap `preexisting_code`.
- **D13. OD-CR18: Whether a claim that cites a `clean_room` run without asserting independence is reported.** Decided: yes, as the finding `cleanroom_label_not_claimed`, never a refusal, built in the first slice.
- **D14. OD-CR19: Whether the paired control review, the similarity calibration and gate promotion are built as specified.** Decided: deferred, as in the table under `## Deferred (with triggers)`; nothing is removed, and the choice is made when order 3 is planned.

## Deferred (with triggers)

A high-level review (section 18) judged these out of proportion for one researcher with no
independence claim registered today. Their text stays in section 5 as written.

| Deferred item | Reopen when |
|---|---|
| The paired control review in CR-4 (one reviewer session and a person's release remain) | the `cleanroom_spec_review` gate is proposed for promotion out of `shadow` |
| CR-5, similarity calibration | a record whose implementation and upstream share a language needs the similarity axis to count |
| CR-9, promotion experiments for the four new gates | the owner wants one of those gates to refuse, not only report |
| A helper that mints the dispatch id, runs `open`, dispatches and seals in one step | the first real record has been made by hand |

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
- **CLI namespace.** WP25 owns `bth cleanroom audit`. This spec adds `bth cleanroom session`,
  `fingerprint`, `scan-workspace`, `spec-review`, `spec-release`, `licence`, `exposure` and `assess` in
  the same group.
- Brainstorm record: contemplex session `588a4b48`, artifact
  `.praxia/docs/specs/261209_design-the-architecture-that-makes-batho.md`. The session ran before the
  epic was located, so its "isolation" ideas are superseded by epic §5.3; its axis structure, runner-up
  steelman and pre-mortem are carried here (§8).

## 1. Problem

bathos v0.20.0 implements only the declaration half of epic §5 (WP22). A `clean_room` label is checked
for shape and internal consistency and then trusted.

| # | Gap | Evidence in bathos | Epic coverage | Closed by this spec? |
|---|---|---|---|---|
| G1 | Isolation is declared, never evidenced | `deny_policy_sha256`, `level_claimed` are format-checked only (`src/bathos/parity/schema.py:1700-1794`) | Designed (WP23, WP24), not implemented | Only once WP24 and WP25 exist; CR-2 is the consumer |
| G2 | The clean-room gate is a name | `clean_room_hook` in `GATE_FAMILIES["PF6"]` (`parity/gate_ladder.py:55`) with no implementation; `issue_clean_room` only in `JUDGEMENT_STEPS` (`parity/judgement.py:78`) | Designed (WP24, WP35b), not implemented | Same as G1 |
| G3 | Session identities are free strings | disjointness is string inequality (`schema.py:1780-1789`, `parity/declare.py:261`) | Partly: collectors at audit time (§5.4) | Registration by CR-1; identity only when a collector corroborates |
| G4 | The functional spec is hashed, not reviewed | `check_spec_sha256_append_only` (`parity/provenance.py:240`) | Partly: a machine leak scan (§5.4 item 5) | CR-4, with the stated limit that the reviewer does not compare against upstream |
| G5 | Leak detection is a comment regex | `find_cleanroom_source_contradictions` (`provenance.py:506`) | Designed (WP25 items 3-5), supplementary and uncalibrated | Same-language only, after CR-5's experiment; cross-language is experiment-gated (A11) |
| G6 | Licence is a bare SPDX string | `_SPDX_ID_RE` (`provenance.py:32`); PRTY-005 is `warning` | Only for *references* that are run (OD18, `schema.py:2241`) | CR-6, as an owner policy verdict; see §9 for what stays out |
| G7 | No record of who was exposed to which upstream | none | Not covered | CR-7, with untracked channels stated as residual |
| G8 | Independence is attested from the label alone | `_check_port_provenance_for_claim` accepts `relationship == "clean_room"` with `read_upstream_source != true`, and returns no error when the run has no `port_provenance` at all (`src/bathos/claim.py:476-520`) | Not covered | CR-8: an independence claim needs a current, in-scope assessment whose isolation axis is `verified` or waived by a person, at every gate stage (R5). Until WP24 and WP25 exist, that means every independence claim is refused unless a person waives isolation on the record |

## 2. Scope

**In scope.** The bathos consumer contract for WP23-25 evidence (CR-2); session records (CR-1); the
verifier-only upstream fingerprint (CR-3); the spec-review gate (CR-4); calibration of the similarity
axis (CR-5); the licence and use-contract policy (CR-6); the exposure ledger (CR-7); the assessment record
and its consumption by reports and claims (CR-8); promotion (CR-9).

**Out of scope.** Listed under `## Non-goals` above.

## 3. Assumptions

The table is under `## Assumptions` above (A1 to A28). The ids are unchanged.

## 4. Architecture: evidence axes

A clean-room record is assessed on five independent axes. Each axis has one of four states.

| State | Meaning |
|---|---|
| `verified` | The axis's checks ran on complete inputs and found nothing |
| `failed` | A check found a violation, or required evidence is missing or does not recompute |
| `not_evaluated` | The check could not run (gate not built, uncalibrated, input absent for a stated reason) |
| `waived` | Every reason the axis would carry is covered by a current `cleanroom_waiver` (Waivers, below), or the axis has no reason left and rests on an adjudication in a release it relies on (Adjudication at release, below) |

| Axis | Question | Source |
|---|---|---|
| `isolation` | Could the implementer sessions read upstream? | epic level achieved (WP24, WP25) + CR-1, CR-2 |
| `spec_review` | Was the functional spec scanned, independently reviewed and released before any implementer session? | CR-4 |
| `similarity` | Is the implementation suspiciously close to upstream? | WP25 item 4 + CR-3, CR-5 |
| `licence` | Does the owner's policy permit the access and the relationship under the upstream's licence or contract? | CR-6 |
| `exposure` | Was any implementer actor, ancestor or prompt author previously exposed to this upstream? | CR-7 |

Rules that hold everywhere:

- **R1.** `not_evaluated` is never read as `verified`.
- **R2.** The record's standing is the five states plus the epic level achieved. No scalar score.
- **R3.** Every check recomputes from stored inputs by sha256. A stored verdict whose inputs are missing
  is `failed`, reason `evidence_missing`.
- **R4.** Verifier-only material (fingerprint, similarity detail, reference locators, verifier-only TOML)
  and the parity store are roots in every implementer session's WP24 deny policy. Implementers receive
  counts only (OD7). Because all roles share one OS user (A13), the deny policy is the only control.
  The collector files a session must not write (praxia dispatch records, the transcript directory)
  are roots in that policy too (A14).
- **R5.** **Absence of evidence is not a gate verdict.** An independence claim is refused at every
  gate stage when any of these holds: there is no assessment; the assessment is stale; it does not
  cover the cited run (scope mismatch); the store is unreachable; or the isolation axis is neither
  `verified` nor waived by a person. Isolation is the one axis carved out of shadow-first, because it
  is what "clean room" means (OD-CR9). The other four axes are shadow-first: at `shadow` or `advisory`
  a `failed` or `not_evaluated` axis emits a finding and does not refuse.
- **R6.** Order is taken from ledger entry ids, never from clocks. `appended_at`, self-reported
  `started` and collector start times are informational. This assumes one authoritative ledger (A17);
  a ledger appended on two hosts breaks the hash chain and `assess` returns `failed`.
- **R7.** Independence is rendered as `independence: not evidenced` in every claim check output
  and finding unless every required axis is `verified` or `waived`. A report or `assess` output with
  no claim checks no run, so its line is always `independence: not evidenced (no run checked)`. No output
  uses the word "independent" on any other basis, at any gate stage.
- **R8.** A value supplied by the session that opens a record is a statement. It becomes evidence only
  when a collector the session does not write agrees with it.

- **R9.** `verified` needs at least one input. An axis whose rule quantifies over implementer
  segments, module entries or spec revisions, and finds none, is `not_evaluated`, reason `no_inputs`.

**Reasons.** An axis state carries a set of reason codes. `failed` wins over `not_evaluated`: if any
reason is a failure the state is `failed`, and the set lists every reason of both kinds.

**Waivers.** One ledger kind, `cleanroom_waiver`: `record_id`, `axis`, `judgement_id`, `waived_state`,
`waived_reasons[]` (sorted reason codes; a per-finding reason is written `code:<finding or entry id>`),
`last_seal_entry_id`. The judgement uses the existing step `issue_clean_room` with subject
`record:<id>/<axis>`, is made by a person, and states its basis. An axis is `waived` when all of
these hold:

- `waived_state` and `waived_reasons[]` equal the axis's current state and its full reason set;
- every reason in the set is waivable (registry below);
- `last_seal_entry_id` is the first `seal` entry of the record's latest sealed implementer segment
  (a repeat `seal` appends a later entry that holds evidence only, CR-1).

So a new seal, a new reason or a changed state voids a waiver, and a record with no sealed implementer
segment cannot be waived on any axis. The person may be one with an exposure entry; the report then
shows `waiver_by_exposed_person: true` (OD-CR12).

**Withdrawing a waiver, release or basis.** Judgements are never voided (A23). A person withdraws
one by recording a judgement that supersedes it; the judgement store requires the same step and
subject and nothing else. Three consequences, stated here once:

- The superseded judgement is no longer effective, so the entry that names it is treated as absent
  at `assess` (CR-8). The entry stays in the ledger.
- The judgement store does not check who supersedes. A person's waiver superseded by an agent's
  judgement is dropped. That direction is conservative and is accepted.
- A judgement can be superseded once, so a withdrawal cannot itself be withdrawn. `bth cleanroom
  waiver` refuses a `judgement_id` whose judgement supersedes another (input validation, every
  stage), so a withdrawal is never reused as a grant. Granting again needs a new judgement that
  supersedes nothing (A26) and a new `cleanroom_waiver` entry.

**Adjudication at release.** Spec-scan flags and `code_like` rows exist before any implementer
segment, so there is no seal to bind a waiver to. The releasing person adjudicates them inside the
`cleanroom_spec_release` entry (CR-4 step 4): `adjudications[]`, each a flag id or row id with a
stated basis. The entry is bound by sha256 to its `spec_sha256`, scan output and review, so a new
revision, scan or review needs a new release. An adjudicated flag or row is not a reason. A scan
flag the release did not adjudicate is a failure (`scan_flag`) that no later waiver covers; the
remedy is a new release. A `code_like` row it did not adjudicate refuses the release itself (CR-4
step 4). A spec-review axis with no reason left, but with at least one adjudication in a release it
relies on, is `waived`, never `verified`, and the report lists the adjudicated ids.

**Reason registry.** Every reason code an axis can carry. A `failure` makes the state `failed`. A
`gap` makes it `not_evaluated` unless a failure is also present. "Each" means one reason per finding,
flag, row or entry, named by its id.

| Axis | Reason | Kind | Waivable |
|---|---|---|---|
| `isolation` | `scan_match` (each), `symlink_out` (each), `audit_finding` (each) | failure | yes, by name |
| `isolation` | `level_overclaimed`, `overlapping_segments`, `paths_mismatch` | failure | no |
| `isolation` | `unsessioned_change`, `preexisting_code`, `audit_absent`, `audit_incomplete`, `level_l1`, `verifier_store_not_denied` | gap | yes |
| `isolation` | `no_inputs`, `segment_unsealed`, `post_seal_activity` | gap | no |
| `spec_review` | `prompt_flag` (each) | failure | yes, by name |
| `spec_review` | `scan_flag` (each) | failure | no; adjudicated only at release |
| `spec_review` | `opened_before_release`, `reviewer_exposed`, `spec_sha_mismatch`, `prompt_sha_mismatch` | failure | no |
| `spec_review` | `scan_absent`, `prompt_unscanned`, `spec_sha_unverifiable`, `prompt_sha_unverifiable` | gap | yes |
| `spec_review` | `no_inputs`, `lineage_unknown` | gap | no |
| `similarity` | `similarity_flag` (each) | failure | yes, by name |
| `similarity` | `no_inputs`, `uncalibrated`, `store_readable` | gap | no |
| `licence` | `relationship_blocked`, `access_blocked`, `contract_unregistered` | failure | no; the owner changes the policy or the registry |
| `licence` | `basis_missing` (each row) | failure | no; met by a basis judgement (CR-6) |
| `licence` | `no_inputs`, `licence_sha_missing` | gap | no |
| `exposure` | `exposed_session` (each), `exposed_person` (each) | failure | yes, by name |
| `exposure` | `no_inputs`, `lineage_unknown` | gap | no |
| any | `evidence_missing` | failure | no |

No reason depends on a gate stage, so an assessment is the same at every stage (CR-8).

**Axes and their gates.**

| Axis | PF6 gate | Stage-dependent consumers |
|---|---|---|
| `isolation` | `clean_room_hook` | none for the claim check: isolation is required at every stage (R5); the gate stage governs the hook itself (epic §5.3) |
| `spec_review` | `cleanroom_spec_review` | claim check; release refusals; refusal of an implementer `open` that names an unreleased spec or has an unscanned or flagged prompt; refusal of an exposed reviewer's `open` |
| `similarity` | `cleanroom_similarity` | claim check |
| `licence` | `cleanroom_licence` | claim check; PRTY-005 severity; a session `open` or a `fingerprint` run under a blocked `read_for_spec` |
| `exposure` | `cleanroom_exposure` | claim check; refusal of an exposed implementer's `open` |

**Staging of refusals.** Every refusal in the third column applies only when its gate is at
`enforce`. At `shadow` or `advisory` the action is recorded and the axis carries the matching reason
from the registry. `CLEANROOM_ACTOR_CONFLICT`, `CLEANROOM_SELF_REGISTRATION`,
`CLEANROOM_CONTROL_SHARED` and `CLEANROOM_REVIEW_UNCLEAN` are structural and refuse at every stage.
Every other refusal not named in the table (`record_has_no_impl_paths`, `impl_path_missing`,
`worktree_dirty`, `worktree_missing`, `record_has_no_modules`, `CLEANROOM_SEAL_CONFLICT`, a release
by an agent, a release naming a control hash, a missing refs snapshot, `scan-prompt` run by an
implementer, a malformed input) is input validation: refused at every stage, nothing written.

A gate with no mode-state file is treated as `shadow` with finding `gate_unconfigured`. The stage
loader reads only G-code gate names today, so it is extended to the five clean-room names (A18,
AC-8.7). If the
project opts `clean_room_hook` into `enforce` under OD5, nothing here changes.

## 5. Work packages

Each package lists acceptance criteria (AC) and negative cases (NC, required outcome in brackets).

**Ledger conventions for the new kinds** (`cleanroom_session`, `cleanroom_exposure`,
`cleanroom_spec_review`, `cleanroom_spec_release`, `cleanroom_scan`, `cleanroom_waiver`,
`cleanroom_assessment`):
`declaration_sha256` is the sha256 of the record's current declaration and `pair_key` is the record's
pair key string, so entries index by record. Exposure entries are per upstream, not per record:
their `pair_key` is `"cleanroom:exposure:" + sha256(sorted alias set)`, their `record_id` is the causing
record or `cleanroom:exposure` for manual entries (with `declaration_sha256` of the empty string), and
`assess` finds them by alias-set intersection with the record's module upstreams, or by `record_id`
equal to the record.

### CR-1 Session records (G3)

- Ledger kind `cleanroom_session`, events:
  - `open`: `record_id`, `role` (`spec_author` | `spec_reviewer` | `implementer` | `verifier`),
    `segment` (integer, first is 0), `surface`, `session_id`, `dispatch_id`, `agent_id`,
    `model`, `opened_by` (actor).
    - `opened_by` is a person, or a session: its `session_id` read from its own environment,
      with an empty `dispatch_id`. A subagent that runs the command therefore reads as its
      parent's session.
    - There is no parent field. A parent is derived from `collector_evidence` (below), never
      stated.
    - Implementers also: `prompt_sha256`, `prompt_author` (actor: who wrote the prompt; required; a
      statement, R8), `deny_policy_sha256`, `spec_sha256` in force, `worktree` (absolute path),
      `worktree_head` (commit sha), `paths[]`, `impl_tree_sha256`, `refs_snapshot_sha256`. The refs
      snapshot (heads, tags and reflog tips of the implementation repository, as sorted `ref sha`
      lines) is written to the parity store under that sha256.
    - Verifiers and spec authors also: `upstreams[]` (aliases, optional). The identities recorded
      are always the union of `upstreams[]` and every upstream of the record's module entries, so
      naming one upstream cannot hide another. When both are empty the `open` is refused,
      `record_has_no_modules`. One exposure entry is written per upstream identity (CR-7).
  - `seal`: `segment`, `transcript_sha256`, `retention` (`copied` | `referenced`),
    `collector_evidence` (every role; see "Actor identity").
    - Implementers also: `tip` (commit sha), `paths[]`, `impl_tree_sha256`, `commits[]`.
- `session_key` = sha256 of the canonical JSON of (`surface`, `session_id`, `dispatch_id`).
  One session may hold two roles, or work on two records, so a key alone does not name an `open`.
  An `open` is identified by (`record_id`, `role`, `session_key`, `segment`), and `seal` names all four.
- **Who runs `open` and `seal`.** The dispatching session or a person. An implementer session runs
  neither for its own record. Both commands are refused (`CLEANROOM_SELF_REGISTRATION`, nothing
  written) in the two cases the tool can detect: cwd inside a worktree that carries the WP24 marker
  file, or a top-level caller whose `session_id` (A10) equals that of the top-level session being
  opened or sealed. The id check applies to `role = implementer` only: any other role's top-level
  session may register itself. The marker check is inert until WP24 exists. The id check cannot
  cover a subagent: its shell sees only its parent's `session_id`, which is also the id of the
  session that legitimately dispatches it (A10), and its own `dispatch_id` is in its prompt
  header. When the caller is a subagent, `opened_by` therefore reads as its parent's identity and
  cannot be told from the parent. Neither check stops an implementer that changes directory or
  supplies other ids. That is a residual under A12 and A13 and is in the residual statement (CR-8).
  - **Order.** `open` is run before the dispatch: the dispatcher mints the `dispatch_id` and
    writes it in the prompt header, so the refusals that act at `open` are preventive. For a role other
    than implementer, an `open` run after the dispatch is equally valid, because `open` reads no
    collector. An implementer `open` reads the worktree, so it must run before the session's first
    change under `paths`: run later, it is refused `worktree_dirty`, or it records the session's own
    commits as the starting tree.
  - **Every role seals.** Lineage is read only from a sealed segment, so a spec author, reviewer
    or verifier segment that is never sealed stays `registered`.
- **The worktree is named once.** `open --worktree W` (default: cwd) must be a worktree of a git
  repository in which every declared path resolves. Its absolute path is stored. `seal` takes no
  worktree or tip argument: it reads HEAD of the stored worktree, and is refused when that worktree
  is gone (`worktree_missing`). So `seal` must run before the worktree is removed or merged away.
  If it is gone, the segment cannot be sealed: `segment_unsealed` stands, is not waivable, and the
  record cannot support a claim. The remedy is a new record. The stored `worktree_head` is the
  commit at `open`, not the work, and is never used in place of a tip. Which worktree the session really worked in is the opener's
  statement (R8). The WP25 audit corroborates it from the session's recorded working directory
  (A15); a disagreement is an `audit_finding`. Until the audit exists the statement stands under
  `audit_absent`.
- **Derived values are computed by the command and stored.** `worktree_head`, `tip`,
  `impl_tree_sha256`, `refs_snapshot_sha256` and `commits[]` are read from the repository, and
  `paths[]` from the record's current declaration. None is passed by the caller. All are stored in
  the entry. Every later step reads the stored values
  and never recomputes them from host-local state such as the reflog.
- **Implementation paths.** New field `[implementation] paths` on the parity record (OD-CR13, A21): a
  non-empty list of repo-relative literal file or directory paths. No globs, no `..`, no absolute
  paths. An implementer `open` is refused without it (`record_has_no_impl_paths`), or when the worktree has
  uncommitted changes under a path (`worktree_dirty`). At `open` a path with no entry at
  `worktree_head` is allowed and contributes no entry to the tree hash, so a reimplementation can
  start from nothing (OD-CR17). `seal` refuses a path with no entry at `tip`
  (`impl_path_missing`) and uncommitted changes under a path.
  At `assess`, a declared list that differs from the latest seal's `paths[]` is isolation `failed`,
  `paths_mismatch`. The remedy is a new implementer segment. Its `open` reads the new list, so its
  tree hash differs from the previous seal's and the segment carries `unsessioned_change`, which a
  person may waive.
- **`impl_tree_sha256(commit, paths)`** = sha256 of the canonical JSON
  `{"paths": sorted(paths), "entries": [[mode, type, object_sha, path], ...]}`, with entries from
  `git ls-tree -r -z --full-tree <commit> -- <paths>` sorted bytewise by path (A20). Mode and type are
  hashed, so a permission change, a file-to-symlink change and a submodule pointer change all change
  the value. The path list is inside the hash, so a change to `paths` is a change of value.
- **Chain rule.** Order implementer `open` and `seal` entries of the record by ledger id, across all
  implementer sessions.
  - Each `open`'s `impl_tree_sha256` must equal the nearest preceding `seal`'s. The first `open`'s
    value is the starting tree. When the starting tree has any entry, the record carries the
    isolation gap `preexisting_code`: code under `paths` existed before any registered session.
    A person may waive it (OD-CR17). `assess` computes it from stored values alone: the first
    `open`'s `impl_tree_sha256` differs from the hash of the same `paths` with no entries. A
    difference between an `open` and the nearest preceding `seal` is an isolation reason `unsessioned_change`: code under `paths`
    changed outside any registered session.
  - An `open` whose nearest preceding event is another `open` is `overlapping_segments`. Implementer
    segments are serial.
  - An implementer `open` with no `seal` is `segment_unsealed`.
- **`seal.commits[]`** is `git rev-list --all --reflog` minus everything reachable from the refs in
  the snapshot taken at `open`, which `seal` reads back from the parity store by
  `refs_snapshot_sha256`. A missing or mismatching snapshot refuses the `seal`. It exists only for
  the CR-2 object scan. History rewritten outside the
  repository's reflog is a stated residual.
- **Actor identity on Claude Code (A10).** A subagent has its parent's `session_id` and its own
  `agent_id`; praxia's dispatch records tie its `dispatch_id` to that `agent_id` and to the
  dispatching `session_id`. An actor is the pair (`session_id`, `dispatch_id`), with an empty
  `dispatch_id` for a top-level session. The dispatcher supplies the ids at `open`; the subagent
  cannot read its own. Every reference to an actor is a pair: a role held on the record, an
  exposure entry (CR-7), audit coverage (CR-2). Nothing is looked up by `session_id` alone.
  - **`collector_evidence`** is the one stored evidence object. It is in the `seal` entry of
    every role and of both session kinds. `seal` computes it and the caller never passes it.
    `assess` reads the stored value and never a live collector, so an assessment stays
    reproducible. Fields:
    - Subagent (non-empty `dispatch_id`): `mint_count` and `join_count`, the number of praxia
      `mint` and `join` records with that `dispatch_id`, read from the primary checkout's
      dispatch records (A28). The file is found in this order: the explicit argument; the
      environment variable; the primary checkout of the directory the command is run from; the
      primary checkout of the implementer's worktree. The hooks write in the dispatching
      session's project, which need not be the implementation's repository. Only when both are 1, also: `mint_session_id`,
      `mint_prompt_sha256`, `join_agent_id`; `spawn_depth` and `parent_agent_id_present`, both
      from the meta file the `join` record names, null when it cannot be read; and the sha256 of
      the `mint` record, the `join` record and the meta file. The three hashes let a person
      compare against the collector files. No rule reads them.
    - Top-level (empty `dispatch_id`): `root_seen`, from the root check.
    - Both kinds: `evidence_version` (the integer 1 for the fields listed here) and
      `transcript_versions`, the sorted distinct top-level `version` values of the transcript's
      records. Stored evidence is never rewritten once complete, so both are stored from the
      first build. A transcript version outside the tool's list of versions on which the shapes
      were checked (first entry: `2.1.341`) or a transcript with no version at all, adds the finding `collector_version_unverified`,
      printed beside `(corroborated)`. It changes no state.
    - Subagent, also: `transcript_agent_match`, true when at least one record of the transcript
      has a top-level `agentId` and every such value equals `join_agent_id`; null when
      `join_count` is not 1. This ties the transcript to the dispatch. It is a presence test,
      so if a later version moves the key, subagent seals stop completing, which is visible at
      once. The root check is an absence test and would fail open on such a change; the
      version finding is its only guard.
    - When the dispatch records were not read (file absent, unreadable or disabled),
      `mint_count` and `join_count` are null, not 0, so "no record" and "not read" stay apart.
  - **Root check (A27).** `seal` reads the transcript it is given and sets `root_seen` true only
    if at least one record has a top-level `sessionId`, every record that has one carries the
    `open`'s `session_id`, and no record has a top-level `agentId` or a top-level `isSidechain`
    of true. Keys nested inside a record do not count. Only `root_seen` is stored; the seal's
    `transcript_sha256` identifies the file. For roles other than implementer the transcript is
    hashed, not copied (OD-CR6), so the value is computed once and cannot be recomputed from the
    ledger or the store. A person holding the file can repeat the check. A transcript that
    also holds records of another `sessionId` (a session resumed under a new id) fails the
    check; that is fail-safe, and the remedy is to register a new session.
  - **Complete evidence.** Evidence is complete when it makes the session `bound` and, for a
    subagent, `spawn_depth` and `parent_agent_id_present` are not null.
  - **Repeat `seal`.** A repeat `seal` with the same `transcript_sha256` writes nothing when the
    stored evidence is complete, and nothing when what it reads now is not complete. So a
    segment gains at most one further entry, and stored evidence never gets worse. Otherwise it appends a `seal` entry
    holding only `segment`, `transcript_sha256` and freshly read `collector_evidence`. This
    exists because a `seal` may run where the dispatch records or the meta file cannot be read.
    The chain rule and every other reader use the segment's first `seal` entry; only
    `collector_evidence` is read from the latest. A different `transcript_sha256` is
    `CLEANROOM_SEAL_CONFLICT`, as before.
  - **`assess` is authoritative.** No evidence exists at `open`, so the refusals at `open`
    (CR-4, CR-7) take the parent of a session with a non-empty `dispatch_id` to be
    (`session_id`, empty). That can refuse an `open` that `assess` would not fail, and `assess`
    can fail a record whose `open` was accepted.
- **Two states.**
  - `registered`: an `open` entry exists. This proves a statement was made, not who made it. A
    segment with no `seal` is `registered`.
  - `bound`: registered, and the segment's latest `collector_evidence` satisfies the clause for
    the session's kind. It is computed from the `open` and `seal` entries and is not stored. A
    match on `session_id` alone, or on `dispatch_id` alone, is `registered`.
    - Subagent: `mint_count` and `join_count` are both 1; `mint_session_id` equals the `open`'s
      `session_id`; the `open`'s `agent_id`, if given, equals `join_agent_id`; when `opened_by`
      is a session, `mint_session_id` equals its `session_id`, so one dispatcher cannot name
      another's dispatch; and for an implementer, `mint_prompt_sha256` equals the `open`'s
      `prompt_sha256`; and `transcript_agent_match` is true. Zero or several records is not `bound`, whatever the cause: no header, a
      resumed agent, a dispatch id the hook rewrote.
    - Top-level: `root_seen` is true. A dispatch record never binds a top-level actor, because
      every subagent of that session is dispatched under the same `session_id`.
    - Commit trailers are written by the session being checked and are not a collector. The
      dispatch records and transcripts are not writable from a sandboxed session but are
      forgeable outside it (A14), so `bound` is corroboration, not proof, at every level (CR-8,
      "Corroborated states").
  - **Parent.** A subagent's parent is (`session_id`, empty) when it is `bound`, `spawn_depth`
    is 1 and `parent_agent_id_present` is false (A25). In every other case it has no known
    parent: a depth above 1, a `parentAgentId`, an unreadable meta file, zero or several
    records, a `registered` session. A top-level session has no parent. There is no chain to
    walk: a known parent is always a top-level session.
  - **Known lineage.** A session has known lineage when it is a `bound` top-level session or a
    subagent with a known parent. Any other session is `lineage_unknown` on the axis that needs
    it: spec review for a reviewer (CR-4), exposure for an implementer (CR-7).
  - A level above `L1` comes only from the WP25 audit (CR-2). A `registered`-only session
    contributes `L1`, labelled `self-reported` (epic §5.2).
- **Opener-supplied fields are statements (R8).** Nothing in `open` states a parent, so an opener
  cannot misreport one. `session_id` and `dispatch_id` count as evidence only through `bound`. A
  subagent registered with an empty `dispatch_id` fails the root check, because its transcript
  is a subagent's, and stays `registered`; a subagent dispatched without a praxia header has no
  `dispatch_id` and can only be registered that way. `prompt_author` and the worktree are
  statements. The `spec_sha256` in force is checked against the transcript at `assess` (CR-4).
- **Segments.** A resumed or compacted session keeps its `session_id`. It opens segment n+1 only after
  segment n is sealed. Transcript bytes after the last seal with no new segment are a
  `post_seal_activity` finding.
- **Transcript retention.** For `implementer` sessions `seal` copies the transcript into the
  content-addressed parity store (the archive WP25 reads); other roles hash and reference (OD-CR6).
  A `referenced` implementer seal cannot exceed `L1`.
- **Role disjointness** uses `same_lineage(a, b)`: true when `same_actor(a, b)`; or the parent of
  `a` is the pair of `b` and `b` holds a role on the record; or the same with `a` and `b`
  exchanged. The parent is the known parent above, or none. "Holds a role" means a
  `cleanroom_session` `open` of the record whose pair equals that pair. `same_actor` is unchanged
  (epic §10.2). Equal `session_id` alone is not shared lineage: two subagents of one top-level
  session share it and are different actors (A2, A10). An orchestrator (S, empty) holds no role
  unless it has its own `open`; a sibling's role does not make it role-holding. `open` tests the
  new session against the existing role holders, and `assess` tests every pair of role holders
  with stored evidence, so the order of `open`s does not matter.
  - A top-level session that holds no role on the record may dispatch sessions in any role.
  - `spec_author` and `verifier` may share a lineage: both read upstream.
  - `spec_reviewer` and `implementer` must each be lineage-disjoint from every other role.
  - A session that is itself the spec author or a verifier cannot dispatch the reviewer or the
    implementer. A role-less session or a person must.
  - **Intended orchestration.** A role-less top-level session, or a person, dispatches every
    role as a direct subagent, with a praxia header, and registers it. Three setups leave a
    reviewer or implementer without known lineage, which is not waivable: a lead subagent that
    dispatches the roles below itself, a dispatch with no header, and a surface with no praxia
    records. The report prints the remedy (CR-8).
- Declarations keep string `implementer_sessions[]`. A string equal to a `session_key` is looked up;
  any other string is a legacy value and stays valid.

AC-1.1 `bth cleanroom session open --record R --role implementer --worktree W ...` appends an `open` entry with the computed git values and prints the `session_key`.
AC-1.2 `bth cleanroom session seal <key> --record R --role ROLE --segment N --transcript P` appends a `seal` entry; for implementers the transcript is copied and verified by sha256 and the git values are computed.
AC-1.3 `bth parity declare` reports `sessions_registered` and `sessions_bound` separately; `sessions_bound` is computed from the `open` and `seal` entries, and an unsealed segment is registered.
AC-1.4 A declaration with legacy free-string sessions validates unchanged; both flags false.
AC-1.5 MCP mirror for both commands.
AC-1.6 Probe, run 2026-12-10 (result in A10): a top-level session's `session_id` is readable; a subagent's own id is not. The package is not blocked, because the dispatcher supplies a subagent's ids at `open` and the dispatch record corroborates them. A test fixes the identity rule: two subagents of one session are different actors; a subagent whose `join` record's meta fixture reads `spawnDepth` 1 with no `parentAgentId` has its session's top-level actor as known parent; and the same subagent with a fixture reading `spawnDepth` 2 and a `parentAgentId` reads `lineage_unknown` (A25). Further fixtures: two `join` records for one dispatch id, and no `mint` record (neither is `bound`); a top-level transcript whose only `agentId` is nested inside a launch result (`root_seen` true); a subagent transcript (`root_seen` false); a `seal` with `mint` and `join` readable and the meta file unreadable, then a repeat `seal` with it readable (known parent after the repeat); a repeat `seal` that reads incomplete evidence (writes nothing); and one over complete evidence (writes nothing). On a surface with no readable id and no dispatch record, sessions stay `registered`.
AC-1.7 A test fixes `impl_tree_sha256` semantics on a repository holding a directory whose name contains `*`, a sibling directory sharing a name prefix, and nested files: the value is the same for any argument order, a path matches only itself and what lies under it, a path with no entry contributes nothing to the value and is refused only at `seal`, a tree with no entry at all has the value of its sorted `paths` alone, and a mode change alone changes the value.
AC-1.8 Probe, run 2026-12-10 (result in A14): dispatch records and transcripts are not writable from a sandboxed session and are forgeable outside the sandbox. `bound` is therefore corroboration, and the states that rest on it carry the `(corroborated)` label at every level (CR-8, AC-8.10). A collector on another surface is probed the same way before it counts.
AC-1.9 In each of the two detectable cases (cwd inside a marked worktree; caller id equal to the session being registered) `open` and `seal` are refused and leave the ledger byte-identical.
**NC:** two lineage-related sessions opened as `implementer` and `spec_reviewer` [refused, `CLEANROOM_ACTOR_CONFLICT`]; a role-less orchestrator dispatching spec author, reviewer and implementer as three subagents that share its `session_id` [allowed]; a subagent dispatched by another subagent [`lineage_unknown`]; an `open` naming a real `session_id` with an invented `dispatch_id` [`registered`, not `bound`]; an `open` by one session naming a dispatch that another session made [`registered`]; an implementer `open` whose `prompt_sha256` differs from the `mint` record's [`registered`]; a subagent spec author that dispatches its reviewer as a nested subagent [spec-review `not_evaluated`, `lineage_unknown`]; a spec-author session dispatching its own reviewer [refused, `CLEANROOM_ACTOR_CONFLICT`]; an implementer `open` on a record with no `[implementation] paths` [refused, `record_has_no_impl_paths`]; a path given as `src/*.py` [declaration invalid]; an implementer `open` whose tree hash differs from the previous `seal`'s [recorded; isolation reason `unsessioned_change`]; two implementer sessions open at once on one record [`overlapping_segments`]; a file under `paths` moved out of `paths` between two sessions [`unsessioned_change`]; an `open` under a key no collector sees [`registered`, not `bound`, `L1`]; `seal` for an unknown key [refused]; a second `open` for the same key, role and segment [idempotent]; a `seal` whose transcript sha256 differs from a prior `seal` of that segment [refused, `CLEANROOM_SEAL_CONFLICT`]; segment 1 opened before segment 0 is sealed [refused]; a subagent implementer registered with an empty `dispatch_id` [`registered`; exposure `lineage_unknown`]; a reviewer registered with an invented top-level `session_id` [`registered`; spec-review `lineage_unknown`]; a dispatch with two `join` records [`registered`]; a `seal` run where the dispatch records cannot be read, then a repeat `seal` where they can [a second `collector_evidence`; `bound`]; `open` run from inside a marked worktree [refused, `CLEANROOM_SELF_REGISTRATION`]; `seal` after the stored worktree was removed [refused, `worktree_missing`]; `seal` when the refs snapshot blob is missing [refused]; declared `paths` widened after the last seal [`paths_mismatch` at `assess`]; an implementer `open` with no `prompt_author` [refused]. The `open`-before-release and exposed-lineage refusals are specified in CR-4 and CR-7, which CR-1 does not depend on.

### CR-2 Isolation axis: state rule, and consuming WP23-25 (G1, G2)

This package has two parts. The **state rule** needs only CR-1 and is built with CR-8. The **audit
consumer and workspace scan** need WP24, WP25 and CR-3.

- **State rule.** Collect the reasons that apply, then use §4 (`failed` wins; R9).
  - Failures: `scan_match` (one per finding of the workspace scan), `symlink_out`, `audit_finding`
    (one per entry of the audit's `findings[]`), `level_overclaimed` (`level_claimed` above the level
    achieved), `overlapping_segments`, `paths_mismatch` (CR-1), `evidence_missing`.
  - Gaps: `no_inputs` (no implementer segment), `segment_unsealed`, `unsessioned_change`,
    `post_seal_activity` (CR-1), `audit_absent` (no WP25 audit record, which is every record until
    WP24 and WP25 exist), `audit_incomplete` (the audit's `sessions[]` does not include the (`session_id`, `agent_id`)
    pair of every implementer segment), `level_l1` (the level achieved is `L1`),
    `verifier_store_not_denied` (below).
  - `verified`: no reason applies. That requires a level achieved of `L2-hook` or above, an audit that covers every implementer segment and has no
    finding,
    and an unbroken chain of sealed segments.
  - Epic §5.5: `L1` does not show the implementer did not read upstream, so `L1` is never `verified`.
- **Level achieved** is `none` with no audit record and no registered implementer session, `L1`
  (self-reported) with registered sessions and no audit record, and otherwise the lowest of the
  audit's value and every cap. Caps, each to `L1`: a `referenced` implementer seal (CR-1);
  `verifier_store_not_denied` and an empty `deny_policy_sha256` (below); and `audit_incomplete`. A capped level therefore yields `level_l1`. Order:
  `none` < `L1` < `L2-hook` < `L2-os`. `level_claimed` is never an input.
- **Audit input.** The WP25 audit record. Minimum fields this spec needs: `level_achieved`
  (`L1` | `L2-hook` | `L2-os`), `l3` (bool), `findings[]`, `sessions[]` (pairs, A15), and its sha256.
  No parallel audit record is created. The audit record carries no record id (A15), so an audit
  belongs to a record when one of its `sessions[]` pairs equals the (`session_id`, `agent_id`) of
  one of the record's implementer segments. A subagent segment's `agent_id` is the `join_agent_id` in its
  `collector_evidence` (CR-1); a subagent segment whose evidence has none is never covered, so it cannot be
  matched by an audit of its parent. Matching by pair is a requirement on WP25's spec (A15). With several such audits, the audit value is the lowest `level_achieved`
  among them, `findings[]` is their union, and coverage is the union of their `sessions[]`, by pair. `l3` is true only when it is true in every
  associated audit. Over-association is a conservative residual: an audit whose `sessions[]`
  name segments of two records attaches to both, and a new audit for one makes the other stale. There is
  no supersede rule, because an audit has no ledger order (R6): an older audit with a lower
  `level_achieved` caps the level for as long as it intersects. The remedy is a new record with new
  sessions.
- **Verifier store protection.** At `assess` the deny-policy blob is loaded from the parity store by
  `deny_policy_sha256` and its root list re-derived; an empty `deny_policy_sha256`, which is
  every `open` before WP24 exists, loads no blob and caps the level at `L1`. A record **has a fingerprint**
  when the ledger holds a `cleanroom_exposure` entry with source `fingerprint_run` whose `record_id`
  is the record (CR-3 requires `--record`). When the record has a fingerprint, such an `open` also
  carries `verifier_store_not_denied`, because a store exists that the session could read. The
  test reads the ledger, never the host's store, so the assessment is the same on any host. A
  fingerprint of the same upstream made under another record is not seen by this test; that is a
  stated residual. `evidence_missing`
  applies only to a non-empty sha256 whose blob is missing or does not match. An implementer session whose policy does not list the verifier store, the
  verifier-only TOML directory and the parity store is capped at `L1`, gap reason
  `verifier_store_not_denied`. The similarity axis then becomes `not_evaluated`, reason
  `store_readable` (CR-5): a session that could read the fingerprint could shape its output to evade
  the scan.
- **Workspace content scan (a floor, not a proof).** Epic §5.5 lists copies outside the policy under
  "does not prove". A verifier session, from outside the worktree, compares file hashes against the
  fingerprint (CR-3):
  - when: at implementer `open`, at `seal`, and at `seal` also over every blob in
    `git rev-list --objects` for the stored `seal.commits[]`, so a committed-then-deleted copy is seen;
  - scope: tracked, untracked and ignored regular files, and submodules; symlinks are not followed, and
    a link resolving outside the worktree is a `symlink_out` finding;
  - match: raw sha256, or normalised sha256 (CR-3).
  A match is a `scan_match` finding for that session at any level, and an exposure entry for it
  (CR-7). A person may waive a named match, for example an identical licence text or an empty file
  (§4). Partial copies are left to CR-5. An uncommitted copy deleted before `seal` is not detectable;
  this is stated in the assessment.
- **Gates.** `clean_room_hook` stays the PF6 gate for the hook. This spec adds `cleanroom_spec_review`,
  `cleanroom_similarity`, `cleanroom_licence`, `cleanroom_exposure` to PF6. The epic's count in §7.7
  becomes 35 (OD-CR4).

AC-2.1 With a WP25 audit record, `bth cleanroom assess R` reports the isolation axis from it, with `level_claimed` beside it.
AC-2.2 `bth cleanroom scan-workspace --record R --session K` writes detail to the verifier store and a count-only `cleanroom_scan` ledger entry.
AC-2.3 Re-running the scan on an unchanged worktree and commit set gives the same result sha256.
**NC:** no audit record, one sealed implementer segment [`not_evaluated`, `audit_absent` and `level_l1`]; no implementer segment at all [`not_evaluated`, `no_inputs`, not waivable]; claimed `L2-os`, achieved `L2-hook` [`failed`, `level_overclaimed`, not waivable]; a byte-identical upstream file under another name [`scan_match`]; the same file with whitespace and comments changed [`scan_match` via normalised hash]; an upstream file committed then deleted in a later commit [`scan_match` from the object scan]; a `scan_match` on an identical licence text, waived by a person naming it [isolation `waived`; the exposure entry the match caused needs its own waiver on the exposure axis]; a waiver that names one of two matches [not `waived`]; `scan-workspace` with cwd inside a marked worktree [refused]; an unreadable worktree file [scan fails, never skipped]; a symlink to a path outside the worktree [`symlink_out`]; a deny policy that omits the store root [isolation capped at `L1`, `verifier_store_not_denied`; similarity `not_evaluated`, `store_readable`]; audit level `L1` with no findings [`not_evaluated`, `level_l1`, never `verified`]; an audit at `L2-os` covering one of two implementer segments [`not_evaluated`, `audit_incomplete` and `level_l1`; level achieved `L1`]; an `open` with an empty `deny_policy_sha256` [level `L1`, not `evidence_missing`]; a non-empty `deny_policy_sha256` with no blob in the store [`failed`, `evidence_missing`]; two audits for one record, `L2-os` and `L2-hook` [audit value `L2-hook`]; an `open` with an empty `deny_policy_sha256` on a record that has a fingerprint [isolation reasons `audit_absent`, `level_l1`, `verifier_store_not_denied`; similarity `not_evaluated`, `store_readable`]; two audits, `l3` true in one only [`l3` false].

### CR-3 Upstream fingerprint, verifier-only (supports G1, G5)

`bth cleanroom fingerprint --record R --upstream <checkout> --revision <rev>` writes `cleanroom_fingerprint.v1`:
per-file raw sha256; per-file normalised sha256; winnowed token k-gram hashes; the identifier set; the
set of numeric literals with more than three significant digits.

- **Normalisation** is defined per language in a fixed table shipped with the command (first version:
  Python, C and C++, Rust, Julia): strip comments and docstrings, collapse whitespace, keep token order.
  A file in a language outside the table has a raw hash only. The table version is part of the
  fingerprint parameters.
- **Location is configuration.** Explicit `--store` > `BTH_CLEANROOM_VERIFIER_STORE` (`none` or empty
  disables) > `[tool.bathos.cleanroom] verifier_store` in the nearest `pyproject.toml` >
  `${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml` > off. No default path. The deciding layer is
  reported. A malformed file is an error.
- Entries are keyed by (upstream identity, revision, parameters), written atomically, validated on read.
- The fingerprint sha256 is recorded in the verifier-only TOML only.
- **Running it is a read of upstream.** It gets the same `read_for_spec` policy check as a
  `verifier` `open` (CR-6), in the same order: the check runs first, and a run refused at `enforce`
  writes nothing. `--record R` names the record whose module entries supply the licence or contract
  id. `--record` is required, so every fingerprint run is tied to a record that can show its verdict. The command
  then appends a `cleanroom_exposure` entry (source `fingerprint_run`). `--session-key K` is required
  when the caller is a session: K names a `verifier` `open` of record R, and the entry is for K's
  pair. The caller cannot be derived, because a subagent reads as its parent (CR-1); without the
  key a verifier subagent's run would be recorded against its orchestrator and expose every
  implementer that orchestrator dispatches. A person may omit the key; the entry is then for the
  person. A session caller with no key, or a key that is not a verifier `open` of R, is refused,
  nothing written (CR-7).
- **Protection (R4).** Deny-policy generation (WP24) adds the store root, the verifier-only TOML
  directory and the parity store as denied roots, and the WP24 canary check plants a canary under the
  store root. Writing a fingerprint needs no WP24; relying on its secrecy does.

AC-3.1 The command writes the fingerprint and prints its sha256 and the deciding config layer.
AC-3.2 Re-running on the same checkout and parameters verifies the stored entry and writes nothing.
AC-3.3 `project_implementer_view` output contains no fingerprint field (test over the full key set).
AC-3.4 Once WP24 exists: a generated deny policy lists the three roots; at `L2-os` the store canary is invisible in the session; at `L2-hook` a tool call naming the store is denied.
AC-3.5 A fingerprint run leaves one exposure entry, for the pair its `--session-key` names or for the person who ran it.
**NC:** no store configured [refused, names the four layers]; store inside a worktree that has `.bathos-cleanroom.toml` [refused]; store inside another project's data directory [refused]; checkout HEAD differs from `--revision` [refused]; a stored entry whose bytes do not match its key [`failed` on read, never reused]; `read_for_spec` blocked for the record's upstream, gate at `enforce` [refused, no fingerprint and no ledger entry written]; the same at `shadow` [runs; licence axis `access_blocked`]; no `--record` [refused]; a session caller with no `--session-key` [refused]; a key naming an implementer `open` [refused].

### CR-4 Spec-review gate (G4)

A functional spec revision may reach an implementer only after a scan, an independent review with a
paired control, and a person's release.

1. **Machine scan.** WP25's spec leak scan over the spec and the redacted discrepancy view
   (`implementer_view_sha256`, epic §3.14.4), run verifier-side. Its output is hashed. Flagged element
   ids and counts may be relayed to the reviewer; upstream content may not. A flag id is
   `<scan output sha256>:<ordinal>`, the ordinal being the flag's position in the scan output (A24).
   It carries no upstream content and means nothing outside that scan output. An adjudication names
   a flag id of the scan the release binds.
2. **Independent review.** A `spec_reviewer` session (CR-1), lineage-disjoint from the spec author and
   every implementer, writes a `cleanroom_spec_review.v1` record.
   - **The reviewer does not read upstream.** A session whose lineage has a CR-7 entry for the upstream
     is an exposed reviewer. Its `open` is refused (`CLEANROOM_EXPOSED`) when `cleanroom_spec_review`
     is at `enforce`; otherwise it is recorded with `reviewer_exposed`, which fails the axis and is
     never waivable. The review therefore judges the spec on its face plus
     the scan's flags. The assessment states: "reviewer did not compare against upstream".
   - **Element table, authored by the reviewer.** The scaffold is empty. Every equation, algorithm
     step, constant, data layout and interface in the spec is one row with a `kind` (`equation` | `algorithm_step` | `constant` |
     `data_layout` | `interface`), classified `public_source`
     (citation with locator), `independent_derivation` (derivation present in the spec),
     `functional_requirement` (observable behaviour, no method), or `code_like` (reads as transcribed
     code structure, naming or ordering). Scan flags are separate from rows: a flag is adjudicated by its flag id and
     a `code_like` row by its row id, in the same `adjudications[]`.
   - **Checklist.** C1 no code or pseudocode with code-level control flow; C2 no source identifiers,
     file names or line references; C3 every constant has a `public_source` or
     `independent_derivation` row; C4 no `code_like` row outside the release's `adjudications[]`; C5 every citation resolves and supports its
     row; C6 any row whose source the spec itself describes as restricted is flagged. The verdict on
     such material is CR-6's, not the reviewer's. The reviewer marks C1, C2, C5 and C6. C3 and C4 are
     computed by the command: C3 from the element table, C4 from the table and the `adjudications[]`
     of the release being written. C3 passes when every row of kind `constant` is `public_source`
     or `independent_derivation`. A `code_like` constant therefore fails C3, cannot be adjudicated
     and is not releasable: the spec is revised. Both are computed over the real review's table,
     not the control's. Whether the table lists every element of the spec is the reviewer's
     statement, and C3 and C4 inherit that limit.
   - An agent reviewing a person-authored spec is disjoint by `same_actor`. That is intended: the
     person's release is the human check.
3. **Paired control review.** For each spec revision the harness builds a control spec: the real spec
   with N synthetic items inserted from a generated template set (identifier shapes, a loop skeleton,
   an uncited constant). Templates contain no real upstream material.
   - The real and the control review are done by **two separate `spec_reviewer` sessions** with
     different `session_key`s and no shared context. A session that receives both specs is refused
     (`CLEANROOM_CONTROL_SHARED`). Each is told only that its review may be a control.
   - A stored seed draws at least 3 templates, re-drawn for every `spec_sha256`, from a pool at least
     twice that size.
   - The control review records `control_spec_sha256` and `paired_with`. A control review that
     missed any inserted item refuses the release (`CLEANROOM_REVIEW_UNCLEAN`).
   - The ledger refuses a release that names a `control_spec_sha256`.
   - **Limit, stated in every assessment:** the control measures detection of synthetic shapes by a
     reviewer of the same kind. A pass is not evidence that real transcription would be caught.
4. **Release.** A person's judgement with the existing step `issue_clean_room`, plus a ledger entry
   kind `cleanroom_spec_release` holding `spec_sha256`, scan output sha256, review sha256, control
   review sha256, `adjudications[]` (§4), the CR-6 `spec_derived_use` verdict with its matched `obligations` printed verbatim
   and labelled "not checked", and the judgement id. Assessment filters on the ledger entry, because
   the same step is also used for other clean-room issuance. Agents may propose; only a person
   releases, and that person owns the idea-or-expression call (§2).
   `spec-release` is refused at every stage (`CLEANROOM_REVIEW_UNCLEAN`, nothing written) unless
   the real review marks C1, C2, C5 and C6 `pass`, the command computes C3 and C4 as `pass`, and the
   paired control review found every inserted item. C1, C2, C5 and C6 are the reviewer's
   statements, and the person's release is the check on them. With no release, an
   implementer segment that names the spec carries `opened_before_release`. At `enforce`, release is refused
   when the `spec_derived_use` verdict is `blocked`, or `needs_basis` without a confirmed basis, or
   while any scan flag is not adjudicated; at `shadow` or `advisory` each of the
   three is recorded with its own reason: an unadjudicated flag as `scan_flag` on this axis, and a
   `blocked` or unconfirmed `spec_derived_use` verdict as `relationship_blocked` or `basis_missing`
   on the licence axis.

5. **Prompt scan.** The prompt is the opening channel through which the dispatching session can carry
   draft content to an implementer.
   - **Command.** `bth cleanroom scan-prompt --record R --prompt P` runs the WP25 leak scan over the
     prompt file. A person may run it, or any session that holds no implementer role on the record.
     It reads the verifier store in process, writes the detail there, prints only a flag count and
     flag ids, and appends a `cleanroom_scan` entry of kind `prompt` holding the prompt's sha256 and
     the scan output sha256. Running it is not exposure: the caller receives counts and ids.
   - **The spec is named, not inlined.** The prompt names the released spec by path and carries
     exactly one marker line, a whole line matching `^spec_sha256: [0-9a-f]{64}$` (A16).
     The released spec has already been scanned, reviewed and adjudicated, so nothing is lost.
     Spec text inlined in a prompt is scanned like any other prompt content, and an element in it
     that the scan flags is a flag.
   - **Ordering.** A segment's prompt is scanned when such an entry, with the `open`'s
     `prompt_sha256`, precedes the `open` in ledger order (R6). Otherwise the segment has
     `prompt_unscanned`.
   - **At `open`.** With `cleanroom_spec_review` at `enforce`, an implementer `open` is refused when
     its prompt is unscanned or its scan has any flag (`CLEANROOM_PROMPT_FLAGGED`). The remedy is to
     rewrite the prompt, because no waiver can exist before the segment is sealed. At `shadow` or
     `advisory` the `open` is recorded and each flag is a `prompt_flag` reason, waivable by name
     after the seal.
   - **Was that the prompt?** For a `copied` transcript, `assess` recomputes the sha256 of the
     prompt text in the transcript (A16) and compares it with `prompt_sha256`. A difference is
     `prompt_sha_mismatch`. For a `referenced` transcript the reason is `prompt_sha_unverifiable`.
   - Before WP25 exists there is no scan. Every segment then has `prompt_unscanned`, and the gate
     cannot be promoted to `enforce`.

- A new `spec_sha256` entry needs its own scan, review pair and release.
- **Unreleased spec at `open`.** With `cleanroom_spec_review` at `enforce`, an implementer `open`
  whose `spec_sha256` has no release entry is refused (`CLEANROOM_SPEC_UNRELEASED`). At `shadow` or
  `advisory` it is recorded and the axis carries `opened_before_release`.
- **Axis state** (reasons as in the §4 registry).
  - `verified`: no reason applies and no release relied on holds an adjudication. That requires, for
    every `spec_sha256` an implementer segment worked under, a release entry that precedes that
    segment's `open` in ledger order (R6), with a scan, a real review whose checklist recomputes as all `pass` and
    a paired control with every item found; and, for every implementer segment, a prompt scan with no flag, and a prompt
    and a spec sha256 that recompute from the transcript; and every reviewer session that wrote a
    review a relied-on release names, the real one and the control, has known lineage (CR-1).
  - `waived`: as `verified`, but resting on a release adjudication or a `cleanroom_waiver` (§4).
  - A release entry whose named review or control does not recompute as clean cannot be written by
    the command. One found in the ledger is `evidence_missing` (R3).
  - Gaps: `no_inputs` (no implementer segment, R9); `scan_absent` (the scan does not exist yet, WP25
    unbuilt; at `shadow` a release may be recorded with `scan: not_evaluated`, at `enforce` it is
    refused); `prompt_unscanned`; `spec_sha_unverifiable`; `prompt_sha_unverifiable`;
    `lineage_unknown` (a reviewer session that wrote a relied-on review has no known lineage,
    CR-1: unsealed, `registered` only, a nested subagent, or registered as top-level and failing
    the root check). A `bound` direct subagent has known lineage. The remedy is a new
    review by a reviewer dispatched directly by a role-less top-level session or a person, sealed,
    with a new release. A reviewer session that no relied-on release names does not count. A
    reviewer whose parent holds a role is refused at `open` (`CLEANROOM_ACTOR_CONFLICT`). Spec
    author sessions are not in this clause: a reviewer that itself dispatched a spec author or a
    verifier is not detected, which is part of the residual on what a dispatching session
    received (CR-7).
  - Failures: `opened_before_release`; `reviewer_exposed`; `scan_flag` (a flag the release did not
    adjudicate); `prompt_flag`; `spec_sha_mismatch`;
    `prompt_sha_mismatch`.
  - **Which spec the implementer had.** For a `copied` transcript, `assess` reads the
    `spec_sha256:` marker from the prompt, which is itself checked by hash, and compares it to the
    `open` entry's `spec_sha256`; a mismatch is `failed`, `spec_sha_mismatch`. A prompt with no
    marker line or more than one, or a `referenced` transcript, is `not_evaluated`, `spec_sha_unverifiable`.
    `assess` does not try to tell a marker inside inlined text from one outside it: the marker is
    the prompt author's statement, bound to the prompt hash (R8). The spec
    text itself cannot be recomputed from a transcript (A16). That the file at the named path held
    that revision when the session read it is a stated residual.
  - A collector start time earlier than the release is a finding (`collector_clock_skew`), never a
    verdict (R6).

AC-4.1 `bth cleanroom spec-review scaffold --record R --spec P` writes an empty element table and the checklist, and the paired control spec with its stored seed.
AC-4.2 `bth cleanroom spec-review validate` checks row classification, citation presence, reviewer lineage and exposure, and the control result.
AC-4.3 `bth cleanroom spec-release --record R --spec-sha S --judgement J [--adjudicate <flag or row id>=<basis> ...]` appends the release entry with its `adjudications[]`; an id that names no flag of the bound scan and no row of the bound review is refused.
AC-4.4 `bth cleanroom assess` derives the axis from ledger entries and session records only.
AC-4.5 The template set has at least one template per C1-C3 and a test asserts it holds no identifier from any configured fingerprint.
AC-4.6 Probe, run 2026-12-10 (result in A16): on a Claude Code subagent transcript the prompt recomputes and the spec text does not, so the spec is identified by the prompt's marker line. A test recovers the prompt and marker from a fixture transcript, and fixtures with no marker, two markers, and a marker not at the start of a line each give `spec_sha_unverifiable`. A surface or session kind where the prompt does not recompute stays at `prompt_sha_unverifiable` and `spec_sha_unverifiable`; top-level implementer sessions are probed before they are relied on.
AC-4.7 `bth cleanroom scan-prompt` appends the count-only `prompt` scan entry and prints a count and flag ids only; MCP mirror.
**NC:** reviewer lineage shared with the spec author [`CLEANROOM_ACTOR_CONFLICT`]; reviewer with an exposure entry [at `enforce`: `open` refused, `CLEANROOM_EXPOSED`; at `shadow`: recorded, axis `failed`, `reviewer_exposed`]; release judgement by an agent [refused]; a constant row with no source [C3 fails; `spec-release` refused at every stage, `CLEANROOM_REVIEW_UNCLEAN`; an implementer `open` naming that spec is `opened_before_release`]; control review misses an inserted item [`spec-release` refused at every stage, `CLEANROOM_REVIEW_UNCLEAN`]; a release naming the control spec's hash [refused]; implementer `open` entry preceding the release entry [at `shadow`: axis `failed`, `opened_before_release`; at `enforce`: `open` refused, `CLEANROOM_SPEC_UNRELEASED`]; spec bytes changed after release with no new `spec_sha256` [hash mismatch, `failed`]; a release naming a review of a different `spec_sha256` [refused]; release at `enforce` with no scan [refused]; the same `session_key` on the real and the control review [refused, `CLEANROOM_CONTROL_SHARED`]; prompt marker names a spec sha256 that differs from the `open` entry [`failed`, `spec_sha_mismatch`]; a prompt with no marker line [`not_evaluated`, `spec_sha_unverifiable`]; a prompt with two marker lines [the same]; a relied-on reviewer that is a nested subagent, or whose dispatch has not exactly one `mint` and one `join` record, or that is unsealed, or that was registered with an invented top-level `session_id` [`not_evaluated`, `lineage_unknown`]; `spec_derived_use` blocked, gate at `enforce` [release refused]; an implementer `open` with no prompt scan, gate at `shadow` [`prompt_unscanned` finding]; the same at `enforce` [refused]; a prompt containing a flagged upstream identifier [at `shadow`: `failed`, `prompt_flag`, until a person waives the named flag after the seal; at `enforce`: `open` refused, `CLEANROOM_PROMPT_FLAGGED`]; a prompt scan entry appended after the `open` [`prompt_unscanned`]; a transcript whose prompt differs from `prompt_sha256` [`failed`, `prompt_sha_mismatch`]; a release that adjudicates one scan flag by id [axis `waived`, the id listed]; a release with a `code_like` row not adjudicated [refused at every stage, `CLEANROOM_REVIEW_UNCLEAN`]; a release at `enforce` with a scan flag not adjudicated [refused]; the same at `shadow` [recorded; axis `failed`, `scan_flag`]; a release adjudicating a `code_like` row of kind `algorithm_step` by its row id [C4 passes; axis `waived`]; a `code_like` row of kind `constant`, adjudicated [C3 fails; release refused, `CLEANROOM_REVIEW_UNCLEAN`]; `scan-prompt` run by a session holding the implementer role [refused]; a prompt that inlines spec text containing a flagged element [flag; at `enforce` the `open` is refused, `CLEANROOM_PROMPT_FLAGGED`; the remedy is to name the spec by path or marker]; a record with releases but no implementer segment [`not_evaluated`, `no_inputs`].

### CR-5 Similarity axis: calibration before use (G5)

WP25 item 4 defines the scan as supplementary. This package decides when it may count.

- **Calibration experiment**, pre-registered with a bathos sidecar before it runs. Three labelled
  classes: `ported` (modules whose provenance is `ported` or `vendored`, against their pinned upstream);
  `ported_obfuscated` (the same with identifiers renamed, control flow restructured, or paraphrased by
  a model); `independent` (implementations of the same published method with no shared lineage).
- **Independent unit = the upstream.** Pairs sharing an upstream are one unit. Uncertainty is by block
  bootstrap over upstreams, and the report gives a minimum detectable effect or says "descriptive only".
- **Split.** Upstreams are split into a development fold and a held-out fold, fixed in the sidecar by
  sha256. The threshold is chosen on the development fold and reported on the held-out fold. Recall on
  `ported_obfuscated` is reported separately.
- **Exclusions.** Literals and identifiers that match a `public_source` row of the released spec review
  are removed before scoring.
- **Thresholds.** The spec fixes none. The owner sets one by judgement record stating its basis
  (held-out false-positive and false-negative counts).
- **Sample floor.** Fewer than 30 independent upstreams per class: descriptive only, axis
  `not_evaluated`. The 30 is the epic §7.7 planted-case floor reused for consistency; it is not derived
  from a power calculation.
- **Cross-language** pairs are calibrated separately. With no calibration the axis is `not_evaluated`,
  reason `uncalibrated`. This may be permanent (A11); G5 is then closed for same-language pairs only.
- **Axis state.** `verified`: the calibrated scan ran over the latest sealed tree and flags nothing.
  `failed`: `similarity_flag`, one per flag. `waived`: every flag is waived by name (§4).
  `not_evaluated`: `no_inputs` (no sealed implementer segment, or the record has no fingerprint as
  defined in CR-2, R9); `uncalibrated`; or `store_readable` when any implementer session has
  `verifier_store_not_denied` (CR-2).
- Detail is verifier-only; implementers see a count (OD7).

AC-5.1 Script and sidecar are committed before the run; the run record evaluates its outcome.
AC-5.2 With no threshold judgement for the language pair, `assess` reports `similarity: not_evaluated`, `uncalibrated`.
AC-5.3 With a threshold judgement, a flag above threshold yields `failed` until adjudicated.
**NC:** 29 upstreams in a class [descriptive only; `not_evaluated`]; a threshold judgement with no stated basis [refused]; a calibrated pair on a record with no sealed implementer segment [`not_evaluated`, `no_inputs`]; a threshold chosen on the held-out fold [calibration void: sidecar records which fold was used]; a copied function with identifiers renamed, same language [flag]; a constant shared through a `public_source` row [not flagged]; pair list changed after the run [sidecar hash mismatch, calibration void].

### CR-6 Licence and use-contract policy (G6)

The policy is the owner's, recorded and applied by tool. It answers "does my stated policy permit
this", never "is this lawful".

- **Policy file** `.bth/cleanroom/licence_policy.toml`, hashed into each assessment. Rows map
  (`licence_or_contract_id`, `relationship`) to `allowed`, `needs_basis` or `blocked`, with owner-written
  `obligations`.
- **Relationships evaluated.**
  - The five provenance relationships, for each module entry.
  - `read_for_spec`: the act of reading upstream to write the spec or to verify. Evaluated on each
    CR-7 entry whose source is the `open` of a `spec_author` or `verifier` session, or a
    `fingerprint_run`. This is where a
    source-available licence, EULA or terms of service that restricts reading or reverse engineering
    is caught. An entry is joined to each module entry of the record whose upstream alias set
    intersects the entry's; the row key is (that module's licence or contract id, `read_for_spec`). No
    matching module: `needs_basis`, and so `basis_missing` with detail `no_module_match`. The basis
    judgement for such a row has subject `record:<id>/read_for_spec:<exposure entry id>`.
  - `spec_derived_use`: handing a spec derived from upstream to an implementer (share-alike,
    no-derivatives, EULA terms). Evaluated per module at release (CR-4).
- **Obligations** of every matched row are printed verbatim in the release output and the report,
  labelled "not checked".
- At `enforce`, opening a `verifier` or `spec_author` session is refused when `read_for_spec` is
  `blocked` for the upstream. Order at `open`: the policy check runs first and a refused `open` writes
  nothing; otherwise the exposure entry is appended, then the `open` entry. A crash between the two
  leaves a stray exposure entry, which errs on the safe side.
- **Implementer model.** The implementer `model` (CR-1) is looked up as a contract id of kind
  `model_licence`. No row means `needs_basis`.
- **No shipped verdicts.** bathos ships the schema and an empty policy. A pair with no row is
  `needs_basis`.
- **Use-contract registry** in the same file: `[[contract]]` with `id`, `kind` (`eula` | `tos` | `dua` |
  `model_licence` | `other`), `text_sha256`, `source`, `obligations`.
- **Basis.** `needs_basis` is satisfied by an owner-confirmed `permitted_use_basis` judgement (OD18's
  mechanism).
- **Schema changes** (A5): `licence_sha256` and `permitted_use_basis` are new optional fields on record
  `[provenance]` module entries; `permitted_use_basis` is new on run-sidecar `[port_provenance]`.
  `licence_sha256` is expected for every relationship except `inspired`. Its absence is the gap
  `licence_sha_missing` at every gate stage, so the assessment does not depend on the stage; the
  stage decides only whether a claim is refused (CR-8).
- **Axis state.** `not_evaluated`, `no_inputs`: the record has no module entry (R9). `verified`: every
  evaluated row is `allowed`, or `needs_basis` with a confirmed basis.
  `failed`: `relationship_blocked` or `access_blocked` (a `blocked` row); `basis_missing` (a
  `needs_basis` row with no confirmed basis, one per row); or `contract_unregistered`.
  `not_evaluated`: `licence_sha_missing`, when nothing fails.

AC-6.1 `bth cleanroom licence check --record R` prints one row per evaluated item: id, relationship, verdict, basis judgement id.
AC-6.2 The assessment records the policy file sha256.
AC-6.3 Output for this axis says "policy verdict"; a test asserts "compliant", "cleared" and "legal" appear nowhere in this package's output.
**NC:** no policy file [every row `needs_basis`; `failed`, `basis_missing` per row]; a module entry with no `licence_sha256`, every row `allowed` [`not_evaluated`, `licence_sha_missing`, at every stage]; a `blocked` module pair [`failed`, `relationship_blocked`]; `read_for_spec` blocked for the upstream's contract [`failed`, `access_blocked`]; basis judgement by an agent [not accepted]; a contract id absent from the registry [`failed`, `contract_unregistered`]; licence text sha256 changed at a new revision [`needs_basis` again]; implementer model with no row [`needs_basis`]; a session-open entry with no matching module [`failed`, `basis_missing`, detail `no_module_match`, until a basis is confirmed]; an `open` refused for a blocked `read_for_spec` [ledger byte-identical before and after].

### CR-7 Exposure ledger (G7)

- Ledger kind `cleanroom_exposure`: `actor`, `upstream_identity`, `revision`, `source`. An entry
  records that the actor read upstream. There is no second kind of entry.
- **Upstream identity is an alias set**: normalised repository URLs (lowercase host; scheme, userinfo,
  `.git` suffix and trailing slash removed), PEP 503 normalised package names, mirrors from the
  verifier-generated deny policy, and owner-added aliases for forks and vendored names. Owner aliases
  are kept in `.bth/cleanroom/upstreams.toml` (`[[upstream]]` tables, each with `aliases = [...]`);
  the file's sha256 is an assessment input and a change to it makes the assessment stale (CR-8). Aliases in
  the same `[[upstream]]` table are one identity; an alias in no table is its own identity. Two identities
  match when their alias sets intersect. Exposure is per identity, not per revision. A fork nobody has
  listed is a stated residual.
- **Sources.**
  - The `open` of a `verifier` or `spec_author` session: an entry for that session, one per upstream
    identity in its `upstreams[]`. The `open` entry stores the full identity set it was opened
    with as `upstream_identities[]`, and `assess` counts the `open` entry itself as a source for
    each of them. So a session registered before this package is built is not missed.
  - A `bth cleanroom fingerprint` run: an entry for its actor.
  - A WP25 derived read-log hit; a CR-2 `scan_match`; a manual entry by the owner.
  - `verifier_store_not_denied` is not an exposure entry, because readable is not read. It is an
    isolation gap (CR-2).
  - `spec_reviewer` is not a source: the reviewer does not read upstream (CR-4).
- **What crosses the wall.** Two artifacts: the functional spec and the redacted discrepancy view.
  The reviewer receives a spec revision before its release, because review precedes release. An
  implementer receives it only after release (CR-4). Verifier output is verifier-only (R4): a
  dispatching session receives counts. Receiving a spec revision is not recorded as exposure.
- **Lineage rule (conservative).** The lineage of an implementer session is its own pair and, when
  it has a known parent (CR-1), that parent. A session whose lineage holds a pair with a matching
  exposure entry is exposed. Entries are matched by pair, so a subagent verifier's entry does not
  expose its orchestrator or its siblings. So the session that read upstream, or ran
  `fingerprint` under its key (CR-3), cannot dispatch the implementer; a session with no entry for
  that upstream must. Lineage comes from stored `collector_evidence` only (R8, CR-1). A role-less
  orchestrator that dispatched the spec author has no entry and may dispatch the implementer.
- **Residual: what the dispatching session received (stated in every assessment).** The
  dispatching session may have received a spec draft that was later flagged and revised, and it
  receives whatever a spec author or verifier session returns to it. R4 limits what the verifier
  tools print to counts; it does not constrain a verifier subagent's returned message. No tool
  can show what the dispatching session retained. The control is the
  prompt scan (CR-4 step 5), which checks the one channel that session has to the implementer, for
  content the scan can recognise. The scan needs WP25, so before WP25 this channel is open. Messages sent to a session after its `open` (a resumed session, a
  follow-up message) are neither hashed nor scanned: the prompt scan covers the opening prompt only.
- **Persons.** A person with an entry for the upstream who is the `prompt_author` or the
  `opened_by` of an implementer `open` (CR-1), or whom the WP25 audit shows editing files under the
  record's `paths`, is a matching entry (`exposed_person`). `prompt_author` is the opener's
  statement (R8). A false one is not detectable; that is stated with the other residuals.
- **Not tracked (residual, stated in every assessment).** Shared memory files, knowledge bases and
  always-loaded instruction files; model weights. Mitigation available to the owner: list project
  memory and knowledge paths in the WP24 deny policy.
- **Tamper evidence.** `verify_chain` catches a deleted middle entry. Each assessment's ledger entry
  payload stores the global `ledger_head_entry_id` and its hash, outside the assessment sha256
  (CR-8); a later head below a stored head makes `assess` fail. A truncated tail with no later
  assessment is undetected; the write-deny on the parity store (R4) is the control.
- **Axis state.**
  - `not_evaluated`: `no_inputs` (no implementer segment, R9); `lineage_unknown` (an implementer
    segment whose session has no known lineage, CR-1: `registered` only, unsealed, a nested
    subagent, or registered as top-level and failing the root check). A `bound` direct subagent
    has known lineage. Such a record is never `verified` on this axis.
  - `failed`: `exposed_session` (one per matching entry for a pair in the lineage of an
    implementer segment); or `exposed_person` (one per matching entry for a person as defined
    above).
  - `verified`: neither.
  - `waived`: every matching entry is waived by name (§4).

AC-7.1 `bth cleanroom exposure add|list`, and an automatic entry from `session open` for `verifier` and `spec_author`.
AC-7.2 Implementer `session open` checks the ledger over the lineage (its own pair, with the parent taken as (`session_id`, empty)), `opened_by` and `prompt_author`; `assess` is authoritative. A match refuses the `open` (`CLEANROOM_EXPOSED`) when `cleanroom_exposure` is at `enforce`; otherwise the `open` is recorded and the axis fails.
AC-7.3 `assess` re-checks, so exposure recorded after `open` still fails the axis.
**NC:** implementer whose parent is a `verifier` or `spec_author` session for the same upstream [refused in `enforce`, `CLEANROOM_EXPOSED`]; implementer whose role-less parent also dispatched the spec author [allowed]; implementer whose parent ran `fingerprint` for the same upstream [refused in `enforce`, `CLEANROOM_EXPOSED`]; same upstream under a mirror URL or an owner-added alias [same identity]; an unrelated upstream [allowed]; implementer prompt authored by an exposed person, no waiver [`failed`, `exposed_person`]; an exposed person runs `open` for a prompt someone else wrote [`failed`, `exposed_person`]; a verifier `open` on a record with modules from two upstreams [two exposure entries]; the same with a waiver by that person naming the entry [`waived`, `waiver_by_exposed_person: true`]; a `registered`-only implementer [`not_evaluated`, `lineage_unknown`]; a verifier that dispatches an implementer and registers it with an empty `dispatch_id` [`registered`; `not_evaluated`, `lineage_unknown`]; a verifier subagent's nested implementer, registered with its real ids [`not_evaluated`, `lineage_unknown`]; deleted middle ledger entry [`verify_chain` fails; `assess` fails]; ledger head below a stored head [`assess` fails].

### CR-8 Assessment record and consumption (G8)

**The assessment.** `bth cleanroom assess <record>` writes `cleanroom_assessment.v1`, keyed by
`record_id`, to the parity store and the ledger.

- **Content.**
  - The five axis states, each with its reason set and the ids of the waiver entries applied.
  - Level achieved and `l3` (CR-2).
  - Input sha256s: every associated audit record (CR-2), session entries, review pair and release, scans, fingerprint, policy
    file, upstream alias file, deny-policy blob, refs snapshots, the CR-5 calibration records keyed by language pair (`absent`
    when there is none); and the id of every judgement relied on: basis, threshold, release and
    waiver judgements.
  - `declaration_sha256` of the record declaration assessed.
  - `sealed_tree`: the ledger id of the first `seal` entry of the latest sealed implementer segment, its `paths[]` and its `impl_tree_sha256`.
    Absent when no implementer segment is sealed.
  - `scope_head_entry_id` (below).
  - The fixed residual statement: memorisation; untracked channels; reviewer did not compare against
    upstream; the control measures synthetic shapes; the uncommitted-copy limit; what a dispatching
    session received from a spec author or verifier session; only code
    under `paths` is attested, module names are not mapped to paths, and submodule contents are
    not attested; `prompt_author` and the worktree are the opener's statements; an implementer that evades the
    marker and id checks can register itself; messages after `open` are not scanned; a run entry
    with no `module` is not matched to a module of the record; history rewritten outside the
    repository's reflog; a fork nobody listed in `upstreams.toml`; an audit attaches to every record
    whose sessions it names, and an older, lower audit is never superseded; a fingerprint made under
    another record does not count as this record's; the marker shows which spec revision the prompt
    named, not what the file at that path held when it was read; collector records are forgeable
    outside the sandbox, so a state that rests on them is corroborated, not proven, at every level; a
    subagent that ran its own `open` is recorded as its parent; a session started outside the
    dispatch tool (a shell-launched `claude`) is a top-level session with no recorded parent;
    which real top-level session, or which real dispatch, an `open` names is the opener's
    statement, tied only to a transcript or dispatch record that exists; a reviewer that itself
    dispatched a spec author or verifier is not detected.
- **Not in the content:** gate stages (read at claim-check time), `appended_at`, the assessment id,
  dispatch ordering, and the global ledger head (stored in the ledger entry payload for the CR-7
  tamper check).
- **`scope_head_entry_id`**: the highest ledger id among the record's `cleanroom_session`,
  `cleanroom_spec_review`, `cleanroom_spec_release`, `cleanroom_scan` and `cleanroom_waiver` entries,
  and `cleanroom_exposure` entries whose alias set intersects the record's module upstreams or whose
  `record_id` is the record.
  `cleanroom_assessment` entries are excluded.
- **Determinism.** The assessment sha256 is over canonical JSON (sorted keys and lists) of the
  content. Every git-derived value in it was stored at `open` or `seal` (CR-1), so the same ledger
  and store give the same sha256 on any host.
- `assess` recomputes every input by sha256 (R3). The claim check does not re-run `assess`.

**Report.** The provenance section shows the five states with reasons, the level achieved beside
`level_claimed`, and the attested `paths`. The implementer view shows states and counts.

**Claims.**

- **One predicate.** The test at `claim.py:491-497` becomes one function `claims_independence(confound)`
  over `reference_parity.independent`, `reference_parity.clean_room`,
  `reference_parity.claims_independence`, `confound.independent` and `confound.clean_room`.
- **A label without the assertion.** When a cited run has an entry with `relationship = "clean_room"`
  and the claim does not assert independence, the claim check adds the finding
  `cleanroom_label_not_claimed`: the claim attests behaviour only, and the output reads
  `independence: not evidenced (not claimed)`. It is a finding at every stage, never a refusal
  (OD-CR18).
- **Run-to-record mapping.** New optional field `cleanroom_record_id` on run-sidecar
  `[port_provenance]` and on each of its module entries. A module entry's own value wins. The
  top-level value is the default for module entries without one, and applies alone when the block
  has no module entries. When a claim citing the run asserts independence, every entry must resolve
  to a record, and **every distinct record named must pass every check below**. The output lists
  each record with its result.
- **Module match.** A run entry names its module by a string and has no path (A22). Each entry with
  a non-empty `module` must name a module entry of the record it cites; otherwise the claim is refused,
  `assessment_scope_mismatch`, reason `module_not_on_record`. Module names are not mapped to file
  paths: the record attests all code under its `paths`, and a cited module whose code lies outside
  them is not detected. An entry with an empty `module`, which is the default, names nothing and is
  checked on its upstream only, so it is refused when its `upstream` is empty too. Both limits are in the residual statement.
- **Requirement.** `[confounds.reference_parity] required_axes` (omitted means all five). `isolation`
  is always required and cannot be removed. There is no minimum-level field: isolation `verified`
  already means `L2-hook` or above, and the report prints the level achieved.
- **Store access.** `_check_port_provenance_for_claim` gains a keyword argument
  `project_root: Path | None`, threaded from its call sites (`claim.py:1113, 2828, 3122`), and calls
  `resolve_parity_store(start_dir=project_root)` as `blast_radius.py:1439` does. It resolves only when
  `claims_independence` is true, so other claims are untouched.
- **What the claim check reads.** The ledger (one `verify_chain` per process, cached by head id); the
  stored assessment, whose sha256 it recomputes from the stored JSON; the record's current
  declaration; the licence policy file, the upstream alias file and the store's audit records for
  the record, by sha256; the judgement chain, verified with `verify_judgement_chain` and queried with
  `superseded_by` for each stored judgement id (A23); the calibration records for the record's language pairs;
  the project's gate stages; and the git repository at `project_root`, to compute
  `impl_tree_sha256(run.git_hash, sealed_tree.paths)`. It needs no transcript, fingerprint or verifier
  store.
- **Refused at every gate stage (R5, OD-CR9).**
  - `no_assessment`: the cited run has no `port_provenance` (the early return at `claim.py:476-478`),
    or its `port_provenance` yields no entry (no top-level `upstream` or `relationship` and no
    module entries, A22), or no `cleanroom_record_id`, or one that does not resolve, or the record has no assessment.
  - `cleanroom_store_unavailable`: the store or ledger is unreachable, disabled, misconfigured, fails
    `verify_chain`, has a judgement chain that fails `verify_judgement_chain`, or holds an
    assessment that does not match its sha256.
  - `assessment_stale`: an entry of the kinds listed for `scope_head_entry_id` exists above it, or the
    record's current declaration sha256 differs from the assessment's `declaration_sha256`, or the
    licence policy file's or the upstream alias file's current sha256 differs from the one the
    assessment stores, or the set
    of audit records associated with the record (CR-2) differs from the set of sha256s the
    assessment stores, or the calibration records for the record's language pairs differ from
    those stored (a pair with no record is stored as `absent`, and absent against absent is
    unchanged), or a judgement id the assessment stored is no longer effective, that is superseded
    (A23; judgements are append-only and cannot be voided, so a person withdraws a waiver, release
    or basis by recording a judgement that supersedes it; §4 states the rules once). At `assess`, an entry whose judgement is not effective is treated as absent:
    a waiver does not apply, a release does not count (so `opened_before_release`), and a basis
    does not satisfy (so `basis_missing`). The deny-policy blob is content-addressed by the `open` entry and cannot change. The
    remedy is to run `assess` again.
  - `assessment_scope_mismatch`: the run is not the code the record attests. Reasons: `run_dirty`
    (`git_dirty` is true); `run_sha_unknown` (`git_hash` is not a 40-hex sha); `no_sealed_tree`;
    `tree_not_sealed` (`impl_tree_sha256(run.git_hash, sealed_tree.paths)` differs from the sealed
    value); `upstream_mismatch` (for some entry, its own normalised `upstream` is empty or does not
    intersect the alias set of the record that entry resolves to; the check is per entry, never
    over a union, and a record's alias set is the union of its module entries' upstreams);
    `module_not_on_record`.
  - `assessment_scope_unverifiable`: the commit is not in the repository at `project_root`.
  - `isolation_not_evidenced`: the isolation axis is neither `verified` nor `waived`.
- **Coverage is by content, not history.** A run is covered when the tree under the attested `paths`
  at the run's commit is identical to the last sealed tree. Rebase, squash, merge and commits that
  touch only other paths (a sidecar, a script) do not matter. Any later change under `paths` does,
  until a new implementer segment seals it.
  - Limit: a run whose script lives in a different repository from the implementation has no matching
    tree and is refused. Coverage of an installed package is future work.
- **Stage-gated, as axis verdicts.** For `spec_review`, `similarity`, `licence` and `exposure`, a
  required axis that is `failed` or `not_evaluated` refuses the claim when that axis's gate (§4 table)
  is at `enforce`, and emits a finding at `shadow` or `advisory`. In both cases the output reads
  `independence: not evidenced` (R7).
- **Rendering.** The independence line is generated by the tool from the claim check's result, not
  from stored axis states alone. The three forms below are produced only by a claim check, because only
  the claim check tests that a run is covered. A report or `assess` output with no claim prints
  the five axis states with reasons, the level achieved, and always
  `independence: not evidenced (no run checked)`. One line per claim check:
  - `independence: not evidenced` when the claim is refused for any cited record, by any code in the
    list above (`no_assessment` included), or when any cited record has a required axis that is
    neither `verified` nor `waived` (R7). The refusal code follows.
  - `independence: evidenced with waivers (<record>:<axes>, ...)` when every cited record passes and
    at least one required axis of one of them is `waived`. It is followed by the id of every waiver
    entry and release adjudication applied, and `by_exposed_person: true|false`, true when any person
    who gave one of them has a CR-7 entry for an upstream of that record.
  - `independence: evidenced` when every cited record passes with every required axis `verified`.
  - Each form is followed by the per-record results, the level achieved and the assessment sha256,
    and by `unmet: <axis>:<state>` for every axis that is neither `verified` nor `waived`, required
    or not. A non-required axis never changes the form.
  - The claim's own wording is echoed only inside a delimited `claim_text` field.
  - **Corroborated states.** `exposure verified` and `spec_review verified` rest on
    `collector_evidence` (CR-1). They print as `exposure verified (corroborated)` and
    `spec_review verified (corroborated)` at every level achieved. The label depends on the
    state alone: the verifier, the spec author and the dispatcher are under no deny policy and
    could forge the collector records (A14), so no isolation level removes it. The three line
    forms are unchanged. Example:
    `isolation waived (audit_absent, level_l1), exposure verified (corroborated), achieved L1`.
  - **Remedy lines.** Every `lineage_unknown` is followed by the remedy for its cause: no
    `mint` record, or not exactly one `mint` and one `join` ("dispatch again with a complete
    praxia header and register that dispatch"); a nested subagent ("dispatch it from a
    role-less top-level session or a person, not from a subagent"); dispatch records or meta
    file unreadable ("repeat `seal` where they can be read"); a top-level `open` whose
    transcript fails the root check, or ids that do not match the dispatch record ("register a
    new session"); an unsealed reviewer ("seal it"). For a reviewer the remedy is completed by
    a new review pair and release. For an implementer segment it needs a new record, as
    `segment_unsealed` does: an earlier bad segment keeps the gap.
- **Existing claims.** `bth claim validate` applies the same checks to already-registered claims and
  reports `legacy_claim_unassessed`; the claim file is not rewritten (OD-CR10). The refusal stands:
  for a claim that is already registered, the code `legacy_claim_unassessed` takes the place of
  `no_assessment` in the message, and `claim validate` reports the claim as invalid.

**Before WP24 and WP25 exist.** Isolation is `not_evaluated` (`audit_absent`, `level_l1`) for every record with a
sealed implementer segment, so every independence claim is refused unless a person waives isolation on
that record (§4). The waiver names every reason: `audit_absent` and `level_l1`,
and `verifier_store_not_denied` when the record has a fingerprint. The report then reads, for a
record without one, `isolation: waived (audit_absent, level_l1), achieved L1`. A record with a
fingerprint also has similarity `not_evaluated` (`store_readable`), which is not waivable, so its
claims read `independence: not evidenced` until WP24 exists unless `similarity` is left out of
`required_axes`. A record with
no sealed implementer segment cannot be waived and cannot support a claim. Neither can a record whose
declaration claims `L2-hook` or `L2-os` today: that is `level_overclaimed`, which is never waivable, so
the declaration must first claim `L1`. This is the intended
behaviour during the build, not a gap.

**Legacy.** A `clean_room` record with no assessment is shown as `L1 (legacy, declared)` per OD15.

**PRTY-005** becomes `error` for `clean_room` records when `cleanroom_licence` reaches `enforce`.

AC-8.1 The same ledger and store give the same assessment sha256 across two runs and two hosts; an unrelated ledger append leaves it unchanged.
AC-8.2 The report shows achieved beside claimed, all five axis states with reasons, and the attested `paths`.
AC-8.3 An independence claim is not refused when the assessment is current, covers the run, and has isolation `verified` or `waived`, and no required axis fails a gate at `enforce`. Its output still reads `independence: not evidenced` unless every required axis is `verified` or `waived`.
AC-8.4 Every output for a claim in which some required axis is neither `verified` nor `waived` contains `independence: not evidenced`, and no claim-check output or finding text outside the delimited `claim_text` field contains `independent` as a whole word (regex `(?<![A-Za-z0-9_])independent(?![A-Za-z0-9_])`; test at each gate stage). Identifiers such as `independent_derivation` and the CR-5 class name are not claim-check output.
AC-8.5 MCP mirror of `assess`.
AC-8.6 `claims_independence` is the single predicate used by the existing loop and the new check (test over all five keys).
AC-8.7 The stage loader accepts `clean_room_hook` and the four new gate names beside G codes, and a gate with no mode-state file resolves to `shadow` with finding `gate_unconfigured` (test; today the loader drops non-G names, `parity/gate_ladder.py:345-349`).
AC-8.8 A run whose entries cite two records is refused unless both pass (test: one current, one stale).
AC-8.9 The three forms of the independence line are produced for their cases, including a claim refused as stale whose stored axes are all `verified`, a claim with no assessment, and a claim citing two records; a report with no claim prints the `(no run checked)` line (test).
AC-8.10 A record whose exposure is `verified` prints `exposure verified (corroborated)`, and one whose spec review is `verified` prints `spec_review verified (corroborated)`, in the report and in every claim-check line, at `L1` and at `L2-hook`; a record whose relied-on reviewer is nested prints `spec_review not_evaluated (lineage_unknown)` followed by its remedy line (test).
**NC:** independence claim over a run with no `port_provenance` [refused, any stage, `no_assessment`]; run with `port_provenance` but no `cleanroom_record_id` [refused, any stage]; `cleanroom_record_id` not in the store [refused]; legacy record, no assessment [refused, any stage]; isolation `not_evaluated`, every other axis `verified`, all gates at `shadow` [refused, `isolation_not_evidenced`]; the same with a person's waiver naming `audit_absent` and `level_l1` [not refused; report shows `isolation: waived (audit_absent, level_l1), achieved L1`]; a waiver naming `audit_absent` only [not `waived`; refused]; that waiver, then a new implementer segment sealed [waiver void; refused]; a record with no implementer session and a waiver entry [waiver void, `no_inputs`; refused]; a required axis other than isolation `not_evaluated`, its gate at `enforce` [refused]; the same at `shadow` [finding, not refused, `independence: not evidenced`]; a sidecar-only commit after the last seal, clean tree [covered]; the sealed branch squash-merged, tree under `paths` identical [covered]; an edit under `paths` after the last seal [refused, `tree_not_sealed`]; a dirty run [refused, `run_dirty`]; a run with `git_hash = "unknown"` [refused, `run_sha_unknown`]; a run from a repository that lacks the commit [refused, `assessment_scope_unverifiable`]; `cleanroom_record_id` naming a verified record whose sealed tree differs [refused, `tree_not_sealed`]; a run citing a record for a different upstream [refused, `upstream_mismatch`]; an exposure entry for an unrelated upstream after the assessment [not stale]; a new exposure entry for an intersecting upstream [refused, `assessment_stale`]; a waiver recorded after the assessment [refused, `assessment_stale`, until `assess` is re-run]; `[implementation] paths` edited after the assessment [refused, `assessment_stale`]; a gate promoted from `shadow` to `enforce` [assessment sha256 unchanged, not stale]; store unreachable [refused, `cleanroom_store_unavailable`]; an already-registered independence claim with no assessment, on `claim validate` [`legacy_claim_unassessed`]; at `assess`, a stored input whose sha256 no longer matches [`failed`, `evidence_missing`]; `required_axes` omitted [all five required]; `required_axes` without `isolation` [claim invalid]; a run entry naming a module the cited record lacks [refused, `module_not_on_record`]; two module entries citing two records, one stale [refused, `assessment_stale` for that record]; every required axis `verified` [`independence: evidenced`]; isolation `waived`, the others `verified` [`independence: evidenced with waivers (isolation)`]; an alias added to `upstreams.toml` after the assessment [refused, `assessment_stale`]; a claim whose own text says "independent" [echoed inside `claim_text` only]; a claim refused `assessment_stale` whose stored axes are all `verified` [`independence: not evidenced`]; `required_axes = ["isolation"]`, isolation `waived`, exposure `failed` [`evidenced with waivers`, followed by `unmet: exposure:failed`]; a `port_provenance` block with only a top-level `cleanroom_record_id` [refused, `no_assessment`]; an entry with an empty `upstream`, whatever the other entries [refused, `upstream_mismatch`]; one entry for upstream X and one for upstream Z, both citing a record that attests only X [refused, `upstream_mismatch`]; one entry for X on record A and one with empty `module` and empty `upstream` on record A [refused, `upstream_mismatch`]; two entries whose upstreams each intersect their own record [passes this check]; a basis judgement superseded after the assessment [refused, `assessment_stale`]; a waiver judgement superseded after the assessment [refused, `assessment_stale`; on re-`assess` the waiver does not apply]; a calibration recorded for an unrelated language pair after the assessment [not stale]; a second audit record appearing for the record after the assessment [refused, `assessment_stale`].

### CR-9 Promotion

Each of the four new PF6 gates is promoted by the epic §7.7 procedure: at least 30 positive and 30
negative planted cases, 5 + 5 confirmed by the owner, a sidecar with `[outcomes]` committed before the
run, and the `cisternal shadow check` decision.

AC-9.1 One pre-registered promotion experiment per gate; its run record evaluates the outcome.
**NC:** 29 positives [refused, `insufficient_labels`]; 4 owner-confirmed negatives [refused].

## 6. Sequencing

| Order | Package | Depends on |
|---|---|---|
| 1 | Stage loader extension (AC-8.7) | WP22 (done) |
| 1 | CR-1 session records | WP22 (done); OD-CR6, OD-CR13. Probes AC-1.6 and AC-1.8 are run |
| 2 | CR-7 exposure ledger | CR-1; stage loader |
| 2 | CR-6 licence policy | WP22 (done); CR-1 (`open`); CR-7 (the exposure entry at a verifier or spec-author `open`); stage loader |
| 2 | CR-3 fingerprint (writing) | CR-6 (the `read_for_spec` check runs first); CR-7 (exposure entry for the runner) |
| 3 | CR-4 spec-review gate | CR-1, CR-6, CR-7; stage loader. Probe AC-4.6 is run. The WP25 leak scan feeds steps 1 and 5; without it the reasons are `scan_absent` and `prompt_unscanned` |
| 3 | CR-2 state rule, and CR-8 assessment and claim consumption | CR-1, CR-4, CR-6, CR-7; stage loader; OD-CR9. Reads CR-5's calibration records when they exist; `absent` is a stored value, so there is no dependency on order 4 |
| 4 | CR-3 protection (AC-3.4) | WP24 |
| 4 | CR-2 audit consumer and workspace scan | WP24, WP25, CR-3 |
| 4 | CR-5 similarity calibration | WP25 item 4, CR-3 |
| 5 | CR-9 promotion | each gate built |

Within one order a package follows those it depends on.

At order 3 the packages of order 4 are absent. Their axes then read: isolation `not_evaluated`
(`audit_absent`, `level_l1`), similarity `not_evaluated` (`uncalibrated`). A record that has a
fingerprint also carries `verifier_store_not_denied` on isolation and `store_readable` on similarity.

After order 3, with nothing from the unbuilt epic packages, G8 is closed: an independence claim is
refused unless it has a current assessment that covers the run and whose isolation axis is `verified`
or waived by a person. Until WP24 and WP25 exist no record can have isolation `verified`, so every
independence claim needs that waiver. The other four axes report findings until their gates are
promoted (CR-9, which for similarity may never happen, A11), and such a claim is rendered
`independence: not evidenced` (R7).

## 7. Owner decisions (all confirmed 2026-12-10)

The owner confirmed every row below as recommended on 2026-12-10. They are settled.

The decisions are listed under `## Design decisions` above (D1 to D14), each with its `OD-CR` id.

Closed without an owner decision: OD-CR1 and OD-CR11 (there is no minimum-level field; the floor is
`L2-hook` by the definition of `verified`); OD-CR7 (merged into OD-CR9); OD-CR8 (a note for the WP25
spec); OD-CR3 (withdrawn: the existing `issue_clean_room` step is reused).

## 8. Pre-mortem carried from the brainstorm

The failures and their countermeasures are listed under `## Risks` above.

## 9. What an assessment proves, and does not

It proves what each axis's inputs show and what epic §5.5 states for the level achieved.

It does not prove: independence in fact; absence of memorisation; that no copy was held and deleted
uncommitted; that no exposure passed through memory files, knowledge bases or a person's own recall;
that the spec is free of protected expression (the reviewer did not compare against upstream, and the
control measures synthetic shapes only); anything about code outside the declared `paths` or inside
a submodule; what a dispatching session received or retained from a spec author or verifier
session, a verifier's returned message included; what was sent to a session after its
opening prompt; that an implementer did not register itself; who wrote a prompt or which worktree a session used
(the opener's statements); anything about a run entry whose `module` is empty; history rewritten
outside the reflog; a fork that is not in `upstreams.toml`; that an audit attached to the record concerns that record
alone, or that an older audit has been superseded; that no fingerprint of the upstream exists
under another record; that the file an implementer read held the spec revision its prompt named; that
a dispatch record or transcript was not written by the session it describes, at `L1`, so exposure
`verified` at `L1` is corroboration; that a subagent's `open` was run by its dispatcher and not by
itself; that no session started another outside the dispatch tool; that an `open` names the session that
did the work; that the transcript hashed for a spec author, reviewer or verifier is that session's
own, beyond the root check; that a reviewer did not itself dispatch a spec author or verifier; or
compliance with any licence, contract, patent or trade-secret obligation. The report never uses
"untainted", "compliant" or "cleared".

## 10. Round-5 items resolved in r6

Round 5 left 14 items open. r6 settles each one in the text. A targeted round 6 reviews these
changes and the two round-5 blocking fixes (C5-01, C5-02), which r5 applied without re-review.

| Id | Resolution | Where |
|---|---|---|
| C5-04 | Spec-scan flags and `code_like` rows are adjudicated by the releasing person inside the release entry, which is bound to the `spec_sha256`; such an axis reads `waived`. Seal-bound waivers stay for everything else | §4, CR-4 step 4 |
| C5-06 | `paths[]` is read from the declaration by the command; at `assess` a declared list that differs from the latest seal is `paths_mismatch`, not waivable | CR-1, CR-2 |
| C5-07 | `open` and `seal` are refused from inside a marked worktree or by the session being registered; `seal` takes no tip and reads the stored worktree; the worktree is a statement the WP25 audit corroborates | CR-1, A15 |
| C5-08 | The refs snapshot is stored in the parity store under its sha256 and read back at `seal` | CR-1 |
| C5-09 | `bth cleanroom scan-prompt`: runner, ledger entry, ordering rule, refusal at `enforce`, and a prompt sha256 check against the transcript | CR-4 step 5, AC-4.6, AC-4.7 |
| C5-10 | One reason registry lists every code with its kind and whether it is waivable | §4 |
| C5-11 | Probes: A14 has AC-1.8, A16 has AC-4.6, and A18 was read and needs a loader extension, AC-8.7 | §3, CR-1, CR-4, CR-8 |
| C5-12 | Every `open` refusal is staged by its gate and recorded with a reason below `enforce`; `CLEANROOM_SPEC_UNRELEASED` added; `CLEANROOM_EXPOSED` staged the same way in CR-4 and CR-7 | §4, CR-4, CR-7 |
| C5-13 | `upstreams[]` on `open`, one exposure entry per identity; owner aliases live in `.bth/cleanroom/upstreams.toml`, an assessment input | CR-1, CR-7, CR-8 |
| C5-14 | `prompt_author` is a required field on an implementer `open`; the exposure rule covers it and `opened_by` | CR-1, CR-7 |
| C5-15 | A module entry's `cleanroom_record_id` wins over the top-level value, and every distinct record named must pass | CR-8, AC-8.8 |
| C5-16 | Each run module must be a module of the cited record (`module_not_on_record`). Names are not mapped to paths; stated as a residual | CR-8, A22 |
| C5-17 | A `fingerprint` run gets the `read_for_spec` policy check before it writes anything | CR-3 |
| C5-18 | Three generated forms of the independence line; the claim's wording is echoed only in `claim_text` | CR-8, AC-8.4, AC-8.9 |

Two corrections found while resolving these:

- A record with registered sessions and no audit has two isolation reasons, `audit_absent` and
  `level_l1`, so a waiver must name both. r5 named only the first in CR-8 and §6.
- `licence_sha_missing` is a gap at every stage. r5 made it a failure only at `enforce`, which would
  have made an assessment depend on a gate stage, against CR-8.

## 11. Round 6 (targeted) objections applied in r7

Round 6 reviewed only the r5 and r6 changes. The challenger confirmed the two round-5 blocking fixes
hold, found 4 of the 14 r6 resolutions clean and 10 resolved with a new defect, and raised 15
objections. The defender conceded all 15 (4 in part) and rebutted none. r7 applies them. The r7 edits
have not themselves been reviewed.

| Id | Severity | Fix in r7 | Where |
|---|---|---|---|
| C6-01 | blocking | No new reason. `spec-release` is refused at every stage unless every checklist item passes and the control found every item (`CLEANROOM_REVIEW_UNCLEAN`) | CR-4 step 4, §4 |
| C6-02 | warning | `no_module_match` is a detail of `basis_missing`; `verifier_store_not_denied` is an isolation gap in the registry | §4, CR-2, CR-3, CR-6, CR-7 |
| C6-03 | warning | Control miss refuses the release; all unlisted refusals are input validation at every stage; `read_for_spec` is evaluated on `fingerprint_run` entries | §4, CR-4, CR-6 |
| C6-04 | warning, in part | `waived` defined once; the claim line lists waiver and adjudication ids and `by_exposed_person` | §4, CR-8 |
| C6-05 | warning | Flag ids are content hashes; `scan-prompt --release` does not re-flag adjudicated elements | CR-4 steps 1 and 5, A24 |
| C6-06 | warning, in part | A segment whose worktree is gone cannot be sealed; the remedy is a new record. The proposed fallback to the stored commit was rejected: that commit is the state at `open`, not the work | CR-1 |
| C6-07 | warning, in part | Self-registration is refused only in the two detectable cases; evasion is a stated residual | CR-1, CR-8, §9 |
| C6-08 | warning | The independence line follows the claim check's result, covers refused claims, no assessment and several records, and lists unmet axes | CR-8, AC-8.4, AC-8.9 |
| C6-09 | warning | Rules for a block with no entries, an empty `module` and an empty `upstream` | CR-8, A22 |
| C6-10 | warning | Judgements and the calibration record are assessment inputs and staleness triggers; audits are associated by session ids | CR-2, CR-8, A23 |
| C6-11 | warning | An empty `deny_policy_sha256` caps at `L1` and is not `evidence_missing` | CR-2 |
| C6-12 | warning | `audit_incomplete` caps the level at `L1` | CR-2 |
| C6-13 | warning | Sequencing table corrected; the stage loader extension is its own first row | §6 |
| C6-14 | suggestion, in part | Recorded upstream identities are the union of `upstreams[]` and the record's module upstreams; aliases group by table | CR-1, CR-7 |
| C6-15 | suggestion | "The opening channel"; later messages are a stated residual | CR-4, CR-7, CR-8, §9 |

Two points the defender flagged as unverified are carried as assumptions that block the parts
resting on them: A23 (judgement supersede semantics) and A24 (the WP25 scan's flag output).

## 12. Round 7 (targeted) objections applied in r8

Round 7 reviewed only the r7 edits. The challenger found 9 of the 15 round-6 fixes closed, 5 closed
with a defect and 1 not closed (C6-09), and raised 12 objections. The defender conceded all 12 (3 in
part) and rebutted none. It was asked to prefer removal, and r8 is smaller than r7 in mechanism. The
r8 edits have not themselves been reviewed.

| Id | Severity | Fix in r8 | Where |
|---|---|---|---|
| C7-01 | blocking | `upstream_mismatch` is checked per entry against that entry's own record; an empty `upstream` on any entry is refused. This closes C6-09 | CR-8 |
| C7-02 | warning, in part | C3 and C4 are computed by the command; the reviewer marks C1, C2, C5, C6. The `code_like` reason is removed. Scan flags and rows are adjudicated separately | §4, CR-4 |
| C7-03 | warning | **Removed:** `scan-prompt --release`. The prompt names the spec by path or marker; inlined spec text is scanned like any prompt content | CR-4 step 5 |
| C7-04 | warning | **Removed:** content-hash flag ids. A flag id is the scan output sha256 plus an ordinal and carries no upstream content | CR-4 step 1, A24 |
| C7-05 | warning | Judgement staleness is by judgement id still effective, and includes waiver judgements. An ineffective judgement makes its entry absent at `assess` | CR-8, A23 |
| C7-06 | warning | An empty `deny_policy_sha256` on a record with a fingerprint carries `verifier_store_not_denied`, so similarity reads `store_readable` | CR-2, CR-8, §6 |
| C7-07 | warning, in part | No supersede rule for audits (none is definable without a clock). Over-association and non-supersession are stated residuals; `l3` is an AND | CR-2, CR-8, §9 |
| C7-08 | warning, in part | The claim check's read list names the judgement store and calibration records; calibration is keyed by language pair with `absent` as a value | CR-8, §6 |
| C7-09 | warning | An output with no claim always prints `independence: not evidenced (no run checked)` | R7, CR-8 |
| C7-10 | warning | **Removed:** the fingerprint run without a record. `--record` is required, and exposure entries are also found by `record_id` | CR-3, CR-8, ledger conventions |
| C7-11 | suggestion | Residual lists in CR-8 and §9 brought into line | CR-8, §9 |
| C7-12 | suggestion | **Removed:** the `control_missed` reason. A control miss refuses the release | §4, CR-4 |

Consequence of C7-06 worth noting: before WP24 exists, a record that has a fingerprint cannot have
similarity better than `not_evaluated` (`store_readable`, not waivable). Its claims are not refused
for that while the similarity gate is at `shadow`, but they read `independence: not evidenced`
unless `similarity` is left out of `required_axes`.

The row for C6-05 in section 11 is superseded by C7-03 and C7-04.

## 13. Round 8 (targeted): converged

Round 8 reviewed only the r8 edits, under a stricter test for `blocking`: a concrete state in which
an independence claim passes without the evidence the spec requires, or two rules that demand
opposite outcomes. The challenger found none and returned CONVERGED. It judged 9 of the 12 round-7
fixes closed and 3 closed with a small defect, and it recommended fixing those by direct edit with no
further round. r9 does that; no defender round was run.

| Id | Severity | Fix in r9 | Where |
|---|---|---|---|
| C8-01 | warning | The element table has a `kind` column, so C3 is computable. A `code_like` constant is not releasable. C3 and C4 inherit the table's completeness, which is the reviewer's statement | CR-4 |
| C8-02 | warning | "The record has a fingerprint" is defined once, from the ledger, and the same phrase is used in CR-2, CR-5 and CR-8 | CR-2, CR-5, CR-8 |
| C8-03 | suggestion | The audit residuals are in section 9 as well as CR-8 | §9 |
| C8-04 | suggestion | Each of the three release refusals has its own reason below `enforce`; `spec-release` takes `--adjudicate` | CR-4 step 4, AC-4.3 |
| C8-05 | suggestion | The `verified` bullet no longer mentions adjudicated rows | CR-4 |

Attacks that found nothing: the per-entry upstream check against every negative case; all four
judgement kinds when a judgement is no longer effective; the exposure lookup rule in its three
places; the no-claim line against R7 and the acceptance criteria; dangling references to anything
r8 removed.

Blocking objections by round: 6, 4, 3, 5, 2, 1, 1, 0.

## 14. Probe results folded in (r11)

The three probes the spec made blocking were run on 2026-12-10 as throwaway, read-only checks on
Claude Code 2.1.341. Nothing was written to any collector.

| Probe | Result | Change in r11 |
|---|---|---|
| AC-1.6 session ids (A10) | A top-level session reads its own `session_id`. A subagent reads its parent's, and no variable carries an agent or dispatch id. A subagent's transcript has the parent's session id and its own agent id | The rule "equal `session_id` is shared lineage" is removed: it would have put an orchestrator and all its subagents in one lineage and refused the normal setup. An actor is (`session_id`, `dispatch_id`). The self-registration id check covers top-level sessions only. Nested subagents read `lineage_unknown` |
| AC-1.8 collector forgery (A14) | Dispatch records and transcripts are not writable from a sandboxed session or its subagent. They are plain JSONL with no hash chain, so a session outside the sandbox could write them | `bound` is labelled corroboration at `L1`. The collector files become deny-policy roots (R4) |
| AC-4.6 transcript recovery (A16) | The prompt recomputes, and its sha256 equals the one the dispatch hook recorded independently. The spec text does not recompute | The prompt carries a `spec_sha256:` marker line; `assess` reads the marker from the hash-checked prompt. What the file held when read is a stated residual |

Two further read-only probes were run for round 10:

| Probe | Result | Change in r13 |
|---|---|---|
| Dispatch records of a nested subagent (A25) | One sample. The inner subagent has its own `mint` and `join` record; the `mint` carries the top-level `session_id`; the meta file reads `spawnDepth` 2 and a `parentAgentId` | The depth-1 rule needs the meta file, because a `mint` record alone is not enough. `parentAgentId` is not used to corroborate a nested parent; that upgrade is deferred |
| Top-level against subagent transcript (A27) | Two of each. Subagent records all carry a top-level `agentId`; top-level records never do, though the key appears nested | The root check in CR-1 |

Not probed: other surfaces (Cursor, Antigravity); a top-level implementer session's transcript; and
writing to a collector from outside the sandbox, which was reasoned from the sandbox configuration
and deliberately not attempted.

Observed and not used: the dispatch hook's own record already holds each prompt's sha256 and the
dispatching session's working directory, and every transcript record holds the session's working
directory. Either could corroborate the prompt hash and the worktree named at `open` without WP25.
That is left for the WP25 spec.

## 15. Round 9 (targeted at r9, r10 and r11) and its disposition

Challenger `dsp_e68fdc5d60759eb7`: NEEDS_WORK, 4 blocking, 6 warning, 1 suggestion. r9 and r10
hold. Every blocking objection is in r11's change of actor identity to a pair. Defender
`dsp_9691e50831c1c30d` conceded C9-01 to C9-10 (seven in part) and rebutted none. All applied in r12.

| Id | Severity | Finding | Change in r12 |
|---|---|---|---|
| C9-01 | blocking | No record field showed that a subagent was nested, so a verifier's nested implementer could read exposure `verified` | A subagent's parent is corroborated only by a `mint` record for its session and a `join` record whose meta file reads `spawnDepth` 1 with no `parentAgentId`; otherwise `lineage_unknown`. `collector_evidence` stored at `seal`. A25 (CR-1) |
| C9-02 | blocking | A subagent spec author could dispatch its own reviewer and spec review could read `verified` | `lineage_unknown` added to the spec-review axis, not waivable, for a reviewer or spec author whose parent is not corroborated (§4, CR-4) |
| C9-03 | blocking | The parent was a session id while actors are pairs; lookup confused an orchestrator with its subagents and the chain walk did not end | Every actor reference is a pair; the parent is (`parent_session_id`, `parent_dispatch_id`); the chain ends at an empty or uncorroborated parent; a repeated pair is `lineage_unknown` (CR-1, CR-7) |
| C9-04 | blocking | `bound` matched on any one id, and all subagents share the session id | `bound` needs the full pair; a dispatch record never binds a top-level actor; an implementer's prompt sha256 must match the `mint` record's (CR-1) |
| C9-05 | warning | Audit coverage by session id covered every subagent of a session | Audit `sessions[]` are (`session_id`, `agent_id`) pairs and coverage is by pair; a requirement on WP25's spec (CR-2, A15) |
| C9-06 | warning | A subagent implementer could register itself with ids from its own prompt; one dispatcher could name another's dispatch | The `mint` record's session must equal the opener's; the id check is for implementers only; `opened_by` of a subagent caller is stated as unattributable. The proposed one-dispatch-one-segment rule was left out: the prompt-hash clause covers it (CR-1, §9) |
| C9-07 | warning | The drafts residual named spec drafts only | Widened to anything a dispatching session received from a spec author or verifier session (CR-7, CR-8, §9) |
| C9-08 | warning | Exposure could read `verified` from forgeable collectors at `L1` | Such a state prints `(corroborated)`. A non-waivable gap was rejected: it would make every claim impossible before WP24 (CR-8, AC-8.10) |
| C9-09 | warning | Marker cardinality undefined | Exactly one whole line matching the pattern; none or several is `spec_sha_unverifiable` (CR-4, AC-4.6) |
| C9-10 | warning | What a withdrawing judgement is, and whether it can be reused as a grant | Stated once in §4; `bth cleanroom waiver` refuses a judgement that supersedes another; A26 |
| C9-11 | suggestion | r9's C3 rule and the fingerprint test are sound | No change |

One addition beyond the defender's wording: A26, read from the judgement code, so that the ban in
C9-10 is known to leave a way to grant again.

Blocking objections by round: 6, 4, 3, 5, 2, 1, 1, 0, 4. Round 9 followed a design change (r11),
not an earlier round's edits.

## 16. Round 10 (targeted at the CR-1 identity rules of r12) and its disposition

Challenger `dsp_62e87e4ca342918f`: NEEDS_WORK, 2 blocking, 8 warning, 1 suggestion. Defender
`dsp_e13dfd303f62a622` conceded all eleven (five in part) and supplied one replacement block for
the CR-1 identity bullets, which r13 applies. The direction given to the defender was a smaller
model. Rows C9-03, C9-06 and C9-08 of section 15 are superseded by C10-05, C10-06 and C10-07, and
the spec-author half of row C9-02 by C10-01.

| Id | Severity | Finding | Change in r13 |
|---|---|---|---|
| C10-01 | blocking | A reviewer registered under an invented top-level session id read spec review `verified`; nothing stored showed a top-level session was real | `collector_evidence` for every role and both session kinds, with a root check on the transcript; spec review needs known lineage for every relied-on reviewer (CR-1, CR-4) |
| C10-02 | blocking | `bound` could not be recomputed at `assess`: the stored evidence lacked the fields its definition used | `collector_evidence` holds every datum; `bound` is a function of the `open` and `seal` entries (CR-1) |
| C10-03 | warning | A fingerprint run by a verifier subagent was recorded against its orchestrator | `fingerprint --session-key`, required for a session caller (CR-3) |
| C10-04 | warning | Order of `open` and dispatch unstated; no rule said which reading wins | `open` before dispatch; `assess` on stored evidence is authoritative (CR-1) |
| C10-05 | warning | The parent-chain walk could never exceed one step | Deleted. A known parent is always a top-level session (CR-1, CR-7) |
| C10-06 | warning | Opener-supplied parent fields carried no information, and `parent_misreported` punished a typo | Fields removed; reason code retired (§4, CR-1, CR-7) |
| C10-07 | warning | The condition for dropping `(corroborated)` was prose, undefined for spec review, and ignored who can forge | The label is constant at every level (CR-8, AC-8.10) |
| C10-08 | warning | Zero or several dispatch records; headerless dispatch; a shell-launched session | Exactly one `mint` and one `join`, else not `bound`; residual widened to any session (CR-1, CR-8, §9) |
| C10-09 | warning | Lead-subagent setups and other surfaces land permanently on a non-waivable gap | Intended orchestration stated; remedy lines printed (CR-1, CR-8) |
| C10-10 | warning | Evidence absent at `seal` had no retry; other roles were not required to seal | Repeat `seal` fills evidence that is not `bound`; every role seals (CR-1) |
| C10-11 | suggestion | The `join` record's `agent_id` was an unstated assumption | A28 |

Corrections to the defender's text, from my own read of four transcripts: `isSidechain` is true on
most records of a subagent transcript, not all, so A27 rests on the top-level `agentId` and the
root check uses both keys. One choice of the defender's was kept as proposed: a repeat `seal` may fill
evidence that was not complete. The owner confirmed it on 2026-12-10 (OD-CR15).

Not closed, all in the residual statement: a real top-level transcript sealed under an `open` that
names a different actor's work; a session launched from a shell; a reviewer that dispatched a
spec author or verifier; forged collector files.

Blocking objections by round: 6, 4, 3, 5, 2, 1, 1, 0, 4, 2.

## 17. Round 11 (short check of r13's identity rules) and its disposition

Challenger `dsp_a01a2dafb82b25bb`: NEEDS_WORK, 1 blocking, 1 warning, 1 suggestion. No defender
round; all three applied by direct edit in r14, on the challenger's own recommendation.

| Id | Severity | Finding | Change in r14 |
|---|---|---|---|
| C11-01 | blocking | A repeat `seal` stopped once the session was `bound`, so a session whose meta file was unreadable could never gain a known parent, while the remedy line told the user to repeat the `seal` | A repeat `seal` writes when the stored evidence is not complete and the new reading is; "complete" is defined once (CR-1, AC-1.6) |
| C11-02 | warning | "Nested, or not a top-level session" read as making a `bound` direct subagent `lineage_unknown` | Reworded in CR-4 and CR-7 |
| C11-03 | suggestion | A transcript holding another `sessionId` fails the root check | Stated as fail-safe, with its remedy (CR-1) |

Checks that held: every datum `bound`, the parent and known lineage read is stored; a repeat
`seal` cannot import another session's evidence; the root check separates the two transcript
kinds; the round 9 and round 10 attack sequences are each stopped by a named sentence;
`same_lineage` refuses and allows as intended; no leftover of the removed mechanisms.

One addition beyond the challenger's fix: a repeat `seal` also writes nothing when its own
reading is not complete, so stored evidence cannot get worse.

Blocking objections by round: 6, 4, 3, 5, 2, 1, 1, 0, 4, 2, 1.

## 18. High-level review before building, and its disposition

One pass by an oracle on the Fable model (`dsp_9ff30fd38235ad63`), asked to step back and not to
repeat line-level review. Verdict PROCEED_WITH_CHANGES: 2 blocking, 7 warning, 2 suggestion. It
found the identity model used consistently in CR-2, CR-3, CR-4, CR-7 and CR-8, and the first
slice well chosen. H-02, H-07 and H-11 concern the plan only and are applied there.

| Id | Severity | Finding | Change in r16 |
|---|---|---|---|
| H-01 | blocking | The first implementer `open`'s tree was never examined, and an empty one was refused | Empty allowed at `open`; `preexisting_code` gap for a non-empty start (CR-1, §4, AC-1.7; OD-CR17) |
| H-03 | warning | Stored evidence had no version stamp; the root check fails open if the transcript shape changes; unread and absent records looked alike | `evidence_version`, `transcript_versions`, `transcript_agent_match`, null counts, `collector_version_unverified` (CR-1) |
| H-04 | warning | "`open` after the dispatch is equally valid" was false for an implementer | Restated per role (CR-1) |
| H-05 | warning | A verifier `open` made before CR-7 is built would leave no exposure entry | The `open` entry is itself a source (CR-7) |
| H-06 | warning | `seal <key> --segment` did not name one `open` | `seal` names record, role, key and segment (CR-1, AC-1.2) |
| H-08 | warning | `legacy_claim_unassessed` read as information while the same claim was refused | The refusal stands; the code replaces `no_assessment` (CR-8) |
| H-09 | warning | A claim citing a `clean_room` run without asserting independence passed silently | Finding `cleanroom_label_not_claimed` (CR-8; OD-CR18) |
| H-10 | suggestion | The control review, CR-5 and CR-9 are heavy for the present need | Deferred with triggers (OD-CR19) |

Also from the review: the waiver and `sealed_tree` now name the first `seal` entry of the latest
sealed segment, since a repeat `seal` appends a later entry.

Checked by me before applying: dispatch records carry an explicit `kind` field (229 `mint`, 203
`join`, none without); the gate-count assertion is a total of 31 at
`tests/test_parity_gate_ladder.py:186`; one test sets an independence key
(`tests/test_parity_wp22_provenance.py:785`).

## 19. First slice built: what the build and its review changed

The first slice (FR-1 in part, FR-10, and the claim refusal of FR-8) was built on branch
`feat/clean-room-evidence-slice1`, then reviewed by two reviewers with different lenses (spec
adherence: NEEDS_WORK, no critical; failure modes: FAIL, one critical). All findings were fixed.

- **Hole closed.** A confound that asserts independence without a `reference_parity` block was
  skipped before the check. It is now refused at each such exit, with no parity store access.
- **`registered` is per claim:** the campaign's stored `claim_sha256` equals this claim file's sha256.
- **Readings where this spec was loose, now fixed in code:**
  - a repeat `open` with the same identity and different stated inputs is refused
    `CLEANROOM_OPEN_CONFLICT` (identical inputs stay idempotent);
  - a transcript with no version also gets `collector_version_unverified`;
  - the dispatch-records file is looked for first where the command is run (CR-1);
  - refusals the spec did not name have codes `open_not_found`, `transcript_invalid`,
    `refs_snapshot_missing`, `segment_out_of_order`, `prompt_author_missing`, `record_not_found`;
  - `prompt_author` may be a person or a session;
  - the refs snapshot records every ref and every reflog entry, not only tips, so history that
    predates the snapshot is never listed as new; snapshot objects since pruned are skipped.
- **End to end on a real dispatch (n = 1, Claude Code 2.1.341):** `open` before the dispatch on an
  empty starting tree; the hook's `prompt_sha256` equalled the registered prompt file's sha256;
  after `seal` the session was `bound` with complete evidence, a known top-level parent and one
  commit. The first `seal` read no dispatch records because the scratch repository was not the
  dispatching project; a repeat `seal` naming the file filled the evidence. That is why the
  lookup order changed.
- **Not done in this slice:** the WP24 marker check is a no-op (WP24 is unbuilt), so AC-1.9's
  marked-worktree case has no failing test.

## Revision log

- r0 (2026-12-09): first draft from brainstorm `588a4b48` and a read of epic §5 at revision 11.
- r1 (2026-12-09): round 1. Challenger `dsp_b1f854c1cccd55d1` raised C1-01 to C1-24 (6 blocking);
  defender `dsp_7b0212d6f8714e1d` conceded 16 and partly conceded 8. Applied: unconditional refusal
  without assessment (C1-01, R5); refusal when `port_provenance` is absent and one predicate (C1-02);
  `cleanroom_record_id` and `required_axes` default (C1-03); `registered` vs `bound` (C1-04); verifier
  store in the deny policy (C1-05); paired control review (C1-06); reviewer does not read upstream
  (C1-07); scan in the axis rule (C1-08); ledger order (C1-09, R6); reuse of `issue_clean_room` (C1-10);
  reviewer-authored rows (C1-11); segments and `same_lineage` (C1-12); transcript copy (C1-13);
  transitive exposure and residual channels (C1-14); alias-set identity (C1-15); exposed persons
  (C1-16); ledger conventions and head anchor (C1-17); scan timing, scope and floor (C1-18); held-out
  fold, upstream as unit, obfuscated class (C1-19); `read_for_spec`, model row, schema changes, scope
  exclusions (C1-20); PRTY-005 trigger and determinism (C1-21); A12-A15 (C1-22); CR-6 dependency and
  partial builds (C1-23); WP25 audit contract and namespace (C1-24).
  One departure from the defender on C1-05: an unprotected verifier store caps the isolation axis at
  `L1` and does not void the similarity axis, because the similarity scan runs outside the session.
- r2 (2026-12-09): round 2. Challenger `dsp_eb9b694b20225c10` confirmed the round 1 changes and raised
  C2-01 to C2-12 (4 blocking); defender `dsp_b1668c8122a988e9` conceded all, two in part. Applied:
  "unconditionally" removed, `no_evidence` floor and R7 wording (C2-01); `implementation_scope`,
  recompute and staleness (C2-02); opener values are statements, lineage from collectors, spec sha
  checked against the transcript (C2-03, R8, A16); control review in a separate session with rotating
  templates and a stated limit (C2-04); readable store makes similarity `not_evaluated`, reversing the
  r1 departure (C2-05); axis-to-gate table (C2-06); `L1` is never `verified` (C2-07); `exposure_kind`
  and the `read_for_spec` join (C2-08); exposure `pair_key`, single-ledger assumption, clock check
  demoted (C2-09, A17); `spec_derived_use`, obligations printed, owner of the idea-or-expression call
  named (C2-10); `project_root` threading and fail-closed store (C2-11); NCs moved, fingerprint run
  records exposure (C2-12). New owner items OD-CR9 to OD-CR11.
- r3 (2026-12-09): round 3. Challenger `dsp_45e3bf847200b6dd` raised C3-01 to C3-10 (3 blocking);
  defender `dsp_c52f30e9dd1a5873` conceded all. Applied: `scope_head_entry_id` replaces the global head
  in the hashed content, so an assessment is no longer stale by construction (C3-01); run coverage by
  ancestor commit and untouched implementation paths, using the run's `git_hash` and `git_dirty`
  (C3-02, A19 verified); one rule replaces the `no_evidence` floor: isolation `verified` or
  person-waived at every stage (C3-03, OD-CR9); commit trailers dropped as collectors and `bound`
  possible before WP25 (C3-04); exposure defined by what a session receives, with the released spec
  as the sanctioned channel and a role-combination rule (C3-05); `upstream` on `open` and
  policy-before-write order (C3-06); claim check on the `spec_review` gate row (C3-07);
  `min_level_unset` at any stage (C3-08); `seal.commits[]` derived from a refs snapshot (C3-09);
  owner-decision cleanup, A15 order, R5 list (C3-10).
- r4 (2026-12-09): round 4. Challenger `dsp_6a143dcb982a7c44` confirmed the single isolation rule is
  stated consistently and raised C4-01 to C4-10 (5 blocking), all in mechanisms added in r3. Defender
  `dsp_459ec5be72da9660` conceded all (two in part) and was asked to prefer removing mechanism.
  Sections CR-1, CR-2, CR-7, CR-8, 6 and 7 were rewritten whole. Applied: one waiver mechanism
  (`cleanroom_waiver`, bound to the latest seal and the full reason set, with a table of what is
  waivable) replaces per-axis waiver wording (C4-01); R9 `no_inputs` so no axis is `verified` on an
  empty record (C4-02); `derived` exposure and `exposure_kind` deleted, with a prompt scan as the one
  added control (C4-03, C4-04); coverage by content equality of the tree under `[implementation] paths`
  replaces commit ancestry, `covered_commits` and repo identity (C4-05, C4-06, A20 probed, A21);
  gate stages removed from the hashed content and the claim check no longer re-runs `assess` (C4-07);
  `min_clean_room_level` removed (C4-08); CR-2 split into a state rule built with CR-8 and a consumer
  built later (C4-09); AC renumbering and AC-8.3 wording (C4-10).
  One departure from the defender: a workspace-scan match is waivable by name (OD-CR14) instead of
  never waivable with a token floor, because an identical licence text would otherwise end a record.
- r5 (2026-12-09): round 5. Challenger `dsp_80335600869484c2` raised C5-01 to C5-18 (2 blocking, 15
  warning, 1 suggestion). No defender round was run and the review was stopped here. Applied without
  re-review: level achieved is the lowest of the audit value and every cap, and audit findings,
  `symlink_out` and `post_seal_activity` have reason codes and waiver-table entries (C5-01); the audit
  must cover every implementer segment (`audit_incomplete`), and a changed licence policy file or a
  newer audit record makes the assessment stale (C5-02). Also: `level_overclaimed` stated in the
  pre-WP24 paragraph (C5-03); the `scan_match` NC corrected (C5-05); a dangling finding name fixed
  (C5-11, first half). Everything else is listed in section 10.
- r6 (2026-12-10): the 14 open round-5 items resolved in the text (section 10), without owner input
  on the design choices, each of which follows the recommendation recorded there. New: release
  adjudication, the reason registry, `CLEANROOM_SELF_REGISTRATION`, `CLEANROOM_SPEC_UNRELEASED`,
  `CLEANROOM_PROMPT_FLAGGED`, `scan-prompt`, `prompt_author`, `upstreams[]`, the upstream alias file,
  `paths_mismatch`, `module_not_on_record`, the three-form independence line, A22, AC-1.8, AC-1.9,
  AC-4.6, AC-4.7, AC-8.7 to AC-8.9. A18 read: the stage loader drops non-G gate names today.
- r7 (2026-12-10): round 6, targeted at r5 and r6. Challenger `dsp_ff32b5221f43ccb9` raised C6-01 to
  C6-15 (1 blocking, 12 warning, 2 suggestion); defender `dsp_ef3ea01368359378` conceded all (4 in
  part). All applied as in section 11. Owner decisions OD-CR2, 4, 5, 6, 9, 10, 12, 13 and 14 confirmed
  as recommended on 2026-12-10 (section 7). One departure from the defender on C6-07: its sentence
  that a self-registered session is "`registered`, not `bound`, and capped at `L1`" was left out,
  because nothing in CR-1 makes that true; the evasion is stated as a residual only. New assumptions
  A23 and A24, both unverified.
- r8 (2026-12-10): round 7, targeted at r7. Challenger `dsp_4ce52e20dfc1742b` raised C7-01 to C7-12
  (1 blocking, 9 warning, 2 suggestion); defender `dsp_c3f5e5bc97d7ae45` conceded all (3 in part).
  All applied as in section 12. Removed: `scan-prompt --release`, content-hash flag ids, the
  `code_like` and `control_missed` reasons, and the fingerprint run without a record. A23 and A24
  narrowed; both stay unverified.
- r9 (2026-12-10): round 8, targeted at r8. Challenger `dsp_93851762f2f77304` returned CONVERGED with
  C8-01 to C8-05 (0 blocking, 2 warning, 3 suggestion). All five applied by direct edit as in section
  13, with no defender round, on the challenger's own recommendation. The review ends here.
- r10 (2026-12-10): A23 verified by reading `parity/judgement.py`, with one correction applied: a
  judgement can be superseded but never voided, so "superseded or voided" is now "superseded", and a
  withdrawal is a superseding judgement. The claim check also verifies the judgement chain, which is
  separate from the parity ledger. A24 stays unverified (WP25 is unbuilt). Reviewed in round 9.
- r11 (2026-12-10): probes AC-1.6, AC-1.8 and AC-4.6 run and folded in (section 14). A10, A14 and
  A16 carry their results. Changed: `same_lineage` no longer treats an equal `session_id` as shared
  lineage; actor identity is (`session_id`, `dispatch_id`); the self-registration id check is
  top-level only; `bound` is corroboration at `L1`; collector files are deny-policy roots; the spec
  an implementer had is identified by a `spec_sha256:` marker in the prompt. Claim count recorded
  under OD-CR10. Reviewed in round 9.
- r12 (2026-12-10): round 9, targeted at r9, r10 and r11. Challenger `dsp_e68fdc5d60759eb7` raised
  C9-01 to C9-11 (4 blocking, 6 warning, 1 suggestion), all blocking ones in r11's actor identity.
  Defender `dsp_9691e50831c1c30d` conceded ten (seven in part). All applied as in section 15:
  actor references are pairs; a subagent's parent is corroborated only at spawn depth 1;
  `collector_evidence` at `seal`; `bound` by full pair; `lineage_unknown` on the spec-review axis;
  audit coverage by pair; one marker line; `(corroborated)` label; withdrawal rules in §4. New
  assumptions A25 (verified in part) and A26 (verified). Its CR-1 identity rules were reviewed in
  round 10; the rest of r12 was not.
- r13 (2026-12-10): round 10, targeted at r12's identity rules. Challenger `dsp_62e87e4ca342918f`
  raised C10-01 to C10-11 (2 blocking, 8 warning, 1 suggestion); defender `dsp_e13dfd303f62a622`
  conceded all (five in part). Applied as in section 16. Removed: `parent_session_id` and
  `parent_dispatch_id` on `open`, the parent-chain walk, the `parent_misreported` reason, and the
  level condition on the `(corroborated)` label. Added: `collector_evidence` for every role, the
  root check, repeat `seal`, `fingerprint --session-key`, remedy lines. A25 now verified for the
  nested case (one sample); new A27 and A28. Its identity rules were checked in round 11.
- r14 (2026-12-10): round 11, a short check of r13's identity rules. Challenger
  `dsp_a01a2dafb82b25bb` raised C11-01 to C11-03 (1 blocking, 1 warning, 1 suggestion); applied by
  direct edit as in section 17. "Complete evidence" defined; a repeat `seal` fills evidence that
  is not complete. Not reviewed; the owner chose on 2026-12-10 to stop review rounds here and
  confirmed OD-CR15 and OD-CR16.
- r15 (2026-12-10): reformatted to praxia spec template v1 so that `praxia spec lint` and the
  review page read it. Added `## Goal`, `## Non-goals`, `## Functional requirements` (FR-1 to
  FR-10, one per work package), `## Acceptance`, `## Prior art` and `## Risks`. Moved, without
  changing their content: the out-of-scope list (from section 2), the assumptions table (from
  section 3, now five columns), the owner decisions (from section 7, now D1 to D11) and the
  pre-mortem (from section 8). No rule, reason code or acceptance criterion changed.
- r16 (2026-12-10): one high-level review pass before building (section 18) and three owner
  decisions (OD-CR17 to OD-CR19). New: the `preexisting_code` gap, an empty starting tree at
  `open`, version and agent-match fields in `collector_evidence`, `seal` naming one `open`, the
  `cleanroom_label_not_claimed` finding, and a Deferred table. Not reviewed.
- r17 (2026-12-10): notes from building and reviewing the first slice (section 19). No owner
  decision changed.
