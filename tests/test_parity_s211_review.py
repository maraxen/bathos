"""0.24.1 review findings: stale reports, paths a bundle brought, killed imports, badge checks."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

import bathos.parity.portable as portable
from bathos.parity.badge import render_t0
from bathos.parity.history import diff_parity_history, query_parity_history
from bathos.parity.portable import import_portable_record
from bathos.viz import parity_data as pd
from tests.test_parity_portable import (  # noqa: F401  (autouse fixtures)
    _ledger_clock_frozen,
    _make_graded_record,
    _scaffold_judgements_recorded,
)
from tests.test_parity_s211_release import (
    _colleague_variant,
    _export,
    _history_row,
    _listing,
    _read,
    _register,
    _rehash,
    _rows,
    _states,
    runner,
)

ROOT = Path(__file__).resolve().parent.parent


def _files(root: Path) -> dict[str, str]:
    return _listing(root)


def _fail_result(path: Path, target: Path | None = None) -> None:
    """What a later, failing grade leaves behind: the same record with other verdicts."""
    body = _read(path)
    body["cells"][0]["verdict"] = "fail"
    (target or path).write_text(json.dumps(body), encoding="utf-8")


def _client(rec: dict[str, Any], store: Path | None = None) -> Any:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from bathos.viz.server import create_app

    return TestClient(
        create_app(
            [],
            [],
            workspace_root=Path(rec["decl_path"]).parent,
            parity_store=str(store or rec["store_dir"]),
        )
    )


def _history_text(rec: dict[str, Any], store: Path | None = None) -> str:
    from bathos.cli_cyclopts import app

    res = runner.invoke(
        app,
        ["parity", "history", "--record", rec["record_id"], "--parity-store",
         str(store or rec["store_dir"])],
    )
    assert res.exit_code == 0, res.output
    return res.output


def _not_current(rec: dict[str, Any], word: str) -> None:
    states = _states(_rows(rec))
    assert not any(s in ("LATEST", "NEWEST READABLE") for s, _v, _src in states), states
    row = _history_row(rec)
    assert row["report_stale"] is True
    assert word in row["report_note"]
    assert "[OUT OF DATE]" in _history_text(rec)
    page = _client(rec).get(f"/parity/records/{rec['record_id']}").text
    assert "OUT OF DATE" in page
    assert "VERIFIED IN-MEMORY" not in page


# ---------------------------------------------------------------- stale report


def test_a_current_report_is_latest(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    assert _states(_rows(rec)) == [("LATEST", 1, "local")]
    assert _history_row(rec)["report_stale"] is False


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
def test_report_older_than_the_result_is_not_latest(tmp_path: Path, registered: bool) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    if registered:
        _register(rec)
    _fail_result(Path(rec["result_path"]))
    _not_current(rec, "fail 1")


def test_newer_result_version_without_a_report_is_stated(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    stem = Path(rec["result_path"]).name.removesuffix(".parity.result.json")
    _fail_result(
        Path(rec["result_path"]),
        Path(rec["result_path"]).with_name(f"{stem}.v2.parity.result.json"),
    )
    _not_current(rec, "version 2")


def test_unreadable_result_blocks_latest(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    Path(rec["result_path"]).write_text("{not json", encoding="utf-8")
    states = _states(_rows(rec))
    assert not any(s == "LATEST" for s, _v, _src in states), states
    assert _history_row(rec)["report_stale"] is True


# ---------------------------------------------------------------- paths a bundle brought


def _imported_elsewhere(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    """An import while the exporter's folder is still there, as on a shared disk."""
    rec = _make_graded_record(tmp_path, num_cells=1)
    store = tmp_path / "mine"
    import_portable_record(_export(rec, tmp_path / "x.tar"), parity_store=store)
    return rec, store


def _only_imported(rec: dict[str, Any], store: Path) -> None:
    assert _history_row(rec, store)["report_source"] == "imported"
    rows = pd.list_parity_record_rows(
        rec["record_id"], project_root=store.parent, parity_store=store
    )["rows"]
    assert {r["source"] for r in rows} == {"imported"}, _states(rows)


def test_exporter_folder_is_not_this_stores_own(tmp_path: Path) -> None:
    rec, store = _imported_elsewhere(tmp_path)
    _only_imported(rec, store)
    # A later report in the exporter's folder, never graded or imported here.
    later = Path(rec["report_path"]).with_name(f"{rec['record_id']}.v2.parity.report.json")
    shutil.copy(rec["report_path"], later)
    _colleague_variant(later, "pass")
    _only_imported(rec, store)


def test_exporter_folder_stays_foreign_after_a_second_import(tmp_path: Path) -> None:
    rec, store = _imported_elsewhere(tmp_path)
    import_portable_record(tmp_path / "x.tar", parity_store=store)
    _only_imported(rec, store)


def test_importing_your_own_bundle_keeps_your_report_local(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    import_portable_record(_export(rec, tmp_path / "x.tar"), parity_store=rec["store_dir"])
    assert _history_row(rec)["report_source"] == "local"


# ---------------------------------------------------------------- killed and concurrent imports


@pytest.mark.parametrize("out", [False, True], ids=["store", "out-dir"])
def test_import_killed_during_verification_leaves_nothing(tmp_path: Path, out: bool) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    store, out_dir = tmp_path / "mine", tmp_path / "out"
    code = (
        "import os, signal, sys\n"
        "import bathos.parity.portable as p\n"
        "p.verify_parity_report = lambda *a, **k: os.kill(os.getpid(), signal.SIGTERM)\n"
        "p.import_portable_record(sys.argv[1], parity_store=sys.argv[2],"
        " out_dir=sys.argv[3] or None)\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code, str(tar), str(store), str(out_dir) if out else ""],
        cwd=ROOT,
        timeout=300,
        capture_output=True,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    assert res.returncode == -signal.SIGTERM, res.stderr
    assert _files(store) == {}
    assert _files(out_dir) == {}


def test_import_waits_for_another_import(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    store.mkdir()
    done = threading.Event()

    def run() -> None:
        import_portable_record(tar, parity_store=store)
        done.set()

    with (store / ".import.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        assert not done.wait(15)
        assert _files(store) == {}
    assert done.wait(300)


# ---------------------------------------------------------------- --out-dir


def test_out_dir_import_never_overwrites_a_local_report(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    folder = Path(rec["decl_path"]).parent
    _colleague_variant(Path(rec["report_path"]))
    before = Path(rec["report_path"]).read_bytes()
    store = tmp_path / "mine"
    with pytest.raises(portable.PortableRecordError, match="overwrite"):
        import_portable_record(tar, parity_store=store, out_dir=folder)
    assert Path(rec["report_path"]).read_bytes() == before
    assert _files(store) == {}


def test_out_dir_import_leaves_identical_local_files_local(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    import_portable_record(tar, parity_store=tmp_path / "mine", out_dir=Path(rec["decl_path"]).parent)
    assert _history_row(rec)["report_source"] == "local"


def test_local_regrade_over_an_imported_file_counts_as_local(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    out = tmp_path / "out"
    store = tmp_path / "mine"
    import_portable_record(_export(rec, tmp_path / "x.tar"), parity_store=store, out_dir=out)
    report = out / Path(rec["report_path"]).name
    from bathos.parity.history import is_imported_file

    assert is_imported_file(report, store / "imported")
    _colleague_variant(report)
    assert not is_imported_file(report, store / "imported")


def test_imported_report_with_another_result_than_registered_is_not_used(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec)
    scratch = tmp_path / "scratch"
    import_portable_record(_export(rec, tmp_path / "x.tar"), parity_store=scratch)
    rid = rec["record_id"]
    dst = rec["store_dir"] / "imported" / rid
    shutil.copytree(scratch / "imported" / rid, dst)
    _colleague_variant(dst / Path(rec["report_path"]).name)
    Path(rec["report_path"]).unlink()
    Path(rec["result_path"]).unlink()
    states = _states(_rows(rec))
    assert ("IMPORTED, NOT USED", 1, "imported") in states, states


# ---------------------------------------------------------------- badge checks


def _edit_badge(rec: dict[str, Any], t0: str) -> None:
    body = _read(rec["report_path"])
    body["badge"]["t0"] = t0
    Path(rec["report_path"]).write_text(json.dumps(body), encoding="utf-8")


def test_history_checks_the_badge_it_prints(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _edit_badge(rec, "PASSES 1/1\n- other@123: PASSES")
    row = _history_row(rec)
    assert row["report_check"] == "NOT VERIFIED"
    text = _history_text(rec)
    assert "[NOT VERIFIED]" in text
    assert not any(line.startswith("- other@123") for line in text.splitlines())
    diff = diff_parity_history(
        row["revision"], row["revision"], parity_store=rec["store_dir"]
    )
    assert "failed its integrity check" in json.dumps(diff)


def _as_older_bathos(rec: dict[str, Any], t0: str | None = None) -> None:
    """A report whose body hash holds but whose T1 wording an older bathos rendered."""
    body = _read(rec["report_path"])
    body["generator"]["version"] = "0.23.1"
    body = _rehash(body)
    t1 = body["badge"]["t1"] + " (older wording)"
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    rest = {k: v for k, v in body.items() if k != "badge"}
    body["badge"].update(t1=t1, t1_sha256=h1, t0=t0 or render_t0(rest, h1))
    Path(rec["report_path"]).write_text(json.dumps(body), encoding="utf-8")


def test_older_badge_format_is_named_and_stays_unverified(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _as_older_bathos(rec)
    assert _history_row(rec)["report_check"] == "OLDER BADGE FORMAT"
    (row,) = _rows(rec)
    assert pd.row_state(row) == "NOT VERIFIED"
    assert "older badge format" in pd.row_note(row)
    assert "older badge format" in _client(rec).get(f"/parity/records/{rec['record_id']}").text


def test_older_badge_format_is_named_by_a_release_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.history as history_mod

    rec = _make_graded_record(tmp_path, num_cells=1)
    _as_older_bathos(rec)
    monkeypatch.setattr(history_mod, "__version__", "0.24.1rc1")
    assert _history_row(rec)["report_check"] == "OLDER BADGE FORMAT"


def test_edited_old_badge_is_not_called_a_format_difference(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _as_older_bathos(rec, t0="PASSES 1/1 · T1 000000000000")
    assert _history_row(rec)["report_check"] == "NOT VERIFIED"
    (row,) = _rows(rec)
    assert "older badge format" not in pd.row_note(row)


def test_report_graded_in_another_store_says_so(tmp_path: Path) -> None:
    rec, store = _imported_elsewhere(tmp_path)
    project = Path(rec["decl_path"]).parent
    (project / ".bth.toml").write_text(
        f'[project]\nslug = "demo-proj"\n[parity.records."{rec["record_id"]}"]\n'
        f'declaration = "{Path(rec["decl_path"]).name}"\nstore = "{store}"\n',
        encoding="utf-8",
    )
    (row,) = query_parity_history(
        record_id=rec["record_id"], parity_store=store, start_dir=project
    )["records"]
    assert row["report_source"] == "local"
    assert "graded in another store" in row["report_note"]
    rows = pd.list_parity_record_rows(rec["record_id"], project_root=project, parity_store=store)
    notes = " ".join(pd.row_note(r) for r in rows["rows"])
    assert "graded in another store" in notes
    assert "This store has its own report" not in notes


# ---------------------------------------------------------------- pages


def test_pages_show_the_verdict_and_name_the_hash(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    client = _client(rec)
    listing = client.get("/parity").text
    record = client.get(f"/parity/records/{rec['record_id']}").text
    verdict = _read(rec["report_path"])["cells"][0]["verdict"]
    for page in (listing, record):
        assert f"{verdict} 1" in page
        assert "INCONCLUSIVE" in page
        assert "Report sha256" not in page
    assert "Declaration sha256" in listing


def test_compared_calls_held_by_the_bundle_are_present(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    members = pd.summarise_parity_bundle_members(
        rec["record_id"],
        project_root=Path(rec["decl_path"]).parent,
        parity_store=rec["store_dir"],
    )
    calls = [m for m in members["members"] if m["section"] == "compared_calls"]
    assert calls and {m["status"] for m in calls} == {"present"}, calls


def test_record_page_builds_the_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    client = _client(rec)
    built: list[int] = []
    real = pd._build_index_uncached

    def counting(*a: Any, **k: Any) -> Any:
        built.append(1)
        return real(*a, **k)

    monkeypatch.setattr(pd, "_build_index_uncached", counting)
    assert client.get(f"/parity/records/{rec['record_id']}").status_code == 200
    assert len(built) == 1
