---
title: 'Parity report: from a sentence to its evidence and code'
description: Extends the parity report UX standard (debt 4253) with an answer per use, an evidence chain a reader can follow by clicking, code blocks, and one sorted list of rules for agents.
status: draft
task_id: 261224_parity-report-evidence-links
date: '261224'
backlog_ids: '7336, 7376, 7437, 7439, 7440, 7444'
adversarial_review: ''
---
# Parity report: from a sentence to its evidence and code

## 1. Summary

A reader opens a parity report to decide whether to use a port. They should get an answer per use on
the first screen, and be able to click from any sentence to the reason, the run, the raw data and the
code behind it.

This spec **extends debt 4253**. It keeps that design's rules: the report JSON holds no layout, the
page is a pure projection of its inputs, the L0 to L3 layers, the `bth-*` anchors and the script policy.
Phase 1 is on main (PR 279). Phase 2, the explorer, is in review (PR 282).

It adds four things:

1. A **reader view**: an answer per use, then differences, what was not tested, and limits.
2. An **evidence pack**: one extra file that holds the linked material, bound to the report by hash.
3. A **trace panel**: the interaction that walks from a sentence to data and code.
4. **One list of rules** for agents, sorted into hard rule, reasoned default and free.

Built after 0.24.1. The report schema, verdict names and registered limits do not change.

**Decided by the owner, 24 December 2026:** the first screen of the mock works; the spec must cover how
things are linked and interactive for seeing the chain of evidence and related code; the parity report
comes first. Everything else here is a proposal.

**Not in this spec:** how evidence is designed up to the run of the original (the campaign's own spec),
grading, campaign reports, `bth view` in general, and the review pages.

Tags: **[V]** checked in code on main at `16a4cd76`, or in a real run's files. **[U]** not checked yet.

## 2. Where the links stop today

| From | What a reader gets | Gap |
|---|---|---|
| A difference | id, kind, reason, linked cells | The register can hold code `locations`, but the report leaves them out. [V] `report.py`, `_build_discrepancies_section` |
| A judgement | its id, and for a difference also who made it | The reason, alternatives and "wrong if" are never shown. [V] |
| An evidence run | id, status, outcome | No link to the command, script, commit or outputs. [V] The explorer adds `/runs/<id>`. |
| A cell | metric values | No way to see the values that differ. [V] |
| Code | nothing | No excerpt or link to a line. [V] |
| A sentence | nothing | Prose is not tied to evidence, so a number can be typed wrong. [V] |

Why code matters, from the mock's case: a port drops modified residues without notice. One line of its
reader explains it, because it keeps only lines that start with `ATOM`. The same file has a clear message
for missing atoms that users never see: an array conversion three lines earlier fails first. [V] No table
of numbers would have shown either.

## 3. The reader view

Sections, in order:

1. **Answer per use.** Use, status, one or two sentences, "Show the evidence".
2. **Where it differs, and what that means for you.** Silent differences first. Each has: consequence, seen
   on, cause and how the cause is known, whether the port warns, and whether the owner accepts it.
3. **What was not tested**, and **how far to trust this**.
4. **Limits fixed in advance**, with the distance to each limit. An author's published claim stays separate.
5. The existing L1 to L3 layers, unchanged, below.

**The status is computed, never written by an agent:**

| Status | When |
|---|---|
| Supported | Every required cell for the use passes |
| Supported in part | Required cells were not run or not covered; the rest pass |
| Not supported | A required cell fails |
| Inconclusive | A required cell is inconclusive or contested, and none fails |
| No limit set | The use was only described. Counts are shown instead, such as "0 of 7 files handled fully" |

"No limit set" differs from the mock, which said "Not supported" for a use that had no limit.

**The distance to a limit is always shown in natural units,** such as "two more wrong residues would have
missed it". There is no computed "narrow margin" label, because any cutoff for it would be arbitrary.

**The sentences are written by the agent, but the numbers are filled in.** A number in reader text is a
reference such as `{cell:a6d1.max_abs_diff|points}`. The renderer inserts the value and links it. A number
typed by hand is allowed and gets a visible "not linked" mark.

## 4. The evidence pack

### Three ways to carry the material

| Option | For | Against |
|---|---|---|
| A. Put it in the report JSON | One file | Changes the hashed body and the schema during the campaign |
| B. Look it up live in the explorer | No new file | Nothing works in a file sent to a reviewer |
| **C. A separate file bound by hash** | Report and default render stay byte-identical; works offline | One more file that can go missing or out of date |

**Proposed: C.** The explorer reads the same pack, so there is one source of links.

### Contents

`<record_id>.evidence.json`, schema `parity_evidence_pack.v1`. It names the record, the report's
`t2_sha256`, the audience (section 7), and a list of nodes. Every node has:

| Field | Meaning |
|---|---|
| `id`, `kind` | `answer`, `difference`, `judgement`, `cell`, `run`, `data` or `code` |
| `state` | `shown`, `withheld` (with a reason), or `not recorded` |
| `title`, `body` | What the reader sees |
| `source`, `sha256` | Where it came from, and the hash of the source bytes |
| `links` | Ids of other nodes. Backlinks are computed |

- **Data nodes hold the rows that matter to the claim,** for example the residues that differ, plus the
  path, hash and command to get the rest. Never whole arrays.
- **Existing records work.** Reader sentences live in the pack, not in the declaration. Without them the
  view still shows computed statuses.
- **The same inputs give the same bytes.**

### When the pack is missing, old or wrong

| Situation | What the reader sees |
|---|---|
| No pack | Today's report, with "Evidence pack not included" |
| `t2_sha256` does not match the report | No node is shown. "This evidence belongs to another version of the report" |
| A node's source no longer matches its hash | That node is shown as "changed since the report" without its body |
| A newer result exists for the record | The banner the explorer already uses for reports that are out of date |

`bth parity report render` without a pack stays byte-identical, so the readiness check, which re-renders
and compares the Markdown, is not affected. [V] `readiness.py:1088`

## 5. The trace panel

### The chain

Every answer and difference opens the same six steps:

**Sentence → Limit and reason → Checks → Run → Data → Code**

- A step that does not apply is left out. A step that should exist but was not recorded stays visible as
  "Not recorded". An empty reason is a finding, as in the mock.
- Each step shows a short body first, then the source and its hash.
- Every node lists what else rests on it: "Also used by: 2 answers". A reader who doubts a run can see
  everything that depends on it.

### Behaviour

| Topic | Rule |
|---|---|
| Opening | Click a sentence's link or a linked number. The panel opens at that step |
| Wide screen (900 px and up) | Panel beside the text. The sentence stays visible and marked |
| Narrow screen | The panel opens in place, under the sentence |
| Address | Each step has a stable `#bth-...` anchor. Back returns to the previous step; Escape closes and puts focus back on the link |
| Keyboard and screen reader | Everything works without a mouse. Nothing appears only on hover |
| No script | The chain is ordinary nested `<details>` and links, so everything stays readable |
| Print | Chains print as numbered notes at the end |
| Offline | No network needed. Outside links are marked as such |
| Copy | Commands and hashes are selectable text; no clipboard access is needed |

**Budget:** at most three clicks from a first-screen sentence to the data, and three to the code. A test
walks the chain and counts.

New anchor prefixes: `answer`, `data`, `code`. The rest exist. The script policy stays: one inline
script, fixed by hash. The larger script needs a new hash, which is computed at render time today. [V]

### The agent's view

An agent does not click. `bth parity report show` gains `--trace <node id>` and returns the same chain as
JSON, one step at a time or whole. The MCP tool gets the same option. Both read the pack, so person and
agent see the same evidence.

## 6. Code blocks

Four roles: **original**, **port**, **comparison** (the metric or harness) and **planted error**.

A code node holds the repository, commit, path, line range, the hash of the whole file, and the lines to
highlight. The excerpt keeps its real line numbers. When a difference cites both sides, original and port
stand next to each other on a wide screen and one after the other on a narrow one.

**Each block says how it is known to matter.** This is the most important label on it:

| State | Reader text | Requires |
|---|---|---|
| `not_checked` | "Nobody has checked that this code is responsible" | Nothing. The default when the mark is missing |
| `read` | "Found by reading the code" | An agent or person says so |
| `loaded` | "This file was loaded in the run" | Its hash is among the run's loaded modules |
| `tested` | "Changing this code changed the result" | A linked run or attribution arm that shows it |

`loaded` cannot be shown for every port. In the mock's case the run recorded 341 loaded modules, but the
port ran in its own process and none of its files is among them. [V] Such a port gets `read` at most, until
its worker records its modules.

**Links go to a commit, never to a branch.** A web link is built only for an `https` repository on a known
host. The page says "link not checked" unless the builder reached it.

**Copying code is limited.** The default is a link with file and lines. The excerpt is embedded only when:

- the licence is recorded and allows it, and the licence is shown with the block;
- the repository is public, or the person building the pack asked for private code;
- the secret check that judgements already use finds nothing.

Default length: 40 lines a block, to be tuned on real reports. Longer passages are cut, and say so.

## 7. Who may see what

For clean-room ports, showing the original to the implementer would spoil the evidence. Code is not the
only channel. File names, line ranges, library calls, parameter names and link addresses also tell
something, and so do early port results.

- **The pack is built per reader:** `verifier` or `implementer`. The implementer's pack **does not
  contain** the original's code nodes, their addresses or their titles. It says how many items were left out.
- **Hiding in the page is not enough,** because an agent reads the source.
- For a clean-room record, `--audience` must be given. There is no default.
- The implementer's pack goes through the existing leak check for differences, extended to all node text.
  [V] `check_redacted_discrepancy_leaks`
- **Export leaves the pack out unless asked,** and code excerpts need a second option. The export and
  import allowlists must name the new file (PR 282), or import refuses the bundle.
- Local paths go through the existing path display. Transcripts are never embedded.

No leak has happened. Three near misses in campaign material were found by audit before any hand-over.

## 8. What the agent records

**Use the discrepancy register; do not add a new record type.** It already has a reason, code locations,
evidence, and attribution arms for tested causes. Unknown fields are not refused on reading. [V] Three
optional fields are new:

| Field | Meaning |
|---|---|
| `consequence` | One sentence per use. "Unknown" is a valid value |
| `silent` | Whether the user gets a warning: `yes`, `no` or `not_recorded` |
| `locations[].basis` | The state from section 6 |

`locations[]` also gets `role`, `commit` and `lines`. The report JSON does not carry any of these; the pack
reads them from the register, whose hash the result already holds. [V]

**Acceptance belongs to the owner.** It is a judgement by a person, with a new step `accept_difference`.
The existing `resolve_discrepancy` step already means deciding whether something is a defect. [V] Until it
exists, the report says "Open". Whether bathos can tell a real person from an agent that writes
`kind = "person"` is not checked. [U]

### Messages

Every refusal and every skippable default prints four parts: what is missing, why it matters, the next
command, and whether it can be skipped. The same parts are fields in the JSON error. **A test runs each
printed command and checks that it clears the message.** Several messages in PR 291 failed this.

## 9. Rules for agents

Three kinds, defined so that other tools can adopt them:

| Kind | Behaviour | Condition |
|---|---|---|
| **Hard rule** | Refuses | Names a real fault it caught or would have caught |
| **Reasoned default** | Skippable with one sentence, which the report shows | Removed if most ports skip it |
| **Free** | The agent's choice. Shown, never blocks | |

A new required field must name the field it replaces, or the fault it catches.

This is the master list for both specs. It merges the campaign strategy's seven rules with the four in the
noisy-outputs draft. **The owner approves the final list.**

| # | Rule | Proposed kind | Real case |
|---|---|---|---|
| 1 | Every input and every declared metric has a visible outcome, including crashes, refusals and inputs left out | Hard | A refused input could still print PASSES (4330); a refusal could be dropped (4479) |
| 2 | A planted error was really run, and was detected | Hard | Controls that never ran were accepted (4440) |
| 3 | A sample's independent unit is the one used in the statistics | Hard | The field is required and never used (4477) |
| 4 | The implementer's view contains nothing from the original in a clean-room port | Hard | Near misses only. Open to challenge |
| 5 | Limits and deciding metrics are fixed before the port's results; later ones are marked and cannot rescue a verdict | Hard | None named. Open to challenge |
| 6 | The original and the port are pinned: code, weights, versions, settings | Hard | None named. Open to challenge |
| 7 | Reported numbers come from a recorded run whose raw outputs are kept | Hard | None named. Open to challenge |
| 8 | The planted error is close to the limit | Default | In the mock's case one error was far larger than its limit |
| 9 | The tested inputs cover the stated scope | Default | In the mock's case the scope starts at 6 residues; the shortest clean chain had 266 |
| 10 | Someone who did not do the work checks it | Default, shown when skipped | Audits found the most faults, but a refusal cannot produce a good audit |
| 11 | Each difference has a consequence for each use | Default | "Unknown" is allowed |
| 12 | A sample too small for its margin is called descriptive | Default | None named |
| 13 | Plots, breakdowns, extra measurements, wording | Free | |

**Fields to repair or remove:** `independent_unit` is required but never graded, `parity.strictness` is
validated and shown but never graded, and nothing in the parity code was found to read `secondary`. [V]

## 10. Delivery

| Step | Contents | Needs |
|---|---|---|
| 1 | Pack builder and checker; judgement, run, cell and difference nodes | 0.24.1, PR 282 |
| 2 | Reader view and trace panel in the HTML render | Step 1 |
| 3 | Code and data nodes, licence and audience rules | Step 1 |
| 4 | `--trace` for agents; explorer reads the pack | Steps 1 and 3 |
| 5 | Rule sorting applied to skills and messages; unused fields removed | Owner's approval of section 9 |

Steps 1 to 4 only read existing records and cannot change a verdict. Step 5 can change what is refused, so
it waits until the campaign's final regrade. The maraxiom report page can read the pack later (7336); until
then the bathos HTML is the reference.

### Done when

1. For the mock's case, a test goes from each first-screen sentence to data and to code in at most three steps.
2. Rendering without a pack gives the same bytes as before, for stored reports from 0.24.1.
3. Each row of the "missing, old or wrong" table has a test.
4. An implementer's pack for a planted clean-room case contains no string from the original's code, paths
   or addresses. A planted leak makes the build refuse.
5. With scripts off, every node is still readable. With keyboard only, every step can be reached.
6. Changing a byte of a cited file, judgement or data file changes that node's state.
7. A fresh agent uses the messages and skills on a real port, and reports what it skipped and where it got stuck.
8. A person who has not seen the port answers "can I use it for X, and why?" from the page alone.

### Risks

- **Polish can look like proof.** The states "not checked" and "Not recorded" must be as visible as the rest.
- **Agents can pick flattering excerpts.** The whole-file hash and the commit link let a reader see the rest.
- **The pack grows.** Data nodes hold only relevant rows. One cell's record was 60 kB, 55 kB of it the
  module list [V], so that list is summarised.
- **Three renderers drift apart.** All read the pack; none adds its own links.

## 11. Questions for the owner

1. Is the rule list in section 9 right, especially the four hard rules with no real case?
2. May a use without a limit say "No limit set", with counts, where the mock said "Not supported"?
3. Should code be linked by default and embedded only when the licence allows it?
