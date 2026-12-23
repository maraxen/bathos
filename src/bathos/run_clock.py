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


def run_order_facts(watch: ClockWatch, witness: dict[str, Any] | None) -> dict[str, Any]:
    """What a run records about its order.

    A parity-bound run (*witness* given) records the ledger position it read at launch and its
    boot clock interval. Any run records a clock step it saw. Otherwise: nothing.
    """
    facts: dict[str, Any] = {}
    jump = watch.jump_s()
    if witness is not None:
        facts.update(witness)
        facts.update(
            {
                "boot_id": boot_id(),
                "start_boot_s": round(watch.start_boot_s, 3),
                "end_boot_s": round(boot_s(), 3),
            }
        )
    if jump:
        facts["jump_s"] = jump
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
CLOCK_DOC = "docs/clock-steps.md"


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
            f"the wall clock stepped by {jump} s while sampled. Likely cause on WSL2: the Windows "
            "clock is wrong and fights systemd-timesyncd. New runs cannot be ordered by time "
            f"until it is fixed. See {CLOCK_DOC}."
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
