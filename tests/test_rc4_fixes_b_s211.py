"""Four faults that the trial of 0.24.1rc3 found: what an import of old runs leaves for a machine
sync, a bundle of a record with no cell run, what a changed declaration is refused with, and the
line on a control whose order is unknown."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import read_runs, write_run
from bathos.machine_sync import machine_root, sync_machine
from bathos.parity.sealed_dump_writer import write_sealed_dump
from bathos.query import get_run, run_sql
from bathos.runlog.migrate import import_legacy_post_cutover
from bathos.runlog.writer import mirror_dir_for, mirror_root
from tests import test_claim_support_verifies_s211 as claims
from tests import test_control_choice_s211 as choice
from tests import test_control_order_s211 as order
from tests import test_control_pins_s211 as pins
from tests import test_parity_wp51_claim_binding as wp51
from tests._cyclopts_runner import CyclopticRunner
from tests.runlog import test_migrate_to_log as migration
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)
from tests.test_machine_sync import cluster  # noqa: F401  (fixture)

# --- the line on a control that counts --------------------------------------------------------


def _unordered(fx: dict[str, Any]) -> None:
    """A good control, then a bad one, with a clock step that leaves their order unknown."""
    choice._control(fx, "nc-bad", good=False)
    runs = {r.id: r for r in read_runs(fx["cat"])}
    first = order._first(fx)
    order._lose(fx, "nc-bad", first)
    for run_id, later in (("nc-bad", 0), (first, 5)):
        run = runs[run_id]
        run.timestamp = runs["nc-bad"].timestamp + timedelta(seconds=later)
        run.metadata = '{"run_order": {"jump_s": 30.0, "stamp_jump_s": 30.0}}'
        write_run(run, fx["cat"])


def test_no_line_says_which_control_counts_when_the_order_is_unknown(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _unordered(fx)
    code, out = choice._grade(fx)
    assert code == 0, out
    assert "which of the two counts" in choice._flat(out), out
    assert "counts here" not in choice._flat(out), out
    assert "counts for now, not the one recorded last (run nc-bad)" in choice._flat(out), out


def test_the_line_stays_for_a_control_with_a_known_order(tmp_path, monkeypatch) -> None:
    from bathos.parity import grader

    fx = order._named_workspace(tmp_path, monkeypatch)
    order._bad_c2(fx)
    order._named(fx, "nc-of-b", "c1", "c2", decl_sha=choice._amend(fx))
    real = grader.controls_that_count_instead

    def one_unordered(*args: Any, on_unknown: Any = None, **kw: Any) -> dict[str, str]:
        chosen = real(*args, on_unknown=on_unknown, **kw)
        if on_unknown is not None:
            on_unknown("score-main__c2", chosen["score-main__c2"], "nc-of-b", "order unknown: c2")
        return chosen

    monkeypatch.setattr(grader, "controls_that_count_instead", one_unordered)
    code, out = choice._grade(fx)
    assert code == 0, out
    flat = choice._flat(out)
    assert "'score-main__c1': the one of run nc-shared counts here" in flat, out
    assert "and nc-of-b started last is not known" in flat, out


# --- old runs imported on another machine -----------------------------------------------------


def _remote_import(
    tmp_path: Path,
    cluster: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any]:
    """On the machine: cut over, then a run an older bathos wrote, imported."""
    monkeypatch.setenv("HOME", str(cluster))
    monkeypatch.setattr("bathos.runlog.migrate.my_squeue_job_ids", lambda: [])
    backend = migration._late_run_after_cutover(tmp_path)
    preview = import_legacy_post_cutover(backend.catalog_dir, dry_run=True)
    assert "would_mirror" not in preview.detail and not _mirrored_imports()
    assert import_legacy_post_cutover(backend.catalog_dir).status == "imported"
    return backend, preview


def _mirrored_imports() -> list[Path]:
    return sorted(mirror_root().rglob("import_*.jsonl"))


def _check_machine(
    catalog_dir: Path, monkeypatch: pytest.MonkeyPatch, *, commands: bool = False
) -> None:
    """Each run is there once; with *commands*, ``show``, ``ls`` and ``verify`` pass."""
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog_dir))
    assert get_run("run-late", catalog_dir) is not None
    rows = run_sql("SELECT id FROM runs ORDER BY id", catalog_dir)
    assert [r[0] for r in rows] == ["run-a", "run-late"]
    for args in (["show", "run-late"], ["ls"], ["verify"]) if commands else ():
        res = CyclopticRunner().invoke(claims.app, args)
        assert res.exit_code == 0, (args, res.output)


def _sync_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, Any]]:
    here, catalog = tmp_path / "here", tmp_path / "here-catalog"
    here.mkdir(exist_ok=True)
    catalog.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(here))
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    monkeypatch.setenv("BTH_LOG_MODE", "1")
    result = sync_machine("box", catalog)
    assert result["validation_ok"], result
    return catalog, result


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
def test_imported_old_runs_arrive_with_a_machine_sync(tmp_path, cluster, monkeypatch) -> None:  # noqa: F811
    backend, _ = _remote_import(tmp_path, cluster, monkeypatch)
    _check_machine(backend.catalog_dir, monkeypatch, commands=True)
    catalog, _result = _sync_here(tmp_path, monkeypatch)
    _check_machine(catalog, monkeypatch, commands=True)


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
def test_a_second_import_completes_the_mirror(tmp_path, cluster, monkeypatch) -> None:  # noqa: F811
    """An import by 0.24.1rc3 wrote the project log only."""
    backend, _ = _remote_import(tmp_path, cluster, monkeypatch)
    for segment in _mirrored_imports():
        segment.unlink()
    catalog, _result = _sync_here(tmp_path, monkeypatch)
    assert get_run("run-late", catalog) is None

    monkeypatch.setenv("HOME", str(cluster))
    monkeypatch.delenv("BTH_LOG_MODE")
    monkeypatch.setenv("BTH_CATALOG_DIR", str(backend.catalog_dir))
    preview = import_legacy_post_cutover(backend.catalog_dir, dry_run=True)
    assert "would_append=0" in preview.detail and "would_mirror=" in preview.detail
    assert not _mirrored_imports()
    other = import_legacy_post_cutover(backend.catalog_dir, project="not-this-project")
    assert "mirrored" not in other.detail and not _mirrored_imports()

    done = import_legacy_post_cutover(backend.catalog_dir)
    assert "appended=0" in done.detail and "\nmirrored=" in done.detail, done.detail
    held = {p: p.read_bytes() for p in _mirrored_imports()}
    again = import_legacy_post_cutover(backend.catalog_dir)
    assert "mirrored" not in again.detail, again.detail
    assert {p: p.read_bytes() for p in _mirrored_imports()} == held

    catalog, _result = _sync_here(tmp_path, monkeypatch)
    assert any(machine_root("box").rglob("import_*.jsonl"))
    _check_machine(catalog, monkeypatch)


def test_the_mirror_of_runs_of_no_project_is_completed_too() -> None:
    from bathos.runlog import migrate

    log = Path.home() / ".bth" / "log" / "unaffiliated"
    log.mkdir(parents=True)
    (log / "import_0123456789ab.jsonl").write_text('{"seq": 1}\n{"seq": 2}\n')
    assert migrate._mirror_import_segments(apply=False) == (2, [])
    assert not mirror_root().exists()
    assert migrate._mirror_import_segments(apply=True) == (2, [])
    copy = mirror_dir_for(None, None) / "import_0123456789ab.jsonl"
    assert copy.read_text() == (log / copy.name).read_text()
    assert migrate._mirror_import_segments(apply=True) == (0, [])
    copy.write_text("something else\n")
    count, (failure,) = migrate._mirror_import_segments(apply=True)
    assert count == 0 and "differs" in failure and copy.read_text() == "something else\n"


# --- a result of another declaration ----------------------------------------------------------


def _refusals(fx: dict[str, Any]) -> list[str]:
    """What `grade --verify`, `register` and `report verify` print; each must refuse."""
    out = []
    commands = pins._commands(fx, fx["repo"] / "x.tar")
    for name in ("verify", "register", "report verify"):
        code, text = commands[name]
        assert code != 0, (name, text)
        out.append(choice._flat(text))
    return out


def _built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fx = claims._workspace(tmp_path, monkeypatch)
    pins._build(fx)
    return fx


def test_a_changed_declaration_is_named_as_the_cause(tmp_path, monkeypatch) -> None:
    fx = _built(tmp_path, monkeypatch)
    decl = Path(fx["decl_path"])
    before = decl.read_bytes()
    graded = hashlib.sha256(before).hexdigest()
    decl.write_bytes(before + b"\n# a comment\n")
    now = hashlib.sha256(decl.read_bytes()).hexdigest()
    for text in _refusals(fx):
        assert graded[:12] in text and now[:12] in text, text
        assert "bth parity amend" in text and "put back the declaration" in text, text
        assert "Do not only grade again" in text and "NO RESULT" in text, text
        assert "does not list the inputs" not in text and "Grade it again" not in text, text

    decl.write_bytes(before)
    choice._amend(fx)  # records the file with another ending as an amendment
    decl.write_bytes(before + choice.AMENDED)
    for text in _refusals(fx):
        assert "Both are declared versions" in text, text
        assert "bth parity amend" not in text and "Do not only grade again" in text, text

    decl.write_bytes(before)
    code, out = claims._verify(fx)
    assert code == 0, out


def test_an_edited_result_is_not_called_a_changed_declaration(tmp_path, monkeypatch) -> None:
    fx = _built(tmp_path, monkeypatch)
    result = pins._result_path(fx)
    edited = result.read_bytes().replace(
        hashlib.sha256(Path(fx["decl_path"]).read_bytes()).hexdigest().encode(), b"f" * 64
    )
    result.chmod(0o644)
    result.write_bytes(edited)
    code, out = claims._verify(fx)
    assert code != 0, out
    assert "graded from declaration" not in out and "bth parity amend" not in out, out


# --- a bundle of a sealed-dump record in which no cell has run --------------------------------


def _sealed_without_cells(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Declared on a sealed dump, with its negative control and a grade, and no cell evidence."""
    script = tmp_path / "make.py"
    script.write_text("# made up\n", encoding="utf-8")
    dump = write_sealed_dump(
        store=tmp_path / "parity_store",
        upstream_repo="https://github.com/bathos-tests/ref",
        upstream_commit="4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f",
        producer_script=script,
        producer_run_id="run_prod_71c2",
        arrays={"scores": np.array([1.0, 2.0], dtype=np.float32)},
    ).dump_sha256
    render = wp51.render_test_declaration

    def sealed(*args: Any, **kw: Any) -> str:
        # Another digest than the one the workspace swaps for a live reference.
        return render(*args, **kw).replace(
            "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", dump
        )

    monkeypatch.setattr(wp51, "render_test_declaration", sealed)
    monkeypatch.setattr(wp51, "write_cell_evidence", lambda **_kw: None)
    return claims._workspace(tmp_path, monkeypatch, do_register=False)


def test_a_bundle_of_a_sealed_record_with_no_cell_run_imports(tmp_path, monkeypatch) -> None:
    fx = _sealed_without_cells(tmp_path, monkeypatch)
    pins_of = json.loads(pins._result_path(fx).read_bytes())["cells"][0]["pin_set"]["reference"]
    assert pins_of["producer_key"] and pins_of["producer_script_sha256"]
    pins._build(fx)
    tar = order._export(fx, fx["repo"] / "x.tar")
    store, where = tmp_path / "s", tmp_path / "o"
    code, out = order._import(tar, store, where)
    assert code == 0, out
    code, out = order._verify_import(where, store, tmp_path / "other")
    assert code == 0, out


def test_an_edited_list_of_inputs_keeps_its_message(tmp_path, monkeypatch) -> None:
    fx = _built(tmp_path, monkeypatch)
    result = pins._result_path(fx)
    edited = result.read_bytes().replace(b"a" * 64, b"c" * 64)
    result.chmod(0o644)
    result.write_bytes(edited)
    code, out = claims._verify(fx)
    assert code != 0 and "does not list the inputs" in choice._flat(out), out


def test_a_result_of_a_declaration_never_declared_says_so(tmp_path, monkeypatch) -> None:
    """Graded from an edited file, which was then put back."""
    fx = _built(tmp_path, monkeypatch)
    decl = Path(fx["decl_path"])
    before = decl.read_bytes()
    decl.write_bytes(before + b"\n# a comment\n")
    code, out = choice._grade(fx)
    assert code == 0, out
    decl.write_bytes(before)
    code, out = claims._verify(fx)
    flat = choice._flat(out)
    assert code != 0 and "never declared" in flat and "Grade it again" in flat, out
    assert "does not list the inputs" not in flat, out


def test_a_result_of_another_record_is_named_and_not_overwritten(tmp_path, monkeypatch) -> None:
    fx = _built(tmp_path, monkeypatch)
    result = pins._result_path(fx)
    before = result.read_bytes()
    other = json.loads(before) | {"record_id": "other-v1"}
    result.chmod(0o644)
    result.write_text(json.dumps(other), encoding="utf-8")
    kept = result.read_bytes()
    code, out = claims._verify(fx)
    flat = choice._flat(out)
    assert code != 0 and "is a result of record other-v1" in flat, out
    assert "Grade it again" not in flat and "Restore" not in flat, out
    code, out = choice._grade(fx)
    assert code != 0 and "would replace that result" in choice._flat(out), out
    assert result.read_bytes() == kept


def test_an_import_without_the_sealed_dump_names_it(tmp_path, monkeypatch) -> None:
    from bathos.parity.portable import export_portable_record

    fx = _sealed_without_cells(tmp_path, monkeypatch)
    reference = json.loads(pins._result_path(fx).read_bytes())["cells"][0]["pin_set"]["reference"]
    pins._build(fx)
    tar = fx["repo"] / "w.tar"
    export_portable_record(
        pins._report(fx), result_path=pins._result_path(fx), decl_path=fx["decl_path"],
        out_path=tar, parity_store=fx["store"], catalog_dir=fx["cat"],
        withheld_members={reference["dump_sha256"]: "licence"},
    )  # fmt: skip
    code, out = order._import(tar, tmp_path / "s", tmp_path / "o")
    flat = choice._flat(out).replace(" ", "")
    assert code != 0 and f"leavesoutthesealeddump{reference['dump_sha256']}" in flat, out


def test_the_line_on_an_unordered_control_names_both_runs() -> None:
    from types import SimpleNamespace

    from bathos.parity import grader

    held = {"u--nc": ("run-c", ("run-a", "run-b", "run-c"))}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(grader, "stored_controls", lambda *_a: held)
        (line,) = grader._control_notes(SimpleNamespace(root=None), "r", {"u--nc": "run-a"}, {"u--nc": "run-b"})
    assert "runs run-a and run-b started last is not known" in line
    assert "the one recorded last (run run-c)" in line and "warning" not in line
