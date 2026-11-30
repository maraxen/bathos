"""Compared-call records for cell-evidence fixtures, built by the real ``compared_call`` API (WP12c).

``cell_evidence.v1`` requires a record for each side that runs. Fixtures get them the way a script
does: a call through ``compared_call`` on each side. They do not share digests with the arrays the
fixture stores. G25 (WP05c) compares digests, so fixtures that need a mismatch set it up there.
"""

from __future__ import annotations

from typing import Any

from bathos.parity.compared_call import compared_call


def _entry(x: Any) -> Any:
    return x


def both_sides() -> list[dict[str, Any]]:
    """One record per side, as ``ours`` and ``reference`` would write them."""
    records: list[dict[str, Any]] = []
    for side in ("ours", "reference"):
        with compared_call(side=side, frameworks=["none"]) as cc:
            cc.call(_entry, 0)
        records.extend(cc.records)
    return records
