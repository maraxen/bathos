"""Tests for WP51: claim binding through the parity-attestation path (spec 261123 §3.13, WP51)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pytest

from bathos.campaigns import CampaignError, add_run_to_campaign, conclude_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import (
    attest_parity,
    parity_confound_check,
    parse_claim,
    register_claim,
    untested_assumptions,
    validate_claim,
)
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.mcp import claim_attest_parity
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import grade_parity_record
from bathos.parity.register import register_parity_record
from bathos.parity.schema import compute_cell_id
from bathos.schema import Run
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import install_declare_seed, render_test_declaration

runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _init_git_repo(repo_dir: Path) -> str:
    env = _git_env()
    subprocess.run(["git", "init"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), env=env, check=True)
    (repo_dir / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "f.txt"], cwd=str(repo_dir), env=env, check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _cell_id_from_decl(decl: Mapping[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


def _make_claim_text(
    *,
    parity_line: str = 'parity_record = ""',
    decision_scope_block: str = "",
) -> str:
    return (
        "[claim]\n"
        'headline = "WP51 parity record claim"\n'
        'kill_condition = "parity fails or effect vanishes"\n'
        "kill_condition_satisfiable_by_null = false\n"
        'regime = "standard toy"\n'
        f"{decision_scope_block}\n"
        "[[hypotheses]]\n"
        'id = "H_primary"\n'
        'label = "Implementation reproduces reference"\n\n'
        "[[hypotheses]]\n"
        'id = "H_null"\n'
        'label = "Null hypothesis"\n\n'
        "[[assumptions]]\n"
        'id = "A_claim"\n'
        'label = "Claim baseline assumption"\n'
        'status = "tested"\n\n'
        "[[confounds]]\n"
        'id = "C_parity"\n'
        'label = "Reference parity confound"\n'
        "[confounds.reference_parity]\n"
        'reference_paper = "Example 2026"\n'
        f"{parity_line}\n\n"
        "[[claim.discriminability]]\n"
        'hypothesis_a = "H_primary"\n'
        'hypothesis_b = "H_null"\n'
        'planned_run_label = "main"\n'
        'predicted_outcome = "discriminates"\n\n'
        "[claim.union_gate]\n"
        "[[claim.union_gate.clauses]]\n"
        'id = "C_main"\n'
        'description = "Main discrimination clause"\n'
        'hypothesis_ids = ["H_primary", "H_null"]\n'
    )


def _setup_parity_workspace(
    tmp_path: Path,
    *,
    record_id: str = "demo-wp51-v1",
    mode: str = "confirmatory",
    extra_toml: str = "",
    ours_scores: list[float] | None = None,
    ref_scores: list[float] | None = None,
    do_register: bool = True,
    with_grade: bool = True,
) -> dict[str, Any]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")

    store = tmp_path / "parity_store"
    store.mkdir(parents=True, exist_ok=True)
    cat = tmp_path / "catalog"
    init_catalog(cat)

    raw_toml = render_test_declaration(record_id, impl_name="demo-impl")
    if mode != "confirmatory":
        raw_toml = raw_toml.replace('mode = "confirmatory"', f'mode = "{mode}"')
    raw_toml = raw_toml.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "upstream_live"\n'
        'identity = { repo = "https://github.com/bathos-tests/ref", '
        'commit = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f" }',
    )
    raw_toml = without_declared_frameworks(raw_toml)
    raw_toml = raw_toml.replace('data_tier = "production_shape"', 'data_tier = "toy"')
    raw_toml = raw_toml.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
    if extra_toml:
        raw_toml += "\n" + extra_toml

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw_toml, encoding="utf-8")
    decl = tomllib.loads(raw_toml)
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    declare_parity_record(decl_path, parity_store=store)

    ev_run_id = "r-ev-1"
    cid = _cell_id_from_decl(decl)
    write_run(
        Run(
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            id=ev_run_id,
            exit_code=0,
            status="completed",
            outcome="pass",
        ),
        cat,
    )
    ours_arr = {"scores": np.array(ours_scores or [1.0, 2.0], dtype=np.float32)}
    ref_arr = {"scores": np.array(ref_scores or [1.0, 2.0], dtype=np.float32)}
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cid,
        run_id=ev_run_id,
        ours_arrays=ours_arr,
        reference_arrays=ref_arr,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=keyed_both_sides(store, ev_run_id, ours_arrays=ours_arr, ref_arrays=ref_arr),
        witnesses={
            "reference_checkout": {
                "commit": "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f",
                "dirty": False,
                "status": "ok",
            }
        },
        ref_env_blob_sha256=complete_reference_env_blob(store),
    )
    seed_passing_nc(store, cat, record_id, "score-main", decl_sha=decl_sha, project_slug="demo")

    graded = None
    reg_res = None
    if with_grade:
        graded = grade_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            as_of="2026-11-30T12:00:00Z",
            track_run=False,
        )
        if do_register:
            reg_res = register_parity_record(
                decl_path,
                result_path=graded.result_path,
                parity_store=store,
                catalog_dir=cat,
            )

    compact(cat)
    return {
        "repo": repo,
        "store": store,
        "cat": cat,
        "decl_path": decl_path,
        "decl_sha": decl_sha,
        "record_ref": f"{record_id}@{decl_sha[:12]}",
        "record_id": record_id,
        "graded": graded,
        "reg_res": reg_res,
        "cell_id": cid,
    }


def _create_claim_campaign(
    ws: Path,
    cat: Path,
    *,
    claim_text: str,
    mode: str = "confirmation",
    with_member_run: bool = True,
    member_meta: dict[str, Any] | None = None,
) -> tuple[duckdb.DuckDBPyConnection, str, Path]:
    claim_dir = ws / ".bth" / "claims"
    claim_dir.mkdir(parents=True, exist_ok=True)
    claim_path = claim_dir / "test.claim.toml"
    claim_path.write_text(claim_text, encoding="utf-8")

    sidecar_path = ws / "main_exp.bth.toml"
    sidecar_path.write_text(
        '[experiment]\n'
        'stage_name = "confirmatory"\n'
        'hypothesis = "WP51 main"\n'
        '[outcomes.pass]\n'
        'condition = "ok == true"\n'
        'decision = "keep"\n'
        "is_residual = false\n"
        '[outcomes.fail]\n'
        'condition = "ok == false"\n'
        'decision = "reject"\n'
        "is_residual = true\n"
        "[breakdown]\n"
        'aggregate = "worst_case"\n'
        'metric = "ok"\n',
        encoding="utf-8",
    )

    db = duckdb.connect(str(cat / "bathos.db"))
    camp = create_campaign(db, name="wp51-camp", project_slug="demo", mode=mode, catalog_dir=cat)
    register_claim(claim_path, camp.id, db, ws, catalog_dir=cat)

    if with_member_run:
        run_ts = datetime.fromisoformat(camp.started_at) + timedelta(minutes=2)
        run = Run(
            project_slug="demo",
            command="python main_exp.py",
            argv=["python", "main_exp.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            timestamp=run_ts,
            status="completed",
            exit_code=0,
            outcome="pass",
            sidecar_path=str(sidecar_path),
            sidecar_sha256=hashlib.sha256(sidecar_path.read_bytes()).hexdigest(),
            epistemic_class="confirmatory",
            claim_discriminates=json.dumps(["H_primary", "H_null"]),
            metadata=json.dumps(member_meta or {"ok": True}),
        )
        write_run(run, cat)
        db.close()
        compact(cat)
        db = duckdb.connect(str(cat / "bathos.db"))
        add_run_to_campaign(db, camp.id, run.id, catalog_dir=cat, cwd=ws)

    return db, camp.id, claim_path


class TestWP51AcceptanceAndNC:
    def test_acceptance_passes_record_attest_validate_and_conclude(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(),
        )
        try:
            attest_parity(
                cid,
                db=db,
                workspace_root=fx["repo"],
                parity_record=fx["record_ref"],
                parity_store=fx["store"],
                catalog_dir=fx["cat"],
            )
            assert f'parity_record = "{fx["record_ref"]}"' in claim_path.read_text(encoding="utf-8")

            parsed = parse_claim(claim_path)
            vres = validate_claim(parsed, db=db, workspace_root=fx["repo"], catalog_dir=fx["cat"], campaign_id=cid)
            assert vres.ok, [e.message for e in vres.errors]

            pchk = parity_confound_check(claim_path, db, campaign_id=cid, parity_store=fx["store"])
            assert pchk["confounds"][0]["status"] == "controlled"
            assert pchk["confounds"][0]["flagged"] is False

            conclude_campaign(db, cid, "pass", "Confirmed with PASSES parity record", workspace_root=fx["repo"], catalog_dir=fx["cat"])
            row = db.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [cid]).fetchone()
            assert row is not None and row[0] == "pass"
        finally:
            db.close()

    def test_cli_and_mcp_attest_parity_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fx_cli = _setup_parity_workspace(tmp_path / "cli", record_id="demo-cli-v1")
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx_cli["store"]))
        db_cli, cid_cli, cp_cli = _create_claim_campaign(
            fx_cli["repo"],
            fx_cli["cat"],
            claim_text=_make_claim_text(parity_line='parity_run_id = ""'),
            with_member_run=False,
        )
        db_cli.close()
        res_cli = runner.invoke(
            app,
            [
                "campaign",
                "attest-parity",
                cid_cli,
                "--parity-record",
                fx_cli["record_ref"],
                "--parity-store",
                str(fx_cli["store"]),
                "--catalog-dir",
                str(fx_cli["cat"]),
                "--workspace-root",
                str(fx_cli["repo"]),
            ],
        )
        assert res_cli.exit_code == 0, res_cli.output
        assert f'parity_record = "{fx_cli["record_ref"]}"' in cp_cli.read_text(encoding="utf-8")

        fx_mcp = _setup_parity_workspace(tmp_path / "mcp", record_id="demo-mcp-v1")
        from bathos.mcp_auth import get_or_create_token

        monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
        token = get_or_create_token()
        db_mcp, cid_mcp, cp_mcp = _create_claim_campaign(
            fx_mcp["repo"],
            fx_mcp["cat"],
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        db_mcp.close()
        mcp_res = asyncio.run(
            claim_attest_parity(
                campaign_id=cid_mcp,
                parity_record=fx_mcp["record_ref"],
                parity_store=str(fx_mcp["store"]),
                catalog_dir=str(fx_mcp["cat"]),
                workspace_root=str(fx_mcp["repo"]),
                token=token,
            )
        )
        assert mcp_res.get("parity_record") == fx_mcp["record_ref"], mcp_res
        assert f'parity_record = "{fx_mcp["record_ref"]}"' in cp_mcp.read_text(encoding="utf-8")

    def test_nc_regraded_to_fails_flags_claim_and_downgrades_conclude(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(),
        )
        try:
            attest_parity(
                cid,
                db=db,
                workspace_root=fx["repo"],
                parity_record=fx["record_ref"],
                parity_store=fx["store"],
                catalog_dir=fx["cat"],
            )
            # Re-grade the stored result to FAILS
            res_path = Path(fx["graded"].result_path)
            res_obj = json.loads(res_path.read_text(encoding="utf-8"))
            res_obj["cells"][0]["verdict"] = "fail"
            res_obj["clauses"][0]["axes"]["result"]["value"] = "FAILS"
            res_path.write_text(json.dumps(res_obj, indent=2) + "\n", encoding="utf-8")

            vres = validate_claim(
                parse_claim(claim_path),
                db=db,
                workspace_root=fx["repo"],
                catalog_dir=fx["cat"],
                campaign_id=cid,
                parity_store=fx["store"],
            )
            assert not vres.ok
            assert any("do not pass" in e.message for e in vres.errors)

            pchk = parity_confound_check(claim_path, db, campaign_id=cid, parity_store=fx["store"])
            assert pchk["confounds"][0]["status"] == "uncontrolled"
            assert pchk["confounds"][0]["flagged"] is True

            conclude_campaign(db, cid, "pass", "Should downgrade", workspace_root=fx["repo"], catalog_dir=fx["cat"])
            row = db.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [cid]).fetchone()
            assert row is not None and row[0] == "confounded"
        finally:
            db.close()

    def test_nc_sha_mismatch_missing_ungraded_stale_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path / "good")
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        db, cid, _claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        try:
            # 1. Wrong sha12
            with pytest.raises(ValueError, match="does not match registered declaration"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=f"{fx['record_id']}@deadbeef0000",
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )
            # 2. Malformed format
            with pytest.raises(ValueError, match="format"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=fx["record_id"],
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )
            # 3. Missing record
            with pytest.raises(ValueError, match="not found"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record="no-such-record@0123456789ab",
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )
            # 4. Stale graded record
            res_path = Path(fx["graded"].result_path)
            res_obj = json.loads(res_path.read_text(encoding="utf-8"))
            res_obj["clauses"][0]["axes"]["freshness"]["value"] = "stale"
            res_obj["cells"][0]["overlays"] = ["stale(code:a->b)"]
            res_path.write_text(json.dumps(res_obj, indent=2) + "\n", encoding="utf-8")
            with pytest.raises(ValueError, match="stale"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=fx["record_ref"],
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )
        finally:
            db.close()

        # 5. Ungraded record
        fx_ug = _setup_parity_workspace(tmp_path / "ungraded", record_id="demo-ungraded-v1", with_grade=False)
        db_ug, cid_ug, _ = _create_claim_campaign(
            fx_ug["repo"],
            fx_ug["cat"],
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        try:
            with pytest.raises(ValueError, match="ungraded"):
                attest_parity(
                    cid_ug,
                    db=db_ug,
                    workspace_root=fx_ug["repo"],
                    parity_record=fx_ug["record_ref"],
                    parity_store=fx_ug["store"],
                    catalog_dir=fx_ug["cat"],
                )
        finally:
            db_ug.close()

    def test_nc_amended_clause_refused(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        fx = _setup_parity_workspace(tmp_path)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        res_path = Path(fx["graded"].result_path)
        res_obj = json.loads(res_path.read_text(encoding="utf-8"))
        res_obj["clauses"][0]["axes"]["registration"]["value"] = "amended"
        res_path.write_text(json.dumps(res_obj, indent=2) + "\n", encoding="utf-8")

        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        try:
            with pytest.raises(ValueError, match="AMENDED"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=fx["record_ref"],
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )

            # Even if manually written to claim TOML, validate_claim & parity_confound_check refuse it
            claim_path.write_text(_make_claim_text(parity_line=f'parity_record = "{fx["record_ref"]}"'), encoding="utf-8")
            vres = validate_claim(
                parse_claim(claim_path),
                db=db,
                workspace_root=fx["repo"],
                catalog_dir=fx["cat"],
                campaign_id=cid,
                parity_store=fx["store"],
            )
            assert not vres.ok
            assert any("AMENDED" in e.message for e in vres.errors)

            pchk = parity_confound_check(claim_path, db, campaign_id=cid, parity_store=fx["store"])
            assert pchk["confounds"][0]["status"] == "uncontrolled"
            assert any("AMENDED" in r for r in pchk["confounds"][0]["flag_reasons"])
        finally:
            db.close()

    def test_nc_exploratory_record_refused_in_attest_and_campaign_add(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path, record_id="demo-expl-v1", mode="exploratory", do_register=False)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))

        db, cid, _claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        try:
            with pytest.raises(ValueError, match="exploratory"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=fx["record_ref"],
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )

            # NC: bth campaign add of an exploratory record's run into a claim-bound campaign is refused
            sc_expl = fx["repo"] / "expl_pilot.bth.toml"
            rel_decl = fx["decl_path"].relative_to(fx["repo"]).as_posix()
            sc_expl.write_text(
                '[experiment]\n'
                'stage_name = "exploration"\n'
                'hypothesis = "exploratory parity run"\n'
                '[outcomes.pass]\n'
                'condition = "ok == true"\n'
                'decision = "keep"\n'
                "is_residual = false\n"
                '[outcomes.fail]\n'
                'condition = "ok == false"\n'
                'decision = "reject"\n'
                "is_residual = true\n"
                "[breakdown]\n"
                'aggregate = "worst_case"\n'
                'metric = "ok"\n'
                "[parity]\n"
                f'record = "{fx["record_id"]}"\n'
                f'declaration = "{rel_decl}"\n',
                encoding="utf-8",
            )
            expl_run = Run(
                project_slug="demo",
                command="python expl.py",
                argv=["python", "expl.py"],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                timestamp=datetime.now(UTC) + timedelta(minutes=5),
                status="completed",
                exit_code=0,
                outcome="pass",
                sidecar_path=str(sc_expl),
                sidecar_sha256=hashlib.sha256(sc_expl.read_bytes()).hexdigest(),
                metadata=json.dumps({"ok": True}),
            )
            write_run(expl_run, fx["cat"])
            db.close()
            compact(fx["cat"])
            db = duckdb.connect(str(fx["cat"] / "bathos.db"))

            with pytest.raises(CampaignError, match="exploratory parity record"):
                add_run_to_campaign(db, cid, expl_run.id, catalog_dir=fx["cat"], cwd=fx["repo"])

            cnt = db.execute(
                "SELECT COUNT(*) FROM campaign_runs WHERE campaign_id = ? AND run_id = ?",
                [cid, expl_run.id],
            ).fetchone()
            assert cnt is not None and cnt[0] == 0
        finally:
            db.close()

    def test_nc_decision_scope_uncovered_flags_claim_and_covered_passes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))

        # Uncovered level: decision_scope demands data_tier = ["production_shape"], record only has toy
        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(
                parity_line=f'parity_record = "{fx["record_ref"]}"',
                decision_scope_block='[claim.decision_scope]\ndata_tier = ["production_shape"]\n',
            ),
            member_meta={"ok": True, "tested_scope": {"data_tier": ["production_shape"]}},
        )
        try:
            vres = validate_claim(
                parse_claim(claim_path),
                db=db,
                workspace_root=fx["repo"],
                catalog_dir=fx["cat"],
                campaign_id=cid,
                parity_store=fx["store"],
            )
            assert not vres.ok
            assert any("decision_scope" in e.message for e in vres.errors)

            pchk = parity_confound_check(claim_path, db, campaign_id=cid, parity_store=fx["store"])
            assert pchk["confounds"][0]["status"] == "uncontrolled"
            assert pchk["confounds"][0]["flagged"] is True
            assert pchk["confounds"][0]["decision_scope_uncovered"][0]["missing_levels"] == ["production_shape"]

            conclude_campaign(db, cid, "pass", "Uncovered scope downgrades", workspace_root=fx["repo"], catalog_dir=fx["cat"])
            row = db.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [cid]).fetchone()
            assert row is not None and row[0] == "confounded"
        finally:
            db.close()

        # Covered level: data_tier = ["toy"], pairing = ["fixture"]
        fx2 = _setup_parity_workspace(tmp_path / "cov", record_id="demo-cov-v1")
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx2["store"]))
        db2, cid2, cp2 = _create_claim_campaign(
            fx2["repo"],
            fx2["cat"],
            claim_text=_make_claim_text(
                parity_line=f'parity_record = "{fx2["record_ref"]}"',
                decision_scope_block='[claim.decision_scope]\ndata_tier = ["toy"]\npairing = ["fixture"]\n',
            ),
            member_meta={"ok": True, "tested_scope": {"data_tier": "toy", "pairing": "fixture"}},
        )
        try:
            vres2 = validate_claim(
                parse_claim(cp2),
                db=db2,
                workspace_root=fx2["repo"],
                catalog_dir=fx2["cat"],
                campaign_id=cid2,
                parity_store=fx2["store"],
            )
            assert vres2.ok, [e.message for e in vres2.errors]
            pchk2 = parity_confound_check(cp2, db2, campaign_id=cid2, parity_store=fx2["store"])
            assert pchk2["confounds"][0]["status"] == "controlled"
            assert pchk2["confounds"][0]["decision_scope_uncovered"] == []
        finally:
            db2.close()

    def test_nc_unprobed_load_bearing_assumption_inherited_as_untested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        extra_assumptions = (
            "[[assumption]]\n"
            'id = "AS-UNPROBED"\n'
            'text = "Residue order matches upstream"\n'
            "load_bearing = true\n"
            'status = "unprobed"\n'
            'probe = "Compare residue IDs"\n\n'
            "[[assumption]]\n"
            'id = "AS-NON-LOAD-BEARING"\n'
            'text = "Cosmetic metadata order"\n'
            "load_bearing = false\n"
            'status = "unprobed"\n'
            'probe = "N/A"\n'
        )
        fx = _setup_parity_workspace(tmp_path, record_id="demo-as-v1", extra_toml=extra_assumptions)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=_make_claim_text(parity_line=f'parity_record = "{fx["record_ref"]}"'),
        )
        try:
            claim = parse_claim(claim_path)
            untested = untested_assumptions(claim, parity_store=fx["store"], workspace_root=fx["repo"])
            ids = [u["id"] for u in untested]
            assert "AS-UNPROBED" in ids
            assert "AS-NON-LOAD-BEARING" not in ids

            vres = validate_claim(
                claim,
                db=db,
                workspace_root=fx["repo"],
                catalog_dir=fx["cat"],
                campaign_id=cid,
                parity_store=fx["store"],
            )
            assert any("AS-UNPROBED" in w for w in vres.warnings)

            with pytest.raises(CampaignError, match="AS-UNPROBED"):
                conclude_campaign(
                    db,
                    cid,
                    "pass",
                    "Blocked by inherited untested assumption",
                    workspace_root=fx["repo"],
                    catalog_dir=fx["cat"],
                )
        finally:
            db.close()

    def test_attest_parity_mixed_unbound_confounds_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fx = _setup_parity_workspace(tmp_path, record_id="demo-mix-v1")
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        claim_text = """[claim]
headline = "Mixed unbound parity confounds"
kill_condition = "fail"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_primary"
label = "Primary"

[[hypotheses]]
id = "H_null"
label = "Null"

[[assumptions]]
id = "A1"
label = "Assume"

[[confounds]]
id = "C_par_rec"
label = "First parity confound"
[confounds.reference_parity]
reference_paper = "Example 2026"
parity_record = ""

[[confounds]]
id = "C_par_run"
label = "Second parity confound"
[confounds.reference_parity]
reference_paper = "Other 2026"
parity_run_id = ""

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "discriminates"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Main"
hypothesis_ids = ["H_primary", "H_null"]
"""
        db, cid, claim_path = _create_claim_campaign(
            fx["repo"],
            fx["cat"],
            claim_text=claim_text,
            with_member_run=False,
        )
        try:
            with pytest.raises(ValueError, match="2 unbound"):
                attest_parity(
                    cid,
                    db=db,
                    workspace_root=fx["repo"],
                    parity_record=fx["record_ref"],
                    parity_store=fx["store"],
                    catalog_dir=fx["cat"],
                )
            assert 'parity_record = ""' in claim_path.read_text(encoding="utf-8")
            assert 'parity_run_id = ""' in claim_path.read_text(encoding="utf-8")
        finally:
            db.close()

    def test_mcp_attest_parity_respects_project_catalog_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from bathos.mcp_auth import get_or_create_token

        fx = _setup_parity_workspace(tmp_path, record_id="demo-catcfg-v1")
        custom_cat = tmp_path / "custom_catalog"
        init_catalog(custom_cat)
        compact(custom_cat)
        (fx["repo"] / ".bth.toml").write_text(
            f'[project]\nslug = "demo"\nroot = "{fx["repo"]}"\ncatalog_dir = "{custom_cat}"\n',
            encoding="utf-8",
        )
        # Clear any BTH_CATALOG_DIR override so workspace_root/.bth.toml drives catalog resolution
        monkeypatch.delenv("BTH_CATALOG_DIR", raising=False)
        monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
        monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(tmp_path / "mcp_token"))
        token = get_or_create_token()

        db, cid, cp = _create_claim_campaign(
            fx["repo"],
            custom_cat,
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        db.close()

        mcp_res = asyncio.run(
            claim_attest_parity(
                campaign_id=cid,
                parity_record=fx["record_ref"],
                parity_store=str(fx["store"]),
                workspace_root=str(fx["repo"]),
                token=token,
            )
        )
        assert mcp_res.get("parity_record") == fx["record_ref"], mcp_res
        assert f'parity_record = "{fx["record_ref"]}"' in cp.read_text(encoding="utf-8")

    def test_add_run_rejects_exploratory_via_declaration_blob_sha256_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / ".bth.toml").write_text(f'[project]\nslug = "demo"\nroot = "{repo}"\n', encoding="utf-8")
        store = tmp_path / "parity_store"
        store.mkdir()
        cat = tmp_path / "catalog"
        init_catalog(cat)
        monkeypatch.setenv("BTH_PARITY_STORE", str(store))

        decl_toml = render_test_declaration("exp-blob-only-v1")
        decl_toml = without_declared_frameworks(decl_toml)
        decl_toml = decl_toml.replace('mode = "confirmatory"', 'mode = "exploratory"')
        decl_toml = decl_toml.replace('data_tier = "production_shape"', 'data_tier = "toy"')
        decl_toml = decl_toml.replace('badge_min_tier = "production_shape"', 'badge_min_tier = "toy"')
        decl_path = repo / "exp-blob-only-v1.parity.bth.toml"
        decl_path.write_text(decl_toml, encoding="utf-8")
        decl_info = declare_parity_record(decl_path, parity_store=store)

        # Write a Run carrying ONLY declaration_blob_sha256 (no sidecar_path and no parity metadata keys)
        write_run(
            Run(
                project_slug="demo",
                command="bth run train.py",
                argv=[],
                git_hash="0" * 40,
                git_branch="main",
                git_dirty=False,
                declaration_blob_sha256=decl_info.declaration_sha256,
                epistemic_class="confirmatory",
                stage_name="validation",
                env_completeness="complete",
                id="run-blob-only-exp",
                exit_code=0,
                status="completed",
                outcome="pass",
            ),
            cat,
        )
        compact(cat)
        db, cid, _cp = _create_claim_campaign(
            repo,
            cat,
            claim_text=_make_claim_text(),
            with_member_run=False,
        )
        try:
            with pytest.raises(CampaignError, match="exploratory"):
                add_run_to_campaign(db, cid, "run-blob-only-exp", catalog_dir=cat, cwd=repo)
        finally:
            db.close()
