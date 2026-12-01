"""Unit, concurrency, read-time validity, and negative-control tests for bathos.closures (#3350)."""

from __future__ import annotations

import concurrent.futures
import subprocess
import sys
import types
from pathlib import Path

import pytest

from bathos.catalog import init_catalog, write_run
from bathos.closures import (
    AVENUE_STATUSES,
    EVIDENCE_STRENGTHS,
    get_avenue,
    get_closures_path,
    list_avenues,
    record_avenue,
    reopen_avenue,
    update_avenue,
    validate_closures,
)
from bathos.errors import (
    AvenueAlreadyExistsError,
    AvenueNotFoundError,
    AvenueReopenReasonRequiredError,
    AvenueValidationError,
)
from bathos.findings import create_finding
from bathos.linter import IssueSeverity, lint_project
from bathos.schema import Run
from bathos.supersession import add_supersession_edge


def _init_git_project(root: Path, slug: str = "proj") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".bth.toml").write_text(f'[project]\nslug = "{slug}"\nroot = "{root}"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=root, check=True, capture_output=True)
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
    return root


def _make_run(cat_dir: Path, run_id: str, slug: str = "proj", **kwargs) -> Run:
    r = Run(
        id=run_id,
        project_slug=slug,
        command="python run.py",
        argv=["python", "run.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        status="completed",
        exit_code=0,
        **kwargs,
    )
    write_run(r, cat_dir)
    return r


def test_vocabularies_and_valid_schema_roundtrip(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    r1 = _make_run(cat, "11111111-1111-1111-1111-111111111111")

    assert len(AVENUE_STATUSES) == 7
    assert len(EVIDENCE_STRENGTHS) == 6

    rec = record_avenue(
        id="geom-l2-norm",
        title="L2 normalization fixes gradient blowup",
        status="CLOSED-MECHANISM",
        limiting_mechanism="Gradient norm invariant under cosine attention destroys scale signal",
        evidence_strength="confirmatory",
        reopen_condition="Re-test if unnormalized value projection is introduced",
        run_ids=[r1.id[:8]],
        workspace_root=ws,
        catalog_dir=cat,
    )
    assert rec.id == "geom-l2-norm"
    assert rec.status == "CLOSED-MECHANISM"
    assert rec.effective_validity == "valid"

    fetched = get_avenue("geom-l2-norm", workspace_root=ws, catalog_dir=cat)
    assert fetched.title == rec.title
    assert fetched.limiting_mechanism == rec.limiting_mechanism

    report = validate_closures(ws, check_links=True, catalog_dir=cat)
    assert report.ok is True
    assert report.count == 1
    assert report.errors == []


@pytest.mark.parametrize("bad_status", ["CLOSED", "REJECTED", "DONE", "positive", "open", ""])
def test_rejects_statuses_outside_7_state_vocabulary(tmp_path: Path, bad_status: str):
    ws = _init_git_project(tmp_path / "repo")
    with pytest.raises(AvenueValidationError):
        record_avenue(
            id="bad-st",
            title="Bad status",
            status=bad_status,
            workspace_root=ws,
        )


def test_closed_mechanism_requires_fields_and_strength_floor(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    # Missing limiting_mechanism
    with pytest.raises(AvenueValidationError, match="limiting_mechanism"):
        record_avenue(
            id="av-no-lm",
            title="No mechanism",
            status="CLOSED-MECHANISM",
            evidence_strength="exploratory",
            reopen_condition="If X changes",
            verdict_ids=["v1"],
            workspace_root=ws,
        )
    # Missing reopen_condition
    with pytest.raises(AvenueValidationError, match="reopen_condition"):
        record_avenue(
            id="av-no-rc",
            title="No reopen",
            status="CLOSED-MECHANISM",
            limiting_mechanism="Mech",
            evidence_strength="exploratory",
            verdict_ids=["v1"],
            workspace_root=ws,
        )
    # Missing evidence links
    with pytest.raises(AvenueValidationError, match="run_ids"):
        record_avenue(
            id="av-no-links",
            title="No links",
            status="CLOSED-MECHANISM",
            limiting_mechanism="Mech",
            reopen_condition="If X changes",
            evidence_strength="exploratory",
            workspace_root=ws,
        )
    # Rejects none and spike strength
    for bad_str in ("none", "spike"):
        with pytest.raises(AvenueValidationError, match="evidence_strength"):
            record_avenue(
                id="av-bad-str",
                title="Weak strength",
                status="CLOSED-MECHANISM",
                limiting_mechanism="Mech",
                reopen_condition="If X changes",
                evidence_strength=bad_str,
                verdict_ids=["v1"],
                workspace_root=ws,
            )


def test_positive_with_spike_emits_advisory_not_promoted(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    rec = record_avenue(
        id="pos-spike",
        title="Spike positive",
        status="POSITIVE",
        scope={"n": 8, "model": "mlp", "regime": "toy"},
        evidence_strength="spike",
        verdict_ids=["probe-1"],
        workspace_root=ws,
    )
    assert rec.evidence_strength == "spike"
    assert any("spike" in adv for adv in rec.advisories)


def test_closed_scoped_requires_scope_and_rejects_bool_or_negative_n(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    # Missing scope
    with pytest.raises(AvenueValidationError, match="scope"):
        record_avenue(
            id="sc-empty",
            title="Empty scope",
            status="CLOSED-SCOPED",
            limiting_mechanism="Fails at small N",
            reopen_condition="Test larger N",
            evidence_strength="exploratory",
            verdict_ids=["v1"],
            workspace_root=ws,
        )
    # Bool scope.n rejected
    with pytest.raises(AvenueValidationError, match="boolean"):
        record_avenue(
            id="sc-bool",
            title="Bool n",
            status="CLOSED-SCOPED",
            scope={"n": True, "model": "m"},
            limiting_mechanism="Fails",
            reopen_condition="Test",
            evidence_strength="exploratory",
            verdict_ids=["v1"],
            workspace_root=ws,
        )
    # Negative scope.n rejected
    with pytest.raises(AvenueValidationError, match="non-negative"):
        record_avenue(
            id="sc-neg",
            title="Neg n",
            status="CLOSED-SCOPED",
            scope={"n": -1, "model": "m"},
            limiting_mechanism="Fails",
            reopen_condition="Test",
            evidence_strength="exploratory",
            verdict_ids=["v1"],
            workspace_root=ws,
        )


def test_supersedes_validation_and_link_checks(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    r1 = _make_run(cat, "aaaa1111-1111-1111-1111-111111111111")
    r2 = _make_run(cat, "aaaa2222-2222-2222-2222-222222222222")

    # Nonexistent supersedes
    with pytest.raises(AvenueValidationError, match="supersedes target"):
        record_avenue(
            id="av-1",
            title="First",
            status="UNTESTED",
            supersedes="does-not-exist",
            workspace_root=ws,
        )

    # Cyclic supersedes in TOML caught by validate_closures
    closures_path = get_closures_path(ws)
    closures_path.parent.mkdir(parents=True, exist_ok=True)
    closures_path.write_text(
        """schema_version = "1.0"

[[avenues]]
id = "av-a"
title = "A"
status = "UNTESTED"
supersedes = "av-b"

[[avenues]]
id = "av-b"
title = "B"
status = "UNTESTED"
supersedes = "av-a"
""",
        encoding="utf-8",
    )
    rep = validate_closures(ws)
    assert rep.ok is False
    assert any("cyclic" in e for e in rep.errors)

    # Short / ambiguous / dangling run_ids under check_links=True
    closures_path.unlink()
    with pytest.raises(AvenueValidationError, match="shorter than 8"):
        record_avenue(
            id="av-short-run",
            title="Short prefix",
            status="CLOSED-MECHANISM",
            limiting_mechanism="M",
            reopen_condition="R",
            evidence_strength="exploratory",
            run_ids=["aaaa"],
            check_links=True,
            workspace_root=ws,
            catalog_dir=cat,
        )
    # Ambiguous 4+4=8? Wait: "aaaa" is <8, let's create two runs sharing 8-char prefix
    _make_run(cat, "bbbb1111-aaaa-1111-1111-111111111111")
    _make_run(cat, "bbbb1111-bbbb-1111-1111-111111111111")
    with pytest.raises(AvenueValidationError, match="Ambiguous"):
        record_avenue(
            id="av-ambig-run",
            title="Ambig prefix",
            status="CLOSED-MECHANISM",
            limiting_mechanism="M",
            reopen_condition="R",
            evidence_strength="exploratory",
            run_ids=["bbbb1111"],
            check_links=True,
            workspace_root=ws,
            catalog_dir=cat,
        )
    # Dangling run
    with pytest.raises(AvenueValidationError, match="not found"):
        record_avenue(
            id="av-dangling",
            title="Dangling",
            status="CLOSED-MECHANISM",
            limiting_mechanism="M",
            reopen_condition="R",
            evidence_strength="exploratory",
            run_ids=["deadbeef1234"],
            check_links=True,
            workspace_root=ws,
            catalog_dir=cat,
        )
    # Dangling verdict under check_links=True
    with pytest.raises(AvenueValidationError, match="verdict_id"):
        record_avenue(
            id="av-dangling-v",
            title="Dangling verdict",
            status="CLOSED-MECHANISM",
            limiting_mechanism="M",
            reopen_condition="R",
            evidence_strength="exploratory",
            run_ids=[r1.id, r2.id],
            verdict_ids=["missing_verdict_ref"],
            check_links=True,
            workspace_root=ws,
            catalog_dir=cat,
        )


def test_reopen_guard_blocks_all_bypass_paths_and_preserves_history(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    r1 = _make_run(cat, "12345678-1111-1111-1111-111111111111")

    record_avenue(
        id="mech-1",
        title="Spectral penalty stabilizes training",
        status="CLOSED-MECHANISM",
        scope={"n": 10, "model": "mlp-small", "regime": "low-noise"},
        limiting_mechanism="Spectral penalty collapses capacity",
        evidence_strength="confirmatory",
        reopen_condition="Re-evaluate only with residual bypass",
        run_ids=[r1.id],
        workspace_root=ws,
        catalog_dir=cat,
    )
    closures_path = get_closures_path(ws)
    original_bytes = closures_path.read_bytes()

    # Duplicate ID rejected
    with pytest.raises(AvenueAlreadyExistsError):
        record_avenue(id="mech-1", title="Dup", status="UNTESTED", workspace_root=ws, catalog_dir=cat)

    # 1. reopen without reason
    with pytest.raises(AvenueReopenReasonRequiredError) as exc_info:
        reopen_avenue("mech-1", reason="   ", workspace_root=ws, catalog_dir=cat)
    assert "Spectral penalty collapses capacity" in str(exc_info.value)
    assert closures_path.read_bytes() == original_bytes

    # 2. update status -> UNTESTED without reopen_reason
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", status="UNTESTED", workspace_root=ws, catalog_dir=cat)
    assert closures_path.read_bytes() == original_bytes

    # 3. update status -> CLOSED-SCOPED (status loosening) without reopen_reason
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", status="CLOSED-SCOPED", workspace_root=ws, catalog_dir=cat)
    assert closures_path.read_bytes() == original_bytes

    # 4. in-place mutation of limiting_mechanism, reopen_condition, or scope loosening
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", limiting_mechanism="Different mech", workspace_root=ws, catalog_dir=cat)
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", reopen_condition="Easier cond", workspace_root=ws, catalog_dir=cat)
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", scope_n=50, workspace_root=ws, catalog_dir=cat)
    with pytest.raises(AvenueReopenReasonRequiredError):
        update_avenue("mech-1", scope_model="all-models", workspace_root=ws, catalog_dir=cat)
    assert closures_path.read_bytes() == original_bytes

    # 5. record_avenue --supersedes or matching title without reopen_reason
    with pytest.raises(AvenueReopenReasonRequiredError):
        record_avenue(
            id="mech-2",
            title="New attempt",
            status="UNTESTED",
            supersedes="mech-1",
            workspace_root=ws,
            catalog_dir=cat,
        )
    with pytest.raises(AvenueReopenReasonRequiredError):
        record_avenue(
            id="mech-dup-title",
            title="  spectral penalty stabilizes training ",
            status="UNTESTED",
            workspace_root=ws,
            catalog_dir=cat,
        )
    assert closures_path.read_bytes() == original_bytes

    # 6. Additive evidence appending is exempt from reopen_reason
    r2 = _make_run(cat, "22345678-1111-1111-1111-111111111111")
    updated = update_avenue("mech-1", add_run_ids=[r2.id], workspace_root=ws, catalog_dir=cat)
    assert r2.id in updated.run_ids
    assert updated.history == []

    # 7. Explicit reopen with reason records immutable transition history
    reopened = reopen_avenue(
        "mech-1",
        reason="Residual bypass architecture implemented on branch feat/bypass",
        status="PARKED",
        workspace_root=ws,
        catalog_dir=cat,
    )
    assert reopened.status == "PARKED"
    assert len(reopened.history) == 1
    h = reopened.history[0]
    assert h.from_status == "CLOSED-MECHANISM"
    assert h.to_status == "PARKED"
    assert h.prior_limiting_mechanism == "Spectral penalty collapses capacity"
    assert "Residual bypass" in h.reason


def test_atomic_concurrent_writes_lose_zero_avenues(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")

    def _worker(i: int) -> str:
        rec = record_avenue(
            id=f"conc-av-{i:02d}",
            title=f"Concurrent avenue {i}",
            status="UNTESTED",
            workspace_root=ws,
        )
        return rec.id

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(16)))

    assert len(results) == 16
    avenues = list_avenues(workspace_root=ws)
    assert [a.id for a in avenues] == [f"conc-av-{i:02d}" for i in range(16)]


def test_read_time_hidden_run_and_refuted_finding_do_not_mutate_toml(tmp_path: Path):
    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    r_pos = _make_run(cat, "33333333-1111-1111-1111-111111111111", stage_name="validation", epistemic_class="confirmatory")
    r_repl = _make_run(cat, "44444444-1111-1111-1111-111111111111")

    record_avenue(
        id="pos-av",
        title="Positive result",
        status="POSITIVE",
        scope={"n": 100, "model": "vit", "regime": "clean"},
        evidence_strength="confirmatory",
        run_ids=[r_pos.id],
        workspace_root=ws,
        catalog_dir=cat,
    )

    f_ref = create_finding(
        question_slug="q-refuted",
        question="Does X hold?",
        answer="Refuted by counterexample",
        status="refuted",
        supporting_runs=[r_repl.id],
        catalog_dir=cat,
        workspace_root=ws,
    )
    record_avenue(
        id="closed-by-finding",
        title="Closed via finding",
        status="CLOSED-MECHANISM",
        limiting_mechanism="Counterexample proved false",
        evidence_strength="confirmatory",
        reopen_condition="If premise changes",
        finding_ids=[f_ref.question_slug],
        workspace_root=ws,
        catalog_dir=cat,
    )

    # Supersede/hide r_pos
    add_supersession_edge("run", r_pos.id, "run", r_repl.id, "voided", catalog_dir=cat, workspace_root=ws)

    closures_path = get_closures_path(ws)
    before_bytes = closures_path.read_bytes()

    pos_av = get_avenue("pos-av", workspace_root=ws, catalog_dir=cat)
    assert pos_av.effective_validity == "needs_recheck"
    assert pos_av.status == "POSITIVE"

    closed_av = get_avenue("closed-by-finding", workspace_root=ws, catalog_dir=cat)
    assert closed_av.effective_validity == "needs_recheck"
    assert any("refuted" in w for w in closed_av.validity_warnings)

    recheck_list = list_avenues(needs_recheck_only=True, workspace_root=ws, catalog_dir=cat)
    assert {a.id for a in recheck_list} == {"pos-av", "closed-by-finding"}

    # Disk file MUST NOT be mutated on read
    assert closures_path.read_bytes() == before_bytes

    # Linter flags closure_needs_recheck
    issues = lint_project(ws)
    closure_issues = [iss for iss in issues if iss.issue == "closure_needs_recheck"]
    assert closure_issues and all(iss.severity == IssueSeverity.WARNING for iss in closure_issues)


def test_optional_premises_integration_and_not_found(tmp_path: Path, monkeypatch):
    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)
    r1 = _make_run(cat, "55555555-1111-1111-1111-111111111111")

    with pytest.raises(AvenueNotFoundError):
        get_avenue("missing-av", workspace_root=ws, catalog_dir=cat)

    record_avenue(
        id="prem-av",
        title="With premise",
        status="POSITIVE",
        scope={"n": 10},
        evidence_strength="exploratory",
        run_ids=[r1.id],
        workspace_root=ws,
        catalog_dir=cat,
    )

    fake_mod = types.ModuleType("bathos.premises")
    fake_mod.effective_premises = lambda _rid, **_kw: [  # type: ignore[attr-defined]
        {"effective_status": "conditional_owner_ruling", "sensitivity_check": "not run", "conflict": False}
    ]
    monkeypatch.setitem(sys.modules, "bathos.premises", fake_mod)

    fetched = get_avenue("prem-av", workspace_root=ws, catalog_dir=cat)
    assert any("premise" in a.lower() for a in fetched.advisories)


def test_weak_closure_undetermined_and_bth_verdicts_resolution(tmp_path: Path) -> None:
    """#3354: undetermined postmortem/verdict flags weak_closure=True without disk mutation,
    _verdict_target_exists resolves .bth/verdicts/*.toml, and session_start marks (weak/undetermined)."""
    from bathos.mcp import avenue_list_tool, avenue_validate_tool
    from bathos.session_start import generate_session_start_cache

    ws = _init_git_project(tmp_path / "repo")
    cat = tmp_path / "catalog"
    init_catalog(cat)

    r_und = _make_run(cat, "66666666-1111-1111-1111-111111111111")
    r_det = _make_run(cat, "77777777-2222-2222-2222-222222222222")

    vdir = ws / ".bth" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "v_undetermined.toml").write_text(
        f"""schema_version = "1.0"
id = "v-undetermined"
outcome = "failed"
closure_strength = "testbed"
reopen_condition = "Run enumeration diagnostic on n=8"
variables_never_varied = ["optimizer_restarts"]
failure_class = "undetermined"
run_ids = ["{r_und.id}"]

[scope]
n = 8
model = "spectral_nj"
synthetic_or_real = "synthetic"
""",
        encoding="utf-8",
    )

    # Campaign-scoped postmortem linked via verdict_ids (not just run_ids)
    pm_dir = ws / ".bth" / "postmortems"
    pm_dir.mkdir(parents=True, exist_ok=True)
    (pm_dir / "campaign_camp-und.bth.postmortem.toml").write_text(
        """campaign_id = "camp-und"
format = 2

[postmortem]
hypothesis_status = "refuted"
verdict_override = "fail"
failure_class = "undetermined"
summary = "Not yet isolated"
status = "submitted"
""",
        encoding="utf-8",
    )

    # 1. CLOSED-MECHANISM avenue linked to undetermined verdict -> weak_closure + closure_weak_undetermined warning
    record_avenue(
        id="mech-contradiction",
        title="Mechanism avenue linked to undetermined verdict",
        status="CLOSED-MECHANISM",
        limiting_mechanism="Claimed mechanistic bottleneck",
        evidence_strength="confirmatory",
        reopen_condition="If diagnostic disagrees",
        verdict_ids=["v-undetermined"],
        check_links=True,
        workspace_root=ws,
        catalog_dir=cat,
    )

    # 2. CLOSED-SCOPED avenue linked to campaign postmortem via verdict_ids
    record_avenue(
        id="scoped-und",
        title="Scoped avenue linked to campaign postmortem",
        status="CLOSED-SCOPED",
        scope={"n": 8, "model": "JC", "regime": "L=300"},
        limiting_mechanism="Observed failure at L=300",
        evidence_strength="exploratory",
        reopen_condition="Run diagnostic at L=1000",
        verdict_ids=[".bth/postmortems/campaign_camp-und.bth.postmortem.toml"],
        check_links=True,
        workspace_root=ws,
        catalog_dir=cat,
    )

    # 3. Strong non-weak comparator avenue
    (vdir / "v_det.toml").write_text(
        f"""schema_version = "1.0"
id = "v-determined"
outcome = "objective_misspecified"
closure_strength = "mechanism"
mechanism = "Exact optimum loses on held-out metric"
reopen_condition = "If objective adds equilibrium pseudocount"
variables_never_varied = ["Potts off"]
failure_class = "objective_limited"
establishing_control = "run:{r_det.id}"
run_ids = ["{r_det.id}"]

[scope]
n = 20
synthetic_or_real = "real"
""",
        encoding="utf-8",
    )
    record_avenue(
        id="strong-mech",
        title="Strong mechanistic closure",
        status="CLOSED-MECHANISM",
        limiting_mechanism="Exact optimum loses",
        evidence_strength="confirmatory",
        reopen_condition="If objective changes",
        verdict_ids=["v-determined"],
        check_links=True,
        workspace_root=ws,
        catalog_dir=cat,
    )

    closures_path = get_closures_path(ws)
    before_bytes = closures_path.read_bytes()

    av_mech = get_avenue("mech-contradiction", workspace_root=ws, catalog_dir=cat)
    assert av_mech.weak_closure is True
    assert "undetermined" in av_mech.failure_classes
    assert any("undetermined" in r for r in av_mech.weak_closure_reasons)

    av_scoped = get_avenue("scoped-und", workspace_root=ws, catalog_dir=cat)
    assert av_scoped.weak_closure is True
    assert "undetermined" in av_scoped.failure_classes

    av_strong = get_avenue("strong-mech", workspace_root=ws, catalog_dir=cat)
    assert av_strong.weak_closure is False
    assert av_strong.failure_classes == ["objective_limited"]

    # Disk file MUST NOT be mutated on read
    assert closures_path.read_bytes() == before_bytes

    # weak_only filter + weak_closure_count
    weak_list = list_avenues(weak_only=True, workspace_root=ws, catalog_dir=cat)
    assert {a.id for a in weak_list} == {"mech-contradiction", "scoped-und"}
    mcp_list = avenue_list_tool(weak_only=True, project_root=str(ws), catalog_dir=str(cat))
    assert mcp_list["weak_closure_count"] == 2
    assert {a["id"] for a in mcp_list["avenues"]} == {"mech-contradiction", "scoped-und"}

    # avenue_validate --check-links passes and emits closure_weak_undetermined warning
    val_res = avenue_validate_tool(check_links=True, project_root=str(ws), catalog_dir=str(cat))
    assert val_res["ok"] is True
    assert val_res["weak_closure_count"] == 2
    assert any("closure_weak_undetermined" in w for w in val_res["warnings"])

    # bth lint surfaces closure_weak_undetermined
    issues = lint_project(ws)
    assert any(
        iss.issue == "closure_weak_undetermined" and iss.severity == IssueSeverity.WARNING
        for iss in issues
    )

    # session_start summary shows (weak/undetermined)
    cache = generate_session_start_cache(catalog_dir=cat, workspace_root=ws)
    assert "(weak/undetermined)" in cache["message"]
    assert cache["avenue_summary"]["weak_closure_count"] == 2

