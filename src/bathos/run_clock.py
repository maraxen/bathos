"""Is the wall clock steady? Compare it with the boot clock (debt 4439).

The boot clock (``CLOCK_BOOTTIME``) does not jump and counts time spent suspended, so
``wall - boot`` stays constant while the wall clock is steady. A change in that offset is a wall
clock step. Only the offsets that were sampled are compared: a step that starts and returns between
two samples is not seen, so "no jump seen" is not proof that the clock was steady.

No parity imports: every run loads this module.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

#: Offset changes up to this are not a step.
STEP_TOLERANCE_S = 1.0
#: Allowance for ordinary NTP slew over a long span (Linux slews at most 500 ppm).
SLEW_ALLOWANCE = 0.001
#: Sampling interval of the in-run watch and of ``bth doctor --clock``.
#: A step can be out and back in well under 0.1 s (75 ms seen on WSL2), so sample faster than that.
SAMPLE_INTERVAL_S = 0.02
#: Runner-owned metadata key holding what a run records about its order.
RUN_ORDER_KEY = "run_order"


def _wall() -> float:
    return time.time()


def boot_s() -> float:
    """Seconds on a clock that does not step. macOS has no CLOCK_BOOTTIME; its CLOCK_MONOTONIC
    keeps counting during sleep."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None and sys.platform == "darwin":
        clock = getattr(time, "CLOCK_MONOTONIC", None)
    return time.clock_gettime(clock) if clock is not None else time.monotonic()


def boot_id() -> str:
    """This boot of this machine, or "" where the kernel does not say."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


class ClockWatch:
    """The largest step of ``wall - boot`` between consecutive samples since construction.

    Consecutive samples, so the slew allowance covers only the time between them: over a whole
    long run it would grow past the size of the step it is meant to catch.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.start_boot_s = boot_s()
        self._last_boot = self.start_boot_s
        self._last_offset = _wall() - self.start_boot_s
        # Each clock level seen: [offset when first seen, latest, boot time, samples].
        self._levels = [[self._last_offset, self._last_offset, self.start_boot_s, 1]]
        self._step = 0.0
        self.samples = 1

    def sample(self) -> None:
        now = boot_s()
        offset = _wall() - now
        for _ in range(3):
            # A pause between the two reads would look like a step: read again if one happened.
            after = boot_s()
            if after - now < STEP_TOLERANCE_S / 2:
                break
            now = after
            offset = _wall() - now
        with self._lock:
            change = abs(offset - self._last_offset)
            if change > STEP_TOLERANCE_S + SLEW_ALLOWANCE * (now - self._last_boot):
                self._step = max(self._step, change)
            self._last_boot, self._last_offset = now, offset
            self.samples += 1
            for level in self._levels:
                if abs(offset - level[1]) <= STEP_TOLERANCE_S + SLEW_ALLOWANCE * (now - level[2]):
                    level[1:] = [offset, now, level[3] + 1]
                    break
            else:
                self._levels.append([offset, offset, now, 1])

    def stamp_jump_s(self, stamp_offset: float) -> float:
        """How far a stamp was displaced, from ``stamp - boot``.

        It is measured from the level most samples saw: a step that came and went after the
        stamp does not count, and one that held the stamp and the first samples does. Levels
        seen equally often all count.
        """
        self.sample()
        with self._lock:
            most = max(level[3] for level in self._levels)
            moved = max(abs(stamp_offset - level[0]) for level in self._levels if level[3] == most)
        return round(moved, 3) if moved > STEP_TOLERANCE_S else 0.0

    def jump_s(self) -> float:
        """Sample once more; the size of the largest step seen, or 0.0 when none was."""
        self.sample()
        with self._lock:
            return round(self._step, 3)


_WATCH: ContextVar[ClockWatch | None] = ContextVar("bathos_clock_watch", default=None)


@contextlib.contextmanager
def watching() -> Iterator[ClockWatch]:
    """Watch the clock over one command, so a ledger entry written inside it can say what it saw."""
    watch = ClockWatch()
    token = _WATCH.set(watch)
    try:
        yield watch
    finally:
        _WATCH.reset(token)


def current_watch() -> ClockWatch | None:
    return _WATCH.get()


def run_order_facts(
    watch: ClockWatch, witness: dict[str, Any] | None, stamp_offset: float | None = None
) -> dict[str, Any]:
    """What a run records about its order.

    A parity-bound run (*witness* given) records the ledger position it read at launch and its
    boot clock interval. Any run records a clock step it saw, how far the step displaced its
    start stamp, and with a displaced stamp its boot clock interval too. Otherwise: nothing.
    """
    facts: dict[str, Any] = {}
    jump = watch.jump_s()
    moved = watch.stamp_jump_s(stamp_offset) if stamp_offset is not None else None
    if witness is not None or moved:
        facts.update(witness or {})
        facts.update(
            {
                "boot_id": boot_id(),
                "start_boot_s": round(watch.start_boot_s, 3),
                "end_boot_s": round(boot_s(), 3),
            }
        )
    if jump or moved:
        facts["jump_s"] = max(jump, moved or 0.0)
        if moved is not None:
            facts["stamp_jump_s"] = moved
    return facts


def merge_run_order(metadata: str, facts: dict[str, Any]) -> str:
    """Set the runner-owned ``run_order`` key, dropping any value the script's result held."""
    try:
        parsed: object = json.loads(metadata) if metadata else {}
    except (json.JSONDecodeError, TypeError):
        parsed = metadata
    if isinstance(parsed, dict):
        if not facts and RUN_ORDER_KEY not in parsed:
            return metadata
        parsed.pop(RUN_ORDER_KEY, None)
        if facts:
            parsed[RUN_ORDER_KEY] = facts
        return json.dumps(parsed)
    if not facts:
        return metadata
    return json.dumps({RUN_ORDER_KEY: facts, "script_result": parsed})


#: Where the workaround is written down.
CLOCK_DOC = "https://github.com/maraxen/bathos/blob/main/docs/clock-steps.md"


def check_clock(seconds: float = 10.0) -> dict[str, Any]:
    """Sample the wall clock against the boot clock for *seconds* (``bth doctor --clock``)."""
    watch = ClockWatch()
    deadline = watch.start_boot_s + seconds
    while boot_s() < deadline:
        time.sleep(SAMPLE_INTERVAL_S)
        watch.sample()
    jump = watch.jump_s()
    if jump:
        message = (
            f"the wall clock stepped by {jump} s while sampled. New runs cannot be ordered by "
            "time until it is fixed. On WSL2 the likely cause is a wrong Windows clock that "
            "fights systemd-timesyncd: correct it in Windows (Settings, Time and language, Date "
            "and time, Sync now), then run `bth doctor --clock` again. Elsewhere, check the "
            f"machine's time service. See {CLOCK_DOC}."
        )
    else:
        message = (
            f"no step over {STEP_TOLERANCE_S} s seen in {seconds} s of sampling; a slower or "
            "rarer step would not be seen"
        )
    return {
        "steady": not jump,
        "jump_s": jump,
        "sampled_s": seconds,
        "samples": watch.samples,
        "message": message,
    }
