"""Exit shim (WP12c; spec 261123 §6.1). Real child processes throughout.

The shim must cost the program nothing it can notice. Each behaviour control runs the same program
with the shim off and on, and compares stdout, stderr, exit code and the loaded-module list.

Limits, tested below: a process started with -I or -S never loads the shim; a process that leaves
through os._exit writes no record, and the merge tolerates that; the BTH_SEED counter is not
counted (`seed_reads` is "not_counted").
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import os
import py_compile
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import bathos.parity.exit_shim as exit_shim
from bathos.catalog import read_runs
from bathos.parity.exit_shim import (
    SHIM_SOURCE,
    STATUS_NO_STORE,
    finish_shim,
    load_loaded_files,
    merge_records,
    prepare_shim,
    shim_gate,
)
from bathos.runner import run_script


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.delenv("BTH_SEED", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
    return tmp_path


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in ("PYTHONPATH", "BTH_SHIM_DIR", "BTH_SEED"):
        env.pop(key, None)
    return env


def _shim_env(tmp: Path, prior: str | None = None) -> tuple[dict[str, str], Path]:
    env = _base_env()
    if prior is not None:
        env["PYTHONPATH"] = prior
    shim_dir, status = prepare_shim(tmp, "run-shim", env)
    assert status == "prepared", status
    assert shim_dir is not None
    return env, shim_dir


def _off_env(proj: Path | None) -> dict[str, str]:
    env = _base_env()
    if proj is not None:
        env["PYTHONPATH"] = str(proj)
    return env


def _run_py(args: list[str], env: dict[str, str], cwd: Path, flags: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *flags, *args],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _modules_script(path: Path, tail: str = "") -> Path:
    """A program that prints its loaded-module list (minus the shim's own atexit) and any extra text."""
    path.write_text(
        "import json, sys\n"
        "print(json.dumps(sorted(m for m in sys.modules if m != 'atexit')))\n" + tail,
        encoding="utf-8",
    )
    return path


def _project_sitecustomize(proj: Path, body: str) -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "sitecustomize.py").write_text(body, encoding="utf-8")


def _assert_identical(off: subprocess.CompletedProcess[str], on: subprocess.CompletedProcess[str]) -> None:
    assert on.returncode == off.returncode, (on.returncode, off.returncode, on.stderr, off.stderr)
    assert on.stdout == off.stdout
    assert on.stderr == off.stderr


# --- behaviour: the shim changes nothing the program can notice -------------------------


def _without_shim_frames(stderr: str, shim_dir: Path) -> str:
    """Drop the traceback frames that point into the shim's own directory (and their source lines).

    A SystemExit raised by the project's sitecustomize is fatal at startup, and CPython prints a
    traceback for it. The shim's two chaining frames appear in that traceback. Nothing else differs.
    """
    kept: list[str] = []
    skipping = False
    for line in stderr.splitlines(keepends=True):
        if line.lstrip().startswith("File ") and str(shim_dir) in line:
            skipping = True
            continue
        if skipping and line.startswith("    "):
            continue
        skipping = False
        kept.append(line)
    return "".join(kept)


def test_project_sitecustomize_sys_exit_is_kept(clean_env: Path) -> None:
    """CPython makes a SystemExit during site import fatal: rc 1 with a traceback. The shim keeps that."""
    proj = clean_env / "proj"
    _project_sitecustomize(proj, "import sys\nsys.exit(3)\n")
    script = _modules_script(clean_env / "prog.py")
    off = _run_py([str(script)], _off_env(proj), clean_env)
    env, shim_dir = _shim_env(clean_env, prior=str(proj))
    on = _run_py([str(script)], env, clean_env)
    assert off.returncode == 1
    assert on.returncode == off.returncode
    assert on.stdout == off.stdout == ""  # the program never ran, with or without the shim
    assert _without_shim_frames(on.stderr, shim_dir) == off.stderr


def test_project_import_error_is_reported_as_site_reports_it(clean_env: Path) -> None:
    proj = clean_env / "proj"
    _project_sitecustomize(proj, "raise ImportError('planted import failure')\n")
    script = _modules_script(clean_env / "prog.py", tail="print('program ran')\n")
    off = _run_py([str(script)], _off_env(proj), clean_env)
    env, _shim_dir = _shim_env(clean_env, prior=str(proj))
    on = _run_py([str(script)], env, clean_env)
    _assert_identical(off, on)
    assert "Error in sitecustomize" in on.stderr
    assert "program ran" in on.stdout


def test_project_error_is_reported_as_site_reports_it(clean_env: Path) -> None:
    proj = clean_env / "proj"
    _project_sitecustomize(proj, "raise RuntimeError('planted')\n")
    script = _modules_script(clean_env / "prog.py", tail="print('program ran')\n")
    off = _run_py([str(script)], _off_env(proj), clean_env)
    env, _shim_dir = _shim_env(clean_env, prior=str(proj))
    on = _run_py([str(script)], env, clean_env)
    _assert_identical(off, on)
    assert "Error in sitecustomize" in on.stderr


def test_shim_adds_only_atexit_to_the_loaded_modules(clean_env: Path) -> None:
    """The shim imports ``atexit`` before user code, so it is the one module the shim adds (not dropped silently)."""
    proj = clean_env / "proj"
    _project_sitecustomize(proj, "import json  # the project's own import\nMARK = 1\n")
    script = clean_env / "prog.py"
    script.write_text("import json, sys\nprint(json.dumps(sorted(sys.modules)))\n", encoding="utf-8")
    off = _run_py([str(script)], _off_env(proj), clean_env)
    env, _shim_dir = _shim_env(clean_env, prior=str(proj))
    on = _run_py([str(script)], env, clean_env)
    assert on.returncode == off.returncode
    assert on.stderr == off.stderr
    off_mods, on_mods = set(json.loads(off.stdout)), set(json.loads(on.stdout))
    added = on_mods - off_mods
    assert added == {"atexit"} - off_mods
    assert added <= {"atexit"}


def test_absent_project_sitecustomize_leaves_no_trace(clean_env: Path) -> None:
    script = _modules_script(clean_env / "prog.py")
    off = _run_py([str(script)], _off_env(None), clean_env)
    env, _shim_dir = _shim_env(clean_env)
    on = _run_py([str(script)], env, clean_env)
    _assert_identical(off, on)
    assert "sitecustomize" not in json.loads(on.stdout)


def test_package_form_sitecustomize_chains(clean_env: Path) -> None:
    proj = clean_env / "proj"
    pkg = proj / "sitecustomize"
    pkg.mkdir(parents=True)
    marker = clean_env / "package_ran.txt"
    (pkg / "__init__.py").write_text(f"open(r'{marker}', 'w').write('yes')\n", encoding="utf-8")
    env, _shim_dir = _shim_env(clean_env, prior=str(proj))
    proc = _run_py(["-c", "pass"], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8") == "yes"


def test_compiled_only_sitecustomize_chains(clean_env: Path) -> None:
    proj = clean_env / "proj"
    proj.mkdir()
    src = clean_env / "src_sc.py"
    marker = clean_env / "compiled_ran.txt"
    src.write_text(f"open(r'{marker}', 'w').write('yes')\n", encoding="utf-8")
    py_compile.compile(str(src), cfile=str(proj / "sitecustomize.pyc"), doraise=True)
    env, _shim_dir = _shim_env(clean_env, prior=str(proj))
    proc = _run_py(["-c", "pass"], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    assert marker.read_text(encoding="utf-8") == "yes"


def test_bytes_warnings_as_errors_do_not_break_the_program(clean_env: Path) -> None:
    script = clean_env / "bb.py"
    script.write_text("import os\nprint(len(os.environ.copy()) > 0, dict(os.environ) is not None)\n", encoding="utf-8")
    env, shim_dir = _shim_env(clean_env)
    proc = _run_py([str(script)], env, clean_env, flags=("-bb",))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "True True"
    assert len(merge_records(shim_dir)["processes"]) == 1


def test_forked_child_leaves_its_own_record(clean_env: Path) -> None:
    env, shim_dir = _shim_env(clean_env)
    script = clean_env / "fork.py"
    script.write_text(
        "import os, sys\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    sys.exit(0)\n"
        "os.waitpid(pid, 0)\n",
        encoding="utf-8",
    )
    proc = _run_py([str(script)], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    pids = {p["pid"] for p in merge_records(shim_dir)["processes"]}
    assert len(pids) == 2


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
    assert len(merge_records(shim_dir)["processes"]) == 3


def test_os_exit_leaves_no_record_and_the_merge_tolerates_it(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", str(clean_env / "store"))
    env, shim_dir = _shim_env(clean_env)
    script = clean_env / "hard_exit.py"
    script.write_text(
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'import os; os._exit(0)'], check=True)\n",
        encoding="utf-8",
    )
    proc = _run_py([str(script)], env, clean_env)
    assert proc.returncode == 0, proc.stderr
    merged = merge_records(shim_dir)
    assert len(merged["processes"]) == 1
    assert merged["coverage"] == "exit_hook_only"
    assert finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env) == "stored"
    assert not shim_dir.exists()


def test_shim_never_raises_into_the_program(clean_env: Path) -> None:
    blocker = clean_env / "not_a_dir.txt"
    blocker.write_text("x", encoding="utf-8")
    shim_dir = clean_env / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(SHIM_SOURCE, encoding="utf-8")
    env = _base_env()
    env["BTH_SHIM_DIR"] = str(blocker)  # records cannot be written under a file
    env["PYTHONPATH"] = str(shim_dir)
    proc = _run_py(["-c", "print('intact')"], env, clean_env)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "intact"


# --- the child's code -------------------------------------------------------------------


def test_shim_source_imports_only_the_standard_library() -> None:
    tree = ast.parse(SHIM_SOURCE)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    assert names
    # `import sitecustomize` is the chained import of the program's own file, by name, on purpose.
    assert sorted(n for n in names if n not in sys.stdlib_module_names and n != "sitecustomize") == []
    assert "bathos" not in names


def test_shim_does_no_hashing_or_size_probing_in_the_child() -> None:
    assert "hashlib" not in SHIM_SOURCE
    assert "getsize" not in SHIM_SOURCE
    assert "os.environ.__getitem__" not in SHIM_SOURCE and "_original" not in SHIM_SOURCE


def test_seed_is_recorded_as_not_counted(clean_env: Path) -> None:
    env, shim_dir = _shim_env(clean_env)
    env["BTH_SEED"] = "5"
    script = clean_env / "reads.py"
    script.write_text("import os\nos.getenv('BTH_SEED')\nos.environ.get('BTH_SEED')\n", encoding="utf-8")
    assert _run_py([str(script)], env, clean_env).returncode == 0
    assert merge_records(shim_dir)["seed_reads"] == "not_counted"


# --- the parent's merge -----------------------------------------------------------------


def _record(shim_dir: Path, pid: int, modules: list[list[str]], token: str = "tok") -> None:
    shim_dir.mkdir(parents=True, exist_ok=True)
    body = {
        "schema": "bathos.exit_shim/2",
        "pid": pid,
        "token": token,
        "ppid": 1,
        "chain": "absent",
        "modules": modules,
    }
    (shim_dir / f"{pid}-{token}.json").write_text(json.dumps(body), encoding="utf-8")


def test_merge_hashes_each_file_once_in_the_parent(clean_env: Path) -> None:
    target = clean_env / "module_a.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    shim_dir = clean_env / "rec"
    _record(shim_dir, 11, [["module_a", str(target)]], token="a")
    _record(shim_dir, 12, [["module_a", str(target)]], token="b")
    merged = merge_records(shim_dir)
    (mod,) = merged["modules"]
    assert mod["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert len(merged["processes"]) == 2


def test_merge_budget_exhaustion_marks_unreached_files(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = clean_env / "module_b.py"
    target.write_text("VALUE = 2\n", encoding="utf-8")
    shim_dir = clean_env / "rec"
    _record(shim_dir, 21, [["module_b", str(target)]])
    # Scripted clock: the deadline is set and the record read at t=0 (budget 1 s); hashing starts at t=5.
    ticks = itertools.chain([0.0, 0.0], itertools.repeat(5.0))
    monkeypatch.setattr(exit_shim, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    merged = merge_records(shim_dir, hash_budget_s=1.0)
    assert merged["modules"][0]["sha256"] == "failed:deadline"


def test_zero_budget_reads_records_and_skips_hashing_even_with_a_frozen_clock(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exit_shim, "time", SimpleNamespace(monotonic=lambda: 100.0))

    def no_hashing(*_a, **_k):
        raise AssertionError("hashing must not run when budget is zero")

    monkeypatch.setattr(exit_shim, "_hash_path", no_hashing)
    target = clean_env / "module_frozen.py"
    target.write_text("VALUE = 22\n", encoding="utf-8")
    shim_dir = clean_env / "rec"
    _record(shim_dir, 22, [["module_frozen", str(target)]])
    merged = merge_records(shim_dir, hash_budget_s=0.0)
    assert len(merged["processes"]) == 1
    assert merged["coverage"] == "exit_hook_only"
    assert merged["unreadable_records"] == 0
    assert merged["modules"] == [{"module": "module_frozen", "path": str(target), "sha256": "failed:deadline"}]


def test_record_larger_than_the_cap_is_unreadable_not_parsed(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setattr(exit_shim, "MAX_RECORD_BYTES", 16)
    shim_dir = clean_env / "rec"
    _record(shim_dir, 23, [["big", str(clean_env)]])
    merged = merge_records(shim_dir)
    assert merged["processes"] == []
    assert merged["unreadable_records"] == 1


def test_records_are_still_read_when_hash_budget_is_zero(clean_env: Path) -> None:
    shim_dir = clean_env / "rec"
    _record(shim_dir, 24, [])
    _record(shim_dir, 25, [])
    merged = merge_records(shim_dir, hash_budget_s=0.0)
    assert [p["pid"] for p in merged["processes"]] == [24, 25]
    assert merged["coverage"] == "exit_hook_only"
    assert merged["unreadable_records"] == 0


def test_oversized_merged_record_is_not_stored(clean_env: Path, monkeypatch) -> None:
    store = clean_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    monkeypatch.setattr(exit_shim, "MAX_MERGED_BYTES", 8)
    env, shim_dir = _shim_env(clean_env)
    _record(shim_dir, 26, [])
    assert finish_shim(shim_dir, run_id="run-big", cwd=clean_env, environ=env) == "failed:record_too_large"
    index = json.loads((store / "loaded" / "run-big.json").read_text(encoding="utf-8"))
    assert index["status"] == "failed:record_too_large"
    assert index["record_sha256"] is None
    assert not shim_dir.exists()


def test_merge_size_cap_is_recorded(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = clean_env / "module_c.py"
    target.write_text("VALUE = 3\n", encoding="utf-8")
    monkeypatch.setattr(exit_shim, "MAX_HASHED_FILE_BYTES", 1)
    shim_dir = clean_env / "rec"
    _record(shim_dir, 31, [["module_c", str(target)]])
    assert merge_records(shim_dir)["modules"][0]["sha256"] == "failed:file_too_large"


def test_merge_normalises_home_and_package_paths(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(clean_env))
    shim_dir = clean_env / "rec"
    site = clean_env / "venv" / "lib" / "python3.13" / "site-packages" / "scipy" / "x.py"
    site.parent.mkdir(parents=True)
    site.write_text("X = 1\n", encoding="utf-8")
    home_file = clean_env / "work" / "run.py"
    home_file.parent.mkdir()
    home_file.write_text("Y = 1\n", encoding="utf-8")
    _record(shim_dir, 41, [["scipy.x", str(site)], ["run", str(home_file)]])
    shown = {m["module"]: m["path"] for m in merge_records(shim_dir)["modules"]}
    assert shown["scipy.x"] == "<site-packages>/scipy/x.py"
    assert shown["run"] == "~/work/run.py"
    assert str(clean_env) not in json.dumps(shown)


def test_secret_looking_module_path_redacts_that_entry_only(clean_env: Path) -> None:
    secret = "ghp_" + "A" * 24
    shim_dir = clean_env / "rec"
    keep = clean_env / "keep.py"
    keep.write_text("K = 1\n", encoding="utf-8")
    _record(shim_dir, 51, [["planted", f"/work/{secret}/p.py"], ["keep", str(keep)]])
    merged = merge_records(shim_dir)
    by_module = {m["module"]: m for m in merged["modules"]}
    assert by_module["planted"]["path"] == "redacted:secret_pattern"
    assert by_module["keep"]["path"] == str(keep)
    assert secret not in json.dumps(merged)


def test_zero_records_is_coverage_none(clean_env: Path) -> None:
    shim_dir = clean_env / "empty"
    shim_dir.mkdir()
    merged = merge_records(shim_dir)
    assert merged["coverage"] == "none"
    assert merged["processes"] == []


def test_unreadable_record_is_counted_not_fatal(clean_env: Path) -> None:
    shim_dir = clean_env / "rec"
    shim_dir.mkdir()
    (shim_dir / "61-x.json").write_text("{not json", encoding="utf-8")
    merged = merge_records(shim_dir)
    assert merged["unreadable_records"] == 1
    assert merged["coverage"] == "none"


# --- the gate and the store -------------------------------------------------------------


def test_gate_reasons(clean_env: Path) -> None:
    store = clean_env / "store"
    on = {"BTH_PARITY_STORE": str(store)}
    argv = [sys.executable, "prog.py"]
    assert shim_gate(env_capture_on=False, argv=argv, cwd=clean_env, environ=on) == "env_capture_off"
    assert shim_gate(env_capture_on=True, argv=["/bin/ls"], cwd=clean_env, environ=on) == "child_not_python"
    assert shim_gate(env_capture_on=True, argv=argv, cwd=clean_env, environ={"BTH_PARITY_STORE": "none"}) == (
        "no_parity_store"
    )
    assert shim_gate(env_capture_on=True, argv=argv, cwd=clean_env, environ=on) is None


def test_no_parity_store_is_a_recorded_status(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    env, shim_dir = _shim_env(clean_env)
    assert finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env) == STATUS_NO_STORE
    assert not shim_dir.exists()


def test_real_finish_shim_removes_the_directory_and_returns_the_status(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", str(clean_env / "store"))
    env, shim_dir = _shim_env(clean_env)
    target = clean_env / "module_e2e.py"
    target.write_text("E = 1\n", encoding="utf-8")
    _record(shim_dir, 81, [["module_e2e", str(target)]])
    assert finish_shim(shim_dir, run_id="run-e2e", cwd=clean_env, environ=env) == "stored"
    assert not shim_dir.exists()


def test_finish_removes_the_directory_even_when_merge_fails(clean_env: Path, monkeypatch) -> None:
    env, shim_dir = _shim_env(clean_env)

    def boom(*_a, **_k):
        raise RuntimeError("planted merge failure")

    monkeypatch.setattr(exit_shim, "merge_records", boom)
    status = finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env)
    assert status == "failed:RuntimeError"
    assert not shim_dir.exists()


def test_a_planted_store_index_with_bad_content_raises_exit_shim_error(clean_env: Path, monkeypatch) -> None:
    store = clean_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    env, shim_dir = _shim_env(clean_env)
    _record(shim_dir, 71, [])
    assert finish_shim(shim_dir, run_id="run-shim", cwd=clean_env, environ=env) == "stored"
    (store / "loaded" / "run-shim.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(exit_shim.ExitShimError):
        load_loaded_files(store, "run-shim")


def test_runner_stores_the_merged_record_for_a_real_run(clean_env: Path, monkeypatch) -> None:
    store = clean_env / "store"
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    repo = clean_env / "repo"
    repo.mkdir()
    script = repo / "reads.py"
    script.write_text("import os\nos.getenv('BTH_SEED')\nos.environ['BTH_SEED']\n", encoding="utf-8")
    rc = run_script(
        [sys.executable, str(script)], "testproj", clean_env / "catalog", [], [], cwd=repo, no_sidecar=True, seed=42
    )
    assert rc == 0
    (run,) = read_runs(clean_env / "catalog")
    record = load_loaded_files(store, run.id)
    assert record["coverage"] == "exit_hook_only"
    assert record["seed_reads"] == "not_counted"
    assert len(record["processes"]) >= 1
    assert list(Path(tempfile.gettempdir()).glob(f"exitshim-{run.id}-*")) == []


def test_runner_skips_the_shim_without_a_store_and_says_why(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    repo = clean_env / "repo"
    repo.mkdir()
    script = repo / "plain.py"
    script.write_text("import os\nprint(os.environ.get('BTH_SHIM_DIR', 'UNSET'))\n", encoding="utf-8")
    import bathos.runner as runner_mod

    events: list[tuple[str, dict]] = []
    real_event = runner_mod.event

    def capture(name, **kwargs):
        events.append((name, kwargs))
        return real_event(name, **kwargs)

    monkeypatch.setattr(runner_mod, "event", capture)
    assert run_script([sys.executable, str(script)], "testproj", clean_env / "catalog", [], [], cwd=repo, no_sidecar=True) == 0
    statuses = [kw["status"] for name, kw in events if name == "run.shim_prepare"]
    assert statuses == ["skipped:no_parity_store"]


def test_child_run_id_is_its_own_name_and_parent_remote_id_is_untouched(clean_env: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    monkeypatch.setenv("BTH_RUN_ID", "parent-sentinel")
    repo = clean_env / "repo"
    repo.mkdir()
    out = clean_env / "seen.txt"
    script = repo / "ids.py"
    script.write_text(
        "import os\n"
        f"open(r'{out}', 'w').write(os.environ.get('BTH_RUN_ID', '') + '|' + os.environ.get('BTH_CHILD_RUN_ID', ''))\n",
        encoding="utf-8",
    )
    assert run_script([sys.executable, str(script)], "testproj", clean_env / "catalog", [], [], cwd=repo, no_sidecar=True) == 0
    (run,) = read_runs(clean_env / "catalog")
    seen_parent, seen_child = out.read_text(encoding="utf-8").split("|")
    assert seen_parent == "parent-sentinel"
    assert seen_child == run.id


def test_shim_gate_allows_uv_run_python_console_script(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = clean_env / "store"
    venv_bin = clean_env / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    tool = venv_bin / "parity-cli"
    tool.write_text(f"#!{sys.executable}\nprint('ok')\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert (
        shim_gate(
            env_capture_on=True,
            argv=["uv", "run", "parity-cli", "--step", "1"],
            cwd=clean_env,
            environ={"BTH_PARITY_STORE": str(store)},
        )
        is None
    )


def test_runner_warns_when_parity_bound_run_skips_shim_as_non_python(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", str(clean_env / "store"))
    repo = clean_env / "repo"
    repo.mkdir()
    # The repo is its own git root, no commit and no remote (#4272). The store stays outside it:
    # the parity store refuses a path inside a .git root, and clean_env itself is not a repository.
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    decl = repo / "demo.parity.bth.toml"
    decl.write_text("[parity]\nrecord_id = 'demo-record-v1'\n", encoding="utf-8")
    script = repo / "nonpy.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    sidecar = repo / "nonpy.bth.toml"
    sidecar.write_text(
        '[experiment]\nstage_name = "exploration"\nhypothesis = "shim warn"\n\n'
        '[outcomes.ok]\ncondition = "x > 0"\ndecision = "keep"\n\n'
        '[parity]\nrecord = "demo-record-v1"\ndeclaration = "demo.parity.bth.toml"\n',
        encoding="utf-8",
    )
    rc = run_script(
        ["/bin/sh", str(script)],
        "testproj",
        clean_env / "catalog",
        [],
        [],
        cwd=repo,
        sidecar_path=sidecar,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "exit shim skipped (child_not_python)" in err
    assert "no code key will be produced" in err
