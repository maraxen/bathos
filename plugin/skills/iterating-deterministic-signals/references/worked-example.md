# Worked example: a rule that flags corrupt log lines

Everything here is invented to show the method. The counts are not measurements.

## Before cycle 1

- **Target**: catch at least 90 of every 100 corrupt lines. **Limit**: false-alarm rate at most
  0.02 on clean lines and at most 0.05 on any one host. The values come from the invented need: a
  person reads every flagged line and can handle about 2 in 100, and no team should get many
  more than the others.
- **Baselines**: "flag nothing", and the current rule **R0**: flag a line that does not start with
  a timestamp.
- **Case sets**, split by host: development (6 hosts), held-out check (12 hosts: 120 corrupt and
  1880 clean lines), sealed final (8 other hosts: 80 corrupt and 1300 clean lines).
- **Controls**, chosen so that R0 already passes them: positive, a line whose start, with its
  timestamp, is cut off must be flagged. Negative, a complete normal line must not be flagged. A
  kept change adds its target case to the controls: the normal stack trace after cycle 1, the cut
  JSON payload after cycle 2.
- **Stop rules**: at most 6 held-out uses, or 3 cycles in a row without a keep, or the remaining
  misses cannot be seen from one line. The numbers 6 and 3 are conventions chosen for this
  example.

## Cycles

Cycle 1: development shows that most false alarms are the second and later lines of stack traces.
Change: a line that starts with white space continues the line above. Result: **keep**. The
limit now holds. This change is meant to remove false alarms, so its criteria, committed before
the run, ask for no gain: both limits hold, and at most 3 fewer lines are caught than by R0 (3 is
a convention: the team accepts that loss).

Cycle 2: development shows truncated JSON payloads that keep their timestamp. Change: flag a line
whose braces do not balance. Result: **keep**. Criteria: at least 3 more lines caught than the
current signal, both limits hold, and no host catches fewer lines than before. The minimum gain
of 3 is a convention, fixed before the run. With R1 and with R2, no host is above 0.03. The
target (108 of 120) is not met.

Cycle 3: two truncated lines on development are very long. Change: flag a line over 2000
characters. 2000 was picked by looking at those two lines, so it is a fitted number. Result:
**drop**.

| Signal | Caught (of 120) | False alarms (of 1880) |
|---|---|---|
| flag nothing | 0 | 0 |
| R0: no timestamp | 66 | 150 |
| R1: R0 + continuation lines | 64 | 19 |
| R0 + brace balance (change 2 alone) | 99 | 154 |
| R2: R1 + brace balance | 97 | 23 |
| R0 + length limit (change 3 alone) | 71 | 195 |
| R3: R2 + length limit | 99 | 68 |

R3 catches 2 more lines than R2 and adds 45 false alarms. 40 of the 45 are on one host: on that
host 40 of 100 clean lines are flagged. Counts per host are part of the score. That the service on
this host logs large payloads on purpose comes from its documentation, not from reading held-out
lines. The total rate
(68 of 1880, 0.036) breaks the limit. The gain of 2 lines is also below the minimum of 3. The
script reports the gain for each host; with 12 hosts, this example claims no general effect.

## The sidecar for cycle 3

Committed before the run, next to `scripts/experiments/log_flagger_c03.py`.

```toml
[experiment]
hypothesis = "A 2000 character limit added to R2 catches more corrupt lines within the false-alarm limit"
stage_name = "validation"
novel = true

[invariants.controls_behave]
condition = "positive_control_flagged AND NOT negative_control_flagged"
reasoning = "a cut payload must be flagged and a normal stack trace must not be"

[outcomes.pass]
condition = "false_alarm_rate <= 0.02 AND worst_host_false_alarm_rate <= 0.05 AND caught >= caught_current + 3"
decision = "keep the length limit"
reasoning = "caught_current is R2 in the same run; the two rates are the team limits; a minimum gain of 3 lines is a convention"
is_residual = false

[outcomes.marginal]
condition = "false_alarm_rate <= 0.02 AND worst_host_false_alarm_rate <= 0.05 AND caught >= caught_current AND caught < caught_current + 3"
decision = "undecided: do not add it now"
reasoning = "both limits hold and nothing is lost, but the gain is below the minimum"
is_residual = false

[outcomes.fail]
condition = "false_alarm_rate > 0.02 OR worst_host_false_alarm_rate > 0.05 OR caught < caught_current"
decision = "drop the length limit: a limit is broken or lines are lost"
reasoning = "a gain does not pay for breaking a limit, and a loss is not wanted"
is_residual = true

# A verdict on a worst case needs the spread over units (bathos rule STAT-005).
[breakdown]
unit = "host"

[breakdown.aggregates.worst_host_false_alarm_rate]
direction = "max"
bound = 0.05

[result_schema]
caught = "int"
caught_current = "int"
false_alarm_rate = "float"
worst_host_false_alarm_rate = "float"
positive_control_flagged = "bool"
negative_control_flagged = "bool"
worst_host_false_alarm_rate__worst_unit = "str"
worst_host_false_alarm_rate__second = "float"
worst_host_false_alarm_rate__median = "float"
worst_host_false_alarm_rate__n_units = "int"
worst_host_false_alarm_rate__n_over = "int"
```

The script scores the signal and writes one JSON object with those fields to the path in
`BTH_RESULTS_PATH`. It also writes the whole table above (both baselines, the current signal, the
change alone and the change added) as an output file of the run, so that each number has a
record:

```python
result = {
    "caught": 99,
    "caught_current": 97,
    "false_alarm_rate": 68 / 1880,
    "worst_host_false_alarm_rate": 40 / 100,
    "positive_control_flagged": True,
    "negative_control_flagged": False,
    "worst_host_false_alarm_rate__worst_unit": "host-07",
    "worst_host_false_alarm_rate__second": 0.03,
    "worst_host_false_alarm_rate__median": 0.012,
    "worst_host_false_alarm_rate__n_units": 12,
    "worst_host_false_alarm_rate__n_over": 1,
}
Path(os.environ["BTH_RESULTS_PATH"]).write_text(json.dumps(result))
```

Run it, then read the outcome from the record:

```bash
bth run --campaign-id <id> -- uv run --no-sync python3 scripts/experiments/log_flagger_c03.py
bth compact
bth sql "SELECT id, outcome, exit_code FROM runs_current WHERE id LIKE '<prefix>%'"
```

The record says `fail`. The breakdown shows that one host of 12 is over the bound, so bathos also
prints a `near_bound` advisory: the worst case comes from a single host. `bth campaign conclude` lists this as an open obligation
until you record what you decided: run `bth postmortem scaffold --run-id <id>`, fill `[fork]`,
copy the open obligation id into `discharges`, run `bth postmortem validate <path>`, and check
that `discharged` lists the id. Remember the dropped idea:

```bash
bth avenue record log-length-limit "Flag log lines over 2000 characters" CLOSED-SCOPED \
  --limiting-mechanism "length does not tell a cut line from a large payload" \
  --scope-regime "hosts that log large payloads on purpose" --evidence-strength confirmatory \
  --run-ids <run id> --reopen-condition "a length limit set per host from clean traffic"
```

## Stopping

Three held-out uses of 6 are spent, one cycle gave no keep, and the target is not met. On the
development set, the lines still missed are plain text cut at a word boundary, the two long ones
included. Such a line looks complete on its own, so a rule that reads one line
cannot catch it. That stop rule fires.

The sealed set is then scored once, with its own committed sidecar. Its outcomes are the target
and the limits themselves: `pass` if both are met, `marginal` if the limits hold but the target
is missed, `fail` if a limit is broken.

| Signal | Caught (of 80) | False alarms (of 1300) |
|---|---|---|
| flag nothing | 0 | 0 |
| R0 | 42 | 112 |
| R2 (frozen) | 61 | 21 |

R2 keeps both limits (0.016 in total, no host above 0.04) but catches 61 of 80 (0.76), below the
target of 72, and less than on the held-out check set (97 of 120, 0.81). The record says
`marginal`. The dossier reports these numbers, says that the rule cannot see plain-text
truncation, and does not tune R2 again.
