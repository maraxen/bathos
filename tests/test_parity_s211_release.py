"""0.24.1 release checks: what history, history diff and the explorer may claim.

Every store here is built with the real declare, grade, report, register, export and import
paths; faults are then injected into the files those commands wrote.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest

import bathos.parity.portable as portable
from bathos.cli_cyclopts import app
from bathos.parity.badge import render_t0, render_t1
from bathos.parity.declare import declare_parity_record
from bathos.parity.history import ParityHistoryError, diff_parity_history, query_parity_history
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.register import register_parity_record
from bathos.parity.report import canonical_report_bytes, show_parity_report
from bathos.viz import parity_data as pd
from tests._cyclopts_runner import CyclopticRunner
from tests.test_parity_portable import (  # noqa: F401  (autouse fixtures)
    _ledger_clock_frozen,
    _make_graded_record,
    _scaffold_judgements_recorded,
)

runner = CyclopticRunner()


def _read(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _rehash(body: dict[str, Any]) -> dict[str, Any]:
    rest = {k: v for k, v in body.items() if k != "badge"}
    h2 = hashlib.sha256(canonical_report_bytes(rest)).hexdigest()
    t1 = render_t1(rest, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    badge = {"t0": render_t0(rest, h1), "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    return {**rest, "badge": badge}


def _colleague_variant(path: Path, verdict: str = "fail") -> str:
    """Make *path* a self-consistent report that differs from the local one; return its T0."""
    body = _read(path)
    body["cells"][0]["verdict"] = verdict
    body["result_sha256"] = "c" * 64  # a replication has its own result
    body = _rehash(body)
    body["badge"]["t0"] = "IMPORTED " + body["badge"]["t0"]
    path.write_text(json.dumps(body), encoding="utf-8")
    return body["badge"]["t0"]


def _export(rec: dict[str, Any], tar: Path, **kw: Any) -> Path:
    export_portable_record(
        rec["report_path"], tar, parity_store=rec["store_dir"], catalog_dir=rec["cat_dir"], **kw
    )
    return tar


def _register(rec: dict[str, Any]) -> None:
    register_parity_record(
        rec["decl_path"],
        result_path=rec["result_path"],
        parity_store=rec["store_dir"],
        catalog_dir=rec["cat_dir"],
    )


def _import_beside(rec: dict[str, Any], tmp_path: Path, *, version: int = 1) -> Path:
    """Put a real imported directory for *rec*'s record beside its own store's files."""
    tar = _export(rec, tmp_path / "beside.tar")
    scratch = tmp_path / "scratch_store"
    import_portable_record(tar, parity_store=scratch)
    rid = rec["record_id"]
    dst = Path(rec["store_dir"]) / "imported" / rid
    shutil.copytree(scratch / "imported" / rid, dst)
    report = dst / Path(rec["report_path"]).name
    if version != 1:
        report = report.rename(dst / f"{rid}.v{version}.parity.report.json")
    return report


def _history_row(rec: dict[str, Any], store: Path | None = None) -> dict[str, Any]:
    (row,) = query_parity_history(
        record_id=rec["record_id"], parity_store=store or rec["store_dir"]
    )["records"]
    return row


def _rows(rec: dict[str, Any], store: Path | None = None) -> list[dict[str, Any]]:
    return pd.list_parity_record_rows(
        rec["record_id"],
        project_root=Path(rec["decl_path"]).parent,
        parity_store=store or rec["store_dir"],
    )["rows"]


def _states(rows: list[dict[str, Any]]) -> list[tuple[str, int, str]]:
    return sorted((pd.row_state(r), r["version"], r["source"]) for r in rows)


def _served(rec: dict[str, Any], store: Path | None = None) -> dict[str, Any]:
    view = pd.load_parity_record_report(
        rec["record_id"],
        project_root=Path(rec["decl_path"]).parent,
        parity_store=store or rec["store_dir"],
    )
    assert view["status"] == "ok", view["reason"]
    return view["report"]


# ---------------------------------------------------------------- P1


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
@pytest.mark.parametrize("version", [1, 2])
def test_imported_report_never_stands_in_for_a_local_report(
    tmp_path: Path, registered: bool, version: int
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    if registered:
        _register(rec)
    local_t0 = _read(rec["report_path"])["badge"]["t0"]
    imported = _import_beside(rec, tmp_path, version=version)
    _colleague_variant(imported)

    row = _history_row(rec)
    assert row["report_source"] == "local"
    assert row["badge"]["t0"] == local_t0

    assert _served(rec)["badge"]["t0"] == local_t0
    states = _states(_rows(rec))
    assert states == [
        ("IMPORTED, NOT USED", version, "imported"),
        ("LATEST", 1, "local"),
    ], states


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
def test_local_result_without_report_is_not_replaced_by_import(
    tmp_path: Path, registered: bool
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    if registered:
        _register(rec)
    imported_t0 = _colleague_variant(_import_beside(rec, tmp_path))
    Path(rec["report_path"]).unlink()

    row = _history_row(rec)
    assert row["report_source"] == "local_result"
    assert row["badge"]["t0"] != imported_t0

    rows = _rows(rec)
    assert not any(pd.row_state(r) in ("LATEST", "NEWEST READABLE") for r in rows), _states(rows)
    no_report = [r for r in rows if r["status"] == "no_report"]
    assert no_report and "local result" in no_report[0]["reason"]


def test_lost_local_result_is_not_paired_with_an_imported_badge(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec)
    _colleague_variant(_import_beside(rec, tmp_path))
    result_sha = hashlib.sha256(Path(rec["result_path"]).read_bytes()).hexdigest()
    blob = rec["store_dir"] / result_sha[:2] / result_sha
    blob.unlink(missing_ok=True)
    Path(rec["report_path"]).unlink()
    Path(rec["result_path"]).unlink()

    row = _history_row(rec)
    assert row["badge"] is None
    assert row["report_source"] == ""
    assert "not used" in row["report_note"]


def test_unreadable_local_report_is_not_replaced_by_import(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _colleague_variant(_import_beside(rec, tmp_path))
    Path(rec["report_path"]).write_text("{not json", encoding="utf-8")
    Path(rec["result_path"]).unlink()

    hist = query_parity_history(record_id=rec["record_id"], parity_store=rec["store_dir"])
    assert hist["partial"] is True
    assert all(r["report_source"] != "imported" for r in hist["records"])
    assert not any(pd.row_state(r) == "LATEST" for r in _rows(rec))


def test_newer_local_version_than_the_registered_one_is_stated(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec)
    rid = rec["record_id"]
    v2 = Path(rec["report_path"]).parent / f"{rid}.v2.parity.report.json"
    body = _read(rec["report_path"])
    body["cells"][0]["verdict"] = "fail"
    v2.write_text(json.dumps(_rehash(body)), encoding="utf-8")

    row = _history_row(rec)
    assert "version 2" in row["report_note"]
    assert _rehash(body)["badge"]["t0"] in row["report_note"]
    assert _served(rec)["cells"][0]["verdict"] == "fail"
    shown = show_parity_report(
        record=rid, decl_path=rec["decl_path"], project_root=Path(rec["decl_path"]).parent
    )
    assert _rehash(body)["badge"]["t0"] in json.dumps(shown, default=str, ensure_ascii=False)

    res = runner.invoke(
        app, ["parity", "history", "--record", rid, "--parity-store", str(rec["store_dir"])]
    )
    assert res.exit_code == 0, res.output
    assert "version 2" in res.output
    diff = runner.invoke(
        app,
        ["parity", "history", "diff", rid, rid, "--parity-store", str(rec["store_dir"])],
    )
    assert diff.exit_code == 0, diff.output
    assert "version 2" in diff.output


@pytest.mark.parametrize("register_before_export", [False, True])
def test_import_only_store_says_the_report_is_imported(
    tmp_path: Path, register_before_export: bool
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    if register_before_export:
        _register(rec)
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    import_portable_record(tar, parity_store=store)
    shutil.rmtree(tmp_path / "proj")  # the exporter's tree is not on this host

    row = _history_row(rec, store)
    assert row["report_source"] == "imported"
    assert row["badge"] is not None
    rows = _rows(rec, store)
    (shown,) = [r for r in rows if r["status"] == "ok"]
    assert shown["source"] == "imported"
    assert "imported" in pd.row_note(shown).lower()
    res = runner.invoke(
        app, ["parity", "history", "--record", rec["record_id"], "--parity-store", str(store)]
    )
    assert "[imported report]" in res.output


def test_local_report_reached_through_project_config_beats_import(tmp_path: Path) -> None:
    """After an import, re-declaring locally keeps the exporter's source_path in the store."""
    rec = _make_graded_record(tmp_path, num_cells=1)
    rid = rec["record_id"]
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    import_portable_record(tar, parity_store=store)
    _colleague_variant(store / "imported" / rid / Path(rec["report_path"]).name, "pass")

    local = tmp_path / "local"
    shutil.copytree(tmp_path / "proj", local, symlinks=True)
    shutil.rmtree(tmp_path / "proj")
    decl = local / Path(rec["decl_path"]).name
    declare_parity_record(decl, parity_store=store, repo_root=local)
    (local / ".bth.toml").write_text(
        f'[project]\nslug = "demo-proj"\n[parity.records."{rid}"]\n'
        f'declaration = "{decl.name}"\nstore = "{store}"\n',
        encoding="utf-8",
    )
    local_t0 = _read(local / Path(rec["report_path"]).name)["badge"]["t0"]

    (row,) = query_parity_history(record_id=rid, parity_store=store, start_dir=local)["records"]
    assert (row["report_source"], row["badge"]["t0"]) == ("local", local_t0)
    view = pd.load_parity_record_report(rid, project_root=local, parity_store=store)
    assert view["report"]["badge"]["t0"] == local_t0
    shown = show_parity_report(record=rid, project_root=local)
    assert local_t0 in json.dumps(shown, default=str, ensure_ascii=False)


def test_import_into_the_store_reports_folder_is_still_imported(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    import_portable_record(tar, parity_store=store, out_dir=store / "reports")
    shutil.rmtree(tmp_path / "proj")

    row = _history_row(rec, store)
    assert row["report_source"] == "imported"
    (shown,) = [r for r in _rows(rec, store) if r["status"] == "ok"]
    assert shown["source"] == "imported"


@pytest.mark.parametrize("folder", ["reports", "declaration"])
def test_custom_folder_import_does_not_replace_a_local_report(
    tmp_path: Path, folder: str
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    rid = rec["record_id"]
    local_t0 = _read(rec["report_path"])["badge"]["t0"]
    tar = _export(rec, tmp_path / "x.tar")
    scratch = tmp_path / "scratch_store"
    import_portable_record(tar, parity_store=scratch, out_dir=tmp_path / "out")
    dst = rec["store_dir"] / "reports" if folder == "reports" else Path(rec["decl_path"]).parent
    dst.mkdir(exist_ok=True)
    # The files --out-dir writes, under a later version so that nothing local is overwritten.
    report = dst / f"{rid}.v2.parity.report.json"
    shutil.copy(tmp_path / "out" / Path(rec["report_path"]).name, report)
    theirs = _colleague_variant(report)
    marker = report.with_name(report.name + ".imported")
    marker.write_text(hashlib.sha256(report.read_bytes()).hexdigest(), encoding="utf-8")

    row = _history_row(rec)
    assert (row["report_source"], row["badge"]["t0"]) == ("local", local_t0)
    assert _served(rec)["badge"]["t0"] == local_t0
    assert theirs != local_t0
    assert ("IMPORTED, NOT USED", 2, "imported") in _states(_rows(rec))


def test_out_dir_import_leaves_markers(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    out = tmp_path / "out"
    import_portable_record(tar, parity_store=tmp_path / "s", out_dir=out)
    for name in (Path(rec["report_path"]).name, Path(rec["result_path"]).name):
        digest = hashlib.sha256((out / name).read_bytes()).hexdigest()
        assert (out / f"{name}.imported").read_text(encoding="utf-8").strip() == digest


@pytest.mark.parametrize("versions", [(2, 10), (10, 2)])
def test_several_imported_versions_pick_the_highest(
    tmp_path: Path, versions: tuple[int, int]
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    rid = rec["record_id"]
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    import_portable_record(tar, parity_store=store)
    shutil.rmtree(tmp_path / "proj")
    base = store / "imported" / rid / f"{rid}.parity.report.json"
    t0 = {}
    for v in versions:
        dst = base.parent / f"{rid}.v{v}.parity.report.json"
        shutil.copy(base, dst)
        t0[v] = _colleague_variant(dst, "fail" if v == 10 else "pass") + f" v{v}"
        body = _read(dst)
        body["badge"]["t0"] = t0[v]
        dst.write_text(json.dumps(body), encoding="utf-8")

    assert _history_row(rec, store)["badge"]["t0"] == t0[10]
    assert _served(rec, store)["badge"]["t0"] == t0[10]


def test_two_different_imported_reports_at_one_version_are_stated(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    rid = rec["record_id"]
    tar = _export(rec, tmp_path / "x.tar")
    store = tmp_path / "mine"
    import_portable_record(tar, parity_store=store)
    shutil.rmtree(tmp_path / "proj")
    base = store / "imported" / rid / f"{rid}.parity.report.json"
    other = base.parent / "other.parity.report.json"
    shutil.copy(base, other)
    _colleague_variant(other)

    assert "two different reports" in _history_row(rec, store)["report_note"]
    assert {pd.row_state(r) for r in _rows(rec, store)} == {"CONFLICT"}


# ---------------------------------------------------------------- P2


def _listing(root: Path) -> dict[str, str]:
    """Every file under *root* with its hash, the import lock aside."""
    if not root.exists():
        return {}
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != portable.IMPORT_LOCK_FILENAME
    }


_STAGES = ["store_write", "record_file", "manifest", "weights", "context", "verify"]


def _inject(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    if stage in ("context", "verify"):
        name = (
            "portable_replay_context_from_manifest" if stage == "context" else "verify_parity_report"
        )

        def refuse(*_a: Any, **_k: Any) -> None:
            raise portable.PortableRecordError(f"refused at {stage}")

        monkeypatch.setattr(portable, name, refuse)
        return
    match = {
        "store_write": lambda p: p.parent.name == "ledger",
        "record_file": lambda p: p.name.endswith(".parity.report.json"),
        "manifest": lambda p: p.name == portable.PORTABLE_MANIFEST_FILENAME,
        "weights": lambda p: p.parent.name == "weights",
    }[stage]
    real = portable.atomic_write_bytes
    fired: list[Path] = []

    def write(path: Path, data: bytes) -> Any:
        if not fired and match(Path(path)):
            fired.append(Path(path))
            raise OSError(f"refused at {stage}")
        return real(path, data)

    monkeypatch.setattr(portable, "atomic_write_bytes", write)


@pytest.mark.parametrize("earlier", [False, True], ids=["empty", "over-earlier-import"])
@pytest.mark.parametrize("stage", _STAGES)
def test_refused_import_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, earlier: bool
) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1, with_weights=True)
    _register(rec)
    tar = _export(rec, tmp_path / "x.tar", include_weights=True)
    store = tmp_path / "mine"
    if earlier:
        import_portable_record(tar, parity_store=store)
        # Mark every installed file so that a rewrite without a restore is visible.
        for p in (store / "imported").rglob("*"):
            if p.is_file():
                p.write_bytes(p.read_bytes() + b"\n")
        for entry in (store / "ledger").glob("entry_*.parquet"):
            entry.unlink()  # so that the repeat import has a store member to write
    before = _listing(store)

    _inject(monkeypatch, stage)
    with pytest.raises((portable.PortableRecordError, OSError), match="refused at"):
        import_portable_record(tar, parity_store=store)
    monkeypatch.undo()

    after = _listing(store)
    added = {k for k in after if k not in before}
    assert {k for k in added if not _is_blob(k)} == set()
    assert {k: after.get(k) for k in before} == before
    if not earlier:
        hist = query_parity_history(parity_store=store)
        assert hist["records"] == []


def _forge_passing_report(src: Path, dst: Path) -> None:
    """A bundle whose report was changed to pass, with every archive hash made to match."""
    with tarfile.open(src, "r:") as tf:
        files = {m.name: (m, tf.extractfile(m).read()) for m in tf.getmembers() if m.isreg()}
    manifest = json.loads(files[portable.PORTABLE_MANIFEST_FILENAME][1])
    entry = manifest["record_files"]["report"]
    body = json.loads(files[entry["tar_path"]][1])
    body["cells"][0]["verdict"] = "pass" if body["cells"][0]["verdict"] != "pass" else "fail"
    payload = json.dumps(_rehash(body)).encode("utf-8")
    sha = hashlib.sha256(payload).hexdigest()
    entry["sha256"] = manifest["report_sha256"] = sha
    for member in manifest["members"]:
        if member["tar_path"] == entry["tar_path"]:
            member["sha256"], member["size"] = sha, len(payload)
    new = {
        entry["tar_path"]: payload,
        portable.PORTABLE_MANIFEST_FILENAME: json.dumps(manifest).encode("utf-8"),
    }
    with tarfile.open(dst, "w", format=tarfile.PAX_FORMAT) as tf:
        for name, (info, data) in files.items():
            data = new.get(name, data)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


@pytest.mark.parametrize("earlier", [False, True], ids=["empty", "over-earlier-import"])
def test_forged_report_is_refused_and_leaves_nothing(tmp_path: Path, earlier: bool) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    tar = _export(rec, tmp_path / "x.tar")
    forged = tmp_path / "forged.tar"
    _forge_passing_report(tar, forged)
    store = tmp_path / "mine"
    if earlier:
        import_portable_record(tar, parity_store=store)
    before = _listing(store)
    history_before = query_parity_history(parity_store=store)["records"] if earlier else []

    with pytest.raises(Exception, match="TIER_LINK_BROKEN|mismatch"):
        import_portable_record(forged, parity_store=store)

    after = _listing(store)
    assert {k for k in after if k not in before and not _is_blob(k)} == set()
    assert {k: after.get(k) for k in before} == before
    assert query_parity_history(parity_store=store)["records"] == history_before


def _is_blob(rel: str) -> bool:
    parts = rel.split("/")
    return len(parts) == 2 and len(parts[0]) == 2 and parts[1].startswith(parts[0])


# ---------------------------------------------------------------- V1


def _redeclared(tmp_path: Path) -> dict[str, Any]:
    """A graded record whose declaration was then changed, declared and not regraded."""
    rec = _make_graded_record(tmp_path, num_cells=1)
    _register(rec)
    decl = Path(rec["decl_path"])
    decl.write_text(decl.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    declare_parity_record(decl, parity_store=rec["store_dir"], repo_root=decl.parent)
    old = [r for r in _rows(rec) if r["status"] == "ok"]
    assert [pd.row_state(r) for r in old] == ["OLDER DECLARATION"]
    return rec


def _entries(rec: dict[str, Any]) -> list[Path]:
    return sorted((rec["store_dir"] / "ledger").glob("entry_*.parquet"))


def _missing_column(rec: dict[str, Any]) -> None:
    import pyarrow.parquet as pq

    path = _entries(rec)[-1]
    pq.write_table(pq.read_table(path).drop_columns(["kind"]), path)


_LEDGER_FAULTS = {
    "missing": lambda rec: shutil.rmtree(rec["store_dir"] / "ledger"),
    "empty": lambda rec: [p.unlink() for p in _entries(rec)],
    "newest-entry-lost": lambda rec: [
        p.unlink() for p in _entries(rec) if p == _newest_declaration_entry(rec)
    ],
    "corrupt": lambda rec: _entries(rec)[-1].write_bytes(b"not parquet"),
    "missing-column": _missing_column,
    "unreadable-directory": lambda rec: os.chmod(rec["store_dir"] / "ledger", 0),
}


def _newest_declaration_entry(rec: dict[str, Any]) -> Path:
    from bathos.parity.ledger import latest_per_record, read_entries

    newest = latest_per_record(read_entries(rec["store_dir"]))[rec["record_id"]]
    return rec["store_dir"] / "ledger" / f"entry_{newest.entry_id}.parquet"


@pytest.mark.parametrize("fault", sorted(_LEDGER_FAULTS))
def test_damaged_ledger_never_makes_an_old_report_latest(tmp_path: Path, fault: str) -> None:
    if fault == "unreadable-directory" and os.geteuid() == 0:
        pytest.skip("root reads every directory")
    rec = _redeclared(tmp_path)
    ledger = rec["store_dir"] / "ledger"
    _LEDGER_FAULTS[fault](rec)
    try:
        rows = _rows(rec)
        states = [pd.row_state(r) for r in rows]
        assert "LATEST" not in states, _states(rows)
        assert any("ledger" in r["reason"] for r in rows), _states(rows)

        try:
            hist = query_parity_history(record_id=rec["record_id"], parity_store=rec["store_dir"])
        except ParityHistoryError as exc:
            assert "ledger" in str(exc)
            with pytest.raises(ParityHistoryError, match="ledger"):
                diff_parity_history("a@0", "b@0", parity_store=rec["store_dir"])
        else:
            assert hist["ledger_note"]
            shas = [r["declaration_sha12"] for r in hist["records"]]
            token = f"{rec['record_id']}@{shas[0]}"
            with_report = [r for r in hist["records"] if r["badge"]]
            token = f"{rec['record_id']}@{with_report[0]['declaration_sha12']}"
            diff = diff_parity_history(token, token, parity_store=rec["store_dir"])
            assert diff["ledger_note"]
            res = runner.invoke(
                app,
                ["parity", "history", "--record", rec["record_id"], "--parity-store",
                 str(rec["store_dir"])],
            )
            assert "ledger" in res.output
        view = pd.list_parity_record_history(
            rec["record_id"],
            project_root=Path(rec["decl_path"]).parent,
            parity_store=rec["store_dir"],
        )
        assert "ledger" in view["reason"]
    finally:
        if ledger.exists():
            os.chmod(ledger, 0o755)


def test_report_without_any_ledger_entry_is_not_latest(tmp_path: Path) -> None:
    rec = _make_graded_record(tmp_path, num_cells=1)
    store = tmp_path / "loose"
    (store / "reports").mkdir(parents=True)
    shutil.copy(rec["report_path"], store / "reports" / Path(rec["report_path"]).name)
    (row,) = _rows(rec, store)
    assert pd.row_state(row) == "NEWEST READABLE"
    assert "ledger" in row["reason"]
