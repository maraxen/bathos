# Clean-Room Levels and the Metric-Choice Ledger (WP15)

Reference for clean-room independence claims (`L1`, `L2-hook`, `L2-os`, `L3`, `[port_provenance]`) and the metric-choice ledger (`bth parity metrics`, `WP15`) (Spec 261123 §3.12, §5).

## Clean-Room Levels & What Each Proves

**Parity proves behaviour, never independence.** Clean-room declarations keep verifier-only fields (`verifier_sessions`, `live_reference`, `[[component]].reference_seam`) in a separate TOML referenced by `verifier_only_toml_sha256` (`bth parity declare --verifier-toml ... --require-verifier-toml`), keep `spec_sha256` append-only, and forbid `read_upstream_source = true` or upstream file/line citations in clean-room source. Non-clean-room port scripts declare `[port_provenance]` (not `[provenance]`).

Register sessions around implementation with `bth cleanroom session open --record <R> --role <ROLE> ...` (before changes) and `bth cleanroom session seal <key> --record <R> --role <ROLE> --segment <N> --transcript <path>`. `CLEAN_ROOM_LEVELS` accepts `{"L1", "L2-hook", "L2-os"}` as pre-implementation claimed levels; `L3` trace-audit (`bth cleanroom audit <record>` / MCP `cleanroom_audit`, plus `bth cleanroom spec-scan` / MCP `cleanroom_spec_scan`) is **now implemented by WP25 (`#254`)** and appends `+ L3` to `display_level` (`"<level_achieved> + L3"`) when its audit verifies (checked by `bth parity audit`, WP29b).

| Level | Mechanism | What it proves | What it does NOT prove |
|---|---|---|---|
| **L1** (declared) | Pre-registered spec (`spec_sha256`), `spec_author != implementer`, declared sessions, self-reported read log | A commitment and spec existed before implementation, and what context the implementer was given | That the implementer did not read upstream |
| **L2-hook** (hook-enforced) | PreToolUse policy hook latched in `enforce` mode, a denied probe read, and a logged hook decision between `session open` and `session seal` for every tool call in the collected transcripts | The hook ran on each of those calls under the declared policy. Denied calls are listed | Reads by executed scripts or child processes; unlisted mirrors/copies; calls or sessions that no transcript holds; human copy-paste; memorisation |
| **L2-os** (top pre-exec enforced level) | `L2-hook` + OS-level read denial (e.g. sandbox bubblewrap) across the session and all child processes, verified by an **invisible canary** (`ENOENT` / empty dir); optional network egress denial probe | Everything in `L2-hook`, plus the session and its child processes could not read denied roots or package caches (and could not fetch upstream if egress was restricted and probed) | That no read was attempted (OS denial looks like absence and leaves no error, S19); unprobed child-process network fetches; unlisted mirrors; undeclared sessions; human copy-paste; memorisation |
| **L3** *(WP25 `#254`, implemented)* | `bth cleanroom audit <record> --spec <spec> --upstream-checkout <dir>` (and `bth cleanroom spec-scan`) across commit trailers, dispatch records, archived transcripts and the deny log (`--require-l3`). Base commit, paths and policy come from the ledger and declaration | No violation was found in the records the audit was given. Missing evidence withholds it | That the author was independent; that transcripts are complete; who authored a commit; that the deny log was not edited (it is not tamper-evident); memorisation |

- The report always states the **achieved** level (highest level whose evidence verifies), never merely the claimed level.

## Metric-Choice Ledger (`WP15`)

The metric-choice ledger is a hash-chained append-only record under `<store>/metric_ledger` (built on `bathos.parity.ledger`):

- **Derived, never typed:** `bth parity register` automatically appends one `metric_choice` entry per `[[use]]` (context, `parity_kind`, `metric.id` + impl sha, threshold/basis, `judgement_id`, `record_id`, evidence run IDs, and `precedent`). No CLI or MCP command creates entries without a backing registered record (`bth parity metrics verify` detects orphans or chain breaks).
- **Outcome updates:** Superseding `metric_outcome` entries fold `discriminated` (from G23 negative controls), `amended` (with reason), and `judged_wrong` (with `judgement_id`) onto each choice.
- **Precedents & G18:** Seed precedents (`seed_bland_altman_1986`, `seed_lin_ccc_1989`) and derived entries are guidance, never rules. G18 requires every `[[use]]` to either cite a `precedent.followed` or state a `departure_reason`.
- **CLI queries:**
  - `bth parity metrics list [--record-id R] [--by-kind K] [--overturned]`
  - `bth parity metrics by-output <output_type> [--purpose P] [--same-purpose P] [--by-kind K]`
  - `bth parity metrics by-tool <tool> [--by-kind K]`
  - `bth parity metrics precedents [--output-type T] [--same-purpose P] [--by-kind K] [--metric-id M]`
  - `bth parity metrics verify` — verify hash chain and detect orphan entries
  - `bth parity metrics graduation-report` — emit OD16 proposals (proposes only; never writes corpus cards)
- **OD16 graduation bar:** A precedent can be proposed for a design corpus card (`agent_assets/corpus/design/`, info severity) only when **3+ independent records** from **>= 2 distinct tools** (distinct sessions and datasets) used the metric for the same judged purpose, every one caught a planted defect (`discriminated`), and none was `amended` or `judged_wrong`.

## Independent Subagent Review Protocol (#4142)

Before citing, publishing, or accepting a parity record as clean evidence (confirmatory records, pre-publication / paper records, claim-backing records, amended records, or any record with custom metrics, tolerated discrepancies, or clean-room claims), run an **independent read-only subagent review** separate from the session or worker that implemented the port, authored the declaration, or ran the grader.

### 1. When Independent Subagent Review Is Required

- **Required:** Confirmatory records intended for claims or publication; amended records (`amended` / `amend` judgement); records introducing `[[use]].metric` custom metric callables, `[[discrepancy]]` entries, `[[attribution]]` arms, or clean-room `L1`–`L3` claims.
- **Recommended:** Non-trivial exploratory records before locking declarations or sharing interim summaries.
- **Not a substitute for deterministic gates:** Subagent review complements `bth parity validate`, `bth parity grade --verify`, and `bth parity audit`; it never overrides a failing automated G-code or P-code check.

### 2. Strict Independence Criteria

A review counts as **independent** only when ALL of the following hold:

1. **Separate dispatch & context:** Invoke a fresh read-only subagent (`research` / audit role), never reusing the conversation or worker that wrote the port, built the declaration, or prepared the advocacy summary. (Where `dispatch_id` and `session_id` are recorded on judgements/clean-room events, verify distinct `session_id` and distinct author attribution. PF5 `_same_session_distinct_dispatch` catches same-session distinct-dispatch triggers on alias-map review.)
2. **Read-only sandbox:** The reviewer inspects files and runs read-only verification commands (`ruff`, `ty`, `pytest`, `bth parity audit`, `bth parity grade --verify`) without modifying declarations, metrics, or evidence.
3. **Model tier:** Use an equal-or-stronger model tier than the authoring agent (never downgrade a complex parity/clean-room audit to a minimal/lite tier).
4. **Fresh audit on final SHA:** Every commit pushed after an initial review requires a delta-audit on the new final `HEAD` before acceptance.

### 3. Primary Artifacts Provided vs. Context Withheld (Blindness to Advocacy)

To prevent anchoring on the implementer's narrative:

- **Provide ONLY primary artifacts:**
  - The registered declaration (`decl.parity.bth.toml` and baseline declaration if amended).
  - The graded result JSON (`*.parity.result.json`) and built report (`*.parity.report.json` / `.md`), plus audit output (`bth parity audit --json`).
  - The underlying source diff / port files under review and raw test/witness outputs (graded `cells` in `*.parity.result.json`, catalog runs via `bth show`).
- **Withhold advocacy:** Do **not** pass the authoring agent's summary prose, justification narrative, desired verdict, or chat history persuading the reviewer that a failing/inconclusive signal is benign.

### 4. Reviewer Verification Checklist & Fail-Closed Verdict

The reviewer inspects the primary artifacts against these checks and emits **`VERDICT: CLEAR`** or **`VERDICT: BLOCKED`** with exact `file:line`, `cell_id`, and command citations:

1. **Badge & tier alignment:** Badge tokens (`T0`–`T3`, `clean`, `provisional`, `amended`) match the verified result and ledger chain (`bth parity audit` passes with `ok: true`; `bth parity grade --verify` replay succeeds).
2. **Scope & input honesty:** Declared `[parity.regime]`, `data_tier`, `input_class`, tolerances, and exclusions match what was actually executed; no silent clamping, cherry-picked exemplars, or unverified `owner_stated` loosening.
3. **Controls & metric integrity:** Negative controls discriminate expected failures; custom metrics/discrepancies match pre-registered expectations rather than post-hoc excuses.
4. **Dissent & unresolved items:** Any disagreement between reviewer findings and the report narrative is recorded verbatim (`BLOCKED` findings or dissenting notes are never averaged away or omitted).

### 5. Recording the Review Against the Record

- **Judgement-backed steps:** For alias-map review (`review_alias_map`), discrepancy resolution (`resolve_discrepancy`), or post-results amendment (`amend`), record the independent reviewer's `actor` (`kind = "agent"`, `name`, `session_id`, `dispatch_id`) via `bth judgement add` before `bth parity declare` / `bth parity amend` / `bth parity regrade`.
- **Audit & provenance retention:** Persist the reviewer's `CLEAR` / `BLOCKED` report and exact reviewed commit SHA alongside the record's verification artifacts, and re-run `bth parity audit` on the final report before citing any metric or badge.
