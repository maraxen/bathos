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


def test_allowlisted_name_whose_value_is_secret_looking_is_dropped(tmp_path: Path):
    env = _base_env(tmp_path, XLA_PYTHON_CLIENT_TOKEN_FILE="hunter2-secret")
    cap = _capture(tmp_path, _script(tmp_path), environ=env)
    assert "hunter2-secret" not in cap.blob_bytes.decode("ascii")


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


def test_pre_v21_run_row_reads_with_the_new_columns_null():
    """A row written before the v21 bump (no env columns) still reads, with nulls."""
    from bathos.schema import COOL_SCHEMA, Run

    run = Run(
        project_slug="proj",
        command="python foo.py",
        argv=["python", "foo.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    table = run.to_arrow()
    v21_only = {
        "env_blob_sha256",
        "env_completeness",
        "env_blob_inline",
        "input_digests",
        "prereg_status",
        "declaration_blob_sha256",
    }
    pydict = {k: v for k, v in table.to_pydict().items() if k not in v21_only}
    assert v21_only.isdisjoint(pydict)
    old = Run.from_arrow_row(pydict, 0)
    assert old.env_blob_sha256 is None
    assert old.env_completeness is None
    assert old.prereg_status is None
    assert old.project_slug == "proj"
    assert "env_blob_sha256" in COOL_SCHEMA.names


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
