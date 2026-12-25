"""Phase 1 tests for parity report agentic UI/UX (#4253)."""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bathos.catalog import read_runs
from bathos.cli_cyclopts import app
from bathos.mcp import mcp_parity_report_show_tool, parity_report_show_tool
from bathos.parity.badge import lint_rendered_text
from bathos.parity.report import (
    _REPORT_INLINE_JS,
    L3_BANNER_JSON_ONLY,
    L3_BANNER_STORE_VERIFIED,
    L3_BANNER_T3_UNVERIFIED,
    _bth_anchor,
    _live_generated_chrome_from_html,
    _live_generated_chrome_from_markdown,
    _summarize_t3_members,
    build_parity_report,
    canonical_report_bytes,
    render_report_html,
    render_report_markdown,
    show_parity_report,
)
from bathos.parity.schema import VERDICTS
from bathos.validity import resolve_validity
from tests import test_parity_report as _parity_report_tests
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_report import _build_graded_fixture, _recompute_badge

runner = CyclopticRunner()

_GLYPHS = {
    "pass": "✓",
    "fail": "✗",
    "inconclusive": "?",
    "contested": "⚡",
    "not_covered": "○",
    "not_run": "–",
    "waived": "⊘",
    "declared_deviation": "Δ",
}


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


def _lint_chrome(strings: list[str], *, checks_pending: bool) -> None:
    issues: list[str] = []
    for text in strings:
        issues.extend(lint_rendered_text(text, checks_pending=checks_pending))
    assert issues == []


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


def test_render_markdown_zero_disk_reads_when_t3_manifest_none(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)

    def _boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("disk read during JSON-only Markdown render")

    with (
        patch.object(Path, "read_text", side_effect=_boom),
        patch.object(Path, "read_bytes", side_effect=_boom),
        patch.object(Path, "open", side_effect=_boom),
        patch("builtins.open", side_effect=_boom),
    ):
        md = render_report_markdown(rep)
    assert "Comparison Report" in md
    assert L3_BANNER_JSON_ONLY in md
    assert "## Cell Spotlight" in md
    assert md.index("## Cell Spotlight") < md.index("## Cell Verdict Matrix")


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

    html_gated = render_report_html(rep, store_verified=True)
    assert html.escape(L3_BANNER_STORE_VERIFIED, quote=True) not in html_gated
    assert "store verified" not in html_gated
    assert html.escape(L3_BANNER_JSON_ONLY, quote=True) in html_gated

    html_ok = render_report_html(rep, t3_manifest=t3, store_verified=True)
    assert html.escape(L3_BANNER_STORE_VERIFIED, quote=True) in html_ok

    t3_before = copy.deepcopy(t3)
    summary = _summarize_t3_members(t3, withheld_reasons={"a" * 64: "licence withheld"})
    assert t3 == t3_before
    assert summary["withheld"] == 1
    assert summary["present"] == 1
    withheld = next(m for m in summary["members"] if m["status"] == "withheld")
    assert withheld["reason"] == "licence withheld"
    html_overlay = render_report_html(
        rep, t3_manifest=t3, withheld_reasons={"a" * 64: "licence withheld"}
    )
    assert "licence withheld" in html_overlay
    assert "status=withheld" in html_overlay
    t3m_id = _bth_anchor("t3m", "a" * 64)
    assert f'id="{t3m_id}"' in html_overlay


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
        assert f"{_GLYPHS[verdict]} {verdict}" in html_doc
        assert colors[verdict] in html_doc
        assert f'data-bth-verdict="{verdict}"' in html_doc


def test_failing_cell_owns_matrix_and_spotlight_ids(tmp_path: Path) -> None:
    dotted = _bth_anchor("cell", "rec.with.dots")
    spaced = _bth_anchor("tol", "tol: a/b#c")
    assert dotted.startswith("bth-cell-")
    assert "." not in dotted
    assert spaced.startswith("bth-tol-")
    assert _bth_anchor("cell", "same") != _bth_anchor("tol", "same")
    assert _bth_anchor("cell", "a.b") != _bth_anchor("cell", "a-b")
    a1 = _bth_anchor("cell", "cell id/one")
    a2 = _bth_anchor("cell", "cell id/two")
    assert a1 != a2

    rep, *_ = _built_report(tmp_path)
    mutated = json.loads(json.dumps(rep))
    mutated["cells"][0]["verdict"] = "fail"
    mutated = _recompute_badge(mutated)
    html_doc = render_report_html(mutated)
    cell_id = str(mutated["cells"][0]["cell_id"])
    cell_anchor = _bth_anchor("cell", cell_id)
    spot_anchor = _bth_anchor("spot-cell", cell_id)
    assert html_doc.count(f'id="{cell_anchor}"') == 1
    assert f'id="{spot_anchor}"' in html_doc
    assert f'href="#{cell_anchor}"' in html_doc
    assert html_doc.index("Cell Spotlight") < html_doc.index("Cell Verdict Matrix")
    md = render_report_markdown(mutated)
    assert md.index("## Cell Spotlight") < md.index("## Cell Verdict Matrix")
    fail_row = next(line for line in md.splitlines() if line.startswith(f"| `{cell_id}`"))
    pass_rows = [
        line
        for line in md.splitlines()
        if line.startswith("| `") and "**pass**" in line
    ]
    if pass_rows:
        assert md.index(fail_row) < md.index(pass_rows[0])


def test_generated_chrome_lint_on_rendered_report(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    html_doc = render_report_html(rep)
    md = render_report_markdown(rep)
    html_chrome = _live_generated_chrome_from_html(html_doc)
    md_chrome = _live_generated_chrome_from_markdown(md)
    assert any("L3 cryptographic verification" in item for item in html_chrome)
    assert any(item.startswith("Comparison Report") or item == "Comparison Report" for item in html_chrome)
    assert any("Cell Spotlight" in item for item in md_chrome)
    _lint_chrome(html_chrome, checks_pending=False)
    _lint_chrome(html_chrome, checks_pending=True)
    _lint_chrome(md_chrome, checks_pending=False)
    _lint_chrome(md_chrome, checks_pending=True)


def test_xss_urls_nav_separators_and_csp_script_hash(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    html_doc = render_report_html(rep)

    xss = json.loads(json.dumps(rep))
    xss["cells"][0]["component_id"] = "</script><script>alert(1)</script>"
    xss["tool"] = dict(xss["tool"])
    xss["tool"]["repo"] = "javascript:alert(1)"
    refs = [dict(r) if isinstance(r, dict) else r for r in (xss.get("references") or [])]
    if refs and isinstance(refs[0], dict):
        ident = dict(refs[0].get("identity") or {})
        ident["repo"] = "javascript:alert(1)"
        refs[0]["identity"] = ident
        refs[0]["url"] = "http://evil.example/x"
        xss["references"] = refs
    xss = _recompute_badge(xss)
    xss_html = render_report_html(xss)
    assert "</script><script>alert(1)</script>" not in xss_html
    assert 'href="javascript:' not in xss_html.lower()
    assert 'href="http:' not in xss_html.lower()

    for bad in (
        "javascript:alert(1)",
        "http://evil.example/x",
        "file:///etc/passwd",
        "data:text/html,evil",
        "//evil",
    ):
        probe = json.loads(json.dumps(rep))
        probe_refs = [dict(r) if isinstance(r, dict) else r for r in (probe.get("references") or [])]
        if probe_refs and isinstance(probe_refs[0], dict):
            ident = dict(probe_refs[0].get("identity") or {})
            ident["repo"] = bad
            probe_refs[0]["identity"] = ident
            probe["references"] = probe_refs
        probe["tool"] = dict(probe["tool"])
        probe["tool"]["repo"] = bad
        probe = _recompute_badge(probe)
        probe_html = render_report_html(probe)
        assert f'href="{bad}"' not in probe_html
        assert f'href="{html.escape(bad, quote=True)}"' not in probe_html

    nav = re.search(
        r'<script type="application/json" id="bth-report-nav">(.*?)</script>',
        html_doc,
        re.S,
    )
    assert nav is not None
    payload = json.loads(nav.group(1))
    assert set(payload) >= {"report_meta", "verdict_counts", "anchors", "problem_cells"}
    assert "parity" not in payload

    script = re.search(
        r'<script type="text/javascript">(.*?)</script>',
        html_doc,
        re.S,
    )
    assert script is not None
    digest = hashlib.sha256(script.group(1).encode("utf-8")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    assert html.escape(f"script-src 'sha256-{b64}'", quote=True) in html_doc
    assert script.group(1) == _REPORT_INLINE_JS
    assert "navigator.clipboard" not in html_doc
    assert 'div[data-bth-matrix] tr[data-bth-entity="cell"]' in html_doc
    assert 'data-bth-layer="L0"' in html_doc
    assert 'data-bth-layer="L1"' in html_doc
    assert 'data-bth-layer="L2"' in html_doc
    assert 'data-bth-layer="L3"' in html_doc
    assert f'data-bth-record-id="{rep["record_id"]}"' in html_doc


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
    assert "\u2028" not in blob
    assert "\u2029" not in blob
    assert "\\u2028" in blob
    assert "\\u2029" in blob
    json.loads(blob)


def test_layout_risk_collapse_and_l0_pills(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    html_doc = render_report_html(rep)
    md = render_report_markdown(rep)
    l0 = html_doc.split('data-bth-layer="L0"', 1)[1].split('data-bth-layer="L1"', 1)[0]
    assert l0.count('class="bth-pill"') <= 4
    if "Risk / Caveat Flags:" not in html_doc:
        assert 'data-bth-risk="1"' not in html_doc
        assert "## Risk / Caveat Flags" not in md
    t2 = str(rep["badge"]["t2_sha256"])
    t3 = str(rep["bundle_sha256"])
    l0_md = md.split("## Cell Spotlight", 1)[0]
    assert t2 not in l0_md
    assert t3 not in l0_md
    assert t2[:12] in md
    assert t3[:12] in md
    assert t2 in md.split("## L3 Verification", 1)[1]
    assert t3 in md.split("## L3 Verification", 1)[1]

    mutated = json.loads(json.dumps(rep))
    base = dict(mutated["cells"][0])
    cells = []
    for idx in range(4):
        cell = dict(base)
        cell["cell_id"] = f"{idx:016x}"
        cell["verdict"] = "pass"
        cells.append(cell)
    mutated["cells"] = cells
    mutated = _recompute_badge(mutated)
    collapsed = render_report_html(mutated, collapse_passing_after=2)
    assert "Passing cells (4)" in collapsed
    open_html = render_report_html(mutated, collapse_passing_after=25)
    assert "Passing cells (4)" not in open_html


def test_html_discrepancy_backlinks_and_judgement_anchors(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    mutated = json.loads(json.dumps(rep))
    cell_id = str(mutated["cells"][0]["cell_id"])
    disc = dict(mutated.get("discrepancies") or {})
    disc["entries"] = [
        {
            "id": "D-link",
            "kind": "declared_deviation",
            "we_follow": "reference",
            "measured": True,
            "reason": "linked",
            "judgement_id": "jdg_disc_link",
            "linked_cell_ids": [cell_id],
            "cell_verdicts": {},
        }
    ]
    mutated["discrepancies"] = disc
    mutated["waivers"] = [
        {
            "id": "W-link",
            "judgement_id": "jdg_waiver_link",
            "reason_code": "out_of_scope",
            "reason_text": "linked waiver",
        }
    ]
    mutated = _recompute_badge(mutated)
    html_doc = render_report_html(mutated)
    assert f'id="{_bth_anchor("jdg", "jdg_disc_link")}"' in html_doc
    assert f'id="{_bth_anchor("jdg", "jdg_waiver_link")}"' in html_doc
    assert f'href="#{_bth_anchor("cell", cell_id)}"' in html_doc
    assert html_doc.count("Discrepancies") >= 1
    assert html_doc.count("<summary>Discrepancies") == 1


def test_progressive_markdown_slicing(tmp_path: Path) -> None:
    rep, *_ = _built_report(tmp_path)
    cell_id = str(rep["cells"][0]["cell_id"])
    l0 = render_report_markdown(rep, layer="L0")
    assert "## Cell Verdict Matrix" not in l0
    assert "## Cell Spotlight" not in l0
    assert "## L3 Verification" not in l0
    l1 = render_report_markdown(rep, layer="L1")
    assert "## Cell Spotlight" in l1
    assert "## Cell Verdict Matrix" not in l1
    l2 = render_report_markdown(rep, layer="L2")
    assert "## Cell Verdict Matrix" in l2
    assert "## L3 Verification" not in l2
    l3 = render_report_markdown(rep, layer="L3")
    assert "## L3 Verification" in l3
    cell_md = render_report_markdown(rep, layer="L2", cell_id=cell_id)
    assert cell_id in cell_md
    problems = render_report_markdown(rep, layer="L2", only_problems=True)
    if str(rep["cells"][0]["verdict"]) == "pass":
        assert f"| `{cell_id}`" not in problems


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
    assert shown["store_verified"] is False
    assert "## Cell Verdict Matrix" not in shown["markdown"]
    assert "## Cell Spotlight" in shown["markdown"]

    outside = Path("/tmp") / "outside-report.json"
    with pytest.raises(Exception, match="outside project_root"):
        show_parity_report(str(outside), project_root=str(tmp_path))
    with pytest.raises(Exception, match="outside project_root"):
        show_parity_report(
            str(rep_path),
            decl_path="/etc/passwd",
            project_root=str(tmp_path),
        )
    with pytest.raises(Exception, match="catalog_dir"):
        show_parity_report(
            str(rep_path),
            catalog_dir="/etc",
            project_root=str(tmp_path),
            verify=True,
            include_t3=True,
            parity_store=str(store_dir),
        )

    cli = runner.invoke(
        app,
        ["parity", "report", "show", str(rep_path), "--layer", "L0", "--json"],
    )
    assert cli.exit_code == 0, cli.output
    cli_payload = json.loads(cli.output)
    assert cli_payload["record_id"] == rep["record_id"]
    assert "payload" not in cli_payload

    cli_md = runner.invoke(
        app,
        ["parity", "report", "show", str(rep_path), "--layer", "L0"],
    )
    assert cli_md.exit_code == 0, cli_md.output
    assert "## Cell Verdict Matrix" not in cli_md.output
    assert "L0 verdict" in cli_md.output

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
    assert escaped["error_code"] != "parity_report_diff_error"
    assert escaped["error"]
    assert escaped["resolution_hint"]

    malformed = tmp_path / "bad.parity.report.json"
    malformed.write_text("{", encoding="utf-8")
    bad = parity_report_show_tool(
        report_path=str(malformed),
        project_root=str(tmp_path),
    )
    assert bad["ok"] is False
    assert bad["error_code"] != "parity_report_diff_error"
    assert bad["error"]
    assert bad["resolution_hint"]


def test_show_verify_include_t3_and_portable_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.report as report_mod

    rep, rep_path, decl_path, store_dir, cat_dir = _built_report(tmp_path)
    monkeypatch.chdir(tmp_path)
    shown_t3 = show_parity_report(
        str(rep_path),
        layer="L3",
        project_root=str(tmp_path),
        parity_store=str(store_dir),
        catalog_dir=str(cat_dir),
        decl_path=str(decl_path),
        include_t3=True,
    )
    assert shown_t3["store_verified"] is False
    assert shown_t3["t3_checked"] is True
    assert L3_BANNER_T3_UNVERIFIED in shown_t3["markdown"]

    verified_plain = show_parity_report(
        str(rep_path),
        layer="L3",
        project_root=str(tmp_path),
        parity_store=str(store_dir),
        catalog_dir=str(cat_dir),
        decl_path=str(decl_path),
        include_t3=True,
        verify=True,
    )
    assert verified_plain["store_verified"] is True
    assert L3_BANNER_STORE_VERIFIED in verified_plain["markdown"]

    runs = read_runs(cat_dir)
    run_records = []
    for run in runs:
        raw = asdict(run)
        ts = raw.get("timestamp")
        raw["timestamp"] = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        run_records.append(raw)
    validity = resolve_validity([run.id for run in runs], catalog_dir=cat_dir)
    validity_records = [asdict(item) for item in validity.values()]
    manifest = {
        "project_slug": "demo",
        "run_records": run_records,
        "validity_records": validity_records,
        "run_supersession_edges": [],
        "withheld": [
            {"sha256": "c" * 64, "section": "inputs", "reason": "licence restricted"}
        ],
        "weights": {"included": False},
    }
    pm_path = rep_path.with_name("portable_manifest.json")
    pm_path.write_text(json.dumps(manifest), encoding="utf-8")

    captured: dict[str, Any] = {}
    real_verify = report_mod.verify_parity_report

    def _spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured["portable_context"] = kwargs.get("portable_context")
        captured["catalog_dir"] = kwargs.get("catalog_dir")
        return real_verify(*args, **kwargs)

    with patch.object(report_mod, "verify_parity_report", side_effect=_spy):
        verified = show_parity_report(
            str(rep_path),
            layer="L3",
            project_root=str(tmp_path),
            parity_store=str(store_dir),
            catalog_dir=str(cat_dir),
            decl_path=str(decl_path),
            include_t3=True,
            verify=True,
            portable_manifest=str(pm_path),
        )
    assert captured["portable_context"] is not None
    assert "c" * 64 in captured["portable_context"].withheld_shas
    assert captured["portable_context"].withheld_reasons["c" * 64] == "licence restricted"
    assert verified["store_verified"] is True
    assert L3_BANNER_STORE_VERIFIED in verified["markdown"]
    assert verified["verification_banner"] == L3_BANNER_STORE_VERIFIED


def test_arrays_withheld_overlay_matches_bundle_and_canonical_keys() -> None:
    """Arrays members are keyed bundle_sha256 + canonical_digest, as the real bundle writes them."""
    bundle_a = "b" * 64
    canon_a = "c" * 64
    bundle_b = "d" * 64
    canon_b = "e" * 64
    manifest = {
        "arrays": [
            {
                "side": "ours",
                "name": "x",
                "canonical_digest": canon_a,
                "dtype": "float64",
                "shape": [2],
                "bundle_sha256": bundle_a,
                "status": "present",
            },
            {
                "side": "ours",
                "name": "y",
                "canonical_digest": canon_b,
                "dtype": "float64",
                "shape": [3],
                "bundle_sha256": bundle_b,
                "status": "present",
            },
        ]
    }
    out = _summarize_t3_members(
        manifest, withheld_reasons={bundle_a: "licence restricted", canon_b: "other"}
    )
    assert out["withheld"] == 2
    assert out["present"] == 0
    rows = {m["full_id"]: m for m in out["members"]}
    assert rows[bundle_a]["status"] == "withheld"
    assert rows[bundle_a]["reason"] == "licence restricted"
    assert rows[bundle_b]["status"] == "withheld"
    assert all(m["id"] for m in out["members"]), "array rows need a non-empty id"
