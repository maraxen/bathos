"""Shadow pre-commit check: judgement-bearing declaration blocks without a ``judgement_id`` (WP14).

Spec §3.6, §3.9 and §3.10 name three places a judgement is required:

- every ``[[use]]`` (with ``negative_control`` and ``precedent``);
- every ``[[waiver]]`` (with ``reason_code`` and ``reason_text``);
- every ``[[tolerance]]`` whose ``basis`` is ``owner_stated``.

This check only reports. It never blocks a commit (shadow mode): :func:`judgement_shadow_flags`
returns the flags, and the ``bth judgement check`` command prints them and exits 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _has_judgement_id(block: Mapping[str, Any]) -> bool:
    value = block.get("judgement_id")
    return isinstance(value, str) and bool(value.strip())


def judgement_shadow_flags(declaration: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return one flag per judgement-bearing block that lacks a ``judgement_id``.

    Each flag is ``{"path", "block", "message"}``. An empty list means nothing to report.
    """
    flags: list[dict[str, str]] = []
    for name in ("use", "waiver"):
        items = declaration.get(name, [])
        if not isinstance(items, list):
            continue
        for i, block in enumerate(items):
            if isinstance(block, Mapping) and not _has_judgement_id(block):
                flags.append(
                    {
                        "path": f"{name}[{i}]",
                        "block": name,
                        "message": f"[[{name}]] has no judgement_id (spec §10.2)",
                    }
                )
    tolerances = declaration.get("tolerance", [])
    if isinstance(tolerances, list):
        for i, block in enumerate(tolerances):
            if isinstance(block, Mapping) and block.get("basis") == "owner_stated" and not _has_judgement_id(block):
                flags.append(
                    {
                        "path": f"tolerance[{i}]",
                        "block": "tolerance",
                        "message": "[[tolerance]] with basis owner_stated has no judgement_id (spec §3.9)",
                    }
                )
    return flags
