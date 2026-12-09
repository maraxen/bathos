"""Judgement records for the declaration scaffold's placeholder ids (WP05a, G16).

The scaffold's ``[[use]]`` and owner_stated ``[[tolerance]]`` carry judgement ids. G16 needs a judgement
record for each block a cell rests on, so a store that declares the scaffold records these two.

:func:`install_declare_seed` wraps a test module's ``declare_parity_record`` so every declare seeds them.
A test that must show a *missing* judgement calls the real declare from ``bathos.parity.declare`` instead.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bathos.parity.judgement import append_judgement, judgement_root
from bathos.parity.ledger import read_entries
from bathos.parity.schema import render_declaration_scaffold
from tests._parity_registry_seed import DEFAULT_TEST_REGISTRY_ID, seed_default_test_registry

SCAFFOLD_USE_JUDGEMENT = "jdg_a1b2c3d4e5f60001"
SCAFFOLD_TOLERANCE_JUDGEMENT = "jdg_a1b2c3d4e5f60002"

TEST_DUMP_SHA256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180"
TEST_REGISTRY_ID = DEFAULT_TEST_REGISTRY_ID
TEST_UPSTREAM_COMMIT = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
TEST_PRODUCER_RUN_ID = "run_prod_71c2"
TEST_REPO_URL = "https://github.com/bathos-tests/my-tool"
TEST_NEGATIVE_CONTROL_IMPL = "tests/parity/mutants.py::example_mutant@c4e8a1b93f27"

_ACTOR: dict[str, Any] = {
    "kind": "agent",
    "name": "specification-specialist",
    "model": "claude-model-x",
    "session_id": "sess-1",
    "dispatch_id": "dsp_a1b2c3d4e5f60001",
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
    "precedent": {"followed": ["seed_bland_altman_1986"], "departure_reason": ""},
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


def materialize_test_declaration(raw_toml: str) -> str:
    """Replace scaffold placeholders in *raw_toml* with realistic non-sentinel test values."""
    out = raw_toml
    out = out.replace("https://github.com/example/", "https://github.com/bathos-tests/")
    out = out.replace("https://example.com/", "https://bathos-tests.invalid/")
    out = out.replace(
        'dump_sha256 = "0000000000000000000000000000000000000000000000000000000000000000"',
        f'dump_sha256 = "{TEST_DUMP_SHA256}"',
    )
    out = out.replace(
        'registry_id = "0000000000000000000000000000000000000000000000000000000000000000"',
        f'registry_id = "{TEST_REGISTRY_ID}"',
    )
    out = out.replace('producer_run_id = "run_0000"', f'producer_run_id = "{TEST_PRODUCER_RUN_ID}"')
    out = out.replace(
        'upstream_commit = "0000000000000000000000000000000000000000"',
        f'upstream_commit = "{TEST_UPSTREAM_COMMIT}"',
    )
    out = out.replace("example_mutant@deadbeef", "example_mutant@c4e8a1b93f27")
    out = out.replace("jdg_0000000000000001", SCAFFOLD_USE_JUDGEMENT)
    out = out.replace("jdg_0000000000000002", SCAFFOLD_TOLERANCE_JUDGEMENT)
    return out


def render_test_declaration(
    record_id: str,
    *,
    impl_name: str = "my-tool",
    impl_repo: str = TEST_REPO_URL,
    impl_licence: str = "MIT",
) -> str:
    """Render a non-placeholder ``*.parity.bth.toml`` declaration for test fixtures."""
    return materialize_test_declaration(
        render_declaration_scaffold(
            record_id,
            impl_name=impl_name,
            impl_repo=impl_repo,
            impl_licence=impl_licence,
        )
    )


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
        if parity_store is not None:
            try:
                raw_text = Path(decl_path).read_text(encoding="utf-8")
            except OSError:
                raw_text = ""
            if SCAFFOLD_USE_JUDGEMENT in raw_text or SCAFFOLD_TOLERANCE_JUDGEMENT in raw_text:
                seed_scaffold_judgements(parity_store)
        result = real(decl_path, parity_store=parity_store, **kwargs)
        if parity_store is not None:
            seed_scaffold_judgements(parity_store)
            try:
                parsed = tomllib.loads(Path(decl_path).read_text(encoding="utf-8"))
                decl_reg_id = str((parsed.get("registry") or {}).get("registry_id", "")).strip().lower()
            except Exception:
                decl_reg_id = ""
            if decl_reg_id == TEST_REGISTRY_ID:
                seed_default_test_registry(parity_store)
        return result

    monkeypatch.setattr(module, "declare_parity_record", declare_and_seed)
