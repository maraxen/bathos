"""Per-machine log sync with receipts (spec 261223_per-machine-log-sync-receipts).

A second home directory plays the remote machine. ``ssh`` is a script that runs the remote command
with that home, and the myxcel boundary (``pull_path``) is replaced by the same ``rsync`` flags
myxcel uses, so the transfer itself is real.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import duckdb
import pytest

from bathos.errors import MachineSyncError
from bathos.machine_sync import _machine_lock, machine_root, machine_status, sync_machine
from bathos.query import get_run, run_sql
from bathos.runlog.envelope import build_envelope, uuid7
from bathos.runlog.ingest import index_db_path, run_ingest

pytestmark = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")

PROJECT_A = "aaaaaaaa-0000-4000-8000-000000000001"
PROJECT_B = "bbbbbbbb-0000-4000-8000-000000000002"


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The remote home. ``box`` is the machine name."""
    home = tmp_path / "cluster-home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/bash\n"
        "while [[ $1 == -* ]]; do [[ $1 == -o ]] && shift 2 || shift; done\n"
        '[[ $1 == box ]] || { echo "unknown host $1" >&2; exit 255; }\n'
        f'shift\n[[ $1 == -- ]] && shift\nHOME={home} exec bash -c "$*"\n',
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")

    def pull(remote: str, remote_path: str, local_dest: str) -> None:
        assert remote == "box"
        src = remote_path.replace("~", str(home), 1)
        subprocess.run(["rsync", "-azP", "--safe-links", src, local_dest], check=True)

    monkeypatch.setattr("bathos.cluster.pull_path", pull)
    return home


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "catalog"
    path.mkdir()
    monkeypatch.setenv("BTH_CATALOG_DIR", str(path))
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    return path


def _write_run(
    home: Path, project_id: str, run_id: str, *, finish: bool = True, started: str = "2026-12-20"
) -> Path:
    """Append one run's events to a new segment in *home*'s mirror, as a cluster job would."""
    stem = f"node1.{run_id}.1"
    path = home / ".bth" / "log-mirror" / project_id / f"{stem}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        ("run.started", {"id": run_id, "command": "x", "timestamp": f"{started}T00:00:00+00:00"})
    ]
    if finish:
        events.append(("run.finished", {"status": "completed", "exit_code": 0, "duration_s": 1.0}))
    lines = [
        json.dumps(
            build_envelope(
                kind=kind,
                entity=[run_id],
                data=data,
                main_root=Path("/remote/proj"),
                worktree_root=Path("/remote/proj"),
                project=f"proj-{project_id[0]}",
                project_id=project_id,
                writer=stem,
                seq=seq,
                origin="live",
                ts=f"{started}T00:00:0{seq}Z",
                eid=str(uuid7()),
            )
        )
        for seq, (kind, data) in enumerate(events, 1)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_runs_from_unconfigured_projects_arrive_in_one_sync(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    _write_run(cluster, PROJECT_B, "run-b")
    _write_run(cluster, "_null/loose", "run-c")

    result = sync_machine("box", catalog)

    assert result["validation_ok"], result
    assert result["segments"] == 3
    assert result["new_events"] == 6
    for run_id in ("run-a", "run-b", "run-c"):
        run = get_run(run_id, catalog)
        assert run is not None and run.status == "completed"


def test_second_sync_adds_nothing(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    received = next(machine_root("box").rglob("*.jsonl"))
    inode = received.stat().st_ino
    again = sync_machine("box", catalog)
    assert received.stat().st_ino == inode, "rsync replaces a file that it sends again"
    assert again["validation_ok"]
    assert (again["new_segments"], again["new_events"]) == (0, 0)


def test_events_appended_to_a_known_segment_arrive(cluster: Path, catalog: Path) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    path.write_bytes(full[:-40])
    assert sync_machine("box", catalog)["validation_ok"], "an unfinished last line is normal"
    path.write_bytes(full)
    result = sync_machine("box", catalog)
    assert result["validation_ok"], result
    assert result["new_events"] == 1
    run = get_run("run-a", catalog)
    assert run is not None and run.status == "completed"


def test_requested_run_is_looked_up_after_the_pull(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    assert sync_machine("box", catalog, run_ids=["run-a"])["runs"] == {"run-a": "run-a"}
    missing = sync_machine("box", catalog, run_ids=["nope"])
    assert missing["runs"] == {"nope": None}
    assert not missing["validation_ok"]


def test_interrupted_pull_is_reported_then_resumes(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.cluster as cluster_mod

    _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    _write_run(cluster, PROJECT_B, "run-b")
    real_pull = cluster_mod.pull_path

    def broken(*_args: str) -> None:
        raise RuntimeError("connection reset")

    monkeypatch.setattr(cluster_mod, "pull_path", broken)
    with pytest.raises(MachineSyncError, match="connection reset"):
        sync_machine("box", catalog)
    status = machine_status(catalog)
    assert not status["validation_ok"]
    assert status["machines"][0]["segments"] == 1, "the last completed receipt is kept"
    assert "connection reset" in status["message"]

    monkeypatch.setattr(cluster_mod, "pull_path", real_pull)
    assert sync_machine("box", catalog)["validation_ok"]
    assert machine_status(catalog)["validation_ok"]


def test_segments_that_did_not_arrive_whole_are_reported(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.cluster as cluster_mod

    withheld = _write_run(cluster, PROJECT_A, "run-a")
    truncated = _write_run(cluster, PROJECT_B, "run-b")
    real_pull = cluster_mod.pull_path

    def lossy(remote: str, src: str, dst: str) -> None:
        real_pull(remote, src, dst)
        (Path(dst) / PROJECT_A / withheld.name).unlink()
        short = Path(dst) / PROJECT_B / truncated.name
        short.write_bytes(short.read_bytes()[:-10])

    monkeypatch.setattr(cluster_mod, "pull_path", lossy)
    result = sync_machine("box", catalog)
    assert not result["validation_ok"]
    assert {(p["segment"], p["problem"]) for p in result["problems"]} == {
        (f"{PROJECT_A}/{withheld.name}", "missing"),
        (f"{PROJECT_B}/{truncated.name}", "short"),
    }
    assert not machine_status(catalog)["validation_ok"]


def test_a_segment_that_shrinks_on_the_remote_keeps_the_received_copy(
    cluster: Path, catalog: Path
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    path.write_bytes(full.splitlines(keepends=True)[0])

    result = sync_machine("box", catalog)

    assert [p["problem"] for p in result["problems"]] == ["shrunk"]
    assert (machine_root("box") / PROJECT_A / path.name).read_bytes() == full


def test_a_segment_rewritten_on_the_remote_keeps_the_received_copy(
    cluster: Path, catalog: Path
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    path.write_bytes(full.replace(b"completed", b"completeD") + b"\n")
    result = sync_machine("box", catalog)
    assert [p["problem"] for p in result["problems"]] == ["rewritten"]
    assert not machine_status(catalog)["validation_ok"]
    assert (machine_root("box") / PROJECT_A / path.name).read_bytes() == full


def test_a_gap_in_sequence_numbers_is_reported(cluster: Path, catalog: Path) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[1])
    result = sync_machine("box", catalog)
    assert [p["problem"] for p in result["problems"]] == ["gap"]


def test_status_lists_old_unfinished_runs_without_failing(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-old", finish=False, started="2026-01-01")
    sync_machine("box", catalog)
    status = machine_status(catalog)
    assert status["machines"][0]["unfinished_runs"] == ["run-old"]
    assert status["validation_ok"]


def test_status_before_any_sync(catalog: Path) -> None:
    status = machine_status(catalog)
    assert status["machines"] == []
    assert "bth sync --machine" in status["message"]


@pytest.mark.usefixtures("cluster")
def test_machine_without_a_log_is_an_error(catalog: Path) -> None:
    with pytest.raises(MachineSyncError, match="no log found on box"):
        sync_machine("box", catalog)


@pytest.mark.usefixtures("cluster")
def test_unreachable_machine_is_an_error_and_leaves_no_receipt(catalog: Path) -> None:
    with pytest.raises(MachineSyncError, match="unknown host"):
        sync_machine("other", catalog)
    assert machine_status(catalog)["machines"] == []


@pytest.mark.parametrize("name", ["", "../x", "-oProxyCommand=x", "a/b"])
def test_unsafe_machine_names_are_refused(catalog: Path, name: str) -> None:
    with pytest.raises(MachineSyncError, match="machine name"):
        sync_machine(name, catalog)


@pytest.mark.usefixtures("catalog")
def test_cli_syncs_outside_any_project(
    cluster: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bathos.cli_cyclopts import app

    _write_run(cluster, PROJECT_A, "run-a")
    monkeypatch.chdir(tmp_path)
    app(["sync", "--machine", "box"], exit_on_error=False)
    app(["sync", "--status"], exit_on_error=False)
    out = capsys.readouterr().out
    assert out.count("1 segment, all received") == 2


def _import_event(home: Path, project_id: str, data: dict[str, object]) -> Path:
    """The same legacy record, as `bth migrate --to-log` on that machine would write it."""
    path = _write_run(home, project_id, "legacy", finish=False)
    event = json.loads(path.read_text(encoding="utf-8"))
    event.update(
        kind="run.imported",
        eid="4b107b27-fd13-5896-9f2c-2e5e99440d23",
        origin="migration",
        main_root=f"/{project_id}",
        data={"source_class": "fragment", "source_locator": "x", "source_sha256": "s", **data},
    )
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    return path


def _quarantined(catalog: Path) -> list[tuple]:
    return run_sql("SELECT reason FROM quarantine", catalog)


def test_a_legacy_record_imported_on_two_machines_is_not_a_conflict(
    cluster: Path, catalog: Path
) -> None:
    _import_event(cluster, PROJECT_A, {"status": "completed"})
    _import_event(cluster, PROJECT_B, {"status": "completed"})
    assert sync_machine("box", catalog)["new_events"] == 1
    assert _quarantined(catalog) == []


@pytest.mark.parametrize("separate_syncs", [True, False])
def test_a_legacy_record_with_different_content_is_still_a_conflict(
    cluster: Path, catalog: Path, separate_syncs: bool
) -> None:
    _import_event(cluster, PROJECT_A, {"status": "completed"})
    if separate_syncs:
        sync_machine("box", catalog)
    _import_event(cluster, PROJECT_B, {"status": "failed"})
    sync_machine("box", catalog)
    assert _quarantined(catalog) == [("eid_conflict",)]


def test_events_indexed_without_a_hash_get_one(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    hashes = "SELECT eid, envelope_sha256 FROM events ORDER BY eid"
    expected = run_sql(hashes, catalog)
    con = duckdb.connect(str(index_db_path(catalog)))
    con.execute("UPDATE events SET envelope_sha256 = NULL")
    con.close()
    sync_machine("box", catalog)
    assert run_sql(hashes, catalog) == expected


@pytest.mark.parametrize(
    "options",
    [
        {"machine": "box", "dry_run": True},
        {"machine": "box", "allow_missing_sidecar": True},
        {"status": True, "run_ids": ["run-a"]},
    ],
)
def test_options_that_would_be_ignored_are_refused(
    catalog: Path, options: dict[str, object]
) -> None:
    from bathos.mcp import sync_tool

    error = sync_tool(catalog_dir=str(catalog), **options)["error"]
    assert "combine only" in error or "does not look up runs" in error


def test_a_problem_stays_reported_after_the_segment_is_removed_there(
    cluster: Path, catalog: Path
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[1])
    sync_machine("box", catalog)
    path.unlink()
    result = sync_machine("box", catalog)
    assert [p["problem"] for p in result["problems"]] == ["gap"]


def test_a_damaged_line_is_shown_and_does_not_hide_a_gap(cluster: Path, catalog: Path) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    path.write_bytes(path.read_bytes() + b"\0\0\0\n")
    assert sync_machine("box", catalog)["validation_ok"], "the damaged line arrived as written"
    status = machine_status(catalog)
    assert status["machines"][0]["unindexed_lines"] == 1
    assert "1 line received but not indexed" in status["message"]

    gapped = _write_run(cluster, PROJECT_B, "run-b")
    gapped.write_bytes(gapped.read_bytes().splitlines(keepends=True)[1] + b"\0\0\0\n")
    result = sync_machine("box", catalog)
    assert [p["problem"] for p in result["problems"]] == ["gap"]


@pytest.mark.parametrize("synced_before", [True, False])
def test_a_killed_pull_is_not_reported_as_received(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch, synced_before: bool
) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    if synced_before:
        sync_machine("box", catalog)

    def killed(*_args: str) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("bathos.cluster.pull_path", killed)
        with pytest.raises(KeyboardInterrupt):
            sync_machine("box", catalog)
    status = machine_status(catalog)
    assert not status["validation_ok"]
    assert "did not finish" in status["message"]


def test_a_failed_index_step_is_reported(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_run(cluster, PROJECT_A, "run-a")

    def broken(*_args: object) -> None:
        raise MemoryError

    with monkeypatch.context() as patch:
        patch.setattr("bathos.runlog.ingest.run_ingest", broken)
        with pytest.raises(MachineSyncError, match="MemoryError"):
            sync_machine("box", catalog)
    assert "not indexed" in machine_status(catalog)["message"]
    assert not machine_status(catalog)["validation_ok"]


def test_the_longer_copy_survives_a_kill_before_it_was_put_back(
    cluster: Path, catalog: Path
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    short = full.splitlines(keepends=True)[0]
    path.write_bytes(short)
    local = machine_root("box") / PROJECT_A / path.name
    kept = local.with_name(f"{local.name}.kept")
    local.rename(kept)
    local.write_bytes(short)

    result = sync_machine("box", catalog)

    assert [p["problem"] for p in result["problems"]] == ["shrunk"]
    assert local.read_bytes() == full
    assert not kept.exists()


def test_status_notices_a_received_segment_that_is_gone_here(cluster: Path, catalog: Path) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    (machine_root("box") / PROJECT_A / path.name).unlink()
    assert not machine_status(catalog)["validation_ok"]
    assert sync_machine("box", catalog)["validation_ok"], "the next sync fetches it again"


def test_a_pulled_run_is_not_treated_as_local(cluster: Path, catalog: Path) -> None:
    from bathos.output_tiers.run_context import (
        _run_events_in_remote_or_imported_root as from_elsewhere,
    )

    path = _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert from_elsewhere(catalog, events)


def test_a_pull_killed_midway_ends_the_same_as_a_clean_one(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = _write_run(cluster, PROJECT_A, "run-a")
    partial = _write_run(cluster, PROJECT_B, "run-b")

    def killed(_remote: str, _src: str, dst: str) -> None:
        for path, size in ((whole, None), (partial, 100)):
            local = Path(dst) / path.parent.name / path.name
            local.parent.mkdir(parents=True)
            local.write_bytes(path.read_bytes()[:size])
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("bathos.cluster.pull_path", killed)
        with pytest.raises(KeyboardInterrupt):
            sync_machine("box", catalog)
    result = sync_machine("box", catalog)

    assert result["validation_ok"], result
    assert result["new_events"] == 4
    assert _quarantined(catalog) == []
    for path in (whole, partial):
        local = machine_root("box") / path.parent.name / path.name
        assert local.read_bytes() == path.read_bytes()


def test_cli_exits_1_when_a_segment_has_a_problem(
    cluster: Path, catalog: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bathos.cli_cyclopts import app

    path = _write_run(cluster, PROJECT_A, "run-a")
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[1])
    for command in (["sync", "--machine", "box"], ["sync", "--status"]):
        with pytest.raises(SystemExit) as exit_info:
            app([*command, "--catalog-dir", str(catalog)], exit_on_error=False)
        assert exit_info.value.code == 1
        assert "events missing inside it" in capsys.readouterr().out


def test_requested_run_with_indexing_off_is_not_called_unrecorded(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    monkeypatch.setenv("BTH_NO_INGEST", "1")
    message = sync_machine("box", catalog, run_ids=["run-a"])["message"]
    assert "not indexed" in message
    assert "not recorded" not in message
    assert not machine_status(catalog)["validation_ok"]

    monkeypatch.delenv("BTH_NO_INGEST")
    run_ingest(catalog)
    assert machine_status(catalog)["validation_ok"], "any later indexing settles it"


def test_status_never_suggests_deleting_the_receipt(cluster: Path, catalog: Path) -> None:
    """Without the receipt, the next pull would overwrite the longer copy that was kept."""
    path = _write_run(cluster, PROJECT_A, "run-a")
    sync_machine("box", catalog)
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    sync_machine("box", catalog)
    message = machine_status(catalog)["message"]
    assert "longer copy was kept" in message
    assert "delete" not in message


@pytest.mark.parametrize("name", ["../../../victim.jsonl", "/etc/victim.jsonl"])
def test_a_listed_name_outside_the_mirror_is_refused(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    monkeypatch.setattr("bathos.machine_sync._LIST_COMMAND", f"echo '5 {name}'")
    with pytest.raises(MachineSyncError, match="outside its log"):
        sync_machine("box", catalog)


def test_status_refuses_an_unsafe_machine_name(catalog: Path) -> None:
    with pytest.raises(MachineSyncError, match="not a valid machine name"):
        machine_status(catalog, machine="../..")


@pytest.mark.parametrize("regrown", [False, True])
def test_the_longer_copy_survives_without_a_receipt(
    cluster: Path, catalog: Path, regrown: bool
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    (machine_root("box") / "receipt.json").unlink()
    path.write_bytes(full.splitlines(keepends=True)[0] + (b"x" * 2000 if regrown else b""))

    result = sync_machine("box", catalog)

    assert [p["problem"] for p in result["problems"]] == ["rewritten" if regrown else "shrunk"]
    assert (machine_root("box") / PROJECT_A / path.name).read_bytes() == full
    assert list(machine_root("box").rglob("*.kept")) == []


def test_bytes_delivered_by_a_failed_pull_are_not_overwritten(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.cluster as cluster_mod

    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    first_line = full.splitlines(keepends=True)[0]
    path.write_bytes(first_line)
    sync_machine("box", catalog)
    path.write_bytes(full)
    real_pull = cluster_mod.pull_path

    def delivers_then_fails(remote: str, src: str, dst: str) -> None:
        real_pull(remote, src, dst)
        raise RuntimeError("connection reset")

    with monkeypatch.context() as patch:
        patch.setattr(cluster_mod, "pull_path", delivers_then_fails)
        with pytest.raises(MachineSyncError):
            sync_machine("box", catalog)
    path.write_bytes(first_line)

    result = sync_machine("box", catalog)

    assert [p["problem"] for p in result["problems"]] == ["shrunk"]
    run = get_run("run-a", catalog)
    assert run is not None and run.status == "completed"


def test_bytes_that_never_arrived_stay_reported(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.cluster as cluster_mod

    path = _write_run(cluster, PROJECT_A, "run-a")
    first_line = path.read_bytes().splitlines(keepends=True)[0]
    real_pull = cluster_mod.pull_path

    def truncated_first(remote: str, src: str, dst: str) -> None:
        path.write_bytes(first_line)
        real_pull(remote, src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(cluster_mod, "pull_path", truncated_first)
        assert [p["problem"] for p in sync_machine("box", catalog)["problems"]] == ["short"]
    assert [p["problem"] for p in sync_machine("box", catalog)["problems"]] == ["short"]


def test_a_newer_file_beside_a_leftover_copy_is_not_replaced(cluster: Path, catalog: Path) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    local = machine_root("box") / PROJECT_A / path.name
    local.with_name(f"{local.name}.kept").write_bytes(full.splitlines(keepends=True)[0])
    path.unlink()
    assert sync_machine("box", catalog)["validation_ok"]
    assert local.read_bytes() == full


def test_a_leftover_copy_with_no_segment_beside_it_is_put_back(
    cluster: Path, catalog: Path
) -> None:
    path = _write_run(cluster, PROJECT_A, "run-a")
    full = path.read_bytes()
    sync_machine("box", catalog)
    local = machine_root("box") / PROJECT_A / path.name
    local.rename(local.with_name(f"{local.name}.kept"))
    path.unlink()
    sync_machine("box", catalog)
    assert local.read_bytes() == full


def test_telemetry_files_in_the_mirror_are_not_segments(cluster: Path, catalog: Path) -> None:
    """Ingest skips them, so they would be reported as not indexed for ever."""
    path = _write_run(cluster, PROJECT_A, "run-a")
    path.with_name("events.node1.77.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
    result = sync_machine("box", catalog)
    assert result["validation_ok"], result["message"]
    assert result["segments"] == 1


def test_a_second_sync_of_the_same_machine_is_refused(cluster: Path, catalog: Path) -> None:
    _write_run(cluster, PROJECT_A, "run-a")
    with _machine_lock("box"), pytest.raises(MachineSyncError, match="another sync"):
        sync_machine("box", catalog)


def test_an_unfinished_sync_does_not_say_all_received(
    cluster: Path, catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_run(cluster, PROJECT_A, "run-a")

    def broken(*_args: str) -> None:
        raise RuntimeError("connection reset")

    monkeypatch.setattr("bathos.cluster.pull_path", broken)
    with pytest.raises(MachineSyncError):
        sync_machine("box", catalog)
    assert "all received" not in machine_status(catalog)["message"]


@pytest.mark.parametrize("with_receipt", [True, False], ids=["receipt", "no-receipt"])
def test_an_undone_longer_rewrite_reads_as_received(
    cluster: Path, catalog: Path, capsys: pytest.CaptureFixture[str], with_receipt: bool
) -> None:
    from bathos.cli_cyclopts import app

    def command(*args: str) -> tuple[int, str]:
        code = 0
        try:
            app(["sync", *args, "--catalog-dir", str(catalog)], exit_on_error=False)
        except SystemExit as exc:
            code = int(exc.code or 0)
        return code, capsys.readouterr().out

    path = _write_run(cluster, PROJECT_A, "run-a")
    name = f"{PROJECT_A}/{path.name}"
    full = path.read_bytes()
    longer = full.replace(b"completed", b"completeD") + b"x" * 500 + b"\n"
    command("--machine", "box")
    if not with_receipt:
        (machine_root("box") / "receipt.json").unlink()
    path.write_bytes(longer)
    code, out = command("--machine", "box")
    assert code == 1 and "changed on the machine" in out

    path.write_bytes(full)
    for args in (("--machine", "box"), ("--machine", "box"), ("--status",)):
        code, out = command(*args)
        assert code == 0 and "all received" in out, out

    receipt = json.loads((machine_root("box") / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["segments"][name]["rejected_rewrite"]["remote_bytes"] == len(longer)

    path.write_bytes(longer)
    code, out = command("--machine", "box")
    assert code == 1 and "changed on the machine" in out
