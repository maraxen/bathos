from pathlib import Path

from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _make_script(base: Path, subdir: str, name: str) -> Path:
    d = base / "scripts" / subdir
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("# script")
    return p


def _make_sidecar(script: Path) -> Path:
    s = script.with_suffix(".bth.toml")
    s.write_text("[experiment]\nhypothesis='h'\n[result_schema]\n")
    return s


def test_clean_project_returns_no_issues(tmp_path):
    from bathos.linter import lint_project

    s = _make_script(tmp_path, "experiments", "run_nvt.py")
    _make_sidecar(s)
    issues = lint_project(tmp_path)
    assert issues == []


def test_bad_name_in_experiments(tmp_path):
    from bathos.linter import lint_project

    s = _make_script(tmp_path, "experiments", "RunNVT.py")
    _make_sidecar(s)
    issues = lint_project(tmp_path)
    assert any(i.issue == "naming" for i in issues)
    assert any("RunNVT.py" in str(i.path) for i in issues)


def test_missing_sidecar_is_error(tmp_path):
    from bathos.linter import lint_project

    _make_script(tmp_path, "experiments", "run_nvt.py")
    issues = lint_project(tmp_path)
    assert any(i.issue == "missing_sidecar" for i in issues)


def test_validation_missing_sidecar_is_warning(tmp_path):
    from bathos.linter import IssueSeverity, lint_project

    _make_script(tmp_path, "validation", "check_energy.py")
    issues = lint_project(tmp_path)
    sidecar_issues = [i for i in issues if i.issue == "missing_sidecar"]
    assert all(i.severity == IssueSeverity.WARNING for i in sidecar_issues)


def test_debug_yymmdd_pattern(tmp_path):
    from bathos.linter import lint_project

    _make_script(tmp_path, "debug", "260519_nan_forces.py")
    issues = lint_project(tmp_path)
    assert issues == []


def test_debug_bad_name(tmp_path):
    from bathos.linter import lint_project

    _make_script(tmp_path, "debug", "nan_forces.py")
    issues = lint_project(tmp_path)
    assert any(i.issue == "naming" for i in issues)


def test_slurm_pattern(tmp_path):
    from bathos.linter import lint_project

    _make_script(tmp_path, "slurm", "run_md.slurm")
    issues = lint_project(tmp_path)
    assert issues == []


def test_slurm_bad_extension(tmp_path):
    from bathos.linter import lint_project

    _make_script(tmp_path, "slurm", "run_md.sh")
    issues = lint_project(tmp_path)
    assert any(i.issue == "naming" for i in issues)


def test_missing_scripts_dir_returns_empty(tmp_path):
    from bathos.linter import lint_project

    issues = lint_project(tmp_path)
    assert issues == []


def test_lint_project_ignores_run_lock_file(tmp_path):
    """Run-lock files (`_write_manifest` in runner.py, name pattern
    "<script_stem>.bth.<run_id>.bth.lock.toml") must not be flagged as a
    mis-extensioned script -- they're a bathos-generated artifact, not user code."""
    from bathos.linter import lint_project

    s = _make_script(tmp_path, "experiments", "run_nvt.py")
    _make_sidecar(s)
    lock_file = s.parent / "run_nvt.bth.deadbeef-0000-0000-0000-000000000000.bth.lock.toml"
    lock_file.write_text("[manifest]\nrun_id = 'deadbeef'\n")

    issues = lint_project(tmp_path)
    assert not any("lock.toml" in str(i.path) for i in issues)


def test_cli_lint_exits_0_clean(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Isolate from user's real catalog to prevent warm-tier warnings leaking in
    catalog_dir = tmp_path / ".bth" / "catalog"
    catalog_dir.mkdir(parents=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
    s = _make_script(tmp_path, "experiments", "run_nvt.py")
    _make_sidecar(s)
    from bathos.cli_cyclopts import app

    result = runner.invoke(app, ["lint"])
    assert result.exit_code == 0
    assert "No issues" in result.output


def test_cli_lint_exits_1_with_issues(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _make_script(tmp_path, "experiments", "RunNVT.py")
    from bathos.cli_cyclopts import app

    result = runner.invoke(app, ["lint"])
    assert result.exit_code == 1
    assert "error" in result.output.lower() or "issue" in result.output.lower()


def test_cli_lint_exits_0_with_canonical_warnings(tmp_path, monkeypatch):
    """Advisory lint warns on non-canonical stage_name but always exits 0."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    monkeypatch.chdir(tmp_path)
    # Create catalog with advisory issue (non-canonical stage_name)
    catalog_dir = tmp_path / ".bth" / "catalog"
    catalog_dir.mkdir(parents=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))

    init_catalog(catalog_dir)

    # Create a run with non-canonical stage_name
    r = Run(
        project_slug="test",
        command="python test.py",
        argv=["python", "test.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.now(UTC),
        status="completed",
        exit_code=0,
        outcome="pass",
        stage_name="custom-stage",  # Non-canonical but valid format
    )
    write_run(r, catalog_dir)

    # Compact to create the bathos.db warm catalog
    compact(catalog_dir)

    # Also create a script to avoid naming issues
    s = _make_script(tmp_path, "experiments", "run_test.py")
    _make_sidecar(s)

    from bathos.cli_cyclopts import app

    result = runner.invoke(app, ["lint"])
    # Must exit 0 (advisory, never blocks)
    assert result.exit_code == 0
    # Must contain warning about canonical stage
    assert "warning" in result.output.lower() or "non_canonical_stage_name" in result.output.lower()


def test_check_residual_rates_detects_high_rate(tmp_path):
    """Test that check_residual_rates detects high residual rates in uncampaigned runs."""
    from datetime import UTC, datetime

    import duckdb

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import check_residual_rates
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create runs where some are residual
    base_time = datetime.now(UTC)
    for i in range(10):
        r = Run(
            project_slug="test",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time + __import__("datetime").timedelta(seconds=i),
            status="completed",
            exit_code=0,
            outcome="pass",
            outcome_is_residual=i < 2,  # 2/10 = 20% residual
        )
        write_run(r, catalog_dir)

    compact(catalog_dir)

    # Manually set outcome in warm DB to test the check
    db_path = catalog_dir / "bathos.db"
    db = duckdb.connect(str(db_path))
    db.execute("UPDATE runs SET outcome = 'pass' WHERE outcome IS NULL OR outcome = ''")
    db.close()

    issues = check_residual_rates(catalog_dir, threshold=0.10)
    assert len(issues) > 0
    assert any("high_residual_rate" in str(i.issue) for i in issues)


def test_check_bypass_trend_returns_empty_for_no_data(tmp_path):
    """Test that check_bypass_trend returns empty list for empty/missing catalog."""
    from bathos.linter import check_bypass_trend

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    issues = check_bypass_trend(catalog_dir)
    assert issues == []


def test_check_unfired_branches_detects_single_outcome(tmp_path):
    """Test that check_unfired_branches detects branches with single outcome."""
    from datetime import UTC, datetime

    import duckdb

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import check_unfired_branches
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create 6 runs with same command, same sidecar_sha256, same outcome
    base_time = datetime.now(UTC)
    for i in range(6):
        r = Run(
            project_slug="test",
            command="python test_stable.py",
            argv=["python", "test_stable.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time + __import__("datetime").timedelta(seconds=i),
            status="completed",
            exit_code=0,
            outcome="pass",
            sidecar_sha256="sha256_abc",
        )
        write_run(r, catalog_dir)

    compact(catalog_dir)

    # Manually set outcome in warm DB (compact doesn't preserve it)
    db_path = catalog_dir / "bathos.db"
    db = duckdb.connect(str(db_path))
    db.execute("UPDATE runs SET outcome = 'pass'")
    db.close()

    issues = check_unfired_branches(catalog_dir, min_runs=5)
    assert len(issues) > 0
    assert any("single_outcome_branch_fired" in str(i.issue) for i in issues)


def _write_concentration_runs(catalog_dir, campaign_id, n, outcome=""):
    """Write n runs into catalog_dir under campaign_id with the given outcome (default unvalidated).

    Each run gets a distinct script_sha256 so the per-script aggregation never collides
    across runs in this helper — tests target the per-campaign_id bucket in isolation.
    """
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4

    from bathos.catalog import write_run
    from bathos.schema import Run

    base_time = datetime.now(UTC)
    for i in range(n):
        r = Run(
            project_slug="test",
            command="python concentrated.py",
            argv=["python", "concentrated.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time + timedelta(seconds=i),
            status="completed",
            exit_code=0,
            outcome=outcome,
            campaign_id=campaign_id,
            script_sha256=f"sha_{campaign_id}_{uuid4().hex}",
        )
        write_run(r, catalog_dir)


def test_check_run_concentration_flags_over_cap(tmp_path):
    """A bucket of N+1 unvalidated runs -> one WARNING."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.linter import IssueSeverity, check_run_concentration

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    _write_concentration_runs(catalog_dir, "camp-over", n=4, outcome="")
    compact(catalog_dir)

    issues = check_run_concentration(catalog_dir, threshold=3)
    assert len(issues) == 1
    assert issues[0].issue == "run-concentration"
    assert issues[0].severity == IssueSeverity.WARNING
    assert "camp-over" in issues[0].detail
    assert "4/4" in issues[0].detail


def test_check_run_concentration_boundary_is_strict(tmp_path):
    """A bucket of exactly N unvalidated runs -> no issue (strict >)."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.linter import check_run_concentration

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    _write_concentration_runs(catalog_dir, "camp-exact", n=3, outcome="")
    compact(catalog_dir)

    issues = check_run_concentration(catalog_dir, threshold=3)
    assert issues == []


def test_check_run_concentration_all_validated_no_flag(tmp_path):
    """A bucket of N+1 runs that ALL carry a real outcome -> no issue (predicate correctness)."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.linter import check_run_concentration

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    _write_concentration_runs(catalog_dir, "camp-validated", n=4, outcome="pass")
    compact(catalog_dir)

    issues = check_run_concentration(catalog_dir, threshold=3)
    assert issues == []


def test_check_ephemeral_output_paths_detects_tmp(tmp_path):
    """Test that check_ephemeral_output_paths detects /tmp output paths in catalog."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import check_ephemeral_output_paths
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    base_time = datetime.now(UTC)
    r = Run(
        project_slug="test",
        command="python train.py",
        argv=["python", "train.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base_time,
        status="completed",
        exit_code=0,
        output_paths=["/tmp/result.json"],
    )
    write_run(r, catalog_dir)
    compact(catalog_dir)

    issues = check_ephemeral_output_paths(catalog_dir)
    assert len(issues) > 0
    assert any(i.issue == "ephemeral_output_path" for i in issues)


def test_check_ephemeral_output_paths_clean_for_persistent(tmp_path):
    """Test that check_ephemeral_output_paths passes for persistent output paths."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import check_ephemeral_output_paths
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    base_time = datetime.now(UTC)
    r = Run(
        project_slug="test",
        command="python train.py",
        argv=["python", "train.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base_time,
        status="completed",
        exit_code=0,
        output_paths=["/home/user/projects/myproject/outputs/result.json"],
    )
    write_run(r, catalog_dir)
    compact(catalog_dir)

    issues = check_ephemeral_output_paths(catalog_dir)
    assert issues == []


def test_check_canonical_stage_names_warns_non_canonical(tmp_path):
    """Test that check_canonical_stage_names warns on non-canonical stage_name values."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import IssueSeverity, check_canonical_stage_names
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create runs with various stage_name values
    base_time = datetime.now(UTC)

    # Canonical stages (should not warn)
    for stage in ["exploration", "calibration", "validation", "ablation", "production"]:
        r = Run(
            project_slug="test",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time,
            status="completed",
            exit_code=0,
            stage_name=stage,
        )
        write_run(r, catalog_dir)

    # Non-canonical stages with VALID format (should warn on canonical, not format)
    for stage in ["exploration-phase", "custom-stage", "my-stage"]:
        r = Run(
            project_slug="test",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time,
            status="completed",
            exit_code=0,
            stage_name=stage,
        )
        write_run(r, catalog_dir)

    # Invalid format stages (should warn on format violation)
    for stage in ["VALIDATION", "validation_final"]:
        r = Run(
            project_slug="test",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time,
            status="completed",
            exit_code=0,
            stage_name=stage,
        )
        write_run(r, catalog_dir)

    # NULL stage_name (should not warn)
    r = Run(
        project_slug="test",
        command="python test.py",
        argv=["python", "test.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base_time,
        status="completed",
        exit_code=0,
        stage_name=None,
    )
    write_run(r, catalog_dir)

    compact(catalog_dir)

    issues = check_canonical_stage_names(catalog_dir)
    assert len(issues) >= 5, f"Expected at least 5 warnings, got {len(issues)}"

    # Separate format violations from canonical violations
    format_issues = [i for i in issues if i.issue == "invalid_stage_name_format"]
    canonical_issues = [i for i in issues if i.issue == "non_canonical_stage_name"]

    # Should have 2 format violations (VALIDATION, validation_final)
    assert len(format_issues) == 2, f"Expected 2 format violations, got {len(format_issues)}"
    # Should have 3 canonical violations (exploration-phase, custom-stage, my-stage)
    assert len(canonical_issues) == 3, (
        f"Expected 3 canonical violations, got {len(canonical_issues)}"
    )
    assert all(i.severity == IssueSeverity.WARNING for i in issues)


def test_check_canonical_stage_names_all_advisory_passes(tmp_path):
    """Test that check_canonical_stage_names returns empty for canonical stages."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import check_canonical_stage_names
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create runs with only canonical stage_name values
    base_time = datetime.now(UTC)
    for i, stage in enumerate(
        ["exploration", "calibration", "validation", "ablation", "production"]
    ):
        r = Run(
            project_slug="test",
            command="python test.py",
            argv=["python", "test.py"],
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            timestamp=base_time + __import__("datetime").timedelta(seconds=i),
            status="completed",
            exit_code=0,
            stage_name=stage,
        )
        write_run(r, catalog_dir)

    compact(catalog_dir)

    issues = check_canonical_stage_names(catalog_dir)
    assert issues == []


def test_check_canonical_stage_names_no_catalog(tmp_path):
    """Test that check_canonical_stage_names returns empty for missing catalog."""
    from bathos.linter import check_canonical_stage_names

    catalog_dir = tmp_path / "nonexistent_catalog"
    issues = check_canonical_stage_names(catalog_dir)
    assert issues == []


def test_check_baseline_ref_exists_finds_baseline(tmp_path):
    """Test that check_baseline_ref_exists detects when baseline_ref exists in catalog."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import IssueSeverity, check_baseline_ref_exists
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create a baseline run with a known ID
    base_time = datetime.now(UTC)
    baseline_id = "abc12345-1234-1234-1234-123456789abc"
    baseline_run = Run(
        id=baseline_id,
        project_slug="test",
        command="python scripts/benchmarks/baseline.py",
        argv=["python", "scripts/benchmarks/baseline.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base_time,
        status="completed",
        exit_code=0,
        outcome="pass",
    )
    write_run(baseline_run, catalog_dir)
    compact(catalog_dir)

    # Create a benchmark sidecar with baseline_ref pointing to the baseline run
    project_root = tmp_path / "project"
    project_root.mkdir()
    scripts_dir = project_root / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    sidecar_path = scripts_dir / "test_bench.bth.toml"
    sidecar_path.write_text(f"""[benchmark]
baseline_ref = "{baseline_id}"
metric = "ns_per_day"
regression_threshold = 0.05
target = "50 ns/day"

[result_schema]
ns_per_day = "float"
""")

    issues = check_baseline_ref_exists(project_root, catalog_dir / "bathos.db")

    # Should find the baseline and emit INFO
    assert len(issues) > 0
    # Should have an issue mentioning the baseline_ref and it was found
    assert any("baseline_ref" in str(i.detail).lower() for i in issues)
    # Verify the severity is INFO (not WARNING)
    assert all(i.severity == IssueSeverity.INFO for i in issues)


def test_check_baseline_ref_exists_missing_baseline(tmp_path):
    """Test that check_baseline_ref_exists warns when baseline_ref is not found."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.linter import IssueSeverity, check_baseline_ref_exists

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)
    compact(catalog_dir)

    # Create a benchmark sidecar with non-existent baseline_ref
    project_root = tmp_path / "project"
    project_root.mkdir()
    scripts_dir = project_root / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    sidecar_path = scripts_dir / "test_bench.bth.toml"
    sidecar_path.write_text("""[benchmark]
baseline_ref = "nonexistent-id"
metric = "ns_per_day"
regression_threshold = 0.05
target = "50 ns/day"

[result_schema]
ns_per_day = "float"
""")

    issues = check_baseline_ref_exists(project_root, catalog_dir / "bathos.db")

    # Should emit a WARNING about missing baseline
    warning_issues = [i for i in issues if i.severity == IssueSeverity.WARNING]
    assert len(warning_issues) > 0
    assert any("not found" in str(i.detail).lower() for i in warning_issues)


def test_check_baseline_ref_exists_empty_baseline_ref(tmp_path):
    """Test that check_baseline_ref_exists skips empty baseline_ref."""
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.linter import check_baseline_ref_exists

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)
    compact(catalog_dir)

    # Create a benchmark sidecar with empty baseline_ref
    project_root = tmp_path / "project"
    project_root.mkdir()
    scripts_dir = project_root / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    sidecar_path = scripts_dir / "test_bench.bth.toml"
    sidecar_path.write_text("""[benchmark]
baseline_ref = ""
metric = "ns_per_day"
regression_threshold = 0.05
target = "50 ns/day"

[result_schema]
ns_per_day = "float"
""")

    issues = check_baseline_ref_exists(project_root, catalog_dir / "bathos.db")

    # Should return empty issues (empty baseline_ref is skipped)
    assert issues == []


def test_check_baseline_ref_exists_no_catalog(tmp_path):
    """Test that check_baseline_ref_exists skips silently if no warm DB."""
    from bathos.linter import check_baseline_ref_exists

    catalog_dir = tmp_path / "nonexistent_catalog"
    project_root = tmp_path / "project"
    project_root.mkdir()
    scripts_dir = project_root / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    sidecar_path = scripts_dir / "test_bench.bth.toml"
    sidecar_path.write_text("""[benchmark]
baseline_ref = "some-id"
metric = "ns_per_day"
regression_threshold = 0.05

[result_schema]
ns_per_day = "float"
""")

    issues = check_baseline_ref_exists(project_root, catalog_dir / "bathos.db")

    # Should skip silently (no DB exists)
    assert issues == []


def test_check_baseline_ref_exists_prefix_match(tmp_path):
    """Test that check_baseline_ref_exists matches short UUID prefixes."""
    from datetime import UTC, datetime

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.linter import IssueSeverity, check_baseline_ref_exists
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    init_catalog(catalog_dir)

    # Create a baseline run with a known full UUID
    base_time = datetime.now(UTC)
    baseline_id = "abc12345-1234-1234-1234-123456789abc"
    baseline_run = Run(
        id=baseline_id,
        project_slug="test",
        command="python scripts/benchmarks/baseline.py",
        argv=["python", "scripts/benchmarks/baseline.py"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        timestamp=base_time,
        status="completed",
        exit_code=0,
        outcome="pass",
    )
    write_run(baseline_run, catalog_dir)
    compact(catalog_dir)

    # Create a benchmark sidecar using only the prefix of the baseline_id
    project_root = tmp_path / "project"
    project_root.mkdir()
    scripts_dir = project_root / "scripts" / "benchmarks"
    scripts_dir.mkdir(parents=True)
    sidecar_path = scripts_dir / "test_bench.bth.toml"
    sidecar_path.write_text("""[benchmark]
baseline_ref = "abc123"
metric = "ns_per_day"
regression_threshold = 0.05
target = "50 ns/day"

[result_schema]
ns_per_day = "float"
""")

    issues = check_baseline_ref_exists(project_root, catalog_dir / "bathos.db")

    # Should find the baseline by prefix match and emit INFO
    assert len(issues) == 1
    assert issues[0].severity == IssueSeverity.INFO
    assert issues[0].issue == "baseline_ref_ok"


def test_check_novel_or_reproduces_declared_passes_exploration(tmp_path):
    """AC-7: exploration stage experiments are not checked."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "exploration"
novel = false

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    assert all(i.issue != "NOVEL_OR_REPRODUCES_REQUIRED" for i in issues)


def test_check_novel_or_reproduces_declared_validation_requires_reproduction(tmp_path):
    """AC-7: validation stage experiments must declare [reproduction] or novel=true."""
    from bathos.linter import IssueSeverity, check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = false

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 1
    assert novel_issues[0].severity == IssueSeverity.ERROR


def test_check_novel_or_reproduces_declared_passes_with_novel_true(tmp_path):
    """AC-7: validation stage with novel=true passes."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = true

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 0


def test_check_novel_or_reproduces_declared_passes_with_reproduction_paper(tmp_path):
    """AC-7: validation stage with [reproduction].reproduces_paper passes."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = false

[reproduction]
reproduces_paper = "10.1234/example"

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 0


def test_check_novel_or_reproduces_declared_passes_with_reproduction_run(tmp_path):
    """AC-7: validation stage with [reproduction].reproduces_run passes."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = false

[reproduction]
reproduces_run = "12345678-1234-1234-1234-123456789012"

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 0


def test_check_novel_or_reproduces_declared_production_requires_reproduction(tmp_path):
    """AC-7: production stage experiments must declare [reproduction] or novel=true."""
    from bathos.linter import IssueSeverity, check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "production"
novel = false

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 1
    assert novel_issues[0].severity == IssueSeverity.ERROR


def test_check_novel_or_reproduces_declared_ignores_benchmarks(tmp_path):
    """AC-7: benchmark sidecars are not checked (only experiments)."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "bench_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[benchmark]
baseline_ref = "12345678"
metric = "ns_per_day"
target = "50 ns/day"

[result_schema]
ns_per_day = "float"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 0


def test_check_novel_or_reproduces_declared_ignores_validation_scripts(tmp_path):
    """AC-7: validation/ dir scripts (SidecarKind.VALIDATION) are not checked (only EXPERIMENT)."""
    from bathos.linter import check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "validation", "check_energy.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[validation]
property = "energy conservation"
reference = "+-1 kcal/mol"
tolerance = "1"

[result_schema]
energy_error = "float"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 0


def test_check_novel_or_reproduces_declared_fails_empty_reproduction_block(tmp_path):
    """AC-7: validation stage with empty string fields in [reproduction] block fails.

    Tests the case where a [reproduction] block is present but both reproduces_paper
    and reproduces_run are empty strings (falsy). This must still trigger
    NOVEL_OR_REPRODUCES_REQUIRED since empty strings are not valid declarations.
    """
    from bathos.linter import IssueSeverity, check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = false

[reproduction]
reproduces_paper = ""
reproduces_run = ""

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 1, f"Expected 1 issue, got {len(novel_issues)}: {novel_issues}"
    assert novel_issues[0].severity == IssueSeverity.ERROR


def test_check_novel_or_reproduces_declared_fails_completely_empty_reproduction_block(tmp_path):
    """AC-7: validation stage with completely empty [reproduction] block fails.

    Tests the case where a [reproduction] block exists but has no keys at all.
    This covers the falsy-dict path where sidecar.reproduction exists but all
    its fields are empty/default, making the has_reproduction check fail.
    """
    from bathos.linter import IssueSeverity, check_novel_or_reproduces_declared

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"
stage_name = "validation"
novel = false

[reproduction]

[result_schema]
x = "float"

[outcomes.pass]
condition = "x > 0"
decision = "good"
""")

    issues = check_novel_or_reproduces_declared(tmp_path)
    novel_issues = [i for i in issues if i.issue == "NOVEL_OR_REPRODUCES_REQUIRED"]
    assert len(novel_issues) == 1, f"Expected 1 issue, got {len(novel_issues)}: {novel_issues}"
    assert novel_issues[0].severity == IssueSeverity.ERROR


def test_check_positive_control_missing_null_capable_no_control_warns(tmp_path):
    """debt #1071: fail/is_residual outcome with no [differential]/[controls] -> WARNING."""
    from bathos.linter import IssueSeverity, check_positive_control_missing

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"

[result_schema]
signal = "float"

[outcomes.pass]
condition = "signal > 0"
decision = "good"
reasoning = "positive"

[outcomes.fail]
condition = "signal <= 0"
decision = "bad"
reasoning = "non-positive"
is_residual = true
""")

    issues = check_positive_control_missing(tmp_path)
    pc_issues = [i for i in issues if i.issue == "POSITIVE_CONTROL_MISSING"]
    assert len(pc_issues) == 1
    assert pc_issues[0].severity == IssueSeverity.WARNING


def test_check_positive_control_missing_with_differential_block_passes(tmp_path):
    """A [differential] block satisfies the positive-control requirement."""
    from bathos.linter import check_positive_control_missing

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"

[result_schema]
signal = "float"

[outcomes.fail]
condition = "signal <= 0"
decision = "bad"
reasoning = "non-positive"
is_residual = true

[differential]
knob = "some_knob"
off = "0.0"
on = "1.0"
metric = "signal"
min_effect = 0.05
""")

    issues = check_positive_control_missing(tmp_path)
    assert all(i.issue != "POSITIVE_CONTROL_MISSING" for i in issues)


def test_check_positive_control_missing_with_controls_positive_outcome_passes(tmp_path):
    """A [controls].positive_outcome declaration satisfies the requirement."""
    from bathos.linter import check_positive_control_missing

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"

[result_schema]
signal = "float"

[outcomes.ctrl_pass]
condition = "signal > 0"
decision = "good"
reasoning = "positive"

[outcomes.fail]
condition = "signal <= 0"
decision = "bad"
reasoning = "non-positive"
is_residual = true

[controls]
positive_outcome = ["ctrl_pass"]
""")

    issues = check_positive_control_missing(tmp_path)
    assert all(i.issue != "POSITIVE_CONTROL_MISSING" for i in issues)


def test_check_positive_control_missing_no_null_capable_outcome_passes(tmp_path):
    """No fail/is_residual outcome at all -> rule doesn't apply."""
    from bathos.linter import check_positive_control_missing

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "test"

[result_schema]
signal = "float"

[outcomes.pass]
condition = "signal > 0"
decision = "good"
reasoning = "positive"
""")

    issues = check_positive_control_missing(tmp_path)
    assert all(i.issue != "POSITIVE_CONTROL_MISSING" for i in issues)


def test_check_positive_control_missing_ignores_benchmarks(tmp_path):
    """Only EXPERIMENT-kind sidecars are checked."""
    from bathos.linter import check_positive_control_missing

    s = _make_script(tmp_path, "experiments", "run_bench.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[benchmark]
baseline_ref = "v1.0"
metric = "latency_ms"
regression_threshold = 10.0
regression_threshold_basis = "arbitrary"
target = "some_function"

[result_schema]
latency_ms = "float"
""")

    issues = check_positive_control_missing(tmp_path)
    assert all(i.issue != "POSITIVE_CONTROL_MISSING" for i in issues)


def test_check_todo_strings_in_scaffold_hypothesis_todo(tmp_path):
    """Tier-2: Warn when hypothesis contains TODO placeholder."""
    from bathos.linter import IssueSeverity, check_todo_strings_in_scaffold

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "TODO: state your hypothesis"
stage_name = "exploration"

[outcomes.pass]
condition = "x > 0"
decision = "next step if pass"

[result_schema]
x = "float"
""")

    issues = check_todo_strings_in_scaffold(tmp_path)
    todo_issues = [i for i in issues if i.issue == "todo_in_scaffold"]
    assert len(todo_issues) > 0
    assert any(i.severity == IssueSeverity.WARNING for i in todo_issues)
    assert any("hypothesis" in str(i.detail).lower() for i in todo_issues)


def test_check_todo_strings_in_scaffold_decision_todo(tmp_path):
    """Tier-2: Warn when outcome decision contains TODO placeholder."""
    from bathos.linter import IssueSeverity, check_todo_strings_in_scaffold

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "my real hypothesis"
stage_name = "exploration"

[outcomes.pass]
condition = "x > 0"
decision = "TODO: next step if pass"

[outcomes.fail]
condition = "x <= 0"
decision = "TODO: next step if fail"

[result_schema]
x = "float"
""")

    issues = check_todo_strings_in_scaffold(tmp_path)
    todo_issues = [i for i in issues if i.issue == "todo_in_scaffold"]
    assert len(todo_issues) == 2  # Both outcomes have TODO
    assert all(i.severity == IssueSeverity.WARNING for i in todo_issues)
    assert any("pass" in str(i.detail) for i in todo_issues)
    assert any("fail" in str(i.detail) for i in todo_issues)


def test_check_todo_strings_in_scaffold_clean(tmp_path):
    """Tier-2: Clean sidecar with no TODO strings should pass."""
    from bathos.linter import check_todo_strings_in_scaffold

    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text("""[experiment]
hypothesis = "my real hypothesis"
stage_name = "exploration"

[outcomes.pass]
condition = "x > 0"
decision = "move to validation phase"

[outcomes.fail]
condition = "x <= 0"
decision = "debug parameters and retry"

[result_schema]
x = "float"
""")

    issues = check_todo_strings_in_scaffold(tmp_path)
    todo_issues = [i for i in issues if i.issue == "todo_in_scaffold"]
    assert len(todo_issues) == 0


def test_check_claim_opaque_labels_missing_label(tmp_path):
    from bathos.linter import IssueSeverity, check_claim_opaque_labels

    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "bad.claim.toml").write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H1"
label = ""

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"
""")

    issues = check_claim_opaque_labels(tmp_path)
    assert any(i.issue == "opaque_hypothesis_label" for i in issues)
    assert all(i.severity == IssueSeverity.WARNING for i in issues)


def test_check_claim_opaque_labels_placeholder_label(tmp_path):
    from bathos.linter import check_claim_opaque_labels

    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "placeholder.claim.toml").write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H1"
label = "REQUIRED: fill me in"

[[hypotheses]]
id = "H_null"
label = "Null"
""")

    issues = check_claim_opaque_labels(tmp_path)
    assert any(i.issue == "placeholder_hypothesis_label" for i in issues)


def test_check_claim_opaque_labels_confound_missing(tmp_path):
    from bathos.linter import check_claim_opaque_labels

    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "confound.claim.toml").write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H_main"
label = "Main"

[[hypotheses]]
id = "H_null"
label = "Null"

[[confounds]]
id = "C1"
label = ""
""")

    issues = check_claim_opaque_labels(tmp_path)
    assert any(i.issue == "opaque_confound_label" for i in issues)


def test_check_claim_opaque_labels_descriptive_id_ok(tmp_path):
    from bathos.linter import check_claim_opaque_labels

    claims_dir = tmp_path / ".bth" / "claims"
    claims_dir.mkdir(parents=True)
    (claims_dir / "good.claim.toml").write_text("""[claim]
headline = "Test"
kill_condition = "test"

[[hypotheses]]
id = "H_information_symmetry"
label = "Information symmetry holds"

[[hypotheses]]
id = "H_null_misspec"
label = "Null"
""")

    issues = check_claim_opaque_labels(tmp_path)
    assert issues == []


def test_check_claim_opaque_labels_no_claims_dir(tmp_path):
    from bathos.linter import check_claim_opaque_labels

    assert check_claim_opaque_labels(tmp_path) == []


def _sidecar_with_condition(tmp_path, condition: str, extra: str = "") -> Path:
    s = _make_script(tmp_path, "experiments", "run_test.py")
    sidecar_path = s.with_suffix(".bth.toml")
    sidecar_path.write_text(f"""[experiment]
hypothesis = "test"

[result_schema]
p_1 = "float"

[outcomes.significant]
condition = "{condition}"
decision = "flag"
reasoning = "significance detected"
{extra}

[outcomes.fallback]
condition = "TRUE"
decision = "none"
reasoning = "catch-all"
is_residual = true
""")
    return sidecar_path


def test_check_multiple_comparisons_ors_at_or_above_threshold_warns(tmp_path):
    """debt #1071: OR-chain of >= min_tests p-value comparisons with no correction -> WARNING."""
    from bathos.linter import IssueSeverity, check_multiple_comparisons

    condition = " OR ".join(f"p_{i} < 0.05" for i in range(3))
    _sidecar_with_condition(tmp_path, condition)

    issues = check_multiple_comparisons(tmp_path, min_tests=3)
    mc_issues = [i for i in issues if i.issue == "UNCORRECTED_MULTIPLE_COMPARISONS"]
    assert len(mc_issues) == 1
    assert mc_issues[0].severity == IssueSeverity.WARNING


def test_check_multiple_comparisons_below_threshold_passes(tmp_path):
    """Fewer than min_tests OR'd comparisons -> no issue."""
    from bathos.linter import check_multiple_comparisons

    condition = " OR ".join(f"p_{i} < 0.05" for i in range(2))
    _sidecar_with_condition(tmp_path, condition)

    issues = check_multiple_comparisons(tmp_path, min_tests=3)
    assert all(i.issue != "UNCORRECTED_MULTIPLE_COMPARISONS" for i in issues)


def test_check_multiple_comparisons_and_joined_passes(tmp_path):
    """AND-joined comparisons are conservative, not the anti-pattern -> no issue."""
    from bathos.linter import check_multiple_comparisons

    condition = " AND ".join(f"p_{i} < 0.05" for i in range(5))
    _sidecar_with_condition(tmp_path, condition)

    issues = check_multiple_comparisons(tmp_path, min_tests=3)
    assert all(i.issue != "UNCORRECTED_MULTIPLE_COMPARISONS" for i in issues)


def test_check_multiple_comparisons_correction_set_suppresses_warning(tmp_path):
    """multiple_comparisons_correction set on the outcome suppresses the warning."""
    from bathos.linter import check_multiple_comparisons

    condition = " OR ".join(f"p_{i} < 0.05" for i in range(5))
    _sidecar_with_condition(tmp_path, condition, extra='multiple_comparisons_correction = "holm"')

    issues = check_multiple_comparisons(tmp_path, min_tests=3)
    assert all(i.issue != "UNCORRECTED_MULTIPLE_COMPARISONS" for i in issues)


def test_check_multiple_comparisons_90_or_terms_regression(tmp_path):
    """Regression test literally reproducing the incident: a gate that ran 90 tests and
    initially fired on one uncorrected p=0.0497 (debt #1071)."""
    from bathos.linter import check_multiple_comparisons

    condition = " OR ".join(f"p_{i} < 0.05" for i in range(90))
    _sidecar_with_condition(tmp_path, condition)

    issues = check_multiple_comparisons(tmp_path, min_tests=3)
    mc_issues = [i for i in issues if i.issue == "UNCORRECTED_MULTIPLE_COMPARISONS"]
    assert len(mc_issues) == 1
    assert "90" in mc_issues[0].detail
    assert "Holm" in mc_issues[0].detail


# ── Scope premises (#3711) ────────────────────────────────────────────────────


def test_check_scope_premises_clean_project_emits_zero_issues(tmp_path):
    """FR-2: project with no premises or excluded_levels emits zero premise issues."""
    from bathos.linter import check_scope_premises, lint_project

    (tmp_path / ".bth.toml").write_text('[project]\nslug = "clean"\nroot = "."\n[campaign]\nmode = "exploration"\n')
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    (exp_dir / "run_clean.py").write_text("print(1)\n")
    (exp_dir / "run_clean.bth.toml").write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
    )
    assert check_scope_premises(tmp_path) == []
    assert [i for i in lint_project(tmp_path) if "premise" in i.issue] == []


def test_check_scope_premises_surfaces_warnings_and_errors(tmp_path):
    """FR-2: check_scope_premises surfaces non-owner warnings, conditional rulings, unbacked excluded_levels, and cycles."""
    from bathos.linter import IssueSeverity, check_scope_premises, lint_project

    (tmp_path / ".bth.toml").write_text('[project]\nslug = "prem"\nroot = "."\n')
    exp_dir = tmp_path / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    (exp_dir / "run_prem.py").write_text("print(1)\n")
    (exp_dir / "run_prem.bth.toml").write_text(
        '[experiment]\nhypothesis = "h"\nstage_name = "validation"\n'
        '[factors.excluded_levels]\n"temp.high" = "unstable"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r"\n'
        '[outcomes.fail]\ncondition = "x <= 0"\ndecision = "stop"\nreasoning = "r"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
        '[[premises]]\nid = "P"\nscope_restriction = "N=10"\nreason = "budget"\nconsequence = "low power"\ndecided_by = "agent_default"\nsensitivity_check = "not run"\n'
        '[[premises]]\nid = "X"\nexclusion = "Excluded x <= 0"\nreason = "phys"\nconsequence = "pos only"\ndecided_by = "owner_ruling"\nquote = "OK under P."\ndate = "2026-11-30"\nassumes_premises = ["P"]\n',
        encoding="utf-8",
    )
    issues = check_scope_premises(tmp_path)
    issue_names = {i.issue for i in issues}
    assert "scope_premise_non_owner" in issue_names
    assert "scope_premise_conditional_ruling" in issue_names
    assert "scope_premise_sensitivity_not_run" in issue_names
    assert "excluded_levels_without_premise" in issue_names
    assert all(i.severity == IssueSeverity.WARNING for i in issues)

    # Illegal [premises] in [project] .bth.toml -> ERROR
    (tmp_path / ".bth.toml").write_text(
        '[project]\nslug = "prem"\nroot = "."\n'
        '[[premises]]\nid = "bad"\nexclusion = "e"\nreason = "r"\nconsequence = "c"\ndecided_by = "agent_default"\n',
        encoding="utf-8",
    )
    err_issues = lint_project(tmp_path)
    assert any(
        i.issue == "scope_premise_invalid" and i.severity == IssueSeverity.ERROR
        for i in err_issues
    )
