---
title: 'Parity report: from a sentence to its evidence and code'
description: Extends the parity report UX standard (debt 4253) with an answer per use, an evidence chain a reader can follow by clicking, code blocks, and one sorted list of rules for agents.
status: draft
task_id: 261224_parity-report-evidence-links
date: '261224'
backlog_ids: '7336, 7376, 7437, 7439, 7440, 7444, 7450'
adversarial_review: 'challenger dsp_9b3b0ea7d4d1d898 and rule review dsp_7eabed8d14ed1bfe applied in draft 2; defender dsp_1c47e21efc0945ce applied in draft 3; draft 4 dsp_1f30da110f0674c3; draft 5 dsp_e78ea1213e79acef'
---
# Parity report: from a sentence to its evidence and code

**Draft 5.** Draft 4 is on main (PR 297). Draft 5 takes over the companion spec's final formats and the owner's later answers
of 25 December. Section 11 lists what changed.

## 1. Summary

A reader opens a parity report to decide whether to use a port. They should get an answer per use on
the first screen, and be able to click from any sentence to the reason, the run, the data and the code.

This spec **extends debt 4253** and keeps its rules: the report JSON holds no layout, the page is a pure
projection of its inputs, the L0 to L3 layers, the `bth-*` anchors, the script policy. Phase 1 is on main
(PR 279), and so is phase 2, the explorer (PR 282).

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
comes first.

**Decided by the owner, 25 December 2026:** the six hard rules in section 9; "independently checked" and
"consequence stated" are marks, not hard rules; code shows as links, with excerpts opt-in per repository;
recording the owner's acceptance of a difference waits for a later version.

**Also decided by the owner, 25 December 2026:** rule 2 is broken only if the check demonstrably failed; a use whose checks
cannot see an error the owner named reads "Not established"; a port made by one agent alone can pass, marked; the owner may
state a limit without a measured basis, shown as such. The last two need a change to the grader, which is not part of this
spec. Until then such a use reads as the grader decides.

**Later answers of the owner, 25 December 2026, reported by the campaign's session:** an error the owner named but the port's
own error masks is a gap; each check that the conclusion rests on needs its own caught error, otherwise a gap; an older record
shows the gap until its planned size is recorded; each planted error gets a short reason.

**Decided by the owner, 26 December 2026:** an error the owner named that was over the limit in the original but fell under it
in the port is a gap, whatever the cause; a named error with a planned size at 1 or below and no port run counts as unnoticed;
a check that passes although values that must match differ is broken; "Matches the original" needs a pass; a cell that already
fails without the planted error proves nothing; rule 3 is a gap, not broken, while the grader does not use the declared unit.
An untried check does not keep a use from "Not established"; a missed named error stands until it is caught; a planted error that had
a bug can be corrected, with proof of the bug; a named error that no tested input can show is a gap; if several planted errors
stand for one named error, every one must be caught, and one added after a miss does not lift "Not established".

**Reported by the campaign's session as the owner's wish:** features beyond the original carry one of three labels, and every
benchmark covers speed.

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

1. **The existing badge**, unchanged, including "provisional" and "stale". Its text and counts come from
   `src/bathos/parity/headline.py`; the reader view does not work them out again.
2. **Answer per use:** status, one or two sentences, marks, the speed line, "Show the evidence".
3. **Where it differs, and what that means for you.** Silent differences first.
4. **What was not tested**, and **how far to trust this**.
5. **Limits**, with the distance to each. An author's published claim stays separate.
6. **Features beyond the original**, each with its label.
7. The existing L1 to L3 layers, unchanged.

**The status is computed from the grade, never written.** The grader groups results by kind of comparison, not by
use [V], so the builder replays the grade and takes the cells the grader counted for one use. A stored report is
not enough: it lacks the list of cells that were registered as exploratory, and without that list a failing cell
could drop out. [V] The first row that fits decides:

| | When | Reader sees |
|---|---|---|
| 1 | The grade cannot be replayed | Status not available |
| 2 | No counted cell of the use has a result, for example when every cell is waived or none ran | No result |
| 3 | A counted cell fails | Not supported |
| 4 | A counted cell is inconclusive or contested | Inconclusive |
| 5 | A hard rule of section 9 is broken, or an error the owner named was missed and has not been caught since (section 9) | Not established, and which rule or error |
| 6 | Anything is missing: cells not run, not covered or waived, declared deviations, stale results, a hard rule the tool could not check, or an error the owner named with outcome "gap" (section 9) | Supported, with gaps, and each gap named |
| 7 | None of the above | Supported |

An entry in the notes that names no declared use reads "Described only, no limit set". The grader's own words for
the whole record, including "provisional", stay in the badge above. If the record's result is worse than every
use's status, the page says which cells cause that.

**Distances** use the metric's unit, and natural units where the notes give a conversion ("two more wrong
residues would have missed it"). There is no computed "narrow margin" label; its cutoff would be arbitrary.

**Speed.** One line per use, linked to its run. None of these lowers the status.

| Speed file | Reader sees |
|---|---|
| Has measured rows with at least one comparable pair, whatever `claim` says | The ratio per size, original ÷ port, computed from rows with the same size, batch, precision and hardware; one per release of the original it was compared with. Hardware, settings, precision and sizes beside it |
| Has measured rows, but no pair with the same conditions | "Speed: measured, no comparable pair", with the rows |
| Has a claim and no run | "Speed: claimed, no run recorded" |
| Says `none` and has no rows | "Speed: not measured, none claimed" |
| Does not exist | "Speed: not recorded" |

The port's own sentence appears only beside the ratio, as "claimed". Extrapolated values are printed as such and never enter
the ratio. Sizes that ran out of memory or failed are listed. A set-up without accuracy evidence adds "accuracy not checked here".

**Tested range.** Per axis: the range needed by the use, the stated range, the tested range, the number of inputs, and
the largest untested interval in the axis's own units. For a list of allowed values: the values not tested. For two axes:
every tested pair of values that no other tested pair reaches or exceeds on both. Only inputs whose unit finished count, duplicates once; refused, crashed and dropped
inputs are listed. Outside the tested range reads "stated, not tested" (rule 8). A scope narrowed after the port's results
says so. The table comes from the scope file (section 9).

**Features beyond the original**

| Label | Shown when |
|---|---|
| Matches the original | Graded against the original and passed, with no setting registered as `extension` or `divergence` |
| Same result, new route | A linked run that passed, on the same commit and weights, shows it equal to the graded result. Both limits are printed. A comparator of kind `chained_record` or `own_prior_version` only suggests this label |
| New | The settings row says `extension`, or the notes name the feature. Never covered by the parity claim, and wins over a match. Without a linked run: "New, no evidence given" |

A `divergence` gets no label; it is listed as a difference. The page says that the list may be incomplete, because a feature
inside a function has no settings row.

**Sentences are written by the agent; numbers are filled in.** A number is a reference such as
`{cell:a6d1.max_abs_diff|points}`. The builder inserts the value and links it. A measurement typed by hand
is allowed and marked "not linked".

## 4. Reader notes and evidence pack

**Reader notes** (`<record>.reader.toml`) are what the agent writes: sentences, consequences, whether a
difference is silent, features beyond the original, and code references. Everything in them is optional.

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
Limits and waivers appear as judgement nodes with their values. Each answer links the runs that tested a planted
error for that use, because they show whether a pass means anything.

**Data nodes** hold the stored metric values, plus the path, hash, shape and command for the raw data. The
report does not know which row is which residue, so it cannot pick rows itself. If a counted run
recorded a table of per-item differences as an output, the notes can name that file and its difference column. A file
that is not a recorded output is refused, since it could be hand-written. The tool then shows the ten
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
"Checked when it was built. Not rechecked here." The pack holds no build date, which would break the comparison. If
the builder's version differs, the check says that instead of reporting an edit.

## 5. The trace panel

**Sentence → Limit and reason → Checks → Run → Data → Code**

The Checks step shows both the comparison and the planted error, with both its sizes against the limit (section 9) and the
reason for it: how the mistake could arise, why it would go unnoticed, which decision it changes.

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

"Loaded" does not mean that these lines ran, and the page does not say so. **"Tested" belongs to the difference, not
to a code block:** "Changing this cause changed the result" appears only with a linked attribution arm, and an arm
names a difference, not a line. [V] In the mock's case the port ran in its own process
and none of its files is among the recorded modules [V], so its code can be `read` at most. A block from a
run with uncommitted changes carries a warning.

**Link or excerpt.**

- Links go to a commit, never to a branch. A package without a commit shows name, version and file hash.
- By default a block is a link with file and lines.
- An excerpt is embedded for repositories the builder is told to include: `--with-code port,harness`. The tool
  does not judge licences. It prints the recorded licence with the block, or "licence not recorded".
- The existing secret check runs on every excerpt; a hit leaves the excerpt out and says so.
- Older records hold a location as free text [V]. It is shown as text, without a link.

## 7. Clean-room ports and export

**The pack and the reader view are for the verifier's side only.** For a clean-room record the file and page
carry that label. There is **no implementer version**. The existing rule stands: implementers get pass
and fail counts per component, plus cells released by a judgement. The function for it exists, but no command uses
it yet. [V] `project_implementer_result`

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
| Code references: role, commit, file, lines | Excerpt, file hash, `loaded`; "tested" on the difference |

A record without notes still gets a full view with computed content. Blanks show as "Consequence not stated" or
"Not recorded whether the port warns".

**Acceptance.** One line above the differences says "No decision by the owner is recorded here." Recording it is left
for later. An actor marked as a person is accepted without proof in judgement records [V], so a record would today show
only that someone typed the owner's name.

**Messages.** A refusal prints what is missing, why it matters, and the next command. The JSON error has the same
parts. Tests run each printed command, and check that it clears the refusal, wherever that needs no person and
no long run. Elsewhere they check that the command parses. Several messages in PR 291 failed this.

## 9. Rules for agents

| Kind | What it does |
|---|---|
| **Hard rule** | Broken: the use reads "Not established". Could not be checked: "Supported, with gaps". Never blocks work or the report. Names a real fault |
| **Label rule** | Blocks one label, such as "clean room" |
| **Mark** | The tool shows the gap in the answer. Nothing to write |
| **Free** | The agent's choice |

A new required field must name the field it replaces, or the fault it catches. A hard rule that stops honest work
twice without a real catch is reviewed.

This is the master list for this spec and its companion. **The owner approved rules 1 to 6, 9 and 10 on 25 December
2026.** A change to them goes back to the owner.

| # | Rule | Kind | Real case |
|---|---|---|---|
| 1 | Every planned input and declared metric has a visible outcome. "Not run" and "refused" count | Hard | A refused input could print PASSES (4330); a refusal was dropped (4479) |
| 2 | The check caught a planted error just larger than the limit, in a stated subset of variants, in a real run. Judged as below | Hard | Controls that never ran were accepted (4440). A planted error smaller than the limit proves nothing when it is missed |
| 3 | A statistical claim counts the independent unit it declares, not pooled repeats | Hard, statistical claims only | The field is required, and no statistic uses it (4477) |
| 4 | A limit or metric set after the port's results cannot make a use "Supported" | Hard | A limit was widened after a failure (epic, F8) |
| 5 | The code and weights of both sides are identified | Hard | None recorded for identity alone |
| 6 | Numbers behind a status come from a recorded run with its raw outputs, or their hash and the command | Hard | Stub scripts that never called either side (epic, F3) |
| 7 | The implementer of a clean-room port sees nothing of the original | Label | Clean room claimed where the original was visible (epic, F10); three near misses |
| 8 | Tested range against stated range | Mark | A stated range reached far below the smallest input tested |
| 9 | Independent check | Mark: "Not independently checked" | Audits found the most faults, but a refusal cannot produce a good audit |
| 10 | Consequence of each difference | Mark: "Consequence not stated" | |
| 11 | Sample too small for its margin | Mark: "Descriptive only" | |
| 12 | Environment and settings recorded | Mark | One flag changed speed by orders of magnitude (epic, F6) |
| 13 | Plots, breakdowns, extra measurements, wording | Free | |

- **Rule 2 follows the owner's words:** a check "must catch the mildest planted error larger than the limit in
  some subset of variants".
- **Rules 9 and 10 are marks by the owner's decision.** The campaign strategy draft lists both as holding for every port.
- The status uses these rules only in the reader view. It cannot change a grade.

### How rule 2 is judged

Each planted error has two sizes. Both are called `effect_over_limit`: the change, by the check's own metric, divided by the
limit.

- **Planned:** the original with the error against the original without it, same seeds, before the port runs. If the original
  cannot be changed, it is measured on the port against its own unchanged output, and labelled so.
- **Compared:** the port with the error against the **original**, as in the grade. Never against the unchanged port: a sound
  port's own error can cancel part of the planted one, and the check is then right to pass.

A value has a **ratio** if its limit is above 0 and both sides are finite. Sizes use only these values.

**Must-match values** are all the others. They exist only in per-value comparisons, with or without a tolerance, and in
built-in approximate ones. They must match as the grader compares them: in a tolerance comparison NaN equals NaN, and −0
equals 0. In an exact comparison every value must match. Agreement rates, behavioural, distributional and association
comparisons have none, because single labels may differ there; only an allowed share of 0 makes every label one.

A **check** is one metric, one limit and one output. The table is read once for each planted error (`control_id`) and
cell, and the first row that fits decides. Within a cell and within a check, "broken" beats "met", and "met" beats "could not
be checked", so a gap in one planted error never hides a broken result of another.

| | What happened | Rule 2 | Printed |
|---|---|---|---|
| 1 | Planned above 1, or a must-match value changed in the original; but the port's graded output is **identical** with and without the error, in this cell and in every other cell of the same check where that holds and both sizes are recorded | **Broken** | "the planted error never reached the comparison" |
| 2 | Compared above 1, or a must-match value differs from the original; but the check passes it | **Broken** | "passed an error of 1.3 × the limit", or "3 values that must match differ, and the check passed" |
| 3 | File missing or altered; output without a finished run; limit or alpha not as graded; planned sizes on both sides of 1; behavioural use with stored arrays | Not checked | Which one |
| 4 | A size is not recorded; or planned at 1 or below; or nothing changed in the original | Not checked | "no error near the limit is recorded"; "was tried" if a planned size at 1 or below exists. First among the gaps |
| 5 | The cell already fails without the error | Not checked | "fails here without the planted error too" |
| 6 | Result inconclusive | Not checked | "too few samples at this size" |
| 7 | The check fails it, and the comparison is exact or its limit is 0 | Met | "caught 5 changed values" |
| 8 | The check fails it, but only must-match values show it; or the compared size is at 1 or below, or empty; or only the planned size is empty | Not checked | "caught only at values that must match exactly", "failed, but the error was under the limit in the port", or "the size in the original could not be measured" |
| 9 | The check fails it; planned above 1 and up to 2, compared at most 3 | Met | "caught an error of 1.4 × the limit (1.6 in the compared outputs)" |
| 10 | The check fails it; planned above 2, or compared above 3 | Not checked | "smallest error caught: 3 × the limit", or "far larger in the port than planned" |
| 11 | The check passes it; compared at 1 or below, or empty | Not checked | "masked by the port's own error" if planned minus the size of that error is at most 1. Otherwise "smaller in the port, cause unknown", or "identical in the port in this cell" |

"Not checked" means "could not be checked", a gap. Rows 1 and 2 need only the files they use, so another missing file cannot
hide a broken result. Those files must be sound: present, unaltered, from a finished run, with the limit and alpha of the grade.
Otherwise row 3 applies. "Nothing changed in the original" means: planned size empty, and no must-match value changed. Row 3
includes behavioural uses because today any changed value counts as caught, whatever the threshold (4505). [V]

- **An empty `effect_over_limit` is not a missing size:** no value in the cell has a ratio, and `n_no_ratio_differ`,
  `n_changed` and `verdict` decide. A size is "not recorded" if no listed file that counts holds this cell; a
  planned size recorded too late does not count. A listed file that is missing or altered is row 3.
- **Per check,** one cell where the rule is met is enough, unless another is broken. The page prints "met in 1 of 40 cells".
- **Per use,** each check that the conclusion rests on needs its own met cell. These are all checks in the use file, plus any
  check of the declaration for this use that the file does not list. A check that the declaration gives to another use does not
  count here. A check without one is a gap and gets its own
  line: "Check B: no error near the limit is recorded". A broken check makes the use "Not established", even if another is met.
- **All recorded attempts are listed.** Only planned sizes recorded before the compared one count, so sizing again afterwards
  cannot turn a broken result into a gap. If several count, the first is used. Of several compared ones the last counts,
  read with the planned ones before it, but a broken one stands until a later recorded run of the same control after a repair.
- **A repair** means that the files of the port, the check or the harness changed. A new commit with the same files is none.
  A change to the planted error's own code is none either; it needs a new `control_id`.
  After a repair of the port or the harness, the earlier planned size still serves.
- **A mistake in the planted error itself** can cause row 1: the error never reached the output. A corrected error replaces that
  result, and an "unnoticed" that rests on it, if all of this holds:
    - the same fault, scale and `planted_where`, and both sizes recorded again;
    - a new `control_id`, whose file names the old one in `corrects_control_id`;
    - a written cause, and a recorded direct call of the port in which the old error, planted at that same place, leaves the port's output
      unchanged. If it does change the output
      there, the harness or the check is at fault, and the result stands.

  The old attempt stays listed. A row 2 result is never replaced this way.
- **A planned size recorded after the first grade** is a gap, "sized after the results". In three cases it counts and is no gap,
  but keeps that label: the record was graded before this format existed, the check was repaired, or it corrects a mistake in the
  planted error (below). Fault, scale, metric and limit must be
  those of the stored control, and a compared entry must follow it. Such a size never clears a broken result.
- **Each planted error has a short reason:** how the mistake could really arise, why it would go unnoticed, which decision it
  changes. It shows beside the error.
- **An error added to the final output** counts, and is printed as "tests the comparison only".
- **Up to 2** in row 9 is a default that the owner can change. The 3 follows from it: a planned size of at most 2, plus the port's
  own error of at most 1.
- **Row 1 looks at one check and one planted error.** Another check that works, or a cell that was not run in the port, never turns
  a broken result into a gap.
- **One identical cell among others that changed** is a gap for that cell (row 11), because a port that rounds its output can give
  identical values for an error just over the limit.
- **The page lists every check of the declaration** with the use it belongs to, or "none", so that a dropped check is visible. Once
  a check has a size, it stays with its use.
- **What a check did not see gets its own line,** with the size: "Fault X moved this metric by 0.02 × the limit". It stays even
  if another error was caught. There is no cutoff for "near zero".
- **An error the owner named** is judged separately; see "Errors the owner named" below.
- **Further marks,** shown and never blocking: "use assumed by the agent", "public entry point not tested", "limit from another
  processor", "limit stated without a measured basis", "reason for this planted error not given". Each shows only where a record says so.

**One function decides.** Per check it returns the outcome, the row that decided it, both sizes and "met in N of M cells"; per
named error, its outcome; and the result for the whole use. The report only displays this. The function comes with the bathos
commands that write the files, not with this spec.

### Errors the owner named

They are in the use file. Each lists the planted errors that stand for it, and each of those has its own `fault` and
`decision_scale`: the smallest scale of that fault that would change the decision.
It is never a multiple of the limit, because a blind check gives a tiny multiple at any scale.

**Per check,** the smallest attempt at or above `decision_scale` decides. Without such an attempt the check is *untried*. The
first line that fits:

| | When |
|---|---|
| Gap | Row 3 applies to a file of this attempt: missing or altered, no finished run, another limit or alpha than graded, planned sizes on both sides of 1, a behavioural use with stored arrays |
| Gap | The error leaves the original's full output unchanged on every input: "no tested input can show this error". If the output changes and only the metric does not move, this line does not apply; nor does it if `full_output_changed` is empty or was measured for only some inputs |
| Compared size not recorded | *Unnoticed* if in **every** cell the planned size is at 1 or below or empty, and no must-match value changed; so leaving out the port run does not help (owner, 26 December). Otherwise a gap |
| Gap | No cell counts. A cell with `unchanged_verdict` `fail` does not count, here and below |
| Caught | The verdict is `fail` in at least one cell |
| Gap | The verdict is `inconclusive` in at least one cell |
| Smaller in the port | In at least one cell the error was over the limit in the original (planned above 1, or a must-match value changed), the compared size is at 1 or below, or empty, with no must-match value that differs, and the port's output did change in this cell or in another cell of the same check where the error was over the limit in the original, also one that does not count. A gap; print the wording of row 11 |
| Gap | The planned size is not recorded for any cell, the compared size is at 1 or below or empty in every cell that counts, and no must-match value differs. Nobody can tell whether the check is blind or the error only became smaller in the port |
| Unnoticed | Everything else: `pass` in every cell that counts |

If one check has several attempts for the same entry of `planted_errors[]` at that scale, the least favourable outcome decides: unnoticed, then gap, then caught.
An attempt that is caught after a repair (changed files of the port, the check or the harness) replaces the earlier ones.

| For each planted error, first line that fits | Outcome |
|---|---|
| Caught in some check at exactly `decision_scale` | Noticed |
| *Unnoticed* in at least one check, now or in an earlier run | Missed, until some check catches it or a proven correction replaces it. A gap in another check, or after a repair, does not resolve it |
| Everything else | Gap, and which: "masked by the port's own error", "smaller in the port, cause unknown", "no tested input can show this error", "caught only above the size that matters", "not planted at that size", or what is missing |

Several planted errors can stand for one named error, such as "directions swapped" planted once for each of two scores. The page
shows each with its own outcome.

| For the named error, first line that fits | The use reads |
|---|---|
| Every planted error that stands for it is noticed | No gap from this error |
| Every one that was tried is missed, and at least one was tried | "Not established" |
| Everything else | "Supported, with gaps", naming those that were not noticed |

**A planted error added after a miss does not lift "Not established".** The table is read twice: once with only the planted errors
that were in the use file before the first miss was recorded, and once with all. The less favourable result counts. The order
comes from the parity ledger: the entry of the use file that first lists the planted error, and the entry of the size file that
shows the miss; if several show it, such as a planned size and later a port run, the earliest counts. If the order cannot be read, the planted error counts as added after the miss, and the page says so. The use
changes only when the missed one is caught after a repair or in another check, or is corrected with
proof.

A failing or inconclusive cell still comes first (section 3). "Unnoticed" that rests on a port run stands until a later run of
the same control after a repair, as "broken" does. Without a port run, a later run simply decides. Both are about the outcome of
that one check; for the planted error, only a catch or a proven correction ends the miss.

**Versions of the use file.** The last version is read, with four limits, so that nothing disappears unseen:

- A named error stays in force until the owner withdraws it, with its own `trace`. Entries are matched by `id`.
- An entry of `planted_errors[]` stays in force as long as its named error. Leaving it out of a later version changes nothing.
- A changed `decision_scale` needs its own `trace` and prints "changed after results" if a grade came first. Without a `trace`
  the old one holds.
- A check removed after the first grade still counts.

An empty list means that the owner was asked and named none. No use file gives the mark "use assumed by the agent", not a
further gap.

### Worked cases

Limit = 1. "Check" is the verdict without the error → with it. The last column applies if the owner named this error, it was
planted at `decision_scale`, and there is one check. "NE" is "Not established". The function that decides rule 2 is tested
against this list, and so is the campaign's script.

| Case | Planned | Own | Compared | Check | Rule 2 (row) | Named error |
|---|---|---|---|---|---|---|
| **Sound port** | 1.4 | 0.1 | 1.5 | pass → fail | Met (9) | Noticed |
| Sound, exact comparison, 5 values change | empty | empty | empty | pass → fail | Met (7) | Noticed |
| Sound, only a large error tried | 3 | 0.1 | 3.1 | pass → fail | Gap (10) | Noticed |
| Sound, port not run with the error | 1.4 | – | not recorded | – | Gap (4) | Gap |
| Older record, exact or not | not recorded | 0.1 | 1.6 | pass → fail | Gap (4) | Noticed |
| Older record, small compared size | not recorded | 0.1 | 0.8 | pass → pass | Gap (4) | Gap |
| Already fails without the error | 1.4 | 1.2 | 2.6 | fail → fail | Gap (5) | Gap |
| Exact, the error happens to repair a wrong value | empty | empty | empty | fail → pass | Gap (5) | Gap |
| **Noisy port,** result inconclusive | 1.4 | 0.2 | 1.2 | pass → inconclusive | Gap (6) | Gap |
| Noisy, estimate falls below the limit | 1.05 | 0 | 0.95 | pass → pass | Gap (11), "cause unknown" | Gap |
| Own error cancels part of it | 1.3 | 0.5 | 0.8 | pass → pass | Gap (11), "masked" | Gap |
| **Port better than the original,** one-sided metric | 1.3 | −0.5 | 0.8 | pass → pass | Gap (11), "masked" | Gap |
| **Blind check:** the metric hardly moves | 0.02 | 0.01 | 0.03 | pass → pass | Gap (4) | NE |
| Blind, port not run with the error | 0.4 | – | not recorded | – | Gap (4) | NE |
| Values all turn NaN, limit above 0 | 1.4 | 0 | empty | pass → fail | Gap (8) | Noticed |
| Far larger in the port than planned | 1.4 | 0.1 | 900 | pass → fail | Gap (10) | Noticed |
| No tested input can show it: the original's full output is unchanged | 0 | 0.1 | 0.1 | pass → pass | Gap (4) | Gap |
| Blind: identical output | 1.4 | 0.1 | 0.1 | pass → pass | **Broken** (1) | NE |
| Planted error had a bug (row 1), then corrected | 1.4 | 0.1 | 1.5 | pass → fail | Met (9), "sized after the results" if a grade came first | Noticed |
| Blind: over the limit and passed | 1.4 | 0.1 | 1.3 | pass → pass | **Broken** (2) | NE |
| Limit in the file is not the graded one | 1.4 | 0.1 | 1.5 | pass → pass | Gap (3) | Gap |
| Only the planned size is empty | empty | 0.1 | 1.6 | pass → fail | Gap (8) | Noticed |
| Blind: NaN only in the port, passed | 0.1 | 0 | 0.1 | pass → pass | **Broken** (2) | NE |
| Planned file missing, error passed | listed, missing | 0.1 | 1.3 | pass → pass | **Broken** (2) | Gap |
| Compared file missing | 0.8 | – | listed, missing | – | Gap (3) | Gap |
| Fails, but the error is under the limit in the port | 1.4 | 0 | 0.9 | pass → fail | Gap (8) | Noticed |
| Caught only because a NaN appears | 1.4 | 0 | 0.2 | pass → fail | Gap (8) | Noticed |
| **Untried check B;** A misses the error | A: 0.02 | 0.01 | A: 0.03 | A: pass → pass | A: gap (4); B: gap (4) | NE |
| Untried check B; A catches it | A: 1.4 | 0.1 | A: 1.5 | A: pass → fail | A: met (9); B: gap (4) | Noticed |
| A misses the error; B is inconclusive | A: 0.02; B: 1.4 | A: 0.01; B: 0.2 | A: 0.03; B: 1.2 | A: pass → pass; B: pass → inconclusive | A: gap (4); B: gap (6) | NE |
| Missed (row 2), then a repair; the new run is inconclusive | 1.4 | 0.2 | 1.2 | pass → inconclusive | Gap (6) | NE |
| Planted errors X and Y stand for one named error; X caught, Y missed | X: 1.4; Y: 0.02 | X: 0.1; Y: 0.01 | X: 1.5; Y: 0.03 | X: pass → fail; Y: pass → pass | X: met (9); Y: gap (4) | Gap |
| Y missed first; X added afterwards and caught | X: 1.4; Y: 0.02 | X: 0.1; Y: 0.01 | X: 1.5; Y: 0.03 | X: pass → fail; Y: pass → pass | X: met (9); Y: gap (4) | NE |
| Cell 1 identical; cell 2 changed, but fails without the error too | 1: 1.4; 2: 1.4 | 1: 0.1; 2: 1.2 | 1: 0.1; 2: 2.6 | 1: pass → pass; 2: fail → fail | 1: gap (11); 2: gap (5) | Gap |

### Files that hold the evidence

All are in `<parity store>/design_evidence/<record_id>/`, written by bathos commands that do not exist yet. The pack builder
reads them; the grader does not. Each file's hash is in the parity ledger, and a file that is not listed does not count. The
writer refuses a name that exists; ids are read from the content, never from the name.

| File | Schema | Holds |
|---|---|---|
| `<use_id>.<run_id>.use.json` | `bathos.parity.confirmed_use.v1` | The confirmed use line, its checks, the errors the owner named |
| `<use_id>__<check_id>__<control_id>.<size_kind>.<run_id>.size.json` | `bathos.parity.planted_error_size.v1` | One size of one planted error |
| `<use_id>.<run_id>.scope.json` | `bathos.parity.tested_range.v1` | Tested range |
| `<use_id>.<run_id>.speed.json` | `bathos.parity.speed.v1` | Speed claim, reasons and measured rows |

**The companion spec's Appendix C defines every field** (final format, 26 December 2026).
This spec repeats only what the report reads. Every file holds `record_id`, `use_id`, `run_id` and `tool_version`. If the two
specs differ on a field, the companion's wins and this one is corrected.

The planned entry must come before the compared one and before the first grade, except that the three cases above may come after
the first grade. "Caught" is the
`verdict` in the compared file, not the negative control's. Export and `bth parity sync` copy named folders only, so both need
this one added; otherwise another machine reads "file missing".

**Size file**

| Field | Content |
|---|---|
| `check_id`, `control_id` | What it belongs to. Another scale of the same fault gets a new `control_id` |
| `size_kind` | `planned` or `compared` |
| `measured_on` | `original`, or `port` where the original cannot be changed. For `compared` always `port` |
| `fault`, `scale`, `metric`, `limit`; optional `planted_where` | As used |
| `reason` | One short text. Empty: the mark "reason for this planted error not given" |
| optional `corrects_control_id` | The `control_id` of the row 1 attempt that this one corrects. Empty: it corrects nothing |
| optional `correction` | Required with `corrects_control_id`, as is `planted_where` in both files, with the same value: `cause`, the bug in one sentence, and `port_call_run_id`, the recorded direct call of the port in which the old error, planted at that place, leaves the output unchanged |
| `full_output_changed` | `planned` only, measured on the original: whether any value of the original's full output changed on any tested input, not only in the cells of this file. `false` only if every tested input was measured and none changed. Empty if any was not measured; the gap "no tested input can show this error" then does not apply |
| optional `named_error` | The `id` of the entry in `planted_errors[]` that this file tests |
| `code.port`, `code.check`, `code.harness`, `code.fault` | `fault` is the planted error's own code. Each with `repository`, `commit` and `files[]` (`path`, `sha256`). Code nodes link to these |
| `reference_…`, `unchanged_…`, `changed_…`, each with `sha256` and `run_id` | The original's output, and the same side's output without and with the error, same seeds |
| `declaration_sha256`, `alpha` | `compared` only. Alpha after correction for several cells |
| `cells[]`: `cell_id`, `effect_over_limit`, `own_error_over_limit`, `n_over_limit`, `n_values` | One row per named cell. The ratios and `n_over_limit` use only values with a ratio. `own_error_over_limit` compares the unchanged port with the original. It is negative only in a one-sided metric where the port is better; row 11 ignores the sign |
| `cells[]`: `n_changed` | Values that differ between changed and unchanged, as the grader compares them |
| `cells[]`: `n_no_ratio`, `n_no_ratio_differ` | Values without a ratio, and how many of them do not match the original |
| `cells[]`: `verdict`, `unchanged_verdict` | `compared` only. The grader's own function on the changed and on the unchanged outputs: `fail`, `pass` or `inconclusive` |

| Comparison | `effect_over_limit` |
|---|---|
| Per value, and built-in approximate | Largest \|a − b\| ÷ (atol + rtol × \|b\|) in the cell |
| Distributional | Size of the estimated difference ÷ `delta` |
| Behavioural, and approximate with an agreement rate | Share of changed decisions ÷ allowed share |
| Association | (1 − value) ÷ (1 − threshold) |
| One-sided metric | Loss ÷ budget. An improvement is negative and is not a planted error |
| Exact, limit 0, non-finite | Empty only if no value in the cell has a ratio; then `n_changed` and `verdict` count |

**The other three files, as the report uses them**

| File | Fields read |
|---|---|
| Use | `use_line`, `judgement_id`, `trace`; `checks[]`: `check_id`, `metric`, `limit`, `output`; `named_errors[]`: `id`, `error`, `trace`, and `planted_errors[]`: `id`, `fault`, `decision_scale`, `unit`, `size_from`, `trace`. A check that the declaration gives to this use and the file does not list is a gap |
| Scope | `stage`, `plan_sha256`; `axes[]` with the needed and stated range; `inputs[]` with values and end state; `result[]` with the tested range, count, largest untested interval and values not tested; `pairs[]`. The last version is used. It adds "narrowed after results" if a version before the first grade stated more, or "stated after the results" if no version came before the first grade |
| Speed | `claim`, `judgement_id` or `reasons_sha256`, `timing_run_id`, `results[]`; `cells[]` with side, `comparator`, size, conditions, times, `end_state` and `accuracy`; `extrapolated[]` |

**What the tool can check today:**

| Rule | From stored records |
|---|---|
| 1 | Yes, with the declaration |
| 2 | No. The sizes need the size files. Until then: "No error near the limit is recorded" |
| 3 | No statistic uses the unit. For a statistical claim: could not be checked, "independent samples not verified", until the grader uses it (4477) |
| 4 | Yes for a limit loosened by amendment. A record that was never registered in advance is a gap |
| 5 | Mostly. A missing revision is stored as forty zeros [V] and must count as not recorded |
| 6 | Run and commit: yes. Command and output hashes need the catalog and the evidence bundle |

So most existing records will read "Supported, with gaps" at first. That is accurate, and each gap says what would
close it.

## 10. Delivery

| Step | Contents | Needs |
|---|---|---|
| 1 | Notes, pack builder, `pack check`; answer, difference, judgement, cell and run nodes | 0.24.1 with the pass headline change |
| 2 | Reader view and trace panel | Step 1 |
| 3 | Code and data nodes | Step 1 |
| 4 | `--trace` and export | Steps 1 and 3 |
| 5 | Rules in skills and refusal messages | The campaign's final regrade |
| 6 | Sizes and reasons of planted errors, errors the owner named, tested range, speed line | Step 2, the commands that record them, and the function that decides rule 2 |

Feature labels belong to step 2. Until step 6, the reader view prints what is not recorded, and
"Speed: not recorded". No step but 5 touches what
agents are told, and none can change a verdict. Printing and PDF stay in backlog 7376. The explorer and the maraxiom
page can read the pack later (7336).

### Done when

1. A fixture shaped like the mock's case, with made-up names, goes from every answer and difference to its data
   and code. Each step is one click from the open panel.
2. Without a pack, HTML and Markdown of stored 0.24.1 reports are byte-identical to before.
3. Status is tested over all combinations of cell verdicts, coverage and rule states. A use never reads "Supported"
   when the grader would not pass its cells, and a failing cell always shows.
4. An edited body, link or sentence makes `pack check` fail. So does a changed source.
5. A "tested" or `loaded` label without proof is lowered, and the page says so.
6. For a clean-room record, no command writes a pack or page without the verifier label, and the implementer's
   view is unchanged.
7. With scripts off, every node is readable. With keyboard only, every step can be reached.
8. Every worked case in section 9 has a fixture and gives the listed outcome. So do a use with one met check and one without,
   and an older record before and after its planned size is recorded. A sound port
   reads "Not established" only if a check missed a named error, now or in an earlier run, and none has caught it.
9. A feature without a linked, passed run never reads "Same result, new route".

**Trial before release.** A fresh agent does a real port with the new messages and skills; we record what it
skipped and where it got stuck. A person who has not seen the port answers "can I use it for X, and why?" from
the page alone. The owner judges both.

### Risks

- **Polish can look like proof.** "Not checked" and "Not recorded" must be as visible as the rest.
- **Reader's words can drift from the grade.** They are computed from the same cells, and the badge stays on top.
- **The notes can grow into a new form to fill in.** Nothing in them is required. If most ports leave a field
  empty, remove it.

## 11. What the reviews changed

| Draft 1 | Now | Why |
|---|---|---|
| New fields in the discrepancy register | Separate notes file | They would change hashes that date a prediction |
| Status from verdicts in the report | Replayed grade, ordered list, any gap lowers it | Waived cells could read "Supported", and a failing cell could drop out |
| Filtered copy for implementers | None | It would leak |
| "Pack not included" line | Today's bytes | Contradicted its own criterion |
| Agent types `loaded` and `tested` | Computed | A label could be claimed without proof |
| Tool picks "rows that matter" | Uses a table the run wrote | The report cannot map rows to items |
| Owner's acceptance by judgement | Left for later | A person is not proven |
| Skippable defaults with a sentence | Marks | The sentence would become boilerplate |
| Hard rules refuse | Hard rules lower the status | Exploration must stay free |
| Removal of two unused fields | Dropped from this spec | Verifying old reports needs `strictness` |
| Planted error near the limit: default | Hard (rule 2) | The owner had already said "must" |

**Draft 4,** from the companion spec:

| Draft 3 | Now | Why |
|---|---|---|
| Rule 2 has one size, not stored | Two sizes and a table of outcomes | A sound port's own error can hide a planted one, and one size cannot tell that from a blind check |
| "Caught" from the stored control | From the size file's verdict | The control ignores the threshold for some uses (4505) and treats inconclusive as missed (4506) |
| Nothing on blind checks | Own line; "Not established" for an error the owner named | The check cannot answer the owner's question |
| Nothing on speed or extra features | Speed line, three labels | Asked by the owner for every port |

**Draft 5,** from the companion's final formats and the owner's later answers:

| Draft 4 | Now | Why |
|---|---|---|
| Size file only, "may still add fields" | Four files, final | The companion settled them |
| A named error within the limit in every check: "Not established" | A gap if it was over the limit in the original and fell under it in the port | Owner |
| No field for a named error | Use file with `decision_scale`; the smallest attempt at or above it decides | A check could miss the size that matters and pass by catching a larger one |
| A named error judged by its port run only | A planned size at 1 or below counts as unnoticed when the port run is missing | Leaving out the second run must not help |
| "Could not be checked" came first | The two broken rows come first | A missing file could hide a broken result |
| An untried check kept a use from "Not established" | It no longer helps | Adding a check without trying the error would avoid the rule |
| A mistake in the planted error stayed "broken" forever | A corrected error can replace a row 1 result, with proof | Owner. A sound port could never clear it, and without proof a blind check could be cleared |
| One identical cell was "broken" | Only if every cell where the error should act is identical | A port that rounds its output was blocked by one cell |
| "Met" at any compared size | At most 3 | An error hundreds of times the limit passed for one near it |
| A named error that no input can show: "Not established" | A gap | Owner. Trying an error cost more than leaving it untried |
| One catch was enough for a named error | Every planted error that stands for it; one added after a miss does not help | Owner |
| A gap in another check, or after a repair, lifted a miss | Only a catch or a proven correction does | Follows from the owner's answer: "until the missed version is caught" |
| No worked cases | One list for both implementations | The review found cases that two rules decided differently |
| Cells with some zero, NaN or infinite values not covered | Such values must match in per-value comparisons; one new gap | The ratio is undefined there. This adds a way to read "broken" |
| A repair is a different commit | Changed files | An unrelated commit would have counted |
| A late planned size is always a gap | Counts in three labelled cases | Older records could never close the gap |
| Rule 3 counts as broken for every statistical claim | A gap | Owner. The tool cannot tell, and sound ports were blocked too |
| No reason for a planted error | Shown beside it; missing is a mark | Owner |
| Speed as a sentence | Ratio computed from measured rows, the sentence only as "claimed" | A typed claim can contradict the rows |

Not taken: the challenger advised never embedding code. The owner asked for related code blocks, so excerpts stay,
by explicit option.
