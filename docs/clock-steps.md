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
