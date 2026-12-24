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
- A step that came and went while a run was working does not count against that run: what
  matters is whether its start stamp was displaced. `bth run` prints a warning when it was.
- A run that read another copy of the parity ledger, or an earlier form of it (a synced copy, a
  moved or re-created store, a renamed host), cannot show that an entry did not exist yet. If the
  timestamps say the run came after an entry it did not see, the result is `order unknown`. A run
  that saw the entry at launch keeps its pass after a move or a rename.

## Getting out of `order unknown`

The reason printed by `bth parity grade` and shown in the report names the run.

1. If it read another copy of the store, bring the two together with `bth parity sync` and grade
   again.
2. Otherwise fix the clock (`bth doctor --clock`), run it again, record its evidence, and retire
   the old run: `bth supersede add run <old run> run <new run> "<reason>"`.
3. A negative control is replaced by recording the new run with `bth parity nc record`.

Superseding lifts the hold on the cells. It does not rewrite history: the registration axis of a
record can still read `retrospective`, because the old run still counts as a result that existed.
