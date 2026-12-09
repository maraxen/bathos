---
title: 'Clean-room evidence completion: session binding, spec-review gate, similarity, licence policy, exposure ledger and independence consumption (delta on parity epic 261123 §5)'
description: 'Delta spec on the parity-evidence epic: binds bathos to WP23-25 for isolation and adds the evidence axes the epic leaves open, so a clean_room label cannot attest independence without evidence.'
status: draft
task_id: 261209_clean-room-isolation-evidence
date: '261209'
backlog_ids: ''
adversarial_review: 'round 1: challenger dsp_b1f854c1cccd55d1 (6 blocking), defender dsp_7b0212d6f8714e1d; round 2: challenger dsp_eb9b694b20225c10 (4 blocking), defender dsp_b1668c8122a988e9; round 3: challenger dsp_45e3bf847200b6dd (3 blocking), defender dsp_c52f30e9dd1a5873; r3 applies all concessions'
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

**Out of scope.**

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

## 3. Assumptions

| # | Assumption | Status |
|---|---|---|
| A1 | `GATE_FAMILIES` values may hold non-G gate names | verified, `parity/gate_ladder.py:35-56` |
| A2 | `same_actor`: shared `dispatch_id`, else shared `session_id`; persons by normalised name; agent ≠ person. An orchestrator with no `dispatch_id` and its dispatched child are different actors | verified, `parity/judgement.py:340-358` |
| A3 | `issue_clean_room` is an existing judgement step usable for release; `JUDGEMENT_STEPS` is not extended | verified, `parity/judgement.py:69-82`; epic line 3367 |
| A4 | The parity ledger is an append-only hash chain; `kind` is a free string; `append_entry` requires `kind`, `record_id`, `declaration_sha256`, `pair_key`, `payload`; `verify_chain` detects gaps and hash breaks but not a truncated tail | verified by the round-1 reviewers, `parity/ledger.py:319-359,481-492` |
| A5 | `permitted_use_basis` exists on `[[reference]]` only; `licence_sha256` exists on run-sidecar `[port_provenance]` only (`sidecar.py:508`, `validate.py:4340`), not on record `[provenance]` module entries | verified, `parity/schema.py:2241-2248` |
| A6 | Implementer projections and `implementer_view_sha256` exist | verified, `parity/provenance.py:139,178`, `parity/discrepancy.py:82` |
| A7 | WP23, WP24, WP25, WP29b, WP35b are unimplemented | verified for bathos and cisternal `src/` by grep on 2026-12-09; other branches **unverified** |
| A8 | Gate stages are `shadow`, `advisory`, `enforce` | verified, `parity/gate_ladder.py:28`, `parity/axes.py:49` |
| A9 | The Claude Code sandbox read-deny qualifies as the OS layer when the canary check passes | taken from epic §5.3 (S5, S19); not re-probed |
| A10 | A bathos command can read the running session's `session_id`, and `dispatch_id` or `agent_id`, on Claude Code | **unverified**; probe AC-1.6 blocks CR-1 |
| A11 | A token k-gram and AST-shape scan separates ported from independent code at a usable error rate | **unverified**; CR-5 is the experiment; cross-language may never calibrate |
| A12 | An implementer session cannot read the verifier store or write the ledger | **unverified**, and false at `L1`; true only where WP24's deny policy lists those roots and the canary passes (CR-3) |
| A13 | All roles run as the same OS user, so file permissions separate nothing | stated; this is why R4 relies on the deny policy, not on modes |
| A14 | A session cannot forge another session's ids in a collector record | **unverified**; binding (CR-1) rests on collectors the session does not write (deny log, dispatch records, archived transcripts) |
| A15 | The WP25 audit record will expose at least `level_achieved`, `l3`, `findings[]`, `session_ids[]` and its own sha256 | **unverified**, WP25 is unbuilt; the field names are to be fixed in WP25's own spec |
| A16 | An implementer transcript contains the spec text, or a marker from which the spec sha256 can be recomputed | **unverified**; a probe that blocks CR-4's `verified` state |
| A17 | One authoritative ledger on a filesystem with atomic link | verified as the ledger's own stated requirement, `parity/ledger.py:29,362-410` |
| A18 | A gate name absent from the project's mode-state can be treated as `shadow` | **unverified**; the mode-state resolution code was not read |
| A19 | A run record carries `git_hash` and `git_dirty`, taken from the checkout the executed script lives in; `bth run` does not require a clean tree, and `git_hash` may be `"unknown"` | verified by the round-3 defender, `git.py:66-78`, `checker.py:26,98-102` |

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
- **R5.** **Absence of evidence is not a gate verdict.** An independence claim is refused at every
  gate stage when any of these holds: there is no assessment; the assessment is stale; it does not
  cover the cited run (scope mismatch); the store is unreachable; or the isolation axis is neither
  `verified` nor waived by a person. Isolation is the one axis carved out of shadow-first, because it
  is what "clean room" means (OD-CR9). The other four axes are shadow-first: at `shadow` or `advisory`
  a `failed` or `not_evaluated` axis emits a finding and does not refuse.
- **R6.** Order is taken from ledger entry ids, never from clocks. `appended_at`, self-reported
  `started` and collector start times are informational. This assumes one authoritative ledger (A17);
  a ledger appended on two hosts breaks the hash chain and `assess` returns `failed`.
- **R7.** Independence is rendered as `independence: not evidenced` in every report, claim check output
  and finding unless every required axis is `verified` or `waived` and the level is met. No output
  uses the word "independent" on any other basis, at any gate stage.
- **R8.** A value supplied by the session that opens a record is a statement. It becomes evidence only
  when a collector the session does not write agrees with it.

**Axes and their gates.**

| Axis | PF6 gate | Stage-dependent consumers |
|---|---|---|
| `isolation` | `clean_room_hook` | none for the claim check: isolation is required at every stage (R5); the gate stage governs the hook itself (epic §5.3) |
| `spec_review` | `cleanroom_spec_review` | claim check; release refusals; implementer `open` before release |
| `similarity` | `cleanroom_similarity` | claim check |
| `licence` | `cleanroom_licence` | claim check; PRTY-005 severity; `licence_sha256` requirement; session `open` under a blocked `read_for_spec` |
| `exposure` | `cleanroom_exposure` | claim check; `CLEANROOM_EXPOSED` refusals |

`CLEANROOM_ACTOR_CONFLICT` extends the existing declaration check and is not gated. A gate name absent
from the project's mode-state is treated as `shadow` with finding `gate_unconfigured` (A18). If the
project opts `clean_room_hook` into `enforce` under OD5, nothing here changes.

## 5. Work packages

Each package lists acceptance criteria (AC) and negative cases (NC, required outcome in brackets).

**Ledger conventions for the new kinds** (`cleanroom_session`, `cleanroom_exposure`,
`cleanroom_spec_review`, `cleanroom_spec_release`, `cleanroom_scan`, `cleanroom_assessment`):
`declaration_sha256` is the sha256 of the record's current declaration and `pair_key` is the record's
pair key string, so entries index by record. Exposure entries are per upstream, not per record:
their `pair_key` is `"cleanroom:exposure:" + sha256(sorted alias set)`, their `record_id` is the causing
record or `cleanroom:exposure` for manual entries (with `declaration_sha256` of the empty string), and
`assess` finds them by alias-set intersection, not by record.

### CR-1 Session records (G3)

- Ledger kind `cleanroom_session`, events:
  - `open`: `record_id`, `role` (`spec_author` | `spec_reviewer` | `implementer` | `verifier`),
    `segment` (integer, first is 0), `surface`, `session_id`, `dispatch_id`, `agent_id`,
    `parent_session_id`, `model`, `opened_by` (actor), `prompt_sha256` (implementers),
    `deny_policy_sha256` (implementers), `spec_sha256` in force (implementers),
    `refs_snapshot_sha256` (implementers: heads, tags and reflog tips of the implementation repo),
    `upstream` (verifiers and spec authors: an alias; when omitted it is derived from the record's
    module entries, and with neither the `open` is refused, `record_has_no_modules`).
  - `seal`: `segment`, `transcript_sha256`, `retention` (`copied` | `referenced`), `commits[]`.
- **`seal.commits[]` is derived, not reported.** A verifier-side step computes it as
  `git rev-list --all --reflog` minus everything reachable from the refs snapshot taken at `open`. A
  caller-supplied list that differs is a `seal_commits_mismatch` finding and the derived list stands.
  The CR-2 object scan runs over the derived set. History rewritten outside the repo's reflog is a
  stated residual.
- `session_key` = sha256 of the canonical JSON of (`surface`, `session_id`, `dispatch_id`).
- **Who opens.** The dispatching session or a person, at dispatch time. An implementer does not open
  its own record.
- **Two states.**
  - `registered`: an `open` entry exists. This proves a statement was made, not who made it.
  - `bound`: registered **and** a collector the session does not write (WP24 deny log, praxia dispatch
    records, archived transcript) carries the same `session_id`, `dispatch_id` or `agent_id`. Commit
    trailers are written by the session being checked and are not a collector for this purpose.
    Praxia dispatch records exist today and count once the A14 probe passes, so a session can be
    `bound` before WP25.
  - `bound` feeds the parent and lineage checks. A level above `L1` still comes only from the WP25
    audit (CR-2). A `registered`-only session contributes `L1`, labelled `self-reported` (epic §5.2).
- **Opener-supplied fields are statements (R8).** For a `bound` session `parent_session_id` is taken
  from the collector's dispatch record; an opener value that differs is `failed`, reason
  `parent_misreported`. For a `registered`-only session, or a collector with no parent field, the
  opener's value is not evidence. An empty parent counts as a root only when a collector shows a root
  session. The `spec_sha256` in force is checked against the transcript at `assess` (CR-4).
- **Segments.** A resumed or compacted session keeps its `session_id`. It opens segment n+1 only after
  segment n is sealed. Commits or transcript bytes after the last seal with no new segment are a
  `post_seal_activity` finding.
- **Transcript retention.** For `implementer` sessions `seal` copies the transcript into the
  content-addressed parity store (the archive WP25 reads); other roles hash and reference (OD-CR6).
  A `referenced` implementer seal cannot exceed `L1`.
- **Role disjointness** uses `same_lineage(a, b)`: `same_actor(a, b)`, or equal `session_id` regardless
  of `dispatch_id`, or one is an ancestor of the other in the `parent_session_id` chain **and that
  ancestor holds a role on the record**. `same_actor` itself is unchanged (epic §10.2).
  - An orchestrator that holds no role on the record may be the parent of sessions in any role.
  - `spec_author` and `verifier` may share a lineage: both read upstream.
  - `spec_reviewer` and `implementer` must each be lineage-disjoint from every other role.
  - A session that is itself the spec author or a verifier cannot dispatch the reviewer or the
    implementer. A role-less session or a person must.
- Declarations keep string `implementer_sessions[]`. A string equal to a `session_key` is looked up;
  any other string is a legacy value and stays valid.

AC-1.1 `bth cleanroom session open --record R --role implementer ...` appends an `open` entry and prints the `session_key`.
AC-1.2 `bth cleanroom session seal <key> --segment N --transcript P` appends a `seal` entry; for implementers the transcript is copied and verified by sha256.
AC-1.3 `bth parity declare` reports `sessions_registered` and `sessions_bound` separately.
AC-1.4 A declaration with legacy free-string sessions validates unchanged; both flags false.
AC-1.5 MCP mirror for both commands.
AC-1.6 Probe (blocks the package): on Claude Code, a bathos command at session start obtains `session_id`, and `dispatch_id` or `agent_id` for a subagent. Where an id is not obtainable, that surface's sessions stay `registered`.
**NC:** two lineage-related sessions opened as `implementer` and `spec_reviewer` [refused, `CLEANROOM_ACTOR_CONFLICT`]; a role-less orchestrator dispatching spec author, reviewer and implementer [allowed]; a spec-author session dispatching its own reviewer [refused, `CLEANROOM_ACTOR_CONFLICT`]; a caller-supplied commit list that omits a commit found from the refs snapshot [`seal_commits_mismatch`, derived list used]; an `open` under a key no collector sees [`registered`, not `bound`, `L1`]; a collector shows an implementation-path edit by a session with no `open` [finding]; `seal` for an unknown key [refused]; a second `open` for the same key, role and segment [idempotent]; a `seal` whose transcript sha256 differs from a prior `seal` of that segment [refused, `CLEANROOM_SEAL_CONFLICT`]; segment 1 opened before segment 0 is sealed [refused]; a `bound` implementer whose opener gave an empty parent while the dispatch record shows one [`failed`, `parent_misreported`]. The `open`-before-release and exposed-lineage refusals are specified in CR-4 and CR-7, which CR-1 does not depend on.

### CR-2 Isolation axis: consuming WP23-25 (G1, G2)

- **Dependency.** The axis is `not_evaluated`, reason `audit_absent`, until WP24 and WP25 exist.
- **Input.** The WP25 audit record. Minimum fields this spec needs: `level_achieved`
  (`L1` | `L2-hook` | `L2-os`), `l3` (bool), `findings[]`, `session_ids[]`, and its sha256 (A15).
  No parallel audit record is created.
- **Derivation.** `level_claimed` is never an input. `level_claimed` above the level achieved is
  `failed`, reason `level_overclaimed`.
- **`L1` is not `verified`.** Epic §5.5: `L1` does not show the implementer did not read upstream. The
  axis is `verified` only at `L2-hook` or above with no finding. At `L1` it is `not_evaluated`, reason
  `level_l1`; a person may waive it.
- **Verifier store protection.** At `assess` the deny-policy blob is loaded from the parity store by
  `deny_policy_sha256` and its root list re-derived; a missing or mismatching blob is `failed`,
  `evidence_missing`. An implementer session whose policy does not list the verifier store, the
  verifier-only TOML directory and the parity store is capped at `L1`, finding
  `verifier_store_not_denied`. The similarity axis then becomes `not_evaluated`, reason
  `store_readable` (CR-5): a session that could read the fingerprint could shape its output to evade
  the scan.
- **Workspace content scan (a floor, not a proof).** Epic §5.5 lists copies outside the policy under
  "does not prove". A verifier session, from outside the worktree, compares file hashes against the
  fingerprint (CR-3):
  - when: at implementer `open`, at `seal`, and at `seal` also over every blob in
    `git rev-list --objects` for commits made in the session, so a committed-then-deleted copy is seen;
  - scope: tracked, untracked and ignored regular files, and submodules; symlinks are not followed, and
    a link resolving outside the worktree is a `symlink_out` finding;
  - match: raw sha256, or normalised sha256 (CR-3).
  A match is an isolation finding for that session at any level. Partial copies are left to CR-5. An
  uncommitted copy deleted before `seal` is not detectable; this is stated in the assessment.
- **Gates.** `clean_room_hook` stays the PF6 gate for the hook. This spec adds `cleanroom_spec_review`,
  `cleanroom_similarity`, `cleanroom_licence`, `cleanroom_exposure` to PF6. The epic's count in §7.7
  becomes 35 (OD-CR4).

AC-2.1 With a WP25 audit record, `bth cleanroom assess R` reports the isolation axis from it, with `level_claimed` beside it.
AC-2.2 `bth cleanroom scan-workspace --record R --session K` writes detail to the verifier store and a count-only `cleanroom_scan` ledger entry.
AC-2.3 Re-running the scan on an unchanged worktree and commit set gives the same result sha256.
**NC:** no audit record [`not_evaluated`, `audit_absent`]; claimed `L2-os`, achieved `L2-hook` [`failed`, `level_overclaimed`]; a byte-identical upstream file under another name [finding]; the same file with whitespace and comments changed [finding via normalised hash]; an upstream file committed then deleted in a later commit [finding from the object scan]; `scan-workspace` with cwd inside a marked worktree [refused]; an unreadable worktree file [scan `failed`, never skipped]; a symlink to a path outside the worktree [`symlink_out`]; a deny policy that omits the store root [isolation capped at `L1`, `verifier_store_not_denied`; similarity `not_evaluated`, `store_readable`]; audit level `L1` with no findings [`not_evaluated`, `level_l1`, never `verified`].

### CR-3 Upstream fingerprint, verifier-only (supports G1, G5)

`bth cleanroom fingerprint --upstream <checkout> --revision <rev>` writes `cleanroom_fingerprint.v1`:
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
- **Running it is exposure.** The command appends a `cleanroom_exposure` entry (`exposure_kind: read`,
  source `fingerprint_run`) for the actor that runs it (CR-7).
- **Protection (R4).** Deny-policy generation (WP24) adds the store root, the verifier-only TOML
  directory and the parity store as denied roots, and the WP24 canary check plants a canary under the
  store root. Writing a fingerprint needs no WP24; relying on its secrecy does.

AC-3.1 The command writes the fingerprint and prints its sha256 and the deciding config layer.
AC-3.2 Re-running on the same checkout and parameters verifies the stored entry and writes nothing.
AC-3.3 `project_implementer_view` output contains no fingerprint field (test over the full key set).
AC-3.5 A fingerprint run leaves one `read` exposure entry for its actor.
AC-3.4 Once WP24 exists: a generated deny policy lists the three roots; at `L2-os` the store canary is invisible in the session; at `L2-hook` a tool call naming the store is denied.
**NC:** no store configured [refused, names the four layers]; store inside a worktree that has `.bathos-cleanroom.toml` [refused]; store inside another project's data directory [refused]; checkout HEAD differs from `--revision` [refused]; a stored entry whose bytes do not match its key [`failed` on read, never reused].

### CR-4 Spec-review gate (G4)

A functional spec revision may reach an implementer only after a scan, an independent review with a
paired control, and a person's release.

1. **Machine scan.** WP25's spec leak scan over the spec and the redacted discrepancy view
   (`implementer_view_sha256`, epic §3.14.4), run verifier-side. Its output is hashed. Flagged element
   ids and counts may be relayed to the reviewer; upstream content may not.
2. **Independent review.** A `spec_reviewer` session (CR-1), lineage-disjoint from the spec author and
   every implementer, writes a `cleanroom_spec_review.v1` record.
   - **The reviewer does not read upstream.** A session whose lineage has a CR-7 entry for the upstream
     is refused as reviewer (`CLEANROOM_EXPOSED`). The review therefore judges the spec on its face plus
     the scan's flags. The assessment states: "reviewer did not compare against upstream".
   - **Element table, authored by the reviewer.** The scaffold is empty. Every equation, algorithm
     step, constant, data layout and interface in the spec is one row, classified `public_source`
     (citation with locator), `independent_derivation` (derivation present in the spec),
     `functional_requirement` (observable behaviour, no method), or `code_like` (reads as transcribed
     code structure, naming or ordering, or is flagged by the scan).
   - **Checklist.** C1 no code or pseudocode with code-level control flow; C2 no source identifiers,
     file names or line references; C3 every constant has a `public_source` or
     `independent_derivation` row; C4 no row is `code_like`; C5 every citation resolves and supports its
     row; C6 any row whose source the spec itself describes as restricted is flagged. The verdict on
     such material is CR-6's, not the reviewer's.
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
   - The control review records `control_spec_sha256` and `paired_with`. Missing any inserted item is
     `control_missed`.
   - The ledger refuses a release that names a `control_spec_sha256`.
   - **Limit, stated in every assessment:** the control measures detection of synthetic shapes by a
     reviewer of the same kind. A pass is not evidence that real transcription would be caught.
4. **Release.** A person's judgement with the existing step `issue_clean_room`, plus a ledger entry
   kind `cleanroom_spec_release` holding `spec_sha256`, scan output sha256, review sha256, control
   review sha256, the CR-6 `spec_derived_use` verdict with its matched `obligations` printed verbatim
   and labelled "not checked", and the judgement id. Assessment filters on the ledger entry, because
   the same step is also used for other clean-room issuance. Agents may propose; only a person
   releases, and that person owns the idea-or-expression call (§2). At `enforce`, release is refused
   when the `spec_derived_use` verdict is `blocked`, or `needs_basis` without a confirmed basis.

- A new `spec_sha256` entry needs its own scan, review pair and release.
- **Axis state.**
  - `verified`: every `spec_sha256` an implementer segment worked under has a release entry that
    precedes that segment's `open` in ledger order (R6), with a scan output that has no unadjudicated
    finding, a clean real review, and a paired control with every item found.
  - `not_evaluated`, reason `scan_absent`: the scan does not exist yet (WP25 unbuilt). At `shadow` a
    release may be recorded with `scan: not_evaluated`; at `enforce` it is refused.
  - `failed`: an implementer segment opened before the release; `control_missed`; an unwaived
    `code_like` row; or `spec_sha_mismatch` (below).
  - **Which spec the implementer had.** For a `copied` transcript, `assess` recomputes the sha256 of
    the spec text or marker seen in the transcript (A16) and compares it to the `open` entry's
    `spec_sha256`; a mismatch is `failed`, `spec_sha_mismatch`. For a `referenced` transcript the check
    is `not_evaluated`, `spec_sha_unverifiable`.
  - A collector start time earlier than the release is a finding (`collector_clock_skew`), never a
    verdict (R6).

AC-4.1 `bth cleanroom spec-review scaffold --record R --spec P` writes an empty element table and the checklist, and the paired control spec with its stored seed.
AC-4.2 `bth cleanroom spec-review validate` checks row classification, citation presence, reviewer lineage and exposure, and the control result.
AC-4.3 `bth cleanroom spec-release --record R --spec-sha S --judgement J` appends the release entry.
AC-4.4 `bth cleanroom assess` derives the axis from ledger entries and session records only.
AC-4.5 The template set has at least one template per C1-C3 and a test asserts it holds no identifier from any configured fingerprint.
**NC:** reviewer lineage shared with the spec author [`CLEANROOM_ACTOR_CONFLICT`]; reviewer with an exposure entry [`CLEANROOM_EXPOSED`]; release judgement by an agent [refused]; a constant row with no source [C3 fails]; control review misses an inserted item [`control_missed`, release refused]; a release naming the control spec's hash [refused]; implementer `open` entry preceding the release entry [axis `failed`]; spec bytes changed after release with no new `spec_sha256` [hash mismatch, `failed`]; a release naming a review of a different `spec_sha256` [refused]; release at `enforce` with no scan [refused]; the same `session_key` on the real and the control review [refused, `CLEANROOM_CONTROL_SHARED`]; transcript shows a spec whose sha256 differs from the `open` entry [`failed`, `spec_sha_mismatch`]; `spec_derived_use` blocked, gate at `enforce` [release refused].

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
- **Axis state.** `verified`: the calibrated scan flags nothing. `failed`: an unadjudicated flag.
  `waived`: a person's judgement accepts each flag. `not_evaluated`: uncalibrated, or reason
  `store_readable` when any implementer session has `verifier_store_not_denied` (CR-2).
- Detail is verifier-only; implementers see a count (OD7).

AC-5.1 Script and sidecar are committed before the run; the run record evaluates its outcome.
AC-5.2 With no threshold judgement for the language pair, `assess` reports `similarity: not_evaluated`, `uncalibrated`.
AC-5.3 With a threshold judgement, a flag above threshold yields `failed` until adjudicated.
**NC:** 29 upstreams in a class [descriptive only; `not_evaluated`]; a threshold judgement with no stated basis [refused]; a threshold chosen on the held-out fold [calibration void: sidecar records which fold was used]; a copied function with identifiers renamed, same language [flag]; a constant shared through a `public_source` row [not flagged]; pair list changed after the run [sidecar hash mismatch, calibration void].

### CR-6 Licence and use-contract policy (G6)

The policy is the owner's, recorded and applied by tool. It answers "does my stated policy permit
this", never "is this lawful".

- **Policy file** `.bth/cleanroom/licence_policy.toml`, hashed into each assessment. Rows map
  (`licence_or_contract_id`, `relationship`) to `allowed`, `needs_basis` or `blocked`, with owner-written
  `obligations`.
- **Relationships evaluated.**
  - The five provenance relationships, for each module entry.
  - `read_for_spec`: the act of reading upstream to write the spec or to verify. Evaluated on each
    CR-7 entry with `exposure_kind: read` of a `spec_author` or `verifier`. This is where a
    source-available licence, EULA or terms of service that restricts reading or reverse engineering
    is caught. An entry is joined to each module entry of the record whose upstream alias set
    intersects the entry's; the row key is (that module's licence or contract id, `read_for_spec`). No
    matching module: `needs_basis`, reason `no_module_match`. `derived` entries are not evaluated.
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
  `licence_sha256` is required for every relationship except `inspired` once `cleanroom_licence` is at
  `enforce`.
- **Axis state.** `verified`: every evaluated row is `allowed`, or `needs_basis` with a confirmed basis.
  `failed`: a `blocked` row (reason `relationship_blocked` or `access_blocked`), a missing basis, an
  unregistered contract id, or a missing `licence_sha256` at `enforce`.

AC-6.1 `bth cleanroom licence check --record R` prints one row per evaluated item: id, relationship, verdict, basis judgement id.
AC-6.2 The assessment records the policy file sha256.
AC-6.3 Output for this axis says "policy verdict"; a test asserts "compliant", "cleared" and "legal" appear nowhere in this package's output.
**NC:** no policy file [every row `needs_basis`]; a `blocked` module pair [`failed`, `relationship_blocked`]; `read_for_spec` blocked for the upstream's contract [`failed`, `access_blocked`]; basis judgement by an agent [not accepted]; a contract id absent from the registry [`failed`, `contract_unregistered`]; licence text sha256 changed at a new revision [`needs_basis` again]; implementer model with no row [`needs_basis`]; a parent's `derived` entry for an upstream whose `read_for_spec` is blocked [no `access_blocked`]; a `read` entry with no matching module [`needs_basis`, `no_module_match`]; an `open` refused for a blocked `read_for_spec` [ledger byte-identical before and after].

### CR-7 Exposure ledger (G7)

- Ledger kind `cleanroom_exposure`: `actor`, `upstream_identity`, `revision`, `source`,
  `exposure_kind` (`read`: the actor read upstream; `derived`: parent or consumer of a reader).
- **Upstream identity is an alias set**: normalised repository URLs (lowercase host; scheme, userinfo,
  `.git` suffix and trailing slash removed), PEP 503 normalised package names, mirrors from the
  verifier-generated deny policy, and owner-added aliases for forks and vendored names. Two identities
  match when their alias sets intersect. Exposure is per identity, not per revision. A fork nobody has
  listed is a stated residual.
- **Sources.**
  - Opening a `verifier` or `spec_author` session: a `read` entry for that session only. Its parent
    is not exposed by opening it.
  - A `bth cleanroom fingerprint` run: a `read` entry for its actor.
  - A WP25 derived read-log hit; a CR-2 scan finding; a manual entry by the owner.
  - `derived` entries are written for sessions recorded as receiving a spec revision whose scan has an
    unadjudicated finding or whose review has an unwaived `code_like` row.
- **The sanctioned channel.** A released spec revision (a `spec_sha256` with a release entry) and the
  redacted discrepancy view are what crosses the wall. Receiving them is not exposure. Verifier output
  is verifier-only (R4): an orchestrator receives counts. So a clean released spec exposes nobody, and
  a draft that leaks exposes whoever received it.
  - `fingerprint_store_readable` (CR-2) is recorded as a finding on this axis, not as an entry:
    readable is not read.
  - `spec_reviewer` is not a source: the reviewer does not read upstream (CR-4).
- **Lineage rule (conservative).** A session with an exposed session in its `parent_session_id` chain
  is exposed. A dispatched implementer therefore needs an orchestrating session with no exposure to
  that upstream. The session that read upstream cannot dispatch the implementer. The chain is taken
  from collectors only (R8, CR-1). A role-less orchestrator that only dispatched the spec author and
  received the released spec is not exposed and may dispatch the implementer.
- **Persons.** A person with an entry for the upstream who edits implementation paths (the WP25 item 2
  judgement) or authors an implementer prompt (`prompt_sha256`, `opened_by` in CR-1) makes the axis
  `failed` unless waived. The owner may be both the exposed person and the waiver actor; the waiver is
  allowed and the report shows `waiver_by_exposed_person: true` (OD-CR12).
- **Not tracked (residual, stated in every assessment).** Shared memory files, knowledge bases and
  always-loaded instruction files; model weights. Mitigation available to the owner: list project
  memory and knowledge paths in the WP24 deny policy.
- **Tamper evidence.** `verify_chain` catches a deleted middle entry. Each assessment's ledger entry
  payload stores the global `ledger_head_entry_id` and its hash (outside the assessment sha256, CR-8); a later head below a stored head is `failed`. A truncated tail
  with no later assessment is undetected; the write-deny on the parity store (R4) is the control.
- **Axis state.** `verified`: no implementer lineage or prompt author has a matching entry. `failed`:
  one does. `waived`: a person's judgement names the entry. `not_evaluated`, reason `lineage_unknown`:
  any implementer segment whose parent chain is not collector-corroborated, which includes every
  `registered`-only session. Such a record is never `verified` on this axis.

AC-7.1 `bth cleanroom exposure add|list`; an automatic `read` entry from `session open` for `verifier` and `spec_author`; `derived` entries for recipients of a flagged spec revision.
AC-7.2 Implementer `session open` checks the ledger over the lineage and `opened_by`.
AC-7.3 `assess` re-checks, so exposure recorded after `open` still fails the axis.
**NC:** implementer whose parent is a `verifier` or `spec_author` session for the same upstream [refused in `enforce`, `CLEANROOM_EXPOSED`]; implementer whose role-less parent also dispatched the spec author and received only the released spec [allowed]; a session that received a draft spec later flagged by the scan [`derived` entry; refused as implementer]; same upstream under a mirror URL or an owner-added alias [same identity]; an unrelated upstream [allowed]; implementer prompt authored by an exposed person, no waiver [`failed`]; the same with a waiver by that person [`waived`, `waiver_by_exposed_person: true`]; a `registered`-only implementer [`not_evaluated`, `lineage_unknown`]; a verifier that dispatches an implementer and registers it with an empty parent while the dispatch record shows the parent [`failed`, `parent_misreported`]; deleted middle ledger entry [`verify_chain` fails, `failed`]; ledger head below a stored head [`failed`].

### CR-8 Assessment record and consumption (G8)

- `bth cleanroom assess <record>` writes `cleanroom_assessment.v1`, keyed by `record_id`, to the parity
  store and the ledger.
  - Content: five axis states with reasons; level achieved and `l3`; input sha256s (audit record,
    session records, review pair and release, fingerprint, policy file, deny-policy blob); gate
    stages; `scope_head_entry_id`; `implementation_scope`; the fixed residual statement (memorisation,
    untracked channels, reviewer did not compare against upstream, control measures synthetic shapes,
    uncommitted-copy limit).
  - **`implementation_scope`**: `repo_identity` (alias set, CR-7 normalisation), `covered_commits[]`
    (the base commit plus the union of derived `seal.commits[]` over implementer segments),
    `covered_commits_sha256`, and `implementation_paths[]` with its sha256 (the record's declared
    implementation paths; sidecars, scripts and test harnesses lie outside them).
  - **`scope_head_entry_id`**: the highest ledger id among the record's `cleanroom_session`,
    `cleanroom_spec_review`, `cleanroom_spec_release` and `cleanroom_scan` entries, and
    `cleanroom_exposure` entries whose alias set intersects the record's module upstreams.
    `cleanroom_assessment` entries are excluded. The global ledger head and its hash are stored in the
    ledger entry payload for the tamper check (CR-7) and are not part of the assessment sha256.
  - **Determinism.** The assessment sha256 is over canonical JSON (sorted keys and lists) of exactly
    those fields. `appended_at`, the assessment id and dispatch ordering are excluded.
- **Report.** The provenance section shows the five states and the level achieved beside
  `level_claimed`. The implementer view shows states and counts.
- **Claims.**
  - The predicate at `claim.py:491-497` becomes one function `claims_independence(confound)` over
    `reference_parity.independent`, `reference_parity.clean_room`,
    `reference_parity.claims_independence`, `confound.independent` and `confound.clean_room`.
  - **Run-to-record mapping.** New optional field `cleanroom_record_id` on run-sidecar
    `[port_provenance]` and on each of its module entries. It is required when a claim citing the run
    asserts independence.
  - **Store access.** `_check_port_provenance_for_claim` gains a keyword argument
    `project_root: Path | None`, threaded from its call sites (`claim.py:1113, 2828, 3122`), and calls
    `resolve_parity_store(start_dir=project_root)` as `blast_radius.py:1439` does. It resolves only
    when `claims_independence` is true, so other claims are untouched.
  - **Refused at every gate stage (R5, OD-CR9):**
    - the cited run has no `port_provenance` (the early return at `claim.py:476-478`), no
      `cleanroom_record_id`, or one that does not resolve [`no_assessment`];
    - no assessment exists for the record [`no_assessment`];
    - the isolation axis is neither `verified` nor `waived` [`isolation_not_evidenced`]. A waiver is
      a person's judgement with its basis stated; the report then reads
      `isolation: waived, no audit evidence` when there is no audit record;
    - scope mismatch [`assessment_scope_mismatch`]. A run is covered when all of these hold: its
      `git_dirty` is false (else reason `run_dirty`); its `git_hash` is a 40-hex sha (else
      `run_sha_unknown`); some commit C in `covered_commits` is an ancestor of `git_hash`
      (`git merge-base --is-ancestor`); `git diff --name-status --no-renames C git_hash` touches no
      path in `implementation_paths`; the run's repo identity equals `repo_identity`; and the run's
      upstream alias set intersects the record's. If the repository is unreachable at check time the
      claim is refused, `assessment_scope_unverifiable`;
    - staleness [`assessment_stale`]: an entry of the kinds listed for `scope_head_entry_id` exists
      above it, or a read-only re-run of `assess` gives a different sha256;
    - `min_clean_room_level` is omitted [`min_level_unset`];
    - the store or ledger is unreachable, disabled, misconfigured or fails `verify_chain`
      [`cleanroom_store_unavailable`].
  - **The requirement** is declared in `[confounds.reference_parity]`: `min_clean_room_level` (no
    default) and `required_axes` (omitted means all five; `isolation` is always required and cannot be
    removed). At claim-check time, when the assessment's isolation state is not `waived`, a
    `min_clean_room_level` below `L2-hook` is rejected (`min_level_below_hook`, OD-CR11).
  - **Stage-gated, as axis verdicts:** for `spec_review`, `similarity`, `licence` and `exposure`, a
    required axis that is `failed` or `not_evaluated` refuses the claim when that axis's gate (§4
    table) is at `enforce`, and emits a finding at `shadow` or `advisory`. In both cases the output
    reads `independence: not evidenced` (R7).
  - **Existing claims.** `bth claim validate` applies the same checks to already-registered claims and
    reports `legacy_claim_unassessed`; the claim file is not rewritten (OD-CR10).
- **Before WP24 and WP25 exist.** Isolation is `not_evaluated` (`audit_absent`) for every record, so
  every independence claim is refused, unless a person waives isolation on that record. A waived
  claim still shows every axis that is not `verified`, and R7's wording applies. This is the intended
  behaviour during the build, not a gap.
- **Legacy.** A `clean_room` record with no assessment is shown as `L1 (legacy, declared)` per OD15.
- **PRTY-005** becomes `error` for `clean_room` records when `cleanroom_licence` reaches `enforce`.

AC-8.1 Same inputs give the same assessment sha256 across two runs and two hosts.
AC-8.2 The report shows achieved beside claimed and all five axis states.
AC-8.3 An independence claim passes when the assessment is current and in scope, every required axis is `verified` or `waived`, and the achieved level is at or above the stated minimum.
AC-8.6 Every output for a claim that does not meet AC-8.3 contains `independence: not evidenced` and does not contain the word "independent" elsewhere (test at each gate stage).
AC-8.4 MCP mirror of `assess`.
AC-8.5 `claims_independence` is the single predicate used by the existing loop and the new check (test over all five keys).
**NC:** independence claim over a run with no `port_provenance` [refused, any stage]; run with `port_provenance` but no `cleanroom_record_id` [refused, any stage]; `cleanroom_record_id` not in the store [refused]; legacy record, no assessment [refused, any stage]; no `min_clean_room_level` [refused, any stage, `min_level_unset`]; required axis `not_evaluated`, gate at `enforce` [refused]; the same at `shadow` with other axes evidenced [finding, not refused, `independence: not evidenced`]; isolation `not_evaluated`, every other axis `verified`, gates at `shadow` [refused, `isolation_not_evidenced`]; the same with a person's isolation waiver [passes the isolation rule; report shows `isolation: waived, no audit evidence`]; a sidecar-only commit after the last seal, clean tree [covered]; an implementation-path edit after the last seal [not covered, `post_seal_activity`]; a dirty run [refused, `run_dirty`]; a run with `git_hash = "unknown"` [refused, `run_sha_unknown`]; an exposure entry for an unrelated upstream after the assessment [not stale]; an unrelated ledger append [assessment sha256 unchanged]; run git sha outside `covered_commits` [refused, `assessment_scope_mismatch`]; a commit made after the last seal [`post_seal_activity`, not covered]; a new exposure entry for an intersecting upstream after `scope_head_entry_id` [refused, `assessment_stale`]; `cleanroom_record_id` naming a verified record of another repo [refused, `assessment_scope_mismatch`]; store unreachable [refused, `cleanroom_store_unavailable`]; `min_clean_room_level = "L1"` with isolation not waived [rejected, `min_level_below_hook`]; an already-registered independence claim with no assessment, on `claim validate` [`legacy_claim_unassessed`]; stored input sha256 no longer matches [`failed`, `evidence_missing`]; `required_axes` omitted [all five required].

### CR-9 Promotion

Each of the four new PF6 gates is promoted by the epic §7.7 procedure: at least 30 positive and 30
negative planted cases, 5 + 5 confirmed by the owner, a sidecar with `[outcomes]` committed before the
run, and the `cisternal shadow check` decision.

AC-9.1 One pre-registered promotion experiment per gate; its run record evaluates the outcome.
**NC:** 29 positives [refused, `insufficient_labels`]; 4 owner-confirmed negatives [refused].

## 6. Sequencing

| Order | Package | Depends on |
|---|---|---|
| 1 | CR-1 session records | WP22 (done); probe AC-1.6; OD-CR6 |
| 1 | CR-6 licence policy | WP22 (done) |
| 2 | CR-7 exposure ledger | CR-1 |
| 2 | CR-3 fingerprint (writing) | CR-7 (exposure entry for the runner) |
| 3 | CR-8 assessment and claim consumption | CR-1, CR-6, CR-7; OD-CR9 |
| 3 | CR-4 spec-review gate | CR-1, CR-6, CR-7; WP25 leak scan for step 1; A16 probe |
| 4 | CR-3 protection (AC-3.4) | WP24 |
| 4 | CR-2 isolation consumer and workspace scan | WP24, WP25, CR-3 |
| 4 | CR-5 similarity calibration | WP25 item 4, CR-3 |
| 5 | CR-9 promotion | each gate built |

After order 3, with nothing from the unbuilt epic packages, G8 is closed: an independence claim is
refused unless it has a current, in-scope assessment whose isolation axis is `verified` or waived by a
person. Until WP24 and WP25 exist no record can have isolation `verified`, so every independence claim
needs that waiver. The other four axes report findings until their gates are promoted (CR-9, which for
similarity may never happen, A11), and such a claim is rendered `independence: not evidenced` (R7).

## 7. Owner decisions requested

| Id | Decision | Recommendation |
|---|---|---|
| OD-CR2 | Whether the fingerprint may hold the upstream identifier set, given R4 | Yes; the spec scan needs it |
| OD-CR4 | Epic revision for the PF6 gate count (31 to 35) | Yes |
| OD-CR5 | The conservative lineage rule | Yes |
| OD-CR6 | Copy implementer transcripts into the parity store at `seal`; hash and reference for other roles (the OD14 question the epic defers to WP25) | Copy for implementers |
| OD-CR9 | Carve isolation out of shadow-first: an independence claim is refused at every gate stage unless it has a current, in-scope assessment with isolation `verified` or waived by a person (replaces OD-CR7) | Yes |
| OD-CR10 | `claim validate` reports already-registered independence claims with no assessment; no grandfathering | Yes |
| OD-CR11 | Reject `min_clean_room_level` below `L2-hook` when isolation is not waived | Yes |
| OD-CR12 | Allow the exposed person to waive their own exposure finding, shown as `waiver_by_exposed_person: true` | Yes; a single researcher has no one else to waive it |

(OD-CR1 is decided by CR-8: there is no default level. OD-CR7 is merged into OD-CR9. OD-CR8 is a note
for the WP25 spec, not an owner decision. OD-CR3 from r0 is withdrawn: the existing `issue_clean_room` step is reused.)

## 8. Pre-mortem carried from the brainstorm

| Failure | Countermeasure here |
|---|---|
| Gates stay in shadow; label keeps flowing | R5 and CR-8: isolation `verified` or person-waived at every stage, or no claim; R7 wording otherwise |
| Spec review becomes a rubber stamp | CR-4 control review in a separate session; person-only release; lineage disjointness; limit stated |
| Similarity never calibrated, read as passing | R1; CR-5 `not_evaluated` with reason |
| Implementer reaches upstream through an allowed channel | WP24 deny policy; CR-2 scan as a floor; residual stated |
| Fingerprint leaks into an implementer session | R4; CR-3 deny roots and canary; `verifier_store_not_denied` caps isolation at `L1` and sets similarity `not_evaluated` |
| Policy defaults read as legal clearance | CR-6 ships no verdicts; AC-6.3 wording test |
| Exposure keyed on strings, new session passes | R8: lineage from collectors only; `registered`-only is `lineage_unknown`, never `verified` |
| A run cites someone else's verified record | CR-8 `implementation_scope` and `assessment_scope_mismatch` |

## 9. What an assessment proves, and does not

It proves what each axis's inputs show and what epic §5.5 states for the level achieved.

It does not prove: independence in fact; absence of memorisation; that no copy was held and deleted
uncommitted; that no exposure passed through memory files, knowledge bases or a person's own recall;
that the spec is free of protected expression (the reviewer did not compare against upstream, and the
control measures synthetic shapes only); or
compliance with any licence, contract, patent or trade-secret obligation. The report never uses
"untainted", "compliant" or "cleared".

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
