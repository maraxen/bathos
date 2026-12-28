"""An imported parity-run record goes the whole route in the importer's own HOME and folder."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from bathos_parity_runner.bundle import run_standalone_bundle
from fastapi.testclient import TestClient

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.parity.grader import serialize_result
from bathos.parity.grader_kinds import write_negative_control_evidence
from bathos.parity.portable import imported_replay_context
from bathos.schema import Run
from bathos.viz.server import create_app
from tests import test_parity_portable as portable_fixture
from tests import test_parity_wp32 as wp32
from tests import test_parity_wp51_claim_binding as wp51
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_judgements import install_declare_seed

RECORD = "imported-runner-v1"
# parity ingest files a runner's runs under the implementation's name.
SLUG = "wp32-ref-cli"


def _bth(folder: Path, monkeypatch: pytest.MonkeyPatch, *args: str, ok: bool = True) -> str:
    monkeypatch.chdir(folder)
    res = CyclopticRunner().invoke(app, list(args))
    assert (res.exit_code == 0) is ok, res.output
    return res.output


def _side(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, slug: str = "demo") -> Path:
    """A machine of its own: HOME, project folder."""
    home, folder = tmp_path / name / "home", tmp_path / name / "proj"
    home.mkdir(parents=True)
    folder.mkdir()
    (folder / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return folder


def _negative_control(store: Any, cat: Path, record_id: str, run_id: str) -> None:
    ref_commit = "a" * 40
    run = Run(
        id=run_id,
        project_slug=SLUG,
        command="parity-nc-mutant",
        argv=["mutant"],
        git_hash=ref_commit,
        git_branch="main",
        git_dirty=False,
        exit_code=0,
        status="completed",
    )
    write_run(run, catalog_dir=cat)
    ours = {"scores": np.array([999.0, 999.0, 999.0], dtype=np.float64)}
    reference = {"scores": np.array([2.0, 4.0, 6.0], dtype=np.float64)}
    write_negative_control_evidence(
        store=store,
        record_id=record_id,
        use_id="use_main",
        run_id=run_id,
        actor={"kind": "person", "name": "Independent Reviewer"},
        ours_arrays=ours,
        reference_arrays=reference,
        compared_calls=wp32.matching_both_sides(ours, reference),
    )


def _export_runner_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *more: str) -> Any:
    """Export a runner record, or with *more* record ids one tar for each, from one store."""
    work = _side(tmp_path, monkeypatch, "exporter", slug=SLUG)
    store = wp32._setup_store(work)
    ours, ref, _cli_sha, py_sha = wp32._install_reference_targets(work)
    cat = work / "cat"
    stores = ["--parity-store", str(store.root), "--catalog-dir", str(cat)]
    store.put_bytes(b"wp32-tol-dump-seed")  # the tolerance's dump; export ships it
    tars: list[Path] = []
    for number, record_id in enumerate((RECORD, *more)):
        decl = wp32._make_control_declaration(
            record_id=record_id,
            instrumentation="black_box",
            parity_kind="within_tolerance",
            control=True,
            ref_exe_sha=py_sha,
        )
        if number == 0:
            wp32._seed_registry_and_nc(store, decl, cat)
            registry_id = decl["registry"]["registry_id"]
        else:
            # The registry is the store's, so only the negative control is the record's own.
            decl["registry"]["registry_id"] = registry_id
            _negative_control(store, cat, record_id, f"run_nc_{number}")
        judgements = wp32._write_judgements_jsonl(
            work / f"j{number}.jsonl", wp32._default_judgements()
        )
        decl_toml = work / f"runner{number}.parity.bth.toml"
        decl_toml.write_text(wp32.tomlkit.dumps(decl), encoding="utf-8")
        wp32.declare_parity_record(decl_toml, parity_store=store.root, repo_root=wp32.REPO_ROOT)
        bundle = run_standalone_bundle(
            declaration=decl_toml,
            adapter=ours,
            reference_adapter=ref,
            out_dir=work / f"runner_out{number}",
            judgements_path=judgements,
            base_dir=work,
        )
        report = work / f"runner{number}.parity.report.json"
        result = work / f"runner{number}.parity.result.json"
        _bth(work, monkeypatch, "parity", "ingest", str(bundle.bundle_dir), *stores[:2])
        _bth(work, monkeypatch, "parity", "grade", str(decl_toml), *stores)
        _bth(
            work, monkeypatch, "parity", "report", "build", str(result),
            "--decl-path", str(decl_toml), "--out", str(report), *stores,
        )  # fmt: skip
        tars.append(tmp_path / f"runner{number}.tar")
        _bth(
            work, monkeypatch, "parity", "export", str(report), "--out", str(tars[-1]), *stores
        )
    # Nothing on the importing side may resolve back to the exporter's folder.
    shutil.move(str(work.parent), str(tmp_path / "exporter_gone"))
    return tars if more else tars[0]


@pytest.mark.parametrize(
    ("shared", "importer_slug"),
    [(False, SLUG), (True, SLUG), (False, "demo")],
    ids=["empty-store", "others-declared-after-import", "another-project"],
)
def test_imported_runner_record_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool, importer_slug: str
) -> None:
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    tar = _export_runner_record(tmp_path, monkeypatch)
    work = _side(tmp_path, monkeypatch, "importer", slug=importer_slug)
    store = work.parent / "store"  # outside the project folder
    cat = work / "cat"
    stores = ["--parity-store", str(store), "--catalog-dir", str(cat)]
    out = _bth(work, monkeypatch, "parity", "import", str(tar), "--parity-store", str(store))
    assert "run by parity-run" in out
    if shared:
        # An import refuses a ledger that already has other entries, so the others come after.
        other = wp32._make_control_declaration(record_id="someone-else-v1")
        other_toml = work / "other.parity.bth.toml"
        other_toml.write_text(wp32.tomlkit.dumps(other), encoding="utf-8")
        wp32.declare_parity_record(other_toml, parity_store=store, repo_root=wp32.REPO_ROOT)
    rec_dir = store / "imported" / RECORD
    decl = next(rec_dir.glob("*.parity.bth.toml"))
    result = next(rec_dir.glob("*.parity.result.json"))
    report = next(rec_dir.glob("*.parity.report.json"))

    assert json.loads(result.read_text(encoding="utf-8"))["cells"][0]["verdict"] == "pass"
    _bth(work, monkeypatch, "parity", "grade", str(decl), "--verify", *stores)
    _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores)
    _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores[:2])
    _bth(work, monkeypatch, "parity", "grade", str(decl), "--verify", *stores[:2])
    rebuilt = work / "again.parity.report.json"
    _bth(
        work, monkeypatch, "parity", "report", "build", str(result),
        "--decl-path", str(decl), "--out", str(rebuilt), *stores,
    )  # fmt: skip
    _bth(work, monkeypatch, "parity", "report", "verify", str(rebuilt), "--result-path", str(result), "--decl-path", str(decl), *stores)  # fmt: skip
    _bth(work, monkeypatch, "parity", "register", str(decl), "--result-path", str(result), *stores)
    history = _bth(work, monkeypatch, "parity", "history", "--record", RECORD, *stores[:2])
    assert "graded by bathos" in history
    assert "run by parity-run" in history
    as_json = _bth(work, monkeypatch, "parity", "history", "--record", RECORD, *stores[:2], "--json")
    assert json.loads(as_json)["records"][0]["run_by"]
    client = TestClient(create_app([], workspace_root=work, parity_store=str(store)))
    for url in (f"/parity/records/{RECORD}", f"/parity/records/{RECORD}/history"):
        assert "run by parity-run" in client.get(url).text, url

    # A claim in the importer's project takes the registered record.
    ref = f"{RECORD}@{json.loads(result.read_text(encoding='utf-8'))['record_sha256'][:12]}"
    init_catalog(cat)
    compact(cat)
    db, campaign, claim_path = wp51._create_claim_campaign(
        work, cat, claim_text=wp51._make_claim_text(), with_member_run=False
    )
    db.close()
    _bth(
        work, monkeypatch, "campaign", "attest-parity", campaign, "--parity-record", ref,
        *stores, "--workspace-root", str(work),
    )  # fmt: skip
    assert f'parity_record = "{ref}"' in claim_path.read_text(encoding="utf-8")
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))  # claim validate takes no store option
    checked = _bth(
        work, monkeypatch, "claim", "validate", str(claim_path), "--catalog-dir", str(cat),
        "--campaign-id", campaign, "--workspace-root", str(work),
    )  # fmt: skip
    assert "'ok': False" not in checked and '"ok": false' not in checked, checked
    monkeypatch.delenv("BTH_PARITY_STORE")

    # A regrade on this side would be this store's own grade. It has not got the negative
    # control's runs, so it grades differently and is refused; the imported report still verifies.
    refused = _bth(
        work, monkeypatch, "parity", "regrade", "--decl-path", str(decl), *stores, "--no-track",
        ok=False,
    )  # fmt: skip
    assert "Refusing regrade" in refused
    _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores)

    # With the exporter's catalog too (it holds the control's runs), in the same project.
    if importer_slug == SLUG:
        copied = work / "exporter_cat"
        shutil.copytree(tmp_path / "exporter_gone" / "proj" / "cat", copied)
        with_runs = ["--parity-store", str(store), "--catalog-dir", str(copied)]
        _bth(
            work, monkeypatch, "parity", "regrade", "--decl-path", str(decl), *with_runs,
            "--no-track",
        )  # fmt: skip
        newest = next(store.rglob("*.v2.parity.report.json"))
        _bth(work, monkeypatch, "parity", "report", "verify", str(newest), *with_runs)
        _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores)
        both = _bth(work, monkeypatch, "parity", "history", "--record", RECORD, *stores[:2])
        # The regrade's files sit under imported/, so history builds the row from the result.
        assert "PASSES" in both and "graded by bathos" in both, both

    # An edited code key is still refused, also when the manifest is edited to match, so that
    # the replay uses the exporter's context.
    original = result.read_bytes()
    obj: dict[str, Any] = json.loads(original)
    assert serialize_result(obj) == original
    obj["cells"][0]["env_evidence"][0]["code_keys"][0]["code_digest"] = "0" * 64
    edited = serialize_result(obj)
    manifest_path = rec_dir / "portable_manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    for match_manifest in (False, True):
        result.write_bytes(edited)
        if match_manifest:
            manifest = json.loads(manifest_bytes)
            manifest["result_sha256"] = hashlib.sha256(edited).hexdigest()
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            assert imported_replay_context(result, store) is not None
        refused = _bth(work, monkeypatch, "parity", "grade", str(decl), "--verify", *stores, ok=False)
        assert "code_keys" in refused or "regenerated bytes differ" in refused, refused
        if match_manifest:
            assert "code_keys" in refused, refused
        _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores, ok=False)
    result.write_bytes(original)
    manifest_path.write_bytes(manifest_bytes)


def test_imported_into_a_folder_of_choice_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    tar = _export_runner_record(tmp_path, monkeypatch)
    work = _side(tmp_path, monkeypatch, "importer")
    store, out = work.parent / "store", work / "received"
    _bth(
        work, monkeypatch, "parity", "import", str(tar), "--parity-store", str(store),
        "--out-dir", str(out),
    )  # fmt: skip
    stores = ["--parity-store", str(store)]
    decl = next(out.glob("*.parity.bth.toml"))
    report = next(out.glob("*.parity.report.json"))
    _bth(work, monkeypatch, "parity", "grade", str(decl), "--verify", *stores)
    _bth(work, monkeypatch, "parity", "report", "verify", str(report), *stores)


def _imported_portable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *export_args: str, **record: Any
) -> tuple[Path, Path, Path]:
    """Export a plain graded record and import it into a fresh store: (folder, store, record dir)."""
    install_declare_seed(monkeypatch, portable_fixture)
    freeze_ledger_clock(monkeypatch)
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    rec = portable_fixture._make_graded_record(tmp_path / "exporter", **record)
    tar = tmp_path / "plain.tar"
    extra = [
        a.format(input_sha=rec["input_shas"][0], array_sha=rec["ours_bundle_shas"][0])
        for a in export_args
    ]
    _bth(
        rec["proj"], monkeypatch, "parity", "export", str(rec["report_path"]), "--out", str(tar),
        "--parity-store", str(rec["store_dir"]), "--catalog-dir", str(rec["cat_dir"]), *extra,
    )  # fmt: skip
    shutil.move(str(tmp_path / "exporter"), str(tmp_path / "exporter_gone"))
    work = _side(tmp_path, monkeypatch, "importer")
    store = work.parent / "store"
    _bth(work, monkeypatch, "parity", "import", str(tar), "--parity-store", str(store))
    return work, store, next((store / "imported").iterdir())


@pytest.mark.parametrize("state", ["intact", "edited", "deleted"])
def test_imported_weights_are_still_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, "--include-weights", with_weights=True, num_cells=1
    )
    weights = next((rec_dir / "weights").iterdir())
    if state == "edited":
        weights.write_bytes(weights.read_bytes() + b"x")
    elif state == "deleted":
        weights.unlink()
    decl = next(rec_dir.glob("*.parity.bth.toml"))
    stores = ["--parity-store", str(store)]
    out = _bth(
        work, monkeypatch, "parity", "grade", str(decl), "--verify", *stores, ok=state == "intact"
    )
    assert state == "intact" or "weights" in out, out


@pytest.mark.parametrize(
    ("member", "replayable"), [("input_sha", True), ("array_sha", False)], ids=["input", "arrays"]
)
def test_imported_record_with_a_withheld_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, replayable: bool
) -> None:
    """After the import, only a full replay counts: what it reads must be there."""
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, "--withheld", "{" + member + "}=not redistributable"
    )
    decl = next(rec_dir.glob("*.parity.bth.toml"))
    result = next(rec_dir.glob("*.parity.result.json"))
    stores = ["--parity-store", str(store)]
    for args in (
        ("grade", str(decl), "--verify"),
        ("register", str(decl), "--result-path", str(result)),
    ):
        _bth(work, monkeypatch, "parity", *args, *stores, ok=replayable)


def test_a_store_with_unrelated_ledger_entries_refuses_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    tar = _export_runner_record(tmp_path, monkeypatch)
    work = _side(tmp_path, monkeypatch, "importer")
    store = work.parent / "store"
    other = wp32._make_control_declaration(record_id="someone-else-v1")
    other_toml = work / "other.parity.bth.toml"
    other_toml.write_text(wp32.tomlkit.dumps(other), encoding="utf-8")
    wp32.declare_parity_record(other_toml, parity_store=store, repo_root=wp32.REPO_ROOT)
    out = _bth(
        work, monkeypatch, "parity", "import", str(tar), "--parity-store", str(store), ok=False
    )
    assert "conflicts with imported" in out


_WEIGHTS_SKIPPED = "weights artifact hash check skipped"
_REASON = "not redistributable"


def _later_commands(work: Path, store: Path, rec_dir: Path) -> list[tuple[str, ...]]:
    decl = str(next(rec_dir.glob("*.parity.bth.toml")))
    result = str(next(rec_dir.glob("*.parity.result.json")))
    report = str(next(rec_dir.glob("*.parity.report.json")))
    stores = ("--parity-store", str(store), "--catalog-dir", str(work / "cat"))
    return [
        ("parity", "grade", decl, "--verify", *stores),
        ("parity", "report", "verify", report, *stores),
        ("parity", "report", "build", result, "--decl-path", decl,
         "--out", str(work / "again.parity.report.json"), *stores),
        ("parity", "register", decl, "--result-path", result, *stores),
    ]  # fmt: skip


@pytest.mark.parametrize("json_out", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("gap", ["weights", "input", "none"])
def test_later_commands_say_what_an_import_left_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: str, json_out: bool
) -> None:
    export = ["--withheld", "{input_sha}=" + _REASON] if gap == "input" else []
    if gap == "none":
        export = ["--include-weights"]
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, *export, with_weights=True, num_cells=1
    )
    for args in _later_commands(work, store, rec_dir):
        extra = ("--json",) if json_out else ()
        out = _bth(work, monkeypatch, *args, *extra)
        if json_out:  # stderr notes follow the JSON in this runner's output
            printed, _end = json.JSONDecoder().raw_decode(out[out.index("{") :])
            text = "\n".join(printed.get("not_checked", []))
        else:
            text = out
        assert (_WEIGHTS_SKIPPED in text) == (gap != "none"), (args[:3], out)
        assert (_REASON in text) == (gap == "input"), (args[:3], out)
        if gap == "none":
            assert "unrepeatable:" not in out and "not_checked" not in out, (args[:3], out)


@pytest.mark.parametrize("json_out", [False, True], ids=["text", "json"])
def test_report_verify_of_a_report_kept_elsewhere_says_it_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, with_weights=True, num_cells=1
    )
    commands = _later_commands(work, store, rec_dir)
    _bth(work, monkeypatch, *commands[2])  # report build, into the project folder
    result, decl = commands[2][3], commands[2][5]
    out = _bth(
        work, monkeypatch, "parity", "report", "verify", str(work / "again.parity.report.json"),
        "--result-path", result, "--decl-path", decl, "--parity-store", str(store),
        "--catalog-dir", str(work / "cat"), *(["--json"] if json_out else []),
    )  # fmt: skip
    assert _WEIGHTS_SKIPPED in out, out


def test_an_altered_withheld_input_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, "--withheld", "{input_sha}=" + _REASON, num_cells=1
    )
    manifest = json.loads((rec_dir / "portable_manifest.json").read_text(encoding="utf-8"))
    sha = manifest["withheld"][0]["sha256"]
    (store / sha[:2]).mkdir(exist_ok=True)
    (store / sha[:2] / sha).write_bytes(b"not the withheld input")
    out = _bth(work, monkeypatch, *_later_commands(work, store, rec_dir)[1], ok=False)
    assert "missing or corrupt" in out, out


def test_history_says_the_weights_were_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, store, _rec_dir = _imported_portable(
        tmp_path, monkeypatch, with_weights=True, num_cells=1
    )
    out = _bth(work, monkeypatch, "parity", "history", "--parity-store", str(store))
    assert _WEIGHTS_SKIPPED in out, out
    out = _bth(work, monkeypatch, "parity", "history", "--parity-store", str(store), "--json")
    assert _WEIGHTS_SKIPPED in out, out
    client = TestClient(create_app([], workspace_root=work, parity_store=str(store)))
    assert _WEIGHTS_SKIPPED in client.get("/parity/records/portable-demo-v1").text


@pytest.mark.parametrize("included", [True, False], ids=["sent", "left-out"])
def test_a_weights_file_in_the_import_is_hashed_whatever_the_manifest_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, included: bool
) -> None:
    export = ["--include-weights"] if included else []
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, *export, with_weights=True, num_cells=1
    )
    (rec_dir / "weights").mkdir(exist_ok=True)
    (rec_dir / "weights" / "model.bin").write_bytes(b"other weights")
    manifest_path = rec_dir / "portable_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["weights"]["included"] = False
    manifest["weights"].pop("tar_path", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    for args in _later_commands(work, store, rec_dir):
        out = _bth(work, monkeypatch, *args, ok=False)
        assert "artifact_sha256 mismatch" in out, (args[:3], out)


def test_a_withheld_array_is_named_on_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, store, rec_dir = _imported_portable(
        tmp_path, monkeypatch, "--withheld", "{array_sha}=" + _REASON
    )
    for args in _later_commands(work, store, rec_dir):
        out = _bth(work, monkeypatch, *args, ok=False)
        assert "withheld on export" in out and _REASON in out, (args[:3], out)


@pytest.mark.parametrize("registered", [True, False], ids=["registered-between", "imports-first"])
def test_a_second_record_from_the_same_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    monkeypatch.setenv("BTH_DISABLE_GLOBAL_CONFIG", "1")
    first, second = _export_runner_record(tmp_path, monkeypatch, "second-record-v1")
    work = _side(tmp_path, monkeypatch, "importer", slug=SLUG)
    store = work.parent / "store"
    stores = ["--parity-store", str(store), "--catalog-dir", str(work / "cat")]
    _bth(work, monkeypatch, "parity", "import", str(first), "--parity-store", str(store))
    if registered:
        rec_dir = store / "imported" / RECORD
        _bth(
            work, monkeypatch, "parity", "register",
            str(next(rec_dir.glob("*.parity.bth.toml"))),
            "--result-path", str(next(rec_dir.glob("*.parity.result.json"))), *stores,
        )  # fmt: skip

    def _tree() -> dict[str, bytes]:
        return {
            str(p.relative_to(store)): p.read_bytes()
            for p in store.rglob("*")
            if p.is_file() and p.name != ".lock"
        }

    before = _tree()
    out = _bth(
        work, monkeypatch, "parity", "import", str(second), "--parity-store", str(store),
        ok=not registered,
    )  # fmt: skip
    if registered:
        assert "conflicts with imported" in out
        assert "entries of its own" in out and "before registering" in out, out
        assert "new store" in out, out
        assert _tree() == before
