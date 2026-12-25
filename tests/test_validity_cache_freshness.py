"""The validity cache must never be trusted when it does not match the catalog.

In log mode `events` is a view, so the old inputs hash's `max(rowid)` raised, one
`except` swallowed it, and every later database input dropped out of the hash. A cache
built before a supersession therefore "matched" forever and `ls`/`find` kept listing the
superseded run.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from bathos import config as bathos_config
from bathos import validity
from bathos.catalog import write_run
from bathos.index import connect_read
from bathos.mcp import find_runs_tool, list_runs_tool, run_sql_tool
from bathos.query import find_runs, list_runs, run_sql
from bathos.runlog import project_id
from bathos.runlog.emit import emit_event, run_event_data, unit_of_work
from bathos.runlog.ingest import ingest_after_write
from bathos.runlog.writer import reset_writers_for_test
from bathos.schema import Run
from bathos.supersession import add_supersession_edge
from bathos.validity import validity_cache_db_path
from tests.test_runner_slurm_ingest import _setup_project


@pytest.fixture(params=[True, False], ids=["log", "legacy"])
def log_mode(request) -> bool:
    return request.param


def _new_run(**extra) -> Run:
    fields = {
        "id": str(uuid.uuid4()),
        "project_slug": "testproj",
        "command": "true",
        "argv": ["true"],
        "git_hash": "unknown",
        "git_branch": "main",
        "git_dirty": False,
        "timestamp": datetime.now(UTC),
        "duration_s": 1.0,
        "exit_code": 0,
        "status": "completed",
        "output_paths": [],
        "tags": [],
    }
    return Run(**{**fields, **extra})


def _record_runs(cat_dir: Path, *, log: bool) -> list[str]:
    """Three finished runs of `testproj`, written as `bth run` records them. No script is
    run: these tests are about the reads."""
    runs = [_new_run() for _ in range(3)]
    if log:
        with unit_of_work(cat_dir):
            for run in runs:
                emit_event(kind="run.finished", entity=[run.id], data=run_event_data(run))
        ingest_after_write(cat_dir)
    else:
        from bathos.compact import compact

        for run in runs:
            write_run(run, cat_dir)
        compact(cat_dir)
    return [run.id for run in runs]


# Building a catalog is slow, so it is built once per storage mode. Events record absolute roots, so each test gets the
# snapshot restored at the path it was built at rather than a copy elsewhere.
_TEMPLATES: dict[bool, tuple[Path, Path, list[str]]] = {}


def _forget_process_state() -> None:
    reset_writers_for_test()
    project_id._registered_this_process.clear()


def _use_home(mp: pytest.MonkeyPatch, home: Path) -> None:
    mp.setenv("HOME", str(home))
    mp.setattr(bathos_config, "PROJECTS_REGISTRY", home / ".bth" / "projects.toml")


def _build_template(base: Path, *, log: bool) -> tuple[Path, Path, list[str]]:
    work = base / "work"
    home = work / "home"
    home.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as mp:
        _use_home(mp, home)
        repo, cat_dir, script, _ = _setup_project(work, mp, log_mode=log)
        ids = _record_runs(cat_dir, log=log)
    _forget_process_state()
    shutil.copytree(work, base / "snapshot", symlinks=True)
    return base, script.relative_to(work), ids


@pytest.fixture
def _catalog(tmp_path_factory, monkeypatch):
    def restore(*, log: bool):
        _forget_process_state()
        if log not in _TEMPLATES:
            base = tmp_path_factory.mktemp("log" if log else "legacy")
            _TEMPLATES[log] = _build_template(base, log=log)
        base, script, ids = _TEMPLATES[log]
        work = base / "work"
        shutil.rmtree(work)
        shutil.copytree(base / "snapshot", work, symlinks=True)
        repo, cat_dir = work / "ws", work / "catalog"
        _use_home(monkeypatch, work / "home")
        monkeypatch.chdir(repo)
        monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(repo))
        monkeypatch.setenv("BTH_PROJECT_ROOT", str(repo))
        monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
        monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")
        return repo, cat_dir, work / script, list(ids)

    yield restore
    _forget_process_state()


def _current_ids(cat_dir: Path) -> set[str]:
    con = connect_read(cat_dir)
    try:
        return {r[0] for r in con.execute("SELECT id FROM runs_current").fetchall()}
    finally:
        con.close()


def _assert_hidden(
    cat_dir: Path, hidden: set[str], all_ids: list[str], *, every_surface: bool = False
) -> None:
    """Every surface reads through `connect_read`, and each read costs seconds on a loaded
    machine, so only the supersession tests ask all of them."""
    visible = set(all_ids) - hidden
    assert {r.id for r in list_runs(cat_dir)} == visible
    if not every_surface:
        return
    assert _current_ids(cat_dir) == visible
    assert {r.id for r in find_runs(cat_dir)} == visible
    for res in (
        list_runs_tool(catalog_dir=str(cat_dir)),
        find_runs_tool(catalog_dir=str(cat_dir)),
        list_runs_tool(catalog_dir=str(cat_dir), project="testproj"),
    ):
        assert {r["id"] for r in res["runs"]} == visible
        assert res["hidden_count"] == len(hidden)


def _emit(cat_dir: Path, kind: str, entity: str, data: dict) -> None:
    with unit_of_work(cat_dir):
        emit_event(kind=kind, entity=[entity], data=data)
    ingest_after_write(cat_dir)


def test_each_new_supersession_is_hidden_at_once(_catalog, log_mode):
    _, cat_dir, _, ids = _catalog(log=log_mode)
    _assert_hidden(cat_dir, set(), ids)  # builds the cache before any supersession

    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
    _assert_hidden(cat_dir, {ids[0]}, ids)

    add_supersession_edge("run", ids[1], "run", ids[2], "why", catalog_dir=cat_dir)
    _assert_hidden(cat_dir, {ids[0], ids[1]}, ids, every_surface=True)


@pytest.mark.parametrize("ledger", ["blast_radius", "archived"])
def test_ledger_hiding_reasons_are_picked_up_in_log_mode(_catalog, ledger):
    _, cat_dir, _, ids = _catalog(log=True)
    _assert_hidden(cat_dir, set(), ids)

    now = datetime.now(UTC).isoformat()
    rec = str(uuid.uuid4())
    if ledger == "blast_radius":
        _emit(
            cat_dir,
            "blast_radius.recorded",
            rec,
            {
                "id": rec,
                "entity_type": "run",
                "entity_id": ids[0],
                "from_state": None,
                "to_state": "affected",
                "anchor_kind": "commit",
                "anchor_value": "abc",
                "matched_files": None,
                "matched_clauses": None,
                "shadow_verdict": None,
                "match_reason": "m",
                "reason": "r",
                "amended_at": now,
            },
        )
    else:
        _emit(
            cat_dir,
            "archived_item.recorded",
            rec,
            {
                "record_id": rec,
                "id": rec,
                "event": "archived",
                "project_slug": "testproj",
                "run_ids": json.dumps([ids[0]]),
                "reason": "r",
                "recorded_at": now,
            },
        )
    _assert_hidden(cat_dir, {ids[0]}, ids)


@pytest.mark.parametrize("env", ["BTH_NO_INGEST", "SLURM_JOB_ID"])
def test_stale_cache_that_may_not_be_rewritten_still_hides(_catalog, monkeypatch, env):
    _, cat_dir, _, ids = _catalog(log=True)
    _assert_hidden(cat_dir, set(), ids)
    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
    stale = validity_cache_db_path(cat_dir).read_bytes()

    monkeypatch.setenv(env, "1")
    _assert_hidden(cat_dir, {ids[0]}, ids, every_surface=env == "BTH_NO_INGEST")
    assert validity_cache_db_path(cat_dir).read_bytes() == stale


def test_missing_cache_under_slurm_still_hides(_catalog, monkeypatch, log_mode):
    _, cat_dir, _, ids = _catalog(log=log_mode)
    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
    validity_cache_db_path(cat_dir).unlink(missing_ok=True)

    monkeypatch.setenv("SLURM_JOB_ID", "1")
    _assert_hidden(cat_dir, {ids[0]}, ids)
    assert not validity_cache_db_path(cat_dir).exists()


def test_uncomputable_validity_is_reported_not_silent(_catalog, monkeypatch):
    _, cat_dir, _, ids = _catalog(log=True)
    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
    validity_cache_db_path(cat_dir).unlink(missing_ok=True)

    def boom(*_, **__):
        raise RuntimeError("registry is broken")

    monkeypatch.setattr(validity, "resolve_validity", boom)

    for read in (
        lambda: list_runs(cat_dir),
        lambda: find_runs(cat_dir),
        lambda: run_sql("SELECT id FROM runs_current", cat_dir),
    ):
        with pytest.raises(Exception, match="validity could not be computed"):
            read()

    # Asking for everything still works, and says that nothing was checked.
    for res in (
        list_runs_tool(catalog_dir=str(cat_dir), include_superseded=True),
        find_runs_tool(catalog_dir=str(cat_dir), include_superseded=True),
    ):
        assert res["count"] == 3
        assert res["hidden_count"] is None
        assert "validity could not be computed" in res["notice"]
        assert {r["validity_state"] for r in res["runs"]} == {"unknown"}

    res = run_sql_tool(catalog_dir=str(cat_dir), sql="SELECT id FROM runs")
    assert res["hidden_count"] is None
    assert "validity could not be computed" in res["notice"]


def test_reads_without_a_write_do_not_rebuild(_catalog, tmp_path, monkeypatch):
    repo, cat_dir, _, ids = _catalog(log=True)
    slugless = _new_run(project_slug="")
    _emit(cat_dir, "run.finished", slugless.id, run_event_data(slugless))
    monkeypatch.delenv("BTH_WORKSPACE_ROOT")

    # Two checkouts of the same project, as two agents in two worktrees would see it.
    elsewhere = tmp_path / "other-worktree"
    (elsewhere / ".bth").mkdir(parents=True)

    cache = validity_cache_db_path(cat_dir)
    stamps = []
    for cwd in (repo, elsewhere, repo, elsewhere):
        monkeypatch.chdir(cwd)
        assert {r.id for r in list_runs(cat_dir)} == {*ids, slugless.id}
        stamps.append((cache.stat().st_ino, cache.stat().st_mtime_ns))
    assert len(set(stamps)) == 1, stamps


def test_new_defect_registry_is_applied_from_a_cwd_outside_the_project(
    _catalog, tmp_path, monkeypatch
):
    repo, cat_dir, _, ids = _catalog(log=True)
    _assert_hidden(cat_dir, set(), ids)

    instruments = repo / ".bth" / "instruments"
    instruments.mkdir(parents=True, exist_ok=True)
    (instruments / "testproj.toml").write_text(
        'package = "testproj"\n\n'
        "[[entries]]\n"
        'id = "D-1"\n'
        'severity = "void"\n'
        'predicate = { condition = "exit_code = 0" }\n'
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT")
    # The runs record no toolchain version, so the void defect marks them unverifiable.
    con = connect_read(cat_dir)
    try:
        states = con.execute("SELECT validity_state FROM validity_cache").fetchall()
    finally:
        con.close()
    assert states == [("unverifiable",)] * len(ids)


def test_a_change_to_output_metadata_alone_rebuilds_in_log_mode(_catalog):
    """The row hash leaves this column out, and a defect predicate may name it."""
    repo, cat_dir, _, ids = _catalog(log=True)
    run = _new_run(dependency_provenance=json.dumps({"testproj_version": "1.0"}))
    _emit(cat_dir, "run.finished", run.id, run_event_data(run))
    instruments = repo / ".bth" / "instruments"
    instruments.mkdir(parents=True, exist_ok=True)
    (instruments / "testproj.toml").write_text(
        'package = "testproj"\n\n'
        "[[entries]]\n"
        'id = "D-1"\n'
        'severity = "void"\n'
        'ranges = [{type = "ECOSYSTEM", events = [{introduced = "0"}, {fixed = "2.0"}]}]\n'
        "predicate = { condition = \"coalesce(output_metadata, '') LIKE '%bad%'\" }\n"
    )
    assert run.id in {r.id for r in list_runs(cat_dir)}  # builds the cache

    _emit(cat_dir, "run.outputs_hashed", run.id, {"output_metadata": '[{"sha256": "bad"}]'})

    assert {r.id for r in list_runs(cat_dir)} == set(ids)


def test_rebuild_keeps_the_other_tables_in_the_cache_file(_catalog):
    _, cat_dir, _, ids = _catalog(log=True)
    _current_ids(cat_dir)
    with duckdb.connect(str(validity_cache_db_path(cat_dir))) as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS telemetry_index (archive_path TEXT PRIMARY KEY, "
            "start_time TEXT, end_time TEXT, event_count BIGINT, sha256 TEXT, rotated_at TEXT)"
        )
        con.execute("INSERT INTO telemetry_index VALUES ('a', 's', 'e', 1, 'h', 'r')")
        con.execute(
            "INSERT OR REPLACE INTO version_cache VALUES ('/m', 'g', 'l', 'p', '1', NULL, 'x')"
        )

    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
    assert ids[0] not in _current_ids(cat_dir)

    with duckdb.connect(str(validity_cache_db_path(cat_dir)), read_only=True) as con:
        assert con.execute("SELECT archive_path FROM telemetry_index").fetchall() == [("a",)]
        assert con.execute(
            "SELECT resolved_version FROM version_cache WHERE main_root = '/m'"
        ).fetchall() == [("1",)]


_READER = """
import sys, time
from pathlib import Path
from bathos.query import list_runs
cat, old = Path(sys.argv[1]), sys.argv[2]
marker = cat / "superseded.done"
deadline = time.monotonic() + 60
after = 0
while after < 3 and time.monotonic() < deadline:
    written = marker.exists()
    ids = {r.id for r in list_runs(cat)}
    if written:
        assert old not in ids, "superseded run listed after the supersede returned"
        after += 1
assert after == 3, after
"""


def test_concurrent_readers_with_one_writer(_catalog):
    repo, cat_dir, _, ids = _catalog(log=True)
    _current_ids(cat_dir)
    readers = [
        subprocess.Popen(
            [sys.executable, "-c", _READER, str(cat_dir), ids[0]],
            cwd=repo,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)
        (cat_dir / "superseded.done").touch()
        for proc in readers:
            _, err = proc.communicate(timeout=90)
            assert proc.returncode == 0, err[-2000:]
    finally:
        for proc in readers:
            if proc.poll() is None:
                proc.kill()


def test_supersede_event_goes_to_the_owning_projects_log(_catalog, monkeypatch):
    repo, cat_dir, _, ids = _catalog(log=True)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT")

    edge = add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)

    in_project = "".join(p.read_text() for p in (repo / ".bth" / "log").rglob("*.jsonl"))
    assert edge.id in in_project


def test_supersede_by_id_prefix_hides_the_run(_catalog, log_mode):
    _, cat_dir, _, ids = _catalog(log=log_mode)

    edge = add_supersession_edge("run", ids[0][:8], "run", ids[2][:8], "why", catalog_dir=cat_dir)

    assert (edge.entity_id, edge.superseded_by_id) == (ids[0], ids[2])
    _assert_hidden(cat_dir, {ids[0]}, ids, every_surface=True)


def test_a_held_cache_lock_is_waited_for_once_per_command(_catalog, monkeypatch):
    _, cat_dir, _, ids = _catalog(log=True)
    _current_ids(cat_dir)
    add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)

    clock = [0.0]
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0],
        perf_counter=time.perf_counter,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
    )
    monkeypatch.setattr(validity, "time", fake_time)

    fd = os.open(validity.validity_cache_lock_path(cat_dir), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        res = list_runs_tool(catalog_dir=str(cat_dir))
    finally:
        os.close(fd)

    assert {r["id"] for r in res["runs"]} == {ids[1], ids[2]}
    assert res["hidden_count"] == 1
    assert 0 < clock[0] < 1.5 * validity._LOCK_WAIT_S


def test_supersede_event_is_not_written_into_another_projects_log(_catalog, tmp_path, monkeypatch):
    repo, cat_dir, _, ids = _catalog(log=True)
    monkeypatch.delenv("BTH_WORKSPACE_ROOT")
    monkeypatch.chdir(tmp_path)
    toml = repo / ".bth.toml"
    toml.write_text(toml.read_text().replace("testproj", "someoneelse"))

    edge = add_supersession_edge("run", ids[0], "run", ids[2], "why", catalog_dir=cat_dir)

    in_project = "".join(p.read_text() for p in (repo / ".bth" / "log").rglob("*.jsonl"))
    assert edge.id not in in_project
