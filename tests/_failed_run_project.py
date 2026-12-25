"""A real ``bth`` project for the failed-run tests (shared by two files to spread CI time)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import duckdb
import pytest

from bathos.cli_cyclopts import app
from bathos.query import list_runs
from tests._cyclopts_runner import CyclopticRunner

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
    def __init__(self, root: Path, catalog: Path) -> None:
        self.root, self.catalog = root, catalog

    def bth(self, *args: str, ok: bool = True) -> str:
        """The real ``bth`` command line, in this process: a new interpreter per call is too slow."""
        result = CyclopticRunner().invoke(app, list(args))
        out = result.output
        assert (result.exit_code == 0) is ok, f"bth {' '.join(args)}: rc={result.exit_code}\n{out}"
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
        stage: str = "",
        fail_branch: str = "",
        review_of: str = "",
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
        if stage:
            sidecar = sidecar.replace("[experiment]\n", f'[experiment]\nstage_name = "{stage}"\n')
        if fail_branch == "plain":
            # [outcomes.fail] without is_residual; bth run still wants a catch-all beside it
            sidecar = sidecar.replace('condition = "x <= 1"', 'condition = "x < -100"').replace(
                "[popper]",
                '[outcomes.fail]\ncondition = "x <= 1"\ndecision = "stop"\nreasoning = "r"\n\n[popper]',
            )
        elif fail_branch == "residual":
            sidecar = sidecar.replace("[outcomes.partial]", "[outcomes.fail]")
        if review_of:
            sidecar += (
                '\n[[review.literature]]\nref = "10.1/prior"\nclaim = "c"\n'
                f'bears_on = "{review_of}"\ndisposition = "supports"\n'
            )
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
        from bathos.campaigns import read_cool_campaigns

        matches = [c.id for c in read_cool_campaigns(self.catalog) if c.name == name]
        if matches:
            return matches[0]
        db = self.db()
        try:
            row = db.execute("SELECT id FROM campaigns WHERE name = ?", [name]).fetchone()
        finally:
            db.close()
        assert row, self.bth("campaign", "ls")
        return row[0]

    def db(self):
        """A read connection to whichever database this storage mode keeps."""
        from bathos.index import connect_read

        return connect_read(self.catalog, read_only=True)

    def writable_db(self):
        path = self.catalog / "index.db"
        return duckdb.connect(str(path if path.exists() else self.catalog / "bathos.db"))

    def override_to_pass(self, run_id: str, verdict: str = "pass") -> None:
        self.bth("postmortem", "scaffold", "--run-id", run_id)
        (path,) = self.root.rglob(f"*{run_id}*.bth.postmortem.toml")
        text = path.read_text(encoding="utf-8")
        for old, new in (
            ('verdict_override = "none"', f'verdict_override = "{verdict}"'),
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
    monkeypatch.chdir(root)
    proj = Project(root, catalog)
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


def _claim_campaign(
    proj: Project, run_id: str, *, bound: bool, parity: bool = True
) -> tuple[str, Path]:
    cid = proj.campaign("conf", "confirmation")
    claim = proj.root / "c.claim.toml"
    text = CLAIM.replace("@RUN@", run_id if bound else "")
    if not parity:
        head, rest = text.split("[[confounds]]", 1)
        text = head + rest[rest.index("[[claim.discriminability]]") :]
    claim.write_text(text, encoding="utf-8")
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
