"""Tests for bathos.closing (#6871): min_runs=0 empty skip, fail-closed checks, and 1-unit dry-run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bathos import mcp_auth
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.closing import (
    ApprovalCheckResult,
    ClosingApprovalContext,
    load_closing_spec,
    parse_closing_spec,
    run_closing_dry_run,
    verify_closing,
    verify_closing_dry_run,
)
from bathos.compact import compact
from bathos.errors import (
    BathosErrorCode,
    ClosingApprovalError,
    ClosingDryRunError,
    ClosingMinRunsError,
    ClosingOutputsError,
    ClosingSpecError,
    ClosingTtlExpiredError,
    ClosingVerificationError,
)
from bathos.mcp import mcp_closing_dry_run_tool, mcp_closing_verify_tool
from bathos.runlog.emit import emit_event, unit_of_work
from bathos.runlog.writer import reset_writers_for_test
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_project_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, log_mode: bool = True):
    reset_writers_for_test()
    cat_dir = tmp_path / "catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat_dir))
    if log_mode:
        monkeypatch.setenv("BTH_LOG_MODE", "1")
    else:
        monkeypatch.delenv("BTH_LOG_MODE", raising=False)

    proj_dir = tmp_path / "project"
    (proj_dir / ".bth").mkdir(parents=True, exist_ok=True)
    (proj_dir / ".bth.toml").write_text(
        f'[project]\nslug = "closing_test"\nroot = "{proj_dir}"\n'
        'id = "cccccccc-1111-2222-3333-444444444444"\n',
        encoding="utf-8",
    )
    (proj_dir / ".gitignore").write_text("/.bth/log/\n", encoding="utf-8")
    monkeypatch.setenv("BTH_PROJECT_SLUG", "closing_test")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(proj_dir))
    for var in (
        "CLAUDE_CODE_SESSION_ID",
        "BTH_AGENT_SESSION",
        "BTH_AGENT_MODE",
        "CLAUDE_AGENT",
        "CLAUDE_AGENT_ID",
        "AGENT_NAME",
        "SUBAGENT_ID",
        "ANTIGRAVITY_AGENT",
    ):
        monkeypatch.delenv(var, raising=False)

    token_file = tmp_path / "mcp_token"
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(token_file))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    token = mcp_auth.get_or_create_token()

    if not log_mode:
        init_catalog(cat_dir)

    return cat_dir, proj_dir, token


def _seed_log_run(
    cat_dir: Path,
    proj_dir: Path,
    *,
    run_id: str,
    sidecar_rel: str,
    sidecar_sha: str,
    outcome: str = "pass",
    timestamp: datetime | None = None,
    campaign_id: str = "",
    output_file_rel: str | None = None,
    git_dirty: bool = False,
) -> Run:
    ts = timestamp or datetime.now(UTC)
    ts_iso = ts.astimezone(UTC).isoformat().replace("+00:00", "Z")
    out_paths = [str(proj_dir / output_file_rel)] if output_file_rel else []
    with unit_of_work(cat_dir):
        emit_event(
            kind="run.started",
            entity=[run_id],
            data={
                "id": run_id,
                "project_slug": "closing_test",
                "command": "python scripts/experiments/exp.py",
                "argv": ["python", "scripts/experiments/exp.py"],
                "git_hash": "a" * 40,
                "git_branch": "main",
                "git_dirty": git_dirty,
                "timestamp": ts_iso,
                "status": "running",
                "sidecar_path": sidecar_rel,
                "sidecar_sha256": sidecar_sha,
                "campaign_id": campaign_id,
            },
            cwd=proj_dir,
        )
        if output_file_rel:
            out_file = proj_dir / output_file_rel
            entries = [
                {
                    "path": str(out_file),
                    "relpath": output_file_rel,
                    "sha256": _sha256(out_file),
                    "size_bytes": out_file.stat().st_size,
                    "status": "present",
                }
            ]
            emit_event(
                kind="run.outputs_hashed",
                entity=[run_id],
                data={
                    "phase": "run_end",
                    "worktree_root": str(proj_dir),
                    "output_metadata": entries,
                },
                cwd=proj_dir,
            )
        emit_event(
            kind="run.finished",
            entity=[run_id],
            data={
                "id": run_id,
                "status": "completed",
                "outcome": outcome,
                "exit_code": 0,
                "output_paths": out_paths,
                "timestamp": ts_iso,
            },
            cwd=proj_dir,
        )
    return Run(
        id=run_id,
        project_slug="closing_test",
        command="python scripts/experiments/exp.py",
        argv=["python", "scripts/experiments/exp.py"],
        git_hash="a" * 40,
        git_branch="main",
        git_dirty=git_dirty,
        timestamp=ts,
        status="completed",
        exit_code=0,
        outcome=outcome,
        sidecar_path=sidecar_rel,
        sidecar_sha256=sidecar_sha,
        campaign_id=campaign_id,
        output_paths=out_paths,
    )


def _write_sidecar(proj_dir: Path, rel: str, hypothesis: str = "test hypothesis") -> tuple[Path, str]:
    sc = proj_dir / rel
    sc.parent.mkdir(parents=True, exist_ok=True)
    sc.write_text(
        f'[experiment]\nhypothesis = "{hypothesis}"\n'
        '[outcomes.pass]\ncondition = "ok == true"\ndecision = "accept"\n'
        '[result_schema]\nok = "bool"\n',
        encoding="utf-8",
    )
    return sc, _sha256(sc)


# ---------------------------------------------------------------------------
# Spec parsing & negative controls
# ---------------------------------------------------------------------------


def test_parse_closing_spec_supports_outcomes_and_expect_outcome():
    spec = parse_closing_spec(
        """
[manifest]
item = "AE-29"
ttl_hours = 12

[[run]]
sidecar = "scripts/a.bth.toml"
expect_outcome = ["pass", "marginal"]
min_runs = 2
outputs = true
campaign = "campaigns/c1.toml"

[[run]]
sidecar = "scripts/opt.bth.toml"
outcomes = ["chunk_complete"]
min_runs = 0
outputs = false
max_age_seconds = 300
"""
    )
    assert spec.item == "AE-29"
    assert spec.max_age_seconds == 12 * 3600.0
    assert len(spec.groups) == 2
    assert spec.groups[0].outcomes == ("pass", "marginal")
    assert spec.groups[0].min_runs == 2
    assert spec.groups[0].outputs is True
    assert spec.groups[1].outcomes == ("chunk_complete",)
    assert spec.groups[1].min_runs == 0
    assert spec.groups[1].outputs is False
    assert spec.groups[1].max_age_seconds == 300.0


@pytest.mark.parametrize(
    "bad_toml",
    [
        "[manifest]\nitem = 'x'\n",  # no [[run]]
        "[[run]]\nmin_runs = -1\n",  # negative min_runs
        "[[run]]\nmin_runs = true\n",  # bool min_runs
        "[[run]]\noutcomes = []\n",  # empty outcomes
        "[[run]]\noutcomes = ['pass']\nexpect_outcome = ['fail']\n",  # conflicting
        "[[run]]\noutputs = 'yes'\n",  # non-bool outputs
        "[[run]]\nttl_hours = -2\n",  # negative ttl
        "[[run]]\nttl_hours = true\n",  # bool ttl
        "[[run]]\nttl_hours = 1\nmax_age_seconds = 60\n",  # conflicting ttl keys
        "[[run]\nbroken = [",  # malformed TOML
    ],
)
def test_parse_closing_spec_rejects_invalid_specs(bad_toml: str):
    with pytest.raises(ClosingSpecError):
        parse_closing_spec(bad_toml)


def test_load_closing_spec_missing_file_raises(tmp_path: Path):
    with pytest.raises(ClosingSpecError):
        load_closing_spec(tmp_path / "does_not_exist.toml")


# ---------------------------------------------------------------------------
# Key #6871 semantics: min_runs=0 empty skip vs populated fail-closed
# ---------------------------------------------------------------------------


def test_min_runs_zero_empty_group_skips_ttl_and_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, req_sha = _write_sidecar(proj_dir, "scripts/req.bth.toml")
    _write_sidecar(proj_dir, "scripts/opt_shard.bth.toml")
    out_file = proj_dir / "outputs" / "req.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"ok": true}\n', encoding="utf-8")

    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_req_001",
        sidecar_rel="scripts/req.bth.toml",
        sidecar_sha=req_sha,
        outcome="pass",
        timestamp=now - timedelta(minutes=10),
        output_file_rel="outputs/req.json",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[manifest]
item = "AE-6871"

[[run]]
sidecar = "scripts/req.bth.toml"
expect_outcome = ["pass"]
min_runs = 1
outputs = true
ttl_hours = 1

[[run]]
sidecar = "scripts/opt_shard.bth.toml"
expect_outcome = ["chunk_complete"]
min_runs = 0
outputs = true
ttl_hours = 1
""",
        encoding="utf-8",
    )

    seen_contexts: list[ClosingApprovalContext] = []

    def recorder_approval(ctx: ClosingApprovalContext) -> ApprovalCheckResult:
        seen_contexts.append(ctx)
        return ApprovalCheckResult(ok=True)

    report = verify_closing(
        spec_path,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        now=now,
        approval_checker=recorder_approval,
        raise_on_error=True,
    )
    assert report.ok is True
    assert report.skipped_empty_optional_groups == 1
    assert report.groups[0].status == "passed"
    assert report.groups[0].ttl_checked is True
    assert report.groups[0].outputs_checked is True
    assert report.groups[0].approval_checked is True
    assert report.groups[1].status == "skipped_empty_optional"
    assert report.groups[1].matched_count == 0
    assert report.groups[1].skipped_ttl is True
    assert report.groups[1].ttl_checked is False
    assert report.groups[1].outputs_checked is False
    assert report.groups[1].approval_checked is False
    # Approval hook called only for the populated group, not the empty min_runs=0 group
    assert [c.group_index for c in seen_contexts] == [0]
    reset_writers_for_test()


def test_min_runs_zero_populated_group_still_fails_closed_on_ttl_outputs_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, opt_sha = _write_sidecar(proj_dir, "scripts/opt.bth.toml")
    out_file = proj_dir / "outputs" / "opt.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"ok": true}\n', encoding="utf-8")

    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_opt_expired",
        sidecar_rel="scripts/opt.bth.toml",
        sidecar_sha=opt_sha,
        outcome="chunk_complete",
        timestamp=now - timedelta(hours=3),  # exceeds ttl_hours = 1
        output_file_rel="outputs/opt.json",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/opt.bth.toml"
expect_outcome = ["chunk_complete"]
min_runs = 0
outputs = true
ttl_hours = 1
""",
        encoding="utf-8",
    )

    # 1. Populated min_runs=0 group MUST refuse expired TTL
    with pytest.raises(ClosingTtlExpiredError):
        verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir, now=now, raise_on_error=True)

    # 2. Within TTL, but drift the output file -> MUST refuse outputs integrity
    out_file.write_text('{"ok": false, "tampered": true}\n', encoding="utf-8")
    with pytest.raises(ClosingOutputsError):
        verify_closing(
            spec_path,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            now=now - timedelta(hours=2, minutes=30),
            raise_on_error=True,
        )

    # 3. Restore output file, mutate sidecar on disk -> MUST refuse sidecar binding
    out_file.write_text('{"ok": true}\n', encoding="utf-8")
    (proj_dir / "scripts/opt.bth.toml").write_text('[experiment]\nhypothesis = "edited"\n', encoding="utf-8")
    with pytest.raises(ClosingVerificationError):
        verify_closing(
            spec_path,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            now=now - timedelta(hours=2, minutes=30),
            raise_on_error=True,
        )
    reset_writers_for_test()


def test_min_runs_positive_refuses_when_under_threshold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, sc_sha = _write_sidecar(proj_dir, "scripts/req.bth.toml")

    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_req_one",
        sidecar_rel="scripts/req.bth.toml",
        sidecar_sha=sc_sha,
        outcome="pass",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/req.bth.toml"
expect_outcome = ["pass"]
min_runs = 2
outputs = false
""",
        encoding="utf-8",
    )

    report = verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir)
    assert report.ok is False
    assert report.error_code == BathosErrorCode.CLOSING_MIN_RUNS_NOT_MET.value
    assert report.groups[0].matched_count == 1
    with pytest.raises(ClosingMinRunsError):
        verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True)
    reset_writers_for_test()


def test_outputs_hash_integrity_refuses_missing_reference_and_legacy_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Legacy warm/cool catalog test (outputs = true, drifted file, missing hashes)
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=False)
    _, sc_sha = _write_sidecar(proj_dir, "scripts/leg.bth.toml")
    out_file = proj_dir / "out.txt"
    out_file.write_text("clean\n", encoding="utf-8")

    r = Run(
        id="run_legacy_1",
        project_slug="closing_test",
        command="python scripts/leg.py",
        argv=["python", "scripts/leg.py"],
        git_hash="b" * 40,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        sidecar_path="scripts/leg.bth.toml",
        sidecar_sha256=sc_sha,
        output_paths=[str(out_file)],
    )
    write_run(r, cat_dir)
    compact(cat_dir)

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/leg.bth.toml"
min_runs = 1
outputs = true
""",
        encoding="utf-8",
    )

    assert verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir).ok is True

    # Tamper output -> refuse
    out_file.write_text("drifted\n", encoding="utf-8")
    with pytest.raises(ClosingOutputsError):
        verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True)

    # Run with no output hashes at all -> refuse when outputs = true
    r_no_out = Run(
        id="run_legacy_no_out",
        project_slug="closing_test",
        command="python scripts/leg.py",
        argv=["python", "scripts/leg.py"],
        git_hash="b" * 40,
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        outcome="pass",
        sidecar_path="scripts/leg.bth.toml",
        sidecar_sha256=sc_sha,
        output_paths=[],
    )
    write_run(r_no_out, cat_dir)
    compact(cat_dir)
    with pytest.raises(ClosingOutputsError):
        verify_closing(
            spec_path,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            run_ids=["run_legacy_no_out"],
            raise_on_error=True,
        )


def test_campaign_binding_and_approval_checker_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, sc_sha = _write_sidecar(proj_dir, "scripts/exp.bth.toml")
    camp_toml = proj_dir / "campaigns" / "c_confirm.toml"
    camp_toml.parent.mkdir(parents=True, exist_ok=True)
    camp_toml.write_text('campaign_id = "camp_1234"\ncampaign_mode = "confirmation"\n', encoding="utf-8")

    # Seed one run in wrong campaign and one in matching campaign
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_other_camp",
        sidecar_rel="scripts/exp.bth.toml",
        sidecar_sha=sc_sha,
        campaign_id="camp_other",
    )
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_good_camp",
        sidecar_rel="scripts/exp.bth.toml",
        sidecar_sha=sc_sha,
        campaign_id="camp_1234",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/exp.bth.toml"
campaign = "campaigns/c_confirm.toml"
min_runs = 1
outputs = false
""",
        encoding="utf-8",
    )

    def reject_approval(ctx: ClosingApprovalContext) -> ApprovalCheckResult:
        assert ctx.group.campaign == "campaigns/c_confirm.toml"
        assert [r.id for r in ctx.matched_runs] == ["run_good_camp"]
        return ApprovalCheckResult(ok=False, reason="missing OWNER gate entry")

    with pytest.raises(ClosingApprovalError, match="missing OWNER gate entry"):
        verify_closing(
            spec_path,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            approval_checker=reject_approval,
            raise_on_error=True,
        )

    ok_report = verify_closing(
        spec_path,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        approval_checker=lambda _ctx: True,
    )
    assert ok_report.ok is True
    assert ok_report.groups[0].matched_run_ids == ["run_good_camp"]
    reset_writers_for_test()


# ---------------------------------------------------------------------------
# 1-unit closing dry-run (verify_closing_dry_run & run_closing_dry_run)
# ---------------------------------------------------------------------------


def test_verify_closing_dry_run_scales_min_runs_and_preserves_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, sc_sha = _write_sidecar(proj_dir, "scripts/sweep.bth.toml")
    _write_sidecar(proj_dir, "scripts/opt.bth.toml")

    out_file = proj_dir / "outputs" / "sweep.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"ok": true}\n', encoding="utf-8")

    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_dry_1",
        sidecar_rel="scripts/sweep.bth.toml",
        sidecar_sha=sc_sha,
        outcome="pass",
        timestamp=now - timedelta(minutes=5),
        output_file_rel="outputs/sweep.json",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/sweep.bth.toml"
min_runs = 50
outputs = true
ttl_hours = 2

[[run]]
sidecar = "scripts/opt.bth.toml"
min_runs = 0
outputs = true
ttl_hours = 2
""",
        encoding="utf-8",
    )

    # Full closing fails because 1 < 50
    with pytest.raises(ClosingMinRunsError):
        verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir, now=now, raise_on_error=True)

    # 1-unit dry-run passes (50 -> 1, 0 stays 0)
    dry_report = verify_closing_dry_run(
        spec_path, catalog_dir=cat_dir, project_root=proj_dir, now=now, raise_on_error=True
    )
    assert dry_report.ok is True
    assert dry_report.dry_run is True
    assert dry_report.groups[0].min_runs == 1
    assert dry_report.groups[1].status == "skipped_empty_optional"

    # Negative control: drifted output still refuses in dry-run!
    out_file.write_text('{"ok": false}\n', encoding="utf-8")
    with pytest.raises(ClosingOutputsError):
        verify_closing_dry_run(
            spec_path, catalog_dir=cat_dir, project_root=proj_dir, now=now, raise_on_error=True
        )
    reset_writers_for_test()


def test_run_closing_dry_run_executes_smoke_script_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    monkeypatch.chdir(proj_dir)

    exp_dir = proj_dir / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    script = exp_dir / "smoke_unit.py"
    script.write_text(
        """
import json, os
from pathlib import Path

out_dir = Path("outputs")
out_dir.mkdir(exist_ok=True)
(out_dir / "smoke.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
res_path = os.environ.get("BTH_RESULTS_PATH")
if res_path:
    Path(res_path).write_text(json.dumps({"ok": True}), encoding="utf-8")
""",
        encoding="utf-8",
    )
    sidecar = exp_dir / "smoke_unit.bth.toml"
    sidecar.write_text(
        """
[experiment]
hypothesis = "1-unit smoke produces valid output"

[outcomes.pass]
condition = "ok == true"
decision = "proceed to sweep"
reasoning = "Smoke output produced and validated"

[outcomes.fail]
condition = "ok != true"
decision = "debug smoke"
reasoning = "Smoke output failed validation"
is_residual = true

[result_schema]
ok = "bool"

[outputs]
roots = ["outputs/smoke.json"]
""",
        encoding="utf-8",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[manifest]
item = "AE-DRYRUN"

[[run]]
sidecar = "scripts/experiments/smoke_unit.bth.toml"
expect_outcome = ["pass"]
min_runs = 25
outputs = true
ttl_hours = 1
""",
        encoding="utf-8",
    )

    res = run_closing_dry_run(
        spec_path,
        script_path=script,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        project_slug="closing_test",
        raise_on_error=True,
    )
    assert res.ok is True
    assert res.executed is True
    assert res.exit_code == 0
    assert res.run_id is not None
    assert res.report is not None
    assert res.report.ok is True
    assert res.report.dry_run is True
    assert res.report.groups[0].outputs_checked is True
    assert res.report.groups[0].ttl_checked is True

    # Negative control: missing script fails closed
    with pytest.raises(ClosingDryRunError):
        run_closing_dry_run(
            spec_path,
            script_path=exp_dir / "missing.py",
            catalog_dir=cat_dir,
            project_root=proj_dir,
            raise_on_error=True,
        )
    reset_writers_for_test()


# ---------------------------------------------------------------------------
# CLI & MCP surface tests
# ---------------------------------------------------------------------------


def test_cli_and_mcp_closing_verify_and_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cat_dir, proj_dir, token = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    monkeypatch.chdir(proj_dir)

    _, sc_sha = _write_sidecar(proj_dir, "scripts/cli_exp.bth.toml")
    out_file = proj_dir / "outputs" / "cli.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"ok": true}\n', encoding="utf-8")

    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_cli_001",
        sidecar_rel="scripts/cli_exp.bth.toml",
        sidecar_sha=sc_sha,
        outcome="pass",
        output_file_rel="outputs/cli.json",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[manifest]
item = "AE-CLI"

[[run]]
sidecar = "scripts/cli_exp.bth.toml"
min_runs = 1
outputs = true
ttl_hours = 24
""",
        encoding="utf-8",
    )

    # CLI verify pass (--json)
    cli_ok = runner.invoke(
        app,
        [
            "closing",
            "verify",
            str(spec_path),
            "--catalog-dir",
            str(cat_dir),
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert cli_ok.exit_code == 0, cli_ok.output
    payload = json.loads(cli_ok.output)
    assert payload["ok"] is True
    assert payload["total_matched_runs"] == 1

    # CLI dry-run pass (against existing catalog run)
    cli_dry = runner.invoke(
        app,
        [
            "closing",
            "dry-run",
            str(spec_path),
            "--run-id",
            "run_cli_001",
            "--catalog-dir",
            str(cat_dir),
            "--project-root",
            str(proj_dir),
            "--json",
        ],
    )
    assert cli_dry.exit_code == 0, cli_dry.output
    dry_payload = json.loads(cli_dry.output)
    assert dry_payload["ok"] is True
    assert dry_payload["report"]["dry_run"] is True

    # MCP verify pass
    mcp_ok = asyncio.run(
        mcp_closing_verify_tool(
            spec_path=str(spec_path),
            catalog_dir=str(cat_dir),
            project_root=str(proj_dir),
            json_output=True,
        )
    )
    assert mcp_ok["ok"] is True
    assert mcp_ok["error_code"] is None

    # MCP dry-run rejects without write token, passes with token
    mcp_no_tok = asyncio.run(
        mcp_closing_dry_run_tool(
            spec_path=str(spec_path),
            run_id="run_cli_001",
            catalog_dir=str(cat_dir),
            project_root=str(proj_dir),
        )
    )
    assert mcp_no_tok["ok"] is False
    assert mcp_no_tok["error_code"] == BathosErrorCode.AUTH_ERROR.value

    mcp_with_tok = asyncio.run(
        mcp_closing_dry_run_tool(
            spec_path=str(spec_path),
            run_id="run_cli_001",
            catalog_dir=str(cat_dir),
            project_root=str(proj_dir),
            token=token,
        )
    )
    assert mcp_with_tok["ok"] is True

    # Negative control: tamper output -> CLI exits non-zero & MCP returns CLOSING_OUTPUTS_INVALID
    out_file.write_text("tampered\n", encoding="utf-8")
    cli_fail = runner.invoke(
        app,
        [
            "closing",
            "verify",
            str(spec_path),
            "--catalog-dir",
            str(cat_dir),
            "--project-root",
            str(proj_dir),
        ],
    )
    assert cli_fail.exit_code != 0

    mcp_fail = asyncio.run(
        mcp_closing_verify_tool(
            spec_path=str(spec_path),
            catalog_dir=str(cat_dir),
            project_root=str(proj_dir),
        )
    )
    assert mcp_fail["ok"] is False
    assert mcp_fail["error_code"] == BathosErrorCode.CLOSING_OUTPUTS_INVALID.value
    assert mcp_fail["resolution_hint"]
    reset_writers_for_test()


# ---------------------------------------------------------------------------
# Review-remediation regression & negative-control tests
# ---------------------------------------------------------------------------


def test_manifest_campaign_inherited_by_groups_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    # A repository with no remote (#4272): the finding dry run is then a no_remote run, not outside git.
    subprocess.run(["git", "init", "-q", str(proj_dir)], check=True)
    monkeypatch.chdir(proj_dir)

    exp_dir = proj_dir / "scripts" / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    script = exp_dir / "camp_smoke.py"
    script.write_text(
        """
import json, os
from pathlib import Path

res_path = os.environ.get("BTH_RESULTS_PATH")
if res_path:
    Path(res_path).write_text(json.dumps({"ok": True}), encoding="utf-8")
""",
        encoding="utf-8",
    )
    sc_path = exp_dir / "camp_smoke.bth.toml"
    sc_path.write_text(
        """
[experiment]
hypothesis = "manifest campaign is inherited"

[outcomes.pass]
condition = "ok == true"
decision = "accept"
reasoning = "Passed smoke check"

[outcomes.fail]
condition = "ok != true"
decision = "reject"
reasoning = "Failed smoke check"
is_residual = true

[result_schema]
ok = "bool"
""",
        encoding="utf-8",
    )
    sc_sha = _sha256(sc_path)

    from bathos.campaigns import create_campaign

    with unit_of_work(cat_dir):
        camp = create_campaign(
            None,
            name="shared_camp",
            project_slug="closing_test",
            mode="exploration",
            catalog_dir=cat_dir,
            cwd=proj_dir,
        )

    camp_toml = proj_dir / "campaigns" / "shared.toml"
    camp_toml.parent.mkdir(parents=True, exist_ok=True)
    camp_toml.write_text(f'campaign_id = "{camp.id}"\n', encoding="utf-8")

    # Seed a run under a different campaign -> MUST NOT satisfy [manifest].campaign
    _seed_log_run(
        cat_dir,
        proj_dir,
        run_id="run_wrong_camp",
        sidecar_rel="scripts/experiments/camp_smoke.bth.toml",
        sidecar_sha=sc_sha,
        campaign_id="camp_other",
    )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[manifest]
item = "AE-CAMP-INHERIT"
campaign = "campaigns/shared.toml"

[[run]]
sidecar = "scripts/experiments/camp_smoke.bth.toml"
expect_outcome = ["pass"]
min_runs = 1
outputs = false
""",
        encoding="utf-8",
    )

    # Wrong-campaign run cannot satisfy inherited [manifest].campaign
    with pytest.raises(ClosingMinRunsError):
        verify_closing(spec_path, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True)

    # Now execute 1-unit closing dry-run -> inherits [manifest].campaign and passes
    dry_res = run_closing_dry_run(
        spec_path,
        script_path=script,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        project_slug="closing_test",
        raise_on_error=True,
    )
    assert dry_res.ok is True
    assert dry_res.report is not None
    assert dry_res.report.groups[0].campaign == "campaigns/shared.toml"

    seen_campaigns: list[str | None] = []

    def check_ctx(ctx: ClosingApprovalContext) -> bool:
        seen_campaigns.append(ctx.group.campaign)
        return True

    ok_rep = verify_closing(
        spec_path,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        approval_checker=check_ctx,
        raise_on_error=True,
    )
    assert ok_rep.ok is True
    assert ok_rep.groups[0].campaign == "campaigns/shared.toml"
    assert ok_rep.groups[0].matched_run_ids == [dry_res.run_id]
    assert seen_campaigns == ["campaigns/shared.toml"]
    reset_writers_for_test()


def test_missing_campaign_toml_path_fails_closed_even_when_min_runs_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _write_sidecar(proj_dir, "scripts/opt.bth.toml")

    # Even with an empty catalog and min_runs = 0, a missing .toml campaign path MUST fail closed.
    spec_group_missing = proj_dir / "closing_missing_grp.toml"
    spec_group_missing.write_text(
        """
[[run]]
sidecar = "scripts/opt.bth.toml"
campaign = "campaigns/does_not_exist.toml"
min_runs = 0
outputs = false
""",
        encoding="utf-8",
    )

    rep = verify_closing(spec_group_missing, catalog_dir=cat_dir, project_root=proj_dir)
    assert rep.ok is False
    assert rep.error_code == BathosErrorCode.CLOSING_VERIFICATION_FAILED.value
    assert "does_not_exist.toml" in "; ".join(rep.errors)
    with pytest.raises(ClosingVerificationError, match="does_not_exist.toml"):
        verify_closing(
            spec_group_missing, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True
        )

    # Same fail-closed behavior when missing campaign path is declared on [manifest]
    spec_manifest_missing = proj_dir / "closing_missing_manifest.toml"
    spec_manifest_missing.write_text(
        """
[manifest]
campaign = "campaigns/missing_manifest.toml"

[[run]]
sidecar = "scripts/opt.bth.toml"
min_runs = 0
outputs = false
""",
        encoding="utf-8",
    )
    with pytest.raises(ClosingVerificationError, match="missing_manifest.toml"):
        verify_closing(
            spec_manifest_missing, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True
        )
    reset_writers_for_test()


def test_project_slug_filter_symmetric_across_catalog_and_explicit_run_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    _, sc_a_sha = _write_sidecar(proj_dir, "scripts/a.bth.toml")
    _, sc_b_sha = _write_sidecar(proj_dir, "scripts/b.bth.toml")

    def seed_proj_run(run_id: str, slug: str, sc_rel: str, sc_sha: str) -> None:
        with unit_of_work(cat_dir):
            emit_event(
                kind="run.started",
                entity=[run_id],
                data={
                    "id": run_id,
                    "project_slug": slug,
                    "command": "python scripts/exp.py",
                    "argv": ["python", "scripts/exp.py"],
                    "git_hash": "a" * 40,
                    "git_branch": "main",
                    "git_dirty": False,
                    "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "status": "running",
                    "sidecar_path": sc_rel,
                    "sidecar_sha256": sc_sha,
                },
                cwd=proj_dir,
            )
            emit_event(
                kind="run.finished",
                entity=[run_id],
                data={
                    "id": run_id,
                    "status": "completed",
                    "outcome": "pass",
                    "exit_code": 0,
                    "output_paths": [],
                },
                cwd=proj_dir,
            )

    seed_proj_run("run_alpha", "proj_alpha", "scripts/a.bth.toml", sc_a_sha)
    seed_proj_run("run_beta", "proj_beta", "scripts/b.bth.toml", sc_b_sha)

    # 1. [manifest].project_slug = "proj_alpha" must filter BOTH catalog queries and explicit run_ids
    spec_single = proj_dir / "closing_proj.toml"
    spec_single.write_text(
        """
[manifest]
project_slug = "proj_alpha"

[[run]]
sidecar = "scripts/b.bth.toml"
min_runs = 1
outputs = false
""",
        encoding="utf-8",
    )
    with pytest.raises(ClosingMinRunsError):
        verify_closing(spec_single, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True)
    with pytest.raises(ClosingVerificationError):
        verify_closing(
            spec_single,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            run_ids=["run_beta"],
            raise_on_error=True,
        )

    # 2. Group-level project_slug overrides [manifest].project_slug cleanly in catalog query mode,
    #    while caller project_slug override still filters both modes symmetrically.
    spec_mixed = proj_dir / "closing_mixed_proj.toml"
    spec_mixed.write_text(
        """
[manifest]
project_slug = "proj_alpha"

[[run]]
sidecar = "scripts/a.bth.toml"
min_runs = 1
outputs = false

[[run]]
sidecar = "scripts/b.bth.toml"
project_slug = "proj_beta"
min_runs = 1
outputs = false
""",
        encoding="utf-8",
    )
    mixed_ok = verify_closing(
        spec_mixed, catalog_dir=cat_dir, project_root=proj_dir, raise_on_error=True
    )
    assert mixed_ok.ok is True
    assert mixed_ok.groups[0].matched_run_ids == ["run_alpha"]
    assert mixed_ok.groups[1].matched_run_ids == ["run_beta"]

    # Caller override project_slug="proj_alpha" refuses run_beta in BOTH run_ids=None and run_ids=[...]
    with pytest.raises(ClosingMinRunsError):
        verify_closing(
            spec_mixed,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            project_slug="proj_alpha",
            raise_on_error=True,
        )
    with pytest.raises(ClosingVerificationError):
        verify_closing(
            spec_mixed,
            catalog_dir=cat_dir,
            project_root=proj_dir,
            project_slug="proj_alpha",
            run_ids=["run_alpha", "run_beta"],
            raise_on_error=True,
        )
    reset_writers_for_test()


def test_verify_closing_with_closing_approval_checker_min_runs_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """End-to-end integration of `bathos.approval.closing_approval_checker` with `verify_closing`."""
    import subprocess

    from bathos.approval import (
        approve_batch_request,
        build_approval_request,
        closing_approval_checker,
    )

    cat_dir, proj_dir, _ = _init_project_env(tmp_path, monkeypatch, log_mode=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=proj_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Owner User"], cwd=proj_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "owner@example.com"], cwd=proj_dir, check=True, capture_output=True)

    (proj_dir / "scripts" / "experiments").mkdir(parents=True, exist_ok=True)
    (proj_dir / "scripts" / "experiments" / "exp.py").write_text("print('ok')\n", encoding="utf-8")
    sc_path = proj_dir / "scripts" / "experiments" / "exp.bth.toml"
    sc_path.write_text(
        '[experiment]\nhypothesis = "h"\nscript_path = "scripts/experiments/exp.py"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    (proj_dir / "scripts" / "opt.bth.toml").write_text(
        '[experiment]\nhypothesis = "opt"\n'
        '[outcomes.pass]\ncondition = "x > 0"\ndecision = "ok"\n'
        '[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    (proj_dir / "campaigns").mkdir(parents=True, exist_ok=True)
    camp_path = proj_dir / "campaigns" / "camp_close.toml"
    camp_path.write_text(
        'campaign_id = "camp_close"\n'
        'approval_batch = "close_batch"\n'
        'campaign_mode = "confirmation"\n'
        'confirmatory = true\n'
        'sidecars = ["scripts/experiments/exp.bth.toml"]\n',
        encoding="utf-8",
    )
    (proj_dir / "campaigns" / "approvals" / "gates").mkdir(parents=True, exist_ok=True)
    (proj_dir / "campaigns" / "approvals" / "gates" / "OWNER").write_text(
        "Owner User <owner@example.com>\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=proj_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj_dir, check=True, capture_output=True)

    build_approval_request([camp_path], repo_root=proj_dir)
    approve_batch_request(
        "close_batch",
        repo_root=proj_dir,
        interactive_tty=True,
        prompt_fn=lambda _: "approve close_batch",
        output_fn=lambda _: None,
    )
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=proj_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    now = datetime.now(UTC)
    with unit_of_work(cat_dir):
        emit_event(
            kind="run.started",
            entity=["run_approved"],
            data={
                "id": "run_approved",
                "project_slug": "closing_test",
                "command": "python scripts/experiments/exp.py",
                "argv": ["python", "scripts/experiments/exp.py"],
                "git_hash": head_sha,
                "git_branch": "main",
                "git_dirty": False,
                "timestamp": now.isoformat().replace("+00:00", "Z"),
                "status": "running",
                "sidecar_path": "scripts/experiments/exp.bth.toml",
                "sidecar_sha256": _sha256(sc_path),
                "campaign_id": "camp_close",
            },
            cwd=proj_dir,
        )
        emit_event(
            kind="run.finished",
            entity=["run_approved"],
            data={
                "id": "run_approved",
                "status": "completed",
                "outcome": "pass",
                "exit_code": 0,
                "output_paths": [],
                "timestamp": now.isoformat().replace("+00:00", "Z"),
            },
            cwd=proj_dir,
        )

    spec_path = proj_dir / "closing.toml"
    spec_path.write_text(
        """
[[run]]
sidecar = "scripts/experiments/exp.bth.toml"
campaign = "camp_close"
expect_outcome = ["pass"]
min_runs = 1
outputs = false

[[run]]
sidecar = "scripts/opt.bth.toml"
campaign = "unapproved_opt"
expect_outcome = ["pass"]
min_runs = 0
outputs = false
""",
        encoding="utf-8",
    )

    rep = verify_closing(
        spec_path,
        catalog_dir=cat_dir,
        project_root=proj_dir,
        now=now,
        approval_checker=closing_approval_checker,
        raise_on_error=True,
    )
    assert rep.ok is True
    assert rep.groups[0].approval_checked is True
    assert rep.groups[1].status == "skipped_empty_optional"
    assert rep.groups[1].approval_checked is False
    reset_writers_for_test()

