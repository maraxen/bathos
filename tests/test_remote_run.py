"""Tests for Cross-Host Run Sync Part 2 / Option D (`bth run --bth-on-remote`).

Covers:
- `run.remote_dispatched` fold (including equal-ts ordering), `bth reap` `remote_host_skipped`,
  and subsequent `import_run_bundle` merge with zero `RunImportConflictError` (AC-12).
- `BTH_RUN_ID` propagation honored ONLY when `BTH_REMOTE_LAUNCH=1`, strict canonical UUID check.
- Remote preflight NEVER exports `BTH_LOG_MODE=1` on non-SLURM remote hosts.
- Option E declared outputs refusal fires BEFORE any SSH subprocess call.
- Remote exit (0 and non-zero) pulls bundle via `pull_path()`, imports (`import_method="remote_launch"`),
  and returns the remote exit code.
- Dropped SSH leaves local stub intact, raises `RemoteLaunchError` naming `bth sync --pull`,
  and recovers cleanly via `import_run_bundle` / `selective_pull_runs` (`sync --pull`).
- CLI (`bth run --bth-on-remote` / `--bth-remote-worktree` / `--bth-push-bundle` / `--bth-remote-bth`)
  and MCP `run` wiring.
- NC-7 (`src/bathos/export.py` untouched) and NC-10 (zero `import myxcel`).
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from bathos.cli_cyclopts import app
from bathos.config import load_project_config
from bathos.errors import (
    BathosErrorCode,
    RemoteLaunchError,
    RemoteOutputsUndeclaredError,
    RunImportConflictError,
)
from bathos.mcp import mcp_run_tool, run_tool
from bathos.mcp_auth import get_or_create_token
from bathos.query import get_run, latest_import_receipt
from bathos.reap import _classify_reap_candidates, reap_runs
from bathos.remote_run import launch_remote_run
from bathos.run_bundle import export_run_bundle, import_run_bundle
from bathos.runlog.envelope import build_envelope
from bathos.runlog.fold_runs import fold_run
from bathos.runlog.ingest import run_ingest
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, read_project_id, register_main_root
from bathos.runner import run_script
from bathos.sync import selective_pull_runs
from tests._cyclopts_runner import CyclopticRunner
from tests.runlog.conftest import make_git_repo, write_bth_toml

runner = CyclopticRunner()


def _init_log_catalog(cat_dir: Path) -> None:
    cat_dir.mkdir(parents=True, exist_ok=True)
    cutover_marker_path(cat_dir).write_text(
        json.dumps({"at": "2026-11-25T00:00:00Z", "bathos": "test", "attempt": "1", "segments": []}),
        encoding="utf-8",
    )


def _setup_project(
    root: Path,
    *,
    slug: str = "proj",
    remote_name: str = "titanix",
    remote_host: str = "titanix",
    remote_root: str = "/tmp/remote_proj",
    with_sidecar: bool = True,
    outputs_roots: list[str] | None = None,
    exit_code: int = 0,
) -> tuple[Path, str, Path]:
    repo = make_git_repo(root)
    write_bth_toml(repo, slug=slug)
    bth_toml = repo / ".bth.toml"
    bth_toml.write_text(
        bth_toml.read_text(encoding="utf-8")
        + f'\n[remotes.{remote_name}]\nhost = "{remote_host}"\nremote_root = "{remote_root}"\n',
        encoding="utf-8",
    )
    assign_project_id(repo)
    pid = read_project_id(bth_toml)
    assert pid is not None
    register_main_root(repo)

    script = repo / "scripts" / "experiments" / "probe.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "out_dir = Path('outputs')\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "(out_dir / 'res.txt').write_text('ok\\n', encoding='utf-8')\n"
        "rp = os.environ.get('BTH_RESULTS_PATH')\n"
        "if rp:\n"
        "    Path(rp).write_text(json.dumps({'x': 1.0}), encoding='utf-8')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    if with_sidecar:
        roots = outputs_roots if outputs_roots is not None else ["outputs/res.txt"]
        roots_toml = f"[outputs]\nroots = {json.dumps(roots)}\n" if roots else ""
        sc = repo / "scripts" / "experiments" / "probe.bth.toml"
        sc.write_text(
            '[experiment]\nhypothesis = "h"\n'
            '[outcomes.pass]\ncondition = "x > 0"\ndecision = "keep"\nreasoning = "positive x"\n'
            '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "drop"\nis_residual = true\nreasoning = "fallback"\n'
            '[result_schema]\nx = "float"\n'
            + roots_toml,
            encoding="utf-8",
        )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init project"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, pid, script


# ---------------------------------------------------------------------------
# Deliverable 2: run.remote_dispatched fold + reap guard + zero-conflict merge
# ---------------------------------------------------------------------------


def test_remote_dispatched_fold_equal_ts_reap_guard_and_bundle_merge(tmp_path: Path, monkeypatch):
    loc_home = tmp_path / "loc_home"
    monkeypatch.setenv("HOME", str(loc_home))
    loc_cat = tmp_path / "loc_cat"
    _init_log_catalog(loc_cat)
    loc_repo, loc_pid, _ = _setup_project(tmp_path / "loc_repo")

    sc_bytes = (loc_repo / "scripts" / "experiments" / "probe.bth.toml").read_bytes()
    sc_sha = hashlib.sha256(sc_bytes).hexdigest()
    git_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=loc_repo, text=True
    ).strip()

    run_id = "019abcde-0000-7000-8000-000000000101"
    old_ts = (datetime.now(UTC) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")

    # Equal timestamp, and deliberately give stub a lexicographically higher eid
    # to verify live_general & _running_claim sort run.remote_dispatched before run.started.
    stub_ev = build_envelope(
        kind="run.remote_dispatched",
        entity=[run_id],
        data={
            "id": run_id,
            "project_slug": "proj",
            "command": "stub-cmd",
            "argv": ["stub-cmd"],
            "git_hash": git_sha,
            "git_branch": "main",
            "git_dirty": False,
            "timestamp": old_ts,
            "status": "running",
            "hostname": "titanix.mit.edu",
            "sidecar_sha256": sc_sha,
            "sidecar_path": "scripts/experiments/probe.bth.toml",
        },
        main_root=loc_repo,
        worktree_root=loc_repo,
        project="proj",
        project_id=loc_pid,
        writer="local.1.1",
        seq=1,
        ts=old_ts,
        eid="zzzz-stub-eid",
    )
    started_ev = build_envelope(
        kind="run.started",
        entity=[run_id],
        data={
            "id": run_id,
            "project_slug": "proj",
            "command": "python scripts/experiments/probe.py",
            "argv": ["python", "scripts/experiments/probe.py"],
            "git_hash": git_sha,
            "git_branch": "main",
            "git_dirty": False,
            "timestamp": old_ts,
            "hostname": "titanix-node02",
            "sidecar_sha256": sc_sha,
            "sidecar_path": "scripts/experiments/probe.bth.toml",
        },
        main_root=loc_repo,
        worktree_root=loc_repo,
        project="proj",
        project_id=loc_pid,
        writer="titanix.2.1",
        seq=1,
        ts=old_ts,
        eid="aaaa-started-eid",
    )
    finished_ev = build_envelope(
        kind="run.finished",
        entity=[run_id],
        data={
            "id": run_id,
            "project_slug": "proj",
            "command": "python scripts/experiments/probe.py",
            "argv": ["python", "scripts/experiments/probe.py"],
            "git_hash": git_sha,
            "git_branch": "main",
            "git_dirty": False,
            "timestamp": old_ts,
            "status": "completed",
            "exit_code": 0,
            "duration_s": 2.5,
            "outcome": "pass",
            "hostname": "titanix-node02",
            "sidecar_sha256": sc_sha,
            "sidecar_path": "scripts/experiments/probe.bth.toml",
        },
        main_root=loc_repo,
        worktree_root=loc_repo,
        project="proj",
        project_id=loc_pid,
        writer="titanix.2.1",
        seq=2,
        ts=old_ts,
        eid="aaaa-finished-eid",
    )

    folded_pending = fold_run([stub_ev])
    assert folded_pending["status"] == "running"
    assert folded_pending["hostname"] == "titanix.mit.edu"
    assert folded_pending["command"] == "stub-cmd"

    folded_running = fold_run([stub_ev, started_ev])
    assert folded_running["status"] == "running"
    assert folded_running["hostname"] == "titanix-node02"
    assert folded_running["command"] == "python scripts/experiments/probe.py"

    folded_done = fold_run([stub_ev, started_ev, finished_ev])
    assert folded_done["status"] == "completed"
    assert folded_done["hostname"] == "titanix-node02"
    assert folded_done["outcome"] == "pass"

    # Persist local stub, verify bth reap skips it with remote_host_skipped
    seg = loc_repo / ".bth" / "log" / "stub.jsonl"
    seg.parent.mkdir(parents=True, exist_ok=True)
    seg.write_text(json.dumps(stub_ev) + "\n", encoding="utf-8")
    run_ingest(loc_cat)

    cands, skipped = reap_runs(loc_cat, older_than_h=24, apply=True)
    assert cands == []
    assert any(r.id == run_id and reason == "remote_host_skipped" for r, reason in skipped)

    # Export remote run.started + run.finished from separate remote catalog & import onto stub
    rem_home = tmp_path / "rem_home"
    monkeypatch.setenv("HOME", str(rem_home))
    rem_cat = tmp_path / "rem_cat"
    _init_log_catalog(rem_cat)
    rem_repo = tmp_path / "rem_repo"
    shutil.copytree(loc_repo, rem_repo)
    (rem_repo / ".bth" / "log" / "stub.jsonl").unlink(missing_ok=True)
    register_main_root(rem_repo)
    rem_seg = rem_repo / ".bth" / "log" / "rem.jsonl"
    rem_seg.write_text(
        json.dumps(started_ev) + "\n" + json.dumps(finished_ev) + "\n",
        encoding="utf-8",
    )
    run_ingest(rem_cat)
    bundle_path = tmp_path / "remote.bthbundle"
    export_run_bundle(run_id, bundle_path, catalog_dir=rem_cat)

    monkeypatch.setenv("HOME", str(loc_home))
    imp = import_run_bundle(
        bundle_path,
        worktree_root=loc_repo,
        catalog_dir=loc_cat,
        import_method="remote_launch",
        remote_name="titanix",
    )
    assert imp["ok"] is True
    assert imp["status"] == "imported"
    fetched = get_run(run_id, loc_cat, include_superseded=True)
    assert fetched is not None
    assert fetched.status == "completed"
    assert fetched.hostname == "titanix-node02"
    assert fetched.outcome == "pass"

    # Conflicting sidecar/git_hash on incoming run.started STILL raises RunImportConflictError
    bad_started = build_envelope(
        kind="run.started",
        entity=[run_id],
        data={
            **started_ev["data"],
            "git_hash": "deadbeef" * 5,
        },
        main_root=loc_repo,
        worktree_root=loc_repo,
        project="proj",
        project_id=loc_pid,
        writer="titanix.9.1",
        seq=1,
        ts=old_ts,
        eid="bbbb-bad-started",
    )
    monkeypatch.setenv("HOME", str(rem_home))
    bad_cat = tmp_path / "bad_cat"
    _init_log_catalog(bad_cat)
    rem_seg.write_text(json.dumps(bad_started) + "\n", encoding="utf-8")
    run_ingest(bad_cat)
    bad_bundle = tmp_path / "bad.bthbundle"
    export_run_bundle(run_id, bad_bundle, allow_missing_sidecar=True, catalog_dir=bad_cat)
    monkeypatch.setenv("HOME", str(tmp_path / "loc_home2"))
    loc_cat2 = tmp_path / "loc_cat2"
    _init_log_catalog(loc_cat2)
    loc_repo2, loc_pid2, _ = _setup_project(tmp_path / "loc_repo2")
    stub_ev2 = build_envelope(
        kind="run.remote_dispatched",
        entity=[run_id],
        data={**stub_ev["data"]},
        main_root=loc_repo2,
        worktree_root=loc_repo2,
        project="proj",
        project_id=loc_pid2,
        writer="local.1.1",
        seq=1,
        ts=old_ts,
        eid="zzzz-stub-eid-2",
    )
    seg2 = loc_repo2 / ".bth" / "log" / "stub.jsonl"
    seg2.parent.mkdir(parents=True, exist_ok=True)
    seg2.write_text(json.dumps(stub_ev2) + "\n", encoding="utf-8")
    run_ingest(loc_cat2)
    with pytest.raises(RunImportConflictError, match="git_hash conflicts with remote_dispatched"):
        import_run_bundle(
            bad_bundle, worktree_root=loc_repo2, allow_missing_sidecar=True, catalog_dir=loc_cat2
        )


# ---------------------------------------------------------------------------
# Deliverable 3: BTH_RUN_ID propagation in runner.py
# ---------------------------------------------------------------------------


def test_bth_run_id_honored_only_when_remote_launch_and_strict_uuid(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "cat"
    _init_log_catalog(cat)
    repo, _, script = _setup_project(tmp_path / "repo")

    canonical_id = "019abcde-1234-7000-8000-000000000222"

    # 1. Ignored when BTH_REMOTE_LAUNCH != "1" (even if BTH_RUN_ID is invalid or valid)
    monkeypatch.delenv("BTH_REMOTE_LAUNCH", raising=False)
    monkeypatch.setenv("BTH_RUN_ID", "../not-a-uuid")
    rc = run_script(
        [sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc == 0

    monkeypatch.setenv("BTH_RUN_ID", canonical_id)
    rc2 = run_script(
        [sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc2 == 0
    assert get_run(canonical_id, cat) is None

    # 2. Honored when BTH_REMOTE_LAUNCH == "1" and canonical UUID
    monkeypatch.setenv("BTH_REMOTE_LAUNCH", "1")
    monkeypatch.setenv("BTH_RUN_ID", canonical_id)
    rc3 = run_script(
        [sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc3 == 0
    found = get_run(canonical_id, cat)
    assert found is not None
    assert found.id == canonical_id

    # 3. Rejected with RemoteLaunchError on invalid / non-canonical / traversal BTH_RUN_ID
    for bad in ("../etc/passwd", "not-a-uuid", "019abcde123470008000000000000222", "{019abcde-1234-7000-8000-000000000222}"):
        monkeypatch.setenv("BTH_RUN_ID", bad)
        with pytest.raises(RemoteLaunchError, match="Invalid BTH_RUN_ID"):
            run_script(
                [sys.executable, str(script)],
                project_slug="proj",
                catalog_dir=cat,
                output_paths=[],
                tags=[],
                cwd=repo,
            )


# ---------------------------------------------------------------------------
# Deliverable 4: Option E preflight refusal BEFORE any SSH call
# ---------------------------------------------------------------------------


def test_option_e_refusal_fires_before_any_ssh_call(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BTH_OUTPUT_DIR", raising=False)
    cat = tmp_path / "cat"
    _init_log_catalog(cat)
    repo, _, script = _setup_project(tmp_path / "repo", outputs_roots=[])

    ssh_calls: list[list[str]] = []

    def _boom_subprocess(cmd, *args, **kwargs):  # noqa: ARG001
        ssh_calls.append(list(cmd))
        raise AssertionError(f"subprocess must not be called before Option E check: {cmd}")

    monkeypatch.setattr("bathos.remote_run.subprocess.run", _boom_subprocess)

    with pytest.raises(RemoteOutputsUndeclaredError):
        launch_remote_run(
            script_path=str(script.relative_to(repo)),
            remote_name="titanix",
            project_slug="proj",
            catalog_dir=cat,
            cwd=repo,
        )
    assert ssh_calls == []

    # Also through MCP run_tool -> structured error envelope, zero SSH calls
    monkeypatch.chdir(repo)
    res = run_tool(
        script_path=str(script.relative_to(repo)),
        project_slug="proj",
        catalog_dir=str(cat),
        on_remote="titanix",
    )
    assert res["ok"] is False
    assert res["error_code"] == BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED.value
    assert ssh_calls == []


def test_a_login_node_is_refused_before_a_run_is_recorded(tmp_path: Path, monkeypatch):
    from bathos.remote_exec import LOGIN_NODE_EXIT

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "cat"
    _init_log_catalog(cat)
    repo, _, script = _setup_project(tmp_path / "repo")
    real_run = subprocess.run
    sent: list[str] = []

    def login_node(cmd, *args, **kwargs):
        if cmd[0] != "ssh":
            return real_run(cmd, *args, **kwargs)
        sent.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, LOGIN_NODE_EXIT, stdout="", stderr="")

    monkeypatch.setattr("bathos.remote_run.subprocess.run", login_node)
    with pytest.raises(RemoteLaunchError, match="bth submit"):
        launch_remote_run(
            script_path=str(script.relative_to(repo)),
            remote_name="titanix",
            project_slug="proj",
            catalog_dir=cat,
            cwd=repo,
        )
    assert len(sent) == 1
    assert not [p for p in repo.rglob("*.jsonl") if "remote_dispatched" in p.read_text()]


def test_unknown_remote_raises_remote_launch_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "cat"
    _init_log_catalog(cat)
    repo, _, script = _setup_project(tmp_path / "repo")

    with pytest.raises(RemoteLaunchError, match="not configured"):
        launch_remote_run(
            script_path=str(script.relative_to(repo)),
            remote_name="unknown-host",
            project_slug="proj",
            catalog_dir=cat,
            cwd=repo,
        )


# ---------------------------------------------------------------------------
# End-to-end simulated remote SSH harness (preflight, non-SLURM log mode,
# exit 0 & non-zero, push_bundle, remote_bth, dropped SSH recovery)
# ---------------------------------------------------------------------------


def _make_simulated_ssh_harness(
    *,
    rem_home: Path,
    rem_cat: Path,
    remote_log_mode: bool = True,
    simulate_drop_on_run: bool = False,
    simulate_drop_on_export: bool = False,
    record_cmds: list[tuple[list[str], dict]] | None = None,
):
    """Build a fake subprocess.run + pull_path pair that executes remote SSH commands
    with `HOME=rem_home` (and NEVER SLURM_JOB_ID)."""
    if remote_log_mode:
        _init_log_catalog(rem_cat)
    else:
        rem_cat.mkdir(parents=True, exist_ok=True)

    real_run = subprocess.run

    def _fake_subproc_run(cmd, *args, **kwargs):
        cmd_list = list(cmd)
        if cmd_list and cmd_list[0] == "ssh":
            remote_shell = cmd_list[-1]
            rem_env = {
                "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
                "HOME": str(rem_home),
                "BTH_CATALOG_DIR": str(rem_cat),
                "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            }
            if record_cmds is not None:
                record_cmds.append((cmd_list, dict(rem_env)))

            # Check whether this is the remote `bth run` execution step
            if "BTH_REMOTE_LAUNCH=1" in remote_shell:
                if simulate_drop_on_run:
                    return subprocess.CompletedProcess(
                        cmd_list, 255, stdout="", stderr="Connection to titanix closed by remote host"
                    )
                # Ensure BTH_LOG_MODE is NEVER set by remote_run
                assert "BTH_LOG_MODE=1" not in remote_shell

            if "bundle export" in remote_shell and simulate_drop_on_export:
                return subprocess.CompletedProcess(
                    cmd_list, 255, stdout="", stderr="ssh: connect to host titanix: Connection timed out"
                )

            # Rewrite `bth` invocation in shell to current python -m bathos.cli_cyclopts if needed
            exec_env = rem_env.copy()
            # Provide a shim `bth` executable in rem_home/.local/bin/bth if not created yet
            shim_dir = rem_home / ".local" / "bin"
            shim_dir.mkdir(parents=True, exist_ok=True)
            shim_bth = shim_dir / "bth"
            if not shim_bth.exists():
                shim_bth.write_text(
                    f"#!/bin/sh\nexec {shlex_quote(sys.executable)} -m bathos.cli_cyclopts \"$@\"\n",
                    encoding="utf-8",
                )
                shim_bth.chmod(0o755)
            exec_env["PATH"] = f"{shim_dir}:{exec_env['PATH']}"

            sub_kwargs = dict(kwargs)
            sub_kwargs["env"] = exec_env
            return real_run(["sh", "-c", remote_shell], *args, **sub_kwargs)

        return real_run(cmd, *args, **kwargs)

    def _fake_pull_path(host: str, remote_path: str, local_dest: str) -> None:  # noqa: ARG001
        rp = remote_path.rstrip("/") if remote_path.endswith("/") else remote_path
        src = rem_home / rp[2:] if rp.startswith("~/") else Path(rp)
        dest_dir = Path(local_dest.rstrip("/") or local_dest)
        dest_dir.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dest_dir, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dest_dir / src.name)

    return _fake_subproc_run, _fake_pull_path


def shlex_quote(s: str) -> str:
    import shlex

    return shlex.quote(s)


@pytest.mark.parametrize("remote_log_mode", [True, False])
def test_remote_run_preflight_never_sets_bth_log_mode_and_pushes_back_on_zero_and_nonzero_exit(
    tmp_path: Path, monkeypatch, remote_log_mode: bool
):
    loc_home = tmp_path / "loc_home"
    rem_home = tmp_path / "rem_home"
    monkeypatch.setenv("HOME", str(loc_home))
    loc_cat = tmp_path / "loc_cat"
    rem_cat = tmp_path / "rem_cat"
    _init_log_catalog(loc_cat)

    loc_repo, _, script = _setup_project(
        tmp_path / "loc_repo",
        remote_root=str(tmp_path / "rem_repo"),
        exit_code=3,  # Non-zero script exit code MUST still pull & import bundle!
    )
    rem_repo = tmp_path / "rem_repo"
    shutil.copytree(loc_repo, rem_repo)

    recorded: list[tuple[list[str], dict]] = []
    fake_run, fake_pull = _make_simulated_ssh_harness(
        rem_home=rem_home,
        rem_cat=rem_cat,
        remote_log_mode=remote_log_mode,
        record_cmds=recorded,
    )

    monkeypatch.setattr("bathos.remote_run.subprocess.run", fake_run)
    monkeypatch.setattr("bathos.remote_run.pull_path", fake_pull)

    res = launch_remote_run(
        script_path="scripts/experiments/probe.py",
        remote_name="titanix",
        project_slug="proj",
        catalog_dir=loc_cat,
        cwd=loc_repo,
    )
    assert res["exit_code"] == 3
    assert res["remote_log_mode"] is remote_log_mode
    assert res["import_method"] == "remote_launch"
    assert res["import_status"] == "imported"

    # Preflight & execution never exported BTH_LOG_MODE=1
    for cmd_list, env_dict in recorded:
        assert "BTH_LOG_MODE=1" not in cmd_list[-1]
        assert "BTH_LOG_MODE" not in env_dict

    run_id = res["run_id"]
    fetched = get_run(run_id, loc_cat, include_superseded=True)
    assert fetched is not None
    assert fetched.id == run_id
    assert fetched.exit_code == 3
    assert fetched.status == "failed"
    assert fetched.imported_from_host is not None
    assert fetched.import_method == "remote_launch"

    receipt = latest_import_receipt(run_id, loc_cat)
    assert receipt is not None
    assert receipt["import_method"] == "remote_launch"

    # Remote tmp bundle cleaned up best-effort
    assert not (rem_home / ".bth" / "tmp" / f"{run_id}.bthbundle").exists()


def test_remote_run_push_bundle_and_remote_bth_and_remote_worktree(tmp_path: Path, monkeypatch):
    loc_home = tmp_path / "loc_home"
    rem_home = tmp_path / "rem_home"
    monkeypatch.setenv("HOME", str(loc_home))
    loc_cat = tmp_path / "loc_cat"
    rem_cat = tmp_path / "rem_cat"
    _init_log_catalog(loc_cat)

    # Set up remote repo at older commit, then add a new commit locally
    loc_repo, _, _ = _setup_project(
        tmp_path / "loc_repo",
        remote_root=str(tmp_path / "default_remote_root"),
        exit_code=0,
    )
    custom_wt = tmp_path / "custom_rem_wt"
    shutil.copytree(loc_repo, custom_wt)

    # New local commit that remote does NOT have yet
    (loc_repo / "scripts" / "experiments" / "new_probe.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path('outputs').mkdir(parents=True, exist_ok=True)\n"
        "(Path('outputs') / 'new.txt').write_text('pushed\\n', encoding='utf-8')\n"
        "rp = os.environ.get('BTH_RESULTS_PATH')\n"
        "if rp:\n    Path(rp).write_text(json.dumps({'x': 2.0}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (loc_repo / "scripts" / "experiments" / "new_probe.bth.toml").write_text(
        '[experiment]\nhypothesis = "pushed"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\nreasoning = "positive x"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "drop"\nis_residual = true\nreasoning = "fallback"\n'
        '[result_schema]\nx = "float"\n'
        '[outputs]\nroots = ["outputs/new.txt"]\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=loc_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "new probe"], cwd=loc_repo, check=True, capture_output=True)
    local_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=loc_repo, text=True).strip()

    # Custom remote_bth script
    custom_bth = rem_home / "custom" / "my-bth"
    custom_bth.parent.mkdir(parents=True, exist_ok=True)
    custom_bth.write_text(
        f"#!/bin/sh\nexec {shlex_quote(sys.executable)} -m bathos.cli_cyclopts \"$@\"\n",
        encoding="utf-8",
    )
    custom_bth.chmod(0o755)

    fake_run, fake_pull = _make_simulated_ssh_harness(
        rem_home=rem_home,
        rem_cat=rem_cat,
        remote_log_mode=True,
    )
    monkeypatch.setattr("bathos.remote_run.subprocess.run", fake_run)
    monkeypatch.setattr("bathos.remote_run.pull_path", fake_pull)

    res = launch_remote_run(
        script_path="scripts/experiments/new_probe.py",
        remote_name="titanix",
        project_slug="proj",
        catalog_dir=loc_cat,
        cwd=loc_repo,
        remote_worktree=str(custom_wt),
        push_bundle=True,
        remote_bth=str(custom_bth),
    )
    assert res["exit_code"] == 0
    assert res["remote_worktree"] == str(custom_wt)

    rem_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=custom_wt, text=True).strip()
    assert rem_head == local_head

    fetched = get_run(res["run_id"], loc_cat, include_superseded=True)
    assert fetched is not None
    assert fetched.status == "completed"
    assert fetched.outcome == "pass"
    assert fetched.git_hash == local_head


def test_dropped_ssh_preserves_stub_and_recovers_via_sync_pull(
    tmp_path: Path, monkeypatch, capsys
):
    loc_home = tmp_path / "loc_home"
    rem_home = tmp_path / "rem_home"
    monkeypatch.setenv("HOME", str(loc_home))
    loc_cat = tmp_path / "loc_cat"
    rem_cat = tmp_path / "rem_cat"
    _init_log_catalog(loc_cat)

    loc_repo, _, _ = _setup_project(
        tmp_path / "loc_repo",
        remote_root=str(tmp_path / "rem_repo"),
        exit_code=0,
    )
    rem_repo = tmp_path / "rem_repo"
    shutil.copytree(loc_repo, rem_repo)

    # Simulate SSH dropping during remote run
    fake_run_drop, fake_pull = _make_simulated_ssh_harness(
        rem_home=rem_home,
        rem_cat=rem_cat,
        remote_log_mode=True,
        simulate_drop_on_run=True,
    )
    sent: list[str] = []

    def recording_run(argv, **kwargs):
        sent.append(argv[-1])
        return fake_run_drop(argv, **kwargs)

    monkeypatch.setattr("bathos.remote_run.subprocess.run", recording_run)
    monkeypatch.setattr("bathos.remote_run.pull_path", fake_pull)
    # Every run is past its limit: a killed one looks like a lost connection.
    monkeypatch.setattr("bathos.remote_run._RUN_LIMIT_S", 0)

    with pytest.raises(RemoteLaunchError) as exc_info:
        launch_remote_run(
            script_path="scripts/experiments/probe.py",
            remote_name="titanix",
            project_slug="proj",
            catalog_dir=loc_cat,
            cwd=loc_repo,
        )
    msg = str(exc_info.value)
    assert "at the limit of 24 h" in capsys.readouterr().err
    assert "timeout -s INT" in sent[-1], "the run would be stopped without time to save"
    assert "bth sync --pull --remote-name titanix --run " in msg
    run_id = msg.split("--run ")[-1].strip().split()[0]

    # Local stub remains intact, status="running", and protected from bth reap (even 48h later)
    stub_run = get_run(run_id, loc_cat, include_superseded=True)
    assert stub_run is not None
    assert stub_run.status == "running"
    assert stub_run.hostname == "titanix"

    cands, skipped, _, _ = _classify_reap_candidates(
        [stub_run], now=datetime.now(UTC) + timedelta(hours=48), older_than_h=24
    )
    assert cands == []
    assert any(r.id == run_id and reason == "remote_host_skipped" for r, reason in skipped)

    # Now remote actually completed the run under that BTH_RUN_ID; recover via sync_pull!
    monkeypatch.setenv("HOME", str(rem_home))
    monkeypatch.setenv("BTH_REMOTE_LAUNCH", "1")
    monkeypatch.setenv("BTH_RUN_ID", run_id)
    rem_rc = run_script(
        [sys.executable, str(rem_repo / "scripts" / "experiments" / "probe.py")],
        project_slug="proj",
        catalog_dir=rem_cat,
        output_paths=[],
        tags=[],
        cwd=rem_repo,
    )
    assert rem_rc == 0
    monkeypatch.delenv("BTH_REMOTE_LAUNCH", raising=False)
    monkeypatch.delenv("BTH_RUN_ID", raising=False)

    monkeypatch.setenv("HOME", str(loc_home))

    # Hook bathos.sync.subprocess.run and bathos.cluster.pull_path to fake SSH + pull_path
    fake_run_ok, fake_pull_ok = _make_simulated_ssh_harness(
        rem_home=rem_home,
        rem_cat=rem_cat,
        remote_log_mode=True,
    )
    monkeypatch.setattr("bathos.sync.subprocess.run", fake_run_ok)
    monkeypatch.setattr("bathos.cluster.pull_path", fake_pull_ok)

    cfg = load_project_config(loc_repo / ".bth.toml")
    pull_res = selective_pull_runs(
        "titanix",
        cfg,
        loc_cat,
        run_ids=[run_id],
        project_root=loc_repo,
        worktree_root=loc_repo,
    )
    assert pull_res["ok"] is True
    assert pull_res["imported_count"] == 1

    recovered = get_run(run_id, loc_cat, include_superseded=True)
    assert recovered is not None
    assert recovered.status == "completed"
    assert recovered.outcome == "pass"
    assert recovered.import_method == "sync_pull"


# ---------------------------------------------------------------------------
# Deliverable 5: CLI & MCP wiring + NC-7 / NC-10 negative controls
# ---------------------------------------------------------------------------


def test_cli_and_mcp_remote_run_wiring(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "cat"
    _init_log_catalog(cat)
    repo, _, _ = _setup_project(tmp_path / "repo")
    monkeypatch.chdir(repo)

    captured: list[dict] = []

    def _fake_launch(**kwargs):
        captured.append(kwargs)
        return {
            "run_id": "019abcde-0000-7000-8000-000000000999",
            "exit_code": 0,
            "remote": kwargs["remote_name"],
            "host": "titanix",
            "remote_worktree": kwargs["remote_worktree"] or "/tmp/remote_proj",
            "remote_log_mode": True,
            "import_method": "remote_launch",
            "import_status": "imported",
            "bundle_sha256": "a" * 64,
            "outcome": "pass",
        }

    with patch("bathos.remote_run.launch_remote_run", side_effect=_fake_launch):
        # CLI path
        cli_res = runner.invoke(
            app,
            [
                "run",
                "--bth-on-remote",
                "titanix",
                "--bth-remote-worktree",
                "/srv/wt",
                "--bth-push-bundle",
                "--bth-remote-bth",
                "/opt/bth",
                "--catalog-dir",
                str(cat),
                "--",
                "scripts/experiments/probe.py",
                "--lr",
                "0.01",
            ],
        )
        assert cli_res.exit_code == 0, cli_res.output
        assert len(captured) == 1
        assert captured[0]["remote_name"] == "titanix"
        assert captured[0]["remote_worktree"] == "/srv/wt"
        assert captured[0]["push_bundle"] is True
        assert captured[0]["remote_bth"] == "/opt/bth"
        assert captured[0]["script_path"] == "scripts/experiments/probe.py"
        assert captured[0]["args"] == ["--lr", "0.01"]

        # MCP path
        token = get_or_create_token()
        mcp_res = asyncio.run(
            mcp_run_tool(
                script_path="scripts/experiments/probe.py",
                args=["--lr", "0.02"],
                catalog_dir=str(cat),
                on_remote="titanix",
                remote_worktree="/srv/wt2",
                push_bundle=True,
                remote_bth="/opt/bth2",
                token=token,
            )
        )
        assert mcp_res["ok"] is True
        assert mcp_res["run_id"] == "019abcde-0000-7000-8000-000000000999"
        assert mcp_res["import_method"] == "remote_launch"
        assert len(captured) == 2
        assert captured[1]["remote_worktree"] == "/srv/wt2"
        assert captured[1]["push_bundle"] is True
        assert captured[1]["remote_bth"] == "/opt/bth2"


def test_remote_stub_row_records_prereg_unverifiable_with_remote_launch_reason(
    tmp_path: Path, monkeypatch
):
    # WP19: the local stub cannot check the remote's sidecar, so it says so. The remote host records
    # its own prereg status on its own row.
    import json

    from bathos import remote_run as remote_run_mod

    monkeypatch.setenv("HOME", str(tmp_path / "loc_home"))
    loc_cat = tmp_path / "loc_cat"
    rem_cat = tmp_path / "rem_cat"
    _init_log_catalog(loc_cat)
    loc_repo, _, _script = _setup_project(
        tmp_path / "loc_repo", remote_root=str(tmp_path / "rem_repo")
    )
    shutil.copytree(loc_repo, tmp_path / "rem_repo")
    fake_run, fake_pull = _make_simulated_ssh_harness(
        rem_home=tmp_path / "rem_home",
        rem_cat=rem_cat,
        remote_log_mode=False,
        record_cmds=[],
    )
    monkeypatch.setattr("bathos.remote_run.subprocess.run", fake_run)
    monkeypatch.setattr("bathos.remote_run.pull_path", fake_pull)
    stubs: list = []
    real_emit = remote_run_mod._emit_remote_dispatched_stub

    def _capture(**kwargs):
        stubs.append(kwargs["run"])
        return real_emit(**kwargs)

    monkeypatch.setattr(remote_run_mod, "_emit_remote_dispatched_stub", _capture)
    launch_remote_run(
        script_path="scripts/experiments/probe.py",
        remote_name="titanix",
        project_slug="proj",
        catalog_dir=loc_cat,
        cwd=loc_repo,
    )
    assert len(stubs) == 1
    assert stubs[0].prereg_status == "unverifiable"
    assert json.loads(stubs[0].metadata)["prereg_anchor"]["reason"] == "remote_launch"


def test_nc7_and_nc10_export_untouched_and_zero_myxcel_imports():
    repo_root = Path(__file__).resolve().parents[1]
    base_ref: str | None = None
    for candidate in ("main", "origin/main"):
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", candidate],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            base_ref = candidate
            break
    if base_ref is not None:
        diff = subprocess.run(
            ["git", "diff", base_ref, "--", "src/bathos/export.py"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert diff.stdout.strip() == "", f"NC-7 violated: src/bathos/export.py modified:\n{diff.stdout}"
    else:
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", "src/bathos/export.py"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert status.stdout.strip() == "", (
            f"NC-7 violated: src/bathos/export.py dirty:\n{status.stdout}"
        )

    for py_file in (repo_root / "src" / "bathos").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "myxcel" and not alias.name.startswith("myxcel."), (
                        f"NC-10 violated in {py_file}:{node.lineno}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "myxcel" and not node.module.startswith("myxcel."), (
                    f"NC-10 violated in {py_file}:{node.lineno}"
                )
