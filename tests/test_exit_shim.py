"""Exit shim negative controls (WP12c; spec 261123 §6.1). Real child processes throughout.

Limit, tested below: a process that leaves through os._exit writes no record, and the merge
tolerates that. A process started with -I or -S never loads the shim, so it writes none either.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bathos.catalog import read_runs
from bathos.parity.exit_shim import (
    SHIM_SOURCE,
    STATUS_NO_STORE,
    finish_shim,
    load_loaded_files,
    merge_records,
    prepare_shim,
)
from bathos.runner import run_script


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.delenv("BTH_SEED", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return tmp_path


def _shim_env(tmp: Path, run_id: str = "run-shim", prior_pythonpath: str | None = None) -> tuple[dict, Path]:
    env = dict(os.environ)
    env.pop("BTH_SHIM_DIR", None)
    if prior_pythonpath is not None:
        env["PYTHONPATH"] = prior_pythonpath
    shim_dir, status = prepare_shim(tmp, run_id, env)
    assert status == "prepared", status
    assert shim_dir is not None
    return env, shim_dir


def _run_py(code_or_script: list[str], env: dict, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *code_or_script],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_project_sitecustomize_still_runs_chained(clean_env: Path) -> None:
    proj = clean_env / "proj"
    proj.mkdir()
    marker = clean_env / "project_ran.txt"
    (proj / "sitecustomize.py").write_text(
        f"open(r'{marker}', 'w').write('yes')\n", encoding="utf-8"
    )
    env, shim_dir = _shim_env(clean_env, prior_pythonpath=str(proj))
    proc = _run_py(["-c", "pass"], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8") == "yes"
    merged = merge_records(shim_dir)
    (child,) = merged["processes"]
    assert child["chain"] == "chained"


def test_a_failing_project_sitecustomize_does_not_fail_the_program(clean_env: Path) -> None:
    proj = clean_env / "proj"
    proj.mkdir()
    (proj / "sitecustomize.py").write_text("raise RuntimeError('project bug')\n", encoding="utf-8")
    env, shim_dir = _shim_env(clean_env, prior_pythonpath=str(proj))
    proc = _run_py(["-c", "print('still running')"], env, clean_env)
    assert proc.returncode == 0
    assert "still running" in proc.stdout
    (child,) = merge_records(shim_dir)["processes"]
    assert child["chain"] == "failed:RuntimeError"


def test_two_worker_processes_each_leave_a_record(clean_env: Path) -> None:
    env, shim_dir = _shim_env(clean_env)
    script = clean_env / "workers.py"
    script.write_text(
        "import subprocess, sys\n"
        "for _ in range(2):\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n",
        encoding="utf-8",
    )
    proc = _run_py([str(script)], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    merged = merge_records(shim_dir)
    pids = [p["pid"] for p in merged["processes"]]
    assert len(pids) == 3, pids
    assert len(set(pids)) == 3


def test_shim_on_and_off_give_bitwise_equal_output(clean_env: Path) -> None:
    script = clean_env / "deterministic.py"
    script.write_text(
        "import hashlib, os, random\n"
        "random.seed(int(os.environ['BTH_SEED']))\n"
        "vals = [random.random() for _ in range(5)]\n"
        "print(hashlib.sha256(repr(vals).encode()).hexdigest(), repr(vals))\n",
        encoding="utf-8",
    )
    base = dict(os.environ)
    base.pop("PYTHONPATH", None)
    base["BTH_SEED"] = "7"

    off_env = dict(base)
    off_env.pop("BTH_SHIM_DIR", None)
    off = _run_py([str(script)], off_env, clean_env)

    on_env, _shim_dir = _shim_env(clean_env, prior_pythonpath=None)
    on_env["BTH_SEED"] = "7"
    on = _run_py([str(script)], on_env, clean_env)

    assert off.returncode == 0 and on.returncode == 0
    assert off.stdout.encode("utf-8") == on.stdout.encode("utf-8")


def test_seed_counter_sees_getenv_get_and_subscript(clean_env: Path) -> None:
    env, shim_dir = _shim_env(clean_env)
    env["BTH_SEED"] = "5"
    script = clean_env / "reads.py"
    script.write_text(
        "import os\n"
        "os.getenv('BTH_SEED')\n"
        "os.environ.get('BTH_SEED')\n"
        "os.environ['BTH_SEED']\n",
        encoding="utf-8",
    )
    proc = _run_py([str(script)], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    merged = merge_records(shim_dir)
    assert merged["seed_reads"] == 3
    (child,) = merged["processes"]
    assert child["counter"] == "captured"


def test_os_exit_leaves_no_record_and_the_merge_tolerates_it(clean_env: Path, monkeypatch) -> None:
    store = clean_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    env, shim_dir = _shim_env(clean_env)
    script = clean_env / "hard_exit.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'import os; os._exit(0)'], check=True)\n",
        encoding="utf-8",
    )
    proc = _run_py([str(script)], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    merged = merge_records(shim_dir)
    # Only the parent wrote a record: the os._exit child is absent, and nothing fails.
    assert len(merged["processes"]) == 1
    assert merged["coverage"] == "exit_hook_only"
    assert finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env) == "stored"
    assert not shim_dir.exists()


def test_shim_never_raises_into_the_program(clean_env: Path) -> None:
    blocker = clean_env / "not_a_dir.txt"
    blocker.write_text("x", encoding="utf-8")
    env = dict(os.environ)
    env["BTH_SHIM_DIR"] = str(blocker)  # records cannot be written under a file
    env["PYTHONPATH"] = ""
    shim_dir = clean_env / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(SHIM_SOURCE, encoding="utf-8")
    env["PYTHONPATH"] = str(shim_dir)
    proc = _run_py(["-c", "print('intact')"], env, clean_env)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "intact"


def test_shim_source_imports_only_the_standard_library() -> None:
    tree = ast.parse(SHIM_SOURCE)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    assert names, "expected the shim to import something"
    outside = sorted(n for n in names if n not in sys.stdlib_module_names)
    assert outside == []
    assert "bathos" not in names


def test_no_parity_store_is_a_recorded_status(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    env, shim_dir = _shim_env(clean_env)
    status = finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env)
    assert status == STATUS_NO_STORE
    assert not shim_dir.exists()


def test_a_planted_secret_path_is_not_stored(clean_env: Path) -> None:
    shim_dir = clean_env / "shimrec"
    shim_dir.mkdir()
    secret = "ghp_" + "A" * 24
    (shim_dir / "1.json").write_text(
        '{"schema": "bathos.exit_shim/1", "pid": 1, "ppid": 0, "seed_reads": 0,'
        ' "chain": "absent", "counter": "captured",'
        f' "modules": [{{"module": "m", "path": "/x/{secret}.py", "sha256": "{"0" * 64}"}}]}}',
        encoding="utf-8",
    )
    merged = merge_records(shim_dir)
    assert merged["modules"][0]["path"] == "failed:secret_in_path"
    assert secret not in repr(merged)


def test_runner_stores_the_merged_record_for_a_real_run(clean_env: Path, monkeypatch) -> None:
    store = clean_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = clean_env / "repo"
    repo.mkdir()
    script = repo / "reads.py"
    script.write_text(
        "import os\nos.getenv('BTH_SEED')\nos.environ['BTH_SEED']\n",
        encoding="utf-8",
    )
    rc = run_script(
        [sys.executable, str(script)],
        "testproj",
        clean_env / "catalog",
        [],
        [],
        cwd=repo,
        no_sidecar=True,
        seed=42,
    )
    assert rc == 0
    (run,) = read_runs(clean_env / "catalog")
    record = load_loaded_files(store, run.id)
    assert record["seed_reads"] == 2
    assert record["coverage"] == "exit_hook_only"
    assert any(p["seed_reads"] == 2 for p in record["processes"])
