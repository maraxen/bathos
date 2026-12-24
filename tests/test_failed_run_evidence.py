"""A failed run is never scored as a pass and never supports a claim.

Owner decisions for 0.24.1: this holds for new runs and runs stored before the rule, in both storage
modes, for imported e-values, and when a post-mortem ``verdict_override`` relabels the run ``pass``.
Every run here comes from a real ``bth run`` in a real git repository.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from bathos.query import list_runs

SIDECAR = """[experiment]
hypothesis = "x is large"

[outcomes.confirmed]
condition = "x > 1"
decision = "go"
reasoning = "r"

[outcomes.partial]
condition = "x <= 1"
decision = "stop"
reasoning = "r"
is_residual = true

[popper]
null_pass_rate = 0.1
alt_pass_rate = 0.8
stopping_threshold = 20.0

[popper.continuous]
metric = "x"
null_mean = 0.0
alt_mean = 3.0
std = 1.0

[result_schema]
x = "float"
"""

CLAIM = """[claim]
headline = "Test claim with parity baseline"
kill_condition = "Outcome != expected"
regime = "standard"

[[hypotheses]]
id = "H_primary"
label = "Primary hypothesis"

[[hypotheses]]
id = "H_null"
label = "Null hypothesis"

[[assumptions]]
id = "A1"
label = "Test assumption"

[[confounds]]
id = "C_parity"
label = "Literature parity confound"
[confounds.reference_parity]
reference_paper = "Example 2026"
reference_metric = "x"
reference_value = 1.0
equivalence_bound = 0.05
parity_run_id = "@RUN@"

[[claim.discriminability]]
hypothesis_a = "H_primary"
hypothesis_b = "H_null"
planned_run_label = "main"
predicted_outcome = "discriminates"

[claim.union_gate]
[[claim.union_gate.clauses]]
id = "C_main"
description = "Main clause"
hypothesis_ids = ["H_primary", "H_null"]
"""


class Project:
    def __init__(self, root: Path, catalog: Path, env: dict[str, str]) -> None:
        self.root, self.catalog, self.env = root, catalog, env

    def bth(self, *args: str, ok: bool = True) -> str:
        proc = subprocess.run(
            [sys.executable, "-m", "bathos.cli_cyclopts", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
        )
        out = proc.stdout + proc.stderr
        assert (proc.returncode == 0) is ok, f"bth {' '.join(args)}: rc={proc.returncode}\n{out}"
        return out

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def run(
        self,
        name: str,
        *,
        exit_code: int,
        x: float = 3.0,
        parity: bool = False,
        discriminates: bool = False,
        check: str = "",
        label: str = "confirmed",
    ):
        """One real ``bth run`` of a new experiment script; return its catalog record."""
        results: dict = {"x": x}
        if parity:
            results["metadata"] = {"parity_run_type": "literature_parity"}
        script = self.root / "scripts" / "experiments" / f"{name}.py"
        script.write_text(
            "import json, os, sys\n"
            "with open(os.environ['BTH_RESULTS_PATH'], 'w') as fh:\n"
            f"    json.dump({results!r}, fh)\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        sidecar = SIDECAR
        if discriminates:
            sidecar = sidecar.replace(
                "[experiment]\n", '[experiment]\nclaim_discriminates = ["H_primary", "H_null"]\n'
            )
        if check:
            sidecar = sidecar.replace(
                'decision = "go"\n', f'decision = "go"\nadversarial_check = "{check}"\n'
            )
        sidecar = sidecar.replace("[outcomes.confirmed]", f"[outcomes.{label}]")
        script.with_suffix(".bth.toml").write_text(sidecar, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "--no-verify", "-qm", name)
        before = {r.id for r in self.runs()}
        self.bth(
            "run", "--", sys.executable, f"scripts/experiments/{name}.py", ok=exit_code == 0
        )
        # once a warm database exists, reads only see the run after compaction
        self.bth("compact")
        (run,) = [r for r in self.runs() if r.id not in before]
        return run

    def runs(self):
        return list_runs(self.catalog, limit=100)

    def campaign(self, name: str, mode: str) -> str:
        self.bth("campaign", "create", "--name", name, "--mode", mode)
        out = self.bth("campaign", "ls")
        from bathos.campaigns import read_cool_campaigns

        matches = [c.id for c in read_cool_campaigns(self.catalog) if c.name == name]
        if matches:
            return matches[0]
        db = self.db()
        try:
            row = db.execute("SELECT id FROM campaigns WHERE name = ?", [name]).fetchone()
        finally:
            db.close()
        assert row, out
        return row[0]

    def db(self):
        """A read connection to whichever database this storage mode keeps."""
        from bathos.index import connect_read

        return connect_read(self.catalog, read_only=True)

    def writable_db(self):
        path = self.catalog / "index.db"
        return duckdb.connect(str(path if path.exists() else self.catalog / "bathos.db"))

    def override_to_pass(self, run_id: str) -> None:
        self.bth("postmortem", "scaffold", "--run-id", run_id)
        (path,) = self.root.rglob(f"*{run_id}*.bth.postmortem.toml")
        text = path.read_text(encoding="utf-8")
        for old, new in (
            ('verdict_override = "none"', 'verdict_override = "pass"'),
            # compact ignores drafts
            ('status = "draft"', 'status = "final"'),
        ):
            assert old in text, old
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
        # in log mode this is the step that records the override
        self.bth("postmortem", "validate", str(path))


@pytest.fixture(params=["legacy", "log"])
def project(request, tmp_path, monkeypatch) -> Project:
    root = tmp_path / "proj"
    (root / "scripts" / "experiments").mkdir(parents=True)
    catalog = tmp_path / "catalog"
    monkeypatch.setenv("BTH_CATALOG_DIR", str(catalog))
    if request.param == "log":
        monkeypatch.setenv("BTH_LOG_MODE", "1")
    else:
        monkeypatch.delenv("BTH_LOG_MODE", raising=False)
    (root / ".bth.toml").write_text('[project]\nslug = "proj"\nroot = "."\n', encoding="utf-8")
    proj = Project(root, catalog, dict(os.environ))
    proj.git("init", "-q")
    proj.git("config", "user.email", "t@example.com")
    proj.git("config", "user.name", "Test")
    return proj


def _sequential_evalue(proj: Project, run_id: str) -> float:
    cid = proj.campaign("seq", "sequential")
    proj.bth("campaign", "add", "--run-id", run_id, "--campaign-id", cid)
    proj.bth("compact")
    from bathos.campaigns import review_campaign

    db = proj.db()
    try:
        review = review_campaign(db, cid, catalog_dir=proj.catalog)
    finally:
        db.close()
    (script,) = review["popper"]["scripts"]
    return script["evalue_product"]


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


def _claim_campaign(proj: Project, run_id: str, *, bound: bool) -> tuple[str, Path]:
    cid = proj.campaign("conf", "confirmation")
    claim = proj.root / "c.claim.toml"
    claim.write_text(CLAIM.replace("@RUN@", run_id if bound else ""), encoding="utf-8")
    proj.bth("claim", "register", "c.claim.toml", cid, "--workspace-root", str(proj.root))
    return cid, claim


def _attest(proj: Project, cid: str, run_id: str, *, ok: bool) -> str:
    proj.bth("compact")
    return proj.bth(
        "campaign",
        "attest-parity",
        "--campaign-id",
        cid,
        "--parity-run-id",
        run_id,
        "--workspace-root",
        str(proj.root),
        ok=ok,
    )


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
    from bathos.obligations import list_obligations

    for trigger in ("OUTCOME_FAILED", "ADVERSARIAL_CHECK_FIRED"):
        monkeypatch.setenv(f"BTH_OBLIGATION_{trigger}", "1")
    project.env = dict(os.environ)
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
