"""Judgement records for the declaration scaffold's placeholder ids (WP05a, G16).

The scaffold's ``[[use]]`` and owner_stated ``[[tolerance]]`` carry judgement ids. G16 needs a judgement
record for each block a cell rests on, so a store that declares the scaffold records these two.

:func:`install_declare_seed` wraps a test module's ``declare_parity_record`` so every declare seeds them.
A test that must show a *missing* judgement calls the real declare from ``bathos.parity.declare`` instead.
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bathos.parity.judgement import append_judgement, judgement_root
from bathos.parity.ledger import read_entries

SCAFFOLD_USE_JUDGEMENT = "jdg_0000000000000001"
SCAFFOLD_TOLERANCE_JUDGEMENT = "jdg_0000000000000002"

_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "specification-specialist",
    "model": "claude-model-x",
    "session_id": "sess-1",
    "dispatch_id": "dsp_0000000000000001",
    "agent_id": "agt-1",
}

_USE_RECORD: dict[str, Any] = {
    "id": SCAFFOLD_USE_JUDGEMENT,
    "step": "choose_metric",
    "subject": "use:score-main",
    "choice": "max_abs_diff within the declared tolerance",
    "rationale": "The comparison is elementwise, so the maximum absolute difference is what the tolerance bounds.",
    "alternatives": [{"option": "spearman_rho >= 0.98", "why_set_aside": "rank only; values are compared"}],
    "wrong_if": "the tolerance hides a systematic offset that the maximum does not show",
    "actor": _ACTOR,
    "created_at": "2026-11-30T10:00:00+00:00",
}

_TOLERANCE_RECORD: dict[str, Any] = {
    "id": SCAFFOLD_TOLERANCE_JUDGEMENT,
    "step": "set_tolerance",
    "subject": "tolerance:f32-owner",
    "choice": "atol = 1e-4, rtol = 1e-4",
    "rationale": "The owner states the float32 floor for the model outputs.",
    "wrong_if": "the owner's floor is looser than the observed float32 noise",
    "actor": _ACTOR,
    "created_at": "2026-11-30T10:00:00+00:00",
}


def seed_scaffold_judgements(store_root: Path | str) -> None:
    """Record the two scaffold judgements in *store_root*, once each. Idempotent."""
    recorded = {e.record_id for e in read_entries(judgement_root(store_root))}
    for record in (_USE_RECORD, _TOLERANCE_RECORD):
        if record["id"] not in recorded:
            append_judgement(store_root, dict(record), mirror=None)


def install_declare_seed(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
    """Make *module*'s ``declare_parity_record`` seed the scaffold judgements into the store it declares."""
    real = module.declare_parity_record

    def declare_and_seed(decl_path: Any, *, parity_store: Any = None, **kwargs: Any) -> Any:
        result = real(decl_path, parity_store=parity_store, **kwargs)
        if parity_store is not None:
            seed_scaffold_judgements(parity_store)
        return result

    monkeypatch.setattr(module, "declare_parity_record", declare_and_seed)
