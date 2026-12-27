"""Which bathos version graded a parity record is stored, kept and shown (debt #4362)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

import bathos
from bathos import runtime_info
from bathos.cli_cyclopts import app
from bathos.parity.graded_by import UNKNOWN_LINE, graded_line
from bathos.parity.history import query_parity_history
from bathos.parity.ledger import (
    KIND_REGISTRATION,
    append_declaration_once,
    read_entries,
    verify_chain,
)
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.report import (
    build_parity_report,
    render_report_markdown,
    verify_parity_report,
)
from bathos.parity.store import ParityStore
from bathos.runtime_info import BathosIdentity
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_judgements import install_declare_seed
from tests.test_parity_portable import _make_graded_record

COMMIT = "abc1234" + "0" * 33


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[_make_graded_record.__module__])


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _set_build(monkeypatch: pytest.MonkeyPatch, version: str, source: str, dirty: bool | None) -> None:
    """Run as bathos *version*, installed as *source*."""
    release = source == "wheel_release"
    identity = BathosIdentity(
        version=version,
        commit=None if release else COMMIT,
        commit_dirty=None if release else dirty,
        commit_source=source,
    )
    monkeypatch.setattr(bathos, "__version__", version)
    monkeypatch.setattr(runtime_info, "get_bathos_identity", lambda: identity)


def _bth(rec: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *args: str) -> str:
    monkeypatch.chdir(rec["proj"])
    res = CyclopticRunner().invoke(app, ["parity", *args])
    assert res.exit_code == 0, res.output
    return res.stdout


def _stores(rec: dict[str, Any]) -> list[str]:
    return ["--parity-store", str(rec["store_dir"]), "--catalog-dir", str(rec["cat_dir"])]


def _grade(rec: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *extra: str) -> str:
    return _bth(rec, monkeypatch, "grade", str(rec["decl_path"]), *_stores(rec), "--no-track", *extra)


def _register(rec: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _bth(
        rec,
        monkeypatch,
        "register",
        str(rec["decl_path"]),
        "--result-path",
        str(rec["result_path"]),
        *_stores(rec),
    )


def _history(rec: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *extra: str) -> str:
    return _bth(rec, monkeypatch, "history", "--parity-store", str(rec["store_dir"]), *extra)


def _pages(rec: dict[str, Any]) -> list[str]:
    from fastapi.testclient import TestClient

    from bathos.viz.server import create_app

    client = TestClient(
        create_app([], workspace_root=rec["proj"], parity_store=str(rec["store_dir"]))
    )
    rid = rec["record_id"]
    return [
        client.get(url).text
        for url in ("/parity", f"/parity/records/{rid}", f"/parity/records/{rid}/history")
    ]


@pytest.mark.parametrize(
    ("version", "source", "dirty", "line"),
    [
        ("0.24.1", "wheel_release", None, "graded by bathos 0.24.1"),
        ("0.24.1rc1", "editable_git", False, "graded by bathos 0.24.1rc1 (commit abc1234)"),
        (
            "0.24.1rc1",
            "editable_git",
            True,
            "graded by bathos 0.24.1rc1 (commit abc1234, uncommitted changes)",
        ),
        ("0.24.1", "direct_url_vcs", False, "graded by bathos 0.24.1 (commit abc1234)"),
    ],
)
def test_every_surface_says_who_graded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    source: str,
    dirty: bool | None,
    line: str,
) -> None:
    _set_build(monkeypatch, version, source, dirty)
    rec = _make_graded_record(tmp_path, num_cells=1)
    result = json.loads(rec["result_path"].read_text())
    assert result["grader_version"] == version
    if source == "wheel_release":
        assert "grader_build" not in result
    else:
        assert result["grader_build"] == {
            "commit": COMMIT,
            "commit_dirty": dirty,
            "commit_source": source,
        }

    assert line in _grade(rec, monkeypatch).splitlines()
    assert line in _grade(rec, monkeypatch, "--verify").splitlines()
    report_path = str(rec["report_path"])
    built = _bth(
        rec,
        monkeypatch,
        "report",
        "build",
        str(rec["result_path"]),
        "--decl-path",
        str(rec["decl_path"]),
        *_stores(rec),
    )
    assert line in built.splitlines()
    assert f"**{line}**" in _bth(rec, monkeypatch, "report", "render", report_path)
    assert line in _bth(rec, monkeypatch, "report", "render", report_path, "--format", "html")
    for layer in ("L0", "L1"):
        assert line in _bth(rec, monkeypatch, "report", "show", report_path, "--layer", layer)
    shown = json.loads(_bth(rec, monkeypatch, "report", "show", report_path, "--json"))
    assert shown["l0"]["graded_by"] == line

    _register(rec, monkeypatch)
    assert f"    {line}" in _history(rec, monkeypatch).splitlines()
    row = json.loads(_history(rec, monkeypatch, "--json"))["records"][0]
    assert row["graded_by"] == line
    assert row["badge"]["graded_by"] == line
    listing, page, history_page = _pages(rec)
    assert line in listing and f'title="{line}"' in listing
    assert line in page
    assert line in history_page

    entry = [e for e in read_entries(rec["store_dir"]) if e.kind == KIND_REGISTRATION][-1]
    payload = json.loads(entry.payload)
    assert payload["grader_version"] == version
    assert payload.get("grader_build") == result.get("grader_build")
    assert verify_chain(rec["store_dir"]).ok


def test_verify_keeps_the_stored_build_and_names_the_report_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_build(monkeypatch, "0.24.1", "editable_git", True)
    rec = _make_graded_record(tmp_path, num_cells=1)
    before = rec["result_path"].read_bytes()

    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    out = _grade(rec, monkeypatch, "--verify")
    assert "graded by bathos 0.24.1 (commit abc1234, uncommitted changes)" in out
    assert rec["result_path"].read_bytes() == before

    _path, report = build_parity_report(
        rec["result_path"],
        decl_path=rec["decl_path"],
        parity_store=rec["store_dir"],
        catalog_dir=rec["cat_dir"],
    )
    assert graded_line(report) == (
        "graded by bathos 0.24.1 (commit abc1234, uncommitted changes); "
        "report built by bathos 0.24.1"
    )
    # A third build verifies it: who built the report is carried over, not recomputed.
    _set_build(monkeypatch, "0.24.1", "editable_git", False)
    assert verify_parity_report(
        rec["report_path"], parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"]
    )["verified"]


def test_a_result_without_a_build_shows_its_version_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shape 0.24.0 wrote: ``grader_version`` only."""
    _set_build(monkeypatch, "0.24.0", "wheel_release", None)
    rec = _make_graded_record(tmp_path, num_cells=1)
    _set_build(monkeypatch, "0.24.0", "editable_git", True)
    assert "graded by bathos 0.24.0" in _grade(rec, monkeypatch, "--verify").splitlines()
    assert "grader_build" not in json.loads(rec["result_path"].read_text())
    assert graded_line({}) == UNKNOWN_LINE


def test_regrade_after_a_version_change_shows_old_and_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_build(monkeypatch, "0.24.0", "wheel_release", None)
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec, monkeypatch)
    # The seeded judgements name this dispatch; regrade's audit must be able to resolve it.
    record_dispatch_actor(rec["store_dir"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    out = _bth(
        rec,
        monkeypatch,
        "regrade",
        "--decl-path",
        str(rec["decl_path"]),
        *_stores(rec),
        "--no-track",
    )
    assert "graded by bathos 0.24.1" in out.splitlines()
    text = _history(rec, monkeypatch).splitlines()
    assert "    report version 1: graded by bathos 0.24.0" in text
    assert "    report version 2: graded by bathos 0.24.1" in text
    row = json.loads(_history(rec, monkeypatch, "--json"))["records"][0]
    assert row["report_versions"] == [
        {"report_version": 1, "graded_by": "graded by bathos 0.24.0"},
        {"report_version": 2, "graded_by": "graded by bathos 0.24.1"},
    ]
    history_page = _pages(rec)[2]
    assert "graded by bathos 0.24.0" in history_page
    assert "graded by bathos 0.24.1" in history_page
    again = _bth(
        rec, monkeypatch, "regrade", "--decl-path", str(rec["decl_path"]), *_stores(rec),
        "--no-track", "--json",
    )  # fmt: skip
    assert json.loads(again)["graded_by"] == "graded by bathos 0.24.1"


@pytest.mark.parametrize("edit", ["commit", "commit_tail", "source", "dirty", "drop", "version"])
def test_an_edited_stamp_of_a_registered_result_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    graded_as = "0.24.1rc1" if edit == "version" else "0.24.1"
    _set_build(monkeypatch, graded_as, "editable_git", True)
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec, monkeypatch)
    _set_build(monkeypatch, "0.24.1", "editable_git", True)
    if edit != "version":
        _grade(rec, monkeypatch, "--verify")
    original = rec["result_path"].read_bytes()
    obj = json.loads(original)
    if edit == "commit":
        obj["grader_build"]["commit"] = "f" * 40
    elif edit == "commit_tail":
        obj["grader_build"]["commit"] = COMMIT[:-1] + "1"
    elif edit == "source":
        obj["grader_build"]["commit_source"] = "direct_url_vcs"
    elif edit == "version":
        obj["grader_version"] = "0.24.1"
    elif edit == "dirty":
        obj["grader_build"]["commit_dirty"] = False
    else:
        del obj["grader_build"]
    from bathos.parity.grader import serialize_result

    rec["result_path"].write_bytes(serialize_result(obj))
    monkeypatch.chdir(rec["proj"])
    res = CyclopticRunner().invoke(
        app, ["parity", "grade", str(rec["decl_path"]), *_stores(rec), "--verify"]
    )
    assert res.exit_code != 0
    assert "edited after registration" in res.output
    # The report names the result's sha256, so it shows the edit too.
    res = CyclopticRunner().invoke(
        app, ["parity", "report", "verify", str(rec["report_path"]), *_stores(rec)]
    )
    assert res.exit_code != 0
    assert "result_sha256 mismatch" in res.output


def test_an_imported_record_shows_the_exporters_grade_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_build(monkeypatch, "0.24.1", "editable_git", True)
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = tmp_path / "out.tar"
    _bth(rec, monkeypatch, "export", str(rec["report_path"]), "--out", str(tar), *_stores(rec))
    import tarfile

    with tarfile.open(tar) as tf:
        manifest = json.loads(tf.extractfile("portable_manifest.json").read())
    stamp = {
        "version": "0.24.1",
        "build": {"commit": COMMIT, "commit_dirty": True, "commit_source": "editable_git"},
    }
    assert manifest["exported_by_bathos"] == stamp
    assert manifest["graded_by_bathos"] == stamp

    # The importer is another build of the same version.
    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    other = {**rec, "store_dir": tmp_path / "importer_store"}
    out = _bth(rec, monkeypatch, "import", str(tar), "--parity-store", str(other["store_dir"]))
    line = "graded by bathos 0.24.1 (commit abc1234, uncommitted changes)"
    assert line in out.splitlines()
    assert "exported by bathos 0.24.1 (commit abc1234, uncommitted changes)" in out.splitlines()
    row = query_parity_history(parity_store=other["store_dir"])["records"][0]
    assert row["graded_by"] == line


def test_the_runner_version_is_shown_apart_from_the_grader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real runner bundle -> ingest -> grade -> report -> verify."""
    from bathos_parity_runner import __version__ as runner_version
    from bathos_parity_runner.bundle import run_standalone_bundle

    from tests import test_parity_wp32 as wp32

    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    work = tmp_path / "proj"
    work.mkdir()
    (work / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store = wp32._setup_store(work)
    ours, ref, _cli_sha, py_sha = wp32._install_reference_targets(work)
    decl = wp32._make_control_declaration(
        record_id="graded-by-runner",
        instrumentation="black_box",
        parity_kind="within_tolerance",
        control=True,
        ref_exe_sha=py_sha,
    )
    cat_dir = work / "cat"
    wp32._seed_registry_and_nc(store, decl, cat_dir)
    judgements = wp32._write_judgements_jsonl(
        work / "judgements.jsonl", wp32._default_judgements()
    )
    decl_toml = work / "runner.parity.bth.toml"
    decl_toml.write_text(wp32.tomlkit.dumps(decl), encoding="utf-8")
    wp32.declare_parity_record(decl_toml, parity_store=store.root, repo_root=wp32.REPO_ROOT)
    bundle = run_standalone_bundle(
        declaration=decl_toml,
        adapter=ours,
        reference_adapter=ref,
        out_dir=work / "runner_out",
        judgements_path=judgements,
        base_dir=work,
    )
    rec = {
        "proj": work,
        "store_dir": store.root,
        "cat_dir": cat_dir,
        "decl_path": decl_toml,
        "result_path": work / "runner.parity.result.json",
        "report_path": work / "runner.parity.report.json",
    }
    _bth(rec, monkeypatch, "ingest", str(bundle.bundle_dir), "--parity-store", str(store.root))
    _bth(rec, monkeypatch, "grade", str(decl_toml), *_stores(rec))
    _bth(
        rec,
        monkeypatch,
        "report",
        "build",
        str(rec["result_path"]),
        "--decl-path",
        str(decl_toml),
        "--out",
        str(rec["report_path"]),
        *_stores(rec),
    )
    line = f"run by parity-run {runner_version}"
    md = _bth(rec, monkeypatch, "report", "render", str(rec["report_path"]))
    assert "**graded by bathos 0.24.1**" in md
    assert f"**{line}**" in md
    assert line in _bth(rec, monkeypatch, "report", "show", str(rec["report_path"]))
    _bth(rec, monkeypatch, "report", "verify", str(rec["report_path"]), *_stores(rec))


def test_a_damaged_later_ledger_entry_does_not_fail_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    other = ParityStore(rec["store_dir"]).put_bytes(b"later-other-declaration\n")
    later = append_declaration_once(
        rec["store_dir"],
        record_id="later-other-rec",
        declaration_sha256=other,
        pair_key="https://example.com/other|ref",
        payload={"record_id": "later-other-rec", "declaration_sha256": other},
    )
    assert later is not None
    (rec["store_dir"] / "ledger" / f"entry_{later.entry_id}.parquet").write_bytes(b"damaged")
    assert "result_verified: true" in _grade(rec, monkeypatch, "--verify")


def test_untrusted_stamp_text_is_not_shown() -> None:
    assert graded_line({"grader_version": "<script>"}) == UNKNOWN_LINE
    line = graded_line({"grader_version": "0.24.1", "grader_build": {"commit": "<b>"}})
    assert line == "graded by bathos 0.24.1 (unreleased build, commit unknown)"


def test_result_hash_is_what_the_ledger_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_build(monkeypatch, "0.24.1", "editable_git", True)
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec, monkeypatch)
    entry = [e for e in read_entries(rec["store_dir"]) if e.kind == KIND_REGISTRATION][-1]
    assert json.loads(entry.payload)["result_sha256"] == hashlib.sha256(
        rec["result_path"].read_bytes()
    ).hexdigest()


def test_a_record_never_graded_has_no_grader_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    fresh = tmp_path / "declared_only_store"
    # A folder with the declaration and no result or report beside it.
    clean = rec["decl_path"].parent / "clean"
    clean.mkdir()
    decl = clean / "clean.parity.bth.toml"
    decl.write_bytes(rec["decl_path"].read_bytes())
    _bth(rec, monkeypatch, "declare", str(decl), "--parity-store", str(fresh))
    out = _bth(rec, monkeypatch, "history", "--parity-store", str(fresh))
    assert rec["record_id"] in out
    assert "graded by" not in out
    as_json = json.loads(
        _bth(rec, monkeypatch, "history", "--parity-store", str(fresh), "--json")
    )
    assert [r["graded_by"] for r in as_json["records"]] == [None]
    pages = _pages({**rec, "store_dir": fresh})
    assert not any("graded by" in page for page in pages)


def test_a_new_declaration_beside_a_graded_one_has_no_grader_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    rec = _make_graded_record(tmp_path, num_cells=1)
    decl = rec["decl_path"]
    decl.write_text(decl.read_text(encoding="utf-8") + "\n# amended\n", encoding="utf-8")
    _bth(rec, monkeypatch, "declare", str(decl), "--parity-store", str(rec["store_dir"]))
    out = _history(rec, monkeypatch)
    assert UNKNOWN_LINE not in out
    assert out.count("graded by") == 1


def test_a_chained_report_also_names_who_graded_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import test_parity_headline_chain as chain

    chain._seeds.__wrapped__(monkeypatch)
    _set_build(monkeypatch, "0.24.0", "wheel_release", None)
    ws = chain._two_cell_record(tmp_path)
    _set_build(monkeypatch, "0.24.1", "wheel_release", None)
    graded = chain._chain_link(ws, "link-0", "headline-v1", ws["graded"], 1)
    path, report = build_parity_report(
        graded.result_path, parity_store=ws["store"], catalog_dir=ws["cat"]
    )
    line = "graded by bathos 0.24.1; base headline-v1 graded by bathos 0.24.0"
    assert graded_line(report) == line
    assert f"**{line}**" in render_report_markdown(report)
    assert verify_parity_report(path, parity_store=ws["store"], catalog_dir=ws["cat"])["verified"]
