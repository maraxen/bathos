"""`bth verify` after the switch to the run log (0.24.1rc1 trial, B1).

The switch renames bathos.db to bathos.db.frozen, so a missing bathos.db is the expected state.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from bathos.cli_cyclopts import app
from bathos.mcp import outputs_summary_tool, verify_tool
from bathos.repair import scan
from bathos.verify import verify_warm


def _cli(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = 0
    try:
        app(args, exit_on_error=False)
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "catalog"
    path.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(path))
    monkeypatch.delenv("BTH_LOG_MODE", raising=False)
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    return path


def _switch_to_log(capsys: pytest.CaptureFixture[str]) -> None:
    _, out, _ = _cli(["migrate", "--to-log", "--no-scheduler"], capsys)
    sha = re.search(r"--accept-residual (\w+)", out)
    assert sha, out
    code, out, err = _cli(
        ["migrate", "--to-log", "--no-scheduler", "--accept-residual", sha.group(1)], capsys
    )
    assert code == 0, out + err


def test_verify_passes_after_the_switch(catalog: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _switch_to_log(capsys)
    assert not (catalog / "bathos.db").exists()

    for args in (["verify"], ["verify", "--tier", "warm"]):
        code, out, err = _cli(args, capsys)
        assert code == 0, out + err
        warm = next(r for r in json.loads(out)["results"] if r["tier"] == "warm")
        assert warm["ok"] and warm["errors"] == []
        (line,) = warm["warnings"]
        assert "not applicable in log mode" in line and "runlog" in line
        assert "bth compact" not in out + err

    assert verify_tool(tier="warm")["ok"]
    assert verify_tool()["ok"]
    assert scan(catalog, tier="warm") == ([], [])


def test_a_bathos_db_present_in_log_mode_is_still_checked(
    catalog: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _switch_to_log(capsys)
    (catalog / "bathos.db").write_bytes(b"not a database" * 100)

    result = verify_warm(catalog)

    assert not result.ok and result.errors


def test_empty_leftover_bathos_db_is_not_answered_with_compact(
    catalog: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Compact does not fill bathos.db in log mode, so it must not be advised."""
    from bathos.catalog import write_run
    from bathos.compact import compact
    from bathos.schema import Run

    compact(catalog)  # an empty legacy bathos.db
    leftover = (catalog / "bathos.db").read_bytes()
    _switch_to_log(capsys)
    (catalog / "bathos.db").write_bytes(leftover)
    write_run(Run(project_slug="p", command="x", argv=["x"], git_hash="0", git_branch="m", git_dirty=False), catalog)

    result = verify_warm(catalog)

    assert result.warnings
    assert not any("bth compact" in w for w in result.warnings), result.warnings


@pytest.mark.usefixtures("catalog")
def test_classic_mode_still_requires_bathos_db_and_compact_makes_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = _cli(["verify"], capsys)
    assert code == 1 and "bathos.db not found" in err and "bth compact" in err
    assert _cli(["compact"], capsys)[0] == 0
    code, out, err = _cli(["verify"], capsys)
    assert code == 0, out + err


@pytest.mark.parametrize("since", [None, "7d"])
def test_outputs_summary_reads_the_log_index(
    catalog: Path, capsys: pytest.CaptureFixture[str], since: str | None
) -> None:
    from datetime import UTC, datetime, timedelta

    from bathos.runlog.emit import emit_event, run_event_data
    from bathos.runlog.ingest import run_ingest
    from bathos.schema import Run

    _switch_to_log(capsys)
    metadata = json.dumps([{"path": "/o", "size_bytes": 5, "status": "present"}])
    for age, project in ((1, "new"), (30, "old")):
        run = Run(
            project_slug=project,
            command="x",
            argv=["x"],
            git_hash="0",
            git_branch="m",
            git_dirty=False,
            timestamp=datetime.now(UTC) - timedelta(days=age),
        )
        data = {**run_event_data(run), "project_slug": project}
        emit_event(kind="run.started", entity=[run.id], data=data)
        emit_event(
            kind="run.outputs_hashed", entity=[run.id], data={"output_metadata": metadata}
        )
    run_ingest(catalog)

    result = outputs_summary_tool(since=since)

    assert "note" not in result, result
    expected = {"new"} if since else {"new", "old"}
    assert {r["project"] for r in result["rows"]} == expected
