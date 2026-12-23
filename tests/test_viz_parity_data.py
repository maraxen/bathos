"""Tests for the read-only parity explorer data module (spec #4253, Phase 2)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from bathos.parity.badge import render_t0, render_t1
from bathos.parity.report import build_parity_report, canonical_report_bytes
from bathos.parity.store import ParityStore
from bathos.viz import parity_data as pd
from tests import test_parity_report as _parity_report_tests
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_report import _build_graded_fixture

BAD_IDS = ["../escape", "a/b", "..", ".hidden", "", " lead", "x\x00y", "trail "]
SECRET = b"SECRET-WITHHELD-CONTENT-7f3a9c"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="chmod is ignored as root"
)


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
        json.dumps(
            {
                "record_id": "rec_a",
                "withheld": [{"sha256": secret_sha, "reason": "licence restricted"}],
            }
        ),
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


def _rehash(body: dict[str, Any]) -> dict[str, Any]:
    """Recompute T0-T2 so the copy verifies, as a real regrade does."""
    rest = {k: v for k, v in body.items() if k != "badge"}
    h2 = hashlib.sha256(canonical_report_bytes(rest)).hexdigest()
    t1 = render_t1(rest, h2)
    h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
    badge = {**body["badge"], "t0": render_t0(rest, h1), "t1": t1, "t1_sha256": h1, "t2_sha256": h2}
    return {**rest, "badge": badge}


def _write_version(rep_path: Path, rid: str, version: int, *, verdict: str | None = None) -> Path:
    """Write a regraded copy next to the original, as discover_record_reports expects."""
    body = json.loads(rep_path.read_text(encoding="utf-8"))
    body["regrade_marker"] = f"v{version}"
    if verdict is not None:
        body["cells"][0]["verdict"] = verdict
    target = rep_path.parent / f"{rid}.v{version}.parity.report.json"
    target.write_text(json.dumps(_rehash(body)), encoding="utf-8")
    return target


def _forbidden_imports(source: str) -> list[str]:
    """Return every import in *source* that reaches bathos.catalog or bathos.compact."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
            found.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return [
        n
        for n in found
        if n in ("bathos.catalog", "bathos.compact")
        or n.startswith(("bathos.catalog.", "bathos.compact."))
    ]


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


def test_invalid_second_sha_rejected_by_diff(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    kw = {"project_root": project, "parity_store": store_dir}
    view = pd.diff_parity_record_reports("rec_a", rec_sha, "not-a-sha", **kw)
    assert view["status"] == "invalid_id"
    assert view["diff"] is None


def test_invalid_record_sha_rejected_by_bundle(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    kw = {"project_root": project, "parity_store": store_dir}
    view = pd.summarise_parity_bundle_members("rec_a", record_sha256="../x", **kw)
    assert view["status"] == "invalid_id"
    assert view["members"] == []


def test_invalid_version_rejected(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    kw = {"project_root": project, "parity_store": store_dir}
    assert pd.load_parity_record_report("rec_a", report_version=0, **kw)["status"] == "invalid_id"
    assert (
        pd.summarise_parity_bundle_members("rec_a", report_version=-1, **kw)["status"]
        == "invalid_id"
    )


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


def test_diff_with_no_store_is_not_configured(tmp_path: Path) -> None:
    view = pd.diff_parity_record_reports(
        "rec_a", _sha("a"), _sha("b"), project_root=tmp_path, parity_store="none"
    )
    assert view["status"] == "not_configured"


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


def test_imported_record_is_listed_and_loadable(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    sha = _sha("rec-i")
    _write_report(store_dir / "imported" / "rec_i", "rec_i.parity.report.json", "rec_i", sha)
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    assert {r["record_id"] for r in listing["records"] if r["status"] == "ok"} == {"rec_a", "rec_i"}
    view = pd.load_parity_record_report("rec_i", project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert view["record_sha256"] == sha


def test_registration_report_for_other_record_is_error_without_contents(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    result_dir = tmp_path / "results"
    _write_report(
        result_dir, "rec_r.parity.report.json", "other_rec", _sha("x"), note="LEAK-MARKER"
    )
    reg = store_dir / "registrations"
    reg.mkdir(parents=True)
    (reg / "rec_r.json").write_text(
        json.dumps(
            {
                "record_id": "rec_r",
                "declaration_sha256": _sha("r"),
                "result_path": str(result_dir / "rec_r.parity.report.json"),
            }
        ),
        encoding="utf-8",
    )
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    text = json.dumps(listing, sort_keys=True)
    assert "other_rec" not in text
    assert "LEAK-MARKER" not in text
    assert not any(
        r["status"] == "ok" and r["record_id"] == "other_rec" for r in listing["records"]
    )
    view = pd.load_parity_record_report("rec_r", project_root=project, parity_store=store_dir)
    assert view["report"] is None


def test_records_sharing_a_declaration_stem_each_find_their_report(tmp_path: Path) -> None:
    """A record_id bumped in the same TOML: both declarations discover both report files."""
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    decl_dir = tmp_path / "decls"
    _write_report(decl_dir, "demo.parity.report.json", "demo-v1", _sha("d1"))
    _write_report(decl_dir, "demo.v2.parity.report.json", "demo-v2", _sha("d2"))
    decl = decl_dir / "demo.parity.bth.toml"
    decl.write_text("", encoding="utf-8")
    for rid, sha in (("demo-v1", _sha("d1")), ("demo-v2", _sha("d2"))):
        rec_dir = store_dir / "declarations" / rid
        rec_dir.mkdir(parents=True)
        (rec_dir / f"{sha}.json").write_text(
            json.dumps({"declaration_sha256": sha, "source_path": str(decl)}), encoding="utf-8"
        )
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    status = {r["record_id"]: r["status"] for r in listing["records"]}
    assert status == {"rec_a": "ok", "demo-v1": "ok", "demo-v2": "ok"}
    for rid in ("demo-v1", "demo-v2"):
        view = pd.load_parity_record_report(rid, project_root=project, parity_store=store_dir)
        assert view["status"] == "ok"
        assert view["record_id"] == rid


def test_symlinked_report_outside_report_suffix_is_rejected(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    secret = tmp_path / "secret.json"
    _write_report(tmp_path, "secret.json", "rec_r", _sha("r"), note="SECRET-SYMLINK-MARKER")
    result_dir = tmp_path / "results"
    result_dir.mkdir()
    os.symlink(secret, result_dir / "rec_r.parity.report.json")
    reg = store_dir / "registrations"
    reg.mkdir(parents=True)
    (reg / "rec_r.json").write_text(
        json.dumps(
            {"record_id": "rec_r", "result_path": str(result_dir / "rec_r.parity.report.json")}
        ),
        encoding="utf-8",
    )
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    assert "SECRET-SYMLINK-MARKER" not in json.dumps(listing, sort_keys=True)
    assert not any(r["status"] == "ok" for r in listing["records"] if r["record_id"] == "rec_r")


@NOT_ROOT
def test_unreadable_declarations_directory_is_error_not_exception(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    decl = store_dir / "declarations"
    decl.mkdir()
    os.chmod(decl, 0)
    try:
        listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    finally:
        os.chmod(decl, 0o755)
    assert listing["status"] == "error" or any(r["status"] == "error" for r in listing["records"])


# ---------------------------------------------------------------- portable manifest


def test_portable_manifest_not_object_is_error(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "portable_manifest.json").write_text("[]", encoding="utf-8")
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "error"
    assert view["members"] == []


def test_portable_manifest_withheld_not_list_is_error(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "portable_manifest.json").write_text(
        json.dumps({"record_id": "rec_a", "withheld": {"x": "y"}}), encoding="utf-8"
    )
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "error"


def test_portable_manifest_without_record_id_is_error(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "portable_manifest.json").write_text(
        json.dumps({"withheld": []}), encoding="utf-8"
    )
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "error"


def test_portable_manifest_for_other_record_is_not_applied(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    secret_sha = next(
        m["sha256"]
        for m in json.loads(
            ParityStore(store_dir).get_bytes(
                json.loads((store_dir / "reports" / "rec_a.json").read_text())["bundle_sha256"]
            )
        )["declarations"]
        if m["sha256"] != _sha("gone")
    )
    (store_dir / "reports" / "portable_manifest.json").write_text(
        json.dumps(
            {"record_id": "someone_else", "withheld": [{"sha256": secret_sha, "reason": "x"}]}
        ),
        encoding="utf-8",
    )
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert view["withheld_overlay"] is False
    assert view["counts"]["withheld"] == 0


# ---------------------------------------------------------------- withheld and unavailable members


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


def test_blob_member_missing_from_store_is_unavailable_not_present(tmp_path: Path) -> None:
    store = ParityStore(tmp_path / "store")
    missing = _sha("never-stored")
    manifest = {
        "declarations": [{"sha256": missing, "status": "present"}],
        "evidence_runs": [{"run_id": "run-1", "status": "present"}],
    }
    bundle_sha = store.put_bytes(json.dumps(manifest).encode())
    _write_report(
        tmp_path / "store" / "reports",
        "rec_m.json",
        "rec_m",
        _sha("rec-m"),
        bundle_sha256=bundle_sha,
    )
    view = pd.summarise_parity_bundle_members(
        "rec_m", project_root=tmp_path, parity_store=tmp_path / "store"
    )
    assert view["status"] == "ok"
    by_section = {m["section"]: m for m in view["members"]}
    assert by_section["declarations"]["status"] == "unavailable"
    assert "id" not in by_section["declarations"]
    assert "full_id" not in by_section["declarations"]
    assert by_section["evidence_runs"]["status"] == "present"
    assert view["counts"]["unavailable"] == 1
    assert missing not in json.dumps(view)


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


def test_regrade_serves_highest_version_and_supersedes_older(tmp_path: Path) -> None:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    _write_version(rep_path, rid, 2, verdict="fail")
    _write_version(rep_path, rid, 10)

    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    rows = {r["version"]: r["status"] for r in listing["records"] if r["record_id"] == rid}
    assert rows == {1: "superseded", 2: "superseded", 10: "ok"}
    assert not any(r["status"] == "error" for r in listing["records"])

    default = pd.load_parity_record_report(rid, project_root=project, parity_store=store_dir)
    assert default["status"] == "ok"
    assert default["report"]["regrade_marker"] == "v10"

    older = pd.load_parity_record_report(
        rid, report_version=2, project_root=project, parity_store=store_dir
    )
    assert older["status"] == "ok"
    assert older["report"]["regrade_marker"] == "v2"
    assert older["report"]["cells"][0]["verdict"] == "fail"

    missing = pd.load_parity_record_report(
        rid, report_version=99, project_root=project, parity_store=store_dir
    )
    assert missing["status"] == "not_found"

    bundle = pd.summarise_parity_bundle_members(
        rid, record_sha256=rec_sha, report_version=2, project_root=project, parity_store=store_dir
    )
    assert bundle["status"] == "ok"
    assert bundle["counts"]["withheld"] == 0


def test_diff_between_two_regrades(tmp_path: Path) -> None:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    _write_version(rep_path, rid, 2, verdict="fail")
    view = pd.diff_parity_record_reports(
        rid,
        rec_sha,
        rec_sha,
        version_a=1,
        version_b=2,
        project_root=project,
        parity_store=store_dir,
    )
    assert view["status"] == "ok"
    assert view["diff"] is not None
    assert view["diff"]["verdict_changes"], "the regraded verdict must show as a change"


def test_diff_same_version_has_no_changes(tmp_path: Path) -> None:
    store_dir, project, _rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    view = pd.diff_parity_record_reports(
        rid, rec_sha, rec_sha, project_root=project, parity_store=store_dir
    )
    assert view["status"] == "ok"
    assert view["diff"]["verdict_changes"] == []


def test_identical_copy_of_a_report_counts_as_one(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    reports = store_dir / "reports"
    (reports / "rec_a_copy.json").write_text((reports / "rec_a.json").read_text(), encoding="utf-8")
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    assert not [r for r in listing["records"] if r["status"] == "error"]
    assert [r["file"] for r in listing["records"] if r["record_id"] == "rec_a"] == ["rec_a.json"]


def test_true_duplicate_with_different_content_is_a_conflict(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    reports = store_dir / "reports"
    body = json.loads((reports / "rec_a.json").read_text(encoding="utf-8"))
    body["cells"] = [{"cell_id": "c9", "verdict": "fail"}]
    (reports / "rec_a_copy.json").write_text(json.dumps(body), encoding="utf-8")
    listing = pd.list_parity_records(project_root=project, parity_store=store_dir)
    by_file = {r["file"]: r for r in listing["records"]}
    assert by_file["rec_a.json"]["status"] == "ok"
    assert by_file["rec_a_copy.json"]["status"] == "conflict"
    assert "two different reports claim version 1" in pd.row_note(by_file["rec_a_copy.json"])
    assert pd.row_state(by_file["rec_a.json"]) == "CONFLICT"
    assert pd.row_state(by_file["rec_a_copy.json"]) == "CONFLICT"


# ---------------------------------------------------------------- malformed and history


def test_malformed_cells_is_error_status_not_exception(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    _write_report(store_dir / "reports", "rec_bad.json", "rec_bad", _sha("bad"), cells=["x"])
    view = pd.load_parity_record_report("rec_bad", project_root=project, parity_store=store_dir)
    assert view["status"] == "error"
    assert view["report"] is None


def test_history_beside_an_unattributable_corrupt_file_is_partial_and_names_it(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    (store_dir / "reports" / "broken.json").write_text("{not json", encoding="utf-8")
    view = pd.list_parity_record_history("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert [r["record_id"] for r in view["records"]] == ["rec_a"]
    assert view["partial"] is True
    assert "PARTIAL" in view["reason"]
    assert "broken.json" in view["reason"]


def test_history_is_not_partial_when_the_bad_file_belongs_to_another_record(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    _write_report(
        store_dir / "reports", "rec_bad.json", "rec_bad", _sha("bad"), parity_metadata=[1]
    )
    view = pd.list_parity_record_history("rec_a", project_root=project, parity_store=store_dir)
    assert view["status"] == "ok"
    assert [r["record_id"] for r in view["records"]] == ["rec_a"]
    assert view["partial"] is False
    assert view["reason"] == ""
    # The record that owns the bad file has nothing readable, so its own page is an error.
    own = pd.list_parity_record_history("rec_bad", project_root=project, parity_store=store_dir)
    assert own["status"] == "error"
    assert "rec_bad.json" in own["reason"]


# ---------------------------------------------------------------- read-only and imports


def test_store_files_unchanged_after_all_calls(tmp_path: Path) -> None:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    rec_sha = str(rep["record_sha256"])
    _write_version(rep_path, rid, 2, verdict="fail")
    before = _snapshot(store_dir)

    pd.list_parity_records(project_root=project, parity_store=store_dir)
    pd.load_parity_record_report(rid, project_root=project, parity_store=store_dir)
    pd.load_parity_record_report(
        rid, report_version=2, project_root=project, parity_store=store_dir
    )
    pd.list_parity_record_history(rid, project_root=project, parity_store=store_dir)
    pd.diff_parity_record_reports(
        rid,
        rec_sha,
        rec_sha,
        version_a=1,
        version_b=2,
        project_root=project,
        parity_store=store_dir,
    )
    pd.summarise_parity_bundle_members(rid, project_root=project, parity_store=store_dir)
    pd.load_parity_record_report("../x", project_root=project, parity_store=store_dir)
    pd.list_parity_records(project_root=tmp_path / "absent", parity_store="none")

    assert _snapshot(store_dir) == before


def test_module_does_not_import_catalog_or_compact() -> None:
    source = Path(pd.__file__).read_text(encoding="utf-8")
    assert _forbidden_imports(source) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "from bathos import catalog",
        "from bathos import compact as c",
        "import bathos.catalog",
        "from bathos.catalog import read_runs",
        "from bathos.compact import compact_runs",
    ],
)
def test_import_check_flags_forbidden_forms(snippet: str) -> None:
    assert _forbidden_imports(snippet), snippet
