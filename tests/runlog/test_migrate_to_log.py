"""`bth migrate --to-log` (delivery step 4 wave c: Migration steps 0-4).

Built and exercised ONLY against fixture catalogs under `tmp_path`, with
`HOME`/`BTH_CATALOG_DIR` isolated by the suite-wide `bathos_test_home`
fixture (via `tests/runlog/conftest.py`'s `isolated_home`). Never touches
the real `~/.bth/`.

Reuses the AC-17 harness's `make_backend`/`execute_ops` (real legacy write
APIs: `write_run`, `campaigns.py`, `reap_runs`, postmortem validate, ...)
to build realistic legacy fixtures, and `tests/runlog/test_importer.py`'s
hand-written `_ops()` sequence for the fuller multi-entity fixture.
"""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.catalog import write_run
from bathos.compact import compact
from bathos.index import connect_read
from bathos.runlog.mode import cutover_marker_path, writers_lock
from bathos.runlog.project_id import (
    assign_project_id,
    register_main_root,
)
from bathos.schema import Run

from .ac17_harness import execute_ops, make_backend
from .conftest import make_git_repo, write_bth_toml
from .test_importer import _add_extra_entities, _ops

BASE_TS = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _squeue_available_and_empty(monkeypatch):
    """This sandbox has no real `squeue` binary, and `my_squeue_job_ids()`
    now fails CLOSED (raises `SqueueUnavailableError`) rather than
    returning `[]` on any query failure (review finding, HIGH, 260927) --
    every test in this module that is not specifically exercising that
    failure mode needs squeue mocked as available-and-empty, matching "no
    real SSH"."""
    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", lambda: [])


def _commit_all(root: Path, message: str = "commit") -> None:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", message], cwd=root, check=True, capture_output=True
    )


def _simple_backend(tmp_path: Path):
    """A single-project legacy fixture with one finished run -- committed
    project id, no reap/campaign timing quirks, so its Migration step 3
    diff converges to an EMPTY residual set in one pass (deterministic)."""
    backend = make_backend(tmp_path, "legacy", is_new=False)
    _commit_all(backend.workspace, "assign project id")
    run = Run(
        id="run-a",
        project_slug="proj",
        command="scripts/experiments/run-a.py",
        argv=["python", "run-a.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=BASE_TS,
        duration_s=1.0,
        exit_code=0,
        status="completed",
    )
    write_run(run, backend.catalog_dir)
    compact(backend.catalog_dir)
    return backend


def _converge(
    catalog_dir: Path, *, max_attempts: int = 5, force: bool = False, no_scheduler: bool = False
):
    """Drive `migrate_to_log` to a terminal outcome, following
    `residual_pending`'s own freshly-recomputed sha256 each time (spec: "a
    fresh run of steps 1-3 reproduces a report with exactly that hash" --
    intervening state, e.g. a newly stale `running` run step 1's own reap
    picks up, can legitimately change the report between attempts, per
    AC-29). Returns the final `MigrateToLogResult`.
    """
    from bathos.runlog.migrate import migrate_to_log

    accept = None
    result = None
    for _ in range(max_attempts):
        result = migrate_to_log(
            catalog_dir, force=force, accept_residual=accept, no_scheduler=no_scheduler
        )
        if result.status != "residual_pending":
            return result
        accept = result.report_sha256
    return result


# --------------------------------------------------------------------------
# Step 0: ids
# --------------------------------------------------------------------------


def test_missing_committed_project_id_refuses(tmp_path: Path):
    from bathos.runlog.migrate import migrate_to_log

    root = tmp_path / "ws"
    make_git_repo(root)
    write_bth_toml(root, slug="proj")  # no project_id
    register_main_root(root)

    result = migrate_to_log(tmp_path / "cat")
    assert result.status == "missing_project_ids"
    assert str(root) in result.missing_project_ids
    assert not cutover_marker_path(tmp_path / "cat").exists()
    assert not (tmp_path / "cat").exists() or list((tmp_path / "cat").iterdir()) == []


def test_uncommitted_project_id_still_refuses(tmp_path: Path):
    """An id assigned but never committed does not satisfy step 0 (spec:
    "present in its committed HEAD")."""
    from bathos.runlog.migrate import migrate_to_log

    root = tmp_path / "ws"
    make_git_repo(root)
    write_bth_toml(root, slug="proj")
    assign_project_id(root)  # writes .bth.toml but does not commit it
    register_main_root(root)

    result = migrate_to_log(tmp_path / "cat")
    assert result.status == "missing_project_ids"
    assert str(root) in result.missing_project_ids


def test_committed_project_id_satisfies_step0(tmp_path: Path):
    root = tmp_path / "ws"
    make_git_repo(root)
    write_bth_toml(root, slug="proj")
    assign_project_id(root)
    _commit_all(root, "assign id")
    register_main_root(root)

    from bathos.runlog.migrate import roots_missing_project_id

    assert roots_missing_project_id() == []


def test_no_git_repo_reads_id_from_working_file(tmp_path: Path):
    """Spec: "or, for a root with no git repository, present in the file"."""
    root = tmp_path / "ws"
    root.mkdir()
    write_bth_toml(root, slug="proj", project_id="11111111-1111-1111-1111-111111111111")
    register_main_root(root)

    from bathos.runlog.migrate import roots_missing_project_id

    assert roots_missing_project_id() == []


# --------------------------------------------------------------------------
# Full happy path
# --------------------------------------------------------------------------


def test_full_happy_path_marker_frozen_and_folded_reads_match(tmp_path: Path):
    backend = _simple_backend(tmp_path)

    result = _converge(backend.catalog_dir)
    assert result.status == "switched"
    assert cutover_marker_path(backend.catalog_dir).exists()
    assert (backend.catalog_dir / "bathos.db.frozen").exists()
    assert not (backend.catalog_dir / "bathos.db").exists()

    marker = json.loads(cutover_marker_path(backend.catalog_dir).read_text())
    assert marker["attempt"] == result.attempt
    assert "at" in marker and "bathos" in marker and "segments" in marker

    con = connect_read(backend.catalog_dir)
    try:
        rows = {
            r[0]: r
            for r in con.execute("SELECT id, status, project_slug, command FROM runs").fetchall()
        }
    finally:
        con.close()
    assert rows["run-a"] == ("run-a", "completed", "proj", "scripts/experiments/run-a.py")


def test_full_happy_path_richer_fixture(tmp_path: Path):
    """The `_ops()` fixture: campaigns, reap+revert, a plain reap, a
    postmortem, a run edge, an anchor, plus blast_radius/trust_ledger/
    archived_items/submits -- every simple entity kind at least once."""
    backend = make_backend(tmp_path, "legacy", is_new=False)
    _commit_all(backend.workspace, "assign project id")
    execute_ops(backend, _ops())
    _add_extra_entities(backend)
    compact(backend.catalog_dir)

    result = _converge(backend.catalog_dir, max_attempts=6)
    assert result.status == "switched", result.unclassified

    con = connect_read(backend.catalog_dir)
    try:
        statuses = dict(con.execute("SELECT id, status FROM runs").fetchall())
    finally:
        con.close()
    assert statuses["run-a"] == "completed"
    assert statuses["run-b"] == "abandoned"  # reaped by migrate's own step 1 (stale, 2020)
    assert statuses["run-c"] == "abandoned"
    assert statuses["run-d"] == "completed"


# --------------------------------------------------------------------------
# Residual report format
# --------------------------------------------------------------------------


def test_residual_report_format_and_hash(tmp_path: Path):
    from bathos.runlog.migrate import migrate_to_log

    backend = _simple_backend(tmp_path)
    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "residual_pending"
    assert result.residual_lines == []  # this fixture has no residual differences

    report_path = Path(result.report_path)
    assert report_path.is_file()
    text = report_path.read_text()
    assert text == ""  # zero residual lines -> empty file
    import hashlib

    assert hashlib.sha256(text.encode()).hexdigest() == result.report_sha256


def test_residual_report_line_shape(tmp_path: Path):
    """A residual line is exactly `{table, key, column, class, legacy_value,
    staged_value}`, `key` a JSON array, and each value `[v]` or `null`."""
    backend = make_backend(tmp_path, "legacy", is_new=False)
    _commit_all(backend.workspace, "assign project id")
    # A run reaped OUTSIDE migration (a plain reap_runs call, warm never
    # reconciled again) -- this fixture's own metadata/status residual is
    # exactly the `fragment_not_yet_compacted`/`step1_pulled_or_reaped`
    # shape this test wants to see formatted.
    run = Run(
        id="run-stale",
        project_slug="proj",
        command="scripts/experiments/stale.py",
        argv=["python", "stale.py"],
        git_hash="b" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=BASE_TS,
        duration_s=0.0,
        exit_code=-1,
        status="running",
    )
    write_run(run, backend.catalog_dir)
    compact(backend.catalog_dir)

    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "residual_pending"
    assert result.residual_lines, "expected at least one residual line"
    for line in result.residual_lines:
        assert set(line) == {"table", "key", "column", "class", "legacy_value", "staged_value"}
        assert isinstance(line["key"], list)
        assert line["legacy_value"] is None or (
            isinstance(line["legacy_value"], list) and len(line["legacy_value"]) == 1
        )
        assert line["staged_value"] is None or (
            isinstance(line["staged_value"], list) and len(line["staged_value"]) == 1
        )
        assert line["class"] == "step1_pulled_or_reaped"

    report_path = Path(result.report_path)
    lines = [json.loads(x) for x in report_path.read_text().splitlines() if x]
    assert lines == sorted(lines, key=lambda x: json.dumps(x, sort_keys=True))


# --------------------------------------------------------------------------
# AC-30-style scenarios: warm_only_row + step1_pulled_or_reaped
# --------------------------------------------------------------------------


def test_step1_pulled_or_reaped_class(tmp_path: Path):
    """AC-30 (spec v35): a stale `running` run that migrate's own step 1
    reaps (`reconcile_warm=False`, so `bathos.db` is left exactly as it
    was) is classified `step1_pulled_or_reaped`, not left unclassified; and
    a warm-only row (present in `bathos.db`, absent from every cool
    fragment) is imported from the `warm` source, so its staged row equals
    its warm row and it yields NO residual line -- it survives the
    migration, which is the property AC-30 guards (v35 corrected v34's
    "`staged_value: null`" wording, which cannot occur: step 3 diffs
    against `bathos.db` and the importer reads it as a first-class source
    regardless of cut-over state -- confirmed empirically before v35
    landed, see the task report on delivery step 4 wave c).
    """
    backend = make_backend(tmp_path, "legacy", is_new=False)
    _commit_all(backend.workspace, "assign project id")

    stale = Run(
        id="run-stale2",
        project_slug="proj",
        command="scripts/experiments/stale2.py",
        argv=["python", "stale2.py"],
        git_hash="d" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=BASE_TS,
        duration_s=0.0,
        exit_code=-1,
        status="running",
    )
    write_run(stale, backend.catalog_dir)

    warm_only = Run(
        id="run-warmonly",
        project_slug="proj",
        command="scripts/experiments/warmonly.py",
        argv=["python", "warmonly.py"],
        git_hash="c" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=BASE_TS,
        duration_s=1.0,
        exit_code=0,
        status="completed",
    )
    write_run(warm_only, backend.catalog_dir)
    compact(backend.catalog_dir)

    # Absent from every cool fragment from this point on -- a genuine
    # "warm-only row", present only in bathos.db.
    import pyarrow.parquet as pq

    for f in (backend.catalog_dir / "runs" / "proj").glob("*.parquet"):
        if pq.read_table(f, columns=["id"]).column("id")[0].as_py() == "run-warmonly":
            f.unlink()

    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "residual_pending"
    classes = {(line["table"], tuple(line["key"])): line["class"] for line in result.residual_lines}
    assert classes[("runs", ("run-stale2",))] == "step1_pulled_or_reaped"
    # AC-30 (v35): the warm-only row yields NO residual line at all.
    assert ("runs", ("run-warmonly",)) not in classes

    # bathos.db itself is untouched by steps 1-3 (spec AC-30: "leave
    # bathos.db byte-identical") -- only its cool fragment and a reap ledger
    # were written.
    con = duckdb.connect(str(backend.catalog_dir / "bathos.db"), read_only=True)
    try:
        legacy_status = con.execute(
            "SELECT status FROM runs WHERE id = ?", ["run-stale2"]
        ).fetchone()[0]
        legacy_warmonly_row = con.execute(
            "SELECT id, status, command, exit_code FROM runs WHERE id = ?", ["run-warmonly"]
        ).fetchone()
    finally:
        con.close()
    assert legacy_status == "running"
    assert (backend.catalog_dir / "reaped" / "proj" / "run-stale2.json").is_file()
    assert legacy_warmonly_row is not None

    # Converge to a switch, then assert the warm-only row SURVIVED into the
    # staged/folded index, equal to its warm row (AC-30 v35's actual guard).
    final = _converge(backend.catalog_dir)
    assert final.status == "switched"
    con = connect_read(backend.catalog_dir)
    try:
        staged_warmonly_row = con.execute(
            "SELECT id, status, command, exit_code FROM runs WHERE id = ?", ["run-warmonly"]
        ).fetchone()
    finally:
        con.close()
    assert staged_warmonly_row == legacy_warmonly_row


# --------------------------------------------------------------------------
# Locked legacy DB
# --------------------------------------------------------------------------


def test_locked_legacy_db_aborts(tmp_path: Path):
    """A same-process `duckdb.connect()` on the identical path does not
    reproduce DuckDB's cross-process OS-level lock error (it raises a
    DIFFERENT `ConnectionException`, "different configuration than existing
    connections") -- `connect_legacy`'s own docstring notes it was verified
    "against a real cross-process lock". A genuinely separate process is
    needed here."""
    backend = _simple_backend(tmp_path)
    db_path = backend.catalog_dir / "bathos.db"

    holder_script = (
        "import duckdb, sys\n"
        f"con = duckdb.connect({str(db_path)!r})\n"
        "print('locked', flush=True)\n"
        "sys.stdin.readline()\n"
        "con.close()\n"
    )
    holder = subprocess.Popen(
        ["uv", "run", "--no-sync", "python3", "-c", holder_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    try:
        ready = holder.stdout.readline()
        assert ready.strip() == "locked", f"holder process did not signal readiness: {ready!r}"

        from bathos.runlog.migrate import migrate_to_log

        result = migrate_to_log(backend.catalog_dir)
        assert result.status == "legacy_db_locked"
        assert not cutover_marker_path(backend.catalog_dir).exists()
        assert not (backend.catalog_dir / "bathos.db.frozen").exists()
    finally:
        holder.stdin.write("go\n")
        holder.stdin.close()
        holder.wait(timeout=10)

    # Once released, migration proceeds normally.
    result = _converge(backend.catalog_dir)
    assert result.status == "switched"


# --------------------------------------------------------------------------
# squeue conflict
# --------------------------------------------------------------------------


def _write_running_slurm_run(catalog_dir: Path) -> None:
    """A stale-dated `running` run that carries a slurm_job_id, then compact."""
    write_run(
        Run(
            id="run-with-job",
            project_slug="proj",
            command="scripts/experiments/withjob.py",
            argv=["python", "withjob.py"],
            git_hash="e" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=0.0,
            exit_code=-1,
            status="running",
            slurm_job_id="999999",
        ),
        catalog_dir,
    )
    compact(catalog_dir)


def test_squeue_conflict_refuses_without_force(tmp_path: Path, monkeypatch):
    backend = _simple_backend(tmp_path)
    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", lambda: ["999999"])
    # Step 1 runs reap_runs(), which asks SLURM (sacct) about run-with-job. Without this
    # stub the answer depends on the host: CI has no sacct (-> "sacct_error", run skipped,
    # conflict survives) but a machine whose PATH has a real sacct wrapper answers "no
    # record", reaps the 2020-dated run, and the conflict this test asserts disappears
    # (status "residual_pending"). SLURM agreeing that the job is live is the scenario
    # under test, so say so.
    monkeypatch.setattr("bathos.reap._query_slurm_job", lambda _job_id: ("RUNNING", None))
    # Make run-a's slurm_job_id (via a submit record) match, so it's a
    # recognized conflict rather than an unrelated queued job.
    _write_running_slurm_run(backend.catalog_dir)

    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "squeue_conflict"
    assert result.conflicting_jobs == ["999999"]
    assert not cutover_marker_path(backend.catalog_dir).exists()
    assert not (backend.catalog_dir / "bathos.db.frozen").exists()

    forced = _converge(backend.catalog_dir, force=True)
    assert forced.status == "switched"


def test_squeue_conflict_cleared_when_slurm_says_terminal(tmp_path: Path, monkeypatch):
    """Negative control for the stub above: it must be load-bearing.

    The same scenario with SLURM reporting COMPLETED is reaped by step 1, so there is
    nothing left to conflict with. If this ever returned "squeue_conflict", the RUNNING stub
    in the test above would be proving nothing about reap's role.
    """
    backend = _simple_backend(tmp_path)
    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", lambda: ["999999"])
    monkeypatch.setattr("bathos.reap._query_slurm_job", lambda _job_id: ("COMPLETED", None))
    _write_running_slurm_run(backend.catalog_dir)

    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status != "squeue_conflict"
    assert not result.conflicting_jobs


def test_squeue_unavailable_refuses_unconditionally_even_with_force(tmp_path: Path, monkeypatch):
    """Review finding (HIGH, 260927): `my_squeue_job_ids()` used to return
    `[]` on an OSError/timeout/non-zero exit, indistinguishable from "no
    jobs" -- an unreachable cluster silently let migration proceed. It must
    fail CLOSED with its own status, in BOTH the step-1 shared-lock check
    and the post-exclusive-acquire re-check, and `--force` (which only
    overrides an actually-observed conflict) must not paper over it.
    """
    from bathos.runlog.migrate import SqueueUnavailableError, migrate_to_log

    backend = _simple_backend(tmp_path)

    def _raise():
        raise SqueueUnavailableError("squeue timed out: Command timed out after 30s")

    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", _raise)

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "squeue_unavailable"
    assert "timed out" in result.detail
    assert not cutover_marker_path(backend.catalog_dir).exists()
    assert not (backend.catalog_dir / "bathos.db.frozen").exists()

    forced = migrate_to_log(backend.catalog_dir, force=True)
    assert forced.status == "squeue_unavailable"
    assert not cutover_marker_path(backend.catalog_dir).exists()


def test_squeue_unavailable_in_exclusive_recheck_also_refuses(tmp_path: Path, monkeypatch):
    """The SAME failure mode, but surfacing only on the post-exclusive-lock
    re-check (the step-1 check succeeded moments earlier) -- both call
    sites must fail closed independently."""
    from bathos.runlog.migrate import SqueueUnavailableError, migrate_to_log

    backend = _simple_backend(tmp_path)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise SqueueUnavailableError("squeue: connection refused")
        return []

    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", flaky)

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "squeue_unavailable"
    assert calls["n"] == 2
    assert not cutover_marker_path(backend.catalog_dir).exists()


def test_step1_reap_failure_aborts_with_its_own_status(tmp_path: Path, monkeypatch):
    """Review finding (MEDIUM, 260927): a `reap_runs()` exception during
    step 1 used to be swallowed (`contextlib.suppress(Exception)`), letting
    migration continue as though nothing had failed, on a possibly
    half-reaped catalog. It must abort instead, with its own status naming
    the failure, and touch nothing (no marker, no `bathos.db.frozen`)."""
    from bathos.runlog.migrate import migrate_to_log

    backend = _simple_backend(tmp_path)

    import bathos.reap as reap_module

    real_reap_runs = reap_module.reap_runs

    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated reap_runs failure")

    monkeypatch.setattr(reap_module, "reap_runs", _boom)

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "step1_reap_failed"
    assert "simulated reap_runs failure" in result.detail
    assert not cutover_marker_path(backend.catalog_dir).exists()
    assert not (backend.catalog_dir / "bathos.db.frozen").exists()

    # Once the failure clears, migration proceeds normally. Restore just
    # THIS patch (not monkeypatch.undo(), which would also revert the
    # autouse squeue mock this test relies on).
    monkeypatch.setattr(reap_module, "reap_runs", real_reap_runs)
    result2 = _converge(backend.catalog_dir)
    assert result2.status == "switched"


# --------------------------------------------------------------------------
# Re-run after successful cut-over
# --------------------------------------------------------------------------


def test_rerun_after_switch_is_noop(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    first = _converge(backend.catalog_dir)
    assert first.status == "switched"

    from bathos.runlog.migrate import migrate_to_log

    second = migrate_to_log(backend.catalog_dir)
    assert second.status == "already_migrated"
    assert second.attempt == first.attempt


def test_cleanup_prior_attempt_sweeps_stray_tmp_files(tmp_path: Path):
    """Review finding (LOW, 260927): `_cleanup_prior_attempt_state()` (the
    fresh-attempt path, marker absent) used to leave stray `index.db.*.tmp`
    (an interrupted step 4(a) build) and `.import-<attempt>-*.jsonl.tmp`
    (an interrupted step 4(c) segment copy) behind forever."""
    from bathos.runlog.migrate import migrate_to_log

    backend = _simple_backend(tmp_path)

    stray_index_tmp = backend.catalog_dir / "index.db.deadbeef12ab.tmp"
    stray_index_tmp.write_bytes(b"stale partial build")
    stray_index_wal = backend.catalog_dir / "index.db.deadbeef12ab.tmp.wal"
    stray_index_wal.write_bytes(b"stale wal")

    log_dir = backend.workspace / ".bth" / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    stray_segment_tmp = log_dir / ".import-oldattempt-1.jsonl.tmp"
    stray_segment_tmp.write_text('{"stale": true}\n')

    assert stray_index_tmp.exists()
    assert stray_segment_tmp.exists()

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "residual_pending"  # the fresh-attempt path ran

    assert not stray_index_tmp.exists()
    assert not stray_index_wal.exists()
    assert not stray_segment_tmp.exists()


# --------------------------------------------------------------------------
# Writers-lock semantics
# --------------------------------------------------------------------------


def test_exclusive_lock_blocks_on_concurrent_shared_holder(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    catalog_dir = backend.catalog_dir

    holder_ready = threading.Event()
    release_holder = threading.Event()

    def hold_shared():
        with writers_lock(catalog_dir, exclusive=False):
            holder_ready.set()
            release_holder.wait(timeout=10)

    holder_thread = threading.Thread(target=hold_shared)
    holder_thread.start()
    assert holder_ready.wait(timeout=5)

    from bathos.runlog.migrate import migrate_to_log

    outcome: dict = {}

    def run_migrate():
        outcome["result"] = migrate_to_log(catalog_dir)

    migrate_thread = threading.Thread(target=run_migrate)
    migrate_thread.start()
    # Step 1 (shared) proceeds fine alongside another shared holder; the
    # blocking point is the EXCLUSIVE re-acquire afterward -- give it a
    # moment then confirm it has not finished while the shared lock stands.
    migrate_thread.join(timeout=1.5)
    assert migrate_thread.is_alive(), (
        "migrate_to_log should still be blocked on the exclusive lock "
        "while a shared holder is active"
    )

    release_holder.set()
    holder_thread.join(timeout=5)
    migrate_thread.join(timeout=10)
    assert not migrate_thread.is_alive()
    assert outcome["result"].status == "residual_pending"


def test_squeue_conflict_appearing_between_shared_and_exclusive_refuses(
    tmp_path: Path, monkeypatch
):
    """AC-29: "A `bth submit` that takes the shared lock between step 1's
    shared hold and its exclusive lock makes migrate refuse after the
    re-check." Simulated by making the squeue-conflict check return clean
    the first time (step 1's own check) and conflicting the second (the
    post-exclusive-acquire re-check).
    """
    backend = _simple_backend(tmp_path)
    calls = {"n": 0}

    def fake_conflict(_catalog_dir):
        calls["n"] += 1
        return ["999999"] if calls["n"] >= 2 else []

    monkeypatch.setattr("bathos.runlog.migrate.squeue_conflict", fake_conflict)

    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "squeue_conflict"
    assert calls["n"] == 2
    assert not cutover_marker_path(backend.catalog_dir).exists()


# --------------------------------------------------------------------------
# --import-legacy (AC-23)
# --------------------------------------------------------------------------


def test_import_legacy_refused_before_cutover(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    from bathos.runlog.migrate import import_legacy_post_cutover

    result = import_legacy_post_cutover(backend.catalog_dir)
    assert result.status == "refused_before_cutover"


def test_import_legacy_after_cutover_imports_stale_write_then_converges(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    result = _converge(backend.catalog_dir)
    assert result.status == "switched"

    # An older bathos install writes a new cool fragment after cut-over.
    late_run = Run(
        id="run-late",
        project_slug="proj",
        command="scripts/experiments/late.py",
        argv=["python", "late.py"],
        git_hash="f" * 40,
        git_branch="main",
        git_dirty=False,
        timestamp=BASE_TS + timedelta(days=1),
        duration_s=1.0,
        exit_code=0,
        status="completed",
    )
    write_run(late_run, backend.catalog_dir)

    from bathos.runlog.ingest import run_ingest
    from bathos.runlog.migrate import import_legacy_post_cutover

    first = import_legacy_post_cutover(backend.catalog_dir)
    assert first.status == "imported"
    run_ingest(backend.catalog_dir)  # a real caller (bth ls/show/...) triggers this

    con = connect_read(backend.catalog_dir)
    try:
        row = con.execute("SELECT id, status FROM runs WHERE id = ?", ["run-late"]).fetchone()
    finally:
        con.close()
    assert row == ("run-late", "completed")

    # A third run (second --import-legacy call) appends nothing new.
    second = import_legacy_post_cutover(backend.catalog_dir)
    assert second.status == "imported"
    assert "appended=0" in second.detail
    # #6527: skipped chains are counted, not silently reported as unchanged=0.
    assert "unchanged=0" not in second.detail


def _late_run_after_cutover(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    assert _converge(backend.catalog_dir).status == "switched"
    write_run(
        Run(
            id="run-late",
            project_slug="proj",
            command="scripts/experiments/late.py",
            argv=["python", "late.py"],
            git_hash="f" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS + timedelta(days=1),
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        backend.catalog_dir,
    )
    return backend


def test_import_legacy_dry_run_writes_nothing(tmp_path: Path):
    """#6527: --import-legacy --dry-run used to drop the flag and import for real."""
    from bathos.runlog.migrate import import_legacy_post_cutover

    backend = _late_run_after_cutover(tmp_path)

    preview = import_legacy_post_cutover(backend.catalog_dir, dry_run=True)
    assert preview.status == "dry_run"
    assert "would_append=1" in preview.detail.splitlines()[0]

    # A second preview sees the same pending event: the first wrote nothing.
    again = import_legacy_post_cutover(backend.catalog_dir, dry_run=True)
    assert "would_append=1" in again.detail.splitlines()[0]

    real = import_legacy_post_cutover(backend.catalog_dir)
    assert real.status == "imported"
    assert "appended=1" in real.detail.splitlines()[0]


def test_import_legacy_project_filter_skips_other_projects(tmp_path: Path):
    from bathos.runlog.migrate import import_legacy_post_cutover

    backend = _late_run_after_cutover(tmp_path)

    other = import_legacy_post_cutover(backend.catalog_dir, project="not-this-project")
    assert other.status == "imported"
    assert "appended=0" in other.detail.splitlines()[0]

    # The run is still pending for its own project, so nothing was written above.
    own = import_legacy_post_cutover(backend.catalog_dir, dry_run=True, project="proj")
    assert "would_append=1" in own.detail.splitlines()[0]


# --------------------------------------------------------------------------
# Multi-root routing (review finding (a), 260927)
# --------------------------------------------------------------------------


def _legacy_db(catalog_dir: Path):
    """A live, writable connection to a freshly-compacted `bathos.db` (the
    same idiom `ac17_harness._refresh_and_get_db` uses for its legacy
    backend) -- needed by `create_campaign`/`add_run_to_campaign`/
    `add_run_edge`, which take an already-open connection rather than a
    bare `catalog_dir`."""
    compact(catalog_dir)
    return duckdb.connect(str(catalog_dir / "bathos.db"))


def test_multi_root_routing_by_parent_entity(tmp_path: Path):
    """Review finding (a), 260927: the real catalog has 10+ projects
    sharing ONE catalog. An entity without its own `project_slug` must
    route through its PARENT entity's project, not fall to `unaffiliated/`
    just because 2+ roots are registered.

    Three registered roots share one `catalog_dir`:
    - proj1: a run, a campaign, and that run's `campaign_run` membership
      (no `project_slug` of its own -> must route via the campaign);
      also a blast_radius record and an anchor, both keyed via that
      campaign/run.
    - proj2: two runs and a run edge between them (no `project_slug` of
      its own -> must route via the child run's project).
    - proj3: a run and a trust_ledger record keyed on it (no `project_slug`
      of its own -> must route via that run's project).
    """
    from bathos.anchor import AnchorRecord, CatalogAnchorStore
    from bathos.blast_radius import BlastRadiusRecord
    from bathos.blast_radius import append_ledger_record as append_blast_radius_record
    from bathos.campaign_edges import add_run_edge
    from bathos.campaigns import add_run_to_campaign, create_campaign
    from bathos.runlog.migrate import _attempt_staging_root, _import_candidates, root_id
    from bathos.trust_ledger import TrustLedgerRecord
    from bathos.trust_ledger import append_ledger_record as append_trust_ledger_record

    shared_cat = tmp_path / "shared_cat"

    roots: dict[str, Path] = {}
    for slug in ("proj1", "proj2", "proj3"):
        root = tmp_path / slug
        make_git_repo(root)
        write_bth_toml(root, slug=slug)
        assign_project_id(root)
        _commit_all(root, f"assign id for {slug}")
        register_main_root(root)
        roots[slug] = root

    # proj1: run + campaign + membership + blast_radius + anchor.
    write_run(
        Run(
            id="run-p1",
            project_slug="proj1",
            command="a.py",
            argv=["python", "a.py"],
            git_hash="1" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        shared_cat,
    )
    db = _legacy_db(shared_cat)
    try:
        campaign = create_campaign(db, "c1", "proj1", "exploration", catalog_dir=shared_cat)
        add_run_to_campaign(db, campaign.id, "run-p1", catalog_dir=shared_cat)
    finally:
        db.close()
    append_blast_radius_record(
        BlastRadiusRecord(entity_type="run", entity_id="run-p1", to_state="affected"),
        shared_cat,
    )
    CatalogAnchorStore(shared_cat).insert(
        AnchorRecord(
            path="figs/0.svg",
            sha256="a" * 64,
            kind="figure",
            label="fig0",
            campaign_id=campaign.id,
            anchored_at=BASE_TS.isoformat(),
        )
    )

    # proj2: two runs + a run edge between them.
    write_run(
        Run(
            id="run-p2a",
            project_slug="proj2",
            command="b.py",
            argv=["python", "b.py"],
            git_hash="2" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        shared_cat,
    )
    write_run(
        Run(
            id="run-p2b",
            project_slug="proj2",
            command="c.py",
            argv=["python", "c.py"],
            git_hash="3" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        shared_cat,
    )
    db = _legacy_db(shared_cat)
    try:
        add_run_edge(db, "run-p2b", "run-p2a", catalog_dir=shared_cat)
    finally:
        db.close()

    # proj3: a run + a trust_ledger record keyed on it.
    write_run(
        Run(
            id="run-p3",
            project_slug="proj3",
            command="d.py",
            argv=["python", "d.py"],
            git_hash="4" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        shared_cat,
    )
    append_trust_ledger_record(
        TrustLedgerRecord(
            content_hash="c" * 64,
            from_state="candidate",
            to_state="promoted",
            run_id="run-p3",
        ),
        shared_cat,
    )
    compact(shared_cat)

    staging_root = _attempt_staging_root("test-multi-root")
    report, unresolved, _unresolved_ids = _import_candidates(shared_cat, staging_root=staging_root)
    assert report.locked == []
    assert unresolved == 0, "every entity here has a resolvable parent"

    def _events_under(slug: str) -> list[dict]:
        d = staging_root / "project" / root_id(roots[slug])
        events: list[dict] = []
        if d.is_dir():
            for f in sorted(d.glob("*.jsonl")):
                for line in f.read_text().splitlines():
                    if line.strip():
                        events.append(json.loads(line))
        return events

    proj1_events = _events_under("proj1")
    proj2_events = _events_under("proj2")
    proj3_events = _events_under("proj3")

    def _has(events: list[dict], kind: str, entity: list[str]) -> bool:
        return any(e["kind"] == kind and e["entity"] == entity for e in events)

    # proj1: run, campaign, campaign_run (routed via the campaign), blast_radius
    # (routed via the run), and the anchor (routed via the campaign).
    assert _has(proj1_events, "run.imported", ["run-p1"])
    assert _has(proj1_events, "campaign.imported", [campaign.id])
    assert _has(proj1_events, "campaign_run.imported", [campaign.id, "run-p1"])
    assert any(e["kind"] == "blast_radius.imported" for e in proj1_events)
    assert any(e["kind"] == "anchor.imported" for e in proj1_events)

    # proj2: both runs, and the edge (routed via the child run's project).
    assert _has(proj2_events, "run.imported", ["run-p2a"])
    assert _has(proj2_events, "run.imported", ["run-p2b"])
    assert _has(proj2_events, "edge.imported", ["run-p2b", "run-p2a", "run"])

    # proj3: the run, and the trust_ledger record (routed via that run).
    assert _has(proj3_events, "run.imported", ["run-p3"])
    assert any(e["kind"] == "trust_ledger.imported" for e in proj3_events)

    # None of proj1/proj2/proj3's own entities leaked into unaffiliated/.
    unaffiliated_dir = staging_root / "unaffiliated"
    if unaffiliated_dir.is_dir():
        unaffiliated_events = []
        for f in sorted(unaffiliated_dir.glob("*.jsonl")):
            for line in f.read_text().splitlines():
                if line.strip():
                    unaffiliated_events.append(json.loads(line))
        run_ids_seen = {
            tuple(e["entity"])
            for e in unaffiliated_events
            if e["kind"] in ("run.imported", "campaign.imported", "edge.imported")
        }
        assert ("run-p1",) not in run_ids_seen
        assert ("run-p2a",) not in run_ids_seen
        assert ("run-p2b",) not in run_ids_seen
        assert ("run-p3",) not in run_ids_seen


# --------------------------------------------------------------------------
# Additional residual classes (review finding (b), 260927)
# --------------------------------------------------------------------------


def test_force_rebuild_loss_class(tmp_path: Path):
    """Review finding (b): `force_rebuild_loss` -- an entity with a staged
    fold but NO legacy row at all. `run_edges` has no cool-tier fragment
    concept (warm-table-only, like BC-8's anchors), so a
    `compact(force_rebuild=True)` genuinely drops it while step 2's earlier
    import scan (staged) still has it.
    """
    import duckdb

    from bathos.campaign_edges import add_run_edge
    from bathos.runlog.migrate import _attempt_staging_root, _build_and_diff, _import_candidates

    backend = _simple_backend(tmp_path)
    write_run(
        Run(
            id="run-edge-parent",
            project_slug="proj",
            command="p.py",
            argv=["python", "p.py"],
            git_hash="7" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        backend.catalog_dir,
    )
    compact(backend.catalog_dir)

    db = duckdb.connect(str(backend.catalog_dir / "bathos.db"))
    try:
        add_run_edge(db, "run-a", "run-edge-parent", catalog_dir=backend.catalog_dir)
    finally:
        db.close()

    staging_root = _attempt_staging_root("frb-test")
    report, _unresolved, _ids = _import_candidates(backend.catalog_dir, staging_root=staging_root)
    assert report.locked == []

    compact(backend.catalog_dir, force_rebuild=True)
    con = duckdb.connect(str(backend.catalog_dir / "bathos.db"), read_only=True)
    try:
        try:
            rows_after = con.execute("SELECT * FROM run_edges").fetchall()
        except duckdb.CatalogException:
            rows_after = []  # the table itself was dropped -- also "gone"
    finally:
        con.close()
    assert rows_after == [], "run_edges must be gone (dropped or emptied) after force-rebuild"

    diff = _build_and_diff(backend.catalog_dir, "frb-test", step1_touched_run_ids=set())
    assert diff.unclassified == []
    edge_lines = [line for line in diff.lines if line.table == "run_edges"]
    assert edge_lines, "expected a run_edges residual"
    for line in edge_lines:
        assert line.cls == "force_rebuild_loss"
        assert line.legacy_value is None


def test_unresolvable_project_class(tmp_path: Path):
    """Review finding (b): `unresolvable_project` -- a residual on an
    entity whose project could not be determined by `_route_candidates`
    (2+ registered roots, none matching this entity's own project_slug) is
    classified rather than left unclassified, and takes priority over
    `force_rebuild_loss` when both would otherwise apply.
    """
    import duckdb

    from bathos.campaign_edges import add_run_edge
    from bathos.runlog.migrate import _attempt_staging_root, _build_and_diff, _import_candidates

    roots: dict[str, Path] = {}
    for slug in ("proj1", "proj2"):
        root = tmp_path / slug
        make_git_repo(root)
        write_bth_toml(root, slug=slug)
        assign_project_id(root)
        _commit_all(root, f"assign id for {slug}")
        register_main_root(root)
        roots[slug] = root

    shared_cat = tmp_path / "shared_cat"
    # Neither run's project_slug ("proj-orphan") matches a registered root.
    for rid in ("run-orphan-a", "run-orphan-b"):
        write_run(
            Run(
                id=rid,
                project_slug="proj-orphan",
                command="o.py",
                argv=["python", "o.py"],
                git_hash="8" * 40,
                git_branch="main",
                git_dirty=False,
                timestamp=BASE_TS,
                duration_s=1.0,
                exit_code=0,
                status="completed",
            ),
            shared_cat,
        )
    compact(shared_cat)

    db = duckdb.connect(str(shared_cat / "bathos.db"))
    try:
        add_run_edge(db, "run-orphan-b", "run-orphan-a", catalog_dir=shared_cat)
    finally:
        db.close()

    staging_root = _attempt_staging_root("unres-test")
    report, unresolved, unresolved_ids = _import_candidates(shared_cat, staging_root=staging_root)
    assert report.locked == []
    assert unresolved > 0
    assert "run-orphan-a" in unresolved_ids or "run-orphan-b" in unresolved_ids

    # The same force-rebuild-drops-run_edges mechanism as
    # test_force_rebuild_loss_class -- but this time the entity is ALSO
    # unresolvable, and that must take priority.
    compact(shared_cat, force_rebuild=True)

    diff = _build_and_diff(
        shared_cat, "unres-test", step1_touched_run_ids=set(), unresolved_ids=unresolved_ids
    )
    assert diff.unclassified == []
    edge_lines = [line for line in diff.lines if line.table == "run_edges"]
    assert edge_lines, "expected a run_edges residual"
    for line in edge_lines:
        assert line.cls == "unresolvable_project"


def test_output_metadata_drift_class(tmp_path: Path, monkeypatch):
    """spec: "`output_metadata` whose files changed since" (debt #1944,
    review finding (b), 260927) -- `compact.py`'s per-compact
    `_collect_output_metadata` refresh resolves a RELATIVE output path
    against the compacting process's OWN cwd, so two compacts run from
    different directories can legitimately read a different status for the
    exact same run and path.

    **v38 narrowing (review remediation B finding 1, 260927):** the ONLY
    shape this class explains is one side `status: "missing"` and the other
    `"present"` -- exactly debt #1944's signature (a compact run from the
    wrong cwd sees the relative path as absent). `monkeypatch.chdir(tmp_path)`
    makes that deterministic: the real compact below resolves
    `outputs/result.txt` against `tmp_path`, where it genuinely does not
    exist, so the frozen/staged snapshot legitimately reads `"missing"`; the
    mutation below then stands in for "a later compact, run from a cwd where
    the file IS present", giving legacy=`"present"`. (A present/present
    content difference -- e.g. a changed sha256 -- must NOT classify here;
    see the negative control below for that case.)

    Same technique as `test_force_rebuild_loss_class`: import first
    (freezing the staged snapshot), then mutate `bathos.db` directly to
    stand in for "a later compact, run from a different cwd, recomputed
    this run's output_metadata" without actually spawning a second compact
    from a different directory.
    """
    import duckdb

    from bathos.runlog.migrate import _attempt_staging_root, _build_and_diff, _import_candidates

    monkeypatch.chdir(tmp_path)
    backend = _simple_backend(tmp_path)
    write_run(
        Run(
            id="run-outmeta",
            project_slug="proj",
            command="p.py",
            argv=["python", "p.py"],
            git_hash="9" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
            output_paths=["outputs/result.txt"],
        ),
        backend.catalog_dir,
    )
    compact(backend.catalog_dir)

    staging_root = _attempt_staging_root("outmeta-test")
    report, _unresolved, _ids = _import_candidates(backend.catalog_dir, staging_root=staging_root)
    assert report.locked == []

    drifted = json.dumps(
        [
            {
                "path": "outputs/result.txt",
                "status": "present",
                "size_bytes": 42,
                "mtime_unix": 123.0,
                "sha256": "f" * 64,
            }
        ]
    )
    con = duckdb.connect(str(backend.catalog_dir / "bathos.db"))
    try:
        con.execute("UPDATE runs SET output_metadata = ? WHERE id = ?", [drifted, "run-outmeta"])
        con.commit()
    finally:
        con.close()

    diff = _build_and_diff(backend.catalog_dir, "outmeta-test", step1_touched_run_ids=set())
    assert diff.unclassified == []
    lines = [
        line
        for line in diff.lines
        if line.table == "runs" and line.column == "output_metadata" and line.key == ["run-outmeta"]
    ]
    assert lines, "expected an output_metadata residual"
    for line in lines:
        assert line.cls == "output_metadata_drift"


def test_output_metadata_drift_negative_control_absolute_path(tmp_path: Path):
    """NEGATIVE control for `output_metadata_drift`: the same construction,
    but the differing path is ABSOLUTE. `Path.exists()`/stat for an absolute
    path never depends on cwd, so debt #1944's cwd-drift explanation does
    not apply here, and the residual must stay unclassified rather than
    being papered over by the same class.
    """
    import duckdb

    from bathos.runlog.migrate import _attempt_staging_root, _build_and_diff, _import_candidates

    backend = _simple_backend(tmp_path)
    abs_path = str(tmp_path / "abs_result.txt")
    write_run(
        Run(
            id="run-outmeta-abs",
            project_slug="proj",
            command="p.py",
            argv=["python", "p.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
            output_paths=[abs_path],
        ),
        backend.catalog_dir,
    )
    compact(backend.catalog_dir)

    staging_root = _attempt_staging_root("outmeta-abs-test")
    report, _unresolved, _ids = _import_candidates(backend.catalog_dir, staging_root=staging_root)
    assert report.locked == []

    drifted = json.dumps(
        [
            {
                "path": abs_path,
                "status": "present",
                "size_bytes": 99,
                "mtime_unix": 456.0,
                "sha256": "e" * 64,
            }
        ]
    )
    con = duckdb.connect(str(backend.catalog_dir / "bathos.db"))
    try:
        con.execute(
            "UPDATE runs SET output_metadata = ? WHERE id = ?", [drifted, "run-outmeta-abs"]
        )
        con.commit()
    finally:
        con.close()

    diff = _build_and_diff(backend.catalog_dir, "outmeta-abs-test", step1_touched_run_ids=set())
    unclassified_lines = [
        u
        for u in diff.unclassified
        if u["table"] == "runs"
        and u["column"] == "output_metadata"
        and u["key"] == ["run-outmeta-abs"]
    ]
    assert unclassified_lines, (
        "an absolute-path drift must NOT be explained by output_metadata_drift"
    )


def test_output_metadata_drift_negative_control_present_present_mutation(
    tmp_path: Path, monkeypatch
):
    """NEGATIVE control for `output_metadata_drift`'s v38 narrowing (review
    remediation B finding 1, 260927): the differing path is workspace-
    relative (same shape as the positive case) and NAMES THE SAME SET of
    paths on both sides, but is `status: "present"` on BOTH sides with a
    different `sha256`/`size_bytes` -- a genuine output mutation or
    corruption, never debt #1944's cwd-relative "sees it as missing"
    signature. This must stay unclassified: a HIGH-severity bug this
    narrowing exists to fix was this exact shape getting the same
    "explained" label as the missing-vs-present case.
    """
    import duckdb

    from bathos.runlog.migrate import _attempt_staging_root, _build_and_diff, _import_candidates

    monkeypatch.chdir(tmp_path)
    backend = _simple_backend(tmp_path)
    output_file = tmp_path / "outputs" / "present_result.txt"
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_bytes(b"original content")

    write_run(
        Run(
            id="run-outmeta-mutated",
            project_slug="proj",
            command="p.py",
            argv=["python", "p.py"],
            git_hash="b" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS,
            duration_s=1.0,
            exit_code=0,
            status="completed",
            output_paths=["outputs/present_result.txt"],
        ),
        backend.catalog_dir,
    )
    compact(backend.catalog_dir)

    staging_root = _attempt_staging_root("outmeta-mutated-test")
    report, _unresolved, _ids = _import_candidates(backend.catalog_dir, staging_root=staging_root)
    assert report.locked == []

    # Stand in for "the file was mutated/corrupted between compacts": still
    # present, but a different sha256/size_bytes -- never "missing".
    mutated = json.dumps(
        [
            {
                "path": "outputs/present_result.txt",
                "status": "present",
                "size_bytes": 999,
                "mtime_unix": 789.0,
                "sha256": "d" * 64,
            }
        ]
    )
    con = duckdb.connect(str(backend.catalog_dir / "bathos.db"))
    try:
        con.execute(
            "UPDATE runs SET output_metadata = ? WHERE id = ?",
            [mutated, "run-outmeta-mutated"],
        )
        con.commit()
    finally:
        con.close()

    diff = _build_and_diff(backend.catalog_dir, "outmeta-mutated-test", step1_touched_run_ids=set())
    unclassified_lines = [
        u
        for u in diff.unclassified
        if u["table"] == "runs"
        and u["column"] == "output_metadata"
        and u["key"] == ["run-outmeta-mutated"]
    ]
    assert unclassified_lines, (
        "a present/present sha256 mutation must NOT be explained by output_metadata_drift"
    )


# --------------------------------------------------------------------------
# AC-28: abort leaves no imported event / no index.db; abort-retry-switch
# imports everything exactly once
# --------------------------------------------------------------------------


def _project_log_import_eids(backend) -> set[str]:
    """Every `eid` of an `origin: migration` event currently sitting in the
    project's own log directory (never the staging tree) -- step 4(c)'s
    ONLY legitimate source, so this is zero before a switch completes."""
    log_dir = backend.workspace / ".bth" / "log"
    eids: set[str] = set()
    if not log_dir.is_dir():
        return eids
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("origin") == "migration":
                eids.add(obj["eid"])
    return eids


def test_ac28_abort_leaves_no_imported_event_and_no_index_db(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    from bathos.index import index_db_path
    from bathos.runlog.migrate import migrate_to_log

    result = migrate_to_log(backend.catalog_dir)
    assert result.status == "residual_pending"  # stopped before the switch -- an "abort"

    assert _project_log_import_eids(backend) == set()
    assert not index_db_path(backend.catalog_dir).exists()
    assert not cutover_marker_path(backend.catalog_dir).exists()


def test_ac28_abort_retry_switch_imports_everything_exactly_once(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    from bathos.runlog.migrate import migrate_to_log

    # Abort (residual_pending, no --accept-residual).
    first = migrate_to_log(backend.catalog_dir)
    assert first.status == "residual_pending"
    assert _project_log_import_eids(backend) == set()

    # Retry -> switch (a fresh attempt: the aborted one's staging is wiped
    # and re-scanned from scratch, per spec "Re-running bth migrate --to-log").
    final = _converge(backend.catalog_dir)
    assert final.status == "switched"

    eids_in_log = list(_project_log_import_eids(backend))
    assert eids_in_log, "expected at least one imported event in the project log"
    # "exactly once": every distinct eid appears in exactly one raw JSON
    # line across every segment in the project log (not merely deduplicated
    # by the index -- the log itself must never carry a real duplicate).
    all_lines: list[dict] = []
    log_dir = backend.workspace / ".bth" / "log"
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                all_lines.append(json.loads(line))
    migration_eids = [obj["eid"] for obj in all_lines if obj.get("origin") == "migration"]
    assert len(migration_eids) == len(set(migration_eids)), (
        "an eid appeared more than once in the raw project log"
    )

    # And the mirror agrees (same segment names, same content, per D7).
    from bathos.runlog.project_id import read_project_id
    from bathos.runlog.writer import mirror_dir_for

    pid = read_project_id(backend.workspace / ".bth.toml")
    mirror_dir = mirror_dir_for(pid, "proj")
    mirror_eids: list[str] = []
    for f in sorted(mirror_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                obj = json.loads(line)
                if obj.get("origin") == "migration":
                    mirror_eids.append(obj["eid"])
    assert set(mirror_eids) == set(migration_eids)
    assert len(mirror_eids) == len(set(mirror_eids))


# --------------------------------------------------------------------------
# AC-29: a kill after each step 4 sub-step, re-run, same final state
# --------------------------------------------------------------------------


def _kill_after(monkeypatch, step_name: str):
    """Monkeypatch `bathos.runlog.migrate.<step_name>` to run its REAL
    implementation, then raise -- simulating a process kill that lands
    exactly after that sub-step completed on disk."""
    import bathos.runlog.migrate as migrate_mod

    original = getattr(migrate_mod, step_name)

    def _wrapped(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError(f"simulated kill after {step_name}")

    monkeypatch.setattr(migrate_mod, step_name, _wrapped)
    return original


@pytest.mark.parametrize(
    "step_name",
    [
        "_step4a_build_index",
        "_step4b_write_marker",
        "_step4c_move_staged_segments",
        "_step4d_rename_warm",
        "_step4e_delete_staging",
    ],
)
def test_ac29_kill_after_each_step4_substep_then_rerun_matches_uninterrupted(
    tmp_path: Path, monkeypatch, step_name: str
):
    from bathos.index import connect_read
    from bathos.runlog.migrate import migrate_to_log

    backend = _simple_backend(tmp_path)
    first = migrate_to_log(backend.catalog_dir)
    assert first.status == "residual_pending"
    accept = first.report_sha256

    original_step = _kill_after(monkeypatch, step_name)
    with pytest.raises(RuntimeError, match=f"simulated kill after {step_name}"):
        migrate_to_log(backend.catalog_dir, accept_residual=accept)

    # Restore JUST this one patched step (never monkeypatch.undo() -- that
    # would also revert the autouse squeue mock AND the suite-wide HOME
    # redirection `bathos_test_home`/`isolated_home` set up via the SAME
    # monkeypatch fixture instance, silently pointing list_registered_roots()
    # at the real ~/.bth/projects.toml for the rest of this test).
    import bathos.runlog.migrate as migrate_mod

    monkeypatch.setattr(migrate_mod, step_name, original_step)

    final = _converge(backend.catalog_dir)
    assert final.status in ("switched", "already_migrated")

    assert cutover_marker_path(backend.catalog_dir).exists()
    assert (backend.catalog_dir / "bathos.db.frozen").exists()
    assert not (backend.catalog_dir / "bathos.db").exists()

    con = connect_read(backend.catalog_dir)
    try:
        row = con.execute(
            "SELECT id, status, project_slug, command FROM runs WHERE id = ?", ["run-a"]
        ).fetchone()
    finally:
        con.close()
    assert row == ("run-a", "completed", "proj", "scripts/experiments/run-a.py")

    # No duplicate segment files (a retry after a kill must not re-number or
    # re-create an already-moved segment under a colliding name).
    log_dir = backend.workspace / ".bth" / "log"
    segment_names = [f.name for f in log_dir.glob("import-*.jsonl")]
    assert len(segment_names) == len(set(segment_names))

    # And no eid appears twice across the project log (same guard as AC-28).
    all_eids: list[str] = []
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                obj = json.loads(line)
                if obj.get("origin") == "migration":
                    all_eids.append(obj["eid"])
    assert len(all_eids) == len(set(all_eids))


# --- `postmortem_unset_default` (measured 2026-10-01) -------------------------
#
# Unit-level, against `_classify` directly: these assertions are about the
# class's exact firing conditions and its position in the ordering, which a
# fixture-built catalog cannot pin down as precisely.


def _classify_pm(column: str, legacy, staged, **kw):
    from bathos.runlog.migrate import _classify

    return _classify(
        "runs",
        ("run-1",),
        column,
        {column: legacy},
        {column: staged},
        step1_touched_run_ids=kw.get("step1", set()),
        cool_run_rows=kw.get("cool", {}),
        unresolved_ids=kw.get("unresolved", set()),
    )


@pytest.mark.parametrize(
    ("column", "default"),
    [
        ("postmortem_asset_links", "{}"),
        ("postmortem_hypothesis_status", "unassigned"),
        ("postmortem_override", "none"),
        ("postmortem_status", "unassigned"),
        ("postmortem_verdict_override", "none"),
    ],
)
def test_postmortem_unset_default_classifies(column: str, default: str):
    """Legacy "" vs the column's own typed default is a non-difference."""
    assert _classify_pm(column, "", default) == "postmortem_unset_default"


@pytest.mark.parametrize(
    ("column", "staged"),
    [
        ("postmortem_status", "final"),
        ("postmortem_hypothesis_status", "confirmed"),
        ("postmortem_override", "amend"),
        ("postmortem_verdict_override", "invalid"),
        ("postmortem_asset_links", '{"result": "outputs/r.json"}'),
    ],
)
def test_postmortem_unset_default_does_not_swallow_real_values(column: str, staged: str):
    """NEGATIVE CONTROL: legacy "" against a REAL staged value is information.

    It must stay unclassified and keep blocking the migration -- the class is
    pinned to an exact (column -> default) table precisely so it cannot widen
    into "legacy is empty, therefore ignore".
    """
    assert _classify_pm(column, "", staged) is None


def test_postmortem_unset_default_requires_the_matching_default():
    """A default belonging to a DIFFERENT column does not qualify."""
    assert _classify_pm("postmortem_status", "", "none") is None
    assert _classify_pm("postmortem_asset_links", "", "unassigned") is None


def test_postmortem_unset_default_only_fires_on_empty_legacy():
    """A legacy value that is not "" is a real difference, not an unset row."""
    assert _classify_pm("postmortem_status", "final", "unassigned") is None


def test_postmortem_unset_default_is_not_applied_to_other_tables():
    from bathos.runlog.migrate import _classify

    assert (
        _classify(
            "campaign_runs",
            ("c-1", "r-1"),
            "postmortem_status",
            {"postmortem_status": ""},
            {"postmortem_status": "unassigned"},
            step1_touched_run_ids=set(),
            cool_run_rows={},
            unresolved_ids=set(),
        )
        is None
    )


def test_postmortem_unset_default_yields_to_earlier_classes():
    """It is tested LAST, so a residual an earlier class owns keeps that class.

    Without the ordering guarantee this row would read as a harmless unset
    default and silently stop being reported as step-1 touched.
    """
    assert (
        _classify_pm("postmortem_status", "", "unassigned", step1={"run-1"})
        == "step1_pulled_or_reaped"
    )
    assert (
        _classify_pm("postmortem_status", "", "unassigned", unresolved={"run-1"})
        == "unresolvable_project"
    )


def test_postmortem_defaults_match_the_fold():
    """`_POSTMORTEM_UNSET_DEFAULTS` must track `fold_runs.py`'s setdefaults.

    Those `row.setdefault(...)` calls are the authoritative source of what
    the fold stages. If one moves and this table does not, every residual
    this class exists for silently falls back to unclassified and
    `bth migrate --to-log` aborts with no hint that a default changed.
    """
    import inspect
    import re

    from bathos.runlog import fold_runs
    from bathos.runlog.migrate import _POSTMORTEM_UNSET_DEFAULTS

    src = inspect.getsource(fold_runs)
    found = dict(
        re.findall(r'row\.setdefault\(\s*"(postmortem_[a-z_]+)"\s*,\s*"([^"]*)"\s*\)', src)
    )
    missing = set(_POSTMORTEM_UNSET_DEFAULTS) - set(found)
    assert not missing, f"no fold setdefault found for {sorted(missing)}"
    for col, default in _POSTMORTEM_UNSET_DEFAULTS.items():
        assert found[col] == default, (
            f"{col}: migrate expects {default!r} but fold_runs sets {found[col]!r}"
        )


def test_postmortem_unset_default_yields_to_fragment_not_yet_compacted():
    """The class that actually competes for these rows keeps them.

    `fragment_not_yet_compacted` fires when a current cool fragment already
    carries the staged value -- true for the postmortem columns of any run
    with a fragment. If the new block were ever moved above that check, these
    rows would be relabelled; this asserts the ordering directly.
    """
    assert (
        _classify_pm(
            "postmortem_status",
            "",
            "unassigned",
            cool={"run-1": {"postmortem_status": "unassigned"}},
        )
        == "fragment_not_yet_compacted"
    )


def test_postmortem_unset_default_refuses_a_row_that_has_a_postmortem():
    """NEGATIVE CONTROL for the whole-row gate.

    `postmortem.py` validates neither `status` nor `hypothesis_status`
    against an enum, so a real postmortem could write "" into one of the five
    columns. Such a row must stay unclassified -- refusing the migration --
    rather than being waved through and silently rewritten.
    """
    from bathos.runlog.migrate import _classify

    lrow = dict.fromkeys(
        (
            "postmortem_asset_links",
            "postmortem_hypothesis_status",
            "postmortem_override",
            "postmortem_status",
            "postmortem_verdict_override",
        ),
        "",
    )
    lrow["postmortem_path"] = "scripts/experiments/x.py.abc.bth.postmortem.toml"
    srow = {**lrow, "postmortem_status": "unassigned"}
    assert (
        _classify(
            "runs",
            ("run-1",),
            "postmortem_status",
            lrow,
            srow,
            step1_touched_run_ids=set(),
            cool_run_rows={},
            unresolved_ids=set(),
        )
        is None
    )


_PM_FIVE_EMPTY = dict.fromkeys(
    (
        "postmortem_asset_links",
        "postmortem_hypothesis_status",
        "postmortem_override",
        "postmortem_status",
        "postmortem_verdict_override",
    ),
    "",
)


def _classify_pm_row(column: str, staged: str, **evidence):
    """`_classify` on a whole legacy row: five empty columns plus `evidence` overrides."""
    from bathos.runlog.migrate import _classify

    lrow = {**_PM_FIVE_EMPTY, "postmortem_path": "", "postmortem_author": "", **evidence}
    srow = {**lrow, column: staged}
    return _classify(
        "runs",
        ("run-1",),
        column,
        lrow,
        srow,
        step1_touched_run_ids=set(),
        cool_run_rows={},
        unresolved_ids=set(),
    )


def test_postmortem_unset_default_accepts_a_summary_only_annotation():
    """Measured 2026-10-17 on Engaging: four `oaf` runs carry a free-text
    `postmortem_summary` and nothing else of a postmortem. A real postmortem sets
    `postmortem_path`/`postmortem_author` with the summary (compact.py's apply and
    fold_runs's event fold both write them together), so a summary alone must not
    block the cut-over."""
    assert (
        _classify_pm_row("postmortem_status", "unassigned", postmortem_summary="M2.7 spike PASS.")
        == "postmortem_unset_default"
    )


@pytest.mark.parametrize("evidence", ["postmortem_path", "postmortem_author"])
def test_postmortem_unset_default_still_refuses_path_or_author_evidence(evidence: str):
    """NEGATIVE CONTROL for the narrowed gate: path or author present, even with
    a summary, means a postmortem record exists; the empty status column is then
    information and the residual must stay unclassified."""
    assert (
        _classify_pm_row(
            "postmortem_status",
            "unassigned",
            postmortem_summary="M2.7 spike PASS.",
            **{evidence: "x"},
        )
        is None
    )


def test_postmortem_unset_default_summary_only_does_not_swallow_a_real_value():
    """NEGATIVE CONTROL: a summary-only row whose staged column holds a real
    value (not the typed default) is still a difference."""
    assert _classify_pm_row("postmortem_status", "final", postmortem_summary="note") is None


def test_postmortem_unset_default_accepts_legacy_null():
    """A legacy NULL reads as "no value" exactly as "" does."""
    assert _classify_pm("postmortem_status", None, "unassigned") == "postmortem_unset_default"


def test_postmortem_unset_default_clears_the_residual_end_to_end():
    """Integration: these residuals must stop reaching `unclassified`.

    The unit tests above exercise `_classify` directly; this one drives
    `_diff_tables`, which is what actually decides whether
    `bth migrate --to-log` aborts.
    """
    from bathos.runlog.migrate import _diff_tables

    five = {
        "postmortem_asset_links": "{}",
        "postmortem_hypothesis_status": "unassigned",
        "postmortem_override": "none",
        "postmortem_status": "unassigned",
        "postmortem_verdict_override": "none",
    }
    legacy_row = {"id": "run-1", **dict.fromkeys(five, ""), "postmortem_path": ""}
    staged_row = {"id": "run-1", **five, "postmortem_path": ""}

    lines, unclassified = _diff_tables(
        {"runs": {("run-1",): legacy_row}},
        {"runs": set(legacy_row)},
        {"runs": True},
        {"runs": {("run-1",): staged_row}},
        step1_touched_run_ids=set(),
        cool_run_rows={},
        unresolved_ids=set(),
    )
    assert unclassified == [], unclassified
    assert {line.cls for line in lines} == {"postmortem_unset_default"}
    assert len(lines) == len(five)


# no_scheduler: a host with no SLURM (titanix)
def test_no_scheduler_cuts_over_without_querying_squeue(tmp_path: Path, monkeypatch):
    """`--no-scheduler` is the operator's assertion that this host runs no
    SLURM. A host without `squeue` must reach the switch: the queue is not
    queried at all, so its absence cannot refuse the cut-over."""

    backend = _simple_backend(tmp_path)

    def _must_not_run():
        raise AssertionError("squeue must not be queried under no_scheduler")

    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", _must_not_run)

    result = _converge(backend.catalog_dir, no_scheduler=True)
    assert result.status == "switched"
    assert cutover_marker_path(backend.catalog_dir).exists()


def test_no_scheduler_refuses_while_a_running_run_carries_a_slurm_job_id(
    tmp_path: Path, monkeypatch
):
    """A `running` run with a slurm job id is a job this host cannot rule
    out, so `no_scheduler` must refuse rather than assume an empty queue."""
    from types import SimpleNamespace

    from bathos.runlog.migrate import _check_squeue

    monkeypatch.setattr(
        "bathos.catalog.read_runs",
        lambda _cd: [SimpleNamespace(status="running", slurm_job_id="424242")],
    )
    monkeypatch.setattr(
        "bathos.runlog.migrate.my_squeue_job_ids",
        lambda: (_ for _ in ()).throw(AssertionError("squeue must not be queried")),
    )

    conflict, error = _check_squeue(tmp_path, no_scheduler=True)
    assert conflict == []
    assert error is not None
    assert "424242" in error
    assert "cannot rule those jobs out" in error


def test_no_scheduler_ignores_finished_runs_and_old_submit_records(tmp_path: Path, monkeypatch):
    """Only `running` rows count: a host that once submitted and finished
    jobs must not refuse forever on stale slurm ids."""
    from types import SimpleNamespace

    from bathos.runlog.migrate import _check_squeue

    monkeypatch.setattr(
        "bathos.catalog.read_runs",
        lambda _cd: [SimpleNamespace(status="finished", slurm_job_id="424242")],
    )
    assert _check_squeue(tmp_path, no_scheduler=True) == ([], None)


# --------------------------------------------------------------------------
# Supersessions
# --------------------------------------------------------------------------

_NEW_SCHEMA_EDGE = (
    "INSERT INTO supersession_edges VALUES "
    "('e1', 'run', 'run-a', 'run', 'run-b', 'rerun', 't', '2020-01-02T00:00:00+00:00')"
)


def _two_runs(tmp_path: Path):
    backend = _simple_backend(tmp_path)
    write_run(
        Run(
            id="run-b",
            project_slug="proj",
            command="scripts/experiments/run-b.py",
            argv=["python", "run-b.py"],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=BASE_TS + timedelta(seconds=5),
            duration_s=1.0,
            exit_code=0,
            status="completed",
        ),
        backend.catalog_dir,
    )
    compact(backend.catalog_dir)
    return backend


def _supersede_legacy(db_path: Path) -> None:
    from bathos.supersession import SUPERSESSION_EDGES_DDL

    with duckdb.connect(str(db_path)) as con:
        con.execute(SUPERSESSION_EDGES_DDL)
        con.execute(_NEW_SCHEMA_EDGE)


def _listed(catalog_dir: Path) -> set[str]:
    from bathos.query import list_runs

    return {r.id for r in list_runs(catalog_dir)}


def _doctor(catalog_dir: Path, monkeypatch) -> tuple[dict, str]:
    from bathos.cli_cyclopts import app
    from tests._cyclopts_runner import CyclopticRunner

    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
    # Doctor also checks the git repository it runs in; keep this checkout's settings out.
    monkeypatch.chdir(catalog_dir)
    res = CyclopticRunner().invoke(app, ["doctor"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout), res.stderr


@pytest.mark.parametrize("old_schema", [False, True], ids=["current", "from_to"])
def test_migration_carries_supersessions_over(tmp_path: Path, old_schema: bool):
    backend = _two_runs(tmp_path)
    if old_schema:
        with duckdb.connect(str(backend.catalog_dir / "bathos.db")) as con:
            con.execute("DROP TABLE IF EXISTS supersession_edges")
            con.execute(
                "CREATE TABLE supersession_edges (record_id VARCHAR, from_type VARCHAR, "
                "from_id VARCHAR, to_type VARCHAR, to_id VARCHAR, reason VARCHAR, "
                "declared_at VARCHAR)"
            )
            con.execute(
                "INSERT INTO supersession_edges VALUES ('e1', 'run', 'run-a', 'run', 'run-b', "
                "'rerun', '2020-01-02T00:00:00+00:00')"
            )
    else:
        _supersede_legacy(backend.catalog_dir / "bathos.db")

    assert _converge(backend.catalog_dir).status == "switched"
    assert _listed(backend.catalog_dir) == {"run-b"}


def test_supersessions_lost_by_an_earlier_migration_are_reported_and_restored(
    tmp_path: Path, monkeypatch
):
    from bathos.runlog.migrate import import_legacy_post_cutover

    backend = _two_runs(tmp_path)
    cat = backend.catalog_dir
    assert _converge(cat).status == "switched"
    assert "missing_supersessions" not in _doctor(cat, monkeypatch)[0]
    # As 0.24.0 left it: the edge is in the frozen database and nowhere else.
    _supersede_legacy(cat / "bathos.db.frozen")
    assert _listed(cat) == {"run-a", "run-b"}

    out, err = _doctor(cat, monkeypatch)
    assert out["missing_supersessions"] == 1
    assert "bth migrate --import-legacy" in out["supersession_warning"]
    assert "bth migrate --import-legacy" in err

    assert import_legacy_post_cutover(cat).status == "imported"
    assert _listed(cat) == {"run-b"}
    assert "missing_supersessions" not in _doctor(cat, monkeypatch)[0]
    assert "appended=0 " in import_legacy_post_cutover(cat).detail
