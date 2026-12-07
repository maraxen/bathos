"""Tests for #2322 non-parity-record sidecar scope, claim enforcement, and layer lints."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.campaigns import add_run_to_campaign, create_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import (
    attest_parity,
    parity_confound_check,
    parse_claim,
    register_claim,
    validate_claim,
)
from bathos.compact import compact
from bathos.linter import IssueSeverity, check_parity_layer_scope
from bathos.parity.schema import LAYERS_UNDER_TEST
from bathos.query import list_runs
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import PARITY_LAYERS_UNDER_TEST, parse_sidecar
from bathos.validate import validate_parity_scope_block, validate_sidecar


def _minimal_experiment_sidecar(extra: str = "") -> str:
    return f"""[experiment]
hypothesis = "Check model parity against reference oracle"
stage_name = "validation"

[outcomes.pass]
condition = "max_diff <= 1e-5"
decision = "accept parity"
reasoning = "within float32 tolerance"

[outcomes.fail]
condition = "max_diff > 1e-5"
decision = "investigate"
reasoning = "exceeded tolerance"
is_residual = true

[result_schema]
max_diff = "float"

[breakdown]
waive = "single scalar check"

{extra}"""


def test_layers_under_test_matches_parity_schema() -> None:
    assert PARITY_LAYERS_UNDER_TEST == LAYERS_UNDER_TEST


def test_provenance_env_capture_keys_emit_no_unknown_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    p = tmp_path / "run_check.bth.toml"
    p.write_text(
        _minimal_experiment_sidecar(
            """[provenance]
env_capture = "on"
probe_timeout_s = 5.0
shim_hash_budget_s = 2.0
track_packages = ["numpy"]
"""
        ),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        sc = parse_sidecar(p)
    assert sc is not None
    assert not any("Unknown key in [provenance]" in r.message for r in caplog.records)


def test_parse_and_validate_non_record_parity_scope(tmp_path: Path) -> None:
    # 1. Valid reference run with oracle and layer_under_test
    ok_p = tmp_path / "ok_ref.bth.toml"
    ok_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "reference"
oracle = "ref_pkg.model:forward@abc1234"
layer_under_test = "model"
"""
        ),
        encoding="utf-8",
    )
    sc_ok = parse_sidecar(ok_p)
    assert sc_ok.parity_comparison_kind == "reference"
    assert sc_ok.parity_oracle == "ref_pkg.model:forward@abc1234"
    assert sc_ok.parity_layer_under_test == "model"
    assert validate_parity_scope_block(sc_ok, ok_p) == []
    assert validate_sidecar(sc_ok, ok_p).ok

    # 2. Valid self_consistency and golden_pin without oracle
    for ck in ("self_consistency", "golden_pin"):
        sc_p = tmp_path / f"{ck}.bth.toml"
        sc_p.write_text(
            _minimal_experiment_sidecar(
                f"""[parity]
comparison_kind = "{ck}"
layer_under_test = "kernel"
"""
            ),
            encoding="utf-8",
        )
        assert validate_sidecar(parse_sidecar(sc_p), sc_p).ok

    # 3. Reference without oracle -> validation error
    no_oracle_p = tmp_path / "no_oracle.bth.toml"
    no_oracle_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "reference"
layer_under_test = "module"
"""
        ),
        encoding="utf-8",
    )
    errs = validate_parity_scope_block(parse_sidecar(no_oracle_p), no_oracle_p)
    assert len(errs) == 1 and errs[0].field == "parity.oracle"

    # 4. Invalid comparison_kind and invalid layer_under_test ('runner' is outside LAYERS_UNDER_TEST)
    bad_enum_p = tmp_path / "bad_enum.bth.toml"
    bad_enum_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "smoke_check"
layer_under_test = "runner"
"""
        ),
        encoding="utf-8",
    )
    errs_bad = validate_parity_scope_block(parse_sidecar(bad_enum_p), bad_enum_p)
    assert errs_bad
    assert not validate_sidecar(parse_sidecar(bad_enum_p), bad_enum_p).ok

    # 5. Combining [parity].record with non-record scope keys is refused
    conflict_p = tmp_path / "conflict.bth.toml"
    conflict_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
record = "demo-record-v1"
declaration = "demo.parity.bth.toml"
comparison_kind = "reference"
oracle = "ref:fn@abc"
layer_under_test = "model"
"""
        ),
        encoding="utf-8",
    )
    errs_conf = validate_parity_scope_block(parse_sidecar(conflict_p), conflict_p)
    assert len(errs_conf) == 1 and errs_conf[0].field == "parity"


def test_runner_persists_parity_scope_and_blocks_missing_oracle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    exp_dir = repo / "scripts" / "experiments"
    exp_dir.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")

    script = exp_dir / "check_model.py"
    script.write_text('import json\nprint(json.dumps({"max_diff": 0.0}))\n', encoding="utf-8")
    sidecar_p = exp_dir / "check_model.bth.toml"
    sidecar_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "self_consistency"
layer_under_test = "module"
"""
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(
        ["git", "commit", "--no-verify", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )

    cat = tmp_path / "catalog"
    init_catalog(cat)
    rc = run_script(
        [sys.executable, str(script)],
        project_slug="demo",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc == 0
    runs = list_runs(cat)
    assert len(runs) == 1
    meta = json.loads(runs[0].metadata or "{}")
    assert meta["parity_scope"] == {
        "comparison_kind": "self_consistency",
        "layer_under_test": "module",
    }

    # Missing oracle on confirmatory reference run fails pre-execution gate
    sidecar_p.write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "reference"
layer_under_test = "module"
"""
        ),
        encoding="utf-8",
    )
    rc_bad = run_script(
        [sys.executable, str(script)],
        project_slug="demo",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
    )
    assert rc_bad == 1


def _claim_toml(parity_run_id: str = "") -> str:
    return f"""[claim]
headline = "Parity confound check"
kill_condition = "Divergence exceeds tolerance"
kill_condition_satisfiable_by_null = false

[[hypotheses]]
id = "H_main"
label = "Main"

[[hypotheses]]
id = "H_null"
label = "Null"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C1"
description = "Clause"
hypothesis_ids = ["H_main", "H_null"]

[[confounds]]
id = "C_par"
label = "Reference parity"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = "{parity_run_id}"
"""


def test_claim_refuses_non_reference_parity_runs(tmp_path: Path) -> None:
    t0 = datetime.now(UTC)
    cat = tmp_path / "catalog"
    init_catalog(cat)
    for rid, ck in (
        ("run_ref_ok", "reference"),
        ("run_self_cons", "self_consistency"),
        ("run_golden", "golden_pin"),
    ):
        write_run(
            Run(
                id=rid,
                project_slug="proj",
                command="python run.py",
                argv=["python", "run.py"],
                git_hash="a" * 40,
                git_branch="main",
                git_dirty=False,
                timestamp=t0 + timedelta(seconds=1),
                status="completed",
                exit_code=0,
                outcome="pass",
                parity_run_type="literature_parity",
                metadata=json.dumps(
                    {
                        "parity_scope": {
                            "comparison_kind": ck,
                            "layer_under_test": "model",
                            **({"oracle": "orig:fn@123"} if ck == "reference" else {}),
                        }
                    }
                ),
            ),
            cat,
        )
    compact(cat)

    ws = tmp_path / "ws"
    ws.mkdir()
    claim_path = ws / "study.claim.toml"
    claim_path.write_text(_claim_toml(""), encoding="utf-8")

    db = duckdb.connect(str(cat / "bathos.db"))
    try:
        camp = create_campaign(db, name="camp_2322", project_slug="proj", mode="confirmation")
        register_claim(claim_path, camp.id, db, ws)

        with pytest.raises(ValueError, match="comparison_kind='self_consistency'"):
            attest_parity(camp.id, "run_self_cons", db, ws, catalog_dir=cat)

        with pytest.raises(ValueError, match="comparison_kind='golden_pin'"):
            attest_parity(camp.id, "run_golden", db, ws, catalog_dir=cat)

        # True reference run succeeds cleanly
        attest_parity(camp.id, "run_ref_ok", db, ws, catalog_dir=cat)
        ok_res = parity_confound_check(claim_path, db=db, campaign_id=camp.id)
        assert ok_res["confounds"][0]["status"] == "controlled"

        # Binding a non-reference run directly fails validate_claim & downgrades parity_confound_check
        claim_path.write_text(_claim_toml("run_self_cons"), encoding="utf-8")
        register_claim(claim_path, camp.id, db, ws, force=True)
        bad_chk = parity_confound_check(claim_path, db=db, campaign_id=camp.id)["confounds"][0]
        assert bad_chk["status"] == "uncontrolled"
        assert any("self_consistency" in msg for msg in bad_chk["regime_mismatches"])

        val_res = validate_claim(parse_claim(claim_path), db=db, catalog_dir=cat, campaign_id=camp.id)
        assert not val_res.ok
        assert any("self_consistency" in e.message for e in val_res.errors)
        # Keep add_run_to_campaign imported cleanly if campaign check expands
        _ = add_run_to_campaign
    finally:
        db.close()


def test_linter_warns_when_layer_under_test_narrower_than_claims(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    exp_dir = proj / "scripts" / "experiments"
    claims_dir = proj / ".bth" / "claims"
    exp_dir.mkdir(parents=True)
    claims_dir.mkdir(parents=True)

    (exp_dir / "narrow.bth.toml").write_text(
        _minimal_experiment_sidecar(
            """[parity]
comparison_kind = "reference"
oracle = "ref:kernel@deadbeef"
layer_under_test = "kernel"
notes = "Demonstrates full CLI pipeline parity end-to-end"
"""
        ),
        encoding="utf-8",
    )
    (claims_dir / "main.toml").write_text(
        """[claim]
headline = "End to end CLI parity"
code_paths = ["src/pkg/cli.py", "src/pkg/pipeline.py"]

[[confounds]]
id = "c_par"

[confounds.reference_parity]
source = "Author 2024"
parity_run_id = "run_1"
""",
        encoding="utf-8",
    )

    issues = check_parity_layer_scope(proj)
    assert len(issues) == 2
    assert all(i.issue == "parity_layer_scope_mismatch" and i.severity == IssueSeverity.WARNING for i in issues)
