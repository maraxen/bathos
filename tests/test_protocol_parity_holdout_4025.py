"""Tests for Debt #4025: baseline-protocol parity (alias-map aware) and [holdout] fast-path."""

from __future__ import annotations

import hashlib
import json
import sys
import textwrap
from pathlib import Path

from bathos.catalog import init_catalog, read_runs, write_run
from bathos.cli_cyclopts import app
from bathos.runner import run_script
from bathos.schema import Run
from bathos.sidecar import HoldoutSpec, parse_sidecar
from bathos.validate import validate_sidecar
from tests._cyclopts_runner import CyclopticRunner

cli_runner = CyclopticRunner()


def _write_bench_script(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        textwrap.dedent("""
            import json, os, sys
            with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
                json.dump({"ns_per_day": 60.0}, f)
        """),
        encoding="utf-8",
    )


def _setup_project(root: Path, cat: Path, monkeypatch) -> None:
    init_catalog(cat)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "p4025")
    monkeypatch.setenv("BTH_WORKSPACE_ROOT", str(root))
    monkeypatch.chdir(root)
    (root / ".bth.toml").write_text(
        f'[project]\nslug = "p4025"\nroot = "{root}"\n', encoding="utf-8"
    )


def test_baseline_protocol_parity_alias_rename_and_unauthorized_change(
    tmp_path: Path, monkeypatch
) -> None:
    cat = tmp_path / "catalog"
    _setup_project(tmp_path, cat, monkeypatch)

    bth_dir = tmp_path / ".bth"
    bth_dir.mkdir(parents=True, exist_ok=True)
    (bth_dir / "alias_map.toml").write_text(
        textwrap.dedent("""
            [[row]]
            ref = "lr"
            targets = ["learning_rate"]
            equivalence = "identical"
            kind = "semantics"
            note = "Renamed flag"
        """),
        encoding="utf-8",
    )

    script = tmp_path / "scripts" / "benchmarks" / "bench_step.py"
    _write_bench_script(script)

    base_run_id = "11111111-2222-3333-4444-555555555555"
    write_run(
        Run(
            id=base_run_id,
            project_slug="p4025",
            command=f"{sys.executable} {script} --lr 1e-3 --batch-size 32 --dtype bf16 --eval-split val",
            argv=[
                sys.executable,
                str(script),
                "--lr",
                "1e-3",
                "--batch-size",
                "32",
                "--dtype",
                "bf16",
                "--eval-split",
                "val",
            ],
            git_hash="abcd1234",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            outcome="pass",
            metadata=json.dumps({"parity_regime": {"precision": "bf16", "scored_scope": "all"}}),
        ),
        cat,
    )

    sidecar = tmp_path / "scripts" / "benchmarks" / "bench_step.bth.toml"
    sidecar.write_text(
        textwrap.dedent(f"""
            [benchmark]
            baseline_ref = "{base_run_id[:12]}"
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50"

            [parity.regime]
            precision = "bf16"
            scored_scope = "all"

            [outcomes.pass]
            condition = "ns_per_day >= 50"
            decision = "accept"
            reasoning = "ok"

            [outcomes.fail]
            condition = "ns_per_day < 50"
            decision = "reject"
            reasoning = "slow"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
        """),
        encoding="utf-8",
    )

    # 1. Renamed knob (`--learning-rate` via alias_map `lr`) with identical protocol -> PASS
    rc_ok = run_script(
        argv=[
            sys.executable,
            str(script),
            "--learning-rate",
            "1e-3",
            "--batch-size",
            "32",
            "--dtype",
            "bf16",
            "--eval-split",
            "val",
        ],
        project_slug="p4025",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert rc_ok == 0
    cand_runs = [r for r in read_runs(cat) if r.id != base_run_id]
    assert len(cand_runs) == 1
    pp_meta = json.loads(cand_runs[0].metadata)["protocol_parity"]
    assert pp_meta["status"] == "matched"
    assert any("lr->learning_rate" in s for s in pp_meta["renamed_knobs_matched"])

    # 2. Negative control: unauthorized protocol change (`--batch-size 64`, `--eval-split test`) -> FAIL LOUDLY
    rc_bad = run_script(
        argv=[
            sys.executable,
            str(script),
            "--learning-rate",
            "1e-3",
            "--batch-size",
            "64",
            "--dtype",
            "bf16",
            "--eval-split",
            "test",
        ],
        project_slug="p4025",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
    )
    assert rc_bad == 1


def test_holdout_fast_path_auto_populates_heldout_inputs_and_blocks_overlap(
    tmp_path: Path, monkeypatch
) -> None:
    cat = tmp_path / "catalog"
    _setup_project(tmp_path, cat, monkeypatch)

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    h1 = data_dir / "hold1.bin"
    h2 = data_dir / "hold2.bin"
    h1.write_bytes(b"holdout-sample-1")
    h2.write_bytes(b"holdout-sample-2")
    h1_sha = hashlib.sha256(h1.read_bytes()).hexdigest()
    h2_sha = hashlib.sha256(h2.read_bytes()).hexdigest()

    script = tmp_path / "scripts" / "benchmarks" / "bench_holdout.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        textwrap.dedent("""
            import json, os
            assert os.environ.get("BTH_HELDOUT_FAST_PATH") == "1"
            with open(os.environ["BTH_RESULTS_PATH"], "w") as f:
                json.dump({"ns_per_day": 65.0}, f)
        """),
        encoding="utf-8",
    )
    sc_path = tmp_path / "scripts" / "benchmarks" / "bench_holdout.bth.toml"
    dev_file = data_dir / "dev_corpus.bin"
    dev_file.write_bytes(b"dev-only-corpus")
    sc_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = ""
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50"

            [parity]
            inputs = ["../../data/dev_corpus.bin"]

            [holdout]
            kind = "held_out_split"
            unit = "system"
            pool = ["../../data/hold1.bin", "../../data/hold2.bin"]
            floor = 2

            [outcomes.pass]
            condition = "ns_per_day >= 50"
            decision = "accept"
            reasoning = "ok"

            [outcomes.fail]
            condition = "ns_per_day < 50"
            decision = "reject"
            reasoning = "slow"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)
    assert sc.holdout == HoldoutSpec(
        kind="held_out_split",
        unit="system",
        pool=["../../data/hold1.bin", "../../data/hold2.bin"],
        floor=2,
    )
    val = validate_sidecar(sc, sc_path)
    assert val.ok, val.errors

    # CLI `--heldout-fast-path` auto-populates heldout_inputs from pool & sets BTH_HELDOUT_FAST_PATH=1
    cli_res = cli_runner.invoke(
        app,
        [
            "run",
            "--heldout-fast-path",
            "--project-slug",
            "p4025",
            "--catalog-dir",
            str(cat),
            str(script),
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    runs = read_runs(cat)
    assert len(runs) == 1
    meta = json.loads(runs[0].metadata)
    assert meta["holdout_verified"] is True
    assert meta["holdout"]["fast_path"] is True
    assert set(meta["heldout_inputs"]) == {h1_sha, h2_sha}

    # Negative control: prior exploratory run touching h1_sha -> overlap detected & blocked
    write_run(
        Run(
            id="eeeeeeee-1111-2222-3333-444444444444",
            project_slug="p4025",
            command="python explore.py",
            argv=["python", "explore.py"],
            git_hash="deadbeef",
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            outcome="observed",
            epistemic_class="exploratory",
            input_digests=json.dumps([h1_sha]),
        ),
        cat,
    )
    rc_overlap = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p4025",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        heldout_fast_path=True,
    )
    assert rc_overlap == 1


def test_holdout_fast_path_rejects_commit_drift_and_unmet_floor(
    tmp_path: Path, monkeypatch
) -> None:
    cat = tmp_path / "catalog"
    _setup_project(tmp_path, cat, monkeypatch)

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    h1 = data_dir / "h1.bin"
    h1.write_bytes(b"only-one")

    script = tmp_path / "scripts" / "benchmarks" / "bench_fp.py"
    _write_bench_script(script)

    anchor_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    write_run(
        Run(
            id=anchor_id,
            project_slug="p4025",
            command="python anchor.py",
            argv=["python", "anchor.py"],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            status="completed",
            exit_code=0,
            outcome="pass",
        ),
        cat,
    )

    sc_path = tmp_path / "scripts" / "benchmarks" / "bench_fp.bth.toml"
    sc_path.write_text(
        textwrap.dedent(f"""
            [benchmark]
            baseline_ref = "{anchor_id[:12]}"
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50"

            [holdout]
            kind = "held_out_split"
            unit = "system"
            pool = ["../../data/h1.bin"]
            floor = 1

            [outcomes.pass]
            condition = "ns_per_day >= 50"
            decision = "accept"
            reasoning = "ok"

            [outcomes.fail]
            condition = "ns_per_day < 50"
            decision = "reject"
            reasoning = "slow"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
        """),
        encoding="utf-8",
    )

    # Init a real git repo in tmp_path so git.hash != "0"*40 -> commit drift blocked!
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    rc_drift = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p4025",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        heldout_fast_path=True,
    )
    assert rc_drift == 1

    # Matching commit but unmet floor (floor=2 with 1 pool item) -> validation & fast-path reject!
    sc_path.write_text(
        sc_path.read_text().replace("floor = 1", "floor = 2"),
        encoding="utf-8",
    )
    val = validate_sidecar(parse_sidecar(sc_path), sc_path)
    assert not val.ok
    assert any("exceeds [holdout].pool size" in e.message for e in val.errors)


def test_holdout_fast_path_fails_closed_on_missing_anchor_or_failed_ref_reexec(
    tmp_path: Path, monkeypatch
) -> None:
    from bathos.mcp import run_tool
    from bathos.protocol_parity import verify_holdout_overlap_and_fast_path

    cat = tmp_path / "catalog"
    _setup_project(tmp_path, cat, monkeypatch)

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    h1 = data_dir / "h1.bin"
    h1.write_bytes(b"holdout-1")
    h1_sha = hashlib.sha256(h1.read_bytes()).hexdigest()

    script = tmp_path / "scripts" / "benchmarks" / "bench_failclosed.py"
    _write_bench_script(script)
    sc_path = tmp_path / "scripts" / "benchmarks" / "bench_failclosed.bth.toml"
    sc_path.write_text(
        textwrap.dedent("""
            [benchmark]
            baseline_ref = ""
            metric = "ns_per_day"
            regression_threshold = 0.05
            target = "> 50"

            [holdout]
            kind = "held_out_split"
            unit = "system"
            pool = ["../../data/h1.bin"]
            floor = 1

            [outcomes.pass]
            condition = "ns_per_day >= 50"
            decision = "accept"
            reasoning = "ok"

            [outcomes.fail]
            condition = "ns_per_day < 50"
            decision = "reject"
            reasoning = "slow"
            is_residual = true

            [result_schema]
            ns_per_day = "float"
        """),
        encoding="utf-8",
    )
    sc = parse_sidecar(sc_path)

    # 1. Explicit derived_from anchor that is missing from catalog fails closed
    res_missing_anchor = verify_holdout_overlap_and_fast_path(
        sidecar=sc,
        sidecar_dir=sc_path.parent,
        catalog_dir=cat,
        project_slug="p4025",
        run_input_digests=json.dumps([h1_sha]),
        git_hash="deadbeef",
        heldout_fast_path=True,
        derived_from="missing-anchor-run",
    )
    assert res_missing_anchor.ok is False
    assert res_missing_anchor.verified is False
    assert any("could not be resolved" in e for e in res_missing_anchor.errors)

    # 2. Failed/missing reference re-execution fails closed and never yields verified=True
    res_bad_reexec = verify_holdout_overlap_and_fast_path(
        sidecar=sc,
        sidecar_dir=sc_path.parent,
        catalog_dir=cat,
        project_slug="p4025",
        run_input_digests=json.dumps([h1_sha]),
        git_hash="deadbeef",
        heldout_fast_path=True,
        linked_obs_run_id="missing-obs-run",
    )
    assert res_bad_reexec.ok is False
    assert res_bad_reexec.verified is False
    assert res_bad_reexec.valid_ref_reexec is False

    # 3. Runner also rejects missing derived_from without persisting holdout_verified=True
    rc_bad = run_script(
        argv=[sys.executable, str(script)],
        project_slug="p4025",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=tmp_path,
        derived_from="missing-anchor-run",
        heldout_fast_path=True,
    )
    assert rc_bad == 1
    assert read_runs(cat) == []

    # 4. MCP run_tool rejects heldout_fast_path combined with on_remote
    remote_err = run_tool(
        script_path=str(script),
        project_root=str(tmp_path),
        on_remote="engaging",
        heldout_fast_path=True,
    )
    assert remote_err["ok"] is False
    assert remote_err["error_code"] == "invalid_param"
