---
name: iterating-deterministic-signals
description: Improve a deterministic, non-learned signal (scoring function, filter, rule or heuristic) in disciplined, pre-registered cycles with held-out cases, controls and written stop rules. Not for trained models or one-off bug fixes.
when_to_use: 'Triggers: improve a heuristic, tune a rule, scoring function, filter rule, hand-written detector, threshold tuning, false positives from a rule, false alarms, error analysis of a rule, iterate on a signal, when to stop tuning.'
---
# iterating-deterministic-signals

A deterministic signal is code that gives the same output for the same input and has no trained
model inside: a score, a filter, a rule, a heuristic. It is cheap to change, so it is easy to tune
it against the cases you can see until it looks good and fails on new ones. This skill is a loop
that limits that.

## When to use it

- You can write down what a correct output is, and you have labelled cases (or can label some).
- The signal is cheap enough to re-run on all cases after each change.
- You expect several rounds of changes, and someone will rely on the result.

## When not to use it

- There are no labels and no other way to say that an output is wrong. Get labels first.
- You are fixing one plain bug. Fix it and add a test.
- The thing is a trained model, or you are fitting many weights. Use the validation method for
  that kind of model.
- The question is one-off exploration and nothing will be cited or shipped.

## Before the first cycle, write these down

1. **Target**: the quantity you want to improve, the limit you must not break (for example a
   highest acceptable false-alarm rate), and why those values.
2. **Baselines**: a trivial one (flag nothing, flag everything, one obvious feature) and the
   signal as it is now.
3. **Three case sets**, split by independent group (machine, author, site, day), so that near
   copies never land in two sets:
   - **development**: read these as much as you like;
   - **held-out check**: score it once per cycle, do not read its cases, and count every use;
   - **sealed final**: score it once, at exit.
4. **Controls**: cases that the signal must catch (positive) and cases it must leave alone
   (negative). Choose ones that the current signal already passes: a case that it does not catch
   yet is a target, not a control.
5. **Stop rules**, with their numbers (see below).

Commit the case files (or their sha256) before cycle 1, and later the ledger, dossier,
post-mortems and `.bth/closures.toml` (not `.bth/.closures.lock`). Every run that scores the
held-out set is one use, also an `invariant_fail` or a rerun after a bug fix.

## The cycle

1. **Look at failures** on the development set, case by case and group by group. An average hides
   which groups got worse.
2. **Check for a bug first.** A strange failure is a parsing, indexing, encoding or label error
   until shown otherwise. Fix the bug, re-score the development set, and only then think about the signal.
3. **Change one thing.** Say which failure it targets and why it should help.
4. **Write and commit the sidecar**: hypothesis, controls, and `[outcomes]` with a minimum gain
   (or, to remove false alarms, the largest loss you accept). Then run.
5. **Score** the baselines, the current signal, the change alone on the baseline, and the change
   added to the current signal, on the held-out check set and the controls.
6. **Decide** by the outcomes you committed: keep, drop, or undecided. Do not edit the criteria
   after you see the numbers. If they were wrong, say so and register a new run.
7. **Record** the cycle in the ledger, with the reason, also when you drop the idea. Then check every
   stop rule.

A quick look at development cases may kill an idea before step 4. Never cite a number from it.

## Stop rules

Write them before cycle 1. Stop when **any** of these holds:

| Rule | How to set the number |
|---|---|
| The target is met and the limit holds. | From the need of the person who uses the signal. |
| The held-out check set has been used as often as you allowed. | A convention: there is no correct value. Fewer independent groups should mean fewer uses. |
| Several cycles in a row gave no keep (dropped or undecided). | A convention: 3 is a reasonable default, not a derived value. |
| The remaining failures need information that the signal does not receive. | Show examples. |
| The next change would make the signal no longer cheap or no longer readable. | State what "cheap" means for you. |

At exit, commit a sidecar for the frozen signal whose outcomes are the target and the limit
themselves (not a gain over the current signal). Then score the sealed final set once and write
the exit dossier. If the final result is bad, report it. Do not tune against the sealed set.

## How a cycle maps to bathos

| Step | bathos feature |
|---|---|
| Group the cycles of one signal | `bth campaign create --name log-flagger --mode exploration` |
| Pre-register a cycle | `<script>.bth.toml` next to a script in `scripts/experiments/`, committed before the run |
| Scaffold the script and sidecar | `bth new-experiment log_flagger_c01 --mode confirm` |
| Check the sidecar | `bth validate-sidecar scripts/experiments/log_flagger_c01.bth.toml` |
| Run | `bth run --campaign-id <id> -- uv run --no-sync python3 scripts/experiments/log_flagger_c01.py` |
| Controls | booleans in `[result_schema]`, asserted in `[invariants.<name>]`: a broken control gives `invariant_fail`, not a verdict on your idea |
| Keep, undecided, drop | `[outcomes.pass]`, `[outcomes.marginal]`, `[outcomes.fail]` |
| Verify the record | `bth compact`, then `bth sql "SELECT id, outcome, exit_code FROM runs_current WHERE id LIKE '<prefix>%'"` |
| Look across cycles | `bth campaign review --campaign-id <id>` |
| Remember a dropped idea | `bth avenue record <id> "<title>" CLOSED-SCOPED ...` (see the worked example) |
| A bug changed old results | `bth blast-radius assess --commit <sha> --no-flag` to preview, then without `--no-flag` to record |
| A second opinion before stopping | `bth stepback brief <id>` and the **bathos-step-back** skill |
| Close | `bth campaign conclude --campaign-id <id> --outcome-label <label> --conclusion "<text>"` |

Points that are easy to get wrong:

- Give each cycle sidecar `stage_name = "validation"` (with `novel = true` or a `[reproduction]`
  block). A run marked `exploration` with an `[observe]` block records `observed`, not your keep or
  drop label.
- A condition on a column whose name says it is a worst case (`max`, `min`, `worst`, `peak`)
  needs a `[breakdown]` table: see the worked example.
- Replace the scaffold's `novel = false`, placeholders and null results.
- `blast-radius --commit` only finds runs that name a changed file. A fix in an imported module
  can show every run as unaffected, with no warning: find the earlier runs by `git_hash` in
  `runs_current` and rerun them.
- Step-back checks may report `threshold_edit` from cycle 2 only because each cycle has its own
  sidecar. Compare the conditions yourself. A script left at `invariant_fail` counts as an unrun
  arm: repair and rerun it.
- Put scripts in `scripts/experiments/`, where `bth run` refuses a missing sidecar. Call `bth`,
  not `uv run bth`.

## References

- `references/principles.md`: the reasons behind the steps.
- `references/cycle-ledger-template.md`: one entry per cycle.
- `references/exit-dossier-template.md`: what to write when you stop.
- `references/worked-example.md`: an invented example, a rule that flags corrupt log lines.

## Related

- **using-bathos**: sidecar format, run records, controls.
- **bathos-campaigns**: campaigns, claims, postmortems.
- **bathos-step-back**: blind review before a major decision.
