"""Tests for the read-only parity explorer data module (spec #4253, Phase 2)."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.report import build_parity_report
from bathos.parity.store import ParityStore
from bathos.viz import parity_data as pd
from tests import test_parity_report as _parity_report_tests
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_report import _build_graded_fixture

BAD_IDS = ["../escape", "a/b", "..", ".hidden", "", " lead", "x\x00y", "trail "]
SECRET = b"SECRET-WITHHELD-CONTENT-7f3a9c"


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, _parity_report_tests)


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _write_report(reports: Path, name: str, rid: str, sha: str, **extra: Any) -> Path:
    reports.mkdir(parents=True, exist_ok=True)
    body: dict[str, Any] = {
        "schema_version": "parity_report.v1",
        "record_id": rid,
        "record_sha256": sha,
    }
    body["cells"] = [{"cell_id": "c1", "verdict": "pass"}]
    body.update(extra)
    path = reports / name
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _snapshot(root: Path) -> dict[str, str]:
    """Map every file and directory under *root* to its content hash (or ``dir``)."""
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        out[rel] = "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _synthetic_store(tmp_path: Path) -> tuple[Path, Path, str]:
    """A store with one report and a withheld T3 member. Returns (store, project, record_sha)."""
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    store = ParityStore(store_dir)
    secret_sha = store.put_bytes(SECRET)
    ok_sha = store.put_bytes(b"public member")
    manifest = {
        "declarations": [
            {"sha256": secret_sha, "status": "present"},
            {"sha256": ok_sha, "status": "present"},
        ],
        "inputs": [{"sha256": _sha("gone"), "status": "absent"}],
    }
    bundle_sha = store.put_bytes(json.dumps(manifest).encode())
    rec_sha = _sha("rec-a")
    reports = store_dir / "reports"
    _write_report(reports, "rec_a.json", "rec_a", rec_sha, bundle_sha256=bundle_sha)
    (reports / "portable_manifest.json").write_text(
        json.dumps({"withheld": [{"sha256": secret_sha, "reason": "licence restricted"}]}),
        encoding="utf-8",
    )
    return store_dir, project, rec_sha


def _graded(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, Any]]:
    """A real graded record in a real store. Returns (store, project, report_path, report)."""
    decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
    rep_path, rep = build_parity_report(
        res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
    )
    return store_dir, tmp_path / "repo", Path(rep_path), rep


# ---------------------------------------------------------------- ids


@pytest.mark.parametrize("bad", BAD_IDS)
def test_traversal_ids_rejected_by_every_id_function(tmp_path: Path, bad: str) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    kw = {"project_root": project, "parity_store": store_dir}
    assert pd.load_parity_record_report(bad, **kw)["status"] == "invalid_id"
    assert pd.load_parity_record_report("rec_a", record_sha256=bad, **kw)["status"] == "invalid_id"
    assert pd.list_parity_record_history(bad, **kw)["status"] == "invalid_id"
    assert pd.diff_parity_record_reports(bad, rec_sha, rec_sha, **kw)["status"] == "invalid_id"
    assert pd.summarise_parity_bundle_members(bad, **kw)["status"] == "invalid_id"


def test_traversal_sha_rejected_by_diff(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    kw = {"project_root": project, "parity_store": store_dir}
    view = pd.diff_parity_record_reports("rec_a", "../../etc/passwd", rec_sha, **kw)
    assert view["status"] == "invalid_id"
    assert view["diff"] is None


# ---------------------------------------------------------------- store resolution


def test_no_configured_store_is_explicit_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    project = tmp_path / "project"
    project.mkdir()
    listing = pd.list_parity_records(project_root=project)
    assert listing["status"] == "not_configured"
    assert listing["store"]["configured"] is False
    assert listing["records"] == []
    assert pd.load_parity_record_report("rec_a", project_root=project)["status"] == "not_configured"
    assert (
        pd.list_parity_record_history("rec_a", project_root=project)["status"] == "not_configured"
    )
    assert (
        pd.summarise_parity_bundle_members("rec_a", project_root=project)["status"]
        == "not_configured"
    )


def test_disabled_store_string_is_not_configured(tmp_path: Path) -> None:
    listing = pd.list_parity_records(project_root=tmp_path, parity_store="none")
    assert listing["status"] == "not_configured"
    assert listing["store"]["source"].endswith("disabled")


# ---------------------------------------------------------------- listing


def test_list_caps_at_1000_and_reports_total(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    reports = store_dir / "reports"
    for i in range(1001):
        _write_report(reports, f"rec_{i:04d}.json", f"rec_{i:04d}", _sha(str(i)))
    listing = pd.list_parity_records(project_root=tmp_path, parity_store=store_dir)
    assert listing["status"] == "ok"
    assert listing["total"] == 1001
    assert listing["shown"] == 1000
    assert len(listing["records"]) == 1000
    assert listing["truncated"] is True
    assert listing["records"][0]["record_id"] == "rec_0000"


def test_corrupt_record_becomes_error_row_and_healthy_records_survive(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "broken.json").write_text("{not json", encoding="utf-8")
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    assert listing["status"] == "ok"
    assert listing["total"] == 2
    by_file = {row["file"]: row for row in listing["records"]}
    assert by_file["broken.json"]["status"] == "error"
    assert by_file["broken.json"]["reason"]
    assert by_file["rec_a.json"]["status"] == "ok"
    assert by_file["rec_a.json"]["record_id"] == "rec_a"


def test_corrupt_report_is_not_loadable_as_a_record(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "rec_b.json").write_text("{not json", encoding="utf-8")
    view = pd.load_parity_record_report("rec_b", project_root=project, parity_store=store_dir)
    assert view["status"] == "not_found"
    assert view["report"] is None


# ---------------------------------------------------------------- withheld members


def test_withheld_member_exposes_only_status_and_reason(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert view["withheld_overlay"] is True
    assert view["counts"]["withheld"] == 1
    withheld = [m for m in view["members"] if m["status"] == "withheld"]
    assert withheld == [
        {"section": "declarations", "status": "withheld", "reason": "licence restricted"}
    ]
    rendered = json.dumps(view, sort_keys=True)
    assert SECRET.decode() not in rendered
    assert json.dumps(view, sort_keys=True).count("status") >= 2


def test_unreadable_portable_manifest_is_an_error_not_present(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "portable_manifest.json").write_text("{bad", encoding="utf-8")
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "error"
    assert view["members"] == []


# ---------------------------------------------------------------- real graded store


def test_graded_record_list_load_members_and_history(tmp_path: Path) -> None:
    store_dir, project, _rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])

    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    assert listing["status"] == "ok"
    ok_rows = [r for r in listing["records"] if r["status"] == "ok"]
    assert [r["record_id"] for r in ok_rows] == [rid]

    view = pd.load_parity_record_report(rid, project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert view["record_sha256"] == rec_sha
    assert view["report"] is not None and view["report"]["record_id"] == rid
    assert view["tier_chain"] is not None

    members = pd.summarise_parity_bundle_members(rid, project_root=project, parity_store=store_dir)
    assert members["status"] == "ok"
    assert members["withheld_overlay"] is False
    assert members["counts"]["present"] >= 1

    history = pd.list_parity_record_history(rid, project_root=project, parity_store=store_dir)
    assert history["status"] == "ok"
    assert history["count"] >= 1


def test_diff_two_versions_of_a_record(tmp_path: Path) -> None:
    store_dir, project, _rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    # Same report twice: an identical diff is still a real diff call with an empty change set.
    view = pd.diff_parity_record_reports(
        rid, rec_sha, rec_sha, project_root=project, parity_store=store_dir
    )
    assert view["status"] == "ok"
    assert view["diff"] is not None
    assert view["diff"]["verdict_changes"] == []


def test_diff_unknown_sha_is_not_found(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    view = pd.diff_parity_record_reports(
        "rec_a", _sha("nope"), _sha("rec-a"), project_root=project, parity_store=store_dir
    )
    assert view["status"] == "not_found"
    assert view["diff"] is None


def test_history_unknown_record_is_not_found(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    view = pd.list_parity_record_history("no_such", project_root=project, parity_store=store_dir)
    assert view["status"] == "not_found"
    assert view["count"] == 0


# ---------------------------------------------------------------- read-only


def test_store_files_unchanged_after_all_calls(tmp_path: Path) -> None:
    store_dir, project, _rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    before = _snapshot(store_dir)

    pd.list_parity_records(project_root=project, parity_store=store_dir)
    pd.load_parity_record_report(rid, project_root=project, parity_store=store_dir)
    pd.list_parity_record_history(rid, project_root=project, parity_store=store_dir)
    pd.diff_parity_record_reports(
        rid, rec_sha, rec_sha, project_root=project, parity_store=store_dir
    )
    pd.summarise_parity_bundle_members(rid, project_root=project, parity_store=store_dir)
    pd.load_parity_record_report("../x", project_root=project, parity_store=store_dir)
    pd.list_parity_records(project_root=tmp_path / "absent", parity_store="none")

    assert _snapshot(store_dir) == before


def test_module_does_not_import_catalog_or_compact() -> None:
    source = Path(pd.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    forbidden = [n for n in names if n.startswith(("bathos.catalog", "bathos.compact"))]
    assert forbidden == []
