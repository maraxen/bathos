"""A controllable ledger clock for the grader-side tests (WP05a, G03).

The parity ledger stamps each entry with ``datetime.now(UTC)`` (``bathos.parity.ledger``, append_entry).
G03 compares that stamp with a run row's start time, so a test that depends on wall-clock order between
its declare and its run writes is not deterministic. :func:`freeze_ledger_clock` pins the ledger's stamp.
:func:`set_ledger_clock` moves it, so a test can declare an amendment after a run that it made earlier.

Only the ledger's clock is pinned. Run rows keep the timestamps the test gives them.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import bathos.parity.ledger as ledger

#: The stamp every ledger entry gets at the start of a test that freezes the clock.
LEDGER_CLOCK: datetime = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

_current: list[datetime] = [LEDGER_CLOCK]


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return _current[0] if tz is None else _current[0].astimezone(tz)


def freeze_ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every entry appended for the rest of this test carry the current ledger clock (LEDGER_CLOCK first)."""
    _current[0] = LEDGER_CLOCK
    monkeypatch.setattr(ledger, "datetime", _FrozenDatetime)


def set_ledger_clock(at: datetime) -> None:
    """Stamp the next ledger entries with *at*. Requires :func:`freeze_ledger_clock` in the same test."""
    if at.tzinfo is None:
        raise ValueError("ledger clock must be timezone-aware")
    _current[0] = at
