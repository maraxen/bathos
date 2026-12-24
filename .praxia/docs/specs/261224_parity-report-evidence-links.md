---
title: 'Parity report: from a sentence to its evidence and code'
description: Extends the parity report UX standard (debt 4253) with an answer per use, an evidence chain a reader can follow by clicking, code blocks, and one sorted list of rules for agents.
status: draft
task_id: 261224_parity-report-evidence-links
date: '261224'
backlog_ids: '7336, 7376, 7437, 7439, 7440, 7444'
adversarial_review: 'challenger dsp_9b3b0ea7d4d1d898 and rule review dsp_7eabed8d14ed1bfe applied in draft 2; defender pending'
---
# Parity report: from a sentence to its evidence and code

**Draft 2.** Draft 1 was reviewed twice; section 11 lists what changed.

## 1. Summary

A reader opens a parity report to decide whether to use a port. They should get an answer per use on
the first screen, and be able to click from any sentence to the reason, the run, the data and the code.

This spec **extends debt 4253** and keeps its rules: the report JSON holds no layout, the page is a pure
projection of its inputs, the L0 to L3 layers, the `bth-*` anchors, the script policy. Phase 1 is on main
(PR 279). Phase 2, the explorer, is in review (PR 282).

It adds:

1. A **reader view**: an answer per use, then differences, what was not tested, and limits.
2. An **evidence pack**: one extra file that holds the linked material.
3. A **trace panel**: the interaction that walks from a sentence to data and code.
4. **One list of rules** for agents, sorted by what they may block.

**Two principles**

- **Refuse the claim, not the work.** Missing evidence can block the word "Supported". It never blocks
  exploring, running, or building a report.
- **The tool marks gaps; the agent does not write excuses for them.** Where a program can see the gap, it
  prints the gap.

**Decided by the owner, 24 December 2026:** the first screen of the mock works; the spec must cover how
things are linked and interactive for seeing the chain of evidence and related code; the parity report
comes first. Everything else is a proposal.

**Not here:** evidence design up to the run of the original (the campaign's companion spec), grading,
other reports. Nothing in steps 1 to 4 changes the report schema, a verdict, the register or a limit.

Tags: **[V]** checked in code on main at `16a4cd76`, or in a real run's files. **[U]** not checked yet.

## 2. Where the links stop today

| From | What a reader gets | Gap |
|---|---|---|
| A difference | id, kind, reason, linked cells | The register can hold code `locations`; the report leaves them out [V] |
| A judgement | its id | The reason, alternatives and "wrong if" are never shown [V] |
| An evidence run | id, status, outcome | No link to the command, commit or outputs [V]. PR 282 adds a page per run |
| A cell | metric values | No way to see the values that differ [V] |
| Code | nothing | No excerpt or link to a line [V] |
| A sentence | nothing | Prose is not tied to evidence, so a number can be typed wrong [V] |

Why code matters, from the mock's case: a port drops modified residues without notice. One line of its
reader explains it, because it keeps only lines that start with `ATOM` [V]. No table of numbers shows that.

## 3. The reader view

In this order:

1. **The existing badge**, unchanged, including "provisional" and "stale".
2. **Answer per use:** status, one or two sentences, marks, "Show the evidence".
3. **Where it differs, and what that means for you.** Silent differences first.
4. **What was not tested**, and **how far to trust this**.
5. **Limits**, with the distance to each. An author's published claim stays separate.
6. The existing L1 to L3 layers, unchanged.

**The status is computed by the grader's own function,** run on the cells of one use. The grader groups by
kind of comparison, not by use, so its stored words cannot be copied. [V] The grader's word is always
printed next to the reader's word.

| Grader's result for the use | Reader sees |
|---|---|
| `PASSES`, everything covered, and no hard rule of section 9 open | Supported |
| `PASSES`, with cells not run, not covered or waived, or an open hard rule | Supported in part, with counts and the open rule |
| `PASSES EXCEPT DECLARED DEVIATIONS` | Supported except for declared differences, with links |
| `FAILS` | Not supported |
| `INCONCLUSIVE`, `CONTESTED` | Inconclusive |
| `NO RESULT`, including when every cell is waived | No result |
| An entry in the notes that names no declared use | Described only, no limit set |

A provisional or stale report shows that word in the status itself. The rows are tested against every
combination of cell verdicts.

**Distances** use the metric's unit, and natural units where the notes give a conversion ("two more wrong
residues would have missed it"). There is no computed "narrow margin" label; its cutoff would be arbitrary.

**Sentences are written by the agent; numbers are filled in.** A number is a reference such as
`{cell:a6d1.max_abs_diff|points}`. The builder inserts the value and links it. A measurement typed by hand
is allowed and marked "not linked".

## 4. Reader notes and evidence pack

**Reader notes** (`<record>.reader.toml`) are what the agent writes: sentences, consequences, whether a
difference is silent, and code references. Everything in them is optional.

They are a separate file because the discrepancy register cannot take new fields safely. Its entries are
hashed to prove that a prediction was made before the results; adding a field later changes that hash. [V]
The notes refer to register entries by id.

**The evidence pack** (`<record>.evidence.json`, schema `parity_evidence_pack.v1`) is built by the tool from
the report, the notes and stored records.

### Why a separate file

| Option | For | Against |
|---|---|---|
| Put it in the report JSON | One file | Changes the hashed body and schema during the campaign |
| Look it up live in the explorer | No new file | Nothing works in a file sent to a reviewer |
| **Separate pack** | Report and render stay as they are; works offline | One more file that can be missing or old |

### Contents

The pack names the record, the report's `t2_sha256`, the notes' hash, and the builder's version. It holds
nodes of kind `answer`, `difference`, `judgement`, `cell`, `run`, `data` or `code`. A node has an id, a body,
links, a state (`shown`, `withheld` with a reason, `not recorded`), and a source path and hash where a source
exists. The tool fills all of it. Backlinks are computed.

**Data nodes** hold the stored metric values, plus the path, hash, shape and command for the raw data. The
report does not know which row is which residue, so it cannot pick rows itself. If the run wrote a table of
per-item differences, the notes can name that file and its difference column. The tool then shows the ten
largest and says how many are left out. The agent does not pick rows.

The same inputs and options give the same bytes. The builder never uses the network.

### What the reader sees when something is off

| Situation | Result |
|---|---|
| No pack | Exactly today's report, byte for byte |
| Pack belongs to another version of the report | No node is shown; one line says why |
| A source changed after the pack was built, or is gone | `pack check` reports it. A rebuild marks the node |
| A newer result exists | The explorer's existing banner |

**What the hashes prove.** They show which report a pack belongs to. They do not stop someone from editing the
pack. `bth parity report pack check` rebuilds it from the sources and compares bytes. An offline page says
"Built from the sources on <date>. Not rechecked here."

## 5. The trace panel

**Sentence → Limit and reason → Checks → Run → Data → Code**

Two chains work in the mock: one for a failed limit, one for a dropped residue.

- A step that does not apply is left out. One that should exist but was not recorded stays visible as
  "Not recorded".
- Each step shows a short body, then its source and hash.
- Each node lists what else rests on it, so a reader who doubts a run sees everything that depends on it.

| Topic | Rule |
|---|---|
| Opening | "Show the evidence" opens the first step. A linked number opens its data |
| Moving | All steps show as a row of links, so each is one click away. Back and Next also work |
| Wide screen (1,000 px and up) | Panel beside the text. The sentence stays visible and marked |
| Narrow screen | The panel opens in place, under the sentence |
| Address | Each step has a stable anchor. Browser Back returns to the previous step |
| Keyboard | Everything works without a mouse. Escape closes and returns focus to the link. Nothing is hover-only |
| No script | The chain is nested `<details>` and links |
| Offline | No network needed. Outside links are marked |

With the row of links, data and code are two clicks from the sentence. Anchor prefixes `answer`, `data` and
`code` must be registered, because an unknown prefix silently becomes `cell`. [V]

**For agents:** `bth parity report show --trace <node id>` and the MCP tool return the same chain as JSON.

## 6. Code blocks

Four roles: original, port, comparison (metric or harness), planted error. A block shows repository, commit,
path, real line numbers, highlighted lines and the hash of the whole file. When a difference cites both sides,
original and port stand side by side on a wide screen.

**Each block says how it is known to matter.** The tool lowers any label it cannot prove:

| Label | Reader text | Proof |
|---|---|---|
| `not_checked` | "Nobody has checked that this code is responsible" | None. The default |
| `read` | "Found by reading the code" | The notes say who read it. Shown as a statement, not a proof |
| `loaded` | "This file was loaded in the run" | Computed: the file's hash is among the run's loaded modules |
| `tested` | "Changing this changed the result" | Computed: a linked attribution arm or run exists and shows it |

"Loaded" does not mean that these lines ran, and the page does not say so. `tested` applies to a difference's
cause; the arm must name the difference, not the line. [V] In the mock's case the port ran in its own process
and none of its files is among the 341 recorded modules [V], so its code can be `read` at most. A block from a
run with uncommitted changes carries a warning.

**Link or excerpt.**

- Links go to a commit, never to a branch. A package without a commit shows name, version and file hash.
- By default a block is a link with file and lines.
- An excerpt is embedded for repositories the builder is told to include: `--with-code port,harness`. The tool
  does not judge licences. It prints the recorded licence with the block, or "licence not recorded".
- The existing secret check runs on every excerpt; a hit leaves the excerpt out and says so.
- Older records have no commit and lines for their locations [V], so they show "Not recorded".

## 7. Clean-room ports and export

**The pack and the reader view are for the verifier's side only.** For a clean-room record the file and page
carry that label. There is **no implementer version**. Implementers keep getting what bathos already allows:
pass and fail counts per component, plus cells released by a judgement. [V] `project_implementer_result`

Draft 1 proposed a filtered copy for the implementer. The review showed it would leak: the report itself names
the original, and the leak check only knows code-shaped text. Three near misses in the campaign were names and
library calls, not code.

The label does not stop an agent from opening the file. The verifier must store it where the implementer has no
access. Whether the clean-room policy generator can deny that path by default is not checked. [U]

**Export** leaves the pack out unless `--with-pack` is given. The pack then needs an entry in the bundle
manifest, or import refuses the bundle. [V] Paths go through the existing path display. Transcripts are never
embedded.

## 8. What the agent does

| The agent writes, if it helps | The tool fills in |
|---|---|
| One or two sentences per use | Status, counts, distances, marks |
| What a difference means for a use, and whether it is silent | Linked cells, runs, reasons, hashes |
| Code references: role, commit, file, lines | Excerpt, file hash, `loaded` and `tested` |

A record without notes still gets a full view with computed content. Blanks show as "Consequence not stated" or
"Not recorded whether the port warns".

**Acceptance.** The page says "Owner's decision: not recorded" for every difference. Recording it is left for
later. An actor marked as a person is accepted without proof in judgement records [V], so a record would today
show only that someone typed the owner's name.

**Messages.** A refusal prints what is missing, why it matters, and the next command. The JSON error has the same
parts. Tests run each printed command, and check that it clears the refusal, wherever that needs no person and
no long run. Elsewhere they check that the command parses. Several messages in PR 291 failed this.

## 9. Rules for agents

| Kind | What it does |
|---|---|
| **Hard rule** | Blocks "Supported" for the use. Names a real fault. Never blocks work or the report |
| **Mark** | The tool shows the gap in the answer. Nothing to write |
| **Free** | The agent's choice |

A new required field must name the field it replaces, or the fault it catches. A hard rule that stops honest work
twice without a real catch is reviewed.

This is the master list for this spec and its companion. **The owner approves the final list.**

| # | Rule | Kind | Real case |
|---|---|---|---|
| 1 | Every planned input and declared metric has a visible outcome. "Not run" and "refused" count | Hard | A refused input could print PASSES (4330); a refusal was dropped (4479) |
| 2 | The check caught a planted error just larger than the limit, in a stated subset of variants, in a real run | Hard | Controls that never ran were accepted (4440). A planted error smaller than the limit would have wasted about 20 GPU-hours |
| 3 | A statistical claim counts the independent unit it declares, not pooled repeats | Hard, statistical claims only | The field is required, and no statistic uses it (4477) |
| 4 | A limit or metric set after the port's results cannot make a use "Supported" | Hard | A limit was widened after a failure (epic, F8) |
| 5 | The code and weights of both sides are identified | Hard | None recorded for identity alone |
| 6 | Numbers behind a status come from a recorded run with its raw outputs, or their hash and the command | Hard | Stub scripts that never called either side (epic, F3) |
| 7 | The implementer of a clean-room port sees nothing of the original | Hard: refuses the clean-room label | Clean room claimed where the original was visible (epic, F10); three near misses |
| 8 | Tested range against stated range | Mark | Scope from 6 residues, shortest tested 266 |
| 9 | Independent check | Mark: "Not independently checked" | Audits found the most faults, but a refusal cannot produce a good audit |
| 10 | Consequence of each difference | Mark: "Consequence not stated" | |
| 11 | Sample too small for its margin | Mark: "Descriptive only" | |
| 12 | Environment and settings recorded | Mark | One flag changed speed 1,170-fold (epic, F6) |
| 13 | Plots, breakdowns, extra measurements, wording | Free | |

- **Rule 2 follows the owner's words:** a check "must catch the mildest planted error larger than the limit in
  some subset of variants". How to size the error is the companion spec's subject.
- **Rules 9 and 10 are softer than in the campaign strategy,** which lists both as holding for every port. That is
  for the owner to decide.
- **Rules 3, 8 and 11 need data the tool may not have.** Until it does, the page says "not checked by the tool".
  For rule 3, "Supported" is not given for a statistical claim in that case.
- The status uses these rules only in the reader view. It cannot change a grade.

**Unused fields.** `parity.strictness` is validated and shown but never graded, and nothing was found to read
`secondary`. [V] Remove both. `independent_unit` stays and gets used (rule 3).

## 10. Delivery

| Step | Contents | Needs |
|---|---|---|
| 1 | Notes, pack builder, `pack check`; answer, difference, judgement, cell and run nodes | 0.24.1 with PR 282 |
| 2 | Reader view and trace panel | Step 1 |
| 3 | Code and data nodes | Step 1 |
| 4 | `--trace`; the explorer reads the pack; export | Steps 1 and 3 |
| 5 | Rules in skills and refusal messages; unused fields removed | Owner's approval of section 9; the campaign's final regrade |

Steps 1 to 4 read existing records and cannot change a verdict. Printing and PDF stay in backlog 7376. The
maraxiom page can read the pack later (7336).

### Done when

1. A fixture shaped like the mock's case, with made-up names, goes from every answer and difference to its data
   and code. Each step is one click from the open panel.
2. Without a pack, HTML and Markdown of stored 0.24.1 reports are byte-identical to before.
3. Status is tested over all combinations of cell verdicts. No combination reads better than the grader's word.
4. An edited body, link or sentence makes `pack check` fail. So does a changed source.
5. A `tested` or `loaded` label without proof is lowered, and the page says so.
6. For a clean-room record, no command writes a pack or page without the verifier label, and the implementer's
   view is unchanged.
7. With scripts off, every node is readable. With keyboard only, every step can be reached.

**Trial before release.** A fresh agent does a real port with the new messages and skills; we record what it
skipped and where it got stuck. A person who has not seen the port answers "can I use it for X, and why?" from
the page alone. The owner judges both.

### Risks

- **Polish can look like proof.** "Not checked" and "Not recorded" must be as visible as the rest.
- **Reader's words can drift from the grade.** The grader's word is always beside them.
- **The notes can grow into a new form to fill in.** Nothing in them is required. If most ports leave a field
  empty, remove it.

## 11. What the reviews changed

| Draft 1 | Draft 2 | Why |
|---|---|---|
| New fields in the discrepancy register | Separate notes file | They would change hashes that date a prediction |
| Own status table | The grader's function, per use | All-waived cells could read "Supported" |
| Filtered copy for implementers | None | It would leak |
| "Pack not included" line | Today's bytes | Contradicted its own criterion |
| Agent types `loaded` and `tested` | Computed | A label could be claimed without proof |
| Tool picks "rows that matter" | Uses a table the run wrote | The report cannot map rows to items |
| Owner's acceptance by judgement | Left for later | A person is not proven |
| Skippable defaults with a sentence | Marks | The sentence would become boilerplate |
| Hard rules refuse | Hard rules block "Supported" | Exploration must stay free |
| Planted error near the limit: default | Hard (rule 2) | The owner had already said "must" |

Not taken: the challenger advised never embedding code. The owner asked for related code blocks, so excerpts stay,
by explicit option.

## 12. Questions for the owner

1. Is the rule list in section 9 right? In particular, may "independently checked" and "consequence stated" be
   marks and not hard rules?
2. Should excerpts of code be opt-in per repository, with links as the default?
3. May the owner's acceptance of a difference wait for a later version?
