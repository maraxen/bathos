# Port plan: <name>

Copy this file to `PORT_PLAN.md` beside the port and commit it as each stage is finished. Write "not applicable" and the reason rather than deleting a line.

## 1. Goal and task

- Purpose:
- What must match, and how closely:
- In scope (entry points, options, sizes, data types):
- Out of scope:
- Reference, licence, clean-room or not (if clean-room, keep sections 2 and 4 and the adversarial checks in a verifier-only file):
- Target device, and whether it is available now:
- Success looks like:
- We stop if:
- Confirmed by the user on (date, and their exact words):
- Not confirmed by the user:

## 2. Reference analysis

- Pinned version, environment:
- Hardware the authors recommend or support, and where they say so:
- Known bugs, and the user's decision to reproduce or correct each:

| Variant | Changes the result how | Covered, or excluded because |
|---|---|---|
| | | |

| Invariant | How it is tested |
|---|---|
| | |

| Component | Probed on its own, or only within | Why | Captured value |
|---|---|---|---|
| | | | |

## 3. Target and docs

| Fact relied on | Source link or probe | Version | Date read |
|---|---|---|---|
| | | | |

- Existing implementations considered, and why used or not:
- Numerical shortcuts considered (need, error, valid range, decision):

## 4. Golden evidence

- Fixtures or on-the-fly harness, and the measured size behind the choice:
- Input coverage:
- Hardware, commit and clean tree the fixtures were made with:
- Reference against itself, on each machine (variation found):
- Known-answer cases, the source of each answer, and the result:
- Shown that a partial, duplicated or smoke-test run, or a resume that mixes in stale results, cannot pass as complete:
- Planted defect, and whether it was caught:
- Inputs that fall inside each tolerance or exception (count):
- Metrics and tolerances, with reasons and judgement ids, set on (date, commit):

## 5. Benchmark

- Question the benchmark answers:
- What is timed separately, and what only as part of the whole:
- Why it is fair:
- Why it might not be, and the likely effect of each point:
- Sidecar and baseline run (the reference's timings, recorded before the port is written):

## 6. Port and comparison

| Component | Result | First difference, if any | Cause |
|---|---|---|---|
| | | | |

- Negative control for each use, who ran it, and whether it failed as it should:
- Amendments to the declaration, with reasons:

## 7. Report

- Report and record ids:
- Commit named on the report, and that it contains the port:
- Hardware of both sides, and whether the reference supports it:
- Not tested (include the target device if it was missing):

## Adversarial checks

| Stage | Reviewer saw | Objection | Answer | Open? |
|---|---|---|---|---|
| | | | | |
