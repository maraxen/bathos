"""A report is replayed with the audit it pins, not with the store's current one (0.24.1 trial).

Also: the default report name keeps result versions apart, a report file of another result is not
overwritten, and a refused regrade writes nothing into the store or the record folder.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bathos.cli_cyclopts import app
from bathos.parity import regrade
from bathos.parity.judgement import JudgementConflictError
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.report import canonical_report_bytes, render_t0, render_t1
from tests import test_parity_portable as tp
from tests._parity_clock import freeze_ledger_clock
from tests._parity_judgements import install_declare_seed


@pytest.fixture(autouse=True)
def _seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, tp)
    freeze_ledger_clock(monkeypatch)
    real_append = tp.append_judgement

    def append_once(store: Any, record: Any, **kw: Any) -> Any:
        try:
            return real_append(store, record, **kw)
        except JudgementConflictError:
            return None

    monkeypatch.setattr(tp, "append_judgement", append_once)


_IO: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _command_io(capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _IO.update(capfd=capfd, monkeypatch=monkeypatch)


def _cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``bth`` in this process (the seeded judgements resolve only here)."""
    capfd = _IO["capfd"]
    capfd.readouterr()
    code = 0
    with _IO["monkeypatch"].context() as m:
        m.chdir(cwd)
        try:
            app(args)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    out, err = capfd.readouterr()
    return subprocess.CompletedProcess(args, code, out, err)


def _record(tmp_path: Path, record_id: str = "pin-a-v1") -> dict[str, Any]:
    rec = tp._make_graded_record(tmp_path, num_cells=1, record_id=record_id)
    record_dispatch_actor(rec["store_dir"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    return rec


def _bth(rec: dict[str, Any], *args: str, code: int | None = 0, catalog: bool = True):
    extra = ["--parity-store", str(rec["store_dir"])]
    if catalog:
        extra += ["--catalog-dir", str(rec["cat_dir"])]
    proc = _cli(["parity", *args, *extra], rec["proj"])
    if code is not None:
        assert proc.returncode == code, f"{args}\n{proc.stdout}\n{proc.stderr}"
    return proc


def _audit(rec: dict[str, Any], **kw: Any):
    return _bth(rec, "audit", rec["record_id"], "--decl-path", str(rec["decl_path"]), **kw)


def _build(rec: dict[str, Any], result: Path | None = None, *args: str, **kw: Any):
    return _bth(
        rec,
        "report",
        "build",
        str(result or rec["result_path"]),
        "--decl-path",
        str(rec["decl_path"]),
        *args,
        **kw,
    )


def _verify(rec: dict[str, Any], report: Path | None = None, **kw: Any):
    return _bth(rec, "report", "verify", str(report or rec["report_path"]), **kw)


def _regrade(rec: dict[str, Any], *args: str, **kw: Any):
    return _bth(
        rec,
        "regrade",
        rec["record_id"],
        "--decl-path",
        str(rec["decl_path"]),
        *args,
        **kw,
    )


def _v(rec: dict[str, Any], n: int, kind: str = "report") -> Path:
    return rec["proj"] / f"{rec['record_id']}.v{n}.parity.{kind}.json"


def _pinned(report: Path) -> str:
    return json.loads(report.read_text())["audit"]["audit_sha256"]


def _current(rec: dict[str, Any]) -> str:
    path = rec["store_dir"] / "audits" / f"{rec['record_id']}.json"
    return json.loads(path.read_text())["audit_sha256"]


def _copies(rec: dict[str, Any], sha: str) -> tuple[Path, Path]:
    history = rec["store_dir"] / "audits" / rec["record_id"] / f"{sha}.json"
    blob = rec["store_dir"] / sha[:2] / sha
    return history, blob


def _pinned_record(tmp_path: Path, record_id: str = "pin-a-v1") -> dict[str, Any]:
    """A record whose report was built with an audit, followed by a newer audit."""
    rec = _record(tmp_path, record_id)
    _audit(rec)
    _build(rec)
    _audit(rec)
    assert _pinned(rec["report_path"]) != _current(rec)
    return rec


def _tree(*roots: Path) -> dict[str, str]:
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for root in roots
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.parts and not p.name.endswith(".lock")
    }


def _fail_current_audit(rec: dict[str, Any]) -> None:
    """Audit a copy of the result that no longer replays, so that the current audit is not ok."""
    pinned_before = _current(rec)
    bad = rec["proj"] / "tampered.json"
    obj = json.loads(Path(rec["result_path"]).read_text())
    obj["record_sha256"] = "0" * 64
    bad.write_text(json.dumps(obj))
    proc = _bth(
        rec,
        "audit",
        rec["record_id"],
        "--decl-path",
        str(rec["decl_path"]),
        "--result-paths",
        str(bad),
        "--force-regression-reason",
        "trial",
        code=1,
    )
    bad.unlink()
    assert _current(rec) != pinned_before, proc.stdout + proc.stderr


def test_report_verifies_after_a_later_audit(tmp_path: Path) -> None:
    rec = _pinned_record(tmp_path)
    proc = _verify(rec)
    assert "current audit" not in proc.stdout
    _audit(rec)
    _verify(rec)


def test_report_without_audit_stays_valid(tmp_path: Path) -> None:
    rec = _record(tmp_path)
    _audit(rec)
    _verify(rec)
    assert json.loads(Path(rec["report_path"]).read_text())["audit"] == "not computed"


def test_newer_failing_audit_is_told_and_does_not_fail(tmp_path: Path) -> None:
    rec = _pinned_record(tmp_path)
    _fail_current_audit(rec)
    proc = _verify(rec)
    assert "current audit" in proc.stdout
    assert _current(rec)[:12] in proc.stdout


@pytest.mark.parametrize("how", ["deleted", "history_edited", "blob_edited"])
def test_pinned_audit_missing_or_edited_is_refused(tmp_path: Path, how: str) -> None:
    rec = _pinned_record(tmp_path)
    sha = _pinned(rec["report_path"])
    history, blob = _copies(rec, sha)
    if how == "deleted":
        history.unlink()
        blob.unlink()
    else:
        target = history if how == "history_edited" else blob
        target.chmod(0o644)
        obj = json.loads(target.read_text())
        obj["ok"] = not obj["ok"]
        target.write_text(json.dumps(obj))
    proc = _verify(rec, code=1)
    out = proc.stdout + proc.stderr
    assert "PINNED_AUDIT" in out and sha in out
    assert "restore" in out.lower()


@pytest.mark.parametrize("which", ["history", "blob"])
def test_one_intact_copy_is_enough_when_the_other_is_gone(tmp_path: Path, which: str) -> None:
    rec = _pinned_record(tmp_path)
    history, blob = _copies(rec, _pinned(rec["report_path"]))
    (history if which == "history" else blob).unlink()
    _verify(rec)


def test_forged_audit_section_is_refused(tmp_path: Path) -> None:
    rec = _pinned_record(tmp_path)
    path = Path(rec["report_path"])
    report = json.loads(path.read_text())
    body = {k: v for k, v in report.items() if k != "badge"}
    body["audit"] = {**body["audit"], "absent_member_count": 7}
    h2 = hashlib.sha256(canonical_report_bytes(body)).hexdigest()
    t1 = render_t1(body, h2)
    h1 = hashlib.sha256(t1.encode()).hexdigest()
    body["badge"] = {"t0": render_t0(body, h1), "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    path.write_bytes(canonical_report_bytes(body))
    proc = _verify(rec, code=1)
    assert "audit" in proc.stdout + proc.stderr


@pytest.mark.parametrize("blob_kept", [True, False])
def test_legacy_single_file_audit_overwritten_later(tmp_path: Path, blob_kept: bool) -> None:
    rec = _record(tmp_path)
    _audit(rec)
    sha = _current(rec)
    history, blob = _copies(rec, sha)
    # The layout before the pointer: one file holding the audit and its hash, plus the store blob.
    single = rec["store_dir"] / "audits" / f"{rec['record_id']}.json"
    single.write_bytes(history.read_bytes())
    shutil.rmtree(history.parent)
    _build(rec)
    assert _pinned(rec["report_path"]) == sha
    _verify(rec)
    later = json.loads(single.read_text())
    later["audited_at"] = "2030-01-01T00:00:00+00:00"
    single.write_text(json.dumps(later))
    if blob_kept:
        _verify(rec)
    else:
        blob.unlink()
        proc = _verify(rec, code=1)
        assert "PINNED_AUDIT_MISSING" in proc.stdout + proc.stderr


def _two_records(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Two audited records, each with its own project and catalog, in one store."""
    a = _record(tmp_path, "pin-a-v1")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "exporter_store").symlink_to(a["store_dir"], target_is_directory=True)
    b = _record(tmp_path / "b", "pin-b-v1")
    b["store_dir"] = a["store_dir"]
    _audit(a)
    _audit(b)
    return a, b


def _export_import(rec: dict[str, Any], report: Path, tmp_path: Path) -> None:
    tar = tmp_path / f"{rec['record_id']}.tar"
    _bth(rec, "export", str(report), "--out", str(tar))
    _bth({**rec, "store_dir": tmp_path / "imp_shared"}, "import", str(tar), catalog=False)


_ACCEPT = ("--accept-changes", "--reason", "trial")


def test_regrade_twice_in_a_shared_store(tmp_path: Path) -> None:
    a, _b = _two_records(tmp_path)
    _regrade(a, *_ACCEPT)
    _verify(a, _v(a, 2))
    _regrade(a, *_ACCEPT)
    _verify(a, _v(a, 3))
    _verify(a, _v(a, 2))


def test_regrade_after_audit_then_export_and_import(tmp_path: Path) -> None:
    a, b = _two_records(tmp_path)
    _regrade(b, *_ACCEPT)
    _audit(b)
    _audit(a)
    _regrade(b, *_ACCEPT)
    _verify(b, _v(b, 2))
    _export_import(b, _v(b, 2), tmp_path)


@pytest.mark.parametrize("target_has_newer", [False, True])
def test_export_carries_the_pinned_audit(tmp_path: Path, target_has_newer: bool) -> None:
    rec = _pinned_record(tmp_path)
    _fail_current_audit(rec)
    pinned = _pinned(rec["report_path"])
    tar = tmp_path / "rec.tar"
    _bth(rec, "export", str(rec["report_path"]), "--out", str(tar))
    target = tmp_path / "imp_store"
    pointer = target / "audits" / f"{rec['record_id']}.json"
    if target_has_newer:
        pointer.parent.mkdir(parents=True)
        pointer.write_bytes(
            (rec["store_dir"] / "audits" / f"{rec['record_id']}.json").read_bytes()
        )
    before = pointer.read_bytes() if target_has_newer else None
    proc = _cli(["parity", "import", str(tar), "--parity-store", str(target)], tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    installed = target / "imported" / rec["record_id"] / Path(rec["report_path"]).name
    proc = _cli(["parity", "report", "verify", str(installed), "--parity-store", str(target)], tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (target / pinned[:2] / pinned).is_file()
    assert (pointer.read_bytes() if pointer.is_file() else None) == before


def test_history_and_register_accept_a_pinned_report(tmp_path: Path) -> None:
    rec = _pinned_record(tmp_path)
    history = _bth(rec, "history", "--record", rec["record_id"])
    assert "TIER_LINK_BROKEN" not in history.stdout + history.stderr
    register = _bth(
        rec,
        "register",
        str(rec["decl_path"]),
        "--result-path",
        str(rec["result_path"]),
        code=None,
    )
    assert register.returncode == 0, register.stdout + register.stderr


def test_default_report_name_keeps_versions_apart(tmp_path: Path) -> None:
    rec = _record(tmp_path)
    v1 = Path(rec["report_path"]).read_bytes()
    _regrade(rec, "--accept-changes", "--reason", "trial")
    v2 = _v(rec, 2)
    v2.unlink()
    _build(rec, _v(rec, 2, "result"))
    assert v2.is_file()
    assert Path(rec["report_path"]).read_bytes() == v1
    # Rebuilding the same version works as before.
    _build(rec, _v(rec, 2, "result"))
    _build(rec)
    _verify(rec, v2)


def test_report_of_another_result_is_not_overwritten(tmp_path: Path) -> None:
    rec = _record(tmp_path)
    v1 = Path(rec["report_path"]).read_bytes()
    _regrade(rec, "--accept-changes", "--reason", "trial")
    store_before = _tree(rec["store_dir"])
    proc = _build(rec, _v(rec, 2, "result"), "--out", str(rec["report_path"]), code=1)
    assert "--out" in proc.stdout + proc.stderr
    assert Path(rec["report_path"]).read_bytes() == v1
    assert _tree(rec["store_dir"]) == store_before
    other = rec["proj"] / "notes.json"
    other.write_text('{"mine": 1}')
    _build(rec, None, "--out", str(other), code=1)
    assert other.read_text() == '{"mine": 1}'


def test_report_replaced_after_a_grade_in_place_is_said(tmp_path: Path) -> None:
    rec = _record(tmp_path)
    old = json.loads(Path(rec["report_path"]).read_text())["result_sha256"]
    _bth(
        rec,
        "grade",
        str(rec["decl_path"]),
        "--as-of",
        "2030-01-01T00:00:00+00:00",
    )
    proc = _build(rec)
    assert "replaced" in proc.stdout and old[:12] in proc.stdout


def test_failed_audit_leaves_the_bundle_index(tmp_path: Path, monkeypatch) -> None:
    rec = _record(tmp_path)
    index = rec["store_dir"] / "bundles" / f"{rec['record_id']}.parity.bundle.json"
    index.write_text("{}")
    monkeypatch.setattr(regrade, "audit_parity_record", lambda *_a, **_k: {"ok": False})
    _regrade(rec, *_ACCEPT, code=1)
    assert index.read_text() == "{}"
    assert not _v(rec, 2).exists()


def test_refused_regrade_changes_nothing(tmp_path: Path) -> None:
    rec = _record(tmp_path)
    # A previous report with another badge makes the regrade refuse.
    path = Path(rec["report_path"])
    report = json.loads(path.read_text())
    report["badge"]["t0"] = "something else"
    path.write_bytes(canonical_report_bytes(report))
    index = rec["store_dir"] / "bundles" / f"{rec['record_id']}.parity.bundle.json"
    index.write_text("{}")
    before = _tree(rec["store_dir"], rec["proj"])
    proc = _regrade(rec, code=1)
    assert "Refusing regrade" in proc.stdout + proc.stderr
    assert _tree(rec["store_dir"], rec["proj"]) == before
