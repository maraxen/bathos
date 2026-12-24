import textwrap
from pathlib import Path

import pytest


def _write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "run_test.bth.toml"
    p.write_text(textwrap.dedent(content))
    return p


def _write_valid_sidecar(tmp_path: Path, script_stem: str = "run_test") -> Path:
    """Write a valid experiment sidecar for testing."""
    p = tmp_path / f"{script_stem}.bth.toml"
    p.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good value"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all outcome"
        is_residual = true
        [result_schema]
        value = "float"
    """)
    )
    return p


def _write_autonomous_sidecar(script_dir: Path, stem: str) -> None:
    """A sidecar the gate accepts in autonomous mode (needs an outcomes.pass adversarial_check)."""
    (script_dir / f"{stem}.bth.toml").write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        adversarial_check = "value >= 0"
        decision = "proceed"
        reasoning = "Good value"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all outcome"
        is_residual = true
        [result_schema]
        value = "float"
    """)
    )


def test_resolve_sidecar_found(tmp_path):
    from bathos.prereg import resolve_sidecar

    script = tmp_path / "run_nvt.py"
    script.touch()
    sidecar = _write_valid_sidecar(tmp_path, "run_nvt")

    bundle = resolve_sidecar(script)
    assert bundle.found is True
    assert bundle.path == sidecar.resolve()
    assert len(bundle.sha256) == 64
    assert bundle.generated is False


def test_resolve_sidecar_not_found(tmp_path):
    from bathos.prereg import resolve_sidecar

    script = tmp_path / "run_nvt.py"
    script.touch()

    bundle = resolve_sidecar(script)
    assert bundle.found is False
    assert bundle.path is None
    assert bundle.sha256 == ""
    assert bundle.generated is False


def test_resolve_agent_mode_cli_precedence():
    from bathos.prereg import resolve_agent_mode

    mode = resolve_agent_mode(
        cli_flag="autonomous",
        sidecar=None,
        project_config=None,
        global_config=None,
    )
    assert mode == "autonomous"


def test_resolve_agent_mode_sidecar_precedence(tmp_path):
    from bathos.prereg import resolve_agent_mode
    from bathos.sidecar import parse_sidecar

    path = _write_toml(
        tmp_path,
        """
        [experiment]
        hypothesis = "h"
        agent_mode = "autonomous"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Fallback"
        is_residual = true
        [result_schema]
        value = "float"
    """,
    )
    sidecar = parse_sidecar(path)

    mode = resolve_agent_mode(
        cli_flag=None,
        sidecar=sidecar,
        project_config=None,
        global_config=None,
    )
    assert mode == "autonomous"


def test_resolve_agent_mode_default_collaborative():
    from bathos.prereg import resolve_agent_mode

    mode = resolve_agent_mode(
        cli_flag=None,
        sidecar=None,
        project_config=None,
        global_config=None,
    )
    assert mode == "collaborative"


def test_gate_check_ungated_dir_passes(tmp_path):
    from bathos.prereg import gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "scratch" / "explore_data.py"
    script.parent.mkdir(parents=True)
    script.touch()

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is True
    assert result.error_payload is None


def test_gate_check_missing_sidecar_fails(tmp_path):
    from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is False
    assert result.error_payload is not None
    assert result.error_payload.error_code == GateErrorCode.SIDECAR_MISSING
    assert "No sidecar found" in result.error_payload.errors[0]


def test_gate_check_valid_sidecar_passes(tmp_path):
    from bathos.prereg import gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    _write_valid_sidecar(script.parent, "run_nvt")

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is True
    assert result.validation is not None
    assert result.validation.ok is True
    assert result.error_payload is None


def test_gate_check_invalid_sidecar_fails(tmp_path):
    from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    p = script.parent / "run_nvt.bth.toml"
    p.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "h"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        [result_schema]
        value = "float"
    """)
    )

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is False
    assert result.error_payload is not None
    assert result.error_payload.error_code == GateErrorCode.SIDECAR_INVALID
    assert any("reasoning" in e.lower() for e in result.error_payload.errors)


def _write_stale_sidecar(tmp_path: Path, script_stem: str = "run_test") -> Path:
    """Write a valid experiment sidecar with [status] stale=true."""
    p = tmp_path / f"{script_stem}.bth.toml"
    p.write_text(
        textwrap.dedent("""
        [experiment]
        hypothesis = "Test hypothesis"
        [outcomes.pass]
        condition = "value > 0"
        decision = "proceed"
        reasoning = "Good value"
        [outcomes.fallback]
        condition = "TRUE"
        decision = "review"
        reasoning = "Catch-all outcome"
        is_residual = true
        [result_schema]
        value = "float"
        [status]
        stale = true
        stale_reason = "known-wrong default input"
        superseded_by = "run_abc123"
    """)
    )
    return p


def test_gate_check_stale_script_denies_collaborative(tmp_path):
    """A stale sidecar denies in collaborative mode too -- a human re-running a known-wrong
    script is exactly as dangerous as an agent doing so."""
    from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_stale_sidecar(script.parent, "run_nvt")

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is False
    assert result.error_payload is not None
    assert result.error_payload.error_code == GateErrorCode.SCRIPT_STALE
    assert "known-wrong default input" in result.error_payload.errors[0]
    assert "superseded_by=run_abc123" in result.error_payload.errors[1]


def test_gate_check_stale_script_denies_autonomous(tmp_path):
    from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_stale_sidecar(script.parent, "run_nvt")

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "autonomous")

    assert result.ok is False
    assert result.error_payload.error_code == GateErrorCode.SCRIPT_STALE


def test_gate_check_stale_script_allow_stale_bypasses(tmp_path):
    from bathos.prereg import gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_stale_sidecar(script.parent, "run_nvt")

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative", allow_stale=True)

    assert result.ok is True
    assert result.error_payload is None


def test_gate_check_non_stale_script_unaffected(tmp_path):
    """A sidecar with no [status] block (or stale=false) is unaffected by the stale gate."""
    from bathos.prereg import gate_check, resolve_sidecar

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_valid_sidecar(script.parent, "run_nvt")

    bundle = resolve_sidecar(script)
    result = gate_check(script, bundle, "collaborative")

    assert result.ok is True


def test_check_first_of_kind_no_prior_runs(tmp_path):
    from bathos.prereg import check_first_of_kind

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    result = check_first_of_kind(script, catalog_dir, "abc123")
    assert result is True


def test_check_first_of_kind_prior_run_same_hash(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_first_of_kind
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog_dir)

    result = check_first_of_kind(script, catalog_dir, "abc123")
    assert result is False


def test_check_first_of_kind_prior_run_different_hash(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_first_of_kind
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="old_hash_xyz",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog_dir)

    result = check_first_of_kind(script, catalog_dir, "new_hash_abc123")
    assert result is True


def test_check_sidecar_drift_no_prior_runs(tmp_path):
    from bathos.prereg import check_sidecar_drift

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    result = check_sidecar_drift(script, catalog_dir, "current_sha_abc123")
    assert result is False


def test_check_sidecar_drift_matches_first_run(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="stable_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_sidecar_drift(script, catalog_dir, "stable_sha_abc")
    assert result is False


def test_check_sidecar_drift_diverges_from_first_run(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="original_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_sidecar_drift(script, catalog_dir, "edited_sha_xyz")
    assert result is True


def test_check_sidecar_drift_ignores_runs_without_sidecar_hash(tmp_path):
    """A prior run recorded before B2-04 (no sidecar_sha256 yet) is not a valid baseline."""
    from bathos.catalog import write_run
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="",
    )
    write_run(run, catalog_dir)

    result = check_sidecar_drift(script, catalog_dir, "current_sha_abc123")
    assert result is False


def test_check_sidecar_drift_empty_current_hash_never_drifts(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="original_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_sidecar_drift(script, catalog_dir, "")
    assert result is False


def test_gate_check_sidecar_drift_denies_autonomous(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import GateErrorCode, gate_check, resolve_sidecar
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_valid_sidecar(script.parent, "run_nvt")

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    bundle = resolve_sidecar(script)

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="a_prior_first_run_sha_that_differs",
    )
    write_run(run, catalog_dir)

    result = gate_check(script, bundle, "autonomous", catalog_dir=catalog_dir, git_hash="new_hash")

    assert result.ok is False
    assert result.error_payload is not None
    assert result.error_payload.error_code == GateErrorCode.SIDECAR_HASH_MISMATCH
    assert "first-run manifest" in result.error_payload.errors[0]


def test_gate_check_sidecar_drift_warns_but_passes_collaborative(tmp_path, caplog):
    from bathos.catalog import write_run
    from bathos.prereg import gate_check, resolve_sidecar
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_valid_sidecar(script.parent, "run_nvt")

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    bundle = resolve_sidecar(script)

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="a_prior_first_run_sha_that_differs",
    )
    write_run(run, catalog_dir)

    with caplog.at_level("WARNING"):
        result = gate_check(script, bundle, "collaborative", catalog_dir=catalog_dir)

    assert result.ok is True
    assert result.error_payload is None
    assert any("drift" in message.lower() for message in caplog.messages)


def test_gate_check_sidecar_drift_matching_hash_passes_silently(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import gate_check, resolve_sidecar
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "run_nvt.py"
    script.parent.mkdir(parents=True)
    script.touch()
    _write_valid_sidecar(script.parent, "run_nvt")

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    bundle = resolve_sidecar(script)

    run = Run(
        project_slug="test",
        command=f"python {script}",
        argv=["python", str(script)],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256=bundle.sha256,
    )
    write_run(run, catalog_dir)

    result = gate_check(script, bundle, "collaborative", catalog_dir=catalog_dir)

    assert result.ok is True
    assert result.error_payload is None


def test_check_reproduction_prerequisite_cool_tier_found(tmp_path):
    """Test finding a passing run in cool-tier Parquet (no warm DB)."""
    from bathos.catalog import write_run
    from bathos.prereg import check_reproduction_prerequisite
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    # Write a passing run with a specific stem in the command
    run = Run(
        project_slug="test",
        command="python scripts/experiments/alanine_dipeptide.py",
        argv=["python", "scripts/experiments/alanine_dipeptide.py"],
        outcome="pass",
        # a run that never completed is not a passing run
        status="completed",
        exit_code=0,
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog_dir)

    # Check for that stem
    found = check_reproduction_prerequisite("alanine_dipeptide", catalog_dir)
    assert found is True


def test_check_reproduction_prerequisite_cool_tier_not_found(tmp_path):
    """Test not finding a passing run in cool-tier Parquet."""
    from bathos.catalog import write_run
    from bathos.prereg import check_reproduction_prerequisite
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    # Write a failing run with a different stem
    run = Run(
        project_slug="test",
        command="python scripts/experiments/other_script.py",
        argv=["python", "scripts/experiments/other_script.py"],
        outcome="fail",
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog_dir)

    # Check for a stem that doesn't exist
    found = check_reproduction_prerequisite("alanine_dipeptide", catalog_dir)
    assert found is False


def test_check_reproduction_prerequisite_cool_tier_failing_run_not_matched(tmp_path):
    """Test that a run with matching stem but failing outcome is not matched."""
    from bathos.catalog import write_run
    from bathos.prereg import check_reproduction_prerequisite
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    # Write a failing run with the target stem
    run = Run(
        project_slug="test",
        command="python scripts/experiments/alanine_dipeptide.py",
        argv=["python", "scripts/experiments/alanine_dipeptide.py"],
        outcome="fail",
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
    )
    write_run(run, catalog_dir)

    # Check for that stem (should not find, since outcome is fail)
    found = check_reproduction_prerequisite("alanine_dipeptide", catalog_dir)
    assert found is False


def test_check_reproduction_prerequisite_empty_catalog(tmp_path):
    """Test that an empty catalog returns False."""
    from bathos.prereg import check_reproduction_prerequisite

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    found = check_reproduction_prerequisite("some_stem", catalog_dir)
    assert found is False


def test_check_reproduction_prerequisite_no_catalog_dir(tmp_path):
    """Test that a non-existent catalog directory returns False."""
    from bathos.prereg import check_reproduction_prerequisite

    catalog_dir = tmp_path / "nonexistent_catalog"

    found = check_reproduction_prerequisite("some_stem", catalog_dir)
    assert found is False


def test_verify_run_manifest_matching_hash(tmp_path):
    """A manifest file whose current hash matches the recorded hash verifies True."""
    import hashlib

    from bathos.prereg import verify_run_manifest
    from bathos.schema import Run

    manifest_path = tmp_path / "run_test.abc123.bth.lock.toml"
    manifest_path.write_text('sidecar_sha256 = "abc"\n')
    actual_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    run = Run(
        project_slug="p",
        command="c",
        argv=["c"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        manifest_path=str(manifest_path),
        manifest_sha256=actual_sha256,
    )
    assert verify_run_manifest(run) is True


def test_verify_run_manifest_tampered_file(tmp_path):
    """A manifest file edited after the recorded hash was taken verifies False."""
    from bathos.prereg import verify_run_manifest
    from bathos.schema import Run

    manifest_path = tmp_path / "run_test.abc123.bth.lock.toml"
    manifest_path.write_text('sidecar_sha256 = "abc"\n')

    run = Run(
        project_slug="p",
        command="c",
        argv=["c"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        manifest_path=str(manifest_path),
        manifest_sha256="not_the_real_hash",
    )
    assert verify_run_manifest(run) is False


def test_verify_run_manifest_missing_file(tmp_path):
    """A recorded manifest_path that no longer exists on disk verifies False."""
    from bathos.prereg import verify_run_manifest
    from bathos.schema import Run

    run = Run(
        project_slug="p",
        command="c",
        argv=["c"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
        manifest_path=str(tmp_path / "does_not_exist.bth.lock.toml"),
        manifest_sha256="some_hash",
    )
    assert verify_run_manifest(run) is False


def test_verify_run_manifest_no_manifest_recorded():
    """A run with no manifest recorded at all (manifest_sha256/path empty) verifies False."""
    from bathos.prereg import verify_run_manifest
    from bathos.schema import Run

    run = Run(
        project_slug="p",
        command="c",
        argv=["c"],
        git_hash="abc",
        git_branch="main",
        git_dirty=False,
    )
    assert run.manifest_sha256 == ""
    assert run.manifest_path == ""
    assert verify_run_manifest(run) is False


def test_check_component_sidecar_drift_no_prior_runs(tmp_path):
    from bathos.prereg import check_component_sidecar_drift

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    result = check_component_sidecar_drift(
        "stage_bundle.preprocess", catalog_dir, "current_sha_abc123"
    )
    assert result is False


def test_check_component_sidecar_drift_matches_first_run(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_component_sidecar_drift
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        component_id="stage_bundle.preprocess",
        component_sidecar_sha256="stable_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_component_sidecar_drift("stage_bundle.preprocess", catalog_dir, "stable_sha_abc")
    assert result is False


def test_check_component_sidecar_drift_diverges_from_first_run(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_component_sidecar_drift
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        component_id="stage_bundle.preprocess",
        component_sidecar_sha256="original_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_component_sidecar_drift("stage_bundle.preprocess", catalog_dir, "edited_sha_xyz")
    assert result is True


def test_check_component_sidecar_drift_ignores_other_components(tmp_path):
    """A prior run recorded under a DIFFERENT component_id is not a valid baseline."""
    from bathos.catalog import write_run
    from bathos.prereg import check_component_sidecar_drift
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        component_id="stage_bundle.other_stage",
        component_sidecar_sha256="original_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_component_sidecar_drift(
        "stage_bundle.preprocess", catalog_dir, "current_sha_abc123"
    )
    assert result is False


def test_check_component_sidecar_drift_empty_current_hash_never_drifts(tmp_path):
    from bathos.catalog import write_run
    from bathos.prereg import check_component_sidecar_drift
    from bathos.schema import Run

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        component_id="stage_bundle.preprocess",
        component_sidecar_sha256="original_sha_abc",
    )
    write_run(run, catalog_dir)

    result = check_component_sidecar_drift("stage_bundle.preprocess", catalog_dir, "")
    assert result is False


def test_check_component_sidecar_drift_empty_component_id_never_drifts(tmp_path):
    from bathos.prereg import check_component_sidecar_drift

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    result = check_component_sidecar_drift("", catalog_dir, "current_sha_abc123")
    assert result is False


def test_gate_check_snapshots_sidecar_and_survives_worktree_removal(tmp_path):
    """tech_debt #3118: gate_check freezes sidecar in catalog; negative control without snapshot returns None."""
    import shutil

    from bathos.prereg import gate_check, resolve_sidecar
    from bathos.sidecar import resolve_sidecar_for_run, sidecar_snapshot_path

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    wt = tmp_path / "tmp_wt"
    exp_dir = wt / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    script = exp_dir / "ephemeral_exp.py"
    script.write_text("print(1)\n")
    sidecar = exp_dir / "ephemeral_exp.bth.toml"
    sidecar.write_text(
        '[experiment]\nhypothesis = "h"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\nreasoning = "r1"\n'
        '[outcomes.fallback]\ncondition = "TRUE"\ndecision = "stop"\nreasoning = "r2"\nis_residual = true\n'
        '[result_schema]\nx = "float"\n'
    )
    bundle = resolve_sidecar(script)
    res = gate_check(script, bundle, "collaborative", catalog_dir=catalog_dir)
    assert res.ok is True
    assert sidecar_snapshot_path(catalog_dir, bundle.sha256).is_file()

    shutil.rmtree(wt)
    recovered = resolve_sidecar_for_run(
        sidecar, catalog_dir=catalog_dir, sidecar_sha256=bundle.sha256, run_id="run-tmp"
    )
    assert recovered is not None
    assert recovered.hypothesis == "h"

    # Negative control: missing path + no snapshot in an empty catalog yields None
    empty_catalog = tmp_path / "empty_catalog"
    empty_catalog.mkdir()
    assert (
        resolve_sidecar_for_run(
            sidecar, catalog_dir=empty_catalog, sidecar_sha256=bundle.sha256, run_id="run-tmp"
        )
        is None
    )


def test_reproduction_prerequisite_exact_stem_and_hashpin_warm_and_cool(tmp_path):
    """deferred:prereg-script-stem + requires-pass-stem-hashpin: exact stem + optional SHA256 pin."""
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.prereg import check_reproduction_prerequisite
    from bathos.schema import Run

    def _run_for(
        cmd: str, argv: list[str], *, outcome: str = "pass", sc_sha: str = "", sr_sha: str = ""
    ) -> Run:
        return Run(
            project_slug="proj",
            command=cmd,
            argv=argv,
            git_hash="abc",
            git_branch="main",
            git_dirty=False,
            outcome=outcome,
            # a run that never completed is not a passing run
            status="completed",
            exit_code=0,
            sidecar_sha256=sc_sha,
            script_sha256=sr_sha,
        )

    good_sc_sha = "a" * 64
    good_sr_sha = "b" * 64
    other_sha = "c" * 64

    # 1. Cool-tier negative controls: substring lookalikes and CLI-arg mentions must NOT match "baseline"
    cool_only = tmp_path / "cool_cat"
    init_catalog(cool_only)
    write_run(
        _run_for(
            "python scripts/experiments/baseline_v2.py",
            ["python", "scripts/experiments/baseline_v2.py"],
        ),
        cool_only,
    )
    write_run(
        _run_for(
            "python scripts/experiments/my_baseline.py",
            ["python", "scripts/experiments/my_baseline.py"],
        ),
        cool_only,
    )
    write_run(
        _run_for(
            "python scripts/experiments/other.py --tag baseline",
            ["python", "scripts/experiments/other.py", "--tag", "baseline"],
        ),
        cool_only,
    )
    assert check_reproduction_prerequisite("baseline", cool_only) is False

    # Add exact stem passing run AFTER lookalike -> cool-tier finds exact stem
    write_run(
        _run_for(
            "uv run python scripts/experiments/baseline.py --seed 1",
            ["uv", "run", "python", "scripts/experiments/baseline.py", "--seed", "1"],
            sc_sha=good_sc_sha,
            sr_sha=good_sr_sha,
        ),
        cool_only,
    )
    assert check_reproduction_prerequisite("baseline", cool_only) is True
    assert check_reproduction_prerequisite(f"baseline@sha256:{good_sc_sha}", cool_only) is True
    assert check_reproduction_prerequisite(f"baseline@sha256:{other_sha}", cool_only) is False
    assert check_reproduction_prerequisite("baseline@badpin", cool_only) is False
    assert (
        check_reproduction_prerequisite("baseline", cool_only, expected_sidecar_sha256=good_sc_sha)
        is True
    )
    assert (
        check_reproduction_prerequisite("baseline", cool_only, expected_sidecar_sha256=other_sha)
        is False
    )
    assert (
        check_reproduction_prerequisite("baseline", cool_only, expected_script_sha256=good_sr_sha)
        is True
    )
    assert (
        check_reproduction_prerequisite("baseline", cool_only, expected_script_sha256=other_sha)
        is False
    )

    # 2. Warm-tier: lookalike only -> False; lookalike + exact stem -> True (verifies no SQL LIMIT 1 truncation)
    warm_only = tmp_path / "warm_cat"
    init_catalog(warm_only)
    write_run(
        _run_for(
            "python scripts/experiments/baseline_v2.py",
            ["python", "scripts/experiments/baseline_v2.py"],
        ),
        warm_only,
    )
    compact(warm_only)
    assert check_reproduction_prerequisite("baseline", warm_only) is False

    write_run(
        _run_for(
            "python scripts/experiments/baseline.py",
            ["python", "scripts/experiments/baseline.py"],
            sc_sha=good_sc_sha,
            sr_sha=good_sr_sha,
        ),
        warm_only,
    )
    compact(warm_only)
    assert check_reproduction_prerequisite("baseline", warm_only) is True
    assert check_reproduction_prerequisite(f"baseline@sha256:{good_sc_sha}", warm_only) is True
    assert check_reproduction_prerequisite(f"baseline@sha256:{other_sha}", warm_only) is False
    assert (
        check_reproduction_prerequisite("baseline", warm_only, expected_script_sha256=good_sr_sha)
        is True
    )
    assert (
        check_reproduction_prerequisite("baseline", warm_only, expected_script_sha256=other_sha)
        is False
    )


def test_extract_script_token_wrappers_and_sidecar_stem_bypass():
    """Wrapper value args resolve properly and --sidecar cannot bypass a mismatched script stem."""
    from bathos.prereg import _extract_script_token, _matches_exact_stem

    assert (
        _extract_script_token("timeout 60 python scripts/experiments/baseline.py")
        == "scripts/experiments/baseline.py"
    )
    assert _extract_script_token("timeout -k 5 60s python baseline.py") == "baseline.py"
    assert _extract_script_token("nice -n 10 python baseline.py") == "baseline.py"
    assert _extract_script_token("env -u FOO BAR=/tmp/x python baseline.py") == "baseline.py"
    assert _extract_script_token("python -u baseline.py") == "baseline.py"

    # Wrapper commands match target stem cleanly.
    assert _matches_exact_stem("baseline", command="timeout 60 python baseline.py") is True
    assert _matches_exact_stem("baseline", command="nice -n 10 python baseline.py") is True
    assert _matches_exact_stem("baseline", command="env -u FOO python baseline.py") is True

    # --sidecar baseline.bth.toml with a different script token must NOT pass stem gate.
    assert (
        _matches_exact_stem(
            "baseline",
            command="bth run --sidecar scripts/experiments/baseline.bth.toml -- python scripts/experiments/rogue.py",
            argv=["python", "scripts/experiments/rogue.py"],
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is False
    )
    # Sidecar-only fallback still matches when no script token exists (e.g. python -c / empty argv).
    assert (
        _matches_exact_stem(
            "baseline",
            command="python -c 'print(1)'",
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is True
    )


def test_check_sidecar_drift_matches_relative_command(tmp_path):
    """Relative script invocations must still hit the first-run sidecar baseline."""
    from bathos.catalog import write_run
    from bathos.compact import compact
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()

    run = Run(
        project_slug="test",
        command="python scripts/experiments/exp.py",
        argv=["python", "scripts/experiments/exp.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="original_sha_abc",
        sidecar_path=str(script.parent / "exp.bth.toml"),
    )
    write_run(run, catalog_dir)
    compact(catalog_dir)

    assert check_sidecar_drift(script, catalog_dir, "edited_sha_xyz") is True
    assert check_sidecar_drift(script, catalog_dir, "original_sha_abc") is False


def test_check_sidecar_drift_cool_parquet_fallback_when_warm_misses(tmp_path):
    """Warm/index miss must fall back to cool-tier Parquet, not list_runs."""
    from bathos.catalog import write_run
    from bathos.compact import compact
    from bathos.prereg import check_sidecar_drift
    from bathos.schema import Run

    script = tmp_path / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.touch()

    catalog_dir = tmp_path / "catalog"
    catalog_dir.mkdir()
    compact(catalog_dir)  # warm DB exists and is readable, but does not contain the run

    run = Run(
        project_slug="test",
        command="uv run python scripts/experiments/exp.py",
        argv=["uv", "run", "python", "scripts/experiments/exp.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        sidecar_sha256="cool_sha_abc",
        sidecar_path="scripts/experiments/exp.bth.toml",
    )
    write_run(run, catalog_dir)

    assert check_sidecar_drift(script, catalog_dir, "edited_sha_xyz") is True
    assert check_sidecar_drift(script, catalog_dir, "cool_sha_abc") is False


def _write_drift_run(catalog_dir, project_slug: str, command: str, sha: str) -> None:
    from bathos.catalog import write_run
    from bathos.schema import Run

    write_run(
        Run(
            project_slug=project_slug,
            command=command,
            argv=command.split(),
            git_hash="abc123",
            git_branch="main",
            git_dirty=False,
            sidecar_sha256=sha,
        ),
        catalog_dir,
    )


def _two_project_drift_fixture(tmp_path):
    """Two projects, each with scripts/experiments/exp.py; alpha has a prior run."""
    cat = tmp_path / "catalog"
    cat.mkdir()
    scripts = {}
    for name in ("alpha", "beta"):
        p = tmp_path / name / "scripts" / "experiments" / "exp.py"
        p.parent.mkdir(parents=True)
        p.touch()
        scripts[name] = p
    _write_drift_run(cat, "alpha", "python scripts/experiments/exp.py", "alpha_sha")
    return cat, scripts


def test_check_sidecar_drift_empty_slug_matches_exact_path_only(tmp_path):
    """An empty slug (project unknown) keeps only exact-resolved-path matches, so a prior
    relative-path run in another project is not this script's baseline."""
    from bathos.prereg import check_sidecar_drift

    cat, scripts = _two_project_drift_fixture(tmp_path)
    assert check_sidecar_drift(scripts["beta"], cat, "beta_sha", project_slug="") is False


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cool"])
def test_check_sidecar_drift_baseline_is_scoped_to_project(tmp_path, warm):
    """Another project's same-relative-path script never sets this project's baseline."""
    from bathos.compact import compact
    from bathos.prereg import check_sidecar_drift

    cat, scripts = _two_project_drift_fixture(tmp_path)
    if warm:
        compact(cat)
    assert check_sidecar_drift(scripts["beta"], cat, "beta_sha", project_slug="beta") is False
    assert check_sidecar_drift(scripts["alpha"], cat, "alpha_sha", project_slug="alpha") is False
    assert check_sidecar_drift(scripts["alpha"], cat, "edited_sha", project_slug="alpha") is True


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cool"])
def test_check_sidecar_drift_worktrees_of_one_project_share_baseline(tmp_path, warm):
    """Worktrees of the same project still share one baseline, scoped by project slug."""
    from bathos.compact import compact
    from bathos.prereg import check_sidecar_drift

    cat = tmp_path / "catalog"
    cat.mkdir()
    wt0 = tmp_path / "alpha-wt0" / "scripts" / "experiments" / "exp.py"
    wt1 = tmp_path / "alpha-wt1" / "scripts" / "experiments" / "exp.py"
    for p in (wt0, wt1):
        p.parent.mkdir(parents=True)
        p.touch()
    _write_drift_run(cat, "alpha", f"python {wt0}", "alpha_sha")
    if warm:
        compact(cat)
    assert check_sidecar_drift(wt1, cat, "alpha_sha", project_slug="alpha") is False
    assert check_sidecar_drift(wt1, cat, "edited_sha", project_slug="alpha") is True


@pytest.mark.parametrize("warm", [True, False], ids=["warm", "cool"])
def test_run_script_gate_drift_ignores_other_project_baseline(tmp_path, monkeypatch, warm):
    """Through the real gate (run_script -> gate_check): project beta's prior run with the same
    relative path must not deny project alpha's first run in autonomous mode."""
    import sys

    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.runner import run_script
    from bathos.schema import Run

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "catalog"
    init_catalog(cat)
    alpha = tmp_path / "alpha"
    script = alpha / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.write_text("pass\n")
    _write_autonomous_sidecar(script.parent, "exp")
    write_run(
        Run(
            project_slug="beta",
            command="python scripts/experiments/exp.py",
            argv=["python", "scripts/experiments/exp.py"],
            git_hash="abc123",
            git_branch="main",
            git_dirty=False,
            sidecar_sha256="beta_other_sha",
        ),
        cat,
    )
    if warm:
        compact(cat)
    rc = run_script(
        argv=[sys.executable, "scripts/experiments/exp.py"],
        project_slug="alpha",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=alpha,
        agent_mode="autonomous",
    )
    assert rc == 0


def test_run_script_passes_resolved_slug_to_drift_check(tmp_path, monkeypatch):
    """Guards against a gate route that forgets the slug: the gate must hand the caller's
    resolved project slug to the drift check, never None."""
    import sys

    import bathos.prereg as prereg
    from bathos.catalog import init_catalog
    from bathos.runner import run_script

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "catalog"
    init_catalog(cat)
    alpha = tmp_path / "alpha"
    script = alpha / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.write_text("pass\n")
    _write_autonomous_sidecar(script.parent, "exp")
    seen: list[object] = []
    real = prereg.check_sidecar_drift

    def spy(*args, **kwargs):
        seen.append(kwargs.get("project_slug", "<missing>"))
        return real(*args, **kwargs)

    monkeypatch.setattr(prereg, "check_sidecar_drift", spy)
    run_script(
        argv=[sys.executable, "scripts/experiments/exp.py"],
        project_slug="alpha",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=alpha,
        agent_mode="autonomous",
    )
    assert seen == ["alpha"]


def _run_alpha(alpha, cat, slug, advisories=None):
    import sys

    from bathos.runner import run_script
    from bathos.telemetry import run_advisories_var

    token = run_advisories_var.set(advisories) if advisories is not None else None
    try:
        return run_script(
            argv=[sys.executable, "scripts/experiments/exp.py"],
            project_slug=slug,
            catalog_dir=cat,
            output_paths=[],
            tags=[],
            cwd=alpha,
            agent_mode="autonomous",
        )
    finally:
        if token is not None:
            run_advisories_var.reset(token)


def _first_run_then_edit(tmp_path, monkeypatch):
    from bathos.catalog import init_catalog

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cat = tmp_path / "catalog"
    init_catalog(cat)
    alpha = tmp_path / "alpha"
    script = alpha / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.write_text("pass\n")
    _write_autonomous_sidecar(script.parent, "exp")
    assert _run_alpha(alpha, cat, "alpha") == 0
    sidecar = script.parent / "exp.bth.toml"
    sidecar.write_text(sidecar.read_text().replace("Test hypothesis", "Edited hypothesis"))
    return alpha, cat


def test_run_script_gate_drift_still_blocks_same_project_edit(tmp_path, monkeypatch):
    """The slug scoping must not weaken the block: the same project's edited sidecar is refused."""
    alpha, cat = _first_run_then_edit(tmp_path, monkeypatch)
    advisories: list[dict] = []
    assert _run_alpha(alpha, cat, "alpha", advisories) != 0
    assert not [a for a in advisories if a["code"] == "sidecar_drift.not_enforced"]


def test_run_script_gate_drift_warns_when_project_slug_changes(tmp_path, monkeypatch, capsys):
    """A different `--project-slug` (or a renamed project) has no baseline of its own; the edit is
    let through but must be said out loud, on stderr and as an MCP advisory."""
    alpha, cat = _first_run_then_edit(tmp_path, monkeypatch)
    capsys.readouterr()
    advisories: list[dict] = []
    assert _run_alpha(alpha, cat, "zzz", advisories) == 0
    codes = [a["code"] for a in advisories]
    assert "sidecar_drift.not_enforced" in codes
    assert "sidecar drift not enforced" in capsys.readouterr().err


def test_drift_only_under_other_project_cases(tmp_path):
    from bathos.prereg import drift_only_under_other_project

    cat, scripts = _two_project_drift_fixture(tmp_path)
    script = scripts["beta"]
    # beta has no baseline; alpha's differs -> only-under-other-project
    assert drift_only_under_other_project(script, cat, "edited", "beta") is True
    # same hash as alpha's: nothing to say
    assert drift_only_under_other_project(script, cat, "alpha_sha", "beta") is False
    # alpha has its own baseline: the normal check applies, not this advisory
    assert drift_only_under_other_project(scripts["alpha"], cat, "edited", "alpha") is False
    # no slug or no hash: no advisory
    assert drift_only_under_other_project(script, cat, "edited", "") is False
    assert drift_only_under_other_project(script, cat, "", "beta") is False


def test_matches_exact_stem_srun_and_python_m_sidecar_fallback():
    """Launchers omitted from wrappers and python -m must still honor sidecar_path."""
    from bathos.prereg import _extract_script_token, _matches_exact_stem

    assert (
        _extract_script_token("srun python scripts/experiments/baseline.py")
        == "scripts/experiments/baseline.py"
    )
    assert _extract_script_token("python -m pkg.mod --arg val") == "pkg.mod"
    assert (
        _matches_exact_stem(
            "baseline",
            command="srun python -m pkg.mod --arg val --sidecar baseline.bth.toml",
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is True
    )
    assert (
        _matches_exact_stem(
            "baseline",
            command="python -m pkg.mod --arg val --sidecar baseline.bth.toml",
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is True
    )
    # Guard: --sidecar baseline.bth.toml with a mismatched .py script stays rejected.
    assert (
        _matches_exact_stem(
            "baseline",
            command="bth run --sidecar scripts/experiments/baseline.bth.toml -- python scripts/experiments/rogue.py",
            argv=["python", "scripts/experiments/rogue.py"],
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is False
    )


def test_run_matches_script_rejects_directory_prefix_collision(tmp_path):
    """`experiments/exp.py` must not match a sibling directory named `other_experiments`."""
    from bathos.prereg import _run_matches_script

    script = tmp_path / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.touch()

    assert (
        _run_matches_script(
            script,
            command="python scripts/other_experiments/exp.py",
            argv=["python", "scripts/other_experiments/exp.py"],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command="python scripts/experiments/exp.py",
            argv=["python", "scripts/experiments/exp.py"],
        )
        is True
    )


def test_matches_exact_stem_srun_cpu_bind_rejects_conflicting_py():
    """Unknown/known srun value-flags must not let --sidecar override a conflicting .py token."""
    from bathos.prereg import _extract_script_token, _matches_exact_stem

    cmd = "srun --cpu-bind cores python scripts/experiments/rogue.py --sidecar baseline.bth.toml"
    assert _extract_script_token(cmd) == "scripts/experiments/rogue.py"
    assert (
        _matches_exact_stem(
            "baseline",
            command=cmd,
            sidecar_path="scripts/experiments/baseline.bth.toml",
        )
        is False
    )
    assert (
        _matches_exact_stem(
            "baseline",
            command="srun --cpu-bind cores python scripts/experiments/baseline.py",
        )
        is True
    )
    assert _extract_script_token("srun --gpus 1 python scripts/experiments/baseline.py") == (
        "scripts/experiments/baseline.py"
    )


def test_run_matches_script_rejects_flag_value_path_after_other_script(tmp_path):
    """A later --input path must not match once a different script token was extracted."""
    from bathos.prereg import _run_matches_script

    script = tmp_path / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.touch()

    assert (
        _run_matches_script(
            script,
            command="python other.py --input scripts/experiments/exp.py",
            argv=["python", "other.py", "--input", "scripts/experiments/exp.py"],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command="python other.py --input=scripts/experiments/exp.py",
            argv=["python", "other.py", "--input=scripts/experiments/exp.py"],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command="FOO=scripts/experiments/exp.py python other.py",
            argv=["FOO=scripts/experiments/exp.py", "python", "other.py"],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command="python scripts/experiments/exp.py",
            argv=["python", "scripts/experiments/exp.py"],
        )
        is True
    )


def test_run_matches_script_rejects_resolved_flag_value_after_other_script(tmp_path):
    """An absolute --input path must not match once a different script token was extracted."""
    from bathos.prereg import _run_matches_script

    script = tmp_path / "scripts" / "experiments" / "exp.py"
    script.parent.mkdir(parents=True)
    script.touch()
    resolved = str(script.resolve())

    assert (
        _run_matches_script(
            script,
            command=f"python other.py --input {resolved}",
            argv=["python", "other.py", "--input", resolved],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command=f"python other.py --input={resolved}",
            argv=["python", "other.py", f"--input={resolved}"],
        )
        is False
    )
    assert (
        _run_matches_script(
            script,
            command=f"python {resolved}",
            argv=["python", resolved],
        )
        is True
    )


def test_extract_script_token_skips_env_assignment_ending_in_py():
    """KEY=VAL.py is a shell env assignment, not the executed script token."""
    from bathos.prereg import _extract_script_token, _is_env_assignment

    assert _is_env_assignment("FOO=scripts/experiments/rogue.py") is True
    assert _is_env_assignment("scripts/experiments/baseline.py") is False
    assert (
        _extract_script_token(
            "FOO=scripts/experiments/rogue.py python scripts/experiments/baseline.py"
        )
        == "scripts/experiments/baseline.py"
    )
