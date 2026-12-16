# Clean-Room Levels and the Metric-Choice Ledger (WP15)

Reference for clean-room independence claims (`L1`, `L2-hook`, `L2-os`, `L3`, `[port_provenance]`) and the metric-choice ledger (`bth parity metrics`, `WP15`) (Spec 261123 §3.12, §5).

## Clean-Room Levels & What Each Proves

**Parity proves behaviour, never independence.** Clean-room declarations keep verifier-only fields (`verifier_sessions`, `live_reference`, `[[component]].reference_seam`) in a separate TOML referenced by `verifier_only_toml_sha256` (`bth parity declare --verifier-toml ... --require-verifier-toml`), keep `spec_sha256` append-only, and forbid `read_upstream_source = true` or upstream file/line citations in clean-room source. Non-clean-room port scripts declare `[port_provenance]` (not `[provenance]`).

Register sessions around implementation with `bth cleanroom session open --record <R> --role <ROLE> ...` (before changes) and `bth cleanroom session seal <key> --record <R> --role <ROLE> --segment <N> --transcript <path>`. `CLEAN_ROOM_LEVELS` accepts `{"L1", "L2-hook", "L2-os"}` as pre-implementation claimed levels; `L3` trace-audit (`bth cleanroom audit <record>` / MCP `cleanroom_audit`, plus `bth cleanroom spec-scan` / MCP `cleanroom_spec_scan`) is **now implemented by WP25 (`#254`)** and appends `+ L3` to `display_level` (`"<level_achieved> + L3"`) when its audit verifies (checked by `bth parity audit`, WP29b).

| Level | Mechanism | What it proves | What it does NOT prove |
|---|---|---|---|
| **L1** (declared) | Pre-registered spec (`spec_sha256`), `spec_author != implementer`, declared sessions, self-reported read log | A commitment and spec existed before implementation, and what context the implementer was given | That the implementer did not read upstream |
| **L2-hook** (hook-enforced) | PreToolUse policy hook latched at session start in `enforce` mode + denied probe read in each session (`Read`, `Edit`, `Write`, `Grep`, `Glob`, `Bash`, `WebFetch`, `WebSearch`, MCP tools) | No tool-call argument or `Write`/`Edit` content in declared sessions matched the deny policy | Reads by executed scripts or child processes; unlisted mirrors/copies; undeclared sessions; human copy-paste; memorisation |
| **L2-os** (top pre-exec enforced level) | `L2-hook` + OS-level read denial (e.g. sandbox bubblewrap) across the session and all child processes, verified by an **invisible canary** (`ENOENT` / empty dir); optional network egress denial probe | Everything in `L2-hook`, plus the session and its child processes could not read denied roots or package caches (and could not fetch upstream if egress was restricted and probed) | That no read was attempted (OS denial looks like absence and leaves no error, S19); unprobed child-process network fetches; unlisted mirrors; undeclared sessions; human copy-paste; memorisation |
| **L3** *(WP25 `#254`, implemented)* | `bth cleanroom audit <record>` (and `bth cleanroom spec-scan`) across commit trailers, dispatch records, and archived transcripts, plus spec-leak and similarity scans (`--require-l3`) | Every commit on declared paths maps to a declared session or person judgement, and no collected session accessed upstream per archived transcripts | Non-committing reads in uncollected sessions; sessions on uncollected surfaces; memorisation |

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
