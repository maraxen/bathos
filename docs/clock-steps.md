# A wall clock that steps

bathos decides whether a run came after its declaration. If the wall clock jumps, timestamps
alone can give the wrong answer.

## Check

```
bth doctor --clock
```

It compares the wall clock with the boot clock for 10 seconds and reports a step over 1 second.
A step that happens less often than that may be missed.

## WSL2

The known cause on WSL2 is a Windows clock that is wrong while `systemd-timesyncd` runs inside
Linux: the two set the Linux clock in turn, so it jumps and returns every few seconds.

1. Correct the Windows clock (Settings, Time and language, Date and time, "Sync now").
2. Run `bth doctor --clock` again from Linux.

On other machines, check the time service (for example `timedatectl status`).

## What bathos does meanwhile

- A parity-bound `bth run` records the position of the parity ledger it read when it started.
  That position orders it against ledger entries without any clock.
- Where only timestamps can order two events, bathos saw the clock step, and the two stamps are
  within the step plus 60 s of each other, the result is `order unknown`. It is not a pass, and
  the result and report say why. Run again once the clock is steady.
- Stamps further apart than that keep their timestamp order, so a clock that is wrong by more
  than about a minute is not protected against.
- Only steps that bathos sampled are seen: at the start and end of `declare`, `amend` and
  discrepancy registration (at the moment the ledger entry is stamped), around the run's
  start stamp, and 50 times a second while `bth run` waits for its script.
- A step seen anywhere while a run was recorded counts against its start stamp, because the
  samples cannot say which of two clock readings was the right one. `bth run` prints a warning.
  This matters only when the stamps decide the order and are within the step plus 60 s.
- A run that sits entirely inside one wrong clock reading looks steady, and is not detected.
- A run that read another copy of the parity ledger, or an earlier form of it (a synced copy, a
  moved or re-created store, a renamed host), cannot show that an entry did not exist yet. If the
  timestamps say the run came after an entry it did not see, the result is `order unknown`.

## `order unknown`

A run whose order is unknown is not used, and no other run takes its place: the result it bears
on cannot pass. `bth parity grade` and the report give the reason, which ends in one of two ways.

**Run it again.** An evidence run against the record's first declaration, a tolerance basis run
against evidence, a supersession between two evidence runs, or the current negative control. Fix
the clock and follow the printed step. An evidence run is retired with
`bth supersede add run <old run> run <new run> "<reason>"`; a new control, recorded with
`bth parity nc record`, replaces the old one by itself. The registration axis of the record can
still read `retrospective`, because the retired run still counts as a result that existed.

**This stays blocked for this record.** Everything else: a run compared with an amendment, a
discrepancy or a fallback, the as-registered control, a confirmation run, an ablation arm, a
re-execution, the basis of an amendment. Running again does not change when the run started.
Declare a new record version and run its evidence again:

```
# copy the declaration to a new file and give it a new record_id
bth parity declare <new declaration>
# name the new declaration and record_id in each script sidecar's [parity], commit
bth run <script>                 # each evidence script, then record its evidence
bth parity nc record <new record_id> ...   # each control
bth parity grade <new declaration>
```

Also copy a `.discrepancies.bth.toml` file under the new name and register it
(`bth parity discrepancies register`), and record again, with `bth judgement add`, any judgement
that names the old record.

One limit: a discrepancy predicted before an ablation cannot be so in the new record if the arm
script already ran, because those runs count. The new record is then ordered, but that
discrepancy reads `discrepancy_basis_mismatch`. Set `prediction_basis = "pre_results"` for it in the
copied discrepancy file before you register that file: it is then registered before any result of
the new record, which is what `pre_results` says.
