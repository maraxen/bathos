"""A failed run is never scored as a pass and never supports a claim.

Owner decisions for 0.24.1: this holds for new runs and runs stored before the rule, in both storage
modes, for imported e-values, and when a post-mortem ``verdict_override`` relabels the run ``pass``.
Every run here comes from a real ``bth run`` in a real git repository.
"""

# ruff: noqa: F811 - `project` is an imported fixture, requested by parameter name
from __future__ import annotations

import re

import pytest

from tests._failed_run_project import (
    CLAIM,
    _attest,
    _claim_campaign,
    _sequential_evalue,
    project,  # noqa: F401 - a fixture, requested by parameter name
)


def test_completed_run_still_counts(project) -> None:
    run = project.run("ok", exit_code=0)
    assert run.status == "completed"
    assert _sequential_evalue(project, run.id) > 20


def test_crashed_run_never_scores_for_the_hypothesis(project) -> None:
    run = project.run("crash", exit_code=3)
    assert run.status == "failed"
    assert _sequential_evalue(project, run.id) <= 1.0


def test_override_to_pass_does_not_score(project) -> None:
    run = project.run("crash", exit_code=3)
    project.override_to_pass(run.id)
    project.bth("compact")
    (after,) = project.runs()
    assert (after.status, after.outcome) == ("failed", "pass")
    assert _sequential_evalue(project, run.id) <= 1.0


def test_completed_parity_run_is_attested(project) -> None:
    run = project.run("par", exit_code=0, x=0.5, parity=True)
    assert run.parity_run_type == "literature_parity" and run.outcome == "partial"
    cid, _ = _claim_campaign(project, run.id, bound=False)
    _attest(project, cid, run.id, ok=True)


def test_crashed_run_keeping_its_label_is_capped(project) -> None:
    """``marginal`` is not a pass-direction label, so the crash keeps it and only the cap applies."""
    run = project.run("crash", exit_code=3, label="marginal")
    assert (run.status, run.outcome) == ("failed", "marginal")
    assert _sequential_evalue(project, run.id) <= 1.0


@pytest.mark.parametrize("override", [False, True], ids=["failed", "overridden-to-pass"])
def test_failed_parity_run_is_refused_everywhere(project, override) -> None:
    # a confirmation campaign only takes runs made after it, so it comes first
    cid, claim = _claim_campaign(project, "", bound=False)
    run = project.run("par", exit_code=1, x=0.5, parity=True)
    assert run.status == "failed"
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    if override:
        project.override_to_pass(run.id)
        project.bth("compact")
    refused = _attest(project, cid, run.id, ok=False)
    assert "did not complete" in refused
    assert ("verdict_override='pass'" in refused) is override

    claim.write_text(CLAIM.replace("@RUN@", run.id), encoding="utf-8")
    project.bth(
        "claim", "register", "c.claim.toml", cid, "--workspace-root", str(project.root), "--force"
    )
    project.bth("compact")
    report = project.bth(
        "claim", "validate", "c.claim.toml", "--campaign-id", cid,
        "--workspace-root", str(project.root), ok=False,
    )
    flat = re.sub(r"\s+", " ", report)
    assert "did not complete" in flat
    assert ("verdict_override='pass'" in flat) is override

    out = project.bth(
        "campaign", "conclude", "--campaign-id", cid, "--outcome-label", "success",
        "--conclusion", "c", "--workspace-root", str(project.root),
    )
    flat = re.sub(r"\s+", " ", out)
    assert "is uncontrolled" in flat and "did not complete" in flat
    assert "downgraded to 'confounded'" in flat


@pytest.mark.parametrize("how", ["old-stored", "imported-evalue"])
def test_stored_evalue_of_a_failed_run_is_capped_when_read(project, how) -> None:
    """A value written before the rule, or carried by an imported run, is not trusted."""
    run = project.run("crash", exit_code=3)
    cid = project.campaign("seq", "sequential")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth("compact")
    from bathos.campaigns import review_campaign

    db = project.writable_db()
    try:
        db.execute("UPDATE campaign_runs SET evalue = 403.4 WHERE run_id = ?", [run.id])
        # as stored before failed runs were relabelled: an ``error`` label is left out of the
        # product altogether, which would pass whatever the cap does
        db.execute("UPDATE runs SET outcome = 'confirmed' WHERE id = ?", [run.id])
        if how == "imported-evalue":
            db.execute("UPDATE runs SET sidecar_path = '', sidecar_sha256 = '' WHERE id = ?", [run.id])
        review = review_campaign(db, cid, catalog_dir=project.catalog)
    finally:
        db.close()
    (script,) = review["popper"]["scripts"]
    assert script["evalue_product"] <= 1.0
    assert not script.get("threshold_met")
