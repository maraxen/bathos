"""Unit & negative-control tests for bathos.approval (#3633)."""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bathos.approval import (
    APPROVAL_AGENT_ENV_VARS,
    ApprovalAgentRefusedError,
    ApprovalBindingMismatchError,
    ApprovalDuplicateError,
    ApprovalExpiredError,
    ApprovalMissingError,
    ApprovalOwnerMismatchError,
    BindingMismatchError,
    CampaignApprovalError,
    DuplicateApprovalError,
    NoMatchingApprovalError,
    OwnerMismatchError,
    approve_batch_request,
    build_approval_request,
    closing_approval_checker,
    format_bind_note,
    inspect_approval_status,
    make_closing_approval_checker,
    parse_bind_note,
    parse_gates_toml,
    parse_request_toml,
    resolve_owner_identity,
    verify_batch_approval,
    verify_campaign_approval,
)
from bathos.closing import ClosingApprovalContext, ClosingRunGroup, ClosingSpec
from bathos.config import load_campaign_approval_config
from bathos.errors import BathosErrorCode
from bathos.schema import Run

OWNER_NAME = "Marielle Researcher"
OWNER_EMAIL = "marielle@example.com"
OWNER_RAW = f"{OWNER_NAME} <{OWNER_EMAIL}>"


@pytest.fixture(autouse=True)
def _clean_approval_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in APPROVAL_AGENT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("XTRAX_FRESHNESS_SKIP_TTL", raising=False)
    monkeypatch.delenv("XTRAX_FRESHNESS_SKIP_PROBE", raising=False)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        env=run_env,
    )
    return res.stdout.strip()


def _init_repo(
    tmp_path: Path,
    *,
    with_owner: bool = True,
    approvals_dir: str = "campaigns/approvals",
    campaigns_dir: str = "campaigns",
    custom_bth_toml: str = "",
) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", OWNER_NAME)
    _git(repo, "config", "user.email", OWNER_EMAIL)

    if custom_bth_toml:
        (repo / ".bth.toml").write_text(custom_bth_toml, encoding="utf-8")

    (repo / "scripts" / "experiments").mkdir(parents=True)
    (repo / "data").mkdir(parents=True)
    (repo / campaigns_dir).mkdir(parents=True, exist_ok=True)

    (repo / "scripts" / "experiments" / "run_exp.py").write_text(
        "print('hello')\n", encoding="utf-8"
    )
    (repo / "scripts" / "experiments" / "helper_layout.py").write_text(
        "print('layout')\n", encoding="utf-8"
    )
    (repo / "scripts" / "experiments" / "run_exp.bth.toml").write_text(
        '[experiment]\n'
        'hypothesis = "test hypothesis"\n'
        'script_path = "scripts/experiments/run_exp.py"\n'
        '\n'
        '[outcomes.pass]\n'
        'condition = "x > 0"\n'
        'decision = "accept"\n'
        '\n'
        '[result_schema]\n'
        'x = "float"\n',
        encoding="utf-8",
    )
    (repo / "data" / "target.txt").write_text("target-v1\n", encoding="utf-8")
    (repo / "data" / "input.txt").write_text("input-v1\n", encoding="utf-8")

    (repo / campaigns_dir / "camp_alpha.toml").write_text(
        'campaign_id = "camp_alpha"\n'
        'approval_batch = "batch_one"\n'
        'campaign_mode = "confirmation"\n'
        'confirmatory = true\n'
        'sidecars = ["scripts/experiments/run_exp.bth.toml"]\n'
        'targets = ["data/target.txt"]\n'
        'inputs = ["data/input.txt"]\n'
        'n_members = 4\n'
        'node_profile = "gpu_a100"\n'
        'expected_wall_time = "02:00:00"\n'
        '\n'
        '[[layout]]\n'
        'name = "prep"\n'
        'script = "scripts/experiments/helper_layout.py"\n',
        encoding="utf-8",
    )

    if with_owner:
        owner_file = repo / approvals_dir / "gates" / "OWNER"
        owner_file.parent.mkdir(parents=True, exist_ok=True)
        owner_file.write_text(f"{OWNER_RAW}\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _approve_batch_in_repo(repo: Path, batch: str = "batch_one", **kwargs) -> object:
    return approve_batch_request(
        batch,
        repo_root=repo,
        interactive_tty=True,
        prompt_fn=lambda _: f"approve {batch}",
        output_fn=lambda _: None,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# FR-1 & FR-2: Wire compat, bind_note, request_toml, config, build_request
# ---------------------------------------------------------------------------


def test_wire_compat_bind_note_empty_and_nonempty() -> None:
    note = format_bind_note(
        campaign_sha256="a" * 64,
        sidecar_sha256=["b" * 64],
        script_sha256=[],
        targets_sha256="none",
        inputs_sha256="c" * 64,
        approved_commit="d" * 40,
    )
    assert note == (
        f"bind: campaign_sha256={'a' * 64}; sidecar_sha256={'b' * 64}; "
        f"script_sha256=; targets_sha256=none; inputs_sha256={'c' * 64}; "
        f"approved_commit={'d' * 40}"
    )
    parsed = parse_bind_note(note)
    assert parsed["campaign_sha256"] == "a" * 64
    assert parsed["script_sha256"] == ""
    assert parsed["targets_sha256"] == "none"
    assert parsed["approved_commit"] == "d" * 40


def test_config_approval_custom_and_unknown_key_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "cfg_repo"
    repo.mkdir()
    (repo / ".bth.toml").write_text(
        '[project]\nslug = "demo"\nroot = "."\n\n'
        '[campaign.approval]\n'
        'approvals_dir = "custom/approvals"\n'
        'campaigns_dir = "custom/campaigns"\n'
        'tag_prefix = "custom-approved"\n'
        'default_ttl_days = 14\n',
        encoding="utf-8",
    )
    cfg = load_campaign_approval_config(repo)
    assert cfg.approvals_dir == "custom/approvals"
    assert cfg.campaigns_dir == "custom/campaigns"
    assert cfg.tag_prefix == "custom-approved"
    assert cfg.default_ttl_days == 14.0

    # Unknown key must fail closed
    (repo / ".bth.toml").write_text(
        '[campaign.approval]\nunknown_key = 123\n', encoding="utf-8"
    )
    with pytest.raises(CampaignApprovalError, match="unknown key"):
        load_campaign_approval_config(repo)

    # bool default_ttl_days must fail closed
    (repo / ".bth.toml").write_text(
        '[campaign.approval]\ndefault_ttl_days = true\n', encoding="utf-8"
    )
    with pytest.raises(CampaignApprovalError, match="default_ttl_days"):
        load_campaign_approval_config(repo)


def test_build_request_and_request_toml_roundtrip(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    req_path = build_approval_request(
        [repo / "campaigns" / "camp_alpha.toml"],
        repo_root=repo,
    )
    assert req_path == repo / "campaigns" / "approvals" / "batch_one.request.toml"
    req = parse_request_toml(req_path)
    assert req.batch == "batch_one"
    assert req.ttl_days == 30.0
    assert len(req.campaigns) == 1
    c = req.campaigns[0]
    assert c.campaign_id == "camp_alpha"
    assert len(c.commit) == 40
    assert c.outcomes["scripts/experiments/run_exp.bth.toml"]["pass"]["decision"] == "accept"
    # Gates directory was never touched by build_approval_request
    assert not (repo / "campaigns" / "approvals" / "gates" / "batch_one.gates.toml").exists()


def test_t2_32_end_to_end_annotated_tag_and_owner_commit_identity(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    res = _approve_batch_in_repo(repo, "batch_one")
    assert res.ok is True
    assert res.tag_name == "ae-approved/batch_one"
    assert _git(repo, "cat-file", "-t", "ae-approved/batch_one") == "tag"

    verified = verify_campaign_approval("camp_alpha", repo_root=repo)
    assert verified.campaign_id == "camp_alpha"
    assert verified.owner.email == OWNER_EMAIL
    assert verify_batch_approval(repo, "batch_one")[0].campaign_id == "camp_alpha"


def test_sequential_multi_batch_approvals_allowed_in_c_to_r(tmp_path: Path) -> None:
    """Sibling batch .request.toml / .gates.toml A/M in C..HEAD must not break earlier batches."""
    repo = _init_repo(tmp_path)
    (repo / "campaigns" / "camp_beta.toml").write_text(
        'campaign_id = "camp_beta"\n'
        'approval_batch = "batch_two"\n'
        'campaign_mode = "confirmation"\n'
        'confirmatory = true\n'
        'sidecars = ["scripts/experiments/run_exp.bth.toml"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", "campaigns/camp_beta.toml")
    _git(repo, "commit", "-m", "add camp_beta")

    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    build_approval_request([repo / "campaigns" / "camp_beta.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_two")

    assert verify_campaign_approval("camp_alpha", repo_root=repo).batch == "batch_one"
    assert verify_campaign_approval("camp_beta", repo_root=repo).batch == "batch_two"


# ---------------------------------------------------------------------------
# Negative controls (a)-(j)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_var", APPROVAL_AGENT_ENV_VARS)
def test_agent_env_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_var: str) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    monkeypatch.setenv(env_var, "1")
    with pytest.raises(ApprovalAgentRefusedError):
        _approve_batch_in_repo(repo, "batch_one")


def test_xtrax_freshness_skip_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    for var in ("XTRAX_FRESHNESS_SKIP_TTL", "XTRAX_FRESHNESS_SKIP_PROBE"):
        monkeypatch.setenv(var, "1")
        with pytest.raises(CampaignApprovalError, match=var):
            verify_campaign_approval("camp_alpha", repo_root=repo)
        monkeypatch.delenv(var)


def test_owner_negative_controls_multiline_missing_email_wrong_commit_identity(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    owner_file = repo / "campaigns" / "approvals" / "gates" / "OWNER"

    # Multi-line OWNER rejected (never falls back to raw content)
    owner_file.write_text(f"{OWNER_RAW}\nExtra <extra@example.com>\n", encoding="utf-8")
    with pytest.raises(OwnerMismatchError, match="single non-empty line"):
        resolve_owner_identity(repo)

    # Missing <email> rejected
    owner_file.write_text("Marielle Without Email\n", encoding="utf-8")
    with pytest.raises(ApprovalOwnerMismatchError, match="Name <email"):
        resolve_owner_identity(repo)

    # Restore valid OWNER, approve, then test wrong %ce on gates commit
    owner_file.write_text(f"{OWNER_RAW}\n", encoding="utf-8")
    _git(repo, "checkout", "--", "campaigns/approvals/gates/OWNER")
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    # Dirty gates/ on working tree refuses verification against HEAD
    gates_file = repo / "campaigns" / "approvals" / "gates" / "batch_one.gates.toml"
    gates_file.write_text(gates_file.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")
    with pytest.raises(CampaignApprovalError, match="uncommitted"):
        verify_campaign_approval("camp_alpha", repo_root=repo)
    _git(repo, "checkout", "--", "campaigns/approvals/gates/batch_one.gates.toml")

    # Wrong committer email (%ce) on gates file commit is caught by NUL-delimited %ae%x00%ce
    gates_file.write_text(gates_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    _git(repo, "add", str(gates_file.relative_to(repo)))
    _git(
        repo,
        "commit",
        "-m",
        "spoofed committer",
        env={
            "GIT_AUTHOR_NAME": OWNER_NAME,
            "GIT_AUTHOR_EMAIL": OWNER_EMAIL,
            "GIT_COMMITTER_NAME": "Spoofer",
            "GIT_COMMITTER_EMAIL": "spoofer@evil.com",
        },
    )
    with pytest.raises(ApprovalOwnerMismatchError, match="author/committer"):
        verify_campaign_approval("camp_alpha", repo_root=repo)


def test_drift_symlinks_missing_targets_and_forbidden_c_to_r_mutations(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # Add a symlinked sidecar and verify symlink resolution at C
    real_sc = repo / "scripts" / "experiments" / "real_sc.bth.toml"
    real_sc.write_text(
        (repo / "scripts" / "experiments" / "run_exp.bth.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    link_sc = repo / "scripts" / "experiments" / "link_sc.bth.toml"
    link_sc.symlink_to("real_sc.bth.toml")
    (repo / "campaigns" / "camp_sym.toml").write_text(
        'campaign_id = "camp_sym"\n'
        'approval_batch = "sym_batch"\n'
        'campaign_mode = "confirmation"\n'
        'confirmatory = true\n'
        'sidecars = ["scripts/experiments/link_sc.bth.toml"]\n'
        'targets = ["data/target.txt"]\n',
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add symlinked sidecar campaign")

    build_approval_request([repo / "campaigns" / "camp_sym.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "sym_batch")
    assert verify_campaign_approval("camp_sym", repo_root=repo).campaign_id == "camp_sym"

    # Modify symlink target on working tree -> BindingMismatchError
    real_sc.write_text(real_sc.read_text(encoding="utf-8") + "\n# drifted\n", encoding="utf-8")
    with pytest.raises(BindingMismatchError):
        verify_campaign_approval("camp_sym", repo_root=repo)
    _git(repo, "checkout", "--", "scripts/experiments/real_sc.bth.toml")

    # Delete declared target -> fails closed
    (repo / "data" / "target.txt").unlink()
    with pytest.raises(ApprovalBindingMismatchError):
        verify_campaign_approval("camp_sym", repo_root=repo)
    _git(repo, "checkout", "--", "data/target.txt")

    # Mutate OWNER in C..R (even if authored by OWNER!) -> forbidden (OWNER is strictly add-only)
    owner_file = repo / "campaigns" / "approvals" / "gates" / "OWNER"
    owner_file.write_text("Other Owner <other@example.com>\n", encoding="utf-8")
    _git(repo, "add", str(owner_file.relative_to(repo)))
    _git(
        repo,
        "commit",
        "-m",
        "mutate owner",
        env={
            "GIT_AUTHOR_NAME": "Other Owner",
            "GIT_AUTHOR_EMAIL": "other@example.com",
            "GIT_COMMITTER_NAME": "Other Owner",
            "GIT_COMMITTER_EMAIL": "other@example.com",
        },
    )
    # Even if attested_by matched, C..R mutates OWNER (status M) -> refused
    with pytest.raises(CampaignApprovalError):
        verify_campaign_approval("camp_sym", repo_root=repo)


def test_post_c_edit_outside_approvals_dir_refused(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    (repo / "scripts" / "experiments" / "helper_layout.py").write_text(
        "print('sneaky edit')\n", encoding="utf-8"
    )
    _git(repo, "add", "scripts/experiments/helper_layout.py")
    _git(repo, "commit", "-m", "post-approval code edit")

    with pytest.raises(ApprovalBindingMismatchError, match="forbidden path"):
        verify_campaign_approval("camp_alpha", repo_root=repo)


def test_expired_future_dated_and_bool_ttl_days_refused(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one", ttl_days=5.0)

    # Expired relative to future `now`
    future_now = datetime.now(UTC) + timedelta(days=10)
    with pytest.raises(ApprovalExpiredError, match="expired"):
        verify_campaign_approval("camp_alpha", repo_root=repo, now=future_now)

    # Future-dated attested_at (> now + 10m) refused
    past_now = datetime.now(UTC) - timedelta(hours=1)
    with pytest.raises(ApprovalExpiredError, match="future"):
        verify_campaign_approval("camp_alpha", repo_root=repo, now=past_now)

    # bool ttl_days rejected in parse_gates_toml & parse_request_toml
    bad_gates = tmp_path / "bad.gates.toml"
    bad_gates.write_text(
        '[[gates]]\n'
        'id = "T2-32"\n'
        'event_ref = "c1"\n'
        'attested_at = "2026-11-30T00:00:00+00:00"\n'
        'ttl_days = true\n'
        f'attested_by = "{OWNER_RAW}"\n'
        'note = "bind: approved_commit=' + ("a" * 40) + '"\n',
        encoding="utf-8",
    )
    with pytest.raises(CampaignApprovalError, match="ttl_days"):
        parse_gates_toml(bad_gates)


def test_duplicate_t2_32_refused_even_under_renew(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    gates_file = repo / "campaigns" / "approvals" / "gates" / "batch_one.gates.toml"
    text = gates_file.read_text(encoding="utf-8")
    gates_file.write_text(text + "\n" + text, encoding="utf-8")
    _git(repo, "add", str(gates_file.relative_to(repo)))
    _git(repo, "commit", "-m", "duplicate gate entry")

    with pytest.raises(DuplicateApprovalError):
        verify_campaign_approval("camp_alpha", repo_root=repo)
    with pytest.raises(ApprovalDuplicateError):
        _approve_batch_in_repo(repo, "batch_one", renew=True)


def test_short_or_non_commit_c_and_nonzero_git_diff_refused(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")

    # Write a T2-32 entry pointing to a blob SHA (non-commit) and a short SHA
    blob_sha = _git(repo, "rev-parse", "HEAD:campaigns/camp_alpha.toml")
    gates_file = repo / "campaigns" / "approvals" / "gates" / "batch_one.gates.toml"
    orig = gates_file.read_text(encoding="utf-8")
    c_sha = _git(repo, "rev-parse", "HEAD~1")

    gates_file.write_text(orig.replace(c_sha, blob_sha), encoding="utf-8")
    _git(repo, "add", str(gates_file.relative_to(repo)))
    _git(repo, "commit", "-m", "non-commit C")
    with pytest.raises(ApprovalBindingMismatchError, match="expected 'commit'"):
        verify_campaign_approval("camp_alpha", repo_root=repo)

    gates_file.write_text(orig.replace(c_sha, c_sha[:12]), encoding="utf-8")
    _git(repo, "add", str(gates_file.relative_to(repo)))
    _git(repo, "commit", "-m", "short C")
    with pytest.raises(ApprovalBindingMismatchError, match="40-hex"):
        verify_campaign_approval("camp_alpha", repo_root=repo)

    # Nonexistent target commit -> nonzero git rev-parse fails closed
    with pytest.raises(ApprovalBindingMismatchError):
        verify_campaign_approval("camp_alpha", repo_root=repo, commit_or_tag="deadbeef" * 5)


# ---------------------------------------------------------------------------
# FR-4: Zero MCP approval mutation tools (AST check)
# ---------------------------------------------------------------------------


def test_no_mcp_approval_mutation_tools_ast() -> None:
    mcp_path = Path(__file__).resolve().parents[1] / "src" / "bathos" / "mcp.py"
    tree = ast.parse(mcp_path.read_text(encoding="utf-8"), filename=str(mcp_path))

    registered: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            func = dec.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == "tool"
                and isinstance(func.value, ast.Name)
                and func.value.id == "cisternal"
            ):
                continue
            name = node.name
            for kw in dec.keywords:
                if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                    name = str(kw.value.value)
            registered.add(name)

    forbidden_substrings = ("approve", "bootstrap_owner", "approval_write", "gates_write")
    bad = [
        name
        for name in registered
        if any(sub in name for sub in forbidden_substrings) and name != "campaign_approval_status"
    ]
    assert not bad, f"Forbidden MCP approval mutation tool(s) registered: {bad}"
    assert "campaign_approval_status" in registered


# ---------------------------------------------------------------------------
# FR-5 & FR-6: Status inspection & closing_approval_checker
# ---------------------------------------------------------------------------


def test_approval_status_and_owner_identity(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    # Before request: unrequested
    st0 = inspect_approval_status(repo)
    assert st0["counts"]["unrequested"] == 1
    assert st0["items"][0]["status"] == "unrequested"

    # After request: pending with awaiting = OWNER
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    st1 = inspect_approval_status(repo)
    assert st1["counts"]["pending"] == 1
    assert st1["items"][0]["awaiting"] == OWNER_RAW

    # After approval: active with tag_present
    _approve_batch_in_repo(repo, "batch_one")
    st2 = inspect_approval_status(repo)
    assert st2["counts"]["active"] == 1
    assert st2["items"][0]["tag_present"] is True
    assert st2["items"][0]["awaiting"] is None


def test_closing_approval_checker_and_nonbinding_bypass_refused(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # 1. Direct invocation with len(timestamps) == 0 skips per-run TTL while still checking bindings
    grp = ClosingRunGroup(
        index=0,
        name="g0",
        sidecar="scripts/experiments/run_exp.bth.toml",
        campaign="camp_alpha",
        outcomes=("pass",),
        min_runs=0,
        outputs=False,
        max_age_seconds=None,
    )
    spec = ClosingSpec(groups=(grp,))
    ctx_empty = ClosingApprovalContext(
        group_index=0,
        group=grp,
        matched_runs=(),
        spec=spec,
        project_root=repo,
        catalog_dir=tmp_path / "cat",
    )
    res_empty = closing_approval_checker(ctx_empty)
    assert res_empty.ok is True

    # 2. Populated run at approved HEAD within TTL passes
    ok_run = Run(
        id="run_ok",
        project_slug="demo",
        command="python run_exp.py",
        argv=["python", "run_exp.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.now(UTC),
        status="completed",
        exit_code=0,
        campaign_id="camp_alpha",
    )
    ctx_ok = ClosingApprovalContext(
        group_index=0,
        group=grp,
        matched_runs=(ok_run,),
        spec=spec,
        project_root=repo,
        catalog_dir=tmp_path / "cat",
    )
    assert make_closing_approval_checker()(ctx_ok).ok is True

    # 3. Dirty run fails closed
    dirty_run = Run(
        id="run_dirty",
        project_slug="demo",
        command="python run_exp.py",
        argv=["python", "run_exp.py"],
        git_hash=head_sha,
        git_branch="main",
        git_dirty=True,
        timestamp=datetime.now(UTC),
        status="completed",
        exit_code=0,
        campaign_id="camp_alpha",
    )
    ctx_dirty = ClosingApprovalContext(
        group_index=0,
        group=grp,
        matched_runs=(dirty_run,),
        spec=spec,
        project_root=repo,
        catalog_dir=tmp_path / "cat",
    )
    res_dirty = closing_approval_checker(ctx_dirty)
    assert res_dirty.ok is False
    assert res_dirty.details["error_code"] == BathosErrorCode.CAMPAIGN_APPROVAL_DRIFTED.value

    # 4. Omitted campaign on approval-bound sidecar fails closed (bypass attempt)
    grp_omit = ClosingRunGroup(
        index=0,
        name="g_omit",
        sidecar="scripts/experiments/run_exp.bth.toml",
        campaign=None,
        outcomes=("pass",),
        min_runs=1,
        outputs=False,
        max_age_seconds=None,
    )
    ctx_omit = ClosingApprovalContext(
        group_index=0,
        group=grp_omit,
        matched_runs=(ok_run,),
        spec=ClosingSpec(groups=(grp_omit,)),
        project_root=repo,
        catalog_dir=tmp_path / "cat",
    )
    res_omit = closing_approval_checker(ctx_omit)
    assert res_omit.ok is False
    assert res_omit.details["error_code"] == BathosErrorCode.CAMPAIGN_APPROVAL_MISSING.value


# ---------------------------------------------------------------------------
# FR-7: Error codes, resolution hints, telemetry
# ---------------------------------------------------------------------------


def test_error_code_aliases_and_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert NoMatchingApprovalError is ApprovalMissingError
    assert DuplicateApprovalError is ApprovalDuplicateError
    assert BindingMismatchError is ApprovalBindingMismatchError
    assert OwnerMismatchError is ApprovalOwnerMismatchError

    log_dir = tmp_path / "telemetry_logs"
    monkeypatch.setenv("BTH_LOG_DIR", str(log_dir))
    import bathos.telemetry as tel

    tel._shutdown()
    tel.init_telemetry(log_dir=log_dir)

    repo = _init_repo(tmp_path, with_owner=False)
    build_approval_request([repo / "campaigns" / "camp_alpha.toml"], repo_root=repo)
    _approve_batch_in_repo(repo, "batch_one", bootstrap_owner=True)
    inspect_approval_status(repo)

    tel._shutdown()
    raw_events = "\n".join(p.read_text(encoding="utf-8") for p in log_dir.glob("events.*.jsonl"))
    assert "approval.owner_bootstrapped" in raw_events
    assert "approval.approved" in raw_events
    assert "approval.status_checked" in raw_events
    assert "chair_token" not in raw_events
    assert "mcp_token" not in raw_events
    assert hashlib.sha256(b"dummy").hexdigest() not in raw_events
