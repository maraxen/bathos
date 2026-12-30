"""The state of the frameworks that a declaration names, as the evidence records it per call.

``snapshot`` runs in the child process of a ``python_callable`` adapter, after the call, and reads
only loaded modules. A framework whose state cannot be told is ``absent`` with the reason.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

FRAMEWORKS = ("jax", "torch", "numpy")
NOT_SEEN = "not recorded, parity-run records numpy only, and only for a python_callable adapter"
NOT_READ = "not recorded, only bathos's compared_call (in a script) reads the state of jax and torch"
OLDER_UNIT = "parity-run did not record it for this unit; run again without --resume"


def snapshot(declared: Sequence[str]) -> dict[str, Any]:
    """One block per framework, in the form of ``bathos.parity.compared_call.runtime_snapshot``.

    ``numpy`` has no state to read beyond being loaded. That of ``jax`` and ``torch`` has many
    settings, which only bathos reads, and this package does not import bathos.
    """
    out = not_recorded(declared, NOT_READ)
    if "numpy" in declared:
        out["numpy"] = (
            {"status": "captured", "fields": {}}
            if "numpy" in sys.modules
            else _absent(declared, "numpy", "numpy was not loaded after the call")
        )
    return out


def _absent(declared: Sequence[str], framework: str, reason: str) -> dict[str, Any]:
    if framework not in declared:
        return {"status": "not_applicable"}
    return {"status": "absent", "reason": reason}


def not_recorded(declared: Sequence[str], reason: str) -> dict[str, Any]:
    """The blocks of a call whose program was not looked into."""
    return {fw: _absent(declared, fw, reason) for fw in FRAMEWORKS}


def problems(runtime: dict[str, Any]) -> list[str]:
    """Why the state of each declared framework is not known, one entry per framework."""
    return [
        f"{fw}: {block.get('reason') or block.get('status')}"
        for fw in FRAMEWORKS
        if (block := runtime.get(fw) or {}).get("status") not in ("captured", "not_applicable")
    ]


def is_complete(runtime: dict[str, Any]) -> bool:
    """Whether the state of every declared framework is known."""
    return not problems(runtime)
