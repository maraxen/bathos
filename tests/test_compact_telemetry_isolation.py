"""Regression tests for Debt #4088: BTH_LOG_DIR telemetry isolation from .bth/log compaction."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bathos.compact import compact
from bathos.runlog.envelope import build_envelope
from bathos.runlog.ingest import run_ingest
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, read_project_id, register_main_root


def _init_git_project(root: Path, slug: str = "demo") -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\n', encoding="utf-8")
    (root / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
    assign_project_id(root)
    pid = read_project_id(root / ".bth.toml")
    assert pid is not None
    register_main_root(root)
    return root, pid


def _reset_telemetry_state() -> None:
    import bathos.telemetry as tel

    tel._shutdown()
    tel._INITIALIZED = False
    tel._listener = None
    tel._queue = None
    tel._handlers.clear()
    tel._lazy_init_warning_shown = False
    tel._DEFAULT_LOG_DIR = None
    try:
        from cisternal.telemetry.pipeline import shutdown_pipeline

        shutdown_pipeline()
    except ImportError:
        pass


def test_bth_log_dir_pointing_into_runlog_is_isolated_legacy_and_cisternal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """BTH_LOG_DIR pointing to .bth/log or .bth/log-mirror must never write events.*.jsonl there."""
    import bathos.telemetry as tel

    repo = tmp_path / "repo"
    runlog_dir = repo / ".bth" / "log"
    runlog_dir.mkdir(parents=True)
    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir()

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    monkeypatch.setenv("BTH_LOG_DIR", str(runlog_dir))
    monkeypatch.delenv("CISTERNAL_TELEMETRY", raising=False)

    # 1. Legacy pipeline isolates away from .bth/log
    _reset_telemetry_state()
    try:
        tel.init_telemetry()
        tel.event("test.isolated_legacy", ok=True)
        tel._shutdown()
        assert list(runlog_dir.glob("events.*.jsonl")) == []
        assert list((cat_dir / "logs").glob("events.*.jsonl"))
        assert "isolating telemetry" in capsys.readouterr().err
    finally:
        _reset_telemetry_state()

    # 2. Cisternal cutover pipeline also isolates away from .bth/log-mirror
    pytest.importorskip("cisternal")
    mirror_dir = tmp_path / "home" / ".bth" / "log-mirror" / "proj1"
    mirror_dir.mkdir(parents=True)
    monkeypatch.setenv("BTH_LOG_DIR", str(mirror_dir))
    monkeypatch.setenv("CISTERNAL_TELEMETRY", "bathos")
    try:
        tel.init_telemetry()
        tel.event("test.isolated_cisternal", ok=True)
        _reset_telemetry_state()
        assert list(mirror_dir.glob("events.*.jsonl")) == []
        assert list((cat_dir / "logs").glob("events.*.jsonl"))
    finally:
        _reset_telemetry_state()

    # 3. Negative control: explicit log_dir inside .bth/log fails closed
    with pytest.raises(ValueError, match="Hard Invariant B3-3"):
        tel.init_telemetry(log_dir=runlog_dir)
    with pytest.raises(ValueError, match="Hard Invariant B3-3"):
        from bathos.telemetry_bridge import init_via_cisternal

        monkeypatch.setenv("CISTERNAL_TELEMETRY", "bathos")
        init_via_cisternal(log_dir=runlog_dir)


def test_compact_skips_diagnostic_telemetry_files_zero_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bth compact / run_ingest must skip events.*.jsonl telemetry files with quarantined == 0."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir()
    cutover_marker_path(cat_dir).write_text(
        json.dumps({"at": "2026-01-01T00:00:00Z", "bathos": "test", "attempt": "1", "segments": []}),
        encoding="utf-8",
    )

    repo, pid = _init_git_project(tmp_path / "repo")
    log_dir = repo / ".bth" / "log"
    log_dir.mkdir(parents=True, exist_ok=True)

    # Pre-existing cisternal/bathos diagnostic telemetry file in .bth/log (lacks envelope 'v', 'eid', etc.)
    telemetry_file = log_dir / "events.engaging01.12345.jsonl"
    telemetry_file.write_text(
        json.dumps(
            {
                "ts": "2026-12-01T00:00:00.000000+00:00",
                "level": "info",
                "pid": 12345,
                "host": "engaging01",
                "surface": "run",
                "event": "run.start",
                "msg": "",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Valid runlog event segment alongside it
    ev1 = build_envelope(
        kind="run.started",
        entity=["run-4088"],
        data={
            "project_slug": "demo",
            "command": "python exp.py",
            "argv": ["python", "exp.py"],
            "git_hash": "abc",
            "git_branch": "main",
            "git_dirty": False,
            "campaign_id": None,
            "agent_mode": "manual",
        },
        main_root=repo,
        worktree_root=repo,
        project="demo",
        project_id=pid,
        writer="w1",
        seq=1,
        ts="2026-12-01T00:00:01.000000Z",
        eid="e-4088-1",
    )
    (log_dir / "host.1.1.jsonl").write_text(json.dumps(ev1, sort_keys=True) + "\n", encoding="utf-8")

    res = compact(cat_dir)
    assert res.log_mode is True
    assert res.ingested == 1
    assert res.quarantined == 0

    # Negative control: an actual malformed non-telemetry runlog file is still quarantined
    (log_dir / "corrupt_seg.jsonl").write_text(json.dumps({"not_an_envelope": True}) + "\n", encoding="utf-8")
    report = run_ingest(cat_dir)
    assert report.quarantined == 1
