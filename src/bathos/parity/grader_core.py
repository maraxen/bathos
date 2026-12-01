"""Grader core checks and the read-only context for context-taking overlay hooks (WP05a, spec 261123 §3.11.2).

This module owns the WP05a check codes G03, G05, G16 and G20. It also defines :class:`GradeContext`,
the read-only view a context-taking hook receives. The ledger is read once per grade, bounded by the
high-water mark recorded in the result, so ``grade --verify`` replays the same inputs after later
appends.

Everything here reads; nothing writes the parity store or the ledger.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from bathos.parity.ledger import ParityLedgerEntry, read_entries
from bathos.schema import Run

#: Check codes owned by this module (activated in grader.py through ``RING1_PART_A_ACTIVE_G_CODES``).
OWNED_G_CODES: frozenset[str] = frozenset({"G03", "G05", "G16", "G20"})


@dataclass(frozen=True)
class GradeContext:
    """Read-only inputs for a context-taking overlay hook.

    ``ledger_entries`` holds the parity ledger entries at or below ``ledger_high_water_mark``; it is
    empty when the mark is ``None``. ``runs_by_id`` is a read-only view of the runs the grade loaded.
    """

    record_id: str
    store_root: Path
    ledger_high_water_mark: str | None
    ledger_entries: tuple[ParityLedgerEntry, ...]
    runs_by_id: Mapping[str, Run] = field(default_factory=lambda: MappingProxyType({}))


def unprobed_assumption_ids(declaration: Mapping[str, Any]) -> list[str]:
    """Ids of the load-bearing ``[[assumption]]`` entries whose status is ``unprobed`` (spec §3.16).

    Read in declaration order. A non-table entry is skipped here: G01 refuses it at validation.
    """
    out: list[str] = []
    raw = declaration.get("assumption", [])
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("load_bearing") is True and entry.get("status") == "unprobed":
            out.append(str(entry.get("id", "")))
    return out


def g20_overlays(declaration: Mapping[str, Any]) -> list[str]:
    """The ``rests_on_unprobed:<id>`` overlays that every citing cell carries (G20, spec §3.16).

    The assumption block names no cells, so a load-bearing record-level assumption is cited by every
    planned cell of the record.
    """
    return [f"rests_on_unprobed:{aid}" for aid in unprobed_assumption_ids(declaration)]


def ledger_entries_upto(store_root: Path | str, mark: str | None) -> tuple[ParityLedgerEntry, ...]:
    """Parity ledger entries at or below *mark*, in append order.

    A ``None`` mark means the ledger was empty when the grade ran, so nothing is read. It must not
    fall through to :func:`read_entries`, which reads every entry when no bound is given.
    """
    if mark is None:
        return ()
    return tuple(read_entries(store_root, up_to=mark))


def build_grade_context(
    *,
    record_id: str,
    store_root: Path | str,
    ledger_high_water_mark: str | None,
    runs_by_id: Mapping[str, Run],
) -> GradeContext:
    """Assemble the read-only context for one grade."""
    return GradeContext(
        record_id=record_id,
        store_root=Path(store_root),
        ledger_high_water_mark=ledger_high_water_mark,
        ledger_entries=ledger_entries_upto(store_root, ledger_high_water_mark),
        runs_by_id=MappingProxyType(dict(runs_by_id)),
    )
