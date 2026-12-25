"""WP50 tests: ``bth parity readiness`` (C1-C11 at preprint/submission bars + --write-table).

Covers Spec 261123 §11.1, §11.2 WP43 table format, and §12.2 WP50 Acceptance + all 13 NCs,
CLI exit codes/errors, and MCP tool wiring/envelopes without mocks for core logic.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_parity_readiness_tool, parity_readiness_tool
from bathos.observations import create_observation
from bathos.parity.amend import amend_parity_record
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.gate_ladder import CORE_INTEGRITY_GATES, render_gate_mode_state_template
from bathos.parity.grader import grade_parity_record
from bathos.parity.judgement import append_judgement
from bathos.parity.readiness import (
    evaluate_readiness,
    parse_readiness_table,
    render_readiness_table,
)
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.register import register_parity_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import APPLICABLE_G_CODES, compute_cell_id
from bathos.parity.store import ParityStore
from bathos.registry.models import AxisBounds, AxisEntry
from bathos.schema import Run
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import seed_passing_nc
from tests._parity_env_seed import (
    complete_reference_env_blob,
    install_code_key_seed,
    keyed_both_sides,
    without_declared_frameworks,
)
from tests._parity_judgements import (
    SCAFFOLD_USE_JUDGEMENT,
    render_test_declaration,
    seed_scaffold_judgements,
)
from tests._parity_registry_seed import seed_verified_registry

_IMPL_COMMIT = "3b7d1f9e5a2c8d4b6e0f1a3c5d7e9b2a4c6d8e0f"
_REF_COMMIT = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f"
_REF_COMMIT_2 = "7c4e9a1f3b5d7092e4a6c8b0d2f4e6a8b0c2d4e6"
_INPUT_SHA = "a" * 64


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _git(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "wp50@example.com"], repo)
    _git(["config", "user.name", "WP50 Test"], repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "impl.py").write_text("def score(x):\n    return x\n", encoding="utf-8")
    _git(["add", "."], repo)
    _git(["commit", "--no-verify", "-q", "-m", "init"], repo)
    return _git(["rev-parse", "HEAD"], repo)


def _seed_stage_records(
    mode_state_dir: Path,
    *,
    stage: str = "advisory",
    overrides: dict[str, str] | None = None,
) -> Path:
    mode_state_dir.mkdir(parents=True, exist_ok=True)
    ov = dict(overrides or {})
    for code in sorted(APPLICABLE_G_CODES):
        feat = f"parity.{code.lower()}"
        if code in ov:
            cur = ov[code]
        elif stage == "advisory" and code in CORE_INTEGRITY_GATES:
            # Submission-ready fixtures keep non-core gates at advisory and
            # promote core integrity gates to enforce (#4153).
            cur = "enforce"
        else:
            cur = stage
        content = render_gate_mode_state_template(
            feat,
            description=f"Fixture stage record for {code}",
            enforcer_symbol=f"tests/test_parity_wp50.py::enforcer_{code.lower()}",
            threshold_basis="Fixture WP50 gate ladder record",
            current_stage=cur,
            target_stage="enforce" if cur != "enforce" else "enforce",
        )
        (mode_state_dir / f"{feat}.toml").write_text(content, encoding="utf-8")
    return mode_state_dir


def _seed_complete_env_blob(store: Path, *, git_sha: str = _IMPL_COMMIT) -> str:
    pstore = ParityStore(store)
    blob = {
        "schema_version": "env_blob/1",
        "env_completeness": "complete",
        "python": {"status": "captured", "version": "3.13.0"},
        "packages": {"status": "captured", "packages": {"numpy": "2.0.0"}},
        "hardware": {"device_kind": "cpu", "platform": "linux-x86_64"},
        "git_sha": git_sha,
        "x64_enabled": False,
        "xla_flags": "",
        "device_kind": "cpu",
        "platform": "linux-x86_64",
        "torch_deterministic_algorithms": "n/a",
        "torch_tf32": "n/a",
        "torch_default_dtype": "n/a",
        "python_version": "3.13.0",
        "jax_version": "n/a",
    }
    return pstore.put_bytes((json.dumps(blob, sort_keys=True) + "\n").encode("utf-8"))


def _seed_prod_registry(
    store: Path, *, drift_status: str = "pass", drift_timestamp: str | None = None
) -> str:
    axes = (
        AxisEntry(
            name="input",
            kind="custom",
            values=("example",),
            tier="production_shape",
            bounds=AxisBounds(
                shapes={"n_residues": (1, 1024)},
                padding_bins=(128,),
                batch_sizes=(1,),
                dataset_sha256=_INPUT_SHA,
            ),
            judgement_id=SCAFFOLD_USE_JUDGEMENT,
        ),
    )
    # A little in the past: a stamp taken during a wall clock step must not lie after the grade (G08).
    ts = drift_timestamp or (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    snap, _drift = seed_verified_registry(
        store,
        axes=axes,
        drift_status=drift_status,
        drift_timestamp=ts,
        drift_run_id=f"drift_wp50_{drift_status}_{hashlib.sha256(ts.encode()).hexdigest()[:8]}",
    )
    return snap.registry_id


def _seed_judgement(
    store: Path,
    jid: str,
    *,
    step: str = "choose_metric",
    subject: str = "waiver:test",
    extra: dict[str, Any] | None = None,
) -> None:
    rec: dict[str, Any] = {
        "id": jid,
        "step": step,
        "subject": subject,
        "choice": "Fixture choice",
        "rationale": "Fixture rationale for WP50 test.",
        "alternatives": [
            {"option": "alternative_a", "why_set_aside": "Not applicable in fixture."}
        ],
        "wrong_if": "Fixture assumption fails.",
        "actor": {
            "kind": "agent",
            "name": "wp50-judge",
            "model": "claude-model-x",
            "session_id": "sess-wp50",
            "dispatch_id": "dsp_a1b2c3d4e5f60001",
            "agent_id": "agt-wp50",
        },
        "created_at": "2026-11-24T00:00:00+00:00",
    }
    if extra:
        rec.update(extra)
    append_judgement(store, rec, mirror=None)


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    pc = decl["cell_plan"][idx]
    return compute_cell_id(
        str(pc["component_id"]),
        str(pc["use_id"]),
        pc["knob_setting"],
        pc["axis_value"],
        str(pc["data_tier"]),
        str(pc["pairing"]),
    )


def _write_evidence_run(
    *,
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    env_sha: str,
    ref_env_sha: str,
    ours_val: float = 1.0,
    ref_val: float = 1.0,
    timestamp: datetime | None = None,
    env_completeness: str = "complete",
    ref_commit: str = _REF_COMMIT,
    git_hash: str = _IMPL_COMMIT,
    extra_witnesses: dict[str, Any] | None = None,
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    ts = timestamp or (LEDGER_CLOCK + timedelta(minutes=1))
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=["bth", "run", "ev.py"],
            git_hash=git_hash,
            git_branch="main",
            git_dirty=False,
            git_provenance_source="git",
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness=env_completeness,
            env_blob_sha256=env_sha,
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=ts,
        ),
        cat,
    )
    oa = np.array([ours_val], dtype=np.float32)
    ra = np.array([ref_val], dtype=np.float32)
    witnesses: dict[str, Any] = {
        "reference_checkout": {"commit": ref_commit, "dirty": False, "status": "ok"}
    }
    if extra_witnesses:
        witnesses.update(extra_witnesses)
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": oa},
        reference_arrays={"scores": ra},
        input_sha256={"ours": [_INPUT_SHA], "reference": [_INPUT_SHA]},
        compared_calls=keyed_both_sides(
            store,
            run_id,
            ours_arrays={"scores": oa},
            ref_arrays={"scores": ra},
        ),
        input_shapes={"n_residues": 64, "padding_bin": 128, "batch_size": 1},
        witnesses=witnesses,
        ref_env_blob_sha256=ref_env_sha,
    )


def _build_ready_fixture(
    base_dir: Path,
    *,
    record_id: str = "wp50-ready-v1",
    badge_min_tier: str = "production_shape",
    data_tier: str = "production_shape",
    mode: str = "confirmatory",
    tol_basis: str = "published_precision",
    in_house: bool = False,
    prior_runs: list[str] | None = None,
    stage_default: str = "advisory",
    stage_overrides: dict[str, str] | None = None,
    drift_status: str = "pass",
    env_completeness: str = "complete",
    extra_toml: str = "",
    register_record: bool = True,
    seed_nc: bool = True,
    use_behavioural_threshold: float | None = None,
    use_threshold_basis: str | None = None,
    include_probed_assumption: bool = True,
) -> dict[str, Any]:
    repo = base_dir / "repo"
    commit = _init_repo(repo)
    store = base_dir / "store"
    cat = base_dir / "cat"
    init_catalog(cat)
    seed_scaffold_judgements(store)
    record_dispatch_actor(store, "dsp_a1b2c3d4e5f60001", agent_name="wp50-judge")
    record_dispatch_actor(store, "dsp_0000000000000099", agent_name="nc-runner")
    reg_id = _seed_prod_registry(store, drift_status=drift_status)
    msd = _seed_stage_records(
        base_dir / "mode_state", stage=stage_default, overrides=stage_overrides
    )
    env_sha = _seed_complete_env_blob(store, git_sha=commit)
    ref_env_sha = complete_reference_env_blob(store)

    raw = without_declared_frameworks(render_test_declaration(record_id))
    parsed_def = tomllib.loads(raw)
    old_reg_id = parsed_def["registry"]["registry_id"]
    raw = raw.replace(f'registry_id = "{old_reg_id}"', f'registry_id = "{reg_id}"')
    raw = raw.replace('badge_min_tier = "toy"', f'badge_min_tier = "{badge_min_tier}"')
    raw = raw.replace('data_tier = "toy"', f'data_tier = "{data_tier}"')
    raw = raw.replace('mode = "confirmatory"', f'mode = "{mode}"')
    raw = raw.replace('basis = "owner_stated"', f'basis = "{tol_basis}"')
    if prior_runs:
        pr_toml = ", ".join(json.dumps(x) for x in prior_runs)
        raw = raw.replace("prior_runs = []", f"prior_runs = [{pr_toml}]")
    in_house_line = "\nin_house = true" if in_house else ""
    raw = raw.replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", '
        'producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        f'kind = "upstream_live"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/ref", commit = "{_REF_COMMIT}" }}{in_house_line}',
    )
    if use_behavioural_threshold is not None:
        basis_line = f'threshold_basis = "{use_threshold_basis}"\n' if use_threshold_basis else ""
        raw = raw.replace(
            'parity_kind = "within_tolerance"\n'
            'metric = { id = "max_abs_diff", impl = "bathos.parity.metrics:within_tolerance@builtin" }',
            'parity_kind = "behavioural"\n'
            f"threshold = {use_behavioural_threshold}\n"
            f"{basis_line}"
            "min_n = 1\n"
            'interval = "clopper_pearson"\n'
            'multiplicity = "none"\n'
            'decision_function = "bathos.parity.decisions:positive"\n'
            'metric = { id = "beh_agree", impl = "bathos.parity.metrics:compare_behavioural" }',
        )
        raw = raw.replace('tolerance_id = "f32-owner"\n', "")
    if include_probed_assumption:
        raw = (
            raw
            + "\n[[assumption]]\n"
            + 'id = "a_probed"\n'
            + 'text = "Reference and implementation share identical input preprocessing"\n'
            + "load_bearing = true\n"
            + 'status = "probed"\n'
            + 'evidence = "verified on production_shape inputs"\n'
        )
    if extra_toml:
        raw = raw + "\n" + extra_toml

    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK)
    declare_parity_record(decl_path, parity_store=store)
    if seed_nc:
        seed_passing_nc(store, cat, record_id, "score-main")

    decl = tomllib.loads(raw)
    cid = _cell_id(decl)
    _write_evidence_run(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=record_id,
        cell_id=cid,
        run_id=f"run-{record_id}-1",
        env_sha=env_sha,
        ref_env_sha=ref_env_sha,
        git_hash=commit,
        env_completeness=env_completeness,
    )
    res_path = repo / f"{record_id}.parity.result.json"
    graded = grade_parity_record(
        decl_path,
        parity_store=store,
        catalog_dir=cat,
        mode_state_dir=msd,
        output_path=res_path,
        track_run=False,
    )
    if register_record:
        register_parity_record(
            decl_path,
            parity_store=store,
            catalog_dir=cat,
            mode_state_dir=msd,
            result_path=res_path,
        )
    rep_path, report = build_parity_report(
        res_path,
        decl_path=decl_path,
        parity_store=store,
        catalog_dir=cat,
        mode_state_dir=msd,
    )
    return {
        "repo": repo,
        "commit": commit,
        "store": store,
        "cat": cat,
        "msd": msd,
        "decl_path": decl_path,
        "res_path": res_path,
        "rep_path": rep_path,
        "report": report,
        "result": graded.result,
        "record_id": record_id,
        "cell_id": cid,
        "env_sha": env_sha,
        "ref_env_sha": ref_env_sha,
    }


def wp50_decision_fn(arr: Any) -> int:
    """Deterministic binary decision helper for behavioural use fixtures."""
    return 1 if float(np.asarray(arr).ravel()[0]) >= 0.0 else 0


# ---------------------------------------------------------------------------
# Acceptance: Ready fixture exits 0 at preprint & submission and writes table
# ---------------------------------------------------------------------------


def test_acceptance_ready_fixture_both_bars_and_writes_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "ready")
    table_p = tmp_path / "tracking_table.md"

    for bar in ("preprint", "submission"):
        app(
            [
                "parity",
                "readiness",
                fx["record_id"],
                "--bar",
                bar,
                "--write-table",
                str(table_p),
                "--parity-store",
                str(fx["store"]),
                "--catalog-dir",
                str(fx["cat"]),
                "--decl-path",
                str(fx["decl_path"]),
                "--result-path",
                str(fx["res_path"]),
                "--report-path",
                str(fx["rep_path"]),
                "--mode-state-dir",
                str(fx["msd"]),
                "--ci-status",
                "green",
                "--json",
            ]
        )
        out = json.loads(capsys.readouterr().out)
        assert out["ready"] is True
        assert out["bar"] == bar
        assert out["unmet_criteria"] == []
        assert all(out["criteria"][f"C{i}"]["met"] is True for i in range(1, 12))
        assert out["table_written"] is True

    parsed = parse_readiness_table(table_p.read_text(encoding="utf-8"))
    assert len(parsed) == 2
    assert {(r["record_id"], r["bar"]) for r in parsed} == {
        (fx["record_id"], "preprint"),
        (fx["record_id"], "submission"),
    }
    assert all(r["readiness_status"] == "ready" for r in parsed)

    # Regenerating cleanly without edits passes C9 again
    again = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        write_table=table_p,
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert again["ready"] is True
    assert again["criteria"]["C9"]["met"] is True


# ---------------------------------------------------------------------------
# NC1 & NC2: C1 gate stages (shadow vs advisory) & PROVISIONAL badge
# ---------------------------------------------------------------------------


def test_nc1_one_gate_at_shadow_preprint_met_submission_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(
        tmp_path / "nc1",
        record_id="wp50-nc1-v1",
        stage_default="advisory",
        stage_overrides={"G08": "shadow"},
    )
    pre = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert pre["criteria"]["C1"]["met"] is True
    unmet = {c: pre["criteria"][c]["summary"] for c in pre["unmet_criteria"]}
    assert pre["ready"] is True, unmet

    sub = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert sub["criteria"]["C1"]["met"] is False
    assert "C1" in sub["unmet_criteria"]
    assert "G08" in sub["criteria"]["C1"]["summary"]
    assert sub["ready"] is False


def test_nc1b_core_integrity_gate_advisory_preprint_met_submission_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Submission requires core integrity gates at enforce; preprint still accepts advisory."""
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(
        tmp_path / "nc1b",
        record_id="wp50-nc1b-v1",
        stage_default="advisory",
        stage_overrides={"G01": "advisory"},
    )
    pre = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert pre["criteria"]["C1"]["met"] is True
    unmet = {c: pre["criteria"][c]["summary"] for c in pre["unmet_criteria"]}
    assert pre["ready"] is True, unmet

    sub = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert sub["criteria"]["C1"]["met"] is False
    assert "C1" in sub["unmet_criteria"]
    assert "G01" in sub["criteria"]["C1"]["summary"]
    assert "enforce" in sub["criteria"]["C1"]["summary"]
    assert sub["ready"] is False


@pytest.mark.parametrize("gate", ("G01", "G03", "G06", "G07", "G23"))
def test_core_integrity_gates_advisory_preprint_met_submission_unmet(
    gate: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each core integrity gate held at advisory meets preprint and fails submission."""
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(
        tmp_path / f"core-{gate.lower()}",
        record_id=f"wp50-core-{gate.lower()}-v1",
        stage_default="advisory",
        stage_overrides={gate: "advisory"},
    )
    pre = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert pre["criteria"]["C1"]["met"] is True
    assert pre["ready"] is True
    assert pre["criteria"]["C1"]["details"]["required_by_gate"][gate] == "shadow"

    sub = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert sub["criteria"]["C1"]["met"] is False
    assert "C1" in sub["unmet_criteria"]
    assert gate in sub["criteria"]["C1"]["summary"]
    assert "enforce" in sub["criteria"]["C1"]["summary"]
    assert sub["criteria"]["C1"]["details"]["required_by_gate"][gate] == "enforce"
    assert sub["criteria"]["C1"]["details"]["min_stage"] == "enforce"
    assert sub["ready"] is False


def test_nc2_provisional_badge_c1_unmet_at_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc2", record_id="wp50-nc2-v1")

    # Mutate report & result into PROVISIONAL state (e.g. pending check G26)
    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    for cl in res_obj["clauses"]:
        cl["axes"]["assurance"] = {
            "value": "PROVISIONAL",
            "pending_count": 1,
            "lowest_stage": None,
            "axis_basis_pending": ["G26"],
        }
    for g in res_obj["gates"]:
        if g["code"] == "G26":
            g["stage"] = "not_active"
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    rep_obj = json.loads(fx["rep_path"].read_text(encoding="utf-8"))
    rep_obj["clauses"] = res_obj["clauses"]
    rep_obj["gates"] = res_obj["gates"]
    rep_obj["badge"]["t0"] = "PROVISIONAL · " + rep_obj["badge"]["t0"]
    rep_obj["badge"]["t1"] = "PROVISIONAL (1 checks pending) · " + rep_obj["badge"]["t1"]
    fx["rep_path"].write_text(
        json.dumps(rep_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C1"]["met"] is False
        assert "C1" in ev["unmet_criteria"]
        assert ev["ready"] is False


# ---------------------------------------------------------------------------
# NC3, NC4, NC6: C10 (badge_min_tier=toy, in-house-only, stale declared_deviation)
# ---------------------------------------------------------------------------


def test_nc3_badge_min_tier_toy_c10_unmet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(
        tmp_path / "nc3",
        record_id="wp50-nc3-v1",
        badge_min_tier="toy",
        data_tier="toy",
    )
    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C10"]["met"] is False
        assert "C10" in ev["unmet_criteria"]
        assert "production_shape" in ev["criteria"]["C10"]["summary"]


def test_nc4_in_house_only_preprint_met_with_label_submission_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc4", record_id="wp50-nc4-v1", in_house=True)
    assert "in-house reference" in fx["report"]["badge"]["t0"]
    assert "in-house reference" in fx["report"]["badge"]["t1"]

    # Preprint: C10 met and label printed in CLI
    app(
        [
            "parity",
            "readiness",
            fx["record_id"],
            "--bar",
            "preprint",
            "--parity-store",
            str(fx["store"]),
            "--catalog-dir",
            str(fx["cat"]),
            "--decl-path",
            str(fx["decl_path"]),
            "--result-path",
            str(fx["res_path"]),
            "--report-path",
            str(fx["rep_path"]),
            "--mode-state-dir",
            str(fx["msd"]),
            "--ci-status",
            "green",
        ]
    )
    stdout = capsys.readouterr().out
    assert "in-house reference" in stdout

    pre = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert pre["criteria"]["C10"]["met"] is True
    assert "in-house reference" in pre["labels"]
    assert pre["ready"] is True

    # Submission: C10 unmet
    sub = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
    )
    assert sub["criteria"]["C10"]["met"] is False
    assert "C10" in sub["unmet_criteria"]
    assert "in-house" in sub["criteria"]["C10"]["summary"].lower()


def test_nc6_stale_declared_deviation_cell_c10_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc6", record_id="wp50-nc6-v1")

    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    res_obj["cells"][0]["verdict"] = "declared_deviation"
    res_obj["cells"][0]["deviation_category"] = "policy"
    res_obj["cells"][0]["discrepancy_ids"] = ["disc-1"]
    res_obj["cells"][0]["overlays"] = ["stale(code_key:hash)"]
    res_obj["clauses"][0]["axes"]["freshness"] = {
        "value": "stale",
        "stale_count": 1,
        "axis_basis_pending": [],
    }
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C10"]["met"] is False
        assert "C10" in ev["unmet_criteria"]


def test_record_with_a_required_cell_never_run_c10_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "notrun", record_id="wp50-notrun-v1")

    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    res_obj["clauses"][0]["axes"]["coverage"]["not_run"] = 1
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C10"]["met"] is False
        assert "1 required cell(s) never ran" in ev["criteria"]["C10"]["summary"]


# ---------------------------------------------------------------------------
# NC5 & NC9-NC12: C11 (chained base AMENDED, uncleared amendment,
# retrospective + waivers, owner-stated tolerance, owner-stated threshold)
# ---------------------------------------------------------------------------


def test_nc5_chained_record_whose_base_is_amended_c11_unmet_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc5", record_id="wp50-nc5-v1")

    # Simulate effective registration inherited from an AMENDED chained base (§9.3.2)
    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    res_obj["clauses"][0]["axes"]["registration"]["value"] = "amended"
    res_obj["clauses"][0]["axes"]["registration"]["from_base"] = True
    res_obj["grade_inputs"]["chained_base"] = {
        "status": "ok",
        "record_id": "base-rec-v1",
        "result": "PASSES",
        "coverage": "full",
        "assurance": {"value": "gated", "pending_count": 0, "lowest_stage": "advisory"},
        "freshness": "current",
        "registration": "amended",
    }
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C11"]["met"] is False
        assert "C11" in ev["unmet_criteria"]
        assert "amended" in ev["criteria"]["C11"]["summary"].lower()


def test_nc9_uncleared_amendment_after_results_c11_unmet_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc9", record_id="wp50-nc9-v1", register_record=False)

    # Amend tolerance AFTER results without clearing via Route V -> registration = "amended"
    obs_run_id = "run-wp50-nc9-obs"
    write_run(
        Run(
            id=obs_run_id,
            project_slug="demo",
            command="bth run obs.py",
            argv=["bth", "run", "obs.py"],
            git_hash=fx["commit"],
            git_branch="main",
            git_dirty=False,
            epistemic_class="exploratory",
            stage_name="exploration",
            env_completeness="complete",
            env_blob_sha256=fx["env_sha"],
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=LEDGER_CLOCK + timedelta(minutes=1, seconds=30),
        ),
        fx["cat"],
    )
    obs = create_observation(
        run_id=obs_run_id,
        text="Tolerance widened after observing results.",
        bears_on="tolerance:f32-owner",
        catalog_dir=fx["cat"],
        project_root=fx["repo"],
    )
    _seed_judgement(
        fx["store"],
        "jdg_9999000000000001",
        step="amend",
        subject="tolerance:f32-owner",
        extra={
            "observed": [obs.id],
            "evidence": [{"observation_id": obs.id, "bears_on": ["tolerance:f32-owner"]}],
            "why_original_wrong": "Tolerance widened post-hoc without floor re-derivation.",
        },
    )
    txt = fx["decl_path"].read_text(encoding="utf-8")
    txt = txt.replace("atol = 1e-4", "atol = 1e-3")
    fx["decl_path"].write_text(txt, encoding="utf-8")
    set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=2))
    amend_parity_record(
        fx["decl_path"],
        judgement_id="jdg_9999000000000001",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
    )
    _write_evidence_run(
        store=fx["store"],
        cat=fx["cat"],
        decl_path=fx["decl_path"],
        record_id=fx["record_id"],
        cell_id=fx["cell_id"],
        run_id="run-wp50-nc9-v1-2",
        env_sha=fx["env_sha"],
        ref_env_sha=fx["ref_env_sha"],
        timestamp=LEDGER_CLOCK + timedelta(minutes=3),
        git_hash=fx["commit"],
    )
    grade_parity_record(
        fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        mode_state_dir=fx["msd"],
        output_path=fx["res_path"],
        track_run=False,
    )
    build_parity_report(
        fx["res_path"],
        decl_path=fx["decl_path"],
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        mode_state_dir=fx["msd"],
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C11"]["met"] is False
        assert "C11" in ev["unmet_criteria"]


def test_nc10_retrospective_with_first_declaration_waivers_only_c11_met_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    base_dir = tmp_path / "nc10"
    store = base_dir / "store"
    _seed_judgement(store, "jdg_a1b2c3d4e5f61011", subject="waiver:out-of-scope-knob")
    waiver_toml = (
        "\n[[waiver]]\n"
        'cell_selector = { component_id = "model", knob_setting = { temperature = "1.0" } }\n'
        'reason_code = "out_of_scope"\n'
        'reason_text = "Out-of-scope sampling temperature knob"\n'
        'judgement_id = "jdg_a1b2c3d4e5f61011"\n'
    )
    fx = _build_ready_fixture(
        base_dir,
        record_id="wp50-nc10-v1",
        prior_runs=["prior-hist-1"],
        extra_toml=waiver_toml,
        register_record=False,
    )
    assert fx["result"]["clauses"][0]["axes"]["registration"]["value"] == "retrospective"
    assert "waived (" in fx["report"]["badge"]["t1"]

    for bar in ("preprint", "submission"):
        app(
            [
                "parity",
                "readiness",
                fx["record_id"],
                "--bar",
                bar,
                "--parity-store",
                str(fx["store"]),
                "--catalog-dir",
                str(fx["cat"]),
                "--decl-path",
                str(fx["decl_path"]),
                "--result-path",
                str(fx["res_path"]),
                "--report-path",
                str(fx["rep_path"]),
                "--mode-state-dir",
                str(fx["msd"]),
                "--ci-status",
                "green",
            ]
        )
        stdout = capsys.readouterr().out
        assert "out_of_scope" in stdout or "waiver" in stdout.lower()

        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
            ci_status="green",
        )
        assert ev["criteria"]["C11"]["met"] is True
        assert ev["ready"] is True
        assert len(ev["waivers"]) == 1


def test_nc11_retrospective_waivers_plus_labelled_owner_stated_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    base_dir = tmp_path / "nc11"
    store = base_dir / "store"
    _seed_judgement(store, "jdg_a1b2c3d4e5f61012", subject="waiver:out-of-scope-knob")
    waiver_toml = (
        "\n[[waiver]]\n"
        'cell_selector = { component_id = "model", knob_setting = { temperature = "1.0" } }\n'
        'reason_code = "out_of_scope"\n'
        'reason_text = "Out-of-scope sampling temperature knob"\n'
        'judgement_id = "jdg_a1b2c3d4e5f61012"\n'
    )
    fx = _build_ready_fixture(
        base_dir,
        record_id="wp50-nc11-v1",
        prior_runs=["prior-hist-1"],
        tol_basis="owner_stated",
        extra_toml=waiver_toml,
        register_record=False,
    )
    assert "owner-stated tolerance" in fx["report"]["badge"]["t0"]
    assert "owner-stated tolerance" in fx["report"]["badge"]["t1"]

    # Preprint: C11 met with label printed & waivers listed
    app(
        [
            "parity",
            "readiness",
            fx["record_id"],
            "--bar",
            "preprint",
            "--parity-store",
            str(fx["store"]),
            "--catalog-dir",
            str(fx["cat"]),
            "--decl-path",
            str(fx["decl_path"]),
            "--result-path",
            str(fx["res_path"]),
            "--report-path",
            str(fx["rep_path"]),
            "--mode-state-dir",
            str(fx["msd"]),
            "--ci-status",
            "green",
        ]
    )
    stdout = capsys.readouterr().out
    assert "owner-stated tolerance" in stdout

    pre = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert pre["criteria"]["C11"]["met"] is True
    assert "owner-stated tolerance" in pre["labels"]
    assert len(pre["waivers"]) == 1
    assert pre["ready"] is True

    # Submission: C11 unmet
    sub = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
    )
    assert sub["criteria"]["C11"]["met"] is False
    assert "C11" in sub["unmet_criteria"]


def test_nc12_retrospective_owner_stated_threshold_c11_unmet_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    base_dir = tmp_path / "nc12"
    store = base_dir / "store"
    _seed_judgement(store, "jdg_a1b2c3d4e5f61013", subject="waiver:out-of-scope-knob")
    waiver_toml = (
        "\n[[waiver]]\n"
        'cell_selector = { component_id = "model", knob_setting = { temperature = "1.0" } }\n'
        'reason_code = "out_of_scope"\n'
        'reason_text = "Out-of-scope knob"\n'
        'judgement_id = "jdg_a1b2c3d4e5f61013"\n'
    )
    fx = _build_ready_fixture(
        base_dir,
        record_id="wp50-nc12-v1",
        prior_runs=["prior-hist-1"],
        use_behavioural_threshold=0.90,
        use_threshold_basis="owner_stated",
        extra_toml=waiver_toml,
        register_record=False,
    )
    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C11"]["met"] is False
        assert "C11" in ev["unmet_criteria"]
        assert "threshold" in ev["criteria"]["C11"]["summary"].lower()


# ---------------------------------------------------------------------------
# NC7: C9 hand-edited table row
# ---------------------------------------------------------------------------


def test_nc7_hand_edited_table_row_c9_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc7", record_id="wp50-nc7-v1")
    table_p = tmp_path / "nc7_table.md"

    # Initial write succeeds
    first = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        write_table=table_p,
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert first["ready"] is True

    # Hand-edit the written row
    orig_text = table_p.read_text(encoding="utf-8")
    edited_text = orig_text.replace("| ready |", "| hand-edited |")
    assert edited_text != orig_text
    table_p.write_text(edited_text, encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        app(
            [
                "parity",
                "readiness",
                fx["record_id"],
                "--bar",
                "preprint",
                "--write-table",
                str(table_p),
                "--parity-store",
                str(fx["store"]),
                "--catalog-dir",
                str(fx["cat"]),
                "--decl-path",
                str(fx["decl_path"]),
                "--result-path",
                str(fx["res_path"]),
                "--report-path",
                str(fx["rep_path"]),
                "--mode-state-dir",
                str(fx["msd"]),
            ]
        )
    assert excinfo.value.code != 0
    captured = capsys.readouterr()
    assert "C9" in captured.err
    assert "preprint" in captured.err
    # Hand-edited file is preserved (not silently overwritten)
    assert table_p.read_text(encoding="utf-8") == edited_text


# ---------------------------------------------------------------------------
# NC8: C3 exploratory-mode record
# ---------------------------------------------------------------------------


def test_nc8_exploratory_mode_c3_unmet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(
        tmp_path / "nc8",
        record_id="wp50-nc8-v1",
        mode="exploratory",
        register_record=False,
    )
    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C3"]["met"] is False
        assert "C3" in ev["unmet_criteria"]


# ---------------------------------------------------------------------------
# NC13: Evidence paths outside configured store (e.g. under /tmp)
# ---------------------------------------------------------------------------


def test_nc13_evidence_path_outside_configured_store_refused_both_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "nc13", record_id="wp50-nc13-v1")

    outside_path = "/tmp/wp50_outside_evidence/rogue_dump.npz"
    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    res_obj["cells"][0]["evidence_paths"] = [outside_path]
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["criteria"]["C2"]["met"] is False
        assert "C2" in ev["unmet_criteria"]
        assert outside_path in ev["criteria"]["C2"]["summary"]
        assert str(fx["store"]) in ev["criteria"]["C2"]["summary"]

    with pytest.raises(SystemExit) as excinfo:
        app(
            [
                "parity",
                "readiness",
                fx["record_id"],
                "--bar",
                "submission",
                "--parity-store",
                str(fx["store"]),
                "--catalog-dir",
                str(fx["cat"]),
                "--decl-path",
                str(fx["decl_path"]),
                "--result-path",
                str(fx["res_path"]),
                "--report-path",
                str(fx["rep_path"]),
                "--mode-state-dir",
                str(fx["msd"]),
            ]
        )
    assert excinfo.value.code != 0
    err = capsys.readouterr().err
    assert "C2" in err
    assert "submission" in err
    assert outside_path in err


# ---------------------------------------------------------------------------
# NC14: --bar omitted -> usage error
# ---------------------------------------------------------------------------


def test_nc14_bar_omitted_or_invalid_usage_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        app(["parity", "readiness", "some-record"])
    assert excinfo.value.code != 0

    with pytest.raises(SystemExit) as excinfo_bad:
        app(["parity", "readiness", "some-record", "--bar", "invalid-bar"])
    assert excinfo_bad.value.code != 0

    with pytest.raises(ValueError, match="bar"):
        evaluate_readiness("some-record", bar="bogus", parity_store=tmp_path)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Additional C2, C4, C5, C6, C7, C8, C10 checks + MCP tool
# ---------------------------------------------------------------------------


def test_c2_allows_transcript_unavailable_and_bundle_absent_with_counts_stated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "c2_dg", record_id="wp50-c2dg-v1")

    # Mark one T3 bundle member as absent and recompute bundle_sha256 + report hashes?
    # Simpler: plant a missing transcript path on a judgement with valid content?
    # Even simpler: check real BUNDLE_MEMBER_ABSENT via report with an absent input member
    rep_obj = json.loads(fx["rep_path"].read_text(encoding="utf-8"))
    bsha = rep_obj["bundle_sha256"]
    pstore = ParityStore(fx["store"])
    manifest = json.loads(pstore.get_bytes(bsha).decode("utf-8"))
    for item in manifest.get("inputs", []):
        item["status"] = "absent"
    new_bsha = pstore.put_bytes((json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8"))
    rep_obj["bundle_sha256"] = new_bsha
    body = {k: v for k, v in rep_obj.items() if k != "badge"}
    from bathos.parity.badge import render_t0, render_t1
    from bathos.parity.report import canonical_report_bytes

    h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    t0 = render_t0(body, h1)
    rep_obj["badge"] = {"t0": t0, "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    fx["rep_path"].write_text(
        json.dumps(rep_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    ev = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert ev["ready"] is True
    assert ev["criteria"]["C2"]["met"] is True
    assert ev["criteria"]["C2"]["details"]["bundle_member_absent_count"] >= 1
    assert "BUNDLE_MEMBER_ABSENT" in ev["criteria"]["C2"]["summary"]


def test_c4_c5_c6_c7_c8_c10_unmet_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)

    # C4: missing negative control
    fx4 = _build_ready_fixture(
        tmp_path / "c4", record_id="wp50-c4-v1", seed_nc=False, register_record=False
    )
    ev4 = evaluate_readiness(
        fx4["record_id"],
        bar="preprint",
        parity_store=fx4["store"],
        catalog_dir=fx4["cat"],
        decl_path=fx4["decl_path"],
        result_path=fx4["res_path"],
        report_path=fx4["rep_path"],
        mode_state_dir=fx4["msd"],
        ci_status="green",
    )
    assert ev4["criteria"]["C4"]["met"] is False

    # C5: incomplete env
    fx5 = _build_ready_fixture(
        tmp_path / "c5", record_id="wp50-c5-v1", env_completeness="partial", register_record=False
    )
    ev5 = evaluate_readiness(
        fx5["record_id"],
        bar="preprint",
        parity_store=fx5["store"],
        catalog_dir=fx5["cat"],
        decl_path=fx5["decl_path"],
        result_path=fx5["res_path"],
        report_path=fx5["rep_path"],
        mode_state_dir=fx5["msd"],
        ci_status="green",
    )
    assert ev5["criteria"]["C5"]["met"] is False

    # C6: drift not_run
    fx6 = _build_ready_fixture(
        tmp_path / "c6", record_id="wp50-c6-v1", drift_status="not_run", register_record=False
    )
    ev6 = evaluate_readiness(
        fx6["record_id"],
        bar="preprint",
        parity_store=fx6["store"],
        catalog_dir=fx6["cat"],
        decl_path=fx6["decl_path"],
        result_path=fx6["res_path"],
        report_path=fx6["rep_path"],
        mode_state_dir=fx6["msd"],
        ci_status="green",
    )
    assert ev6["criteria"]["C6"]["met"] is False

    # C7 & C8: missing report + failing CI
    fx7 = _build_ready_fixture(tmp_path / "c7", record_id="wp50-c7-v1")
    fx7["rep_path"].unlink()
    ev7 = evaluate_readiness(
        fx7["record_id"],
        bar="preprint",
        parity_store=fx7["store"],
        catalog_dir=fx7["cat"],
        decl_path=fx7["decl_path"],
        result_path=fx7["res_path"],
        mode_state_dir=fx7["msd"],
        ci_status="failing",
    )
    assert ev7["criteria"]["C7"]["met"] is False
    assert ev7["criteria"]["C8"]["met"] is False

    # C10: load-bearing unprobed assumption
    unprobed_toml = (
        "\n[[assumption]]\n"
        'id = "a_unprobed"\n'
        'text = "Batch norm statistics match"\n'
        "load_bearing = true\n"
        'status = "unprobed"\n'
        'probe = "Probe BN stats on held-out inputs"\n'
    )
    fx10 = _build_ready_fixture(
        tmp_path / "c10",
        record_id="wp50-c10-v1",
        extra_toml=unprobed_toml,
        include_probed_assumption=False,
        register_record=False,
    )
    ev10 = evaluate_readiness(
        fx10["record_id"],
        bar="preprint",
        parity_store=fx10["store"],
        catalog_dir=fx10["cat"],
        decl_path=fx10["decl_path"],
        result_path=fx10["res_path"],
        report_path=fx10["rep_path"],
        mode_state_dir=fx10["msd"],
        ci_status="green",
    )
    assert ev10["criteria"]["C10"]["met"] is False


def test_mcp_parity_readiness_tool_success_unmet_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    # Missing bar -> invalid_param
    bad = parity_readiness_tool(record="some-rec", bar="")
    assert bad["ok"] is False
    assert bad["error_code"] == BathosErrorCode.INVALID_PARAM.value

    fx = _build_ready_fixture(
        tmp_path / "mcp",
        record_id="wp50-mcp-v1",
        stage_default="advisory",
        stage_overrides={"G08": "shadow"},
    )
    ok_res = parity_readiness_tool(
        record=fx["record_id"],
        bar="preprint",
        parity_store=str(fx["store"]),
        catalog_dir=str(fx["cat"]),
        decl_path=str(fx["decl_path"]),
        result_path=str(fx["res_path"]),
        report_path=str(fx["rep_path"]),
        mode_state_dir=str(fx["msd"]),
        ci_status="green",
    )
    assert ok_res["ok"] is True
    assert ok_res["ready"] is True

    unmet_res = parity_readiness_tool(
        record=fx["record_id"],
        bar="submission",
        parity_store=str(fx["store"]),
        catalog_dir=str(fx["cat"]),
        decl_path=str(fx["decl_path"]),
        result_path=str(fx["res_path"]),
        report_path=str(fx["rep_path"]),
        mode_state_dir=str(fx["msd"]),
        ci_status="green",
    )
    assert unmet_res["ok"] is False
    assert unmet_res["ready"] is False
    assert unmet_res["error_code"] == BathosErrorCode.PARITY_READINESS_ERROR.value
    assert "C1" in unmet_res["unmet_criteria"]

    import asyncio

    async_res = asyncio.run(
        mcp_parity_readiness_tool(
            record=fx["record_id"],
            bar="preprint",
            parity_store=str(fx["store"]),
            catalog_dir=str(fx["cat"]),
            decl_path=str(fx["decl_path"]),
            result_path=str(fx["res_path"]),
            report_path=str(fx["rep_path"]),
            mode_state_dir=str(fx["msd"]),
            ci_status="green",
        )
    )
    assert async_res["ok"] is True

    gate_nc_bad = asyncio.run(
        mcp_parity_readiness_tool(
            record=fx["record_id"],
            bar="preprint",
            parity_store=str(fx["store"]),
            catalog_dir=str(fx["cat"]),
            decl_path=str(fx["decl_path"]),
            result_path=str(fx["res_path"]),
            report_path=str(fx["rep_path"]),
            mode_state_dir=str(fx["msd"]),
            ci_status="green",
            gate_nc_status="failing",
        )
    )
    assert gate_nc_bad["ok"] is False
    assert "C4" in gate_nc_bad["unmet_criteria"]


def test_c8_fails_closed_when_ci_status_unrecorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "c8_closed", record_id="wp50-c8closed-v1")

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
        )
        assert ev["ready"] is False
        assert ev["criteria"]["C8"]["met"] is False
        assert "C8" in ev["unmet_criteria"]
        assert ev["criteria"]["C8"]["details"]["reason"] == "ci_status_unverified"
        assert ev["criteria"]["C8"]["details"]["observed_status"] is None

    # Probe callback and <store>/ci/<record_id>.json both satisfy C8 cleanly
    via_probe = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_probe=lambda _repo, rev: {"status": "green", "revision": rev},
    )
    assert via_probe["ready"] is True
    assert via_probe["criteria"]["C8"]["met"] is True

    ci_dir = fx["store"] / "ci"
    ci_dir.mkdir(parents=True, exist_ok=True)
    (ci_dir / f"{fx['record_id']}.json").write_text(
        json.dumps({"status": "green", "revision": fx["commit"]}),
        encoding="utf-8",
    )
    via_store = evaluate_readiness(
        fx["record_id"],
        bar="submission",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
    )
    assert via_store["ready"] is True
    assert via_store["criteria"]["C8"]["met"] is True


def test_c4_rejects_non_failing_nc_and_cli_gate_nc_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "c4_nc", record_id="wp50-c4nc-v1")
    nc_json = fx["store"] / "negative_controls" / fx["record_id"] / "score-main.json"
    orig_nc = json.loads(nc_json.read_text(encoding="utf-8"))

    # Case 1: n_failed == 0
    nc_json.write_text(json.dumps({**orig_nc, "n_failed": 0}), encoding="utf-8")
    ev_nf = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert ev_nf["criteria"]["C4"]["met"] is False
    assert "n_failed=0" in ev_nf["criteria"]["C4"]["summary"]

    # Case 2: passed == False
    nc_json.write_text(json.dumps({**orig_nc, "passed": False}), encoding="utf-8")
    ev_pf = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert ev_pf["criteria"]["C4"]["met"] is False
    assert "passed=False" in ev_pf["criteria"]["C4"]["summary"]

    # Case 3: discriminated == False
    nc_json.write_text(json.dumps({**orig_nc, "discriminated": False}), encoding="utf-8")
    ev_df = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert ev_df["criteria"]["C4"]["met"] is False
    assert "discriminated=False" in ev_df["criteria"]["C4"]["summary"]

    # Case 4: matching arrays in NC evidence (fails gating metric check)
    nc_json.write_text(json.dumps(orig_nc), encoding="utf-8")
    from bathos.parity.grader_kinds import write_negative_control_evidence

    same_arr = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    write_negative_control_evidence(
        store=fx["store"],
        record_id=fx["record_id"],
        use_id="score-main",
        run_id=orig_nc["run_id"],
        nc_run_id=f"{orig_nc['run_id']}-same",
        actor=orig_nc["actor"],
        ours_arrays={"scores": same_arr},
        reference_arrays={"scores": same_arr},
        n_crashed=0,
        defect_location="implementation",
    )
    ev_same = evaluate_readiness(
        fx["record_id"],
        bar="preprint",
        parity_store=fx["store"],
        catalog_dir=fx["cat"],
        decl_path=fx["decl_path"],
        result_path=fx["res_path"],
        report_path=fx["rep_path"],
        mode_state_dir=fx["msd"],
        ci_status="green",
    )
    assert ev_same["criteria"]["C4"]["met"] is False

    # Case 5: restore valid NC and refuse via CLI --gate-nc-status failing
    write_negative_control_evidence(
        store=fx["store"],
        record_id=fx["record_id"],
        use_id="score-main",
        run_id=orig_nc["run_id"],
        nc_run_id=f"{orig_nc['run_id']}-restored",
        actor=orig_nc["actor"],
        ours_arrays={"scores": np.array([1.0, 2.0, 3.0], dtype=np.float32)},
        reference_arrays={"scores": np.array([10.0, 20.0, 30.0], dtype=np.float32)},
        n_crashed=0,
        defect_location="implementation",
    )
    with pytest.raises(SystemExit) as excinfo:
        app(
            [
                "parity",
                "readiness",
                fx["record_id"],
                "--bar",
                "preprint",
                "--parity-store",
                str(fx["store"]),
                "--catalog-dir",
                str(fx["cat"]),
                "--decl-path",
                str(fx["decl_path"]),
                "--result-path",
                str(fx["res_path"]),
                "--report-path",
                str(fx["rep_path"]),
                "--mode-state-dir",
                str(fx["msd"]),
                "--ci-status",
                "green",
                "--gate-nc-status",
                "failing",
            ]
        )
    assert excinfo.value.code != 0
    assert "C4" in capsys.readouterr().err


def test_c10_toy_declared_deviation_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_code_key_seed(monkeypatch)
    fx = _build_ready_fixture(tmp_path / "c10_toy_dev", record_id="wp50-c10toydev-v1")

    res_obj = json.loads(fx["res_path"].read_text(encoding="utf-8"))
    # Append an uncounted toy-tier declared_deviation cell lacking §3.17.6 evidence
    res_obj["cells"].append(
        {
            "cell_id": "toy-dev-cell-1",
            "component_id": "model",
            "use_id": "score-main",
            "data_tier": "toy",
            "pairing": "fixture",
            "declared_kind": "within_tolerance",
            "verdict": "declared_deviation",
            "flags": ["deviation_unevidenced"],
            "overlays": [],
            "discrepancy_ids": [],
        }
    )
    fx["res_path"].write_text(
        json.dumps(res_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    for bar in ("preprint", "submission"):
        ev = evaluate_readiness(
            fx["record_id"],
            bar=bar,
            parity_store=fx["store"],
            catalog_dir=fx["cat"],
            decl_path=fx["decl_path"],
            result_path=fx["res_path"],
            report_path=fx["rep_path"],
            mode_state_dir=fx["msd"],
            ci_status="green",
        )
        assert ev["criteria"]["C10"]["met"] is False
        assert "C10" in ev["unmet_criteria"]
        assert "toy-dev-cell-1" in ev["criteria"]["C10"]["summary"]


def test_table_roundtrip_helper() -> None:
    sample_md = render_readiness_table(
        [
            {
                "record_id": "rec-a",
                "repo": "https://github.com/org/repo",
                "prong": "reimplementation",
                "badge": "PASSES BITWISE 1/1 · std 1.0.0",
                "bar": "preprint",
                "readiness_status": "ready",
                "date_checked": "2026-12-09",
            }
        ]
    )
    rows = parse_readiness_table(sample_md)
    assert len(rows) == 1
    assert rows[0]["record_id"] == "rec-a"
    assert render_readiness_table(rows) == sample_md
