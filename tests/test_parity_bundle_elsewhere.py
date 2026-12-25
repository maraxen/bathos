"""Evidence made elsewhere reaches the paper's store complete, or fails loudly (debts 4391, 4419, 4492)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import tomlkit

from bathos.cli_cyclopts import app
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.ingest import ParityIngestError, ingest_parity_bundle
from tests import test_parity_raised_calls as raised_calls
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_wp32 import (
    REPO_ROOT,
    _default_judgements,
    _install_reference_targets,
    _make_control_declaration,
    _seed_registry_and_nc,
    _setup_store,
    _write_judgements_jsonl,
)

REC = "elsewhere-rec"


def _bth(capsys: pytest.CaptureFixture[str], *args: object) -> tuple[int, str]:
    capsys.readouterr()
    code = 0
    try:
        app([str(a) for a in args])
    except SystemExit as exc:
        code = int(exc.code or 0)
    out = capsys.readouterr()
    return code, out.out + out.err


def _make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **cell_over: Any) -> dict[str, Any]:
    """One declared record with two cells, and two adapters that each expose one cell's knob."""
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    monkeypatch.setenv("BTH_PROJECT_SLUG", "wp32-ref-cli")
    store = _setup_store(tmp_path)
    ours, ref, _cli_sha, py_sha = _install_reference_targets(tmp_path)
    adapters = {}
    for name, drop in (("precision", "seed"), ("seed", "precision")):
        path = tmp_path / f"ours_{name}.toml"
        path.write_text(ours.read_text().replace(f'{drop} = "--{drop}"\n', ""), encoding="utf-8")
        adapters[name] = path
    decl = _make_control_declaration(record_id=REC, ref_exe_sha=py_sha)
    seed_cell = {
        **decl["cell_plan"][0],
        "cell_id": "cell_seed",
        "knob_setting": {"seed": 0},
        **cell_over,
    }
    decl["cell_plan"].append(seed_cell)
    if cell_over.get("pooling_rule") == "per_input":
        decl["use"][0]["min_n"] = 2
    store.put_bytes(b"wp32-tol-dump-seed")  # the dump the tolerance's basis cites
    cat = tmp_path / "cat"
    _seed_registry_and_nc(store, decl, cat)
    jdg = _write_judgements_jsonl(tmp_path / "judgements.jsonl", _default_judgements())
    decl_path = tmp_path / "decl.bth.toml"
    decl_path.write_text(tomlkit.dumps(decl), encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store.root, repo_root=REPO_ROOT)
    return {
        "store": store,
        "cat": cat,
        "decl": decl_path,
        "ref": ref,
        "jdg": jdg,
        "adapters": adapters,
        "tmp": tmp_path,
    }


def _parity_run(env: dict[str, Any], name: str, out: str) -> Path:
    from bathos_parity_runner.bundle import run_standalone_bundle

    return run_standalone_bundle(
        declaration=env["decl"],
        adapter=env["adapters"][name],
        reference_adapter=env["ref"],
        out_dir=env["tmp"] / out,
        judgements_path=env["jdg"],
        base_dir=env["tmp"],
    ).bundle_dir


def _grade(
    capsys: pytest.CaptureFixture[str], env: dict[str, Any], store: Path, cat: Path, *extra: object
) -> tuple[int, str]:
    return _bth(
        capsys,
        "parity",
        "grade",
        env["decl"],
        "--parity-store",
        store,
        "--catalog-dir",
        cat,
        "--out",
        env["tmp"] / "result.json",
        "--no-track",
        *extra,
    )


def _result(env: dict[str, Any]) -> dict[str, Any]:
    return json.loads((env["tmp"] / "result.json").read_text(encoding="utf-8"))


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_two_step_ingest_export_import_verify_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    for name in ("precision", "seed"):
        bundle = _parity_run(env, name, f"out_{name}")
        code, out = _bth(capsys, "parity", "ingest", bundle, "--parity-store", store)
        assert code == 0, out
    assert len(list((store / "standalone_runs" / REC).glob("*.json"))) == 2

    before = _files(store)
    code, out = _bth(capsys, "parity", "ingest", bundle, "--parity-store", store)
    assert code == 0, out
    assert _files(store) == before, "ingesting the same bundle again changes nothing"

    code, out = _grade(capsys, env, store, env["cat"])
    assert code == 0, out
    result = _result(env)
    assert [c["verdict"] for c in result["cells"]] == ["pass", "pass"], result["cells"]
    assert result["provenance"] == "standalone"

    code, out = _bth(
        capsys,
        "parity",
        "report",
        "build",
        tmp_path / "result.json",
        "--decl-path",
        env["decl"],
        "--parity-store",
        store,
        "--catalog-dir",
        env["cat"],
        "--out",
        tmp_path / "report.json",
    )
    assert code == 0, out

    # Without the receipts the two evidence runs are unknown: export refuses and writes nothing.
    (store / "standalone_runs").rename(tmp_path / "held_receipts")
    code, out = _bth(
        capsys,
        "parity",
        "export",
        tmp_path / "report.json",
        "--result-path",
        tmp_path / "result.json",
        "--decl-path",
        env["decl"],
        "--out",
        tmp_path / "rec.tar",
        "--parity-store",
        store,
        "--catalog-dir",
        env["cat"],
    )
    assert code != 0, out
    assert not (tmp_path / "rec.tar").exists()
    (tmp_path / "held_receipts").rename(store / "standalone_runs")

    tar = tmp_path / "rec.tar"
    code, out = _bth(
        capsys,
        "parity",
        "export",
        tmp_path / "report.json",
        "--result-path",
        tmp_path / "result.json",
        "--decl-path",
        env["decl"],
        "--out",
        tar,
        "--parity-store",
        store,
        "--catalog-dir",
        env["cat"],
    )
    assert code == 0, out

    other = tmp_path / "paper" / "store"
    code, out = _bth(
        capsys,
        "parity",
        "import",
        tar,
        "--parity-store",
        other,
        "--out-dir",
        tmp_path / "paper" / "out",
    )
    assert code == 0, out
    assert len(list((other / "standalone_runs" / REC).glob("*.json"))) == 2

    # The negative control is a catalog run: parity bundles never write a catalog, so it goes
    # over with `bth bundle`, as any other run does.
    paper_cat = tmp_path / "paper" / "cat"
    paper_cat.mkdir()
    nc_tar = tmp_path / "nc.tar"
    code, out = _bth(
        capsys,
        "bundle",
        "export",
        "run_nc_wp32_1",
        "--out",
        nc_tar,
        "--catalog-dir",
        env["cat"],
        "--allow-missing-sidecar",
    )
    assert code == 0, out
    monkeypatch.setenv("BTH_CATALOG_DIR", str(paper_cat))
    _code, out = _bth(capsys, "migrate", "--to-log", "--no-scheduler")
    empty_report = hashlib.sha256(b"").hexdigest()
    code, out = _bth(
        capsys, "migrate", "--to-log", "--no-scheduler", "--accept-residual", empty_report
    )
    assert code == 0, out
    code, out = _bth(
        capsys,
        "bundle",
        "import",
        nc_tar,
        "--catalog-dir",
        paper_cat,
        "--allow-missing-sidecar",
    )
    assert code == 0, out
    code, out = _grade(capsys, env, other, paper_cat, "--verify")
    assert code == 0, out
    code, out = _bth(
        capsys,
        "parity",
        "report",
        "build",
        tmp_path / "result.json",
        "--decl-path",
        env["decl"],
        "--parity-store",
        other,
        "--catalog-dir",
        paper_cat,
        "--out",
        tmp_path / "paper" / "report.json",
    )
    assert code == 0, out


def test_single_old_receipt_still_works_and_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    first = _parity_run(env, "precision", "out_a")
    ingest_parity_bundle(first, parity_store=store)
    code, out = _grade(capsys, env, store, env["cat"])
    assert code == 0, out

    # What a 0.24.0 store holds: one file per record, without the newer keys.
    (written,) = (store / "standalone_runs" / REC).glob("*.json")
    old = json.loads(written.read_text(encoding="utf-8"))
    del old["bundle_content_sha256"], old["ingested_cells"]
    legacy = store / "standalone_runs" / f"{REC}.json"
    legacy.write_text(json.dumps(old), encoding="utf-8")
    written.unlink()

    code, out = _grade(capsys, env, store, env["cat"], "--verify")
    assert code == 0, out
    before = _files(store)
    assert ingest_parity_bundle(first, parity_store=store)["already_ingested"] is True
    assert _files(store) == before

    result_path, report = tmp_path / "result.json", tmp_path / "report.json"
    args = ("--decl-path", env["decl"], "--parity-store", store, "--catalog-dir", env["cat"])
    code, out = _bth(capsys, "parity", "report", "build", result_path, *args, "--out", report)
    assert code == 0, out
    tar = tmp_path / "old.tar"
    code, out = _bth(
        capsys, "parity", "export", report, "--result-path", result_path, *args, "--out", tar
    )
    assert code == 0, out
    paper = tmp_path / "paper"
    code, out = _bth(
        capsys, "parity", "import", tar, "--parity-store", paper, "--out-dir", tmp_path / "got"
    )
    assert code == 0, out
    assert [p.parent.name for p in (paper / "standalone_runs").rglob("*.json")] == [REC]

    ingest_parity_bundle(_parity_run(env, "seed", "out_b"), parity_store=store)
    assert legacy.read_bytes() == before[f"standalone_runs/{REC}.json"]
    code, out = _grade(capsys, env, store, env["cat"])
    assert code == 0, out
    assert [c["verdict"] for c in _result(env)["cells"]] == ["pass", "pass"]


@pytest.mark.parametrize("old_receipt", [False, True])
def test_same_run_id_with_other_content_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_receipt: bool
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=7))
    first = _parity_run(env, "precision", "out_a")
    second = _parity_run(env, "seed", "out_b")
    monkeypatch.undo()
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    ingest_parity_bundle(first, parity_store=store)
    if old_receipt:
        (written,) = (store / "standalone_runs" / REC).glob("*.json")
        old = json.loads(written.read_text(encoding="utf-8"))
        del old["bundle_content_sha256"]
        (store / "standalone_runs" / f"{REC}.json").write_text(json.dumps(old), encoding="utf-8")
        shutil.rmtree(written.parent)
    before = _files(store)
    with pytest.raises(ParityIngestError, match="already ingested with other content"):
        ingest_parity_bundle(second, parity_store=store)
    assert _files(store) == before


def test_ingest_refuses_a_per_input_cell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _make(
        tmp_path,
        monkeypatch,
        pooling_rule="per_input",
        corpus_sha256=store_corpus_list(_setup_store(tmp_path), ["a" * 63 + "1", "b" * 63 + "2"]),
    )
    store = env["store"].root
    bundle = _parity_run(env, "seed", "out")
    before = _files(store)
    with pytest.raises(ParityIngestError, match="per_input"):
        ingest_parity_bundle(bundle, parity_store=store)
    assert _files(store) == before


@pytest.mark.parametrize("refused", [0, 2])
def test_per_input_table_survives_export_and_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    refused: int,
) -> None:
    """Debt 4492 (1): the import replays to the exporter's bytes, with and without refusals."""
    install_declare_seed(monkeypatch, sys.modules[raised_calls.__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)
    raised_calls._per_input_grade(tmp_path, refused=refused)
    (result,) = (tmp_path / "repo").glob("*result*.json")
    paths = ("--decl-path", tmp_path / "repo" / "pi.parity.bth.toml")
    stores = ("--parity-store", tmp_path / "store", "--catalog-dir", tmp_path / "cat")
    report = tmp_path / "report.json"
    code, out = _bth(capsys, "parity", "report", "build", result, *paths, *stores, "--out", report)
    assert code == 0, out
    tar = tmp_path / "rec.tar"
    code, out = _bth(
        capsys, "parity", "export", report, "--result-path", result, *paths, *stores, "--out", tar
    )
    assert code == 0, out
    code, out = _bth(
        capsys,
        "parity",
        "import",
        tar,
        "--parity-store",
        tmp_path / "paper",
        "--out-dir",
        tmp_path / "paper_out",
    )
    assert code == 0, out


@pytest.mark.parametrize("damage", ["gone", "truncated", "unreadable"])
def test_evidence_of_a_run_that_cannot_be_found_is_never_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    """A 0.24.0 store lost the first receipt at the second ingest; the cell's evidence stayed."""
    if damage == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads everything")
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    for name in ("precision", "seed"):
        ingest_parity_bundle(_parity_run(env, name, f"out_{name}"), parity_store=store)
    receipts = sorted((store / "standalone_runs" / REC).glob("*.json"))
    lost = receipts[0]
    run_id = json.loads(lost.read_text(encoding="utf-8"))["runs"][0]["id"]
    if damage == "gone":
        lost.unlink()
    elif damage == "truncated":
        lost.write_bytes(lost.read_bytes()[:40])
    else:
        lost.chmod(0)

    _code, out = _grade(capsys, env, store, env["cat"])
    lost.exists() and lost.chmod(0o644)
    cells = _result(env)["cells"]
    (cell,) = [c for c in cells if run_id in c["evidence_run_ids"]]
    assert cell["verdict"] == "inconclusive", cells
    assert "unknown_evidence_run" in cell["flags"]
    assert run_id in cell["reason"] and "ingest" in cell["reason"]
    assert [c["verdict"] for c in cells if c is not cell] == ["pass"]
    assert all("reason" not in c for c in cells if c is not cell)
    assert "PASSES" not in out, out
    assert f"RUN NOT FOUND [{cell['cell_id'][:12]}]" in out and run_id in out, out


def test_a_cell_with_catalog_evidence_is_not_left_out_and_a_lost_run_reads_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _make(tmp_path, monkeypatch)
    store = env["store"].root
    ingest_parity_bundle(_parity_run(env, "precision", "out_a"), parity_store=store)
    _grade(capsys, env, store, env["cat"])
    cells = _result(env)["cells"]
    assert cells[1]["verdict"] == "not_covered", cells

    # Evidence for the cell the receipt calls not exposed, from a run the catalog holds.
    arrays = {"scores": np.array([1.0], dtype=np.float32)}
    write_cell_evidence(
        store=env["store"],
        record_id=REC,
        cell_id=cells[1]["cell_id"],
        run_id="run_nc_wp32_1",
        ours_arrays=arrays,
        reference_arrays=arrays,
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides(arrays, arrays),
    )
    _grade(capsys, env, store, env["cat"])
    assert _result(env)["cells"][1]["verdict"] != "not_covered"

    # The same store with the first run's receipt gone: the report and the audit still read it.
    (receipt,) = (store / "standalone_runs" / REC).glob("*.json")
    receipt.unlink()
    _grade(capsys, env, store, env["cat"])
    assert "reason" in _result(env)["cells"][0]
    args = ("--decl-path", env["decl"], "--parity-store", store, "--catalog-dir", env["cat"])
    result_path, report = tmp_path / "result.json", tmp_path / "report.json"
    code, out = _bth(capsys, "parity", "report", "build", result_path, *args, "--out", report)
    assert code == 0, out
    code, out = _bth(capsys, "parity", "audit", REC, "--parity-store", store)
    assert "reason" not in out and "Traceback" not in out, out
    assert code == 0, out
    code, out = _bth(
        capsys,
        "parity",
        "export",
        report,
        "--result-path",
        result_path,
        *args,
        "--out",
        tmp_path / "rec.tar",
    )
    assert code != 0 and not (tmp_path / "rec.tar").exists(), out
