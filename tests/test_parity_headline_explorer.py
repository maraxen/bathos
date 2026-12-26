"""The parity explorer shows the same headline as the report: no page reads as a bare PASSES."""

from __future__ import annotations

import html
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("jinja2")

from fastapi.testclient import TestClient

from bathos.parity.history import query_parity_history
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import build_parity_report
from bathos.viz.server import create_app
from tests import test_parity_headline as _headline
from tests import test_parity_raised_calls as _calls
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed

# A pass word, or a pass with declared deviations, that nothing follows to say what is missing.
_BARE = re.compile(
    r"\bPASSES\b(?!\s*\(| EXCEPT)|\bVALID\b(?!\s*\()|EXCEPT DECLARED DEVIATIONS \(\d+\)(?!\s*\()"
)


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (_headline.__name__, _calls.__name__, "tests.test_parity_nc_controls"):
        install_declare_seed(monkeypatch, sys.modules[name])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _partial(tmp_path: Path) -> dict[str, Any]:
    ws = _headline._two_cell_record(tmp_path)
    return {
        "store": ws["store"],
        "cat": ws["cat"],
        "root": ws["repo"],
        "result": ws["graded"].result_path,
        "record_id": "headline-v1",
        "head": "(PARTIAL: 1 not run)",
    }


def _refused(tmp_path: Path) -> dict[str, Any]:
    _calls._per_input_grade(tmp_path, refused=2)
    (result,) = (tmp_path / "repo").glob("*result*.json")
    return {
        "store": tmp_path / "store",
        "cat": tmp_path / "cat",
        "root": tmp_path / "repo",
        "result": result,
        "record_id": "pi-refusal-v1",
        "head": "(2 inputs refused by the port)",
    }


def _build(rec: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    return build_parity_report(rec["result"], parity_store=rec["store"], catalog_dir=rec["cat"])


def _put_imported(store: Path, record_id: str, report: Path) -> None:
    target = store / "imported" / record_id
    target.mkdir(parents=True)
    (target / report.name).write_bytes(report.read_bytes())


def _pages(store: Path, root: Path, rid: str) -> dict[str, str]:
    client = TestClient(create_app([], workspace_root=root, parity_store=str(store)))
    base = f"/parity/records/{rid}"
    urls = {"list": "/parity", "record": base, "body": f"{base}?body=1", "history": f"{base}/history"}
    record_page = client.get(base).text
    sha = re.search(r"declaration sha256 ([0-9a-f]{64})", record_page)
    if sha:
        urls["diff"] = f"{base}/diff/{sha[1]}..{sha[1]}"
    pages = {}
    for name, url in urls.items():
        response = client.get(url)
        assert response.status_code == 200, (name, response.text)
        pages[name] = html.unescape(response.text)
    return pages


def _history_texts(store: Path, root: Path) -> list[str]:
    """What the history JSON states, leaving out the stored ``clauses``."""
    records = query_parity_history(parity_store=store, start_dir=root)["records"]
    assert records
    out = []
    for record in records:
        badge = record.get("badge") or {}
        out += [record["headline"], badge.get("t0", ""), badge.get("t1", ""), record["report_note"]]
    return out


def _assert_headline(pages: dict[str, str], head: str, *, on: tuple[str, ...]) -> None:
    for name, text in pages.items():
        found = _BARE.search(text)
        assert not found, (name, text[max(0, found.start() - 200) : found.end() + 100])
    for name in on:
        assert head in pages[name], (name, pages[name])


@pytest.mark.parametrize("make", [_partial, _refused], ids=["partial", "port-refusals"])
def test_every_explorer_page_names_what_is_missing(tmp_path: Path, make: Any) -> None:
    (tmp_path / "a").mkdir()
    rec = make(tmp_path / "a")
    path, _report = _build(rec)
    pages = _pages(rec["store"], rec["root"], rec["record_id"])
    _assert_headline(pages, rec["head"], on=("list", "record", "body", "history"))
    assert all(not _BARE.search(t) for t in _history_texts(rec["store"], rec["root"]))

    # The same report under imported/ of an empty store, as an import leaves it.
    other = tmp_path / "other"
    other.mkdir()
    (other / "store").mkdir()
    _put_imported(other / "store", rec["record_id"], path)
    pages = _pages(other / "store", other, rec["record_id"])
    assert "imported" in pages["record"].lower()
    _assert_headline(pages, rec["head"], on=("list", "record", "body", "history"))
    assert all(not _BARE.search(t) for t in _history_texts(other / "store", other))


@pytest.mark.parametrize("make", [_partial, _refused], ids=["partial", "port-refusals"])
def test_an_imported_report_that_is_not_used_is_named_too(tmp_path: Path, make: Any) -> None:
    (tmp_path / "a").mkdir()
    rec = make(tmp_path / "a")
    path, _report = _build(rec)
    # An import of the same record with other bytes: written as 0.24.0 wrote it.
    older = build_parity_report(
        rec["result"],
        parity_store=rec["store"],
        catalog_dir=rec["cat"],
        pinned_headline=False,
    )
    other_bytes = older[0].read_bytes()
    older[0].unlink()
    path, _report = _build(rec)
    imported = rec["store"] / "imported" / rec["record_id"]
    imported.mkdir(parents=True)
    (imported / path.name).write_bytes(other_bytes)
    pages = _pages(rec["store"], rec["root"], rec["record_id"])
    for name in ("record", "history"):
        line = pages[name].split("Imported reports that are not used")[1].split("</li>")[0]
        assert rec["head"] in line, (name, line)
    _assert_headline(pages, rec["head"], on=("list", "record", "body", "history"))


def test_a_partial_record_brought_in_by_a_bundle_is_named(tmp_path: Path) -> None:
    rec = _partial(tmp_path)
    path, _report = _build(rec)
    tar = tmp_path / "record.tar"
    export_portable_record(path, tar, parity_store=rec["store"], catalog_dir=rec["cat"])
    other = tmp_path / "other"
    other.mkdir()
    shown = import_portable_record(tar, parity_store=other / "store")
    assert rec["head"] in shown["t0"] and rec["head"] in shown["t1"], shown
    pages = _pages(other / "store", other, rec["record_id"])
    _assert_headline(pages, rec["head"], on=("list", "record", "body", "history"))


def test_a_newer_failing_result_keeps_a_partial_pass_out_of_date(tmp_path: Path) -> None:
    rec = _partial(tmp_path)
    _build(rec)
    newer = json.loads(rec["result"].read_text(encoding="utf-8"))
    for cell in newer["cells"]:
        cell["verdict"] = "fail"
    for clause in newer["clauses"]:
        clause["axes"]["result"]["value"] = "FAILS"
    graded_at = datetime.fromisoformat(newer["grade_inputs"]["as_of"])
    newer["grade_inputs"]["as_of"] = (graded_at + timedelta(minutes=10)).isoformat()
    (rec["store"] / "results").mkdir(exist_ok=True)
    (rec["store"] / "results" / "headline-v1.parity.result.v2.json").write_text(
        json.dumps(newer), encoding="utf-8"
    )
    pages = _pages(rec["store"], rec["root"], rec["record_id"])
    for name in ("list", "record"):
        assert "OUT OF DATE" in pages[name], (name, pages[name])
        assert "PASSES" not in pages[name], (name, pages[name])
    assert "(PARTIAL: 1 not run)" in pages["list"], "the counts in the note say what never ran"
    # History shows the newer result itself, and quotes the older report only in a note.
    row = query_parity_history(parity_store=rec["store"], start_dir=rec["root"])["records"][-1]
    assert row["headline"] == "FAILS", row
    assert "this row does not show the newest local report" in row["report_note"], row
    assert not _BARE.search(pages["history"])


def test_a_damaged_report_does_not_take_the_explorer_down(tmp_path: Path) -> None:
    rec = _partial(tmp_path)
    path, report = _build(rec)
    report["clauses"][0]["axes"]["coverage"] = {"not_run": "many"}
    path.write_text(json.dumps(report), encoding="utf-8")
    pages = _pages(rec["store"], rec["root"], rec["record_id"])
    _assert_headline(pages, "NOT VERIFIED", on=("list", "record"))
    assert query_parity_history(parity_store=rec["store"], start_dir=rec["root"])["records"]
