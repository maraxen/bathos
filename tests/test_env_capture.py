"""Runtime-environment capture (WP12a, spec 261123 §6): the probe, plugins, blob and store.

Each negative control in the WP12a package body has a test here. The probe timeout is
injected (a few seconds, not 60 s), so the timeout control stays fast.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bathos.env_capture import (
    BLOB_SCHEMA,
    EnvCaptureSettings,
    canonical_json,
    capture_env,
    resolve_env_capture_settings,
)
from bathos.git import capture_run_git_state
from bathos.parity.store import ParityStore

SETTINGS = EnvCaptureSettings(enabled=True, timeout_s=30.0, source="test")


def _base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """A minimal environment: no BTH_PARITY_STORE layer, no user config, no secrets."""
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "BTH_PARITY_STORE": "none",
    }
    env.update(extra)
    return env


def _script(tmp_path: Path, body: str = 'print("hi")\n') -> Path:
    path = tmp_path / "run" / "s.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _capture(tmp_path: Path, script: Path, *, environ=None, settings=SETTINGS, git=None):
    cwd = script.parent
    return capture_env(
        argv=[sys.executable, str(script)],
        cwd=cwd,
        git=git,
        lock_sha256=None,
        environ=environ if environ is not None else _base_env(tmp_path),
        settings=settings,
    )


def _install_plugin_dist(site: Path, name: str, module_body: str) -> None:
    """A fake installed distribution exposing one ``bathos.env_capture`` entry point."""
    mod = f"{name}_plugin_mod"
    (site / f"{mod}.py").write_text(module_body, encoding="utf-8")
    dist = site / f"{name}_plugin-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}-plugin\nVersion: 1.0\n", encoding="utf-8"
    )
    (dist / "entry_points.txt").write_text(
        f"[bathos.env_capture]\n{name} = {mod}:capture\n", encoding="utf-8"
    )


def _plugin_env(tmp_path: Path, site: Path) -> dict[str, str]:
    return _base_env(tmp_path, PYTHONPATH=str(site))


def test_acceptance_run_records_the_static_groups(tmp_path: Path):
    script = _script(tmp_path)
    cap = _capture(tmp_path, script, environ=_base_env(tmp_path, OMP_NUM_THREADS="4"))
    assert cap is not None
    blob = cap.blob
    assert blob["schema"] == BLOB_SCHEMA
    assert blob["completeness_scope"] == "static"
    groups = ("host", "python", "packages", "accelerators", "lock", "git", "scheduler", "env")
    for group in (*groups, "plugins"):
        assert group in blob, group
    assert blob["python"]["status"] == "captured"
    assert blob["python"]["version"]["value"] == ".".join(str(p) for p in sys.version_info[:3])
    assert blob["packages"]["packages"], "installed package set must be recorded"
    assert blob["env"]["values"] == {"OMP_NUM_THREADS": "4"}
    assert blob["accelerators"]["jax"]["status"] in ("captured", "not_applicable")
    assert cap.blob_sha256 == hashlib.sha256(cap.blob_bytes).hexdigest()
    assert cap.blob_bytes == canonical_json(blob)
    assert cap.storage == "inline"
    assert cap.inline_json == cap.blob_bytes.decode("ascii")


def test_run_outside_a_repo_is_failed_not_a_repo(tmp_path: Path):
    script = _script(tmp_path)
    git = capture_run_git_state(script, script.parent)
    cap = _capture(tmp_path, script, git=git)
    assert cap.blob["git"]["status"] == "failed:not_a_repo"
    assert cap.blob["git"]["commit"]["status"] == "failed:not_a_repo"
    assert cap.completeness == "partial"


def test_run_inside_a_repo_records_the_commit(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    identity = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    for args in (["init", "-q"], [*identity, "commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    script = _script(repo, 'print("hi")\n')
    git = capture_run_git_state(script, script.parent)
    cap = _capture(tmp_path, script, git=git)
    assert cap.blob["git"]["status"] == "captured"
    assert len(cap.blob["git"]["commit"]["value"]) == 40


def test_plugin_that_raises_is_recorded_and_the_run_completes(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(site, "boom", "def capture():\n    raise RuntimeError('no device')\n")
    script = _script(tmp_path)
    cap = _capture(tmp_path, script, environ=_plugin_env(tmp_path, site))
    assert cap is not None
    plugins = cap.blob["plugins"]["plugins"]
    assert plugins["boom"]["status"] == "failed:plugin_raised:RuntimeError"
    assert cap.blob["python"]["status"] == "captured"


def test_plugin_that_sleeps_past_the_bound_is_timeout_and_the_run_completes(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(
        site, "sleepy", "import time\ndef capture():\n    time.sleep(120)\n    return {}\n"
    )
    script = _script(tmp_path)
    # The assertion is the recorded status, not a wall-clock bound: a slow host must not fail it.
    cap = _capture(
        tmp_path,
        script,
        environ=_plugin_env(tmp_path, site),
        settings=EnvCaptureSettings(enabled=True, timeout_s=3.0, source="test"),
    )
    assert cap is not None
    assert cap.blob["plugins"]["plugins"]["sleepy"]["status"] == "failed:timeout"
    # The defaults gathered before the plugin ran are kept.
    assert cap.blob["python"]["status"] == "captured"
    assert cap.blob["packages"]["packages"]


def test_script_with_a_pythonpath_sibling_module_is_resolved_by_the_probe(tmp_path: Path):
    sib = tmp_path / "libs"
    sib.mkdir()
    (sib / "sibmod.py").write_text("VALUE = 1\n", encoding="utf-8")
    script = _script(tmp_path, "import sibmod\nprint(sibmod.VALUE)\n")
    cap = _capture(tmp_path, script, environ=_base_env(tmp_path, PYTHONPATH=str(sib)))
    import_path = cap.blob["python"]["facts"]["import_path"]
    assert str(sib) in import_path
    # The probe keeps the script's own directory first, as the script itself would see it.
    assert import_path[0] == str(script.parent.resolve())
    assert cap.blob["python"]["status"] == "captured"


def test_non_python_launcher_is_partial_for_python_pool_critical_fields(tmp_path: Path):
    script = _script(tmp_path)
    cap = capture_env(
        argv=["/bin/sh", "-c", "true"],
        cwd=script.parent,
        git=None,
        lock_sha256=None,
        environ=_base_env(tmp_path),
        settings=SETTINGS,
    )
    assert cap is not None
    assert cap.blob["python"]["status"] == "failed:no_python_interpreter"
    assert cap.blob["accelerators"]["jax"]["status"] == "failed:no_python_interpreter"
    assert cap.completeness == "partial"
    # Non-Python groups still come from the parent.
    assert cap.blob["host"]["hostname"]["status"] == "captured"
    assert cap.blob["env"]["status"] == "captured"


def test_secret_looking_variable_value_is_not_recorded_anywhere(tmp_path: Path):
    secret = "sk-test-VALUE-9f8e7d6c5b4a"
    env = _base_env(tmp_path, MY_SERVICE_TOKEN=secret, OMP_NUM_THREADS="2")
    script = _script(tmp_path)
    cap = _capture(tmp_path, script, environ=env)
    assert secret not in cap.blob_bytes.decode("ascii")
    assert secret not in json.dumps(cap.blob)
    # The name is recorded (sorted names), the value is not.
    assert "MY_SERVICE_TOKEN" in cap.blob["env"]["names"]
    assert "MY_SERVICE_TOKEN" not in cap.blob["env"]["values"]


def test_allowlisted_name_with_a_secret_shaped_value_is_redacted(tmp_path: Path):
    token = "ghp_abcdefghijklmnop0123"  # gitleaks:allow - synthetic fixture, not a credential
    env = _base_env(tmp_path, XLA_FLAGS=f"--xla_gpu_deterministic_ops {token}")
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert token not in cap.blob_bytes.decode("ascii")
    assert cap.blob["env"]["redacted"] == {"XLA_FLAGS": "failed:secret_pattern"}
    assert "XLA_FLAGS" not in cap.blob["env"]["values"]


def test_benign_allowlisted_value_is_still_recorded(tmp_path: Path):
    env = _base_env(tmp_path, XLA_FLAGS="--xla_gpu_deterministic_ops=true")
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert cap.blob["env"]["values"] == {"XLA_FLAGS": "--xla_gpu_deterministic_ops=true"}
    assert cap.blob["env"]["redacted"] == {}


def test_terraform_input_variables_are_never_recorded_even_under_tf_star(tmp_path: Path):
    env = _base_env(tmp_path, TF_VAR_db_password="pw-TERRAFORM-9981", TF_CPP_MIN_LOG_LEVEL="2")
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert "pw-TERRAFORM-9981" not in cap.blob_bytes.decode("ascii")
    assert "TF_VAR_db_password" not in cap.blob["env"]["values"]
    assert cap.blob["env"]["values"] == {"TF_CPP_MIN_LOG_LEVEL": "2"}


def _fake_probe(state: dict, status: str):
    """Stand-in for ``_run_probe`` that returns a canned probe state."""

    def probe(*args, **kwargs):
        del args, kwargs
        return state, status

    return probe


def test_probe_that_stops_before_the_package_scan_finishes_is_partial(tmp_path: Path, monkeypatch):
    """Python facts with no finished scan must not read as "no packages, so no accelerators"."""
    from bathos import env_capture as ec

    state = {"python": {"version": "3.13.0", "executable": "x"}, "packages": {}, "running": None}
    fake_probe = _fake_probe(state, "failed:probe_exit_1")
    monkeypatch.setattr(ec, "_run_probe", fake_probe)
    cap = _capture(tmp_path, _script(tmp_path))
    assert cap.blob["packages"]["status"] == "failed:probe_exit_1"
    assert cap.blob["accelerators"]["jax"]["status"] == "failed:probe_exit_1"
    assert cap.completeness == "partial"


def test_finished_scan_of_an_empty_environment_is_captured_not_absent(tmp_path: Path, monkeypatch):
    from bathos import env_capture as ec

    state = {
        "python": {"version": "3.13.0", "executable": "x"},
        "packages": {},
        "packages_done": True,
        "running": None,
    }
    monkeypatch.setattr(ec, "_run_probe", _fake_probe(state, "captured"))
    cap = _capture(tmp_path, _script(tmp_path))
    assert cap.blob["packages"]["status"] == "captured"
    assert cap.blob["accelerators"]["jax"]["status"] == "not_applicable"


def test_store_configured_puts_the_blob_in_the_parity_store(tmp_path: Path):
    store_root = tmp_path / "parity-store"
    env = _base_env(tmp_path, BTH_PARITY_STORE=str(store_root))
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert cap.storage == "parity_store"
    assert cap.inline_json is None
    store = ParityStore(store_root)
    assert store.get_bytes(cap.blob_sha256) == cap.blob_bytes


def test_a_slow_store_write_is_cut_at_the_deadline_and_the_blob_stays_inline(
    tmp_path: Path, monkeypatch
):
    import threading

    release = threading.Event()

    def slow_put(self, data):
        del self, data
        release.wait(30)  # stands in for a stuck filesystem; released in finally
        return "0" * 64

    monkeypatch.setattr(ParityStore, "put_bytes", slow_put)
    env = _base_env(tmp_path, BTH_PARITY_STORE=str(tmp_path / "store"))
    try:
        cap = _run_capture(tmp_path, env, deadline=time.monotonic() + 3.0)
    finally:
        release.set()
    assert cap.storage == "inline"
    assert cap.store_error == "failed:deadline"
    assert cap.blob["storage"]["status"] == "failed:deadline"
    assert cap.inline_json is not None


def test_an_expired_deadline_skips_the_store_write_entirely(tmp_path: Path, monkeypatch):
    calls: list[bytes] = []

    def counting_put(self, data):
        del self
        calls.append(data)
        return "0" * 64

    monkeypatch.setattr(ParityStore, "put_bytes", counting_put)
    env = _base_env(tmp_path, BTH_PARITY_STORE=str(tmp_path / "store"))
    cap = _run_capture(tmp_path, env, deadline=time.monotonic() - 1.0)
    assert calls == []
    assert cap.storage == "inline"
    assert cap.store_error == "failed:deadline"


def test_malformed_store_config_falls_back_to_inline_and_is_recorded(tmp_path: Path):
    env = _base_env(tmp_path)
    env.pop("BTH_PARITY_STORE")  # no env layer: the malformed user config is the one read
    xdg = tmp_path / "xdg" / "bathos"
    xdg.mkdir(parents=True)
    (xdg / "config.toml").write_text("[parity\nstore = 1\n", encoding="utf-8")
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert cap is not None
    assert cap.storage == "inline"
    assert cap.store_error == "failed:parity_store_config"


def _run_project(tmp_path: Path, monkeypatch, *, toml: str | None = None) -> tuple[Path, Path]:
    """A project with one script, run through `run_script` into its own catalog."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "s.py").write_text('print("ok")\n', encoding="utf-8")
    if toml is not None:
        (proj / ".bth.toml").write_text(toml, encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # Keep the probe off the developer's real home: user site and ~/.bth configs stay out.
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return proj, tmp_path / "catalog"


def _run(run_script, proj: Path, catalog: Path) -> int:
    return run_script(
        [sys.executable, "s.py"], "envproj", catalog, [], [], cwd=proj, no_sidecar=True
    )


def test_run_row_records_the_env_blob_and_never_the_token_value(tmp_path: Path, monkeypatch):
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    secret = "tok-RUNROW-VALUE-4411aa"
    monkeypatch.setenv("PROJ_SERVICE_TOKEN", secret)
    proj, catalog = _run_project(tmp_path, monkeypatch)
    assert _run(run_script, proj, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.env_completeness in ("complete", "partial")
    assert len(run.env_blob_sha256 or "") == 64
    blob = json.loads(run.env_blob_inline)
    assert hashlib.sha256(run.env_blob_inline.encode("ascii")).hexdigest() == run.env_blob_sha256
    assert blob["env_completeness"] == run.env_completeness
    # WP19 ruling (spec §7.3): prereg_status is recorded for every run. A --no-sidecar run is
    # `bypassed`; its declaration blob sha stays null (no [parity] record).
    assert run.input_digests is None and run.prereg_status == "bypassed"
    assert run.declaration_blob_sha256 is None
    # The value appears in no file of the catalog, only the env NAME does.
    for path in catalog.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), path
    assert "PROJ_SERVICE_TOKEN" in blob["env"]["names"]


def test_env_capture_off_is_refused_for_a_non_exploratory_run_end_to_end(
    tmp_path: Path, monkeypatch
):
    """Spec §6.1: "off" is allowed only for exploratory runs. A run with no sidecar is not one."""
    import json as _json

    from bathos.catalog import read_runs
    from bathos.env_capture import pool_complete
    from bathos.runner import run_script

    proj, catalog = _run_project(tmp_path, monkeypatch, toml='[provenance]\nenv_capture = "off"\n')
    assert _run(run_script, proj, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.env_completeness != "off"
    assert run.env_blob_sha256 is not None
    blob = _json.loads(run.env_blob_inline)
    assert "exploratory" in blob["capture_settings"]["config_error"]
    assert pool_complete(run.env_completeness) == (run.env_completeness == "complete")


def test_env_capture_off_is_refused_unless_allowed(tmp_path: Path):
    settings = EnvCaptureSettings(enabled=False, timeout_s=60.0, source="sidecar")
    cap = _capture(tmp_path, _script(tmp_path), settings=settings)
    assert cap is not None
    assert "exploratory" in cap.blob["capture_settings"]["config_error"]


def test_pool_complete_is_the_only_answer_to_may_this_run_pool():
    from bathos.env_capture import OFF, pool_complete

    assert pool_complete("complete") is True
    assert pool_complete("partial") is False
    assert pool_complete(OFF) is False
    assert pool_complete(None) is False


V21_COLUMNS = (
    "env_blob_sha256",
    "env_completeness",
    "env_blob_inline",
    "input_digests",
    "prereg_status",
    "declaration_blob_sha256",
)


def test_v20_fragment_on_disk_reads_and_compacts_with_null_v21_columns(tmp_path: Path):
    """A cool fragment written before the v21 bump still reads, and compacts, with NULLs.

    The fragment is written by the current code, then rewritten without the six v21 columns
    and with schema_version "20", which is what a v20 writer left on disk.
    """
    import duckdb
    import pyarrow as pa
    import pyarrow.parquet as pq

    from bathos.catalog import init_catalog, read_runs, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    catalog = tmp_path / "catalog"
    init_catalog(catalog)
    run = Run(
        project_slug="proj",
        command="python foo.py",
        argv=["python", "foo.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog)
    (fragment,) = (catalog / "runs" / "proj").glob("run_*.parquet")
    table = pq.read_table(fragment).drop_columns(list(V21_COLUMNS))
    idx = table.schema.get_field_index("schema_version")
    table = table.set_column(idx, "schema_version", pa.array(["20"], type=pa.string()))
    pq.write_table(table, fragment)

    (old,) = read_runs(catalog)
    assert old.schema_version == "20"  # read_runs does not migrate; compact does
    assert old.env_blob_sha256 is None
    assert old.env_completeness is None
    assert old.env_blob_inline is None
    assert old.prereg_status is None
    assert old.declaration_blob_sha256 is None

    compact(catalog)
    con = duckdb.connect(str(catalog / "bathos.db"), read_only=True)
    try:
        rows = con.execute(
            "SELECT env_blob_sha256 IS NULL, env_completeness IS NULL, schema_version FROM runs"
        ).fetchall()
    finally:
        con.close()
    assert rows == [(True, True, "22")]


def test_env_capture_off_is_honoured_for_an_exploratory_run(tmp_path: Path):
    settings = EnvCaptureSettings(enabled=False, timeout_s=60.0, source="sidecar")
    script = _script(tmp_path)
    cap = capture_env(
        argv=[sys.executable, str(script)],
        cwd=script.parent,
        git=None,
        lock_sha256=None,
        environ=_base_env(tmp_path),
        settings=settings,
        allow_off=True,
    )
    assert cap is None


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"


def _wait_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def test_timeout_kills_the_plugins_grandchildren_too(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    pidfile = tmp_path / "grandchild.pid"
    _install_plugin_dist(
        site,
        "forker",
        "import os, pathlib, subprocess, time\n"
        "def capture():\n"
        "    p = subprocess.Popen(['sleep', '300'])\n"
        "    pathlib.Path(os.environ['PIDFILE']).write_text(str(p.pid))\n"
        "    time.sleep(120)\n"
        "    return {}\n",
    )
    env = {**_plugin_env(tmp_path, site), "PIDFILE": str(pidfile)}
    try:
        cap = _capture(
            tmp_path,
            _script(tmp_path),
            environ=env,
            settings=EnvCaptureSettings(enabled=True, timeout_s=3.0, source="test"),
        )
        assert cap is not None
        assert cap.blob["plugins"]["plugins"]["forker"]["status"] == "failed:timeout"
        if pidfile.exists():
            grandchild = int(pidfile.read_text(encoding="utf-8"))
            assert _wait_gone(grandchild), "the plugin's grandchild outlived the probe"
    finally:
        # Whatever happened above, never leave the `sleep 300` behind.
        if pidfile.exists():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pidfile.read_text(encoding="utf-8")), signal.SIGKILL)


def test_a_probe_that_will_not_reap_is_recorded_and_the_run_continues(tmp_path: Path, monkeypatch):
    """The post-kill wait is bounded. An injected wait that always times out stands in for a
    process stuck in uninterruptible I/O; no real hang is needed."""
    from bathos import env_capture as ec

    def never_reaped(proc, timeout_s):
        del proc, timeout_s
        raise subprocess.TimeoutExpired(cmd="envcap_probe", timeout=0.0)

    monkeypatch.setattr(ec, "_bounded_wait", never_reaped)
    cap = _run_capture(tmp_path, _base_env(tmp_path))
    assert cap.blob["plugins"]["probe_status"] == "failed:timeout_unreaped"
    # The state written before the kill is still used: the probe had already finished.
    assert cap.blob["python"]["status"] == "captured"


def _run_capture(tmp_path: Path, env: dict[str, str], **kwargs):
    script = _script(tmp_path)
    return capture_env(
        argv=[sys.executable, str(script)],
        cwd=script.parent,
        git=None,
        lock_sha256=None,
        environ=env,
        settings=kwargs.pop("settings", SETTINGS),
        **kwargs,
    )


def test_plugin_that_exits_does_not_silently_drop_later_plugins(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(site, "a_exits", "import sys\ndef capture():\n    sys.exit(3)\n")
    _install_plugin_dist(
        site,
        "b_ok",
        "def capture():\n    return {'x': {'status': 'captured', 'value': 1}}\n",
    )
    cap = _run_capture(tmp_path, _plugin_env(tmp_path, site))
    plugins = cap.blob["plugins"]
    assert plugins["status"] == "captured", plugins
    assert plugins["plugins"]["a_exits"]["status"].startswith("failed:plugin_exited")
    assert plugins["plugins"]["b_ok"]["status"] == "captured"
    assert plugins["plugins"]["b_ok"]["fields"]["x"]["value"] == 1


def test_plugin_over_its_own_bound_is_failed_and_later_plugins_still_run(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(
        site, "a_slow", "import time\ndef capture():\n    time.sleep(60)\n    return {}\n"
    )
    _install_plugin_dist(
        site, "b_ok", "def capture():\n    return {'y': {'status': 'absent', 'value': None}}\n"
    )
    cap = _run_capture(tmp_path, _plugin_env(tmp_path, site), plugin_timeout_s=1.0)
    plugins = cap.blob["plugins"]["plugins"]
    assert plugins["a_slow"]["status"] == "failed:timeout"
    assert plugins["b_ok"]["status"] == "captured"


def test_a_plugin_that_replaces_the_alarm_handler_cannot_unbound_the_next_plugin(tmp_path: Path):
    """The probe re-installs its SIGALRM handler before each plugin, so a plugin that silenced
    it cannot make the next plugin unbounded."""
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(
        site,
        "a_ignore",
        "import signal\ndef capture():\n"
        "    signal.signal(signal.SIGALRM, signal.SIG_IGN)\n"
        "    return {'a': {'status': 'captured', 'value': 1}}\n",
    )
    _install_plugin_dist(
        site, "b_sleep", "import time\ndef capture():\n    time.sleep(60)\n    return {}\n"
    )
    cap = _run_capture(tmp_path, _plugin_env(tmp_path, site), plugin_timeout_s=1.0)
    plugins = cap.blob["plugins"]["plugins"]
    assert plugins["a_ignore"]["status"] == "captured"
    assert plugins["b_sleep"]["status"] == "failed:timeout"


def test_plugin_output_with_a_bad_shape_or_secret_value_fails_that_plugin_only(tmp_path: Path):
    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(site, "a_bad", "def capture():\n    return {'k': 'not-a-dict'}\n")
    _install_plugin_dist(
        site,
        "b_secret",
        "def capture():\n"
        "    return {'tok': {'status': 'captured', 'value': 'gh' + 'p_abcdefghijklmnop0123'}}\n",
    )
    _install_plugin_dist(
        site,
        "c_ok",
        "def capture():\n    return {'z': {'status': 'captured', 'value': 'fine'}}\n",
    )
    cap = _run_capture(tmp_path, _plugin_env(tmp_path, site))
    plugins = cap.blob["plugins"]["plugins"]
    assert plugins["a_bad"]["status"] == "failed:plugin_bad_shape"
    assert plugins["b_secret"]["status"] == "failed:secret_pattern"
    assert "ghp_abcdefghijklmnop0123" not in cap.blob_bytes.decode("ascii")
    assert plugins["c_ok"]["status"] == "captured"


# Synthetic secret-shaped fixtures. Each is assembled at runtime by concatenation so the source
# carries no literal match for the repo's secret scanner. None is a real credential.
SECRET_SAMPLES = {
    "github_token": "gh" + "p_" + "abcdefghijklmnop0123",
    "gitlab_pat": "gl" + "pat-" + "abcdefghijklmnop",
    "aws_temp_key_id": "AS" + "IA" + "ABCDEFGHIJKLMNOP",
    "aws_secret_by_name": "aws_secret_access_key=" + "Ab3/" * 10,
    "slack_xoxc": "xo" + "xc-" + "1234567890-abcdefghij",
    "slack_xoxd": "xo" + "xd-" + "1234567890-abcdefghij",
    "pgp_block": "-----BEGIN PGP PRIVATE KEY" + " BLOCK-----",
    "token_assignment": "--api" + "_token=" + "abcd1234efgh",
    "password_in_query": "https://x.example/?pass" + "word=hunter22hunter",
    "bearer_header": "Bearer " + "abcdefghijklmnopqrstu",
    "url_userinfo": "https://user:pa" + "ss@host.example",
    "jwt": "ey" + "JhbGciOi.eyJzdWIi.sig123",
}


@pytest.mark.parametrize("sample_name", sorted(SECRET_SAMPLES))
def test_every_secret_shape_is_redacted_under_an_allowlisted_name(
    tmp_path: Path, sample_name: str
):
    sample = SECRET_SAMPLES[sample_name]
    cap = _run_capture(tmp_path, _base_env(tmp_path, XLA_FLAGS=f"--xla_x {sample}"))
    assert sample not in cap.blob_bytes.decode("ascii"), sample_name
    assert cap.blob["env"]["redacted"] == {"XLA_FLAGS": "failed:secret_pattern"}
    assert "XLA_FLAGS" not in cap.blob["env"]["values"]


@pytest.mark.parametrize("sample_name", sorted(SECRET_SAMPLES))
def test_every_secret_shape_fails_the_plugin_that_emits_it(
    tmp_path: Path, monkeypatch, sample_name: str
):
    from bathos import env_capture as ec

    sample = SECRET_SAMPLES[sample_name]
    state = {
        "python": {"version": "3.13.0", "executable": "x"},
        "packages": {},
        "packages_done": True,
        "plugins": {"p": {"status": "captured", "fields": {"v": {"status": "captured", "value": sample}}}},
        "done": True,
        "running": None,
    }
    monkeypatch.setattr(ec, "_run_probe", _fake_probe(state, "captured"))
    cap = _run_capture(tmp_path, _base_env(tmp_path))
    assert cap.blob["plugins"]["plugins"]["p"]["status"] == "failed:secret_pattern", sample_name
    assert sample not in cap.blob_bytes.decode("ascii")


def test_a_secret_shape_in_a_path_is_redacted_not_stored(tmp_path: Path):
    """The sweep covers every stored string, including python import paths."""
    sample = SECRET_SAMPLES["github_token"]
    env = _base_env(tmp_path, PYTHONPATH=f"/nonexistent/{sample}")
    cap = _run_capture(tmp_path, env)
    assert sample not in cap.blob_bytes.decode("ascii")
    assert cap.blob["python"]["facts"]["import_path"] is not None


def test_a_secret_split_across_two_plugin_fields_fails_that_plugin(tmp_path: Path, monkeypatch):
    from bathos import env_capture as ec

    token = SECRET_SAMPLES["github_token"]
    head, tail = token[:2], token[2:]  # "gh" and "p_abcdefghijklmnop0123"
    state = {
        "python": {"version": "3.13.0", "executable": "x"},
        "packages": {},
        "packages_done": True,
        "plugins": {
            "split": {
                "status": "captured",
                "fields": {
                    "a": {"status": "captured", "value": head},
                    "b": {"status": "captured", "value": tail},
                },
            }
        },
        "done": True,
        "running": None,
    }
    monkeypatch.setattr(ec, "_run_probe", _fake_probe(state, "captured"))
    cap = _run_capture(tmp_path, _base_env(tmp_path))
    assert cap.blob["plugins"]["plugins"]["split"]["status"] == "failed:secret_pattern"
    assert token not in cap.blob_bytes.decode("ascii")


def test_a_non_captured_plugin_stores_its_status_only(tmp_path: Path, monkeypatch):
    from bathos import env_capture as ec

    sample = SECRET_SAMPLES["token_assignment"]
    state = {
        "python": {"version": "3.13.0", "executable": "x"},
        "packages": {},
        "packages_done": True,
        "plugins": {"odd": {"status": "failed:plugin_raised:X", "fields": {"v": sample}}},
        "done": True,
        "running": None,
    }
    monkeypatch.setattr(ec, "_run_probe", _fake_probe(state, "captured"))
    cap = _run_capture(tmp_path, _base_env(tmp_path))
    assert cap.blob["plugins"]["plugins"]["odd"] == {"status": "failed:plugin_raised:X"}
    assert sample not in cap.blob_bytes.decode("ascii")


def test_a_tf_var_value_is_never_recorded(tmp_path: Path):
    sample = SECRET_SAMPLES["password_in_query"]
    env = _base_env(tmp_path, TF_VAR_db="x", TF_VAR_api_secret=sample)
    cap = _run_capture(tmp_path, env)
    assert sample not in cap.blob_bytes.decode("ascii")
    assert "TF_VAR_api_secret" not in cap.blob["env"]["values"]
    assert "TF_VAR_api_secret" not in cap.blob["env"]["redacted"]


def test_tf_cli_args_is_not_recorded_even_with_a_benign_value(tmp_path: Path):
    """The TF_* allowlist is narrowed to the named TensorFlow variables, so Terraform's
    TF_CLI_ARGS is not recorded at all."""
    env = _base_env(tmp_path, TF_CLI_ARGS="-no-color", TF_CPP_MIN_LOG_LEVEL="2")
    cap = _run_capture(tmp_path, env)
    assert "TF_CLI_ARGS" not in cap.blob["env"]["values"]
    assert "TF_CLI_ARGS" not in cap.blob["env"]["redacted"]
    assert cap.blob["env"]["values"] == {"TF_CPP_MIN_LOG_LEVEL": "2"}


def test_secret_shaped_value_of_a_tf_cli_args_variable_is_not_recorded(tmp_path: Path):
    # The fixture is built at runtime, as above.
    fake_key = SECRET_SAMPLES["token_assignment"]
    env = _base_env(tmp_path, TF_CLI_ARGS=f"-var api={fake_key}")
    cap = _run_capture(tmp_path, env)
    assert fake_key not in cap.blob_bytes.decode("ascii")
    assert "TF_CLI_ARGS" not in cap.blob["env"]["values"]


def test_extensionless_script_with_a_python_shebang_is_probed(tmp_path: Path):
    tool = tmp_path / "mytool"
    tool.write_text(f"#!{sys.executable}\nprint('hi')\n", encoding="utf-8")
    tool.chmod(0o755)
    cap = capture_env(
        argv=[str(tool)],
        cwd=tmp_path,
        git=None,
        lock_sha256=None,
        environ=_base_env(tmp_path),
        settings=SETTINGS,
    )
    assert cap.blob["python"]["status"] == "captured"
    assert cap.blob["launcher"]["python"] is True
    assert cap.blob["foreign_runtime"]["status"] == "not_applicable"


def test_non_python_launcher_records_the_foreign_runtime_state(tmp_path: Path):
    cap = _run_capture_argv(tmp_path, ["/bin/sh", "-c", "true"])
    assert cap.blob["launcher"]["python"] is False
    assert cap.blob["foreign_runtime"]["status"] == "captured"
    assert cap.blob["foreign_runtime"]["engine"] == "sh"


def _run_capture_argv(tmp_path: Path, argv: list[str]):
    return capture_env(
        argv=argv,
        cwd=tmp_path,
        git=None,
        lock_sha256=None,
        environ=_base_env(tmp_path),
        settings=SETTINGS,
    )


def test_plugin_failures_do_not_fail_a_run_script_run(tmp_path: Path, monkeypatch):
    """Through run_script: a raising plugin and a plugin past its 10 s bound both complete."""
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    site = tmp_path / "site"
    site.mkdir()
    _install_plugin_dist(site, "boom", "def capture():\n    raise RuntimeError('no device')\n")
    _install_plugin_dist(
        site, "sleepy", "import time\ndef capture():\n    time.sleep(120)\n    return {}\n"
    )
    proj, catalog = _run_project(tmp_path, monkeypatch)
    monkeypatch.setenv("PYTHONPATH", str(site))
    assert _run(run_script, proj, catalog) == 0
    (run,) = read_runs(catalog)
    plugins = json.loads(run.env_blob_inline)["plugins"]["plugins"]
    assert plugins["boom"]["status"] == "failed:plugin_raised:RuntimeError"
    assert plugins["sleepy"]["status"] == "failed:timeout"


def test_runner_calls_the_dependency_probe_with_its_default_bound(tmp_path: Path, monkeypatch):
    """When env_capture is active (#3701), dependency provenance is folded into the single
    env_capture child probe under probe_timeout_s (no separate capture_dependency_provenance call).
    When env_capture = "off" on an exploratory run, standalone capture_dependency_provenance still
    runs with its 300 s PROBE_TIMEOUT_S bound and no reduced timeout."""
    import bathos.dependency_provenance as dep
    from bathos.catalog import read_runs
    from bathos.dependency_provenance import PROBE_TIMEOUT_S
    from bathos.runner import run_script

    calls: list[tuple[tuple, dict]] = []
    original = dep.capture_dependency_provenance

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(dep, "capture_dependency_provenance", spy)
    proj, catalog = _run_project(
        tmp_path,
        monkeypatch,
        toml='[provenance]\nprobe_timeout_s = 60\ntrack_packages = ["not-a-real-pkg"]\n',
    )
    assert _run(run_script, proj, catalog) == 0
    assert len(calls) == 0, "active env_capture must fold dependency provenance into one probe"

    # Exploratory run with env_capture = "off" falls back to standalone capture_dependency_provenance.
    proj_off = tmp_path / "proj_off"
    (proj_off / "scripts" / "explore").mkdir(parents=True)
    (proj_off / ".bth.toml").write_text(
        '[provenance]\nenv_capture = "off"\ntrack_packages = ["not-a-real-pkg"]\n',
        encoding="utf-8",
    )
    script = proj_off / "scripts" / "explore" / "exp.py"
    script.write_text('import os, json\np = os.environ.get("BTH_RESULTS_PATH")\nif p: json.dump({"x": 1.0}, open(p, "w"))\n', encoding="utf-8")
    (proj_off / "scripts" / "explore" / "exp.bth.toml").write_text(
        '[experiment]\nhypothesis = "h"\nstage_name = "exploration"\n'
        '[observe]\nlooking_for = "x"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\nreasoning = "pos"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "neg"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    cat_off = tmp_path / "cat_off"
    assert run_script([sys.executable, str(script)], "envproj", cat_off, [], [], cwd=proj_off) == 0
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert kwargs == {}, "the standalone dependency probe must not get a reduced timeout"
    assert len(args) == 3
    assert PROBE_TIMEOUT_S == 300.0
    (run_off,) = read_runs(cat_off)
    assert run_off.env_completeness == "off"
    assert run_off.dependency_provenance is not None
    assert run_off.toolchain_version_source == "recorded"


def test_store_resolver_oserror_does_not_fail_the_run(tmp_path: Path, monkeypatch):
    """Through run_script: an unreadable store must leave the run completed and the failure
    recorded in the blob and the event, not raised."""
    import bathos.parity.store as parity_store
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    def broken(**kwargs):
        del kwargs
        raise OSError("store unreadable")

    proj, catalog = _run_project(tmp_path, monkeypatch)
    monkeypatch.setattr(parity_store, "resolve_parity_store", broken)
    assert _run(run_script, proj, catalog) == 0
    (run,) = read_runs(catalog)
    blob = json.loads(run.env_blob_inline)
    assert blob["storage"]["status"] == "failed:OSError"
    assert run.env_completeness in ("complete", "partial")


def test_capture_internal_error_is_recorded_and_never_raised(tmp_path: Path, monkeypatch):
    from bathos import env_capture as ec

    def boom(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("probe machinery broke")

    monkeypatch.setattr(ec, "_run_probe", boom)
    cap = _run_capture(tmp_path, _base_env(tmp_path))
    assert cap.blob["capture_error"] == "failed:RuntimeError"
    assert cap.completeness == "partial"
    assert cap.storage == "inline"


def test_run_row_env_columns_survive_compact(tmp_path: Path, monkeypatch):
    import duckdb

    from bathos.catalog import read_runs
    from bathos.compact import compact
    from bathos.runner import run_script

    proj, catalog = _run_project(tmp_path, monkeypatch)
    assert _run(run_script, proj, catalog) == 0
    (before,) = read_runs(catalog)
    assert before.env_blob_sha256 and before.env_completeness
    compact(catalog)
    con = duckdb.connect(str(catalog / "bathos.db"), read_only=True)
    try:
        row = con.execute(
            "SELECT env_blob_sha256, env_completeness, env_blob_inline FROM runs"
        ).fetchone()
    finally:
        con.close()
    assert row == (before.env_blob_sha256, before.env_completeness, before.env_blob_inline)


def test_migrate_catalog_v20_to_v21_backfills_env_columns_to_null(tmp_path: Path):
    """Modelled on test_migrate_v19_to_v20_toolchain_version_source_null_backfill."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from bathos.compact import MIGRATIONS
    from bathos.migrate import migrate_catalog
    from bathos.schema import COOL_SCHEMA, CURRENT_SCHEMA_VERSION, Run

    v20_schema = pa.schema([f for f in COOL_SCHEMA if f.name not in V21_COLUMNS])
    r = Run(
        project_slug="test-project",
        command="python test.py",
        argv=["python", "test.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    v20_tbl = r.to_arrow().select([f.name for f in v20_schema])
    v20_tbl = v20_tbl.set_column(
        v20_tbl.schema.get_field_index("schema_version"),
        "schema_version",
        pa.array(["20"], type=pa.string()),
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    fragment_path = runs_dir / "run_v20_test.parquet"
    pq.write_table(v20_tbl, fragment_path)

    result = migrate_catalog(tmp_path, dry_run=False)
    assert result.migrated == 1
    tbl_after = pq.read_table(fragment_path)
    for name in V21_COLUMNS:
        assert tbl_after.column(name).to_pylist() == [None], name
    assert tbl_after.column("schema_version").to_pylist() == [CURRENT_SCHEMA_VERSION]

    migrated = MIGRATIONS["20"]({"schema_version": "20"})
    assert migrated["schema_version"] == "21"
    assert all(migrated[name] is None for name in V21_COLUMNS)


def test_settings_resolve_sidecar_over_bth_toml_and_record_malformed_values(tmp_path: Path):
    sidecar = tmp_path / "x.bth.toml"
    sidecar.write_text('[provenance]\nenv_capture = "off"\nprobe_timeout_s = 7\n', encoding="utf-8")
    s = resolve_env_capture_settings(sidecar, tmp_path)
    assert (s.enabled, s.timeout_s) == (False, 7.0)
    bad = tmp_path / "bad.bth.toml"
    bad.write_text(
        '[provenance]\nenv_capture = "sometimes"\nprobe_timeout_s = -1\n', encoding="utf-8"
    )
    s = resolve_env_capture_settings(bad, tmp_path / "nowhere_bth")
    assert s.enabled is True
    assert s.timeout_s == 60.0
    assert s.config_error is not None
    # Both malformed keys are reported, not only the last one read.
    assert "env_capture must be" in s.config_error
    assert "probe_timeout_s must be" in s.config_error


def test_settings_accept_zero_shim_hash_budget_and_reject_negative(tmp_path: Path):
    zero = tmp_path / "zero.bth.toml"
    zero.write_text("[provenance]\nshim_hash_budget_s = 0\n", encoding="utf-8")
    s_zero = resolve_env_capture_settings(zero, tmp_path / "nowhere")
    assert s_zero.shim_hash_budget_s == 0.0
    assert s_zero.config_error is None

    neg = tmp_path / "neg.bth.toml"
    neg.write_text("[provenance]\nshim_hash_budget_s = -1\n", encoding="utf-8")
    s_neg = resolve_env_capture_settings(neg, tmp_path / "nowhere")
    assert s_neg.shim_hash_budget_s == 10.0
    assert s_neg.config_error is not None
    assert "shim_hash_budget_s must be a non-negative number" in s_neg.config_error


def test_uv_run_console_script_is_recognized_as_python_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from bathos.env_capture import _launch_command

    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    tool = venv_bin / "mytool"
    tool.write_text(f"#!{sys.executable}\nimport sys\nprint(sys.argv)\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    got = _launch_command(["uv", "run", "--no-sync", "mytool", "--flag"], tmp_path)
    assert got is not None
    cmd, path0 = got
    assert cmd == ["uv", "run", "--no-sync", sys.executable]
    assert Path(path0) == venv_bin.resolve()


def test_run_with_env_capture_and_track_packages_spawns_only_one_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """#3701: active env_capture + track_packages must spawn ONE child probe subprocess, not two."""
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    probe_spawns = 0
    orig_popen = subprocess.Popen
    orig_run = subprocess.run

    def _is_probe_cmd(cmd, kwargs) -> bool:
        env = kwargs.get("env") or {}
        if "BTH_PROBE_OUT" in env:
            return True
        if isinstance(cmd, (list, tuple)) and "-c" in cmd:
            idx = list(cmd).index("-c")
            if idx + 1 < len(cmd) and "BTH_PROBE_OUT" in str(cmd[idx + 1]):
                return True
        return False

    class CountingPopen(orig_popen):
        def __init__(self, args, *pargs, **kwargs):
            nonlocal probe_spawns
            if _is_probe_cmd(args, kwargs):
                probe_spawns += 1
            super().__init__(args, *pargs, **kwargs)

    def counting_run(args, *pargs, **kwargs):
        nonlocal probe_spawns
        if _is_probe_cmd(args, kwargs):
            probe_spawns += 1
        return orig_run(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", CountingPopen)
    monkeypatch.setattr(subprocess, "run", counting_run)

    site = tmp_path / "site"
    site.mkdir()
    (site / "fakepkg").mkdir()
    (site / "fakepkg" / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    info = site / "fakepkg-2.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: fakepkg\nVersion: 2.0.0\n")
    (info / "WHEEL").write_text("Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
    (info / "RECORD").write_text("fakepkg/__init__.py,,\n")
    monkeypatch.setenv("PYTHONPATH", str(site))

    proj, catalog = _run_project(
        tmp_path,
        monkeypatch,
        toml='[provenance]\ntrack_packages = ["fakepkg"]\n',
    )
    assert _run(run_script, proj, catalog) == 0
    assert probe_spawns == 1, f"expected 1 probe subprocess, got {probe_spawns}"
    (run,) = read_runs(catalog)
    assert run.env_blob_sha256 is not None
    assert run.env_completeness in ("complete", "partial")
    prov = json.loads(run.dependency_provenance)
    assert prov["probe_status"] == "ok"
    assert prov["fakepkg_version"] == "2.0.0"
    assert run.toolchain_version_source == "recorded"


def test_unified_probe_timeout_degrades_both_without_crashing_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """Unified probe timeout bound (probe_timeout_s) kills a hung probe cleanly and degrades
    both env_capture and dependency_provenance without crashing bth run."""
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    slow_bin = tmp_path / "slowbin"
    slow_bin.mkdir()
    slow_py = slow_bin / "python3"
    slow_py.write_text(
        f"#!/bin/sh\nif [ \"$1\" = \"-c\" ]; then\n  sleep 30\nfi\nexec {sys.executable} \"$@\"\n",
        encoding="utf-8",
    )
    slow_py.chmod(0o755)

    proj, catalog = _run_project(
        tmp_path,
        monkeypatch,
        toml='[provenance]\nprobe_timeout_s = 1.0\ntrack_packages = ["fakepkg"]\n',
    )
    assert run_script([str(slow_py), "s.py"], "envproj", catalog, [], [], cwd=proj, no_sidecar=True) == 0
    err = capsys.readouterr().err
    assert "dependency provenance probe did not run" in err
    (run,) = read_runs(catalog)
    assert run.env_completeness == "partial"
    prov = json.loads(run.dependency_provenance)
    assert prov["probe_status"] == "failed:timeout"
    assert prov["fakepkg_version"] == "unknown"
    assert run.toolchain_version_source == "recorded"
