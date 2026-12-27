"""What is missing anywhere down a chain of records shows in the headline above it, and only
what the verdict counts does."""

from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jsonschema
import numpy as np
import pytest
from cisternal_core.schemas import load_schema

from bathos.campaigns import conclude_campaign
from bathos.catalog import init_catalog, write_run
from bathos.claim import (
    _evaluate_parity_record_for_claim,
    _resolve_parity_record_bundle,
    parity_confound_check,
)
from bathos.cli_cyclopts import app
from bathos.compact import compact
from bathos.parity import grader_checks
from bathos.parity.axes import extract_chained_base_axes
from bathos.parity.badge import display_badge
from bathos.parity.base_gaps import with_base_gaps
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import (
    _named_differences,
    compute_cell_id,
    grade_parity_record,
    serialize_result,
)
from bathos.parity.headline import (
    BASE_HEADLINE_KEYS,
    headline_counts,
    is_partial,
    partial_reason,
    record_headline,
)
from bathos.parity.history import query_parity_history
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
    show_parity_report,
    verify_parity_report,
)
from bathos.parity.report_diff import diff_parity_report_files
from bathos.parity.store import ParityStore
from bathos.supersession import add_supersession_edge
from bathos.viz.parity_data import _overall_text
from tests import test_parity_raised_calls as _calls
from tests import test_parity_wp44 as _wp44
from tests import test_parity_wp51_claim_binding as _wp51
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_headline import _two_cell_record


@pytest.fixture(autouse=True)
@pytest.fixture
def bathos_0240(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grade as 0.24.0: from 0.24.1 on, a result without its newer keys counts as edited."""
    import bathos

    monkeypatch.setattr(bathos, "__version__", "0.24.0")


def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_headline"])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_nc_controls"])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_raised_calls"])
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_wp51_claim_binding"])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _as_of() -> str:
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


def _publish(ws: dict[str, Any], graded: Any) -> str:
    """Put a result where a chain and a claim can find it; return its sha256."""
    raw = graded.result_path.read_bytes()
    (ws["store"] / "results").mkdir(exist_ok=True)
    (ws["store"] / "results" / graded.result_path.name).write_bytes(raw)
    return ws["pstore"].put_bytes(raw)


def _chain_link(ws: dict[str, Any], name: str, base_id: str, base: Any, step: int) -> Any:
    """Declare and grade *name*: one cell that passes, chained to the graded result *base*."""
    sha = _publish(ws, base)
    base_sha = base.result["record_sha256"]
    raw = _wp44.without_declared_frameworks(_wp44.render_test_declaration(name)).replace(
        'kind = "sealed_dump"\n'
        'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        'kind = "chained_record"\n'
        f'identity = {{ repo = "https://github.com/bathos-tests/upstream", commit = "{_wp44._REF_COMMIT}", base_record = "{base_id}@{base_sha[:12]}", base_result_sha256 = "{sha}" }}',
    )
    path = ws["repo"] / f"{name}.parity.bth.toml"
    path.write_text(raw, encoding="utf-8")
    declare_parity_record(path, parity_store=ws["store"])
    _wp44._write_array_evidence(
        store=ws["store"],
        cat=ws["cat"],
        decl_path=path,
        record_id=name,
        cell_id=_wp44._cell_id(tomllib.loads(raw), 0),
        run_id=f"r-{name}",
        ours_arr=np.array([1.0], dtype=np.float32),
        ref_arr=np.array([1.0], dtype=np.float32),
        input_ours=str(step) * 64,
        input_ref=str(step + 1) * 64,
        timestamp=LEDGER_CLOCK + timedelta(minutes=5),
    )
    return grade_parity_record(
        path, parity_store=ws["store"], catalog_dir=ws["cat"], track_run=False, as_of=_as_of()
    )


def _claim_outcome(ws: dict[str, Any], record_id: str, graded: Any) -> dict[str, Any]:
    _publish(ws, graded)
    bundle = _resolve_parity_record_bundle(
        f"{record_id}@{graded.result['record_sha256'][:12]}",
        parity_store=ws["store"],
        workspace_root=ws["repo"],
        catalog_dir=ws["cat"],
    )
    return _evaluate_parity_record_for_claim(bundle, catalog_dir=ws["cat"])


@pytest.mark.parametrize("links", [1, 2, 3])
def test_a_gap_is_named_however_far_down_the_chain(tmp_path: Path, links: int) -> None:
    ws = _two_cell_record(tmp_path)  # "headline-v1": one of two required cells never ran
    base_id, graded = "headline-v1", ws["graded"]
    for n in range(links):
        name = f"link-{n}"
        graded = _chain_link(ws, name, base_id, graded, 2 * n + 1)
        base_id = name
    head = "PASSES (PARTIAL: 1 not run in base headline-v1)"
    assert record_headline(graded.result) == head, graded.result["grade_inputs"]["chained_base"]
    assert is_partial(graded.result)
    path, report = build_parity_report(
        graded.result_path, parity_store=ws["store"], catalog_dir=ws["cat"]
    )
    assert report["headline"] == head
    assert head in report["badge"]["t0"], report["badge"]["t0"]
    info = verify_parity_report(path, parity_store=ws["store"], catalog_dir=ws["cat"])
    assert info["verified"] and info["result_verified"], info
    outcome = _claim_outcome(ws, base_id, graded)
    assert any("is partial" in r and head in r for r in outcome["flag_reasons"]), outcome


def _as_0_24_0(graded: Any) -> Any:
    """Rewrite a graded result as 0.24.0 stored it: no counts kept about a chained base."""
    result = json.loads(graded.result_path.read_text(encoding="utf-8"))
    result["grade_inputs"].pop("same_agent_rule", None)  # 0.24.0 had no such key
    for key in ("negative_controls_untied", "raised_calls", "negative_control_problems"):
        result.pop(key, None)
    base = result["grade_inputs"].get("chained_base", {})
    for key in BASE_HEADLINE_KEYS:
        base.pop(key, None)
    result.pop("headline_counts", None)
    (result.get("dual_display_result") or {}).pop("headline_counts", None)
    for cell in result["cells"]:
        cell.pop("counted", None)
        cell.pop("port_refused_inputs", None)
    graded.result_path.write_bytes(serialize_result(result))
    return SimpleNamespace(result=result, result_path=graded.result_path)


def test_a_chain_over_an_old_link_still_names_the_gap(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path)
    middle = _as_0_24_0(_chain_link(ws, "link-0", "headline-v1", ws["graded"], 1))
    assert record_headline(middle.result) == "PASSES (base headline-v1 coverage unknown: regrade)"
    top = _chain_link(ws, "link-1", "link-0", middle, 3)
    assert record_headline(top.result) == "PASSES (PARTIAL: 1 not run in base headline-v1)"


def test_an_old_link_over_a_missing_base_stays_unknown(tmp_path: Path) -> None:
    ws = _two_cell_record(tmp_path)
    middle = _as_0_24_0(_chain_link(ws, "link-0", "headline-v1", ws["graded"], 1))
    _chain_link(ws, "link-1", "link-0", middle, 3)
    for blob in ws["store"].rglob(
        hashlib.sha256(ws["graded"].result_path.read_bytes()).hexdigest() + "*"
    ):
        blob.unlink()
    assert record_headline(with_base_gaps(middle.result, ws["store"])) == (
        "PASSES (base headline-v1 coverage unknown: restore its base result, then regrade)"
    )
    regraded = grade_parity_record(
        ws["repo"] / "link-1.parity.bth.toml",
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
        track_run=False,
        as_of=_as_of(),
    )
    # A regrade does not clear it while the base result is absent, so the text still says so.
    assert record_headline(regraded.result) == (
        "PASSES (base headline-v1 coverage unknown: restore its base result, then regrade)"
    )
    assert is_partial(regraded.result)
    assert partial_reason(regraded.result) == "has unknown base coverage"


@pytest.mark.parametrize("complete", [True, False], ids=["not-covered-only", "never-ran"])
@pytest.mark.usefixtures("bathos_0240")
def test_an_old_chained_record_is_read_against_its_stored_base(
    tmp_path: Path, complete: bool
) -> None:
    """0.24.0 kept only "partial": the base's own result says whether something never ran."""
    ws = (_not_covered_record if complete else _two_cell_record)(tmp_path)
    ws.setdefault("pstore", ParityStore(ws["store"]))
    old = _as_0_24_0(_chain_link(ws, "link-0", ws["decl"]["parity"]["record_id"], ws["graded"], 1))
    assert old.result["grade_inputs"]["chained_base"]["coverage"] == "partial"
    name = ws["decl"]["parity"]["record_id"]
    assert record_headline(old.result) == f"PASSES (base {name} coverage unknown: regrade)"
    head = "PASSES" if complete else f"PASSES (PARTIAL: 1 not run in base {name})"
    assert record_headline(with_base_gaps(old.result, ws["store"])) == head
    # Regrading cannot clear it while the store cannot show the base: the text says so.
    assert record_headline(with_base_gaps(old.result, tmp_path / "no-store")) == (
        f"PASSES (base {name} coverage unknown: restore its base result, then regrade)"
    )
    outcome = _claim_outcome(ws, "link-0", old)
    assert any("partial" in r for r in outcome["flag_reasons"]) is not complete, outcome
    path, report = build_parity_report(  # as 0.24.0 built it: no pinned headline
        old.result_path, parity_store=ws["store"], catalog_dir=ws["cat"], pinned_headline=False
    )
    shown = show_parity_report(
        path,
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
        layer="all",
        project_root=ws["repo"].parent,
    )
    overall = shown["l0"]["overall_verdict"]
    assert overall.startswith("1/1" if complete else head), overall
    assert "unknown" not in overall + shown["hashes"]["t0"], shown["hashes"]["t0"]
    (ws["store"] / "reports").mkdir(exist_ok=True)
    (ws["store"] / "reports" / path.name).write_bytes(path.read_bytes())
    records = query_parity_history(parity_store=ws["store"], start_dir=ws["repo"])["records"]
    assert {r["record_id"]: r["headline"] for r in records}["link-0"] == head, records


def _not_covered_record(tmp_path: Path) -> dict[str, Any]:
    """Two required cells: one passes, one the port does not expose (a gap, not a missed run)."""
    return _two_cell_record(tmp_path, instrumentation="black_box", not_exposed=True)


def _two_per_input_cells(
    tmp_path: Path, *, second: str, omit: int = 0, refused: int = 0, keep: bool = False
) -> Any:
    """A clean required cell, and a second one that misses inputs or has them refused.

    *second*: ``exploratory`` (registered so), ``below-tier``, ``waived``, ``superseded`` (run again, later,
    with the gaps, and the first run superseded), or ``flagged-later`` (registered as
    required, then edited to exploratory: the verdict still counts it).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _calls._wp59._init_git_repo(repo)
    store, cat = tmp_path / "store", tmp_path / "cat"
    init_catalog(cat)
    other = sorted(hashlib.sha256(f"other-{i}".encode()).hexdigest() for i in range(40))
    csha = store_corpus_list(ParityStore(store), _calls.CORPUS)
    csha2 = store_corpus_list(ParityStore(store), other)  # cells must not share inputs
    raw = _calls._wp59._base_decl_toml(
        record_id="uncounted-v1",
        parity_kind="behavioural",
        pooling_rule="per_input",
        corpus_sha256=csha,
        rejects_with=["ValueError"],
    ).replace("threshold = 1.0", 'threshold = 0.8\nmin_n = 40\nmultiplicity = "none"')
    first_tier, tier = "smoke", "smoke"  # smoke is the lowest tier
    if second == "below-tier":
        first_tier = "toy"
        raw = raw.replace('badge_min_tier = "smoke"', 'badge_min_tier = "toy"')
        raw = raw.replace('data_tier = "smoke"', 'data_tier = "toy"')
    elif second == "exploratory-toy":  # a registered exploratory cell above badge_min_tier
        tier = "toy"
    extra = (
        '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "root"\nknob_setting = { k = 1 }\n'
        f'axis_value = {{ len = 8 }}\ndata_tier = "{tier}"\npairing = "live"\n'
        f'pooling_rule = "per_input"\ncorpus_sha256 = "{csha2}"\n'
    )
    flag = "exploratory = true\n"
    raw = raw.replace(
        "[environment]",
        extra + (flag if second.startswith("exploratory") else "") + "\n[environment]",
    )
    if second == "waived":
        cid = compute_cell_id("root", "u1", {"k": 1}, {"len": 8}, tier, "live")
        raw = raw.replace(
            "[environment]",
            f'[[waiver]]\ncell_selector = "cell:{cid}"\nreason_code = "out_of_scope"\n'
            'reason_text = "not needed"\njudgement_id = "jdg_a100000000000001"\n\n[environment]',
        )
    decl = repo / "uncounted.parity.bth.toml"
    decl.write_text(raw, encoding="utf-8")
    declare_parity_record(decl, parity_store=store)
    cell_specs = (
        (4, first_tier, False, _calls.CORPUS, csha),
        (8, tier, True, other, csha2),
    )
    # "flagged-later" runs everything, adds the flag, and runs everything again.
    for attempt, length, cell_tier, gaps, corpus, list_sha in (
        (a, *spec)
        for a in range(2 if second in ("flagged-later", "superseded") else 1)
        for spec in cell_specs
        if second != "superseded" or a == 0 or spec[0] == 8
    ):
        if second == "superseded":
            gaps = attempt == 1
        elif attempt == 1 and length == 4:
            raw = raw.replace("\n[environment]", flag + "\n[environment]")
            decl.write_text(raw, encoding="utf-8")
            set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=7))  # after the first results
            declare_parity_record(decl, parity_store=store)
        per_input, calls = {}, []
        for i, sha in enumerate(corpus):
            labels = np.array([i, i + 1], dtype=np.int64)
            ok = {"accepted": True, "arrays": {"y": labels}}
            ours, ref = matching_both_sides({"y": labels}, {"y": labels})
            ours, ref = {**ours, "input_sha256": sha}, {**ref, "input_sha256": sha}
            entry = {"ours": ok, "reference": ok}
            if gaps and i < refused:
                entry["ours"] = {"accepted": False, "crashed": False, "reason": "ValueError"}
                ours = {
                    **_calls._raised_call("ours"),
                    "input_sha256": sha,
                    "exception": "ValueError",
                }
            if gaps and i >= len(corpus) - omit:
                continue
            per_input[sha] = entry
            calls += [ours, ref]
        run_id = f"r-{length}-{attempt}"
        write_run(
            _wp44._make_run(
                decl,
                run_id,
                project_slug="repo",
                timestamp=LEDGER_CLOCK + timedelta(minutes=5 + 5 * attempt),
            ),
            cat,
        )
        write_cell_evidence(
            store=store,
            record_id="uncounted-v1",
            cell_id=compute_cell_id("root", "u1", {"k": 1}, {"len": length}, cell_tier, "live"),
            run_id=run_id,
            per_input=per_input,
            corpus_sha256=list_sha,
            input_sha256={"ours": corpus, "reference": corpus},
            compared_calls=calls,
        )
    if second == "superseded":
        compact(cat)
        add_supersession_edge(
            "run", "r-8-0", "run", "r-8-1", "wrong build", catalog_dir=cat, workspace_root=repo
        )
    seed_passing_nc(store, cat, "uncounted-v1", "u1", project_slug="repo")
    graded = grade_parity_record(
        decl, parity_store=store, catalog_dir=cat, track_run=False, as_of=_as_of()
    )
    return graded if keep else graded.result


@pytest.mark.parametrize("gap", ["omit", "refused"])
@pytest.mark.parametrize("second", ["exploratory", "below-tier", "flagged-later"])
def test_only_counted_cells_reach_the_headline(tmp_path: Path, second: str, gap: str) -> None:
    result = _two_per_input_cells(tmp_path, second=second, **{gap: 2})
    cells = {c["axis_value"]["len"]: c for c in result["cells"]}
    assert cells[4]["verdict"] == "pass", cells[4]
    assert sum(c["required"] for c in result["clauses"]) == (2 if second == "flagged-later" else 1)
    counted = {
        "omit": "PASSES (PARTIAL: 2 inputs not run)",
        "refused": "PASSES (2 inputs refused by the port)",
    }[gap]
    head = counted if second == "flagged-later" else "PASSES"
    assert record_headline(result) == head, result["clauses"]
    jsonschema.validate(instance=result, schema=load_schema("parity_result.v1.json"))
    # A result of 0.24.0 marks no cell: the counted set is read back from the clauses' totals.
    for cell in result["cells"]:
        cell.pop("counted", None)
    assert record_headline(result) == head


def test_a_claim_bound_to_a_partial_record_does_not_conclude_as_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = (
        '[[cell_plan]]\nuse_id = "score-main"\ncomponent_id = "model"\n'
        'knob_setting = "default"\naxis_value = 2\ndata_tier = "toy"\npairing = "fixture"\n'
        'pooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
    )
    plan = tomllib.loads(_wp44.render_test_declaration("probe-v1"))["cell_plan"][0]
    second = (
        second.replace('"score-main"', f'"{plan["use_id"]}"')
        .replace('"model"', f'"{plan["component_id"]}"')
        .replace('"f32-owner"', f'"{plan["tolerance_id"]}"')
    )
    fx = _wp51._setup_parity_workspace(tmp_path, extra_toml=second)
    result = fx["graded"].result
    assert sorted(c["verdict"] for c in result["cells"]) == ["not_run", "pass"], result["cells"]
    monkeypatch.setenv("BTH_PARITY_STORE", str(fx["store"]))
    db, cid, claim_path = _wp51._create_claim_campaign(
        fx["repo"],
        fx["cat"],
        claim_text=_wp51._make_claim_text(parity_line=f'parity_record = "{fx["record_ref"]}"'),
    )
    try:
        check = parity_confound_check(claim_path, db, campaign_id=cid, parity_store=fx["store"])
        assert check["confounds"][0]["status"] == "uncontrolled", check
        conclude_campaign(
            db, cid, "pass", "partial record", workspace_root=fx["repo"], catalog_dir=fx["cat"]
        )
        row = db.execute("SELECT outcome_label FROM campaigns WHERE id = ?", [cid]).fetchone()
        assert row is not None and row[0] == "confounded", row
    finally:
        db.close()


def test_a_waived_cell_is_not_something_that_never_ran(tmp_path: Path) -> None:
    result = _two_per_input_cells(tmp_path, second="waived", omit=2)
    assert sorted(c["verdict"] for c in result["cells"]) == ["pass", "waived"], result["cells"]
    assert record_headline(result) == "PASSES"


def test_inputs_are_counted_over_the_runs_still_standing(tmp_path: Path) -> None:
    """A later run that missed two inputs supersedes a complete one: the two are not run."""
    result = _two_per_input_cells(tmp_path, second="superseded", omit=2)
    assert [c.get("superseded_run_ids") for c in result["cells"]].count(["r-8-0"]) == 1, result
    assert record_headline(result) == "PASSES (PARTIAL: 2 inputs not run)"


def test_refusals_in_a_declared_deviation_cell_are_named(tmp_path: Path) -> None:
    result = _calls._refusal_record(tmp_path, register="before")["graded"].result
    assert sorted(c["verdict"] for c in result["cells"]) == ["declared_deviation", "pass"]
    head = "PASSES EXCEPT DECLARED DEVIATIONS (1)"  # the deviation is the refusal
    # The totals the counted set of an old result is read from.
    keys = ("required", "deviations", "waived", "not_covered")
    assert all(k in c for c in result["clauses"] for k in keys), result["clauses"]
    assert sum(c[k] for c in result["clauses"] for k in keys) == len(result["cells"])
    assert record_headline(result) == head
    assert not is_partial(result)
    for cell in result["cells"]:
        cell.pop("counted", None)
    assert result["headline_counts"]["counted_cells"] == [c["cell_id"] for c in result["cells"]]


@pytest.mark.parametrize("old_middle", [False, True], ids=["new", "over-an-old-link"])
def test_an_exported_chain_verifies_in_another_store(tmp_path: Path, old_middle: bool) -> None:
    ws = _two_cell_record(tmp_path)
    middle = _chain_link(ws, "link-0", "headline-v1", ws["graded"], 1)
    if old_middle:
        middle = _as_0_24_0(middle)
    top = _chain_link(ws, "link-1", "link-0", middle, 3)
    path, report = build_parity_report(
        top.result_path, parity_store=ws["store"], catalog_dir=ws["cat"]
    )
    tar = tmp_path / "top.parity.tar"
    export_portable_record(
        path,
        tar,
        result_path=top.result_path,
        decl_path=ws["repo"] / "link-1.parity.bth.toml",
        parity_store=ws["store"],
        catalog_dir=ws["cat"],
    )
    done = import_portable_record(tar, parity_store=tmp_path / "other", out_dir=tmp_path / "out")
    assert done["result_verified"] is True, done
    assert report["headline"] == "PASSES (PARTIAL: 1 not run in base headline-v1)"


@pytest.mark.usefixtures("bathos_0240")
def test_no_surface_calls_a_complete_old_chain_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """0.24.0 chained record, base with nothing but a not-covered cell, base in the store."""
    ws = _not_covered_record(tmp_path)
    ws.setdefault("pstore", ParityStore(ws["store"]))
    old = _as_0_24_0(_chain_link(ws, "link-0", "headline-v1", ws["graded"], 1))
    _publish(ws, old)
    # History with a result only: it synthesizes the report.
    records = query_parity_history(parity_store=ws["store"], start_dir=ws["repo"])["records"]
    row = {r["record_id"]: r for r in records}["link-0"]
    assert row["headline"] == "PASSES", row
    path, report = build_parity_report(
        old.result_path, parity_store=ws["store"], catalog_dir=ws["cat"]
    )
    info = verify_parity_report(path, parity_store=ws["store"], catalog_dir=ws["cat"])
    assert info["verified"], info
    decl = ws["repo"] / "link-0.parity.bth.toml"
    for flags in ([], ["--json"]):
        try:
            app([
                "parity", "grade", str(decl), "--parity-store", str(ws["store"]),
                "--catalog-dir", str(ws["cat"]), "--out", str(old.result_path), "--verify",
                "--no-track", *flags,
            ])
        except SystemExit as done:
            assert done.code == 0, capsys.readouterr()
    texts = [
        json.dumps(row),
        *display_badge(report),
        render_report_markdown(report),
        render_report_html(report),
        json.dumps(diff_parity_report_files(path, path)),
        _overall_text(report),
        capsys.readouterr().out,
    ]
    for text in texts:
        assert "coverage unknown" not in text, text[:600]


def _amended_corpus(
    tmp_path: Path, *, first_omit: int = 0, second_omit: int = 0, kind: str = "omit"
) -> tuple[Any, Path, Path]:
    """One per-input cell run on 40 inputs, then amended to the first 38 of them and run again.

    *kind* ``refused``: the port refused the two inputs the amendment drops. ``removed-cell``: the
    amendment drops no input but a second cell, which missed two.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _calls._wp59._init_git_repo(repo)
    store, cat = tmp_path / "store", tmp_path / "cat"
    init_catalog(cat)
    decl = repo / "dual.parity.bth.toml"
    other = sorted(hashlib.sha256(f"other-{i}".encode()).hexdigest() for i in range(40))
    removed = kind == "removed-cell"
    graded = None
    for attempt, corpus, omit in (
        (0, _calls.CORPUS, first_omit),
        (1, _calls.CORPUS if removed else _calls.CORPUS[:38], second_omit),
    ):
        csha = store_corpus_list(ParityStore(store), corpus)
        raw = _calls._wp59._base_decl_toml(
            record_id="dual-v1", parity_kind="behavioural", pooling_rule="per_input",
            corpus_sha256=csha, rejects_with=["ValueError"],
        ).replace("threshold = 1.0", 'threshold = 0.8\nmin_n = 30\nmultiplicity = "none"')
        cells = [(4, corpus, csha, omit)]
        if removed and not attempt:
            csha2 = store_corpus_list(ParityStore(store), other)
            extra = (
                '[[cell_plan]]\nuse_id = "u1"\ncomponent_id = "root"\nknob_setting = { k = 1 }\n'
                'axis_value = { len = 8 }\ndata_tier = "smoke"\npairing = "live"\n'
                f'pooling_rule = "per_input"\ncorpus_sha256 = "{csha2}"\n'
            )
            raw = raw.replace("[environment]", extra + "\n[environment]")
            cells.append((8, other, csha2, 2))
        decl.write_text(raw, encoding="utf-8")
        set_ledger_clock(LEDGER_CLOCK + timedelta(minutes=10 * attempt))
        declare_parity_record(decl, parity_store=store)
        for length, inputs, list_sha, gaps in cells:
            per_input, calls = {}, []
            for i, sha in enumerate(inputs[: len(inputs) - gaps]):
                labels = np.array([i, i + 1], dtype=np.int64)
                ok = {"accepted": True, "arrays": {"y": labels}}
                ours, ref = matching_both_sides({"y": labels}, {"y": labels})
                ours, ref = {**ours, "input_sha256": sha}, {**ref, "input_sha256": sha}
                per_input[sha] = {"ours": ok, "reference": ok}
                if kind == "refused" and i >= 38:
                    per_input[sha]["ours"] = {
                        "accepted": False, "crashed": False, "reason": "ValueError"
                    }
                    ours = {
                        **_calls._raised_call("ours"),
                        "input_sha256": sha,
                        "exception": "ValueError",
                    }
                calls += [ours, ref]
            run_id = f"r-{length}-{attempt}"
            write_run(
                _wp44._make_run(
                    decl, run_id, project_slug="repo",
                    timestamp=LEDGER_CLOCK + timedelta(minutes=10 * attempt + 5),
                ),
                cat,
            )
            write_cell_evidence(
                store=store, record_id="dual-v1",
                cell_id=compute_cell_id("root", "u1", {"k": 1}, {"len": length}, "smoke", "live"),
                run_id=run_id, per_input=per_input, corpus_sha256=list_sha,
                input_sha256={"ours": inputs, "reference": inputs}, compared_calls=calls,
            )
        if not attempt:
            seed_passing_nc(store, cat, "dual-v1", "u1", project_slug="repo")
        graded = grade_parity_record(
            decl, parity_store=store, catalog_dir=cat, track_run=False, as_of=_as_of()
        )
    return graded, store, cat


def _segments(text: str) -> tuple[str, str]:
    now, _, registered = text.partition("as registered:")
    assert registered, text
    return now, registered


@pytest.mark.parametrize(
    ("args", "was", "is_"),
    [
        ({"first_omit": 2}, "PARTIAL: 2 inputs not run", ""),
        ({"second_omit": 2}, "", "PARTIAL: 2 inputs not run"),
        ({"kind": "refused"}, "2 inputs refused by the port", ""),
        ({"kind": "removed-cell"}, "PARTIAL: 2 inputs not run", ""),
    ],
    ids=["was-missed", "is-missed", "was-refused", "removed-cell"],
)
def test_each_side_of_a_dual_display_counts_its_own_gaps(
    tmp_path: Path, args: dict[str, Any], was: str, is_: str
) -> None:
    graded, store, cat = _amended_corpus(tmp_path, **args)
    path, report = build_parity_report(graded.result_path, parity_store=store, catalog_dir=cat)
    for badge in (report["badge"]["t0"], report["badge"]["t1"]):
        now, registered = _segments(badge)
        for text, expected in ((now, is_), (registered, was)):
            if expected:
                assert expected in text, badge
            else:
                assert "PARTIAL" not in text and "refused" not in text, badge
        assert "unknown" not in badge
    info = verify_parity_report(path, parity_store=store, catalog_dir=cat)
    assert info["verified"] and info["result_verified"], info


@pytest.mark.parametrize("shape", ["0.24.0", "without-counts"])
@pytest.mark.usefixtures("bathos_0240")
def test_an_old_dual_display_says_its_coverage_is_unknown(tmp_path: Path, shape: str) -> None:
    graded, store, cat = _amended_corpus(tmp_path, first_omit=2)
    if shape == "0.24.0":
        old = _as_0_24_0(graded)
    else:  # graded by this version before it stored the counts: marks, and no counts
        result = json.loads(graded.result_path.read_text(encoding="utf-8"))
        del result["headline_counts"], result["dual_display_result"]["headline_counts"]
        graded.result_path.write_bytes(serialize_result(result))
        old = graded
    path, report = build_parity_report(
        old.result_path, parity_store=store, catalog_dir=cat, pinned_headline=False
    )
    now, registered = _segments(display_badge(report)[0])
    assert "(coverage unknown: regrade)" in registered, registered
    assert "unknown" not in now and "PARTIAL" not in now, now
    assert not is_partial(report)
    if shape == "without-counts":  # a result of 0.24.0 is refused on its implementation revision
        info = verify_parity_report(path, parity_store=store, catalog_dir=cat)
        assert info["verified"] and info["result_verified"], info
        path, report = build_parity_report(  # as this version builds it: the text is pinned
            old.result_path, parity_store=store, catalog_dir=cat
        )
        assert "coverage unknown: regrade" in _segments(report["badge"]["t0"])[1]
        assert verify_parity_report(path, parity_store=store, catalog_dir=cat)["verified"]


def test_a_base_that_reads_two_ways_is_unknown_not_guessed() -> None:
    cell = {"data_tier": "smoke", "verdict": "pass", "cell_id": "a"}
    other = {**cell, "cell_id": "b", "data_tier": "toy",
             "exploratory": True, "per_input_results": {"sha": {"status": "missing"}}}
    axes = {"result": {"value": "PASSES"}, "coverage": {"value": "full"},
            "assurance": {"value": "gated"}, "freshness": {"value": "current"},
            "registration": {"value": "prospective", "has_registered_declaration": True}}
    base = {"record_id": "base-v1", "cells": [cell, other],
            "clauses": [{"required": 1, "axes": axes}]}
    assert record_headline(base) == "PASSES (coverage unknown: regrade)"
    assert is_partial(base) and partial_reason(base) == "has unknown coverage"
    above = {"chained_base": extract_chained_base_axes(base), "clauses": base["clauses"]}
    assert record_headline(above) == "PASSES (base base-v1 coverage unknown: regrade)"
    assert partial_reason(above) == "has unknown base coverage"
    # A link that is partly unknown and partly known to be short is partial.
    mixed = {"chained_base": {"not_run": 0, "gaps": [{"unknown": True, "not_run": 1}]}}
    assert partial_reason(mixed) == "is partial"


@pytest.mark.usefixtures("bathos_0240")
def test_an_old_complete_record_with_a_bigger_exploratory_cell_reads_complete(
    tmp_path: Path,
) -> None:
    graded = _two_per_input_cells(tmp_path, second="exploratory-toy", omit=2, keep=True)
    assert record_headline(graded.result) == "PASSES"
    old = _as_0_24_0(graded)
    store, cat = tmp_path / "store", tmp_path / "cat"
    path, report = build_parity_report(
        old.result_path, parity_store=store, catalog_dir=cat, pinned_headline=False
    )
    assert record_headline(report) == "PASSES", report["cells"]
    shown = show_parity_report(
        path, parity_store=store, catalog_dir=cat, layer="all", project_root=tmp_path
    )
    assert "PARTIAL" not in shown["l0"]["overall_verdict"] + shown["hashes"]["t0"], shown["l0"]
    assert record_headline(with_base_gaps(old.result, store)) == "PASSES"
    # With nothing to say which tiers were counted, the two readings differ: not a guess.
    assert record_headline(old.result) == "PASSES (coverage unknown: regrade)"


def test_a_verify_mismatch_names_the_stages_and_the_base_that_moved() -> None:
    stored = {"gates": [{"code": "G03", "stage": "shadow"}], "grade_inputs": {}}
    assert _named_differences(stored, stored, lambda: "unused") == []
    now = {
        "gates": [{"code": "G03", "stage": "advisory"}],
        "grade_inputs": {"chained_base": {"not_run": 1}},
    }
    stages, base = _named_differences(now, stored, lambda: "/some/mode_state")
    assert stages == "gate stages differ (G03 shadow stored, advisory now), read from /some/mode_state"
    assert "chained base changed" in base and "regrade" in base


def test_reexecution_recounts_the_cells_whose_verdict_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cell = {"cell_id": "a", "verdict": "pass", "port_refused_inputs": ["x"]}
    monkeypatch.setattr(grader_checks, "_active_cell_manifests", lambda *_a: [{"run_id": "r"}])
    monkeypatch.setattr(grader_checks, "_run_subprocess_for_evidence", lambda **_kw: [])
    monkeypatch.setattr(grader_checks, "compute_axes_and_clauses", lambda **_kw: ([], [], {}))
    payload, matched = grader_checks.run_reexecution(
        declaration={"parity": {"record_id": "r-v1"}},
        decl_path=tmp_path / "d.toml",
        replayed_payload={"cells": [cell], "headline_counts": headline_counts([cell])},
        manifests_by_cell={},
        runs_by_id={"r": SimpleNamespace()},
        active_g_codes=(),
        gate_stages={},
        baseline_sha=None,
        decl_sha="s",
        has_registered_declaration=False,
        knobs_uncovered=None,
        knobs_non_excluded=None,
        knobs_covered=None,
        knobs_excluded=None,
        knobs_extension=None,
        refused_waivers=(),
        force_amended=False,
        chained_base=None,
    )
    assert not matched and payload["cells"][0]["verdict"] == "inconclusive"
    # A cell that no longer passes tolerates no refusal.
    assert payload["headline_counts"]["port_refusals"] == 0
