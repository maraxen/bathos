"""Shadow pre-commit check: judgement-bearing declaration blocks without a ``judgement_id`` (WP14).

Spec §3.6, §3.9 and §3.10 name three places a judgement is required:

- every ``[[use]]`` (with ``negative_control`` and ``precedent``);
- every ``[[waiver]]`` (with ``reason_code`` and ``reason_text``);
- every ``[[tolerance]]`` whose ``basis`` is ``owner_stated``.

Both the array form (``[[use]]``) and the table form (``[use]``) are read. This check only reports.
It never blocks a commit (shadow mode): :func:`judgement_shadow_flags` returns the flags, and
``bth judgement check`` prints them and exits 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _has_judgement_id(block: Mapping[str, Any]) -> bool:
    value = block.get("judgement_id")
    return isinstance(value, str) and bool(value.strip())


def _blocks(declaration: Mapping[str, Any], name: str) -> list[tuple[str, Any]]:
    """``(path, block)`` pairs for a block name, in array form or table form."""
    raw = declaration.get(name)
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        return [(name, raw)]
    if isinstance(raw, list):
        return [(f"{name}[{i}]", block) for i, block in enumerate(raw)]
    return [(name, raw)]


def judgement_shadow_flags(declaration: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return one flag per judgement-bearing block that lacks a ``judgement_id``.

    Each flag is ``{"path", "block", "message"}``. An empty list means nothing to report. A block
    that is not a table is flagged too, because no judgement_id can be read from it.
    """
    flags: list[dict[str, str]] = []
    for name in ("use", "waiver"):
        for path, block in _blocks(declaration, name):
            if not isinstance(block, Mapping):
                flags.append({"path": path, "block": name, "message": f"[[{name}]] is not a table"})
            elif not _has_judgement_id(block):
                flags.append({"path": path, "block": name, "message": f"[[{name}]] has no judgement_id (spec §10.2)"})
    for path, block in _blocks(declaration, "tolerance"):
        if not isinstance(block, Mapping):
            flags.append({"path": path, "block": "tolerance", "message": "[[tolerance]] is not a table"})
        elif block.get("basis") == "owner_stated" and not _has_judgement_id(block):
            flags.append(
                {
                    "path": path,
                    "block": "tolerance",
                    "message": "[[tolerance]] with basis owner_stated has no judgement_id (spec §3.9)",
                }
            )
    return flags
