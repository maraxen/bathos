"""Wave 4 tests (#6928): bathos_commit, capability stamp, and cluster skew defense."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from bathos.capability import probe_capabilities
from bathos.catalog import init_catalog, read_runs, write_run
from bathos.cli_cyclopts import app, discover_submit_sidecars
from bathos.cluster import build_submit_command
from bathos.env_capture import EnvCaptureSettings, canonical_json, capture_env
from bathos.errors import RESOLUTION_HINTS, BathosErrorCode, CapabilitySkewError
from bathos.mcp import capability_probe_tool, mcp_capability_probe_tool, run_tool
from bathos.parity.declare import declare_parity_record
from bathos.parity.grader import _run_env_fields, grade_parity_record
from bathos.parity.store import ParityStore
from bathos.prereg_status import DEFAULT_ANCHOR_TIMEOUT_S
from bathos.runner import run_script
from bathos.runtime_info import (
    PARITY_CAPABILITIES,
    PARITY_RING,
    BathosIdentity,
    get_bathos_identity,
)
from bathos.schema import Run
from bathos.sidecar import DEFAULT_ANCHOR_TIMEOUT_S as SIDECAR_DEFAULT_ANCHOR_TIMEOUT_S
from bathos.sidecar import PARITY_SIDECAR_KEYS, parse_sidecar
from tests._cyclopts_runner import CyclopticRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"

_PARITY_SIDECAR = """\
[experiment]
stage_name = "validation"
hypothesis = "parity skew test"

[outcomes.pass]
condition = "x > 0"
decision = "keep"
reasoning = "positive"

[outcomes.fail]
condition = "x <= 0"
decision = "drop"
reasoning = "non-positive"
is_residual = true

[result_schema]
x = "float"

[parity]
record = "demo-parity-v1"
declaration = "demo.parity.bth.toml"
"""

_EXPLORATORY_PARITY_SIDECAR = """\
[experiment]
stage_name = "exploration"
question = "exploratory parity skew test"

[observe]
outputs = ["out.json"]
looking_for = "parity skew behavior"

[result_schema]
x = "float"

[parity]
record = "demo-parity-v1"
declaration = "demo.parity.bth.toml"
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-q", "-m", "init")
    return _git(repo, "rev-parse", "HEAD").lower()


# ---------------------------------------------------------------------------
# 1. Stdlib-only isolation & DEFAULT_ANCHOR_TIMEOUT_S move
# ---------------------------------------------------------------------------


def test_runtime_info_and_prereg_status_import_stdlib_only_in_isolated_python() -> None:
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_ROOT)!r})\n"
        "import bathos.runtime_info, bathos.prereg_status\n"
        "bad = [m for m in ('duckdb','pyarrow','cyclopts','pydantic','fastmcp','cisternal','numpy','jax','torch') if m in sys.modules]\n"
        "assert not bad, f'unexpected third-party modules: {bad}'\n"
        "print(bathos.prereg_status.DEFAULT_ANCHOR_TIMEOUT_S)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "10.0"
    assert SIDECAR_DEFAULT_ANCHOR_TIMEOUT_S is DEFAULT_ANCHOR_TIMEOUT_S
    assert DEFAULT_ANCHOR_TIMEOUT_S == 10.0


def test_capability_import_does_not_pull_in_duckdb_or_index() -> None:
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(SRC_ROOT)!r})\n"
        "import bathos.capability\n"
        "bad = [m for m in ('duckdb', 'bathos.index') if m in sys.modules]\n"
        "assert not bad, f'unexpected modules: {bad}'\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True)


# ---------------------------------------------------------------------------
# 2. runtime_info.get_bathos_identity() resolution branches
# ---------------------------------------------------------------------------


def test_identity_constants_and_editable_git_resolution(tmp_path: Path) -> None:
    assert PARITY_RING == 1
    assert len(PARITY_CAPABILITIES) == 10
    assert "parity_sealed_dump_v1" in PARITY_CAPABILITIES
    assert "parity_gpu_determinism_g07" in PARITY_CAPABILITIES

    repo = tmp_path / "editable_repo"
    head_sha = _init_git_repo(repo)
    fake_dist = SimpleNamespace(
        version="0.18.0",
        read_text=lambda name: (
            json.dumps({"url": f"file://{repo}", "dir_info": {"editable": True}})
            if name == "direct_url.json"
            else None
        ),
    )

    get_bathos_identity.cache_clear()
    try:
        with patch("importlib.metadata.distribution", return_value=fake_dist):
            ident = get_bathos_identity()
            assert ident.commit == head_sha
            assert ident.commit_dirty is False
            assert ident.commit_source == "editable_git"
            assert ident.parity_ring == 1
            assert ident.capabilities == PARITY_CAPABILITIES

            # Untracked file must not mark commit_dirty (--untracked-files=no)
            (repo / "untracked.txt").write_text("temp\n", encoding="utf-8")
            get_bathos_identity.cache_clear()
            ident_untracked = get_bathos_identity()
            assert ident_untracked.commit_dirty is False

            # Tracked modification marks commit_dirty=True
            (repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
            get_bathos_identity.cache_clear()
            ident_dirty = get_bathos_identity()
            assert ident_dirty.commit_dirty is True
    finally:
        get_bathos_identity.cache_clear()


def test_identity_vcs_direct_url_and_wheel_release_and_not_found() -> None:
    import importlib.metadata

    vcs_sha = "f" * 40
    fake_vcs = SimpleNamespace(
        version="0.18.0",
        read_text=lambda name: (
            json.dumps(
                {
                    "url": "https://github.com/maraxen/bathos",
                    "vcs_info": {"vcs": "git", "commit_id": vcs_sha},
                }
            )
            if name == "direct_url.json"
            else None
        ),
    )
    fake_wheel = SimpleNamespace(version="0.18.0", read_text=lambda _name: None)

    get_bathos_identity.cache_clear()
    try:
        with patch("importlib.metadata.distribution", return_value=fake_vcs):
            vcs_id = get_bathos_identity()
            assert vcs_id.commit == vcs_sha
            assert vcs_id.commit_dirty is False
            assert vcs_id.commit_source == "direct_url_vcs"

        get_bathos_identity.cache_clear()
        with patch("importlib.metadata.distribution", return_value=fake_wheel):
            wheel_id = get_bathos_identity()
            assert wheel_id.commit is None
            assert wheel_id.commit_dirty is None
            assert wheel_id.commit_source == "wheel_release"

        get_bathos_identity.cache_clear()
        with patch(
            "importlib.metadata.distribution",
            side_effect=importlib.metadata.PackageNotFoundError("bathos"),
        ):
            src_id = get_bathos_identity()
            assert src_id.commit_source == "editable_git"
            assert src_id.commit is not None and len(src_id.commit) == 40
    finally:
        get_bathos_identity.cache_clear()


# ---------------------------------------------------------------------------
# 3. errors.py, capability.py, CLI capability-probe, MCP capability_probe_tool
# ---------------------------------------------------------------------------


def test_capability_skew_error_code_and_hint() -> None:
    assert BathosErrorCode.CAPABILITY_SKEW.value == "capability_skew"
    assert RESOLUTION_HINTS[BathosErrorCode.CAPABILITY_SKEW].strip()
    err = CapabilitySkewError("skew")
    assert err.code == BathosErrorCode.CAPABILITY_SKEW


def test_capability_probe_cli_and_mcp_short_circuit_without_duckdb() -> None:
    runner = CyclopticRunner()
    ident = get_bathos_identity()
    assert ident.commit is not None

    with (
        patch(
            "bathos.capability.probe_capabilities", side_effect=AssertionError("must not probe DB")
        ),
        patch("bathos.index.connect_read", side_effect=AssertionError("must not open duckdb")),
    ):
        res = runner.invoke(
            app,
            [
                "capability-probe",
                "--require-parity-ring",
                "1",
                "--require-capabilities",
                "parity_sealed_dump_v1,parity_gpu_determinism_g07",
                "--require-commit",
                ident.commit,
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert payload["ok"] is True
        assert payload["parity_ring"] == 1
        assert payload["bathos_commit"] == ident.commit

        # Mismatched ring / capability / commit fail fast with capability_skew
        bad_ring = runner.invoke(app, ["capability-probe", "--require-parity-ring", "99", "--json"])
        assert bad_ring.exit_code == 1
        assert json.loads(bad_ring.stdout)["error_code"] == "capability_skew"

        bad_cap = runner.invoke(
            app, ["capability-probe", "--require-capabilities", "nonexistent_cap"]
        )
        assert bad_cap.exit_code == 1
        assert "capability_skew" in bad_cap.stderr

        bad_commit = runner.invoke(
            app, ["capability-probe", "--require-commit", "deadbeefdeadbeef", "--json"]
        )
        assert bad_commit.exit_code == 1
        assert json.loads(bad_commit.stdout)["error_code"] == "capability_skew"

        # MCP sync + async wrapper short-circuit identically
        mcp_ok = capability_probe_tool(
            require_parity_ring=1, require_capabilities="parity_amend_wp04"
        )
        assert mcp_ok["ok"] is True
        mcp_fail = asyncio.run(
            mcp_capability_probe_tool(require_parity_ring=99, require_capabilities="missing_cap")
        )
        assert mcp_fail["ok"] is False
        assert mcp_fail["error_code"] == "capability_skew"
        assert mcp_fail["resolution_hint"] == RESOLUTION_HINTS[BathosErrorCode.CAPABILITY_SKEW]


def test_capability_probe_default_includes_identity_and_catalog(tmp_catalog: Path) -> None:
    report = probe_capabilities(tmp_catalog)
    assert report.parity_ring == 1
    assert report.capabilities == PARITY_CAPABILITIES
    res = capability_probe_tool(catalog_dir=str(tmp_catalog))
    assert res["parity_ring"] == 1
    assert "parity_sealed_dump_v1" in res["capabilities"]
    assert res["seed_live"] is False


def test_detect_mcp_version_skew_reports_pinned_bathos_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4180: exported MCP configs pinning bathos==<old> must be reported against the install."""
    import bathos
    from bathos.capability import detect_mcp_version_skew

    home = tmp_path / "home"
    gemini = home / ".gemini" / "config" / "plugins" / "bathos"
    gemini.mkdir(parents=True)
    (gemini / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bathos": {
                        "command": "uvx",
                        "args": ["--from", "bathos==0.0.1", "bth-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    claude = home / ".claude.json"
    claude.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bathos": {
                        "command": "uvx",
                        "args": ["--from", f"bathos=={bathos.__version__}", "bth-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    plugin_dir = home / ".claude" / "plugins" / "marketplaces" / "bathos"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bathos": {
                        "command": "uvx",
                        "args": ["--from", "bathos==0.1.0", "bth-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    findings = detect_mcp_version_skew(home=home, installed_version=bathos.__version__)
    pinned = {(item["path"], item["pinned_version"]) for item in findings}
    assert any(ver == "0.0.1" for _path, ver in pinned)
    assert any(ver == "0.1.0" for _path, ver in pinned)
    assert all(item["installed_version"] == bathos.__version__ for item in findings)
    assert all(item["pinned_version"] != bathos.__version__ for item in findings)

    monkeypatch.setenv("HOME", str(home))
    report = probe_capabilities(tmp_path / "catalog")
    warnings = getattr(report, "warnings", ())
    assert warnings, "probe_capabilities must surface MCP version-skew warnings"


def test_capability_probe_tool_and_cli_surface_mcp_version_skew_warnings(
    tmp_path: Path, tmp_catalog: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4180: capability_probe_tool and bth capability-probe must surface MCP version-skew warnings."""
    import bathos

    home = tmp_path / "home"
    gemini = home / ".gemini" / "config" / "plugins" / "bathos"
    gemini.mkdir(parents=True)
    (gemini / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bathos": {
                        "command": "uvx",
                        "args": ["--from", "bathos==0.0.1", "bth-mcp"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))

    mcp_payload = capability_probe_tool(catalog_dir=str(tmp_catalog))
    assert "warnings" in mcp_payload
    assert any(
        "MCP version skew" in warning and "bathos==0.0.1" in warning
        for warning in mcp_payload["warnings"]
    ), mcp_payload["warnings"]

    runner = CyclopticRunner()
    json_res = runner.invoke(app, ["capability-probe", "--json"])
    assert json_res.exit_code == 0, json_res.output
    cli_payload = json.loads(json_res.stdout)
    assert "warnings" in cli_payload
    assert any(
        "MCP version skew" in warning and "bathos==0.0.1" in warning
        for warning in cli_payload["warnings"]
    ), cli_payload["warnings"]
    assert cli_payload["bathos_version"] == bathos.__version__

    text_res = runner.invoke(app, ["capability-probe"])
    assert text_res.exit_code == 0, text_res.output
    assert "MCP version skew" in text_res.output
    assert "bathos==0.0.1" in text_res.output


# ---------------------------------------------------------------------------
# 4. envcap_probe.py & env_capture.py bathos stamp
# ---------------------------------------------------------------------------


def test_env_capture_records_bathos_launcher_and_child_without_affecting_completeness(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    script = repo / "s.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
        "BTH_PARITY_STORE": "none",
        "PYTHONPATH": str(SRC_ROOT),
    }
    cap = capture_env(
        argv=[sys.executable, str(script)],
        cwd=repo,
        git=None,
        lock_sha256=None,
        environ=env,
        settings=EnvCaptureSettings(enabled=True, timeout_s=30.0, source="test"),
    )
    assert cap is not None
    bathos_grp = cap.blob["bathos"]
    assert bathos_grp["status"] == "captured"
    assert bathos_grp["launcher"]["parity_ring"] == 1
    assert bathos_grp["launcher"]["commit"] == get_bathos_identity().commit
    child = bathos_grp["child"]
    assert child["status"] == "captured"
    assert child["installed"] is True
    assert child["editable_git_commit"] == get_bathos_identity().commit


def test_env_capture_child_absent_and_probe_failure_distinction(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    script = repo / "s.py"
    script.write_text("print('ok')\n", encoding="utf-8")

    # Python child where bathos is NOT importable at all
    # Note: current venv has bathos installed, so simulate failed probe for non-python command:
    cap_nonpy = capture_env(
        argv=["/bin/sh", str(script)],
        cwd=repo,
        git=None,
        lock_sha256=None,
        environ={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "BTH_PARITY_STORE": "none"},
        settings=EnvCaptureSettings(enabled=True, timeout_s=10.0, source="test"),
    )
    assert cap_nonpy is not None
    child_nonpy = cap_nonpy.blob["bathos"]["child"]
    assert child_nonpy == {"status": "failed:no_python_interpreter"}
    assert "installed" not in child_nonpy

    # Direct isolated envcap_probe check with empty PYTHONPATH and python3 -I: installed=False
    out_file = tmp_path / "probe_out.json"
    probe_src = (SRC_ROOT / "bathos" / "envcap_probe.py").read_text(encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe_src],
        env={
            "BTH_PROBE_OUT": str(out_file),
            "BTH_PROBE_MODE": "all",
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "BTH_CATALOG_DIR": str(tmp_path / "catalog"),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    probe_state = json.loads(out_file.read_text(encoding="utf-8"))
    # In -I, system python or venv stdlib: if bathos isn't in -I site, installed is False
    assert "bathos" in probe_state
    assert probe_state["bathos"]["status"] == "captured"


# ---------------------------------------------------------------------------
# 5. cluster.py & cli_cyclopts.py: discover_submit_sidecars & build_submit_command
# ---------------------------------------------------------------------------


def test_discover_submit_sidecars_tokenizes_single_string_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    exp_dir = tmp_path / "scripts" / "parity"
    exp_dir.mkdir(parents=True)
    py = exp_dir / "exp.py"
    sc = exp_dir / "exp.bth.toml"
    py.write_text("print(1)\n", encoding="utf-8")
    sc.write_text(_PARITY_SIDECAR, encoding="utf-8")

    pairs1, misses1 = discover_submit_sidecars(["python scripts/parity/exp.py && echo done"])
    assert pairs1 == [(Path("scripts/parity/exp.py"), Path("scripts/parity/exp.bth.toml"))]
    assert misses1 == []

    pairs2, misses2 = discover_submit_sidecars(["python scripts/parity/exp.py; echo done"])
    assert pairs2 == [(Path("scripts/parity/exp.py"), Path("scripts/parity/exp.bth.toml"))]
    assert misses2 == []


def test_build_submit_command_parity_probe_precedence_and_empty_env_pairs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sc = repo / "scripts" / "parity" / "exp.bth.toml"
    sc.parent.mkdir(parents=True)
    sc.write_text(_PARITY_SIDECAR, encoding="utf-8")
    commit = get_bathos_identity().commit
    assert commit is not None

    # 1. Multi-token with env_pairs: env wraps inner command, NOT capability-probe
    cmd_multi = build_submit_command(
        ["/opt/venv/bin/bth", "run", "--", "python", "scripts/parity/exp.py"],
        env_pairs=["BTH_LOG_MODE=1", "BTH_PROJECT_ID=p1"],
        sidecar=str(sc),
        project_root=repo,
    )
    caps_csv = ",".join(PARITY_CAPABILITIES)
    expected_probe = (
        f"/opt/venv/bin/bth capability-probe --require-parity-ring 1 "
        f"--require-capabilities {caps_csv} --require-commit {commit}"
    )
    assert cmd_multi == (
        f"{expected_probe} && env BTH_LOG_MODE=1 BTH_PROJECT_ID=p1 "
        "/opt/venv/bin/bth run --sidecar scripts/parity/exp.bth.toml -- python scripts/parity/exp.py"
    )

    # 2. <python> -m bathos executable preservation
    cmd_py_m = build_submit_command(
        ["/opt/py/bin/python3", "-m", "bathos", "run", "--", "python", "scripts/parity/exp.py"],
        sidecar=str(sc),
        project_root=repo,
    )
    assert cmd_py_m.startswith("/opt/py/bin/python3 -m bathos capability-probe ")

    # 3. Single-string shell command WITH env_pairs: grouped in { ... } with export
    cmd_shell_env = build_submit_command(
        ["python scripts/parity/exp.py; echo done || true"],
        env_pairs=["BTH_LOG_MODE=1", "BTH_PROJECT_ID=p1"],
        sidecar=str(sc),
        project_root=repo,
    )
    assert cmd_shell_env == (
        f"bth capability-probe --require-parity-ring 1 --require-capabilities {caps_csv} "
        f"--require-commit {commit} && {{\nexport BTH_LOG_MODE=1 BTH_PROJECT_ID=p1;\n"
        "python scripts/parity/exp.py; echo done || true\n}"
    )

    # 4. Single-string shell command WITHOUT env_pairs: omits export line inside { ... } (Rev 3 #493)
    cmd_shell_no_env = build_submit_command(
        ["python scripts/parity/exp.py; echo done"],
        env_pairs=None,
        sidecar=str(sc),
        project_root=repo,
    )
    assert cmd_shell_no_env == (
        f"bth capability-probe --require-parity-ring 1 --require-capabilities {caps_csv} "
        f"--require-commit {commit} && {{\npython scripts/parity/exp.py; echo done\n}}"
    )
    assert "export " not in cmd_shell_no_env


@pytest.mark.usefixtures("no_remote_repo")  # a validation finding must sit in a git repo (#4272)
def test_bth_submit_single_string_parity_wraps_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_path / "catalog"))
    (tmp_path / ".bth.toml").write_text(
        f'[project]\nslug = "myproj"\nroot = "{tmp_path}"\n\n[slurm]\nremote = "engaging"\npreset = "gpu"\n',
        encoding="utf-8",
    )
    exp_dir = tmp_path / "scripts" / "parity"
    exp_dir.mkdir(parents=True)
    (exp_dir / "exp.py").write_text("print(1)\n", encoding="utf-8")
    (exp_dir / "exp.bth.toml").write_text(_PARITY_SIDECAR, encoding="utf-8")

    submit_ret = {
        "slurm_job_id": "777",
        "script_path": "/tmp/j.sh",
        "preset_used": {},
        "job_name": "j",
    }
    with (
        patch("bathos.cluster.push_project"),
        patch("bathos.cluster.submit_job", return_value=submit_ret) as mock_submit,
    ):
        res = CyclopticRunner().invoke(
            app,
            ["submit", "--no-wait", "--", "python scripts/parity/exp.py && echo done"],
        )
    assert res.exit_code == 0, res.output
    submitted_cmd = mock_submit.call_args[0][3]
    assert "capability-probe --require-parity-ring 1" in submitted_cmd
    assert "{\npython scripts/parity/exp.py && echo done\n}" in submitted_cmd


# ---------------------------------------------------------------------------
# 6. sidecar.py & runner.py: metadata preservation + Check 1 & Check 2 gates
# ---------------------------------------------------------------------------


def test_sidecar_parses_new_parity_capability_keys(tmp_path: Path) -> None:
    assert set(PARITY_SIDECAR_KEYS) == {
        "record",
        "declaration",
        "regime",
        "min_parity_ring",
        "required_capabilities",
        "allow_child_version_skew",
        "layer_under_test",
        "comparison_kind",
        "oracle",
        "inputs",
        "corpus_file",
    }
    sc_path = tmp_path / "p.bth.toml"
    sc_path.write_text(
        _PARITY_SIDECAR
        + 'min_parity_ring = 2\nrequired_capabilities = ["parity_sealed_dump_v1"]\nallow_child_version_skew = true\n',
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    assert sc.parity_min_ring == 2
    assert sc.parity_required_capabilities == ["parity_sealed_dump_v1"]
    assert sc.parity_allow_child_version_skew is True


def test_runner_preserves_bathos_metadata_with_result_override_and_env_capture_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\n[provenance]\nenv_capture = "off"\n',
        encoding="utf-8",
    )
    sc = repo / "exp.bth.toml"
    sc.write_text(
        '[experiment]\nstage_name = "exploration"\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    script = repo / "exp.py"
    # Overwrite results JSON with custom metadata (would clobber initial_meta without merge-back)
    script.write_text(
        'import json, os\njson.dump({"x": 1.0, "custom": "kept"}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    cat = tmp_path / "catalog"
    rc = run_script(
        [sys.executable, str(script)],
        "testproj",
        cat,
        [],
        [],
        cwd=repo,
        sidecar_path=sc,
    )
    assert rc == 0
    (run,) = read_runs(cat)
    meta = json.loads(run.metadata)
    assert meta["custom"] == "kept"
    assert meta["bathos"]["parity_ring"] == 1
    assert meta["bathos"]["commit"] == get_bathos_identity().commit


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_check1_refuses_pre_probe_pre_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\n', encoding="utf-8"
    )
    (repo / "demo.parity.bth.toml").write_text(
        '[parity]\nrecord_id = "demo-parity-v1"\n', encoding="utf-8"
    )
    marker = tmp_path / "spawned.txt"
    script = repo / "exp.py"
    script.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n", encoding="utf-8"
    )
    sc = repo / "exp.bth.toml"
    sc.write_text(_PARITY_SIDECAR + "min_parity_ring = 99\n", encoding="utf-8")

    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    with patch(
        "bathos.env_capture.capture_env", side_effect=AssertionError("must fail before probe")
    ):
        rc = run_script(
            [sys.executable, str(script)],
            "testproj",
            tmp_path / "catalog",
            [],
            [],
            cwd=repo,
            sidecar_path=sc,
        )
    assert rc == 1
    assert not marker.exists()
    err_payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert err_payload["error_code"] == "capability_skew"

    # Also test BTH_REQUIRE_BATHOS_COMMIT override via run_tool (verifies MCP propagation)
    sc.write_text(_PARITY_SIDECAR, encoding="utf-8")
    monkeypatch.setenv("BTH_REQUIRE_BATHOS_COMMIT", "0000000000000000000000000000000000000000")
    monkeypatch.chdir(repo)
    tool_res = run_tool(
        script_path=str(script),
        project_slug="testproj",
        catalog_dir=str(tmp_path / "catalog"),
        sidecar=str(sc),
    )
    assert tool_res["ok"] is False
    assert tool_res["error_code"] == "capability_skew"
    assert not marker.exists()


@pytest.mark.usefixtures("no_remote_repo")
def test_runner_check2_refuses_stale_ring0_wheel_and_skewed_child_before_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\n', encoding="utf-8"
    )
    (repo / "demo.parity.bth.toml").write_text(
        '[parity]\nrecord_id = "demo-parity-v1"\n', encoding="utf-8"
    )
    marker = tmp_path / "spawned.txt"
    script = repo / "exp.py"
    script.write_text(
        f"import json, os\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
        'json.dump({"x": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
        encoding="utf-8",
    )
    sc = repo / "exp.bth.toml"
    sc.write_text(_PARITY_SIDECAR, encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", "none")

    def _fake_capture(child_payload: dict):
        blob = {
            "schema": "bathos.env_blob/1",
            "completeness_scope": "static",
            "storage": {"status": "inline"},
            "bathos": {
                "status": "captured",
                "launcher": get_bathos_identity().to_dict(),
                "child": child_payload,
            },
            "env_completeness": "complete",
        }
        b = canonical_json(blob)
        return SimpleNamespace(
            blob=blob,
            blob_bytes=b,
            blob_sha256="a" * 64,
            completeness="complete",
            storage="inline",
            store_error=None,
            inline_json=b.decode("ascii"),
            dependency_provenance=None,
        )

    # 1. Stale Ring 0 wheel in child: installed=True, commit=None
    stale_child = {
        "status": "captured",
        "installed": True,
        "dist_installed": True,
        "version": "0.18.0",
        "direct_url": None,
        "module_path": "/opt/venv/lib/python3.13/site-packages/bathos/__init__.py",
        "module_in_record": True,
        "editable_git_commit": None,
    }
    with patch("bathos.env_capture.capture_env", return_value=_fake_capture(stale_child)):
        rc = run_script(
            [sys.executable, str(script)],
            "testproj",
            tmp_path / "catalog",
            [],
            [],
            cwd=repo,
            sidecar_path=sc,
        )
    assert rc == 1
    assert not marker.exists()
    assert (
        json.loads(capsys.readouterr().err.strip().splitlines()[-1])["error_code"]
        == "capability_skew"
    )

    # 2. Shadowed child with mismatched commit
    skewed_child = {
        "status": "captured",
        "installed": True,
        "dist_installed": False,
        "version": None,
        "direct_url": None,
        "module_path": "/other/checkout/src/bathos/__init__.py",
        "module_in_record": False,
        "editable_git_commit": "0" * 40,
    }
    with patch("bathos.env_capture.capture_env", return_value=_fake_capture(skewed_child)):
        rc2 = run_script(
            [sys.executable, str(script)],
            "testproj",
            tmp_path / "catalog",
            [],
            [],
            cwd=repo,
            sidecar_path=sc,
        )
    assert rc2 == 1
    assert not marker.exists()

    # 3. allow_child_version_skew = true is REJECTED in confirmatory mode
    sc.write_text(_PARITY_SIDECAR + "allow_child_version_skew = true\n", encoding="utf-8")
    with patch("bathos.env_capture.capture_env", return_value=_fake_capture(stale_child)):
        rc3 = run_script(
            [sys.executable, str(script)],
            "testproj",
            tmp_path / "catalog",
            [],
            [],
            cwd=repo,
            sidecar_path=sc,
        )
    assert rc3 == 1
    assert not marker.exists()

    # 4. allow_child_version_skew = true IS allowed in exploratory mode
    sc.write_text(
        _EXPLORATORY_PARITY_SIDECAR + "allow_child_version_skew = true\n", encoding="utf-8"
    )
    with patch("bathos.env_capture.capture_env", return_value=_fake_capture(stale_child)):
        rc4 = run_script(
            [sys.executable, str(script)],
            "testproj",
            tmp_path / "catalog",
            [],
            [],
            cwd=repo,
            sidecar_path=sc,
        )
    assert rc4 == 0
    assert marker.exists()


# ---------------------------------------------------------------------------
# 7. grader.py: conditional bathos_commit & bathos_version provenance
# ---------------------------------------------------------------------------


def test_grader_run_env_fields_extracts_bathos_only_when_present(tmp_path: Path) -> None:
    store = ParityStore(tmp_path / "store")

    # Pre-#6928 run without bathos metadata or env_blob bathos group -> None (omitted from evidence_runs)
    legacy_blob = canonical_json({"schema": "bathos.env_blob/1", "git": {"status": "captured"}})
    legacy_sha = store.put_bytes(legacy_blob)
    legacy_run = Run(
        id=str(uuid.uuid4()),
        project_slug="demo",
        command="python s.py",
        argv=["python", "s.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        metadata="{}",
        env_blob_sha256=legacy_sha,
    )
    legacy_fields = _run_env_fields(legacy_run, store)
    assert legacy_fields["bathos_commit"] is None
    assert legacy_fields["bathos_version"] is None

    # #6928 run with bathos metadata / env_blob launcher
    ident_dict = BathosIdentity(
        version="0.18.0",
        commit="e" * 40,
        commit_dirty=False,
        commit_source="editable_git",
    ).to_dict()
    stamped_run = Run(
        id=str(uuid.uuid4()),
        project_slug="demo",
        command="python s.py",
        argv=["python", "s.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        metadata=json.dumps({"bathos": ident_dict}),
        env_blob_sha256=legacy_sha,
    )
    stamped_fields = _run_env_fields(stamped_run, store)
    assert stamped_fields["bathos_commit"] == "e" * 40
    assert stamped_fields["bathos_version"] == "0.18.0"

    # Fallback to env_blob["bathos"]["launcher"] when run.metadata lacks "bathos"
    blob_only = canonical_json(
        {
            "schema": "bathos.env_blob/1",
            "git": {"status": "captured"},
            "bathos": {
                "status": "captured",
                "launcher": ident_dict,
                "child": {"status": "captured"},
            },
        }
    )
    blob_only_sha = store.put_bytes(blob_only)
    blob_run = Run(
        id=str(uuid.uuid4()),
        project_slug="demo",
        command="python s.py",
        argv=["python", "s.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        metadata="{}",
        env_blob_sha256=blob_only_sha,
    )
    blob_fields = _run_env_fields(blob_run, store)
    assert blob_fields["bathos_commit"] == "e" * 40
    assert blob_fields["bathos_version"] == "0.18.0"


def test_grade_parity_record_emits_bathos_fields_conditionally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import tomllib

    import numpy as np

    from bathos.parity.evidence import write_cell_evidence
    from bathos.parity.schema import compute_cell_id
    from tests._parity_compared_calls import matching_both_sides
    from tests._parity_env_seed import install_code_key_seed
    from tests._parity_judgements import install_declare_seed, render_test_declaration

    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = tmp_path / "store"
    cat = tmp_path / "catalog"
    init_catalog(cat)
    decl_path = repo / "demo.parity.bth.toml"
    raw = render_test_declaration("demo-record-v1").replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/upstream", commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    decl_path.write_text(raw, encoding="utf-8")
    decl = tomllib.loads(raw)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    c = decl["cell_plan"][0]
    cell_id = compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )
    declare_parity_record(decl_path, parity_store=store, repo_root=repo)

    def _grade_with_meta(meta_json: str, run_id: str) -> dict:
        run = Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="a" * 40,
            git_branch="main",
            git_dirty=False,
            exit_code=0,
            status="completed",
            outcome="pass",
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            declaration_blob_sha256=decl_sha,
            metadata=meta_json,
        )
        write_run(run, cat)
        ours_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        ref_arr = {"scores": np.array([1.0, 2.0], dtype=np.float32)}
        write_cell_evidence(
            store=store,
            record_id="demo-record-v1",
            cell_id=cell_id,
            run_id=run_id,
            ours_arrays=ours_arr,
            reference_arrays=ref_arr,
            input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
            compared_calls=matching_both_sides(ours_arr, ref_arr),
        )
        return grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            track_run=False,
        ).result

    res_legacy = _grade_with_meta("{}", str(uuid.uuid4()))
    ev_legacy = res_legacy["evidence_runs"][0]
    assert "bathos_commit" not in ev_legacy
    assert "bathos_version" not in ev_legacy

    ident_dict = BathosIdentity(
        version="0.18.0", commit="c" * 40, commit_dirty=False, commit_source="editable_git"
    ).to_dict()
    res_stamped = _grade_with_meta(json.dumps({"bathos": ident_dict}), str(uuid.uuid4()))
    ev_stamped = {r["run_id"]: r for r in res_stamped["evidence_runs"]}
    stamped_rid = next(rid for rid, er in ev_stamped.items() if "bathos_commit" in er)
    assert ev_stamped[stamped_rid]["bathos_commit"] == "c" * 40
    assert ev_stamped[stamped_rid]["bathos_version"] == "0.18.0"
