# Clean-Room Levels and the Metric-Choice Ledger (WP15)

Reference for clean-room independence claims (the L levels `L1`, `L2-hook`, `L2-os`, the transcript search, `[port_provenance]`) and the metric-choice ledger (`bth parity metrics`, `WP15`) (Spec 261123 §3.12, §5).

## Clean-Room Levels & What Each Proves

**Parity proves behaviour, never independence.** Clean-room declarations keep verifier-only fields (`verifier_sessions`, `live_reference`, `[[component]].reference_seam`) in a separate TOML referenced by `verifier_only_toml_sha256` (`bth parity declare --verifier-toml ... --require-verifier-toml`), keep `spec_sha256` append-only, and forbid `read_upstream_source = true` or upstream file/line citations in clean-room source. Non-clean-room port scripts declare `[port_provenance]` (not `[provenance]`).

Register sessions around implementation with `bth cleanroom session open --record <R> --role <ROLE> ...` (before changes) and `bth cleanroom session seal <key> --record <R> --role <ROLE> --segment <N> --transcript <path>`. `CLEAN_ROOM_LEVELS` accepts `{"L1", "L2-hook", "L2-os"}` as pre-implementation claimed levels. The **transcript search** (`bth cleanroom audit <record>` / MCP `cleanroom_audit`, plus `bth cleanroom spec-scan` / MCP `cleanroom_spec_scan`; read by `bth parity audit`) is separate from the L levels: it is not a level and does not raise one. It is reported in words after the level, for example `L1; transcript search clean (arguments of 6 of 6 tool calls searched)`, or `not clean` or `incomplete` with the reasons. The stored field is `l3`, and the option that requires a clean search is `--require-l3`.

| Level | Mechanism | What it proves | What it does NOT prove |
|---|---|---|---|
| **none** | No readable declaration, or one that names no specification | Nothing | Anything |
| **L1** (declared) | A declaration with `spec_sha256`; nothing else is checked | The record declares a specification (provenance.spec_sha256) | That the specification existed before the code, or what the implementer was given; that the implementer did not read upstream |
| **L2-hook** (hook-enforced) | PreToolUse policy hook latched in `enforce` mode, a denied probe read, and a logged hook decision between `session open` and `session seal` (by position in the log) for every tool call in the collected transcripts that ran, matched by `tool_use_id`; no `!` command by the user; no call that the API ran itself, `advisor` apart; no transcript type the reader does not know; nothing missing (below) | The hook ran on each of those calls under the declared policy. Denied calls are listed | That the policy covers the reference; reads by executed scripts or child processes; unlisted mirrors/copies; calls or sessions that no transcript holds; human copy-paste; memorisation |
| **L2-os** (claimable, **not awarded**) | OS-level read denial (`bth cleanroom policy exec`) with a canary check. `canary verify` tests a sandbox that it starts itself, not the session's, so the audit and `policy evidence` give at most `L2-hook` and say why | Nothing beyond `L2-hook` | That the session ran inside the sandbox |

A record without a declared specification (`provenance.spec_sha256`) has **no level**: `none`.

| Transcript search (not a level) | What it reads | What `clean` shows | What it does NOT show |
|---|---|---|---|
| `clean`, `not clean` or `incomplete` | `bth cleanroom audit <record> --spec <spec> --upstream-checkout <dir>` (and `bth cleanroom spec-scan`): commit trailers, dispatch records, archived transcripts and their attachments, and the deny log. Base commit, paths and policy come from the ledger and declaration | No violation was found in the records the search was given, and every hook decision between open and seal has its call there. `not clean` names what was found; `incomplete` names the missing evidence | That the author was independent; that transcripts are complete; who authored a commit; that the deny log was not edited (it is not tamper-evident); memorisation |

**Everything must be accounted for.** Each session in `provenance.implementer_sessions` needs an implementer `session open` with that id or key; each segment a seal and a transcript; each hook decision up to the session's last seal, and each denial anywhere, a call in a transcript; each tool result its call; each subagent its own transcript. A session with hook decisions under the record that was never opened counts too. Anything missing gives no L2, and the search is not clean.

**A shell command that the user runs with `!`** in any transcript passed to the audit is seen by no hook, so it takes L2. Its text is searched like a call; its output is not. Run `bth` commands for the record from a separate terminal.

**What the reader does not know.** It keeps one list of the record, content-block and attachment types it understands. A transcript with any other type gets no L2 and no clean search, and the type is named. A call that the API runs itself (`server_tool_use`) is seen by no hook: `advisor` is said beside the level, every other one takes L2, and a clean search when its input does not say what it reached. A session or subagent that a transcript names as its source or its child must be collected. `system` records are not checked by subtype, and a launch that names no id has nothing to collect. A call that is in neither the transcripts nor the hook log cannot be seen.

**Known limits.** No live Claude Code session has run the hook yet: it has only been fed JSON by hand, so try one live run before quoting L2. A merge commit after the first implementer open gives `UNMAPPED_COMMIT` even if the other branch touched no declared path; audit the sealed commit in its own worktree (`git worktree add`, then `--worktree`). Text that a person pasted into the conversation is not searched.

- The level given is the **achieved** one (highest level whose evidence verifies), never merely the claimed one. `bth cleanroom audit` gives it; `bth parity report` does not compute it and says so.
- A stored audit is not shown as current when it has an older format, or when HEAD of the audited worktree or the declared spec has changed since (`stale_reasons`).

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

- **Required:** Confirmatory records intended for claims or publication; amended records (`amended` / `amend` judgement); records introducing `[[use]].metric` custom metric callables, `[[discrepancy]]` entries, `[[attribution]]` arms, or clean-room claims.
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
