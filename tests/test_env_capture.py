"""Runtime-environment capture (WP12a, spec 261123 §6): the probe, plugins, blob and store.

Each negative control in the WP12a package body has a test here. The probe timeout is
injected (a few seconds, not 60 s), so the timeout control stays fast.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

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
    bound = 3.0
    started = time.monotonic()
    cap = _capture(
        tmp_path,
        script,
        environ=_plugin_env(tmp_path, site),
        settings=EnvCaptureSettings(enabled=True, timeout_s=bound, source="test"),
    )
    elapsed = time.monotonic() - started
    assert elapsed < bound + 20, f"probe ran {elapsed:.1f}s past a {bound}s bound"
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
    assert run.input_digests is None and run.prereg_status is None
    assert run.declaration_blob_sha256 is None
    # The value appears in no file of the catalog, only the env NAME does.
    for path in catalog.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), path
    assert "PROJ_SERVICE_TOKEN" in blob["env"]["names"]


def test_env_capture_off_in_bth_toml_is_recorded_as_off(tmp_path: Path, monkeypatch):
    from bathos.catalog import read_runs
    from bathos.runner import run_script

    proj, catalog = _run_project(tmp_path, monkeypatch, toml='[provenance]\nenv_capture = "off"\n')
    assert _run(run_script, proj, catalog) == 0
    (run,) = read_runs(catalog)
    assert run.env_completeness == "off"
    assert run.env_blob_sha256 is None and run.env_blob_inline is None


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
    assert rows == [(True, True, "21")]


def test_env_capture_off_returns_none(tmp_path: Path):
    settings = EnvCaptureSettings(enabled=False, timeout_s=60.0, source="sidecar")
    assert _capture(tmp_path, _script(tmp_path), settings=settings) is None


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
