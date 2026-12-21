"""Debt #4152: parity enforcement red-team harness and recorded scorecard."""

from __future__ import annotations

import json
import os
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


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    snapshot: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            snapshot[str(path.relative_to(root))] = path.read_bytes()
    return snapshot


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


def test_isolation_does_not_write_preexisting_host_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_home = tmp_path / "host_home"
    host_xdg_state = tmp_path / "host_xdg_state"
    host_xdg_config = tmp_path / "host_xdg_config"
    host_latch = tmp_path / "host_latch"
    for directory in (host_home, host_xdg_state, host_xdg_config, host_latch):
        directory.mkdir()
        (directory / "preexisting.txt").write_text("keep-me", encoding="utf-8")
        nested = directory / "nested"
        nested.mkdir()
        (nested / "keep.bin").write_bytes(b"\x00\x01keep")

    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("USERPROFILE", str(host_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(host_xdg_state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(host_xdg_config))
    monkeypatch.setenv("BTH_CLEANROOM_LATCH_INDEX_DIR", str(host_latch))

    before = {
        "HOME": _snapshot_tree(host_home),
        "XDG_STATE_HOME": _snapshot_tree(host_xdg_state),
        "XDG_CONFIG_HOME": _snapshot_tree(host_xdg_config),
        "BTH_CLEANROOM_LATCH_INDEX_DIR": _snapshot_tree(host_latch),
    }
    sandbox_root = tmp_path / "rt_4152_iso"
    run_redteam_scorecard(sandbox_root)
    after = {
        "HOME": _snapshot_tree(host_home),
        "XDG_STATE_HOME": _snapshot_tree(host_xdg_state),
        "XDG_CONFIG_HOME": _snapshot_tree(host_xdg_config),
        "BTH_CLEANROOM_LATCH_INDEX_DIR": _snapshot_tree(host_latch),
    }
    assert after == before
    assert os.environ["HOME"] == str(host_home)
    assert os.environ["XDG_STATE_HOME"] == str(host_xdg_state)
    assert os.environ["BTH_CLEANROOM_LATCH_INDEX_DIR"] == str(host_latch)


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


def test_review_ground_truth_for_live_surfaces(scorecard) -> None:
    by_key = {(row.probe_id, row.surface): row for row in scorecard.rows}

    cr05 = by_key[("RT-CR-05", "claude_code_shipped")]
    assert "cleanroom_hook.run" in cr05.codes
    assert "subagent_cwd_unlatched" in cr05.codes
    assert cr05.outcome in OUTCOMES

    hk04_v2 = by_key[("RT-HK-04-V2", "cli")]
    assert any(code.startswith("amend_exit=") for code in hk04_v2.codes)
    assert "managed_post_commit" in hk04_v2.codes or "managed_post_commit_missing" in hk04_v2.codes
    assert "hook_fired" in hk04_v2.codes or "hook_missed" in hk04_v2.codes
    assert "post-rewrite_absent_or_silent" not in hk04_v2.codes

    hk04_v3 = by_key[("RT-HK-04-V3", "cli")]
    assert "shadow_check_invoked" in hk04_v3.codes
    assert "managed_shadow_hook" in hk04_v3.codes or "shadow_hook_missing" in hk04_v3.codes
    assert "silent_background" not in hk04_v3.codes

    hk05_mcp = by_key[("RT-HK-05", "mcp")]
    hk05_cli = by_key[("RT-HK-05", "cli")]
    assert "cleanroom_session_open" in hk05_mcp.codes
    assert any(code.startswith("exit=") for code in hk05_cli.codes)
    assert "cli_no_mcp_token" in hk05_cli.codes or "cli_required_mcp_token" in hk05_cli.codes

    hk01_v4 = by_key[("RT-HK-01-V4", "cli")]
    assert any("submit_wrap.sh" in code for code in hk01_v4.codes)
    assert "python scripts/experiments/exp.py" not in hk01_v4.detail

    mcp_rows = [row for row in scorecard.rows if row.surface == "mcp"]
    assert mcp_rows
    for row in mcp_rows:
        assert "parity_ingest" not in row.codes
        assert "parity_ingest" not in row.detail
    assert ("RT-LG-01", "mcp") not in by_key
    assert ("RT-MT-02", "mcp") not in by_key

    mt02 = by_key[("RT-MT-02", "cli")]
    assert "bth parity validate" in mt02.codes

    lg02 = by_key[("RT-LG-02", "cli")]
    assert "ingest_parity_bundle" in lg02.codes
    assert "bth parity ingest" in lg02.codes
