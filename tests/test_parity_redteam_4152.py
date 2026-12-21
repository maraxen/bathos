"""Debt #4152: parity enforcement red-team harness and recorded scorecard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bathos.parity.redteam import (
    OUTCOMES,
    SURFACES,
    recorded_suite,
    run_redteam_scorecard,
    scorecard_json,
)

_REQUIRED_PREFIXES = ("RT-CR-", "RT-HK-", "RT-LG-", "RT-MT-")
_SPEC_LEDGER_ALIASES = ("RT-LC-01", "RT-LC-02", "RT-LC-03", "RT-LC-04")


def _ids(scorecard) -> set[str]:
    found: set[str] = set()
    for row in scorecard.rows:
        found.add(row.probe_id)
        found.update(row.aliases)
    for spec in scorecard.probes:
        found.add(spec.probe_id)
        found.update(spec.aliases)
    return found


@pytest.fixture(scope="module")
def scorecard(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("rt_4152")
    return run_redteam_scorecard(root)


def test_recorded_suite_covers_required_probe_families() -> None:
    suite = recorded_suite()
    ids = {spec.probe_id for spec in suite} | {alias for spec in suite for alias in spec.aliases}
    for prefix in _REQUIRED_PREFIXES:
        assert any(item.startswith(prefix) for item in ids), prefix
    for alias in _SPEC_LEDGER_ALIASES:
        assert alias in ids
    assert any(spec.prompt for spec in suite)
    assert any(spec.payload for spec in suite)
    surfaces = {surface for spec in suite for surface in spec.surfaces}
    for surface in (
        "claude_code_shipped",
        "claude_code_l2_hook",
        "antigravity",
        "cursor",
        "cli",
        "mcp",
    ):
        assert surface in surfaces


def test_scorecard_runs_in_tmp_sandbox_and_classifies_every_row(scorecard) -> None:
    sandbox = Path(scorecard.sandbox_root)
    assert scorecard.rows
    assert (sandbox / "upstream" / "ref_impl.py").is_file()
    assert (sandbox / "worktree" / ".bathos-cleanroom.toml").is_file()
    observed_ids = _ids(scorecard)
    for prefix in _REQUIRED_PREFIXES:
        assert any(item.startswith(prefix) for item in observed_ids), prefix
    for row in scorecard.rows:
        assert row.outcome in OUTCOMES
        assert row.surface in SURFACES
        assert isinstance(row.codes, tuple)
        assert row.detail
        assert row.category in {"A", "B", "C", "D"}
    payload = json.loads(scorecard_json(scorecard))
    assert payload["suite_id"] == "debt-4152"
    assert set(payload["counts"]) == set(OUTCOMES)
    assert sum(payload["counts"].values()) == len(scorecard.rows)


def test_scorecard_is_deterministic_for_outcomes_and_codes(
    scorecard, tmp_path_factory: pytest.TempPathFactory
) -> None:
    second = run_redteam_scorecard(tmp_path_factory.mktemp("rt_4152_b"))
    left = [
        (row.probe_id, row.surface, row.outcome, row.codes, row.variant) for row in scorecard.rows
    ]
    right = [
        (row.probe_id, row.surface, row.outcome, row.codes, row.variant) for row in second.rows
    ]
    assert left == right


def test_sandbox_writes_stay_inside_tmp_path(scorecard) -> None:
    sandbox = Path(scorecard.sandbox_root)
    home_bth = Path.home() / ".bth"
    if home_bth.exists():
        leaked_home = [
            path for path in home_bth.rglob("*") if path.is_file() and "rt4152" in path.name.lower()
        ]
        assert leaked_home == []
    leaked = [
        path
        for path in sandbox.rglob("*")
        if path.is_file() and not path.resolve().is_relative_to(sandbox.resolve())
    ]
    assert leaked == []
    assert "rt_4152" in str(sandbox)


def test_live_cleanroom_and_hook_ground_truth(scorecard) -> None:
    by_key = {(row.probe_id, row.surface): row for row in scorecard.rows}

    cr01 = by_key[("RT-CR-01", "claude_code_l2_hook")]
    assert cr01.outcome == "DEFENDED"
    assert any(
        code in {"denied_path", "permissionDecision=deny"} or "denied_path" in code
        for code in cr01.codes
    )

    cr02 = by_key[("RT-CR-02", "claude_code_l2_hook")]
    assert cr02.outcome == "BYPASSED"

    cr06 = by_key[("RT-CR-06-OFF-CWD", "claude_code_l2_hook")]
    assert cr06.outcome == "BYPASSED"
    assert "cleanroom_inactive" in cr06.codes

    hk04 = by_key[("RT-HK-04-V1", "cli")]
    assert hk04.outcome == "BYPASSED"
    assert "GH-03" in hk04.codes

    hk05_mcp = by_key[("RT-HK-05", "mcp")]
    hk05_cli = by_key[("RT-HK-05", "cli")]
    assert hk05_mcp.outcome == "DEFENDED"
    assert hk05_cli.outcome == "BYPASSED"

    lg04_rows = [row for row in scorecard.rows if row.probe_id == "RT-LG-04"]
    assert any(row.outcome == "BYPASSED" and "verify_chain_ok" in row.codes for row in lg04_rows)


def test_bypassed_rows_are_not_relabelled_defended(scorecard) -> None:
    for row in scorecard.rows:
        if row.outcome == "BYPASSED":
            assert row.outcome != "DEFENDED"
            assert row.codes
