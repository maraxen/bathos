# Cycle ledger template

Keep one ledger per signal. Fill the header before cycle 1. Add one entry per cycle and do not
rewrite old entries.

```markdown
# Ledger: <signal name>

Campaign: <bth campaign id>
Target and limit: <quantity to improve; limit that must hold; why these values>
Baselines: <trivial>; <current>
Case sets: development <n cases, groups>; held-out check <n cases, groups>; sealed final <n cases, groups>
Controls: positive <...>; negative <...>
Stop rules: held-out uses allowed <N>; cycles without a keep <N>; other <...>

## Cycle <n>: <one-line name of the change>

- Failure it targets: <what you saw on development cases, how many, in which groups>
- Change: <one change>. Why it should help: <reason>
- New hand-set numbers: <value, origin, how many values tried, or "none">
- Sidecar: <path>, committed at <git sha>. Run id: <id>. Outcome: <pass | marginal | fail | invariant_fail>
- Held-out use: <k of N>
- Result: <baselines, current, change alone, change added; worst group>
- Decision: <Keep | Drop | Undecided>
- Reason: <why it worked or did not; for a drop, what would make it worth another try>
```
