import json
import sys
from pathlib import Path

import duckdb
import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.init import init_project
from bathos.runner import run_script


def test_run_records_completed_status(tmp_catalog: Path):
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].status == "completed"
    assert runs[0].exit_code == 0
    assert runs[0].project_slug == "testproj"


def test_run_records_failed_status(tmp_catalog: Path):
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, "-c", "raise SystemExit(1)"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert runs[0].status == "failed"
    assert runs[0].exit_code == 1


def test_run_captures_git_hash(tmp_catalog: Path, tmp_path: Path):
    import subprocess

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "T"], cwd=tmp_path, check=True, capture_output=True
    )
    (tmp_path / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "i"], cwd=tmp_path, check=True, capture_output=True)

    init_catalog(tmp_catalog)
    run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    runs = read_runs(tmp_catalog)
    assert runs[0].git_hash != "unknown"
    assert len(runs[0].git_hash) == 40


def test_two_consecutive_runs_on_clean_tree_both_record_dirty_false(tmp_path: Path):
    """Debt #1943: `bth run` appends to `.bth/refs/manifest.jsonl` before the script runs.
    That write must not be what makes the SECOND run see a dirty tree."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    catalog = tmp_path / "catalog"

    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)

    init_project(repo, slug="p", catalog_dir=catalog)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "bth init"], cwd=repo, check=True, capture_output=True)

    init_catalog(catalog)
    for _ in range(2):
        run_script(
            argv=[sys.executable, "-c", "pass"],
            project_slug="p",
            catalog_dir=catalog,
            output_paths=[],
            tags=[],
            cwd=repo,
        )

    runs = read_runs(catalog)
    assert len(runs) == 2
    assert [r.git_dirty for r in runs] == [False, False]


def test_run_records_output_paths(tmp_catalog: Path):
    init_catalog(tmp_catalog)
    run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=["/tmp/result.parquet"],
        tags=["tag1"],
    )
    runs = read_runs(tmp_catalog)
    assert runs[0].output_paths == ["/tmp/result.parquet"]
    assert runs[0].tags == ["tag1"]


def test_run_duration_is_positive(tmp_catalog: Path):
    init_catalog(tmp_catalog)
    run_script(
        argv=[sys.executable, "-c", "import time; time.sleep(0.05)"],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
    )
    runs = read_runs(tmp_catalog)
    assert runs[0].duration_s >= 0.05


def test_run_blocks_enforced_dir_without_sidecar(tmp_path):
    """bth run must raise SystemExit(1) if script in enforced dir has no sidecar."""
    import sys

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    # No sidecar present

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 1  # blocked


def test_run_allows_enforced_dir_with_sidecar(tmp_path):
    """bth run proceeds if script in enforced dir has a valid sidecar."""
    import sys
    import textwrap

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    sidecar = enforced / "run_nvt.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "x == 1"
        decision = "good"
        reasoning = "expected behavior"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        x = "float"
    """)
    )

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 0


def test_run_skips_enforcement_for_scratch(tmp_path):
    """bth run does not enforce sidecars for scripts/scratch/."""
    import sys

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    scratch = tmp_path / "scripts" / "scratch"
    scratch.mkdir(parents=True)
    script = scratch / "explore.py"
    script.write_text("print('hi')")
    # No sidecar — should still run

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 0


def test_result_emission_via_env_var(tmp_catalog: Path, tmp_path: Path):
    """Sets BTH_RESULTS_PATH, script writes JSON, outcome is evaluated."""
    import textwrap

    # Create enforced directory with script and sidecar
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"temp_mean": 300.5, "temp_std": 2.3, "n_steps": 1000}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        [outcomes.marginal]
        condition = "temp_std >= 5 AND temp_std < 10"
        decision = "borderline"
        reasoning = "marginal stability"
        [outcomes.fail]
        condition = "temp_std >= 10"
        decision = "unstable"
        reasoning = "poor stability"
        is_residual = true
        [result_schema]
        temp_mean = "float"
        temp_std = "float"
        n_steps = "int"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # Outcome should be evaluated based on metadata (temp_std < 5 = "pass")
    assert runs[0].outcome == "pass"


def test_result_emission_fallback_path(tmp_catalog: Path, tmp_path: Path):
    """No env var, fallback .bth-results.json adjacent to script is used."""
    import textwrap

    # Create enforced directory with script and sidecar
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    # Script must write to absolute path for fallback to work
    script.write_text(
        textwrap.dedent("""
        import json
        import os

        # Write results to fallback path (script_stem.bth-results.json) adjacent to script
        script_dir = os.path.dirname(os.path.abspath(__file__))
        fallback_path = os.path.join(script_dir, "run_test.bth-results.json")
        with open(fallback_path, "w") as f:
            json.dump({"metric_a": 42, "metric_b": 3.14}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "metric_a == 42"
        decision = "correct"
        reasoning = "expected value"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        metric_a = "int"
        metric_b = "float"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # Outcome should be evaluated based on metadata from fallback file
    assert runs[0].outcome == "pass"


def test_result_emission_falls_back_to_single_out_json(tmp_catalog: Path, tmp_path: Path):
    """A script that only writes its result to --out (never $BTH_RESULTS_PATH) must
    still get real outcome evaluation (regression: root cause of debt #485/#487/#369)."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    out_path = tmp_path / "results.json"
    script.write_text(
        textwrap.dedent(f"""
        import json
        with open(r"{out_path}", "w") as f:
            json.dump({{"temp_mean": 300.5, "temp_std": 2.3}}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        [outcomes.fail]
        condition = "temp_std >= 5"
        decision = "unstable"
        reasoning = "poor stability"
        is_residual = true
        [result_schema]
        temp_mean = "float"
        temp_std = "float"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[str(out_path)],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "pass"


def test_result_emission_does_not_guess_with_multiple_out_json(tmp_catalog: Path, tmp_path: Path):
    """With more than one --out JSON path, the fallback must not guess which one is
    the result file — outcome stays unevaluated rather than risking a wrong pick."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    out_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    script.write_text(
        textwrap.dedent(f"""
        import json
        with open(r"{out_a}", "w") as f:
            json.dump({{"temp_mean": 300.5, "temp_std": 2.3}}, f)
        with open(r"{out_b}", "w") as f:
            json.dump({{"other": "data"}}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        temp_mean = "float"
        temp_std = "float"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[str(out_a), str(out_b)],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "unknown"


def test_result_emission_missing_file(tmp_catalog: Path):
    """No env var, no fallback file, metadata stays '{}', outcome stays ''."""
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # No sidecar, no metadata file, outcome should be empty
    assert runs[0].outcome == ""


def test_result_emission_invalid_json(tmp_catalog: Path, tmp_path: Path):
    """File exists but invalid JSON, metadata stays '{}', outcome stays ''."""
    import textwrap

    init_catalog(tmp_catalog)
    # Create script that writes invalid JSON
    script = tmp_path / "bad_json.py"
    script.write_text(
        textwrap.dedent("""
        import os

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                f.write("{invalid json content")
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # Invalid JSON should result in empty outcome
    assert runs[0].outcome == ""


def test_gate_fires_in_enforced_dir_missing_sidecar(tmp_path):
    """Gate layer blocks enforced dir script without sidecar via gate_check()."""
    import sys

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    # No sidecar present

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 1  # blocked by gate


def test_gate_passes_with_valid_sidecar(tmp_path):
    """Gate layer passes with valid sidecar in enforced dir."""
    import sys
    import textwrap

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    sidecar = enforced / "run_nvt.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "x == 1"
        decision = "proceed"
        reasoning = "expected behavior"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        x = "float"
    """)
    )

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 0  # gate passes


def test_no_sidecar_flag_bypasses_gate(tmp_path):
    """no_sidecar=True bypasses gate even in enforced dir (sidecar_mode='bypassed')."""
    import sys

    from bathos.catalog import read_runs
    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    # No sidecar present, but bypassed via flag

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert result == 0  # bypassed
    runs = read_runs(tmp_path / "catalog")
    assert len(runs) == 1
    assert runs[0].sidecar_mode == "bypassed"


def test_outcome_is_residual_populated(tmp_catalog: Path, tmp_path: Path):
    """outcome_is_residual is set to True when outcome spec has is_residual=True."""
    import textwrap

    from bathos.runner import run_script

    # Create enforced directory with script and sidecar where fallback outcome has is_residual=True
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json

        # This outcome doesn't match the pass condition
        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"x": 10}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "x == 5"
        decision = "good"
        reasoning = "expected value"
        [outcomes.fallback]
        condition = "1==1"
        decision = "fallback"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        x = "int"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # outcome should be "fallback" because x==10, not x==5
    assert runs[0].outcome == "fallback"
    # outcome_is_residual should be True because fallback has is_residual=true
    assert runs[0].outcome_is_residual is True


def test_outcome_error_on_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """When exit_code != 0, outcome should be set to 'error'."""

    init_catalog(tmp_catalog)
    # Create a script that fails with exit code 1
    exit_code = run_script(
        argv=[sys.executable, "-c", "raise SystemExit(1)"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1"


def test_evaluate_outcome_not_called_on_error(tmp_catalog: Path, tmp_path: Path):
    """When exit_code != 0 and the script emits no result at all, outcome stays 'error' with
    the plain exit_code reason -- evaluate_outcome is never reached because the result payload
    can't satisfy [result_schema] (debt #1977: only a *complete* payload is ever evaluated
    after a non-zero exit; an empty one falls back to this historical behavior unchanged)."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        raise SystemExit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        is_residual = true
        [result_schema]
        temp_std = "float"
    """)
    )

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # outcome should be "error", not evaluated against sidecar outcomes
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1"


def _fail_after_result_sidecar() -> str:
    import textwrap

    return textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        [outcomes.fail]
        condition = "temp_std >= 5"
        decision = "debug"
        reasoning = "unstable temperature"
        [outcomes.fallback]
        condition = "1==1"
        decision = "fallback"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        temp_std = "float"
        n_steps = "int"
    """)


def test_outcome_honest_fail_on_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """debt #1977: a script that emits a *complete* result payload and then exits non-zero
    to signal its pre-registered fail branch must be recorded as that honest outcome ('fail'),
    not laundered into an infrastructure 'error'. exit_code is still recorded as usual."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json
        import sys

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"temp_std": 12.0, "n_steps": 100}, f)
        sys.exit(3)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 3
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].exit_code == 3
    assert runs[0].outcome == "fail"
    # debt #1977 HIGH: an honest non-pass label recorded on a non-zero exit must keep the
    # crash fact queryable, not drop it behind an empty reason.
    assert runs[0].outcome_error_reason == "exit_code=3"


def test_outcome_never_pass_despite_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """NEGATIVE control (debt #1977): a script that emits a result selecting the *pass*
    branch but still exits non-zero must NEVER be recorded as 'pass' -- a crash is never a
    pass regardless of what the payload says. It is recorded as 'error', with a reason that
    names both facts, so this can never be mistaken for either a clean pass or a generic
    infrastructure failure."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json
        import sys

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"temp_std": 1.0, "n_steps": 100}, f)
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert "exit_code=1" in runs[0].outcome_error_reason
    assert "pass despite non-zero exit" in runs[0].outcome_error_reason


def test_outcome_error_on_nonzero_exit_partial_result(tmp_catalog: Path, tmp_path: Path):
    """debt #1977: a non-zero exit whose result payload is missing a declared
    [result_schema] field is NOT trusted enough to evaluate -- falls back to the historical
    plain exit_code=N error, same as a script that emitted no result at all."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json
        import sys

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            # Missing "n_steps", declared in [result_schema] -- a partial payload.
            with open(results_path, "w") as f:
                json.dump({"temp_std": 12.0}, f)
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1"


def test_outcome_pass_on_zero_exit_unchanged(tmp_catalog: Path, tmp_path: Path):
    """debt #1977 regression guard: the zero-exit-code evaluation path (the common case) is
    unaffected by the new non-zero-exit handling -- a clean pass is still recorded as 'pass'
    with no error reason."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"temp_std": 1.0, "n_steps": 100}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "pass"
    assert runs[0].outcome_error_reason == ""


def _no_catchall_sidecar() -> str:
    import textwrap

    return textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "temp_std < 5"
        decision = "good"
        reasoning = "stable temperature"
        [outcomes.fail]
        condition = "temp_std > 100"
        decision = "debug"
        reasoning = "wildly unstable temperature"
        is_residual = true
        [result_schema]
        temp_std = "float"
        n_steps = "int"
    """)


def test_outcome_error_on_stale_adjacent_fallback_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """NEGATIVE control for debt #1977 CRITICAL: a stale `<stem>.bth-results.json` left over
    from an EARLIER invocation must not be adopted by a crashed run. The file predates this
    run's subprocess spawn (mtime forced into the past via os.utime), selects a complete
    'fail' payload, and the script exits 1 without writing anything itself -- the crash must
    still be recorded as the historical 'error', never laundered into the stale run's 'fail'."""
    import os
    import textwrap
    import time

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import sys
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    stale_fallback = enforced / "run_test.bth-results.json"
    stale_fallback.write_text(json.dumps({"temp_std": 12.0, "n_steps": 100}))
    stale_time = time.time() - 3600
    os.utime(stale_fallback, (stale_time, stale_time))

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1"


def test_outcome_honest_fail_on_nonzero_exit_via_fresh_adjacent_fallback(
    tmp_catalog: Path, tmp_path: Path
):
    """Positive counterpart to the negative control above: when the adjacent fallback file
    is written FRESH during this run (mtime >= subprocess spawn time), it is trusted the
    same way the primary BTH_RESULTS_PATH channel is -- a script that only knows how to
    write its own '<stem>.bth-results.json' (never $BTH_RESULTS_PATH) still gets its honest
    'fail' outcome recorded on a non-zero exit."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import json
        import sys
        from pathlib import Path

        fallback = Path(__file__).parent / "run_test.bth-results.json"
        fallback.write_text(json.dumps({"temp_std": 12.0, "n_steps": 100}))
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "fail"
    assert runs[0].outcome_error_reason == "exit_code=1"


def test_outcome_error_on_stale_out_fallback_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """NEGATIVE control for debt #1977 CRITICAL, `--out` variant: a stale registered `--out`
    JSON left over from an earlier invocation must not be adopted by a crashed run either."""
    import os
    import textwrap
    import time

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import sys
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    out_path = tmp_path / "result.json"
    out_path.write_text(json.dumps({"temp_std": 12.0, "n_steps": 100}))
    stale_time = time.time() - 3600
    os.utime(out_path, (stale_time, stale_time))

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[str(out_path)],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1"


def test_outcome_error_unknown_on_nonzero_exit(tmp_catalog: Path, tmp_path: Path):
    """debt #1977 HIGH: when the evaluated label on a non-zero exit is 'unknown' (no branch
    matched), the crash fact must not be dropped behind an empty reason -- it is recorded as
    outcome='error' with a reason naming both facts."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json
        import sys

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"temp_std": 50.0, "n_steps": 100}, f)
        sys.exit(1)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_no_catchall_sidecar())

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "error"
    assert runs[0].outcome_error_reason == "exit_code=1; no outcome condition matched"


def test_outcome_zero_exit_stale_adjacent_fallback_unchanged(tmp_catalog: Path, tmp_path: Path):
    """debt #1977 CRITICAL regression guard: the freshness check applies ONLY to the
    non-zero-exit path. On a zero exit, a stale adjacent fallback file (mtime forced into
    the past, predating this run's subprocess spawn) is still read and evaluated exactly as
    before -- zero-exit behaviour is intentionally unchanged, never widened in scope by this
    fix."""
    import os
    import time

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text("pass")

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(_fail_after_result_sidecar())

    stale_fallback = enforced / "run_test.bth-results.json"
    stale_fallback.write_text(json.dumps({"temp_std": 12.0, "n_steps": 100}))
    stale_time = time.time() - 3600
    os.utime(stale_fallback, (stale_time, stale_time))

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # Stale, but still read and evaluated on the zero-exit path -- selects "fail" from
    # temp_std=12.0, same as it always has.
    assert runs[0].outcome == "fail"
    assert runs[0].outcome_error_reason == ""


def test_manifest_sha256_populated(tmp_catalog: Path, tmp_path: Path):
    """After a normal run, run.manifest_sha256 and run.manifest_path are populated."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text("pass")

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test"
        [outcomes.pass]
        condition = "x == 1"
        decision = "good"
        reasoning = "x is 1"
        is_residual = true
        [result_schema]
        x = "int"
    """)
    )

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    # After normal run, manifest_sha256 should be non-empty
    assert runs[0].manifest_sha256 != ""
    assert runs[0].manifest_path != ""


def test_bth_output_dir_injected(tmp_catalog: Path, tmp_path: Path):
    """BTH_OUTPUT_DIR env var is set and points to a writable per-run dir."""
    import sys

    from bathos.catalog import init_catalog, read_runs
    from bathos.runner import run_script

    init_catalog(tmp_catalog)
    script = tmp_path / "check_env.py"
    script.write_text(
        "import os, json, pathlib\n"
        "d = os.environ['BTH_OUTPUT_DIR']\n"
        "assert pathlib.Path(d).is_dir(), f'BTH_OUTPUT_DIR not a dir: {d!r}'\n"
        "print(json.dumps({'out_dir': d}))\n"
    )
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].id[:8] in runs[0].output_paths[0] if runs[0].output_paths else True


def test_bth_output_dir_files_auto_registered(tmp_catalog: Path, tmp_path: Path):
    """Files written to BTH_OUTPUT_DIR are auto-registered in output_paths."""
    import sys

    from bathos.catalog import init_catalog, read_runs
    from bathos.runner import run_script

    init_catalog(tmp_catalog)
    script = tmp_path / "write_output.py"
    script.write_text(
        "import os, pathlib, json\n"
        "out_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR'])\n"
        "(out_dir / 'result.json').write_text(json.dumps({'x': 42}))\n"
        "(out_dir / 'model.pt').write_bytes(b'fake')\n"
        "print(json.dumps({}))\n"
    )
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    registered = runs[0].output_paths
    assert len(registered) == 2
    names = {p.split("/")[-1] for p in registered}
    assert names == {"result.json", "model.pt"}


def test_explicit_out_and_output_dir_merged(tmp_catalog: Path, tmp_path: Path):
    """Explicit --out paths and BTH_OUTPUT_DIR files are merged, no duplicates."""
    import sys

    from bathos.catalog import init_catalog, read_runs
    from bathos.runner import run_script

    explicit_file = tmp_path / "explicit.json"
    explicit_file.write_text("{}")

    init_catalog(tmp_catalog)
    script = tmp_path / "write_both.py"
    script.write_text(
        "import os, pathlib, json\n"
        "out_dir = pathlib.Path(os.environ['BTH_OUTPUT_DIR'])\n"
        "(out_dir / 'auto.txt').write_text('auto')\n"
        "print(json.dumps({}))\n"
    )
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p",
        catalog_dir=tmp_catalog,
        output_paths=[str(explicit_file)],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    registered = runs[0].output_paths
    names = {p.split("/")[-1] for p in registered}
    assert "explicit.json" in names
    assert "auto.txt" in names
    assert len(registered) == len(set(registered))  # no duplicates


def test_parity_run_type_extracted_from_doubly_nested_metadata(tmp_catalog: Path, tmp_path: Path):
    """Step 4 (AC-19 integration): runner.py extracts parity_run_type from metadata and sets Run column.

    parity_validate.py emits metadata.parity_run_type doubly-nested (result["metadata"]["parity_run_type"]).
    runner.py should extract this and set Run.parity_run_type for the gates (F2, F3) to query.
    """
    import textwrap

    # Create script that emits metadata.parity_run_type (doubly-nested per AC-19)
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "check_parity.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            # Emit with doubly-nested metadata structure
            result = {
                "grade": "PARITY",
                "metric": 99,
                "metadata": {
                    "parity_run_type": "literature_parity",
                },
            }
            with open(results_path, "w") as f:
                json.dump(result, f)
    """)
    )

    sidecar = enforced / "check_parity.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Verify parity_run_type extraction"
        [outcomes.pass]
        condition = "metric > 50"
        decision = "good"
        reasoning = "high metric"
        [outcomes.fail]
        condition = "metric <= 50"
        decision = "bad"
        reasoning = "low metric"
        is_residual = true
        [result_schema]
        grade = "str"
        metric = "int"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1

    # Core assertion: parity_run_type must be extracted and set
    run = runs[0]
    assert run.parity_run_type == "literature_parity", (
        f"Expected Run.parity_run_type='literature_parity', got {run.parity_run_type!r}. "
        "Runner.py must extract using: (json.loads(metadata) or {}).get('metadata', {}).get('parity_run_type')"
    )


@pytest.mark.usefixtures("no_remote_repo")
def test_run_with_campaign_populates_campaign_runs(tmp_catalog: Path):
    """bth run --campaign must insert into campaign_runs, not just set runs.campaign_id (regression: debt #491)."""
    from bathos.campaigns import create_campaign
    from bathos.compact import compact

    init_catalog(tmp_catalog)
    compact(tmp_catalog)  # initializes warm schema (campaigns/runs/campaign_runs tables)

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="test", project_slug="testproj", mode="exploration")
    finally:
        db.close()

    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        campaign_id=campaign.id,
    )
    assert exit_code == 0
    compact(tmp_catalog)

    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].campaign_id == campaign.id

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        rows = db.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [campaign.id]
        ).fetchall()
    finally:
        db.close()
    assert [r[0] for r in rows] == [runs[0].id]


@pytest.mark.usefixtures("no_remote_repo")
def test_run_with_campaign_short_prefix_resolves_to_full_id(tmp_catalog: Path):
    """bth run --campaign <prefix> must resolve+store the full UUID, not the raw prefix (regression: debt #491)."""
    from bathos.campaigns import create_campaign
    from bathos.compact import compact

    init_catalog(tmp_catalog)
    compact(tmp_catalog)

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        campaign = create_campaign(db, name="test", project_slug="testproj", mode="exploration")
    finally:
        db.close()

    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        campaign_id=campaign.id[:8],
    )
    assert exit_code == 0
    compact(tmp_catalog)

    runs = read_runs(tmp_catalog)
    assert runs[0].campaign_id == campaign.id

    db = duckdb.connect(str(tmp_catalog / "bathos.db"))
    try:
        rows = db.execute(
            "SELECT run_id FROM campaign_runs WHERE campaign_id = ?", [campaign.id]
        ).fetchall()
    finally:
        db.close()
    assert [r[0] for r in rows] == [runs[0].id]


def test_run_with_campaign_before_any_catalog_fails_fast(tmp_catalog: Path, tmp_path: Path):
    """--campaign with no warm catalog yet must fail before running the subprocess (regression: debt #491)."""
    init_catalog(tmp_catalog)
    marker = tmp_path / "marker.txt"

    exit_code = run_script(
        argv=[sys.executable, "-c", f"open(r'{marker}', 'w').write('ran')"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        campaign_id="nonexistent",
    )

    assert exit_code == 1
    assert not marker.exists(), "subprocess must not run when --campaign cannot be resolved"
    assert read_runs(tmp_catalog) == []


def _write_differential_fixture(
    tmp_path: Path,
    counter_path: Path,
    *,
    sensitive: bool,
    outcomes_toml: str,
    differential_toml: str,
) -> Path:
    """Write an experiment script + sidecar exercising the [differential] pre-flight.

    `sensitive=True` makes `signal` genuinely responsive to BTH_DIFFERENTIAL_VALUE
    (real instrument-sensitivity ground truth, per BATHOS.md's synthetic-check rule);
    `sensitive=False` hardcodes `signal` regardless of the knob (reproducing the
    debt #1071 incident: a measurement pipeline insensitive to its own input). Every
    invocation appends its BTH_DIFFERENTIAL_PHASE ("off"/"on", or "main" when unset)
    to `counter_path`, so tests can assert exactly which phases actually executed.
    """
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True, exist_ok=True)
    script = enforced / "run_test.py"
    signal_expr = (
        'float(os.environ.get("BTH_DIFFERENTIAL_VALUE", "1.0")) * 10.0' if sensitive else "5.0"
    )
    script.write_text(
        textwrap.dedent(f"""
        import os
        import json

        phase = os.environ.get("BTH_DIFFERENTIAL_PHASE", "main")
        with open(r"{counter_path}", "a") as cf:
            cf.write(phase + "\\n")

        signal = {signal_expr}

        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({{"signal": signal}}, f)
    """)
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent(f"""
        [experiment]
        hypothesis = "test hypothesis"
        {outcomes_toml}
        [result_schema]
        signal = "float"
        [differential]
        {differential_toml}
    """)
    )
    return script


def test_differential_gate_blocks_broken_pipeline(tmp_catalog: Path, tmp_path: Path):
    """expect=differs against a knob-insensitive pipeline -> invalid_measurement, main never runs."""
    counter_path = tmp_path / "invocations.log"
    script = _write_differential_fixture(
        tmp_path,
        counter_path,
        sensitive=False,
        outcomes_toml="""
        [outcomes.pass]
        condition = "signal > 0"
        decision = "good"
        reasoning = "positive signal"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        """,
        differential_toml="""
        knob = "sidechain_conditioning"
        off = "0.0"
        on = "1.0"
        expect = "differs"
        metric = "signal"
        min_effect = 0.05
        """,
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )

    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "invalid_measurement"
    assert runs[0].differential_status == "invalid_measurement"
    assert runs[0].status == "completed"
    assert runs[0].exit_code == 0

    invocations = counter_path.read_text().splitlines()
    assert invocations == ["off", "on"], "main run must never execute when the invariant fails"


def test_differential_gate_passes_fixed_pipeline(tmp_catalog: Path, tmp_path: Path):
    """expect=differs against a genuinely knob-sensitive pipeline -> normal outcome, main runs."""
    counter_path = tmp_path / "invocations.log"
    script = _write_differential_fixture(
        tmp_path,
        counter_path,
        sensitive=True,
        outcomes_toml="""
        [outcomes.pass]
        condition = "signal >= 5"
        decision = "good"
        reasoning = "strong signal"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        """,
        differential_toml="""
        knob = "sidechain_conditioning"
        off = "0.0"
        on = "1.0"
        expect = "differs"
        metric = "signal"
        min_effect = 0.05
        """,
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )

    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "pass"
    assert runs[0].differential_status == "passed"
    assert runs[0].differential_off_value == "0.0"
    assert runs[0].differential_on_value == "1.0"

    invocations = counter_path.read_text().splitlines()
    assert invocations == ["off", "on", "main"]


def test_differential_expect_identical_flags_unexpected_sensitivity(
    tmp_catalog: Path, tmp_path: Path
):
    """expect=identical against a knob-sensitive pipeline -> invalid_measurement (inverse check)."""
    counter_path = tmp_path / "invocations.log"
    script = _write_differential_fixture(
        tmp_path,
        counter_path,
        sensitive=True,
        outcomes_toml="""
        [outcomes.pass]
        condition = "signal >= 5"
        decision = "good"
        reasoning = "strong signal"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        """,
        differential_toml="""
        knob = "unrelated_knob"
        off = "0.0"
        on = "1.0"
        expect = "identical"
        metric = "signal"
        min_effect = 0.05
        """,
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )

    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert runs[0].outcome == "invalid_measurement"
    assert runs[0].differential_status == "invalid_measurement"
    invocations = counter_path.read_text().splitlines()
    assert invocations == ["off", "on"]


def test_differential_absent_no_op(tmp_catalog: Path, tmp_path: Path):
    """No [differential] block -> differential_status stays None, behaves as before (regression guard)."""
    import textwrap

    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import json
        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"signal": 10.0}, f)
    """)
    )
    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "signal >= 5"
        decision = "good"
        reasoning = "strong signal"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        signal = "float"
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )

    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert runs[0].outcome == "pass"
    assert runs[0].differential_status is None


def test_differential_gate_blocks_on_arm_crash(tmp_catalog: Path, tmp_path: Path):
    """A nonzero exit code on either pre-flight arm must yield invalid_measurement, even if
    the (garbage) metadata happens to satisfy `expect` (regression: debt #1939). Here the
    "on" arm crashes before writing a results file, so off's real signal (0.0) trivially
    "differs" from on's empty metadata (None) -- exit-code checking must catch this before
    that coincidental difference is ever considered."""
    import textwrap

    counter_path = tmp_path / "invocations.log"
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True, exist_ok=True)
    script = enforced / "run_test.py"
    script.write_text(
        textwrap.dedent("""
        import os
        import sys
        import json

        phase = os.environ.get("BTH_DIFFERENTIAL_PHASE", "main")
        with open(r"%s", "a") as cf:
            cf.write(phase + "\\n")

        if os.environ.get("BTH_DIFFERENTIAL_VALUE") == "1.0":
            # simulate a crash on the "on" arm before any result is emitted
            sys.exit(1)

        signal = 0.0
        results_path = os.environ.get("BTH_RESULTS_PATH")
        if results_path:
            with open(results_path, "w") as f:
                json.dump({"signal": signal}, f)
    """)
        % counter_path
    )

    sidecar = enforced / "run_test.bth.toml"
    sidecar.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [outcomes.pass]
        condition = "signal >= 5"
        decision = "good"
        reasoning = "strong signal"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        signal = "float"
        [differential]
        knob = "sidechain_conditioning"
        off = "0.0"
        on = "1.0"
        expect = "differs"
        metric = "signal"
        min_effect = 0.05
    """)
    )

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )

    assert exit_code == 1
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "invalid_measurement"
    assert runs[0].differential_status == "invalid_measurement"
    invocations = counter_path.read_text().splitlines()
    assert invocations == ["off", "on"], "main run must never execute when an arm crashes"


def test_run_with_nonexistent_campaign_fails_fast(tmp_catalog: Path, tmp_path: Path):
    """--campaign with a warm catalog but no matching campaign must fail before running (regression: debt #491)."""
    from bathos.compact import compact

    init_catalog(tmp_catalog)
    compact(tmp_catalog)  # warm DB now exists, but has zero campaigns
    marker = tmp_path / "marker.txt"

    exit_code = run_script(
        argv=[sys.executable, "-c", f"open(r'{marker}', 'w').write('ran')"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        campaign_id="deadbeef",
    )

    assert exit_code == 1
    assert not marker.exists(), "subprocess must not run when --campaign cannot be resolved"
    assert read_runs(tmp_catalog) == []


def test_find_script_path_bare_python(tmp_path: Path):
    """Debt #1946 regression: `python script.py` finds the script."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    assert _find_script_path(["python", "script.py"], tmp_path) == script.resolve()


def test_find_script_path_uv_run_python(tmp_path: Path):
    """`uv run python script.py` finds the script (bare passthrough case)."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    assert _find_script_path(["uv", "run", "python", "script.py"], tmp_path) == script.resolve()


def test_find_script_path_uv_run_single_token_opt_equals_value(tmp_path: Path):
    """Debt #1946: a single `--opt=value` token must not shift subsequent-token pairing.

    `uv run --prerelease=allow python script.py` is one real invocation shape this
    debt names explicitly.
    """
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["uv", "run", "--prerelease=allow", "python", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_uv_run_opt_equals_value_no_python_token(tmp_path: Path):
    """`uv run --python=3.12 script.py` -- no literal 'python' token in argv at all."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["uv", "run", "--python=3.12", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_uv_run_multiple_opt_equals_value_flags(tmp_path: Path):
    """Several `--opt=value` tokens in a row must each advance by exactly one."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["uv", "run", "--extra=foo", "--extra=bar", "python", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_uv_run_valueless_long_flag(tmp_path: Path):
    """`uv run --no-sync python3 script.py` -- a valueless long flag token."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["uv", "run", "--no-sync", "python3", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_python_dash_m_space_separated(tmp_path: Path):
    """Debt #1946 regression: `-m module` (2-token flag) must advance by exactly 2,
    not 3 -- the old code's fallthrough `i += 1` after `i += 2` skipped the script
    token entirely and returned None.
    """
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["python3", "-m", "pytest", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_python_dash_w_space_separated(tmp_path: Path):
    """`-W ignore script.py` -- another 2-token flag; must not skip past the script."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["python3", "-W", "ignore", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_python_dash_w_single_token(tmp_path: Path):
    """`-Wignore` (single combined token, not `-W` + `ignore`) advances by 1."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    argv = ["python3", "-Wignore", "script.py"]
    assert _find_script_path(argv, tmp_path) == script.resolve()


def test_find_script_path_dash_c_returns_none(tmp_path: Path):
    """`python -c "..."` has no script file -- must return None, not misdetect."""
    from bathos.runner import _find_script_path

    assert _find_script_path(["python", "-c", "pass"], tmp_path) is None


def test_find_script_path_first_arg_is_script(tmp_path: Path):
    """A bare script path as argv[0] (no interpreter token) is detected directly."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("pass\n")
    assert _find_script_path(["script.py"], tmp_path) == script.resolve()


def test_find_script_path_empty_argv():
    from bathos.runner import _find_script_path

    assert _find_script_path([], Path(".")) is None


@pytest.mark.parametrize(
    "prefix",
    [
        ["uv", "run", "--with", "numpy", "python"],
        ["uv", "run", "--project", ".", "python3"],
        ["uv", "run", "--python", "3.12"],
        ["uv", "run", "--with", "numpy", "--no-sync", "python3"],
        ["python3", "-X", "dev"],
    ],
)
def test_find_script_path_space_separated_option_values(tmp_path, prefix):
    """Debt #1946 follow-up: an option whose value is the next token must skip both
    tokens, or the value (e.g. `numpy`) is mistaken for the script."""
    from bathos.runner import _find_script_path

    script = tmp_path / "script.py"
    script.write_text("print(1)\n")
    assert _find_script_path([*prefix, "script.py"], tmp_path) == script.resolve()


# --- AC-25: run.started / run.finished / run.outputs_hashed write sites ---------


def _read_jsonl_dir(log_dir: Path) -> list[dict]:
    lines = []
    if not log_dir.exists():
        return lines
    for f in sorted(log_dir.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                lines.append(json.loads(line))
    return lines


def test_flag_off_run_records_only_legacy_parquet(tmp_catalog: Path, tmp_path: Path):
    """AC-25 flag-off half: with the flag off, run_script performs only the
    legacy parquet write -- no .bth/log/ lines anywhere."""
    from bathos.runlog.writer import reset_writers_for_test

    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].status == "completed"

    unaffiliated_log = Path.home() / ".bth" / "log" / "unaffiliated"
    assert not unaffiliated_log.exists()
    reset_writers_for_test()


def test_flag_on_run_emits_started_and_finished_events_only(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    """AC-25 flag-on half: with the flag on, run_script emits run.started,
    run.outputs_hashed and run.finished and performs NO legacy write (no
    cool-tier parquet fragment for this run)."""
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    init_catalog(tmp_catalog)
    # debt #3201: a slug-bearing run must bind to a project; a bare cwd now fails loudly.
    (tmp_path / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{tmp_path}"\n')

    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0

    # No legacy parquet fragment: the cool tier is untouched.
    assert read_runs(tmp_catalog) == []

    lines = _read_jsonl_dir(tmp_path / ".bth" / "log")
    kinds = [line["kind"] for line in lines]
    assert kinds.count("run.started") == 1
    assert kinds.count("run.finished") == 1
    assert kinds.count("run.outputs_hashed") == 1

    started = next(line for line in lines if line["kind"] == "run.started")
    finished = next(line for line in lines if line["kind"] == "run.finished")
    assert started["entity"] == finished["entity"]
    assert "sidecar_sha256" in started["data"]
    assert "claim_discriminates" in started["data"]
    # D4: GitState and PinResult are embedded (pin_run runs before the emit).
    assert set(started["data"]["git_state"]) == {
        "hash",
        "branch",
        "dirty",
        "dirty_content_id",
        "provenance_source",
        # cisternal>=0.1.1a8; `verification` is a bounded summary (git_state_as_dict).
        "code_verified",
        "verification",
    }
    assert "pin" in started["data"]
    # Review 3a: the full Run row, so a reaped (never-finished) run folds every column.
    for key in ("timestamp", "hostname", "git_dirty_content_id", "git_provenance_source"):
        assert key in started["data"]
    assert not isinstance(started["data"]["claim_discriminates"], list)
    assert finished["data"]["status"] == "completed"
    assert finished["data"]["exit_code"] == 0
    reset_writers_for_test()


def test_mode_not_reread_mid_run(tmp_catalog: Path, tmp_path: Path):
    """The flag is fixed once for the whole run_script call: flipping the
    on-disk cut-over marker mid-subprocess must not affect which branch
    run.finished takes."""
    from bathos.runlog.mode import cutover_marker_path
    from bathos.runlog.writer import reset_writers_for_test

    init_catalog(tmp_catalog)
    marker = cutover_marker_path(tmp_catalog)

    script = tmp_path / "flip.py"
    # The subprocess itself writes the cutover marker mid-run, simulating a
    # `bth migrate --to-log` happening while this run's own subprocess is
    # still executing.
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('{{}}')\n")

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    assert marker.exists()  # the subprocess did flip it

    # Despite the marker now existing, run.finished must have gone the SAME
    # way run.started did (flag was off for this whole unit of work): one
    # legacy parquet fragment, no event log at all.
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert not (Path.home() / ".bth" / "log" / "unaffiliated").exists()
    reset_writers_for_test()


# --- debt #2726: spawn failure must finalize the run and say so on stderr ---------------


def test_spawn_failure_finalizes_run_and_reports_stderr(tmp_catalog: Path, tmp_path: Path, capsys):
    """debt #2726: when the subprocess cannot be spawned (e.g. `uv` off PATH ->
    FileNotFoundError), the run record (already written status=running) must be finished as
    failed with exit_code 127, and a clear message printed to stderr -- not a bare `return 1`."""
    init_catalog(tmp_catalog)
    missing = str(tmp_path / "definitely-not-a-real-executable")
    exit_code = run_script(
        argv=[missing, "run", "python", "x.py"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 127
    err = capsys.readouterr().err
    assert "failed to launch" in err
    assert "definitely-not-a-real-executable" in err
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].status == "failed"
    assert runs[0].exit_code == 127
    assert runs[0].outcome == "error"
    assert "spawn_failed" in runs[0].outcome_error_reason


def test_spawn_failure_other_exception_exits_1(
    tmp_catalog: Path, tmp_path: Path, capsys, monkeypatch
):
    """debt #2726: a non-FileNotFoundError spawn failure finalizes with exit_code 1."""
    import subprocess as _sp

    def boom(*_args, **_kwargs):
        raise PermissionError("nope")

    monkeypatch.setattr(_sp, "Popen", boom)
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, "-c", "pass"],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    assert "PermissionError" in capsys.readouterr().err
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].status == "failed"
    assert runs[0].exit_code == 1


def test_spawn_failure_log_mode_emits_run_finished(tmp_catalog: Path, tmp_path: Path, monkeypatch):
    """debt #2726, flag-on path: the failed spawn goes through run.finished like a normal
    completion, so the started-but-never-finished run does not stay 'running' forever."""
    from bathos.runlog.writer import reset_writers_for_test

    monkeypatch.setenv("BTH_LOG_MODE", "1")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    init_catalog(tmp_catalog)
    # debt #3201: bind the run to a project (a bare cwd with a slug now fails loudly).
    (tmp_path / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{tmp_path}"\n')
    exit_code = run_script(
        argv=[str(tmp_path / "no-such-exe")],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 127
    lines = _read_jsonl_dir(tmp_path / ".bth" / "log")
    kinds = [line["kind"] for line in lines]
    assert kinds.count("run.started") == 1
    assert kinds.count("run.finished") == 1
    finished = next(line for line in lines if line["kind"] == "run.finished")
    assert finished["data"]["status"] == "failed"
    assert finished["data"]["exit_code"] == 127
    reset_writers_for_test()


# --- debt #2725: _find_script_path must see through command-wrapper prefixes ----------------


@pytest.mark.parametrize(
    "prefix",
    [
        ["env", "FOO=1", "uv", "run", "python"],
        ["env", "FOO=1", "BAR=2", "python"],
        ["env", "-i", "FOO=1", "python"],
        ["env", "-u", "FOO", "python"],
        ["env", "-C", "somedir", "python"],
        ["/usr/bin/env", "FOO=1", "python3"],
        ["timeout", "900", "python"],
        ["timeout", "-k", "5", "900", "python"],
        ["timeout", "--signal=INT", "--foreground", "15m", "uv", "run", "python"],
        ["timeout", "-s", "KILL", "900", "python"],
        ["nice", "-n", "5", "python"],
        ["nice", "-5", "python"],
        ["nice", "python"],
        ["taskset", "-c", "0", "python"],
        ["taskset", "-c", "0-3", "uv", "run", "python"],
        ["taskset", "0x3", "python"],
        ["stdbuf", "-oL", "-eL", "python"],
        ["stdbuf", "-o", "L", "python"],
        ["ionice", "-c", "3", "python"],
        ["ionice", "-c2", "-n", "7", "python"],
        ["numactl", "--cpunodebind=0", "--membind=0", "python"],
        ["numactl", "-N", "0", "python"],
        ["nohup", "python"],
        ["env", "A=1", "timeout", "10", "nice", "-n", "5", "uv", "run", "python"],
    ],
    ids=lambda p: " ".join(p),
)
def test_find_script_path_sees_through_wrapper_prefix(tmp_path: Path, prefix):
    """Debt #2725: wrappers in front of the interpreter used to make this return None,
    silently skipping sidecar binding, the prereg gate and outcome evaluation."""
    from bathos.runner import _find_script_path

    script = tmp_path / "x.py"
    script.write_text("pass\n")
    assert _find_script_path([*prefix, "x.py"], tmp_path) == script.resolve()


def test_find_script_path_wrapper_then_bare_script(tmp_path: Path):
    from bathos.runner import _find_script_path

    script = tmp_path / "x.py"
    script.write_text("pass\n")
    assert _find_script_path(["env", "FOO=1", "x.py"], tmp_path) == script.resolve()


@pytest.mark.parametrize(
    "argv",
    [
        ["env", "FOO=1", "pytest", "x.py"],
        ["timeout", "900"],
        ["env", "FOO=1"],
        ["nice", "-n"],
        ["env", "FOO=1", "python", "-c", "pass"],
    ],
    ids=lambda a: " ".join(a),
)
def test_find_script_path_wrapper_negative_controls(tmp_path: Path, argv):
    """Negative controls: stripping must not invent a script where there is none."""
    from bathos.runner import _find_script_path

    (tmp_path / "x.py").write_text("pass\n")
    assert _find_script_path(argv, tmp_path) is None


def test_env_wrapped_command_still_hits_enforced_dir_gate(tmp_catalog: Path, tmp_path: Path):
    """Debt #2725 / #2243: `env FOO=1 python scripts/experiments/x.py` with no sidecar must be
    refused by the pre-registration gate exactly as the unwrapped command is -- before the
    fix it silently ran ungated."""
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    marker = tmp_path / "ran.marker"
    script = enforced / "x.py"
    script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('1')\n")
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=["env", "FOO=1", sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 1
    assert not marker.exists(), "gate must refuse before the subprocess runs"


def test_unbound_script_in_enforced_dir_warns_on_stderr(tmp_catalog: Path, tmp_path: Path, capsys):
    """Debt #2725: when a .py file in a sidecar-enforced dir appears in argv but no script
    could be bound (unrecognised launcher), say so on stderr instead of silently skipping
    sidecar binding / the gate / outcome evaluation."""
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "x.py"
    script.write_text("pass\n")
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=["sh", "-c", 'exec "$0" "$@"', "true", str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "could not determine which script" in err
    assert str(script) in err


def test_unbound_script_outside_enforced_dir_does_not_warn(
    tmp_catalog: Path, tmp_path: Path, capsys
):
    """Negative control: a non-enforced .py token (e.g. `pytest tests/x.py`) stays quiet."""
    scratch = tmp_path / "scripts" / "scratch"
    scratch.mkdir(parents=True)
    (scratch / "x.py").write_text("pass\n")
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=["sh", "-c", "true", str(scratch / "x.py")],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    assert "could not determine which script" not in capsys.readouterr().err


# --- debt #2343 / #2241 / #2244: a silent 'unknown' / 'error' outcome must warn on stderr ---


_OUTCOME_SIDECAR = """
[experiment]
hypothesis = "test hypothesis"
[outcomes.pass]
condition = "temp_std < 5"
decision = "good"
reasoning = "stable temperature"
[outcomes.fallback]
condition = "temp_std >= 5"
decision = "review"
reasoning = "unstable"
is_residual = true
[result_schema]
temp_std = "float"
"""


def _outcome_fixture(
    tmp_path: Path,
    body: str,
    sidecar_text: str = _OUTCOME_SIDECAR,
    subdir: str = "experiments",
) -> Path:
    enforced = tmp_path / "scripts" / subdir
    enforced.mkdir(parents=True)
    script = enforced / "run_test.py"
    script.write_text(body)
    (enforced / "run_test.bth.toml").write_text(sidecar_text)
    return script


def test_missing_result_file_warns_on_stderr_without_changing_exit_code(
    tmp_catalog: Path, tmp_path: Path, capsys
):
    """#2343: sidecar declares [outcomes], the script wrote no result anywhere -> outcome
    'unknown' and exit 0. Must print a one-line stderr WARNING naming the outcome and the
    flag that fixes it; the exit code is NOT changed."""
    script = _outcome_fixture(tmp_path, "pass\n")
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    assert read_runs(tmp_catalog)[0].outcome == "unknown"
    err = capsys.readouterr().err
    warning_lines = [ln for ln in err.splitlines() if "outcome 'unknown'" in ln]
    assert len(warning_lines) == 1
    assert warning_lines[0].startswith("WARNING")
    assert "--output-paths" in warning_lines[0]
    assert "BTH_RESULTS_PATH" in warning_lines[0]


def test_outcome_error_warns_on_stderr_with_reason(tmp_catalog: Path, tmp_path: Path, capsys):
    """#2241: a malformed outcome condition yields outcome='error' with a reason but exit 0 and
    no stderr signal. Must print a WARNING carrying the reason; exit code unchanged."""
    bad = _OUTCOME_SIDECAR.replace("temp_std < 5", "no_such_column < 5")
    script = _outcome_fixture(
        tmp_path,
        "import os, json\n"
        'json.dump({"temp_std": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
        sidecar_text=bad,
        # Outside the enforced dirs: inside them the pre-run gate already rejects a condition
        # that does not parse, so the runtime 'error' outcome is only reachable here.
        subdir="scratch",
    )
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    run = read_runs(tmp_catalog)[0]
    assert run.outcome == "error"
    err = capsys.readouterr().err
    warning_lines = [ln for ln in err.splitlines() if "outcome 'error'" in ln]
    assert len(warning_lines) == 1
    assert warning_lines[0].startswith("WARNING")
    assert "no_such_column" in warning_lines[0]


def test_multiple_out_json_warns_listing_candidates_and_still_does_not_guess(
    tmp_catalog: Path, tmp_path: Path, capsys
):
    """#2244: with several .json --out files the refusal-to-guess stays, but the resulting
    'unknown' must name the candidate files in a stderr WARNING."""
    out_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    script = _outcome_fixture(
        tmp_path,
        "import json\n"
        f'json.dump({{"temp_std": 1.0}}, open(r"{out_a}", "w"))\n'
        f'json.dump({{"other": 1}}, open(r"{out_b}", "w"))\n',
    )
    init_catalog(tmp_catalog)
    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[str(out_a), str(out_b)],
        tags=[],
        cwd=tmp_path,
    )
    assert exit_code == 0
    assert read_runs(tmp_catalog)[0].outcome == "unknown"  # still refuses to guess
    err = capsys.readouterr().err
    warning_lines = [ln for ln in err.splitlines() if "outcome 'unknown'" in ln]
    assert len(warning_lines) == 1
    assert str(out_a) in warning_lines[0] and str(out_b) in warning_lines[0]
    assert "--output-paths" in warning_lines[0]


def test_resolved_outcome_and_no_sidecar_do_not_warn(tmp_catalog: Path, tmp_path: Path, capsys):
    """Negative controls: a run whose outcome resolves ('pass'), and a run with no sidecar,
    print no outcome WARNING."""
    script = _outcome_fixture(
        tmp_path,
        "import os, json\n"
        'json.dump({"temp_std": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
    )
    init_catalog(tmp_catalog)
    assert (
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=tmp_path,
        )
        == 0
    )
    assert read_runs(tmp_catalog)[0].outcome == "pass"
    assert "WARNING: outcome" not in capsys.readouterr().err

    assert (
        run_script(
            argv=[sys.executable, "-c", "pass"],
            project_slug="testproj",
            catalog_dir=tmp_catalog,
            output_paths=[],
            tags=[],
            cwd=tmp_path,
        )
        == 0
    )
    assert "WARNING: outcome" not in capsys.readouterr().err


def test_declared_unknown_outcome_does_not_warn(tmp_path: Path):
    """A user-declared [outcomes.unknown] branch that matched is not 'unresolved'."""
    from bathos.runner import _unresolved_outcome_warning
    from bathos.sidecar import parse_sidecar

    sc_path = tmp_path / "x.bth.toml"
    sc_path.write_text(
        _OUTCOME_SIDECAR + '[outcomes.unknown]\ncondition = "true"\ndecision = "look"\n'
    )
    sidecar = parse_sidecar(sc_path)
    assert _unresolved_outcome_warning(sidecar, "unknown", "", "results_path", []) is None
    # Control: an undeclared 'unknown' (no matching branch) still warns.
    plain = tmp_path / "y.bth.toml"
    plain.write_text(_OUTCOME_SIDECAR)
    assert _unresolved_outcome_warning(parse_sidecar(plain), "unknown", "", "results_path", [])


def test_requires_waiver_reaches_run_record(tmp_path):
    """A [requires.waiver] must survive into the catalog row's metadata (finding 2)."""
    import json
    import textwrap

    from bathos.runner import run_script

    (tmp_path / "catalog").mkdir()
    enforced = tmp_path / "scripts" / "experiments"
    enforced.mkdir(parents=True)
    script = enforced / "run_nvt.py"
    script.write_text("print('hi')")
    (enforced / "run_nvt.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "test hypothesis"
        [requires]
        artifact = "missing.json"
        [requires.waiver]
        reason = "pilot run"
        [outcomes.pass]
        condition = "x == 1"
        decision = "good"
        reasoning = "expected behavior"
        [outcomes.fallback]
        condition = "1==1"
        decision = "other"
        reasoning = "catch-all"
        is_residual = true
        [result_schema]
        x = "float"
    """)
    )

    result = run_script(
        argv=[sys.executable, str(script)],
        project_slug="proj",
        catalog_dir=tmp_path / "catalog",
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert result == 0
    runs = read_runs(tmp_path / "catalog")
    assert len(runs) == 1
    assert json.loads(runs[0].metadata)["requires_waiver"] == {"reason": "pilot run"}


# --- tech_debt #3326: outcome=unknown / outcome=error must surface via advisories & run_tool ---


def test_run_tool_and_cli_surface_unknown_and_error_outcomes(tmp_catalog: Path, tmp_path: Path, monkeypatch):
    from bathos.cli_cyclopts import app
    from bathos.mcp import run_tool
    from tests._cyclopts_runner import CyclopticRunner

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")
    (tmp_path / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{tmp_path}"\n')
    init_catalog(tmp_catalog)

    # 1. Missing result -> outcome='unknown' must surface in run_tool warnings & outcome field
    script_unknown = _outcome_fixture(tmp_path, "pass\n")
    res_unknown = run_tool(
        script_path=str(script_unknown),
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
    )
    assert res_unknown["outcome"] == "unknown"
    assert any(w["code"] == "outcome_unresolved" for w in res_unknown["warnings"])

    # 2. Malformed SQL condition in non-enforced dir -> outcome='error' surfaces in run_tool + CLI JSON
    bad_sidecar = _OUTCOME_SIDECAR.replace("temp_std < 5", "no_such_col < 5")
    script_error = _outcome_fixture(
        tmp_path,
        "import os, json\n"
        'json.dump({"temp_std": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
        sidecar_text=bad_sidecar,
        subdir="scratch",
    )
    res_error = run_tool(
        script_path=str(script_error),
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
    )
    assert res_error["outcome"] == "error"
    assert "no_such_col" in res_error["outcome_error_reason"]
    assert any(w["code"] == "outcome_unresolved" for w in res_error["warnings"])

    cli = CyclopticRunner()
    cli_res = cli.invoke(app, ["run", str(script_unknown)])
    assert cli_res.exit_code == 0
    assert "outcome 'unknown'" in cli_res.output

    # 3. Negative control: intentional fail/pass keeps clean outcome and no outcome_unresolved warning
    fail_dir = tmp_path / "fail_case"
    fail_dir.mkdir()
    script_fail = _outcome_fixture(
        fail_dir,
        "import os, json\n"
        'json.dump({"temp_std": 12.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
    )
    res_fail = run_tool(
        script_path=str(script_fail),
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
    )
    assert res_fail["outcome"] == "fallback"
    assert not any(w["code"] == "outcome_unresolved" for w in res_fail["warnings"])


def test_exploratory_malformed_outcome_condition_warns_not_silent(
    tmp_catalog: Path, tmp_path: Path, capsys
):
    """#3326: exploratory sidecar with malformed [outcomes] condition must warn instead of staying silent."""
    import textwrap

    init_catalog(tmp_catalog)
    exp_sidecar = textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        stage_name = "exploration"
        [observe]
        looking_for = "x"
        [outcomes.pass]
        condition = "missing_field > 0"
        decision = "go"
        reasoning = "r"
        [outcomes.fail]
        condition = "x <= 0"
        decision = "stop"
        reasoning = "r"
        is_residual = true
        [result_schema]
        x = "float"
    """)
    script = _outcome_fixture(
        tmp_path,
        "import os, json\n"
        'json.dump({"x": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n',
        sidecar_text=exp_sidecar,
        subdir="explore",
    )
    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING:" in err
    assert "missing_field" in err


def test_bth_run_explicit_sidecar_flag_and_negative_controls(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    """#2243: `bth run --sidecar PATH` binds an explicit sidecar and evaluates outcomes;
    rejects missing sidecar or conflicting --no-sidecar."""
    from bathos.cli_cyclopts import app
    from bathos.mcp import run_tool
    from bathos.query import list_runs
    from tests._cyclopts_runner import CyclopticRunner

    init_catalog(tmp_catalog)
    repo = tmp_path / "repo"
    (repo / "scripts" / "scratch").mkdir(parents=True)
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\ncatalog_dir = "{tmp_catalog}"\n'
    )
    script = repo / "scripts" / "scratch" / "probe.py"
    script.write_text(
        "import json, os\n"
        'json.dump({"temp_std": 1.2}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n'
    )
    custom_sidecar = repo / "configs" / "custom.bth.toml"
    custom_sidecar.parent.mkdir(parents=True)
    custom_sidecar.write_text(_OUTCOME_SIDECAR)

    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")

    cli = CyclopticRunner()
    res = cli.invoke(
        app,
        ["run", "--sidecar", "configs/custom.bth.toml", "--", sys.executable, str(script)],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["outcome"] == "pass"

    runs = list_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].sidecar_mode == "declared"
    assert runs[0].sidecar_path == "configs/custom.bth.toml"
    assert runs[0].outcome == "pass"

    # Negative control 1: --sidecar + --no-sidecar conflicts
    conflict = run_tool(
        script_path=str(script),
        project_slug="testproj",
        catalog_dir=str(tmp_catalog),
        no_sidecar=True,
        sidecar=str(custom_sidecar),
    )
    assert "error" in conflict

    # Negative control 2: missing explicit --sidecar fails before running script
    marker = repo / "ran.txt"
    script_marker = repo / "scripts" / "scratch" / "marker.py"
    script_marker.write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    missing_res = cli.invoke(
        app,
        ["run", "--sidecar", "configs/does_not_exist.bth.toml", str(script_marker)],
    )
    assert missing_res.exit_code != 0
    assert not marker.exists()


def test_cluster_sbatch_wrapper_run_evaluates_sidecar_outcome_and_relative_path(
    tmp_path: Path, monkeypatch
):
    """#2243 & #2225: Simulate SLURM sbatch wrapper (no .git, BTH_WORKSPACE_ROOT set, SLURM_JOB_ID set)
    and verify outcome evaluates to 'pass' (not 'unknown') with workspace-relative sidecar_path."""
    from bathos.cli_cyclopts import app
    from bathos.query import list_runs
    from tests._cyclopts_runner import CyclopticRunner

    remote_repo = tmp_path / "remote_checkout"
    exp_dir = remote_repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    cat_dir = remote_repo / ".bth" / "catalog"
    init_catalog(cat_dir)

    (remote_repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "/laptop/path/testproj"\ncatalog_dir = "{cat_dir}"\n'
    )
    script = exp_dir / "cluster_exp.py"
    script.write_text(
        "import json, os\n"
        'json.dump({"temp_std": 2.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n'
    )
    sidecar = exp_dir / "cluster_exp.bth.toml"
    sidecar.write_text(_OUTCOME_SIDECAR)

    monkeypatch.chdir(remote_repo)
    monkeypatch.setenv("SLURM_JOB_ID", "777001")
    monkeypatch.setenv("SLURM_ARRAY_TASK_ID", "3")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(remote_repo))
    monkeypatch.setenv("BTH_PROJECT_ROOT", str(remote_repo))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")

    cli = CyclopticRunner()
    res = cli.invoke(
        app,
        ["run", "--sidecar", "scripts/experiments/cluster_exp.bth.toml", "--", sys.executable, str(script)],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["outcome"] == "pass"

    runs = list_runs(cat_dir)
    assert len(runs) == 1
    assert runs[0].outcome == "pass"
    assert runs[0].slurm_job_id == "777001"
    assert runs[0].slurm_array_task_id == "3"
    assert runs[0].sidecar_mode == "declared"
    assert runs[0].sidecar_path == "scripts/experiments/cluster_exp.bth.toml"


def test_runner_external_sidecar_keeps_absolute_path(tmp_catalog: Path, tmp_path: Path):
    """#2225: sidecar outside repo/workspace root preserves absolute sidecar_path."""
    init_catalog(tmp_catalog)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(f'[project]\nslug = "testproj"\nroot = "{repo}"\n')
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    ext_sidecar = outside_dir / "ext.bth.toml"
    ext_sidecar.write_text(_OUTCOME_SIDECAR)
    script = repo / "run_ext.py"
    script.write_text(
        "import json, os\n"
        'json.dump({"temp_std": 1.0}, open(os.environ["BTH_RESULTS_PATH"], "w"))\n'
    )

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=repo,
        sidecar_path=ext_sidecar,
    )
    assert rc == 0
    from bathos.query import list_runs

    runs = list_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].sidecar_path == str(ext_sidecar.resolve())


def test_bth_run_explicit_sidecar_wrapper_and_invalid_sidecar(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    """#2243: wrapper invocation (`python -c`) with --sidecar evaluates outcome; invalid sidecar
    and CLI --sidecar + --no-sidecar fail before executing the subprocess."""
    from bathos.cli_cyclopts import app
    from bathos.query import list_runs
    from tests._cyclopts_runner import CyclopticRunner

    init_catalog(tmp_catalog)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(
        f'[project]\nslug = "testproj"\nroot = "{repo}"\ncatalog_dir = "{tmp_catalog}"\n'
    )
    custom_sidecar = repo / "configs" / "wrapper.bth.toml"
    custom_sidecar.parent.mkdir(parents=True)
    custom_sidecar.write_text(_OUTCOME_SIDECAR)

    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_catalog))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "testproj")

    cli = CyclopticRunner()
    inline_code = (
        "import json, os; "
        'json.dump({"temp_std": 2.5}, open(os.environ["BTH_RESULTS_PATH"], "w"))'
    )
    res = cli.invoke(
        app,
        [
            "run",
            "--sidecar",
            "configs/wrapper.bth.toml",
            "--",
            sys.executable,
            "-c",
            inline_code,
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["outcome"] == "pass"

    runs = list_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].sidecar_path == "configs/wrapper.bth.toml"
    assert runs[0].outcome == "pass"

    # Negative control: invalid sidecar fails before spawning subprocess
    marker = repo / "should_not_run.txt"
    bad_sidecar = repo / "configs" / "bad.bth.toml"
    bad_sidecar.write_text("[experiment\nbroken toml\n")
    bad_res = cli.invoke(
        app,
        [
            "run",
            "--sidecar",
            "configs/bad.bth.toml",
            "--",
            sys.executable,
            "-c",
            f"open({str(marker)!r}, 'w').write('ran')",
        ],
    )
    assert bad_res.exit_code != 0
    assert not marker.exists()

    # Negative control: CLI --sidecar + --no-sidecar conflicts before spawning
    conflict_res = cli.invoke(
        app,
        [
            "run",
            "--sidecar",
            "configs/wrapper.bth.toml",
            "--no-sidecar",
            "--",
            sys.executable,
            "-c",
            f"open({str(marker)!r}, 'w').write('ran')",
        ],
    )
    assert conflict_res.exit_code != 0
    assert not marker.exists()


def test_structured_numeric_outcome_values_and_run_label_emission(
    tmp_catalog: Path, tmp_path: Path, monkeypatch
):
    """#2218 & #2220: emit structured numeric outcome values & run_label without breaking metadata/BTH_RESULTS_PATH."""
    from bathos import runner as runner_mod

    init_catalog(tmp_catalog)
    exp = tmp_path / "scripts" / "experiments"
    exp.mkdir(parents=True)
    script = exp / "ctx_2k.py"
    script.write_text(
        "import json, math, os\n"
        'payload = {"temp_std": 2.25, "n_steps": 100, "converged": True, '
        '"bad_nan": float("nan"), "metrics": {"loss": 0.125}, "note": "ok"}\n'
        'with open(os.environ["BTH_RESULTS_PATH"], "w") as f:\n'
        "    f.write(json.dumps(payload))\n"
    )
    (exp / "ctx_2k.bth.toml").write_text(_OUTCOME_SIDECAR)

    captured_events: list[tuple[str, dict]] = []
    orig_event = runner_mod.event
    monkeypatch.setattr(
        runner_mod,
        "event",
        lambda name, **kw: (captured_events.append((name, kw)), orig_event(name, **kw))[1],
    )
    monkeypatch.setenv("BTH_RUN_LABEL", "ctx_2k")

    rc = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert rc == 0

    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].outcome == "pass"

    meta = json.loads(runs[0].metadata)
    # Original BTH_RESULTS_PATH keys preserved untouched
    assert meta["temp_std"] == 2.25
    assert meta["n_steps"] == 100
    assert meta["converged"] is True
    assert meta["note"] == "ok"
    assert meta["run_label"] == "ctx_2k"

    # Structured numeric outcome values exclude booleans and NaN, flatten nested numerics
    ov = meta["outcome_values"]
    assert ov["outcome"] == "pass"
    assert ov["values"] == {"temp_std": 2.25, "n_steps": 100, "metrics.loss": 0.125}
    assert "converged" not in ov["values"]
    assert "bad_nan" not in ov["values"]

    eval_events = [kw for name, kw in captured_events if name == "run.outcome_evaluated"]
    assert len(eval_events) == 1
    assert eval_events[0]["outcome"] == "pass"
    assert eval_events[0]["outcome_values"] == {"temp_std": 2.25, "n_steps": 100, "metrics.loss": 0.125}

    # Negative control: script emitting no result JSON (and no BTH_RUN_LABEL) adds no outcome_values/run_label
    # (only the unconditional #6928 bathos identity stamp is present)
    monkeypatch.delenv("BTH_RUN_LABEL", raising=False)
    silent_script = tmp_path / "silent.py"
    silent_script.write_text("print('hi')\n")
    rc2 = run_script(
        argv=[sys.executable, str(silent_script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )
    assert rc2 == 0
    silent_run = [r for r in read_runs(tmp_catalog) if r.id != runs[0].id][0]
    assert set(json.loads(silent_run.metadata)) == {"bathos"}


def test_keyboard_interrupt_during_popen_finalizes_killed_and_cleans_shim(
    tmp_catalog: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """#3789: KeyboardInterrupt raised inside subprocess.Popen must not UnboundLocalError on proc,
    must finalize the run as killed (exit_code=130), and must still run exit-shim cleanup."""
    import subprocess as _sp

    import bathos.parity.exit_shim as exit_shim

    init_catalog(tmp_catalog)
    parity_store = tmp_path / "parity"
    parity_store.mkdir()
    monkeypatch.setenv("BTH_PARITY_STORE", str(parity_store))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    script = tmp_path / "target.py"
    script.write_text("print('hi')\n", encoding="utf-8")

    prepared_dirs: list[Path | None] = []
    finished_dirs: list[Path | None] = []
    real_prepare = exit_shim.prepare_shim
    real_finish = exit_shim.finish_shim
    real_popen = _sp.Popen

    def spy_prepare(results_temp_dir: Path, run_id: str, env: dict[str, str]):
        shim_dir, status = real_prepare(results_temp_dir, run_id, env)
        prepared_dirs.append(shim_dir)
        return shim_dir, status

    def spy_finish(shim_dir: Path | None, **kwargs):
        finished_dirs.append(shim_dir)
        return real_finish(shim_dir, **kwargs)

    def interrupt_popen(argv, *args, **kwargs):
        if argv and any(str(script) in str(arg) for arg in argv):
            raise KeyboardInterrupt
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(exit_shim, "prepare_shim", spy_prepare)
    monkeypatch.setattr(exit_shim, "finish_shim", spy_finish)
    monkeypatch.setattr(_sp, "Popen", interrupt_popen)

    exit_code = run_script(
        argv=[sys.executable, str(script)],
        project_slug="testproj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        no_sidecar=True,
    )

    assert exit_code == 130
    runs = read_runs(tmp_catalog)
    assert len(runs) == 1
    assert runs[0].status == "killed"
    assert runs[0].exit_code == 130
    assert len(prepared_dirs) == 1 and prepared_dirs[0] is not None
    assert finished_dirs == prepared_dirs
    assert not prepared_dirs[0].exists()


def test_runner_persists_parity_regime_and_resists_spoof_and_nondict_output(
    tmp_path: Path,
    tmp_catalog: Path,
) -> None:
    from bathos.runner import extract_numeric_outcome_values

    init_catalog(tmp_catalog)
    project_dir = tmp_path / "proj"
    scripts_dir = project_dir / "scripts" / "experiments"
    scripts_dir.mkdir(parents=True)
    (project_dir / ".bth.toml").write_text('[project]\nslug = "proj"\n')

    script_path = scripts_dir / "run_eval.py"
    # Emit a JSON list (non-dict) AND test spoof resistance in another run below.
    script_path.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        "    json.dump([1, 2, 3], f)\n"
    )
    sidecar_path = scripts_dir / "run_eval.bth.toml"
    sidecar_path.write_text(
        """
[experiment]
hypothesis = "test parity regime persistence"

[outcomes.pass]
condition = "x >= 0"
decision = "accept"
reasoning = "within threshold"

[outcomes.fallback]
condition = "1 == 1"
decision = "fallback"
reasoning = "catch-all"
is_residual = true

[result_schema]
x = "float"

[parity.regime]
multichain = true
scored_scope = "designable_only"
temperature = 0.2
"""
    )

    rc = run_script(
        argv=[sys.executable, str(script_path)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=project_dir,
    )
    assert rc == 0

    # Also run with spoofed parity_regime in dict output: sidecar parity_regime must win.
    script_path.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        '    json.dump({"x": 1.0, "parity_regime": {"multichain": False, "scored_scope": "all"}}, f)\n'
    )
    rc2 = run_script(
        argv=[sys.executable, str(script_path)],
        project_slug="proj",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=project_dir,
    )
    assert rc2 == 0

    runs = sorted(read_runs(tmp_catalog), key=lambda r: r.timestamp)
    assert len(runs) == 2
    for run in runs:
        meta = json.loads(run.metadata)
        assert meta["parity_regime"] == {
            "multichain": True,
            "scored_scope": "designable_only",
            "temperature": 0.2,
        }

    # Internal metadata key parity_regime must not leak as a numeric outcome column.
    extracted = extract_numeric_outcome_values({"x": 1.0, "parity_regime": {"temperature": 0.2}})
    assert extracted == {"x": 1.0}


def test_runner_parity_regime_preflight_confirmatory_vs_exploratory(
    tmp_path: Path,
    tmp_catalog: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    init_catalog(tmp_catalog)
    project_dir = tmp_path / "proj_preflight"
    scripts_dir = project_dir / "scripts" / "experiments"
    scripts_dir.mkdir(parents=True)
    (project_dir / ".bth.toml").write_text('[project]\nslug = "proj_preflight"\n')

    script_path = scripts_dir / "check_regime.py"
    script_path.write_text(
        "import json, os\n"
        "with open(os.environ['BTH_RESULTS_PATH'], 'w') as f:\n"
        '    json.dump({"x": 1.0}, f)\n'
    )
    sidecar_path = scripts_dir / "check_regime.bth.toml"
    sidecar_path.write_text(
        """
[experiment]
hypothesis = "confirmatory blocks invalid parity.regime"
stage_name = "production"

[outcomes.pass]
condition = "x > 0"
decision = "keep"
reasoning = "expected"
source = "provisional:test"

[outcomes.fallback]
condition = "1 == 1"
decision = "fallback"
reasoning = "catch-all"
is_residual = true
source = "provisional:catchall"

[result_schema]
x = "float"

[parity.regime]
scored_scope = "bad_scope"
"""
    )

    rc_conf = run_script(
        argv=[sys.executable, str(script_path)],
        project_slug="proj_preflight",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=project_dir,
    )
    assert rc_conf != 0
    assert read_runs(tmp_catalog) == []

    # Exploratory should warn and proceed.
    sidecar_path.write_text(
        """
[experiment]
hypothesis = "exploratory warns on invalid parity.regime"
stage_name = "exploration"

[observe]
looking_for = "parity regime warnings"
outputs = ["x"]

[outcomes.pass]
condition = "x > 0"
decision = "keep"
reasoning = "expected"
source = "provisional:test"

[outcomes.fallback]
condition = "1 == 1"
decision = "fallback"
reasoning = "catch-all"
is_residual = true
source = "provisional:catchall"

[result_schema]
x = "float"

[parity.regime]
scored_scope = "bad_scope"
"""
    )
    capsys.readouterr()
    rc_expl = run_script(
        argv=[sys.executable, str(script_path)],
        project_slug="proj_preflight",
        catalog_dir=tmp_catalog,
        output_paths=[],
        tags=[],
        cwd=project_dir,
    )
    assert rc_expl == 0
    captured = capsys.readouterr()
    assert "parity.regime" in captured.err or "scored_scope" in captured.err
    assert len(read_runs(tmp_catalog)) == 1

