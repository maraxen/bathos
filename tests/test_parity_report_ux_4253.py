"""Phase 1 tests for parity report agentic UI/UX (#4253)."""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bathos.cli_cyclopts import app
from bathos.mcp import mcp_parity_report_show_tool, parity_report_show_tool
from bathos.parity.badge import lint_rendered_text
from bathos.parity.report import (
    _REPORT_INLINE_JS,
    L3_BANNER_JSON_ONLY,
    L3_BANNER_STORE_VERIFIED,
    L3_BANNER_T3_UNVERIFIED,
    _bth_anchor,
    _summarize_t3_members,
    build_parity_report,
    canonical_report_bytes,
    render_report_html,
    render_report_markdown,
    show_parity_report,
)
from bathos.parity.schema import VERDICTS
from tests import test_parity_report as _parity_report_tests
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_report import _build_graded_fixture, _recompute_badge

runner = CyclopticRunner()


@pytest.fixture(autouse=True)
def _scaffold_judgements_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, _parity_report_tests)


@pytest.fixture(autouse=True)
def _our_code_key_seeded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_code_key_seed(monkeypatch)


@pytest.fixture(autouse=True)
def _ledger_clock_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)


def _built_report(tmp_path: Path) -> tuple[dict[str, Any], Path, Path, Path, Path]:
    decl_path, res_path, store_dir, cat_dir = _build_graded_fixture(tmp_path)
    rep_path, rep = build_parity_report(
        res_path, decl_path=decl_path, parity_store=store_dir, catalog_dir=cat_dir
    )
    return rep, Path(rep_path), decl_path, store_dir, cat_dir


def test_canonical_bytes_unchanged_by_render(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    before = canonical_report_bytes(rep)
    render_report_html(rep)
    render_report_markdown(rep)
    assert canonical_report_bytes(rep) == before


def test_render_html_zero_disk_reads_when_t3_manifest_none(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("disk read during JSON-only HTML render")

    with (
        patch.object(Path, "read_text", side_effect=_boom),
        patch.object(Path, "read_bytes", side_effect=_boom),
        patch.object(Path, "open", side_effect=_boom),
        patch("builtins.open", side_effect=_boom),
    ):
        html_doc = render_report_html(rep)
    assert "Comparison Report" in html_doc
    assert html.escape(L3_BANNER_JSON_ONLY, quote=True) in html_doc


def test_three_l3_banners_and_withheld_overlay(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    html_json = render_report_html(rep)
    assert html.escape(L3_BANNER_JSON_ONLY, quote=True) in html_json
    assert html.escape(L3_BANNER_STORE_VERIFIED, quote=True) not in html_json

    t3 = {
        "inputs": [{"sha256": "a" * 64, "status": "present"}],
        "arrays": [{"sha256": "b" * 64, "status": "present"}],
    }
    html_t3 = render_report_html(rep, t3_manifest=t3)
    assert html.escape(L3_BANNER_T3_UNVERIFIED, quote=True) in html_t3
    assert html.escape(L3_BANNER_STORE_VERIFIED, quote=True) not in html_t3

    html_ok = render_report_html(rep, t3_manifest=t3, store_verified=True)
    assert html.escape(L3_BANNER_STORE_VERIFIED, quote=True) in html_ok

    summary = _summarize_t3_members(
        t3, withheld_reasons={"a" * 64: "licence withheld"}
    )
    assert summary["withheld"] == 1
    assert summary["present"] == 1
    withheld = next(m for m in summary["members"] if m["status"] == "withheld")
    assert withheld["reason"] == "licence withheld"
    html_overlay = render_report_html(
        rep, t3_manifest=t3, withheld_reasons={"a" * 64: "licence withheld"}
    )
    assert "licence withheld" in html_overlay
    assert "status=withheld" in html_overlay


def test_all_eight_verdicts_okabe_ito_pills(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    mutated = json.loads(json.dumps(rep))
    base = dict(mutated["cells"][0])
    cells = []
    for idx, verdict in enumerate(sorted(VERDICTS)):
        cell = dict(base)
        cell["cell_id"] = f"{idx:016x}"
        cell["verdict"] = verdict
        cells.append(cell)
    mutated["cells"] = cells
    mutated = _recompute_badge(mutated)
    html_doc = render_report_html(mutated)
    glyphs = {
        "pass": "✓",
        "fail": "✗",
        "inconclusive": "?",
        "contested": "⚡",
        "not_covered": "○",
        "not_run": "–",
        "waived": "⊘",
        "declared_deviation": "Δ",
    }
    colors = {
        "pass": "#009E73",
        "fail": "#D55E00",
        "inconclusive": "#E69F00",
        "contested": "#CC79A7",
        "not_covered": "#F0E442",
        "not_run": "#7F7F7F",
        "waived": "#56B4E9",
        "declared_deviation": "#0072B2",
    }
    for verdict in VERDICTS:
        assert glyphs[verdict] in html_doc
        assert colors[verdict] in html_doc
        assert f'data-bth-verdict="{verdict}"' in html_doc


def test_anchors_id_ownership_xss_and_csp(tmp_path: Path) -> None:
    dotted = _bth_anchor("cell", "rec.with.dots")
    spaced = _bth_anchor("tol", "tol: a/b#c")
    assert dotted.startswith("bth-cell-")
    assert "." not in dotted
    assert spaced.startswith("bth-tol-")
    assert _bth_anchor("cell", "same") != _bth_anchor("tol", "same")
    assert _bth_anchor("cell", "a.b") != _bth_anchor("cell", "a-b")
    # Collision resistance: distinct raw ids keep distinct 8-hex suffixes even if slug matches.
    a1 = _bth_anchor("cell", "cell id/one")
    a2 = _bth_anchor("cell", "cell id/two")
    assert a1 != a2

    rep, *_ = _built_report(tmp_path)
    html_doc = render_report_html(rep)
    cell_id = str(rep["cells"][0]["cell_id"])
    cell_anchor = _bth_anchor("cell", cell_id)
    spot_anchor = _bth_anchor("spot-cell", cell_id)
    assert html_doc.count(f'id="{cell_anchor}"') == 1
    if str(rep["cells"][0]["verdict"]) != "pass":
        assert f'id="{spot_anchor}"' in html_doc
        assert f'href="#{cell_anchor}"' in html_doc

    xss = json.loads(json.dumps(rep))
    xss["cells"][0]["component_id"] = "</script><script>alert(1)</script>"
    xss["tool"] = dict(xss["tool"])
    xss["tool"]["repo"] = "javascript:alert(1)"
    xss = _recompute_badge(xss)
    xss_html = render_report_html(xss)
    assert "</script><script>alert(1)</script>" not in xss_html
    assert 'href="javascript:' not in xss_html.lower()

    nav = re.search(
        r'<script type="application/json" id="bth-report-nav">(.*?)</script>',
        html_doc,
        re.S,
    )
    assert nav is not None
    payload = json.loads(nav.group(1))
    assert set(payload) >= {"report_meta", "verdict_counts", "anchors", "problem_cells"}
    assert "parity" not in payload

    digest = hashlib.sha256(_REPORT_INLINE_JS.encode("utf-8")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    assert html.escape(f"script-src 'sha256-{b64}'", quote=True) in html_doc
    assert "navigator.clipboard" not in html_doc
    assert 'data-bth-layer="L0"' in html_doc
    assert 'data-bth-layer="L1"' in html_doc
    assert 'data-bth-layer="L2"' in html_doc
    assert 'data-bth-layer="L3"' in html_doc
    assert f'data-bth-record-id="{rep["record_id"]}"' in html_doc
    chrome_issues = lint_rendered_text(
        "Comparison Report Cell Spotlight Cell Verdict Matrix", checks_pending=False
    )
    assert chrome_issues == []


def test_nav_json_escapes_breakout_and_separators(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    mutated = json.loads(json.dumps(rep))
    mutated["cells"][0]["cell_id"] = "x</script><script>alert(1)</script>\u2028\u2029"
    mutated = _recompute_badge(mutated)
    html_doc = render_report_html(mutated)
    nav = re.search(
        r'<script type="application/json" id="bth-report-nav">(.*?)</script>',
        html_doc,
        re.S,
    )
    assert nav is not None
    blob = nav.group(1)
    assert "</script>" not in blob
    assert "\\u003c" in blob
    json.loads(blob)


def test_show_cli_and_mcp_containment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    rep, rep_path, decl_path, store_dir, cat_dir = _built_report(tmp_path)
    monkeypatch.chdir(tmp_path)
    shown = show_parity_report(
        str(rep_path),
        layer="L1",
        project_root=str(tmp_path),
        parity_store=str(store_dir),
        catalog_dir=str(cat_dir),
        decl_path=str(decl_path),
    )
    assert shown["record_id"] == rep["record_id"]
    assert shown["layer"] == "L1"
    assert "l0" in shown
    assert "payload" not in shown

    outside = Path("/tmp") / "outside-report.json"
    with pytest.raises(Exception, match="outside project_root"):
        show_parity_report(str(outside), project_root=str(tmp_path))

    cli = runner.invoke(
        app,
        ["parity", "report", "show", str(rep_path), "--layer", "L0", "--json"],
    )
    assert cli.exit_code == 0, cli.output
    cli_payload = json.loads(cli.output)
    assert cli_payload["record_id"] == rep["record_id"]
    assert "payload" not in cli_payload

    mcp = parity_report_show_tool(
        report_path=str(rep_path),
        project_root=str(tmp_path),
        layer="L3",
    )
    assert mcp["ok"] is True
    assert mcp["record_id"] == rep["record_id"]
    assert "payload" not in mcp
    mcp_async = asyncio.run(
        mcp_parity_report_show_tool(
            report_path=str(rep_path),
            project_root=str(tmp_path),
            layer="L0",
        )
    )
    assert mcp_async["ok"] is True
    escaped = parity_report_show_tool(
        report_path=str(outside),
        project_root=str(tmp_path),
    )
    assert escaped["ok"] is False
