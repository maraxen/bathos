"""Tests for the read-only parity explorer pages in ``bathos[viz]`` (spec #4253, Phase 2)."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("jinja2")

from fastapi.testclient import TestClient

from bathos.parity.store import ParityStore
from bathos.schema import Run
from bathos.viz import parity_data as pd
from bathos.viz.html import render_html_report
from bathos.viz.server import create_app
from tests import test_parity_report as _parity_report_tests
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_viz_parity_data import _graded, _synthetic_store, _write_report, _write_version

SECRET = b"SECRET-WITHHELD-CONTENT-7f3a9c"
SECRET_TEXT = "SECRET-WITHHELD-CONTENT-7f3a9c"


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, _parity_report_tests)


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


@pytest.fixture(autouse=True)
def _no_ambient_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never read the user's real parity store or config."""
    monkeypatch.delenv("BTH_PARITY_STORE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def _trust_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat every report as hash-clean. Tests that copy a report with a changed marker or
    verdict (a stand-in for a regrade) are about version order, not about integrity."""
    monkeypatch.setattr(pd, "verify_report_tier_chain_in_memory", lambda _report: None)


def _run(run_id: str = "run-12345") -> Run:
    return Run(
        id=run_id,
        project_slug="demo",
        command="python t.py",
        argv=["t.py"],
        git_hash="abc123def456",
        git_branch="main",
        git_dirty=False,
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _iframe_src(text: str) -> str:
    match = re.search(r'<iframe[^>]*src="([^"]+)"', text)
    assert match is not None, "no report frame on the page"
    return html.unescape(match.group(1))


def _pre_text(text: str) -> str:
    match = re.search(r"<pre>(.*?)</pre>", text, re.S)
    assert match is not None, "no diff block on the page"
    return html.unescape(match.group(1))


def _graded_client(tmp_path: Path) -> tuple[TestClient, str, str, Path, Path]:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    app = create_app([_run()], workspace_root=project, parity_store=str(store_dir))
    return TestClient(app), str(rep["record_id"]), str(rep["record_sha256"]), rep_path, store_dir


# ------------------------------------------------------------------ GET /  unchanged


def test_main_page_unchanged_for_callers_without_new_arguments() -> None:
    run = _run()
    client = TestClient(create_app([run]))
    response = client.get("/")
    assert response.status_code == 200
    assert response.text == render_html_report([run], campaigns=[], total_run_count=None)
    assert "/parity" not in response.text


def test_main_page_links_to_parity_only_when_asked() -> None:
    client = TestClient(create_app([_run()], parity_link=True))
    assert 'href="/parity"' in client.get("/").text


# ------------------------------------------------------------------ routes: list


def test_list_page_shows_record_and_links_to_report(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    response = client.get("/parity")
    assert response.status_code == 200
    assert rid in response.text
    assert f"/parity/records/{rid}?record_sha256={sha}" in response.text


def test_list_page_banner_over_1000_rows(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    ParityStore(store_dir)
    reports = store_dir / "reports"
    for i in range(1001):
        _write_report(reports, f"rec_{i:04d}.json", f"rec_{i:04d}", _sha(f"r{i}"))
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity")
    assert response.status_code == 200
    assert "1001" in response.text
    assert "1000" in response.text
    assert "more than 1000" in response.text


def test_list_page_small_store_has_no_banner(tmp_path: Path) -> None:
    client, _rid, _sha_, _rep, _store = _graded_client(tmp_path)
    assert "more than 1000" not in client.get("/parity").text


def test_list_page_error_rows_show_reason(tmp_path: Path) -> None:
    store_dir, project, _rep, _rep_obj = _graded(tmp_path)
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "broken.json").write_text("{not json", encoding="utf-8")
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity")
    assert response.status_code == 200
    assert "broken.json" in response.text
    assert "ERROR" in response.text


def test_no_store_configured_explains_how_to_configure(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    client = TestClient(create_app([_run()], workspace_root=project))
    for path in ("/parity", "/parity/records/rec_a", "/parity/records/rec_a/history"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "BTH_PARITY_STORE" in response.text or "parity store" in response.text.lower()


# ------------------------------------------------------------------ routes: record


def test_record_page_embeds_report_body_in_sandboxed_frame(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    response = client.get(f"/parity/records/{rid}")
    assert response.status_code == 200
    assert "<iframe" in response.text
    assert 'sandbox="allow-scripts"' in response.text
    assert "allow-same-origin" not in response.text
    assert f"/parity/records/{rid}?body=1" in response.text
    assert "T0-T2" in response.text or "T0–T2" in response.text or "Tier chain" in response.text


def test_record_body_is_report_document_for_that_record(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    response = client.get(f"/parity/records/{rid}", params={"body": 1, "record_sha256": sha})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert f'data-bth-record-id="{rid}"' in response.text


def test_record_unknown_id_is_404(tmp_path: Path) -> None:
    client, _rid, _sha_, _rep, _store = _graded_client(tmp_path)
    assert client.get("/parity/records/no_such_record").status_code == 404


@pytest.mark.parametrize(
    "bad",
    ["%2e%2e", "..%2Fescape", "a%2Fb", "%00", "%3Cscript%3Ealert(1)%3C%2Fscript%3E", "x%20y"],
)
def test_record_unsafe_ids_are_refused_without_500(tmp_path: Path, bad: str) -> None:
    client, _rid, _sha_, _rep, _store = _graded_client(tmp_path)
    response = client.get(f"/parity/records/{bad}")
    assert response.status_code in (400, 404)
    assert "<script>alert" not in response.text


def test_record_bad_version_is_400_and_missing_version_is_404(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    assert client.get(f"/parity/records/{rid}", params={"report_version": "abc"}).status_code == 400
    assert client.get(f"/parity/records/{rid}", params={"report_version": "0"}).status_code == 400
    assert (
        client.get(
            f"/parity/records/{rid}", params={"record_sha256": sha, "report_version": 99}
        ).status_code
        == 404
    )


def test_record_bad_sha_is_400(tmp_path: Path) -> None:
    client, rid, _sha_, _rep, _store = _graded_client(tmp_path)
    assert client.get(f"/parity/records/{rid}", params={"record_sha256": "xyz"}).status_code == 400


def test_record_regrade_selects_versions_and_marks_superseded(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    latest = client.get(f"/parity/records/{rid}", params={"record_sha256": sha})
    assert latest.status_code == 200
    assert "version 2" in latest.text.lower()
    assert "SUPERSEDED: this is report version" not in latest.text
    assert "LATEST: report version 2" in latest.text
    assert "fail" in client.get(_iframe_src(latest.text)).text
    older = client.get(f"/parity/records/{rid}", params={"record_sha256": sha, "report_version": 1})
    assert older.status_code == 200
    assert "SUPERSEDED: this is report version 1" in older.text
    older_frame = _iframe_src(older.text)
    assert "report_version=1" in older_frame
    assert f"record_sha256={sha}" in older_frame
    assert "version 1" in older.text.lower()
    assert f"/parity/records/{rid}/diff/{sha}..{sha}" in latest.text


def test_record_with_several_declarations_is_a_chooser(tmp_path: Path) -> None:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    other = json.loads(rep_path.read_text(encoding="utf-8"))
    other["record_sha256"] = _sha("other-declaration")
    (rep_path.parent / f"{rid}.other.parity.report.json").write_text(
        json.dumps(other), encoding="utf-8"
    )
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get(f"/parity/records/{rid}")
    assert response.status_code == 200
    assert "record_sha256=" in response.text


def test_record_with_error_reason_and_unverified_chain_is_honest(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity/records/rec_a")
    assert response.status_code == 200
    assert "NOT VERIFIED" in response.text
    assert "T3" in response.text and "not checked" in response.text.lower()
    assert rec_sha in response.text


def test_record_withheld_member_shows_status_and_reason_only(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity/records/rec_a")
    assert response.status_code == 200
    assert "withheld" in response.text
    assert "licence restricted" in response.text
    secret_sha = ParityStore(store_dir).put_bytes(SECRET)
    assert SECRET_TEXT not in response.text
    assert secret_sha not in response.text
    body = client.get("/parity/records/rec_a", params={"body": 1, "record_sha256": rec_sha})
    assert SECRET_TEXT not in body.text


def test_record_markup_in_report_text_is_escaped(tmp_path: Path) -> None:
    store_dir, project, rep_path, rep = _graded(tmp_path)
    rid = str(rep["record_id"])
    body = json.loads(rep_path.read_text(encoding="utf-8"))
    body["cells"][0]["cell_id"] = "<script>alert(1)</script>"
    rep_path.write_text(json.dumps(body), encoding="utf-8")
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get(f"/parity/records/{rid}", params={"body": 1})
    assert "<script>alert(1)</script>" not in response.text
    page = client.get(f"/parity/records/{rid}")
    assert "<script>alert(1)</script>" not in page.text


# ------------------------------------------------------------------ routes: history, diff


def test_history_page_lists_versions(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2)
    response = client.get(f"/parity/records/{rid}/history")
    assert response.status_code == 200
    assert sha in response.text


def test_history_unknown_record_is_404(tmp_path: Path) -> None:
    client, _rid, _sha_, _rep, _store = _graded_client(tmp_path)
    assert client.get("/parity/records/no_such_record/history").status_code == 404


def test_diff_between_two_regrades(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    response = client.get(
        f"/parity/records/{rid}/diff/{sha}..{sha}", params={"version_a": 1, "version_b": 2}
    )
    assert response.status_code == 200
    assert "A: " + sha + " · version 1" in response.text
    assert "B: " + sha + " · version 2" in response.text
    body = _pre_text(response.text)
    assert '"to": "fail"' in body


def test_diff_bad_pair_and_bad_sha_are_400(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    assert client.get(f"/parity/records/{rid}/diff/{sha}").status_code == 400
    assert client.get(f"/parity/records/{rid}/diff/zz..{sha}").status_code == 400


def test_diff_unknown_sha_is_404(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    missing = _sha("nothing")
    assert client.get(f"/parity/records/{rid}/diff/{missing}..{sha}").status_code == 404


def test_diff_encoded_slash_in_pair_is_refused(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    response = client.get(f"/parity/records/{rid}/diff/..%2F..%2Fetc..{sha}")
    assert response.status_code in (400, 404)


# ------------------------------------------------------------------ routes: run


def test_run_page_and_unknown_run() -> None:
    client = TestClient(create_app([_run("run-abc")]))
    assert client.get("/runs/run-abc").status_code == 200
    assert client.get("/runs/run-missing").status_code == 404


def test_run_page_escapes_run_fields() -> None:
    run = _run("run-<b>x</b>")
    client = TestClient(create_app([run]))
    response = client.get("/runs/run-<b>x</b>")
    assert "<b>x</b>" not in response.text


# ------------------------------------------------------------------ data-layer contract


def test_data_layer_status_for_no_store_is_not_configured(tmp_path: Path) -> None:
    view = pd.load_parity_record_report("rec_a", project_root=tmp_path)
    assert view["status"] == "not_configured"


# ------------------------------------------------------------------ CLI wiring


def test_view_command_accepts_parity_store() -> None:
    import inspect

    from bathos.cli_cyclopts import view

    assert "parity_store" in inspect.signature(view).parameters


def test_server_signatures_have_optional_parity_arguments() -> None:
    import inspect

    from bathos.viz.server import create_app as ca
    from bathos.viz.server import run_server

    for fn in (ca, run_server):
        param = inspect.signature(fn).parameters["parity_store"]
        assert param.default is None


def test_store_bytes_never_served_by_any_route(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    store = ParityStore(store_dir)
    secret_sha = store.put_bytes(SECRET)
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    for path in (
        "/parity",
        "/parity/records/rec_a",
        "/parity/records/rec_a/history",
        f"/parity/records/rec_a/diff/{rec_sha}..{rec_sha}",
    ):
        assert SECRET_TEXT not in client.get(path).text, path
    assert secret_sha not in client.get("/parity/records/rec_a").text


def test_store_files_unchanged_by_reads(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    before = {str(p): p.read_bytes() for p in store_dir.rglob("*") if p.is_file()}
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    client.get("/parity")
    client.get("/parity/records/rec_a")
    client.get("/parity/records/rec_a/history")
    after = {str(p): p.read_bytes() for p in store_dir.rglob("*") if p.is_file()}
    assert before == after
    assert os.path.isdir(store_dir)


def test_render_failure_is_fallback_not_500(tmp_path: Path) -> None:
    store_dir, project, rec_sha = _synthetic_store(tmp_path)
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity/records/rec_a", params={"body": 1})
    assert response.status_code in (200, 404, 422)
    assert "Traceback" not in response.text


def test_every_route_status_on_graded_store(tmp_path: Path) -> None:
    """One load of each route on a real graded store, with the status each one must return."""
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    missing = _sha("nothing")
    expected = {
        "/": 200,
        "/parity": 200,
        f"/parity/records/{rid}": 200,
        f"/parity/records/{rid}?body=1&record_sha256={sha}&report_version=2": 200,
        f"/parity/records/{rid}?report_version=2": 200,
        f"/parity/records/{rid}?report_version=9": 404,
        f"/parity/records/{rid}?report_version=x": 400,
        f"/parity/records/{rid}/history": 200,
        "/parity/records/no_such_record": 404,
        "/parity/records/no_such_record/history": 404,
        f"/parity/records/{rid}/diff/{sha}..{sha}?version_a=1&version_b=2": 200,
        f"/parity/records/{rid}/diff/{sha}": 400,
        f"/parity/records/{rid}/diff/{missing}..{sha}": 404,
        "/runs/run-12345": 200,
        "/runs/run-missing": 404,
    }
    got = {path: client.get(path).status_code for path in expected}
    assert got == expected


def test_declared_record_without_report_shows_no_report_state(tmp_path: Path) -> None:
    client, rid, _sha_, rep_path, _store = _graded_client(tmp_path)
    rep_path.unlink()
    response = client.get(f"/parity/records/{rid}")
    assert response.status_code == 200
    assert "NO REPORT" in response.text
    assert client.get("/parity").status_code == 200


# ------------------------------------------------------------------ fix round (review dsp_dc66cf25ece23d64)


def test_cli_store_argument_resolves_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.viz.parity_data import resolve_store_argument

    store_dir, _project, _sha_ = _synthetic_store(tmp_path)
    sub = tmp_path / "repo" / "sub"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert resolve_store_argument("../../store") == str(store_dir.resolve())
    assert resolve_store_argument("none") == "none"
    assert resolve_store_argument(None) is None


def test_missing_store_is_an_error_naming_the_path_not_an_empty_list(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    missing = tmp_path / "stroe"
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(missing)))
    response = client.get("/parity")
    assert response.status_code == 200
    assert "No parity records were found" not in response.text
    assert "does not exist" in response.text
    assert str(missing) in response.text
    record = client.get("/parity/records/rec_a")
    assert "does not exist" in record.text
    assert str(missing) in record.text


def test_store_path_is_shown_on_every_page(tmp_path: Path) -> None:
    client, rid, _sha_, _rep, store_dir = _graded_client(tmp_path)
    for path in ("/parity", f"/parity/records/{rid}", f"/parity/records/{rid}/history"):
        assert str(store_dir.resolve()) in client.get(path).text, path


def test_history_after_regrade_lists_declarations_versions_and_verdicts(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    text = client.get(f"/parity/records/{rid}/history").text
    assert "1 version" not in text
    assert "declaration" in text
    assert "version 1" in text and "version 2" in text
    assert "fail" in text
    assert "version_a=1" in text and "version_b=2" in text
    assert f"/parity/records/{rid}/diff/{sha}..{sha}" in text


def test_record_not_found_shows_unreadable_error_rows(tmp_path: Path) -> None:
    client, _rid, _sha_, _rep, store_dir = _graded_client(tmp_path)
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "stray.json").write_text("{not json", encoding="utf-8")
    response = client.get("/parity/records/no_such_record")
    assert response.status_code == 404
    assert "stray.json" in response.text
    assert "ERROR" in response.text


def test_unparseable_report_of_a_known_record_is_shown_on_its_page(tmp_path: Path) -> None:
    client, rid, _sha_, rep_path, _store = _graded_client(tmp_path)
    rep_path.write_text("{not json", encoding="utf-8")
    response = client.get(f"/parity/records/{rid}")
    assert response.status_code == 200
    assert rep_path.name in response.text
    assert "ERROR" in response.text


def test_record_beyond_the_1000_row_cap_is_served_from_the_full_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trust_hashes(monkeypatch)
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    ParityStore(store_dir)
    reports = store_dir / "reports"
    for i in range(1000):
        _write_report(reports, f"rec_{i:04d}.json", f"rec_{i:04d}", _sha(f"r{i}"))
    rec_sha = _sha("zzz")
    _write_report(reports, "zzz.v1.parity.report.json", "zzz", rec_sha)
    _write_report(
        reports,
        "zzz.v2.parity.report.json",
        "zzz",
        rec_sha,
        cells=[{"cell_id": "c1", "verdict": "fail"}],
    )
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    older = client.get(
        "/parity/records/zzz", params={"record_sha256": rec_sha, "report_version": 1}
    )
    assert older.status_code == 200
    assert "SUPERSEDED: this is report version 1" in older.text
    assert "version_b=2" in older.text
    # These synthetic reports have no ledger entry, so version 2 is not called LATEST.
    assert (
        "NEWEST READABLE: report version 2"
        in client.get("/parity/records/zzz", params={"record_sha256": rec_sha}).text
    )


def test_declared_record_beyond_the_cap_shows_no_report_state(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    ParityStore(store_dir)
    reports = store_dir / "reports"
    for i in range(1000):
        _write_report(reports, f"rec_{i:04d}.json", f"rec_{i:04d}", _sha(f"r{i}"))
    decl_dir = store_dir / "declarations" / "zzzn"
    decl_dir.mkdir(parents=True)
    dsha = _sha("zzzn-decl")
    (decl_dir / f"{dsha}.json").write_text(
        json.dumps({"declaration_sha256": dsha}), encoding="utf-8"
    )
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    response = client.get("/parity/records/zzzn")
    assert response.status_code == 200
    assert "NO REPORT" in response.text


def test_run_page_shows_supersession_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.verdicts as verdicts

    monkeypatch.setattr(
        verdicts,
        "resolve_supersession_banners",
        lambda *_a, **_k: [{"banner_text": "SUPERSEDED-BY-TEST banner"}],
    )
    client = TestClient(create_app([_run("run-banner")], workspace_root=tmp_path))
    assert "SUPERSEDED-BY-TEST banner" in client.get("/runs/run-banner").text


def test_identical_duplicate_candidate_is_not_an_error(tmp_path: Path) -> None:
    client, rid, sha, rep_path, store_dir = _graded_client(tmp_path)
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "copy.json").write_bytes(rep_path.read_bytes())
    listing = pd.list_parity_records(project_root=None, parity_store=store_dir)
    assert not [r for r in listing["records"] if "duplicate" in r["reason"]]
    ok_rows = [r for r in listing["records"] if r["record_id"] == rid and r["status"] == "ok"]
    assert len(ok_rows) == 1


def test_record_page_lists_evidence_runs_and_links_only_loaded_runs(tmp_path: Path) -> None:
    client, rid, _sha_, _rep, store_dir = _graded_client(tmp_path)
    view = pd.load_parity_record_report(rid, parity_store=store_dir)
    run_ids = [r["run_id"] for r in view["report"]["environment"]["evidence_runs"]]
    assert run_ids, "graded fixture has no evidence runs"
    loaded = run_ids[0]
    app = create_app([_run(loaded)], workspace_root=tmp_path / "repo", parity_store=str(store_dir))
    text = TestClient(app).get(f"/parity/records/{rid}").text
    assert f'href="/runs/{loaded}"' in text
    other = create_app(
        [_run("unrelated-run")], workspace_root=tmp_path / "repo", parity_store=str(store_dir)
    )
    text = TestClient(other).get(f"/parity/records/{rid}").text
    assert f'href="/runs/{loaded}"' not in text
    assert loaded in text


def test_lone_surrogate_in_a_report_is_not_a_500(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    ParityStore(store_dir)
    _write_report(
        store_dir / "reports",
        "rec_s.json",
        "rec_s",
        _sha("rec-s"),
        tool={"name": "bad\ud800name", "revision": "r"},
    )
    client = TestClient(
        create_app([_run()], workspace_root=project, parity_store=str(store_dir)),
        raise_server_exceptions=False,
    )
    for path in ("/parity", "/parity/records/rec_s", "/parity/records/rec_s/history"):
        assert client.get(path).status_code == 200, path


def test_bth_view_passes_the_store_flag_resolved_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.cli_cyclopts import view

    store_dir, _project, _sha_ = _synthetic_store(tmp_path)
    sub = tmp_path / "repo" / "sub"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(tmp_path / "catalog"))
    captured: dict[str, Any] = {}
    monkeypatch.setattr("bathos.viz.server.run_server", lambda *_a, **kw: captured.update(kw))
    view(no_open=True, parity_store="../../store")
    assert captured["parity_store"] == str(store_dir.resolve())


# ------------------------------------------------------------------ round 3 (dsp_dc66cf25ece23d64.3)


def test_unreadable_newer_version_is_not_labelled_latest(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    (rep_path.parent / f"{rid}.v2.parity.report.json").write_text("{not json", encoding="utf-8")
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha})
    assert page.status_code == 200
    assert "LATEST: report version 1" not in page.text
    assert "NEWEST READABLE" in page.text
    assert "version 2 could not be read" in page.text
    assert f"{rid}.v2.parity.report.json" in page.text
    history = client.get(f"/parity/records/{rid}/history")
    assert "LATEST" not in history.text
    assert "NEWEST READABLE" in history.text
    assert "could not be read" in history.text
    listing = client.get("/parity").text
    assert "NEWEST READABLE" in listing
    assert "LATEST" not in listing


def test_unreadable_older_version_keeps_latest_on_the_newer_one(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    rep_path.write_text("{not json", encoding="utf-8")
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha})
    assert page.status_code == 200
    assert "LATEST: report version 2" in page.text
    assert "NEWEST READABLE" not in page.text
    assert rep_path.name in page.text
    assert "ERROR" in page.text


def test_unattributed_unreadable_files_have_their_own_heading(tmp_path: Path) -> None:
    client, rid, _sha_, _rep, store_dir = _graded_client(tmp_path)
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "stray.json").write_text("{not json", encoding="utf-8")
    text = client.get(f"/parity/records/{rid}").text
    assert "cannot be tied to a record" in text
    assert "may or may not belong to this record" in text
    assert "stray.json" in text


def test_history_shows_unreadable_file_reasons(tmp_path: Path) -> None:
    client, rid, _sha_, rep_path, store_dir = _graded_client(tmp_path)
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "stray.json").write_text("{not json", encoding="utf-8")
    rep_path.write_text("{not json", encoding="utf-8")
    text = client.get(f"/parity/records/{rid}/history").text
    assert rep_path.name in text
    assert "stray.json" in text
    assert "cannot be tied to a record" in text


def test_history_shows_report_versions_next_to_a_declaration_error(tmp_path: Path) -> None:
    client, rid, sha, rep_path, store_dir = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "broken.json").write_text("{not json", encoding="utf-8")
    response = client.get(f"/parity/records/{rid}/history")
    assert response.status_code == 200
    assert "broken.json" in response.text
    assert f"/parity/records/{rid}?record_sha256={sha}&amp;report_version=2" in response.text
    assert "Report versions" in response.text


def test_history_state_distinguishes_superseded_from_latest(tmp_path: Path) -> None:
    client, rid, _sha_, rep_path, _store = _graded_client(tmp_path)
    _write_version(rep_path, rid, 2, verdict="fail")
    text = client.get(f"/parity/records/{rid}/history").text
    assert "SUPERSEDED" in text
    assert "LATEST" in text


def test_bundle_reason_with_lone_surrogate_is_utf8_clean(tmp_path: Path) -> None:
    store_dir, project, _rec_sha = _synthetic_store(tmp_path)
    secret_sha = ParityStore(store_dir).put_bytes(SECRET)
    (store_dir / "reports" / "portable_manifest.json").write_text(
        json.dumps(
            {
                "record_id": "rec_a",
                "withheld": [{"sha256": secret_sha, "reason": "bad\ud800reason"}],
            }
        ),
        encoding="utf-8",
    )
    view = pd.summarise_parity_bundle_members("rec_a", project_root=project, parity_store=store_dir)
    reasons = [m["reason"] for m in view["members"] if m["status"] == "withheld"]
    assert reasons
    reasons[0].encode("utf-8")
    client = TestClient(
        create_app([_run()], workspace_root=project, parity_store=str(store_dir)),
        raise_server_exceptions=False,
    )
    assert client.get("/parity/records/rec_a").status_code == 200


def test_store_path_under_an_overlong_name_is_an_error_page(tmp_path: Path) -> None:
    client = TestClient(
        create_app([_run()], workspace_root=tmp_path, parity_store=str(tmp_path / ("a" * 300))),
        raise_server_exceptions=False,
    )
    response = client.get("/parity")
    assert response.status_code == 200
    assert "cannot access store directory" in response.text


def test_store_that_is_a_file_says_not_a_directory(tmp_path: Path) -> None:
    afile = tmp_path / "store.txt"
    afile.write_text("not a store", encoding="utf-8")
    client = TestClient(create_app([_run()], workspace_root=tmp_path, parity_store=str(afile)))
    response = client.get("/parity")
    assert response.status_code == 200
    assert "not a directory" in response.text


# ------------------------------------------------------------------ audit blockers B1-B4 (dsp_1025e588fc69b721)


def _redeclare(tmp_path: Path, store_dir: Path) -> str:
    """Edit the graded declaration and declare it again. Returns the new declaration sha."""
    from bathos.parity.declare import declare_parity_record

    decl = tmp_path / "repo" / "demo.parity.bth.toml"
    decl.write_text(decl.read_text(encoding="utf-8") + "\n# edited after grading\n", "utf-8")
    result = declare_parity_record(decl, parity_store=store_dir)
    return str(result.declaration_sha256)


def test_b1_redeclared_record_old_report_is_not_latest(tmp_path: Path) -> None:
    client, rid, old_sha, _rep, store_dir = _graded_client(tmp_path)
    new_sha = _redeclare(tmp_path, store_dir)
    assert new_sha != old_sha
    rows = pd.list_parity_records(parity_store=store_dir)["records"]
    old_rows = [r for r in rows if r["record_sha256"] == old_sha and r["status"] == "ok"]
    assert [pd.row_state(r) for r in old_rows] == ["OLDER DECLARATION"]
    assert any(
        r["status"] == "no_report" and r["record_sha256"] == new_sha and r["record_id"] == rid
        for r in rows
    )
    listing = client.get("/parity").text
    assert "OLDER DECLARATION" in listing
    assert ">LATEST<" not in listing
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": old_sha}).text
    assert "OLDER DECLARATION" in page
    assert new_sha[:12] in page
    assert "has no report yet" in page
    assert "LATEST:" not in page
    assert "banner-ok" not in page.split("<main", 1)[1]
    history = client.get(f"/parity/records/{rid}/history").text
    assert "OLDER DECLARATION" in history
    assert ">LATEST<" not in history


def test_b1_the_newest_declaration_with_a_report_stays_latest(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    rows = [
        r for r in pd.list_parity_records(parity_store=_store)["records"] if r["status"] == "ok"
    ]
    assert [pd.row_state(r) for r in rows] == ["LATEST"]
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha}).text
    assert "LATEST: report version 1" in page
    assert "banner-ok" not in page.split("<main", 1)[1]


def _edit_cell_to_pass(rep_path: Path) -> None:
    body = json.loads(rep_path.read_text(encoding="utf-8"))
    body["cells"][0]["verdict"] = "pass" if body["cells"][0]["verdict"] != "pass" else "fail"
    rep_path.write_text(json.dumps(body), encoding="utf-8")


def test_b2_edited_report_is_not_verified_everywhere(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    _edit_cell_to_pass(rep_path)
    row = next(
        r for r in pd.list_parity_records(parity_store=_store)["records"] if r["status"] == "ok"
    )
    assert row["verified"] is False
    assert pd.row_state(row) == "NOT VERIFIED"
    listing = client.get("/parity").text
    assert "NOT VERIFIED" in listing
    assert ">LATEST<" not in listing
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha}).text
    assert "NOT VERIFIED: this report failed its integrity check" in page
    assert "LATEST:" not in page
    assert "banner-ok" not in page.split("<main", 1)[1]
    history = client.get(f"/parity/records/{rid}/history").text
    assert "NOT VERIFIED" in history
    assert ">LATEST<" not in history


def test_b2_diff_of_an_edited_report_is_marked(tmp_path: Path) -> None:
    client, rid, sha, rep_path, _store = _graded_client(tmp_path)
    second = _write_version(rep_path, rid, 2)  # a regraded copy: its hashes match

    def diff_page() -> str:
        return client.get(
            f"/parity/records/{rid}/diff/{sha}..{sha}", params={"version_a": 1, "version_b": 2}
        ).text

    assert "NOT VERIFIED" not in diff_page()
    _edit_cell_to_pass(second)
    page = diff_page()
    assert "NOT VERIFIED: report B" in page
    assert "NOT VERIFIED: report A" not in page
    assert "written by a bathos version that formats badges differently" in page
    _edit_cell_to_pass(rep_path)
    assert "NOT VERIFIED: report A" in diff_page()
    record_page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha}).text
    assert "NOT VERIFIED:" in record_page
    assert "written by a bathos version that formats badges differently" in record_page


def test_b3_two_different_reports_at_one_version_are_a_conflict(tmp_path: Path) -> None:
    client, rid, sha, rep_path, store_dir = _graded_client(tmp_path)
    body = json.loads(rep_path.read_text(encoding="utf-8"))
    body["cells"][0]["verdict"] = "fail" if body["cells"][0]["verdict"] != "fail" else "pass"
    (store_dir / "reports").mkdir(exist_ok=True)
    other = store_dir / "reports" / "other.json"
    other.write_text(json.dumps(body), encoding="utf-8")
    rows = [
        r
        for r in pd.list_parity_records(parity_store=store_dir)["records"]
        if r["record_id"] == rid
    ]
    states = {r["file"]: pd.row_state(r) for r in rows}
    assert states == {rep_path.name: "CONFLICT", "other.json": "CONFLICT"}
    assert all("two different reports claim version 1" in pd.row_note(r) for r in rows)
    listing = client.get("/parity").text
    assert "CONFLICT" in listing
    assert ">LATEST<" not in listing
    page = client.get(f"/parity/records/{rid}", params={"record_sha256": sha}).text
    assert "CONFLICT: two different reports claim version 1" in page
    assert "LATEST:" not in page
    assert "Unreadable or conflicting files for this record" in page
    assert "other.json" in page


_GOOD_RUN: dict[str, object] = {
    "status": "completed",
    "outcome": "pass",
    "validity_state": "current",
    "is_hidden": False,
    "git_hash": "a" * 40,
    "git_dirty": False,
    "git_provenance_source": "git",
    "git_group_status": None,
}
_DROP = object()


def _evidence_items(tmp_path: Path, runs: dict[str, dict[str, object]]) -> dict[str, str]:
    """Render a record page with *runs* as evidence; return each run's list item."""
    store_dir = tmp_path / "store"
    project = tmp_path / "project"
    project.mkdir()
    ParityStore(store_dir)
    entries = [
        {"run_id": rid, **{k: v for k, v in fields.items() if v is not _DROP}}
        for rid, fields in runs.items()
    ]
    _write_report(
        store_dir / "reports",
        "rec_e.json",
        "rec_e",
        _sha("rec-e"),
        environment={"evidence_runs": entries},
    )
    client = TestClient(create_app([_run()], workspace_root=project, parity_store=str(store_dir)))
    text = client.get("/parity/records/rec_e").text
    items = {}
    for rid in runs:
        found = re.search(rf"<li>[^<]*<span class=\"mono\">{rid}</span>.*?</li>", text, re.S)
        assert found is not None, rid
        items[rid] = html.unescape(found.group(0))
    return items


def test_b4_evidence_runs_show_outcome_validity_and_dirty(tmp_path: Path) -> None:
    bad = {**_GOOD_RUN, "outcome": "fail", "validity_state": "superseded", "git_dirty": True}
    items = _evidence_items(tmp_path, {"r_bad": bad, "r_good": dict(_GOOD_RUN)})
    for part in ("status completed", "outcome fail", "superseded", "uncommitted changes", "CHECK"):
        assert part in items["r_bad"]
    assert "outcome pass" in items["r_good"]
    assert "CHECK" not in items["r_good"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "failed"),
        ("status", "crashed"),
        ("status", "unknown"),
        ("status", _DROP),
        ("outcome", "fail"),
        ("outcome", "marginal"),
        ("outcome", "error"),
        ("outcome", "invariant_fail"),
        ("outcome", "invalid_measurement"),
        ("validity_state", "unknown"),
        ("validity_state", "superseded"),
        ("validity_state", _DROP),
        ("is_hidden", True),
        ("is_hidden", _DROP),
        ("git_dirty", True),
        ("git_dirty", _DROP),
        ("git_hash", None),
        ("git_hash", "abc123"),
        ("git_provenance_source", "none"),
        ("git_provenance_source", None),
        ("git_group_status", "failed:corrupt_env_blob"),
        ("git_group_status", "unavailable"),
    ],
)
def test_each_run_not_known_to_be_good_is_flagged(
    tmp_path: Path, field: str, value: object
) -> None:
    items = _evidence_items(tmp_path, {"r_x": {**_GOOD_RUN, field: value}})
    assert "CHECK" in items["r_x"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("outcome", ""), ("git_group_status", "ok"), ("git_hash", "b" * 64), ("status", "completed")],
)
def test_a_good_run_is_not_flagged(tmp_path: Path, field: str, value: object) -> None:
    items = _evidence_items(tmp_path, {"r_x": {**_GOOD_RUN, field: value}})
    assert "CHECK" not in items["r_x"]


def test_report_body_response_sends_nosniff(tmp_path: Path) -> None:
    client, rid, sha, _rep, _store = _graded_client(tmp_path)
    response = client.get(
        f"/parity/records/{rid}", params={"body": 1, "record_sha256": sha, "report_version": 1}
    )
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"


def test_unreadable_newer_is_strictly_newer_or_unknown() -> None:
    def err(version: int, rid: str = "r") -> pd.ParityRecordRow:
        return pd._row("error", file=f"f{version}", record_id=rid, version=version)

    rows = [err(1), err(2), err(3), err(0), err(5, rid="other")]
    blocking = pd._unreadable_newer(rows, "r", 2)
    assert sorted(r["version"] for r in blocking) == [0, 3]
    assert pd._unreadable_newer([err(2)], "r", 2) == []


def test_history_page_shows_partial_and_names_the_unreadable_file(tmp_path: Path) -> None:
    client, rid, _sha_, _rep, store_dir = _graded_client(tmp_path)
    clean = client.get(f"/parity/records/{rid}/history").text
    assert "PARTIAL" not in clean
    (store_dir / "reports").mkdir(exist_ok=True)
    (store_dir / "reports" / "broken.json").write_text("{not json", encoding="utf-8")
    response = client.get(f"/parity/records/{rid}/history")
    assert response.status_code == 200
    assert "PARTIAL" in response.text
    assert "broken.json" in response.text
    assert "declaration(s) in the store" in response.text
