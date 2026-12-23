# Exit dossier template

Write this when a stop rule fires. Every number in it comes from a run record: give the run id.

```markdown
# Exit dossier: <signal name>

## 1. Why we stopped
Which stop rule fired. Held-out uses spent. Gain of each recent cycle.

## 2. Result
Sealed final set, scored once: run id <id>. Signal and both baselines, total and worst group.
Verdict: good enough for <stated use>, or not good enough, or good enough only for <part>.

## 3. What was tried
| Idea | Kept or dropped | Reason | Run id |
|---|---|---|---|

## 4. What was not tried
For each idea: ruled out by a limit (cost, inputs), blocked by missing information or data,
or a separate future piece of work.

## 5. How much to trust it
Number of independent groups. Number of hand-set numbers. Number of ideas tried against the
held-out set. Groups where it fails. Gap between held-out and sealed results.

## 6. Independent check
Who checked (a person or agent that did not build the signal), what they checked against the run
records, what they disagreed with, and the answer to each point.
```
