"""What reads a run back refuses a failed one: gates, claims, citations and locks.
"""

# ruff: noqa: F811 - `project` is an imported fixture, requested by parameter name
from __future__ import annotations

import json
import re

import duckdb
import pytest

from bathos.claim import _is_run_failure_verdict
from bathos.obligations import list_obligations
from bathos.sidecar import parse_sidecar
from tests._failed_run_project import (
    _claim_campaign,
    project,  # noqa: F401 - a fixture, requested by parameter name
)


@pytest.mark.parametrize("override", [False, True], ids=["failed", "overridden-to-pass"])
def test_conclude_says_why_a_failed_run_is_not_counted(project, override) -> None:
    cid, _ = _claim_campaign(project, "", bound=False)
    run = project.run("main", exit_code=3, discriminates=True)
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    if override:
        project.override_to_pass(run.id)
    project.bth("compact")
    out = project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "success",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )
    flat = re.sub(r"\s+", " ", out)
    assert f"run {run.id[:8]} is not counted: it did not complete" in flat
    assert ("verdict_override='pass'" in flat) is override
    (report,) = project.catalog.glob(f"sidecars/{cid}/claim_coverage_*.json")
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["uncovered_clauses"] == ["C_main"]
    assert [item["run_id"] for item in payload["not_counted_runs"]] == [run.id]


@pytest.mark.parametrize("how", ["old-stored-pass", "overridden-to-pass", "completed"])
def test_requires_pass_stem_needs_a_completed_run(project, how) -> None:
    from bathos.prereg import check_reproduction_prerequisite

    run = project.run("first", exit_code=0 if how == "completed" else 3)
    if how == "overridden-to-pass":
        project.override_to_pass(run.id)
    elif how == "old-stored-pass":
        # Stored before failed runs were relabelled: failed, yet labelled pass.
        from bathos.catalog import write_run

        run.outcome = "pass"
        write_run(run, project.catalog)
    else:
        from bathos.catalog import write_run

        run.outcome = "pass"
        write_run(run, project.catalog)
    project.bth("compact")
    assert check_reproduction_prerequisite("first", project.catalog) is (how == "completed")


@pytest.mark.parametrize("label", ["confirmed", "partial"])
def test_closing_refuses_a_failed_run_with_a_pass_label(project, label) -> None:
    from bathos.closing import _failed_run_refusal

    run = project.run("crash", exit_code=3)
    run.outcome = label
    assert "did not complete" in _failed_run_refusal(run)
    run.outcome = "fail"
    assert _failed_run_refusal(run) is None
    run.postmortem_verdict_override = "fail"
    assert _failed_run_refusal(run) is not None


@pytest.mark.parametrize("exit_code", [0, 3], ids=["completed", "crashed"])
def test_reminders_of_a_custom_pass_label_are_as_before(project, monkeypatch, exit_code) -> None:
    """A crash no longer keeps the label ``confirmed``; its reminders must not change with it."""
    for trigger in ("OUTCOME_FAILED", "ADVERSARIAL_CHECK_FIRED"):
        monkeypatch.setenv(f"BTH_OBLIGATION_{trigger}", "1")
    run = project.run("adv", exit_code=exit_code, check="x > 100")
    opened = {o.trigger: o.detail for o in list_obligations(project.root, run.id)}
    assert set(opened) == {"adversarial_check_fired"}
    assert opened["adversarial_check_fired"].startswith("outcome='confirmed' but")
    assert run.adversarial_check_result == "fired"


@pytest.mark.parametrize(
    ("status", "exit_code", "failed"),
    [
        ("completed", 0, False),
        ("completed", None, False),
        # -1 is the "not recorded" default, as on imported runs
        ("completed", -1, False),
        ("completed", 3, True),
        ("failed", 0, True),
        ("", 0, False),
        ("", 3, True),
    ],
)
def test_run_failed_reason_and_its_sql_agree(status, exit_code, failed) -> None:
    from bathos.schema import capped_evalue_sql, run_failed_reason

    assert (run_failed_reason(status, exit_code) is not None) is failed
    db = duckdb.connect(":memory:")
    try:
        db.execute("CREATE TABLE r (status VARCHAR, exit_code INTEGER)")
        db.execute("INSERT INTO r VALUES (?, ?)", [status, exit_code])
        (value,) = db.execute(f"SELECT {capped_evalue_sql(evalue='8.0')} FROM r").fetchone()
    finally:
        db.close()
    assert float(value) == (1.0 if failed else 8.0)


@pytest.mark.parametrize("exit_code", [1, 0], ids=["exit-1", "exit-0"])
def test_union_gate_reads_the_exit_code_of_a_completed_run(project, exit_code) -> None:
    """A record can say ``completed`` with a non-zero exit code, as an imported run can."""
    cid, _ = _claim_campaign(project, "", bound=False)
    run = project.run("main", exit_code=0, discriminates=True, stage="validation")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth("compact")
    db = project.writable_db()
    try:
        db.execute("UPDATE runs SET exit_code = ? WHERE id = ?", [exit_code, run.id])
    finally:
        db.close()
    out = project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "success",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )
    said = f"run {run.id[:8]} is not counted: it did not complete" in re.sub(r"\s+", " ", out)
    assert said is bool(exit_code)
    (report,) = project.catalog.glob(f"sidecars/{cid}/claim_coverage_*.json")
    uncovered = json.loads(report.read_text(encoding="utf-8"))["uncovered_clauses"]
    # exit 0 is the control: without it the refusal could be for some other reason
    assert uncovered == (["C_main"] if exit_code else [])


def test_cite_shows_a_failed_run_and_its_override(project) -> None:
    run = project.run("crash", exit_code=3)
    project.override_to_pass(run.id)
    project.bth("compact")
    # ``bth cite`` prints the tool's JSON reply; the citation itself is its ``citation`` field
    reply = json.loads(project.bth("cite", run.id, "--format", "markdown"))
    text = re.sub(r"\s+", " ", reply["citation"])
    assert "Status: failed (exit code 3)" in text
    assert "verdict_override='pass'" in text and "did not complete" in text
    inner = json.loads(json.loads(project.bth("cite", run.id, "--format", "json"))["citation"])
    assert (inner["status"], inner["exit_code"]) == ("failed", 3)
    assert inner["postmortem_verdict_override"] == "pass"
    assert "did not complete" in inner["failed_reason"]


def test_a_failed_run_does_not_lock_the_stopping_threshold(project) -> None:
    run = project.run("crash", exit_code=3)
    project.override_to_pass(run.id)
    project.bth("compact")
    cid = project.campaign("seq", "sequential")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth("compact")
    db = project.db()
    try:
        (threshold,) = db.execute(
            "SELECT stopping_threshold FROM campaigns WHERE id = ?", [cid]
        ).fetchone()
    finally:
        db.close()
    assert threshold is None


@pytest.mark.parametrize(("exit_code", "refused"), [(1, True), (0, False)], ids=["exit-1", "exit-0"])
def test_premise_sensitivity_check_reads_the_exit_code(tmp_path, exit_code, refused) -> None:
    from types import SimpleNamespace

    from bathos.catalog import write_run
    from bathos.premises import _validate_sensitivity_run
    from bathos.schema import Run

    control = Run(
        project_slug="p", command="c", argv=["c"], git_hash="a", git_branch="main",
        git_dirty=False, status="completed", exit_code=exit_code, outcome="pass",
    )  # fmt: skip
    write_run(control, tmp_path)
    premise = SimpleNamespace(id="P1", sensitivity_check=control.id, effective_status="checked")
    failure = _validate_sensitivity_run(
        "other", "p", premise, db=None, catalog_dir=tmp_path, workspace_root=None,
        visited_sens_runs=frozenset(),
    )
    if refused:
        assert failure is not None and "did not complete" in failure.reason
    else:
        assert failure is None or "did not complete" not in failure.reason


@pytest.mark.parametrize("by", ["reference", "stem"])
@pytest.mark.parametrize("exit_code", [1, 0], ids=["exit-1", "exit-0"])
def test_protocol_baseline_is_not_taken_from_a_failed_run(tmp_path, by, exit_code) -> None:
    from types import SimpleNamespace

    from bathos.catalog import write_run
    from bathos.compact import compact
    from bathos.protocol_parity import _resolve_baseline_run
    from bathos.schema import Run

    base = Run(
        project_slug="p", command="python scripts/experiments/baseline.py",
        argv=["python", "scripts/experiments/baseline.py"], git_hash="a", git_branch="main",
        git_dirty=False, status="completed", exit_code=exit_code, outcome="pass",
    )  # fmt: skip
    write_run(base, tmp_path)
    compact(tmp_path)
    reproduction = SimpleNamespace(reproduces_run="", requires_pass_stem="baseline")
    sidecar = SimpleNamespace(
        baseline_ref=base.id if by == "reference" else "",
        ratchet=None,
        reproduction=None if by == "reference" else reproduction,
    )
    found = _resolve_baseline_run(sidecar, tmp_path, project_slug="p")
    assert (found is None) is bool(exit_code)


def _claim_without_parity(project) -> tuple:
    """A registered claim without the parity confound, which downgrades a campaign by itself."""
    cid, claim = _claim_campaign(project, "", bound=False)
    text = claim.read_text(encoding="utf-8")
    head, rest = text.split("[[confounds]]", 1)
    claim.write_text(head + rest[rest.index("[[claim.discriminability]]") :], encoding="utf-8")
    project.bth(
        "claim", "register", "c.claim.toml", cid, "--workspace-root", str(project.root), "--force"
    )
    return cid, claim


def _conclude(project, cid: str) -> str:
    return project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "success",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )


# the outcomes of the example sidecar in the project guide: no branch is marked residual
GUIDE_SIDECAR = """[experiment]
hypothesis = "NVT with dt=0.5fs maintains 5K temperature stability over 50ps"

[outcomes.pass]
condition = "temp_std < 5"
decision = "proceed to NPT validation"

[outcomes.marginal]
condition = "temp_std >= 5 AND temp_std < 10"
decision = "tune Langevin gamma, re-run"

[outcomes.fail]
condition = "temp_std >= 10"
decision = "debug thermostat, open issue"

[result_schema]
temp_std = "float"
"""


def test_the_gate_reads_fail_in_the_guide_sidecar_as_a_failure(tmp_path) -> None:
    path = tmp_path / "nvt.bth.toml"
    path.write_text(GUIDE_SIDECAR, encoding="utf-8")
    sidecar = parse_sidecar(path)
    verdicts = {o: _is_run_failure_verdict(o, sidecar) for o in ("pass", "marginal", "fail")}
    assert verdicts == {"pass": False, "marginal": True, "fail": True}


@pytest.mark.parametrize(
    ("x", "fail_branch", "concluded"),
    [(0.0, "plain", "confounded"), (0.0, "residual", "confounded"), (3.0, "plain", "success")],
    ids=["fail-plain", "fail-residual", "pass"],
)
def test_a_finished_fail_run_contradicts_the_clause(project, x, fail_branch, concluded) -> None:
    """A finished run whose outcome is `fail` must not cover a clause, nor conclude a success."""
    cid, _ = _claim_without_parity(project)
    run = project.run(
        "main", exit_code=0, x=x, discriminates=True, stage="validation", fail_branch=fail_branch
    )
    assert run.status == "completed"
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    out = project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "success",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )
    assert f'"outcome_label": "{concluded}"' in out, out
    (report,) = project.catalog.glob(f"sidecars/{cid}/claim_coverage_*.json")
    coverage = json.loads(report.read_text(encoding="utf-8"))
    expected = ["C_main"] if concluded == "confounded" else []
    assert coverage["contradicted_clauses"] == expected
    assert coverage["uncovered_clauses"] == expected


@pytest.mark.parametrize(
    ("exit_code", "x", "override", "opens"),
    [
        (0, 0.0, "", True),  # finished with `fail`: the control, and the rule of debt 4342
        (3, 0.0, "", False),  # failed, stored `fail`
        (0, 3.0, "fail", False),  # finished, then overridden
        (3, 3.0, "fail", False),  # failed, then overridden
    ],
    ids=["finished", "failed", "overridden", "failed-overridden"],
)
def test_only_a_finished_run_opens_the_citation_reminder(
    project, exit_code, x, override, opens
) -> None:
    config = project.root / ".bth.toml"
    config.write_text(
        config.read_text(encoding="utf-8") + "[obligations]\ncitation_contradicted = true\n",
        encoding="utf-8",
    )
    cid, claim = _claim_campaign(project, "", bound=False)
    text = claim.read_text(encoding="utf-8")
    claim.write_text(
        text.replace('predicted_outcome = "discriminates"', 'predicted_outcome = "confirmed"'),
        encoding="utf-8",
    )
    project.bth(
        "claim", "register", "c.claim.toml", cid, "--workspace-root", str(project.root), "--force"
    )
    run = project.run(
        "main", exit_code=exit_code, x=x, stage="validation", fail_branch="plain", review_of="H_primary"
    )
    if override:
        project.override_to_pass(run.id, override)
        project.bth("compact")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "confounded",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )
    reminders = [
        o
        for o in list_obligations(project.root, entity_id=run.id, open_only=True)
        if o.trigger == "citation_contradicted"
    ]
    assert bool(reminders) is opens


def test_a_null_rejected_run_covers_the_clause(project) -> None:
    cid, _ = _claim_without_parity(project)
    run = project.run(
        "main", exit_code=0, discriminates=True, stage="validation", label="null_rejected"
    )
    assert run.outcome == "null_rejected"
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    assert '"outcome_label": "success"' in _conclude(project, cid)


def test_a_contradiction_names_the_run_and_the_override_and_the_remedy_works(project) -> None:
    cid, _ = _claim_without_parity(project)
    run = project.run(
        "main", exit_code=0, x=0.0, discriminates=True, stage="validation", fail_branch="plain"
    )
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.override_to_pass(run.id)
    project.bth("compact")
    out = re.sub(r"\s+", " ", _conclude(project, cid))
    assert f"contradicted by run {run.id[:8]}: outcome 'pass'" in out
    assert "post-mortem verdict_override='pass'" in out
    assert "set verdict_override to one of ['confirmed']" in out
    (report,) = project.catalog.glob(f"sidecars/{cid}/claim_coverage_*.json")
    (entry,) = json.loads(report.read_text(encoding="utf-8"))["contradicting_runs"]
    assert (entry["run_id"], entry["override"]) == (run.id, "pass")

    # what the message says to do
    (path,) = project.root.rglob(f"*{run.id}*.bth.postmortem.toml")
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace('verdict_override = "pass"', 'verdict_override = "confirmed"'),
        encoding="utf-8",
    )
    project.bth("postmortem", "validate", str(path))
    project.bth("compact")
    assert '"outcome_label": "success"' in _conclude(project, cid)


def test_compact_says_when_it_rewrites_stored_evalues(project) -> None:
    run = project.run("seq", exit_code=0)
    cid = project.campaign("seq", "sequential")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth("compact")
    db = project.writable_db()
    try:
        db.execute("UPDATE campaign_runs SET evalue = 123.0")
    finally:
        db.close()
    rebuild = ["--rebuild-index"] if (project.catalog / "index.db").exists() else []
    assert "rewrote 1 stored e-value" in project.bth("compact", *rebuild)
    assert "rewrote" not in project.bth("compact", *rebuild)

