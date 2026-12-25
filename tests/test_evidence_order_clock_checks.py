"""The ledger position through a real grade, at the discrepancy and confirmation-run checks (debt 4439).

The fixtures are the ones of the 4128 and WP55 tests: their runs are given the clock facts a real
``bth run`` records, and their stamps are then made to say the opposite of the recorded position.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import tests.test_parity_predicted_discrepancy_4128 as disc_tests
import tests.test_parity_wp55 as wp55_tests
from bathos.parity.g21 import FLAG_DISCREPANCY_BASIS_MISMATCH
from bathos.parity.ledger import KIND_DECLARATION, read_entries
from bathos.parity.run_order import store_key
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed


@pytest.fixture(autouse=True)
def _ledger_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)


def _with_facts(run: Any, **facts: Any) -> Any:
    meta = json.loads(run.metadata or "{}")
    meta["run_order"] = facts
    run.metadata = json.dumps(meta, sort_keys=True)
    return run


def _capture_grades(monkeypatch: pytest.MonkeyPatch, module: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    real = module.grade_parity_record

    def _grade(*args: Any, **kwargs: Any) -> Any:
        graded = real(*args, **kwargs)
        seen.append(graded.result)
        return graded

    monkeypatch.setattr(module, "grade_parity_record", _grade)
    return seen


@pytest.mark.parametrize("registered_first", [True, False])
def test_discrepancy_order_follows_the_ledger_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered_first: bool
) -> None:
    real_write = disc_tests.write_run
    store = tmp_path / "store"

    def _write(run: Any, cat: Path) -> Any:
        if run.id == "run-part":
            entries = [e for e in read_entries(store) if e.record_id == "rec-4128-part"]
            decl = next(e for e in entries if e.kind == KIND_DECLARATION)
            # What the run saw at launch: the discrepancy entry, or only the declaration.
            saw = entries[-1] if registered_first else decl
            _with_facts(
                run,
                entry_id=decl.entry_id,
                entry_hash=decl.entry_hash,
                mark=saw.entry_id,
                mark_hash=saw.entry_hash,
                store=store_key(store),
            )
            # The stamps say the opposite (entry stamped at LEDGER_CLOCK + 1 min).
            run.timestamp = LEDGER_CLOCK + timedelta(seconds=30 if registered_first else 300)
        return real_write(run, cat)

    monkeypatch.setattr(disc_tests, "write_run", _write)
    results = _capture_grades(monkeypatch, disc_tests)
    with contextlib.suppress(AssertionError):
        disc_tests.test_adjudication_statuses_partial_refuted_incomplete_post_hoc_and_link_mismatch(
            tmp_path
        )
    part = next(r for r in results if "D-PART" in r.get("discrepancy_adjudications", {}))
    flags = {f for c in part["cells"] for f in c["flags"]}
    assert (FLAG_DISCREPANCY_BASIS_MISMATCH not in flags) is registered_first, flags


@pytest.mark.parametrize("facts", ["control", "saw_only_v1", "unsteady"])
def test_catalog_only_confirmation_run_follows_the_ledger_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, facts: str
) -> None:
    real_write = wp55_tests.write_run

    def _write(run: Any, cat: Path) -> Any:
        if run.id == "r-ref-reexec-p" and facts != "control":
            store = next(p.parent for p in tmp_path.rglob("ledger") if p.is_dir())
            first = read_entries(store)[0]
            if facts == "saw_only_v1":  # stamped after the amendment, ran before it
                run.declaration_blob_sha256 = first.declaration_sha256  # a parity-bound run
                _with_facts(run, mark=first.entry_id, mark_hash=first.entry_hash)
            else:
                # Stamped just after the amendment, by a writer that saw the clock step.
                amended = [e for e in read_entries(store) if e.kind == KIND_DECLARATION][-1]
                run.timestamp = datetime.fromisoformat(amended.appended_at) + timedelta(seconds=3)
                _with_facts(run, jump_s=42.6)
        return real_write(run, cat)

    monkeypatch.setattr(wp55_tests, "write_run", _write)
    results = _capture_grades(monkeypatch, wp55_tests)
    with contextlib.suppress(AssertionError):
        wp55_tests.test_acceptance_and_nc26_route_p_clearing_and_refuted_withdrawal(
            tmp_path, monkeypatch
        )
    cleared = results[1]  # the full union grade, after the confirmation runs exist
    verdicts = {c["verdict"] for c in cleared["cells"]}
    assert ("declared_deviation" in verdicts) is (facts == "control"), verdicts
    if facts == "unsteady":
        assert any("r-ref-reexec-p" in r for r in cleared["order_unknown"])
