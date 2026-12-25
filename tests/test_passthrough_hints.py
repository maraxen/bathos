"""Near-certain mistakes in `bth run` passthrough arguments (debt #4299).

`bth run script.py --campaign camp1` is forwarded to the script unchanged: bth's option is
`--campaign-id`, so the run is recorded with an empty campaign and nothing says so. These
tests pin the matching rule (exact-after-normalisation, see passthrough_hints.py), the
explicit-separator escape hatch, the derivation of real option names, and the three surfaces
that must carry the warning (stderr from `bth run`, the MCP `run` advisories, and submit).
"""

from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pytest

from bathos.catalog import init_catalog
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.passthrough_hints import (
    explicit_separator_var,
    find_passthrough_mistakes,
    passthrough_warnings,
    run_option_flags,
    submit_passthrough_warnings,
)
from tests._cyclopts_runner import CyclopticRunner

# --- derivation of the real option names ------------------------------------


def test_real_run_options_are_derived_from_the_run_signature():
    flags = run_option_flags()
    assert "--campaign-id" in flags
    assert "--tags" in flags
    assert "--bth-seed" in flags
    # The positional script path is not an option, and `args` is the passthrough itself.
    assert "--script-path" not in flags
    assert "--args" not in flags


def test_derived_run_options_match_the_cyclopts_app_surface():
    """The derivation must agree with what the live `bth run` command exposes."""
    from tests.test_cli_flag_contracts import _valid_flags_for

    live = _valid_flags_for(("run",)) - {"--script-path", "--help"}
    assert set(run_option_flags()) == live


# --- the matching rule ------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        "--campaign",
        "--campaign=camp1",
        "--Campaign",
        "--campaign_id",
        "--Campaign-ID",
        "--campaignid",
    ],
)
def test_campaign_family_and_misspellings_are_flagged(token):
    found = find_passthrough_mistakes([token, "camp1"], run_option_flags())
    assert [m.token for m in found] == [token]
    assert found[0].option == "--campaign-id"


def test_campaign_hint_names_the_real_option_in_its_message():
    found = find_passthrough_mistakes(["--campaign", "camp1"], run_option_flags())
    msg = found[0].message()
    assert "--campaign-id" in msg
    assert "`--`" in msg
    assert "passes" in msg and "through" in msg


@pytest.mark.parametrize(
    "tokens",
    [
        ["--campaign-id", "camp1"],  # correct bth option, never a mistake
        ["--tags", "a"],  # exact real name: an exact match is not a misspelling
        ["--inputs", "x.csv"],
        ["--output-paths", "y.json"],
        ["--project-slug", "p"],
        ["--bth-seed", "3"],
        ["--help"],
    ],
)
def test_exact_real_option_names_are_never_flagged(tokens):
    assert find_passthrough_mistakes(tokens, run_option_flags()) == []


@pytest.mark.parametrize(
    "tokens",
    [
        # Ordinary script options that loosely resemble a bth option must stay silent.
        ["--config", "c.toml"],
        ["--seed", "3"],
        ["--output", "o.json"],
        ["--output-path", "o.json"],
        ["--name", "run1"],
        ["--dry-run"],
        ["--tag", "x"],  # prefix of --tags: not a misspelling
        ["--n-samples", "100"],
        ["--batch-size", "8"],
        ["--cwd", "/tmp"],
        ["--component", "pca"],  # shares the -id stem of --component-id: deliberately silent
        ["--campaigns", "2"],
        ["--campaign-name", "pilot"],
        ["--camp", "x"],
        ["--sidecar-dir", "s"],
        ["-c", "x"],  # short options are never judged
        ["camp1"],  # values are not flags
    ],
)
def test_ordinary_script_options_do_not_warn(tokens):
    assert find_passthrough_mistakes(tokens, run_option_flags()) == []


def test_only_the_mistaken_token_is_reported():
    tokens = ["--config", "c.toml", "--campaign", "camp1", "--seed", "3"]
    assert [m.token for m in find_passthrough_mistakes(tokens, run_option_flags())] == [
        "--campaign"
    ]


# --- the explicit-separator escape hatch -------------------------------------


def test_explicit_separator_in_the_argv_silences_the_check():
    argv = ["x.py", "--", "--campaign", "camp1"]
    assert passthrough_warnings(argv) == []


def test_separator_flag_from_the_cli_silences_the_check():
    token = explicit_separator_var.set(True)
    try:
        assert passthrough_warnings(["x.py", "--campaign", "camp1"]) == []
    finally:
        explicit_separator_var.reset(token)


def test_without_a_separator_the_check_runs():
    assert [m.token for m in passthrough_warnings(["x.py", "--campaign", "camp1"])] == [
        "--campaign"
    ]


# --- submit-time check --------------------------------------------------------


def test_submit_check_flags_the_submitted_run_command():
    cmd = ["bth", "run", "scripts/explore/x.py", "--campaign", "camp1"]
    assert [m.token for m in submit_passthrough_warnings(cmd)] == ["--campaign"]


def test_submit_check_is_silent_after_a_separator():
    cmd = ["bth", "run", "scripts/explore/x.py", "--", "--campaign", "camp1"]
    assert submit_passthrough_warnings(cmd) == []


def test_submit_check_is_silent_for_the_correct_option():
    cmd = ["bth", "run", "scripts/explore/x.py", "--campaign-id", "camp1"]
    assert submit_passthrough_warnings(cmd) == []


def test_submit_check_ignores_commands_without_a_script():
    assert submit_passthrough_warnings(["bash", "run.sh", "--campaign", "c"]) == []


# --- the three surfaces: run_script (stderr + advisories), MCP run, and CLI ----


_SCRIPT = """\
import json, sys
from pathlib import Path
Path(sys.argv[0] + ".seen.json").write_text(json.dumps(sys.argv[1:]))
"""


def _write_script(tmp_path: Path) -> Path:
    script = tmp_path / "x.py"
    script.write_text(f"#!{sys.executable}\n" + _SCRIPT)
    script.chmod(0o755)
    return script


def _init_project(tmp_path: Path, tmp_catalog: Path) -> None:
    from bathos.init import init_project

    init_project(tmp_path, slug="testproj", catalog_dir=tmp_catalog)


def test_run_script_warns_on_stderr_and_still_forwards_the_arguments(tmp_path, tmp_catalog, capsys):
    from bathos.runner import run_script

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)

    exit_code = run_script(
        argv=[str(script), "--campaign", "camp1", "--seed", "3"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        no_sidecar=True,
        cwd=tmp_path,
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "WARNING" in captured.err
    assert "--campaign-id" in captured.err
    assert "--seed" not in captured.err
    # The arguments reach the script unchanged: nothing is rejected or rewritten.
    seen = Path(str(script) + ".seen.json")
    import json

    assert json.loads(seen.read_text()) == ["--campaign", "camp1", "--seed", "3"]


def test_run_script_is_silent_for_a_correct_run(tmp_path, tmp_catalog, capsys):
    from bathos.runner import run_script

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)

    run_script(
        argv=[str(script), "--config", "c.toml", "--dry-run"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        no_sidecar=True,
        cwd=tmp_path,
    )
    assert "passes" not in capsys.readouterr().err


def test_run_script_respects_an_explicit_separator_in_argv(tmp_path, tmp_catalog, capsys):
    from bathos.runner import run_script

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)

    run_script(
        argv=[str(script), "--", "--campaign", "camp1"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        no_sidecar=True,
        cwd=tmp_path,
    )
    assert "passes" not in capsys.readouterr().err


def test_mcp_run_carries_the_warning_in_its_advisories(tmp_path, tmp_catalog):
    from bathos.mcp import run_tool

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)

    res = run_tool(
        script_path=str(script),
        args=["--campaign", "camp1"],
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
        no_sidecar=True,
    )
    codes = [w.get("code") for w in res.get("warnings", [])]
    assert "run.passthrough_mistake" in codes
    hint = next(w for w in res["warnings"] if w.get("code") == "run.passthrough_mistake")
    assert "--campaign-id" in hint["message"]


def test_mcp_run_without_the_mistake_has_no_passthrough_warning(tmp_path, tmp_catalog):
    from bathos.mcp import run_tool

    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)

    res = run_tool(
        script_path=str(script),
        args=["--config", "c.toml", "--seed", "3"],
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
        no_sidecar=True,
    )
    assert "run.passthrough_mistake" not in [w.get("code") for w in res.get("warnings", [])]


def test_cli_bth_run_warns_and_records_the_run(tmp_path, tmp_catalog, monkeypatch):
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setattr(sys, "argv", ["bth", "run", str(script), "--campaign", "camp1"])

    res = CyclopticRunner().invoke(app, ["run", str(script), "--campaign", "camp1", "--no-sidecar"])
    assert "--campaign-id" in res.stderr
    assert "WARNING" in res.stderr
    assert res.exit_code == 0


def test_cli_bth_run_with_separator_is_silent(tmp_path, tmp_catalog, monkeypatch):
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setattr(sys, "argv", ["bth", "run", str(script), "--", "--campaign", "camp1"])

    res = CyclopticRunner().invoke(
        app, ["run", str(script), "--", "--campaign", "camp1", "--no-sidecar"]
    )
    assert "passes" not in res.stderr
    assert res.exit_code == 0


def test_cli_run_with_correct_campaign_id_is_unchanged(tmp_path, tmp_catalog, monkeypatch):
    """A real `--campaign-id` still resolves; the separator-free check is not triggered."""
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        from bathos.campaigns import create_campaign

        campaign = create_campaign(db, name="pilot", project_slug="testproj", mode="exploration")
    finally:
        db.close()
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setattr(sys, "argv", ["bth", "run", str(script), "--campaign-id", campaign.id])

    # The folder is no git repository, so the pushed-code check needs a reason.
    allow = ["--bth-allow-unpushed-reason", "test"]
    res = CyclopticRunner().invoke(
        app, ["run", str(script), "--campaign-id", campaign.id, "--no-sidecar", *allow]
    )
    assert res.exit_code == 0
    assert "passes" not in res.stderr


def test_cli_submit_warns_about_a_campaign_passed_to_the_script(tmp_path, tmp_catalog, monkeypatch):
    """The warning is printed before submit goes on to the cluster, so no cluster is needed."""
    init_catalog(tmp_catalog)
    compact(tmp_catalog)
    _init_project(tmp_path, tmp_catalog)
    script = _write_script(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))

    res = CyclopticRunner().invoke(
        app, ["submit", "--no-push-first", "--", "bth", "run", str(script), "--campaign", "camp1"]
    )
    assert "WARNING: submitted command" in res.output
    assert "--campaign-id" in res.output


def test_message_names_the_whole_option_for_options_other_than_campaign_id():
    mistake = find_passthrough_mistakes(["--output_paths"], ["--output-paths"])[0]
    text = mistake.message()
    assert "Did you mean --output-paths?" in text
    assert "output-pa." not in text
