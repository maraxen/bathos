"""Tests for bathos.pushed_gate: config, entry files, classifier, check, digest, attestation.

Tests that need the `bth run` / `bth submit` wiring are in test_pushed_gate_wiring.py (a later
track). Git fixtures use a throwaway identity and hooks off, and never touch the user's config.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from bathos.errors import BathosErrorCode, PushedGateConfigError
from bathos.pushed_gate import (
    Attested,
    Classification,
    Entry,
    PushedGateConfig,
    adjacent_sidecar,
    check,
    classify,
    decode_attestation,
    encode_attestation,
    entry_digest,
    entry_files,
    gate_record,
    load_config,
    match_attestation,
    parse_submit_command,
    refusal_payload,
)
from bathos.sidecar import CANONICAL_STAGES, Sidecar, SidecarKind, parse_sidecar


def entry_paths(argv, cwd):
    """Paths of the entry files of one invocation (the Entry objects carry more)."""
    return [e.path for e in entry_files(argv, cwd)]


# ── git fixtures ─────────────────────────────────────────────────────────────

_GIT_ID = [
    "-c",
    "user.name=Gate Test",
    "-c",
    "user.email=gate-test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "protocol.file.allow=always",
]


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    out = subprocess.run(
        ["git", *_GIT_ID, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return out.stdout.strip()


def write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def make_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    for rel, text in files.items():
        write(root / rel, text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def add_origin(repo: Path, origin: Path) -> Path:
    """Local bare remote, pushed to from the test itself (never by the code under test)."""
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "-u", "origin", "main")
    return origin


def commit_all(repo: Path, msg: str = "change") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


CFG = PushedGateConfig()


def entry(path: Path, sidecar: Path | None = None) -> Entry:
    return Entry(path=path, sidecar=sidecar)


def run_check(repo: Path, entries, *, level="finding", cfg=CFG, on_host=False):
    return check(entries, cwd=repo, config=cfg, level=level, on_host=on_host)


def statuses(res) -> set[str]:
    return {p.kind for p in res.problems}


# ── Task 2: classifier (FR-1, BLOCKER 3) ─────────────────────────────────────


def sc(
    kind: str = "experiment",
    stage: str | None = None,
    *,
    outcomes: bool = False,
    parity: str = "",
) -> Sidecar:
    declared = stage is not None
    return Sidecar(
        kind=SidecarKind(kind),
        result_schema={},
        outcomes={"pass": None} if outcomes else {},  # type: ignore[dict-item]
        stage_name=stage or "exploration",
        stage_name_declared=declared,
        stage_name_raw=stage,
        parity_record=parity,
    )


@pytest.mark.parametrize(
    ("label", "sidecars", "kwargs", "level", "triggers"),
    [
        ("stage validation", [sc(stage="validation")], {}, "finding", ("stage",)),
        ("stage ablation", [sc(stage="ablation")], {}, "finding", ("stage",)),
        ("stage production", [sc(stage="production")], {}, "finding", ("stage",)),
        ("stage smoke is finding", [sc(stage="smoke")], {}, "finding", ("stage",)),
        ("stage typo is finding", [sc(stage="validaton")], {}, "finding", ("stage",)),
        ("stage confirmatory is finding", [sc(stage="confirmatory")], {}, "finding", ("stage",)),
        ("stage power is finding", [sc(stage="power")], {}, "finding", ("stage",)),
        ("campaign", [sc()], {"campaign": "c1"}, "finding", ("campaign",)),
        ("parity record", [sc(parity="rec-1")], {}, "finding", ("parity_record",)),
        ("deciding check", [sc()], {"deciding_check_for": "chk"}, "finding", ("deciding_check",)),
        ("benchmark kind", [sc("benchmark")], {}, "advisory", ("benchmark_sidecar",)),
        ("validation kind", [sc("validation")], {}, "advisory", ("validation_sidecar",)),
        (
            "unstaged outcomes",
            [sc(outcomes=True)],
            {},
            "advisory",
            ("unstaged_outcomes",),
        ),
        ("spike stage", [sc(stage="spike")], {}, "advisory", ("spike_stage",)),
        ("exploration with outcomes", [sc(stage="exploration", outcomes=True)], {}, "none", ()),
        ("calibration with outcomes", [sc(stage="calibration", outcomes=True)], {}, "none", ()),
        ("no stage no outcomes", [sc()], {}, "none", ()),
        ("debug sidecar", [sc("debug")], {}, "none", ()),
        ("no sidecar", [], {}, "none", ()),
    ],
)
def test_classify_table(label, sidecars, kwargs, level, triggers) -> None:
    cls = classify(sidecars=sidecars, entries=[], config=CFG, **kwargs)
    assert cls.level == level, label
    assert cls.triggers == triggers, label


def test_classify_finding_dir_trigger(tmp_path: Path) -> None:
    cfg = PushedGateConfig(finding_dirs=("scripts/analysis",), project_dir=tmp_path)
    script = write(tmp_path / "scripts" / "analysis" / "x.py")
    assert classify(sidecars=[], entries=[script], config=cfg).triggers == ("finding_dir",)
    other = write(tmp_path / "scripts" / "explore" / "y.py")
    assert classify(sidecars=[], entries=[other], config=cfg).level == "none"


def test_classify_outputs_alone_never_triggers() -> None:
    # `[outputs]` is not an argument of classify: declared outputs are not a trigger (D4).
    cls = classify(sidecars=[sc()], entries=[], config=CFG)
    assert cls.level == "none"


@pytest.mark.parametrize(
    ("sidecars", "override", "exempt"),
    [
        ([sc(stage="spike")], "", "stage:spike"),
        ([sc(stage="spike")], "  needed for demo ", "cli:needed for demo"),
        ([sc(stage="validation")], "reason", "cli:reason"),
        ([sc(stage="exploration", outcomes=True)], "", ""),
    ],
)
def test_classify_exemption(sidecars, override, exempt) -> None:
    cls = classify(sidecars=sidecars, entries=[], config=CFG, override_reason=override)
    assert cls.exempt_reason == exempt


def test_classify_exemption_not_applied_when_level_none() -> None:
    cls = classify(sidecars=[sc(stage="exploration")], entries=[], config=CFG, override_reason="x")
    assert cls == Classification(level="none", triggers=(), exempt_reason="")


def test_smoke_stage_is_finding() -> None:
    # Smoke is not exempt and is not canonical; the gate maps it to validation (MAJOR).
    assert "smoke" not in CANONICAL_STAGES
    cls = classify(sidecars=[sc(stage="smoke")], entries=[], config=CFG)
    assert cls.level == "finding"
    assert cls.exempt_reason == ""


def test_incident_sidecar_refused(tmp_path: Path) -> None:
    """A copy of the tev_design incident sidecar shape, untracked, under scripts/analysis/."""
    repo = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(repo, tmp_path / "origin.git")
    script = write(repo / "scripts" / "analysis" / "wave1_masks.py", "print(1)\n")
    sidecar = write(
        repo / "scripts" / "analysis" / "wave1_masks.bth.toml",
        '[experiment]\nhypothesis = "masks"\nstage_name = "validation"\n\n'
        '[result_schema]\nn = "int"\n',
    )
    # The script is committed and pushed; the sidecar stays untracked, as in the incident.
    git(repo, "add", "scripts/analysis/wave1_masks.py")
    git(repo, "commit", "-q", "-m", "script")
    git(repo, "push", "-q")
    parsed = parse_sidecar(sidecar)
    cls = classify(sidecars=[parsed], entries=[script], config=CFG)
    assert cls.level == "finding"
    res = run_check(repo, [entry(script, sidecar)])
    assert res.status == "refused"
    kinds = {p.kind: p for p in res.problems}
    assert "untracked" in kinds
    assert kinds["untracked"].path == str(sidecar.resolve())


# ── Task 2: config (FR-9) ────────────────────────────────────────────────────


def test_config_defaults_without_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    cfg = load_config(tmp_path)
    assert cfg.policy == "refuse"
    assert cfg.no_remote == "warn"
    assert cfg.remote == ""
    assert cfg.finding_dirs == ()
    assert cfg.check_imports is True
    assert cfg.policy_source == "default"


def test_config_reads_table(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(
        tmp_path / ".bth.toml",
        '[run.pushed]\npolicy = "warn"\nno_remote = "refuse"\nremote = "origin"\n'
        'finding_dirs = ["./scripts/analysis/"]\ncheck_imports = false\n',
    )
    cfg = load_config(tmp_path / "scripts")
    assert cfg.policy == "warn"
    assert cfg.no_remote == "refuse"
    assert cfg.remote == "origin"
    assert cfg.finding_dirs == ("scripts/analysis",)
    assert cfg.check_imports is False
    assert cfg.policy_source == "config"
    assert cfg.project_dir == tmp_path


def test_config_unknown_key_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", '[run.pushed]\npolcy = "warn"\n')
    with pytest.raises(PushedGateConfigError, match="unknown key 'polcy'"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        '[run.pushed]\npolicy = "maybe"\n',
        "[run.pushed]\npolicy = 1\n",
        '[run.pushed]\ncheck_imports = "yes"\n',
        '[run.pushed]\nfinding_dirs = "scripts"\n',
        '[run.pushed]\nfinding_dirs = ["../escape"]\n',
        "run = 3\n",
    ],
)
def test_config_wrong_type_raises(tmp_path: Path, monkeypatch, body: str) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", body)
    with pytest.raises(PushedGateConfigError):
        load_config(tmp_path)


def test_config_env_overrides_policy(tmp_path: Path, monkeypatch) -> None:
    write(tmp_path / ".bth.toml", '[run.pushed]\npolicy = "refuse"\n')
    monkeypatch.setenv("BTH_PUSHED_POLICY", "off")
    cfg = load_config(tmp_path)
    assert cfg.policy == "off"
    assert cfg.policy_source == "env"


def test_config_invalid_env_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PUSHED_POLICY", "bogus")
    with pytest.raises(PushedGateConfigError):
        load_config(tmp_path)


def test_config_empty_env_raises(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("BTH_PUSHED_POLICY", "")
    with pytest.raises(PushedGateConfigError):
        load_config(tmp_path)


def test_config_invalid_toml_is_skipped_with_advisory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", "[run.pushed\npolicy = \n")
    cfg = load_config(tmp_path)
    assert cfg.policy == "refuse"
    assert cfg.project_dir is None
    assert cfg.advisories and "skipped" in cfg.advisories[0]


def test_matrix_unknown_config_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", "[run.pushed]\nunknown_key = true\n")
    with pytest.raises(PushedGateConfigError):
        load_config(tmp_path)
    assert PushedGateConfigError.code == BathosErrorCode.INVALID_PARAM


# ── Task 2: entry files (BLOCKER 2 rules 1-3) ────────────────────────────────


def test_entry_files_script(tmp_path: Path) -> None:
    script = write(tmp_path / "scripts" / "run.py")
    assert entry_paths(["python", "scripts/run.py", "--n", "3"], tmp_path) == [script.resolve()]


def test_entry_files_wrapper_and_uv(tmp_path: Path) -> None:
    script = write(tmp_path / "run.py")
    assert entry_paths(["uv", "run", "--no-sync", "python", "run.py"], tmp_path) == [
        script.resolve()
    ]
    assert entry_paths(["timeout", "900", "python", "run.py"], tmp_path) == [script.resolve()]


def test_dash_m_package_and_versioned_python(tmp_path: Path) -> None:
    main = write(tmp_path / "pkg" / "run" / "__main__.py")
    assert entry_paths(["python3.12", "-m", "pkg.run"], tmp_path) == [main.resolve()]
    assert entry_paths(["uv", "run", "python3.12", "-m", "pkg.run"], tmp_path) == [main.resolve()]
    mod = write(tmp_path / "pkg" / "tool.py")
    assert entry_paths(["python", "-m", "pkg.tool"], tmp_path) == [mod.resolve()]


def test_dash_m_with_py_argument_checks_module(tmp_path: Path) -> None:
    mod = write(tmp_path / "pkg" / "run.py")
    cfg = write(tmp_path / "cfg.py")
    got = entry_paths(["python", "-m", "pkg.run", "cfg.py"], tmp_path)
    assert got == [cfg.resolve(), mod.resolve()]


def test_bathos_module_is_never_an_entry(tmp_path: Path) -> None:
    write(tmp_path / "bathos" / "run.py")
    assert entry_paths(["python", "-m", "bathos.run"], tmp_path) == []


def test_entry_files_rule_three_for_pytest(tmp_path: Path) -> None:
    test_file = write(tmp_path / "tests" / "x.py", "def test_x(): pass\n")
    got = entry_paths(["uv", "run", "pytest", "tests/x.py"], tmp_path)
    assert got == [test_file.resolve()]


def test_entry_files_non_python_suffixes(tmp_path: Path) -> None:
    job = write(tmp_path / "job.slurm")
    assert entry_paths(["bash", "job.slurm"], tmp_path) == [job.resolve()]


def test_entry_files_none_for_missing(tmp_path: Path) -> None:
    assert entry_paths(["python", "missing.py"], tmp_path) == []
    assert entry_paths([], tmp_path) == []


def test_harness_run_checks_harness_not_adapter(tmp_path: Path) -> None:
    adapter = (
        Path(__file__).resolve().parents[1] / "src/bathos/harness_adapters/port_parity_adapter.py"
    )
    assert adapter.is_file()
    harness = write(tmp_path / "harness.py")
    got = entry_paths(["python", str(adapter), "harness.py"], tmp_path)
    assert got == [harness.resolve()]


def test_adjacent_sidecar(tmp_path: Path) -> None:
    script = write(tmp_path / "a.py")
    assert adjacent_sidecar(script) is None
    side = write(tmp_path / "a.bth.toml")
    assert adjacent_sidecar(script) == side


# ── Task 2: `bth submit` segments (BLOCKER 2) ────────────────────────────────


def test_parse_token_list_is_one_segment() -> None:
    segs = parse_submit_command(["bth", "run", "scripts/a.py", "--n", "1"])
    assert len(segs) == 1
    assert segs[0].is_bth_run
    assert segs[0].argv == ("scripts/a.py", "--n", "1")


def test_parse_sidecar_and_no_sidecar_read_before_dash_dash() -> None:
    segs = parse_submit_command(["bth", "run", "--sidecar", "s.bth.toml", "a.py"])
    assert segs[0].sidecar == "s.bth.toml"
    assert segs[0].argv == ("a.py",)
    segs = parse_submit_command(["bth", "run", "--no-sidecar", "a.py"])
    assert segs[0].no_sidecar and segs[0].argv == ("a.py",)
    segs = parse_submit_command(["bth", "run", "--sidecar=t.bth.toml", "a.py"])
    assert segs[0].sidecar == "t.bth.toml"


def test_parse_script_path_forms() -> None:
    assert parse_submit_command(["bth", "run", "--script-path", "x.py", "arg"])[0].argv == (
        "x.py",
        "arg",
    )
    assert parse_submit_command(["bth", "run", "--script-path=x.py"])[0].argv == ("x.py",)


def test_parse_dash_dash_starts_inner_argv() -> None:
    segs = parse_submit_command(["bth", "run", "--campaign-id", "c1", "--", "python", "x.py"])
    assert segs[0].argv == ("python", "x.py")


def test_submit_launcher_round_trip() -> None:
    """A command that the launcher builds parses back to what `bth run` receives.

    The full submit-level round trip (through build_submit_command and the node) is the wiring
    track's test; this is the parser half, which needs no wiring.
    """
    import shlex

    built = shlex.join(["bth", "run", "--sidecar", "s.bth.toml", "--", "uv", "run", "a.py", "x"])
    segs = parse_submit_command([built])
    assert len(segs) == 1 and segs[0].is_bth_run
    assert segs[0].sidecar == "s.bth.toml"
    assert segs[0].argv == ("uv", "run", "a.py", "x")


def test_parse_multiline_string_segments() -> None:
    segs = parse_submit_command(["python a.py\nbth run b.py"])
    assert len(segs) == 2
    assert not segs[0].is_bth_run and segs[0].argv == ("python", "a.py")
    assert segs[1].is_bth_run and segs[1].argv == ("b.py",)


def test_parse_operators_and_redirection() -> None:
    segs = parse_submit_command(["python a.py && python b.py || python c.py ; python d.py | tee x"])
    assert [s.argv[-1] for s in segs] == ["a.py", "b.py", "c.py", "d.py", "x"]
    segs = parse_submit_command(["python a.py 2>&1"])
    # W4: redirections are removed with their targets, so only the command remains.
    assert len(segs) == 1 and segs[0].argv == ("python", "a.py")


def test_parse_backslash_continuation_and_comment() -> None:
    segs = parse_submit_command(["bth run \\\n  a.py  # trailing; comment && not a split"])
    assert len(segs) == 1
    assert segs[0].is_bth_run and segs[0].argv == ("a.py",)


def test_parse_quoted_operator_is_not_split() -> None:
    segs = parse_submit_command(["python -c 'import sys; print(1)' && python b.py"])
    assert len(segs) == 2
    assert segs[0].argv == ("python", "-c", "import sys; print(1)")


def test_parse_empty_segments_dropped() -> None:
    assert parse_submit_command([" ; \n"]) == []


# ── Task 3: check (FR-2, FR-4, FR-12, FR-13) ─────────────────────────────────


def test_matrix_pushed(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj", {"scripts/run.py": "import helper\n", "scripts/helper.py": ""}
    )
    add_origin(repo, tmp_path / "origin.git")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "passed"
    assert res.problems == ()
    assert res.branch == "main"
    assert res.remote_ref == "refs/remotes/origin/main"
    assert res.head_sha == git(repo, "rev-parse", "HEAD")


def test_matrix_unpushed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/extra.txt", "x")
    commit_all(repo)
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    assert statuses(res) == {"head_not_pushed"}
    hint = res.problems[0].hint
    # A default branch is never pushed: the commit goes to a new branch.
    assert "HEAD:refs/heads/bth-run-" in hint and "push -u origin main" not in hint


def test_matrix_unpushed_advisory_warns(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/more.py")
    commit_all(repo)
    res = run_check(repo, [entry(repo / "scripts/run.py")], level="advisory")
    assert res.status == "warned"


def test_matrix_detached(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    git(repo, "checkout", "-q", "--detach")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "passed"
    assert res.branch == ""
    write(repo / "scripts/after.py")
    commit_all(repo)
    git(repo, "checkout", "-q", "--detach")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    hint = res.problems[0].hint
    assert "branch bth-run-" in hint


def test_matrix_dirty_import(tmp_path: Path) -> None:
    """A sibling import in scripts/analysis/ that is untracked, and one that is ignored."""
    repo = make_repo(
        tmp_path / "proj",
        {"scripts/analysis/run.py": "import helper\nimport gen\n", ".gitignore": "gen.py\n"},
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/analysis/helper.py", "y = 2\n")  # untracked
    write(repo / "scripts/analysis/gen.py", "z = 3\n")  # ignored
    res = run_check(repo, [entry(repo / "scripts/analysis/run.py")])
    assert res.status == "refused"
    by_path = {p.path: p for p in res.problems if p.kind == "untracked"}
    helper = str((repo / "scripts/analysis/helper.py").resolve())
    gen = str((repo / "scripts/analysis/gen.py").resolve())
    assert helper in by_path and gen in by_path
    assert "git-ignored" in by_path[gen].hint
    assert "--bth-allow-unpushed-reason" in by_path[gen].hint
    assert "check_imports" not in by_path[gen].hint


def test_matrix_modified_import(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj", {"scripts/run.py": "import helper\n", "scripts/helper.py": "a\n"}
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/helper.py", "b\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    assert {p.kind for p in res.problems} == {"modified"}


def test_matrix_untracked_sidecar(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    side = write(repo / "scripts/run.bth.toml", '[experiment]\nhypothesis = "h"\n')
    res = run_check(repo, [entry(repo / "scripts/run.py", side)])
    assert res.status == "refused"
    assert statuses(res) == {"untracked"}
    assert res.problems[0].path == str(side.resolve())


def test_matrix_no_remote(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "no_remote"
    assert res.problems == ()


def test_no_remote_refuse_and_on_host(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    cfg = PushedGateConfig(no_remote="refuse")
    assert run_check(repo, [entry(repo / "scripts/run.py")], cfg=cfg).status == "refused"
    assert (
        run_check(repo, [entry(repo / "scripts/run.py")], cfg=cfg, level="advisory").status
        == "warned"
    )
    res = run_check(repo, [entry(repo / "scripts/run.py")], on_host=True)
    assert res.status == "refused"
    assert statuses(res) == {"unverifiable"}


def test_unborn_head_follows_no_remote(no_remote_repo: Path) -> None:
    script = write(no_remote_repo / "scripts" / "run.py", "x = 1\n")
    res = run_check(no_remote_repo, [entry(script)])
    assert res.status == "no_remote"
    assert res.head_sha == ""


def test_script_outside_git(tmp_path: Path) -> None:
    script = write(tmp_path / "loose" / "run.py", "x = 1\n")
    res = run_check(tmp_path / "loose", [entry(script)])
    assert res.status == "refused"
    assert statuses(res) == {"outside_repo"}
    res_advisory = run_check(tmp_path / "loose", [entry(script)], level="advisory")
    assert res_advisory.status == "warned"


def test_outside_git_on_host_is_unverifiable(tmp_path: Path) -> None:
    script = write(tmp_path / "loose" / "run.py", "x = 1\n")
    res = run_check(tmp_path / "loose", [entry(script)], on_host=True)
    assert res.status == "refused"
    assert statuses(res) == {"unverifiable"}


def test_policy_off_makes_no_git_call(tmp_path: Path, monkeypatch) -> None:
    calls: list = []
    import bathos.pushed_gate as pg

    monkeypatch.setattr(pg, "_git", lambda *a, **_k: calls.append(a) or (0, b"", b""))
    script = write(tmp_path / "run.py")
    res = run_check(tmp_path, [entry(script)], cfg=PushedGateConfig(policy="off"))
    assert res.status == "off"
    assert calls == []


def test_policy_warn_downgrades_problems(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/x.py")
    commit_all(repo)
    res = run_check(repo, [entry(repo / "scripts/run.py")], cfg=PushedGateConfig(policy="warn"))
    assert res.status == "warned"


def test_submodule_pushed_passes(tmp_path: Path) -> None:
    sub_origin = tmp_path / "sub-origin.git"
    sub = make_repo(tmp_path / "sub", {"run.py": "x = 1\n"})
    add_origin(sub, sub_origin)
    proj = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(proj, tmp_path / "origin.git")
    git(proj, "submodule", "add", "-q", str(sub_origin), "sub")
    commit_all(proj, "add submodule")
    git(proj, "push", "-q")
    res = run_check(proj, [entry(proj / "sub" / "run.py")])
    assert res.status == "passed", res.problems


def test_submodule_gitlink_mismatch_refused(tmp_path: Path) -> None:
    sub_origin = tmp_path / "sub-origin.git"
    sub = make_repo(tmp_path / "sub", {"run.py": "x = 1\n"})
    add_origin(sub, sub_origin)
    proj = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(proj, tmp_path / "origin.git")
    git(proj, "submodule", "add", "-q", str(sub_origin), "sub")
    commit_all(proj, "add submodule")
    git(proj, "push", "-q")
    # A newer sub commit, pushed in the submodule, but the superproject gitlink is not updated.
    write(proj / "sub" / "extra.py")
    commit_all(proj / "sub", "sub change")
    git(proj / "sub", "push", "-q")
    res = run_check(proj, [entry(proj / "sub" / "run.py")])
    assert res.status == "refused"
    assert statuses(res) == {"gitlink_mismatch"}


def test_entry_inside_submodule_gitlink_mismatch_refused(tmp_path: Path) -> None:
    sub_origin = tmp_path / "sub-origin.git"
    sub = make_repo(tmp_path / "sub", {"scripts/run.py": "x = 1\n"})
    add_origin(sub, sub_origin)
    proj = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(proj, tmp_path / "origin.git")
    git(proj, "submodule", "add", "-q", str(sub_origin), "sub")
    commit_all(proj, "add submodule")
    git(proj, "push", "-q")
    write(proj / "sub" / "scripts" / "more.py")
    commit_all(proj / "sub", "sub change")
    git(proj / "sub", "push", "-q")
    res = run_check(proj, [entry(proj / "sub" / "scripts" / "run.py")])
    assert "gitlink_mismatch" in statuses(res)


def test_matrix_shallow(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, origin)
    clone = tmp_path / "shallow"
    subprocess.run(
        ["git", *_GIT_ID, "clone", "-q", "--depth", "1", f"file://{origin}", str(clone)],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert run_check(clone, [entry(clone / "scripts/run.py")]).status == "passed"
    write(clone / "scripts/new.py")
    commit_all(clone, "local")
    res = run_check(clone, [entry(clone / "scripts/run.py")])
    assert res.status == "refused"
    assert " fetch --unshallow" in res.problems[0].hint


def test_matrix_remote_name_filter(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    # C1: any remote's ref counts for "pushed". config.remote narrows only the --contains step,
    # so HEAD (pushed to origin) is head_not_pushed for upstream, never no_remote.
    cfg = PushedGateConfig(remote="upstream")
    res = run_check(repo, [entry(repo / "scripts/run.py")], cfg=cfg)
    assert res.status == "refused"
    assert "head_not_pushed" in statuses(res)
    assert "no_remote" not in statuses(res)


def test_check_import_closure_disabled(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "import helper\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/helper.py")  # untracked, but not imported-checked
    res = run_check(
        repo, [entry(repo / "scripts/run.py")], cfg=PushedGateConfig(check_imports=False)
    )
    assert res.status == "passed"


def test_dirty_tree_for_run_with_no_entry(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "README.md", "changed\n")
    res = check([], cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert statuses(res) == {"dirty_tree"}
    assert res.untracked_unchecked is True


def test_no_entry_outside_git_is_no_remote_or_unverifiable(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    res = check([], cwd=loose, config=CFG, level="finding", on_host=False)
    assert res.status == "no_remote"
    res_host = check([], cwd=loose, config=CFG, level="finding", on_host=True)
    assert res_host.status == "refused"
    assert statuses(res_host) == {"unverifiable"}


def test_git_failure_is_never_pushed(tmp_path: Path, monkeypatch) -> None:
    import bathos.pushed_gate as pg

    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")

    def boom(*_a, **_k):
        raise pg._GitError("simulated git failure")

    monkeypatch.setattr(pg, "_git", boom)
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status != "passed"
    assert "git_error" in statuses(res)


# ── Task 3: digest and attestation (FR-7) ────────────────────────────────────


def _project_with_import(root: Path) -> Path:
    write(root / ".bth.toml", "[run]\n")
    write(root / "scripts" / "run.py", "import helper\n")
    write(root / "scripts" / "helper.py", "y = 2\n")
    return root


def test_digest_equal_without_git(tmp_path: Path) -> None:
    proj = _project_with_import(tmp_path / "proj")
    git(proj, "init", "-q", "-b", "main")
    commit_all(proj)
    copy = tmp_path / "copy"
    shutil.copytree(proj, copy, ignore=shutil.ignore_patterns(".git"))
    e_proj = entry(proj / "scripts" / "run.py")
    e_copy = entry(copy / "scripts" / "run.py")
    assert entry_digest(e_proj, cwd=proj, config=CFG) == entry_digest(e_copy, cwd=copy, config=CFG)


def test_digest_changes_with_sidecar(tmp_path: Path) -> None:
    proj = _project_with_import(tmp_path / "proj")
    s1 = write(proj / "a.bth.toml", "[experiment]\n")
    s2 = write(proj / "b.bth.toml", "[experiment]\nhypothesis = 'x'\n")
    script = write(proj / "scripts" / "run.py")
    d1 = entry_digest(entry(script, s1), cwd=proj, config=CFG)
    d2 = entry_digest(entry(script, s2), cwd=proj, config=CFG)
    assert d1[0] == d2[0] and d1[1] != d2[1]


def test_attestation_roundtrip() -> None:
    entries = {
        "scripts/a.py": Attested("d" * 64, "finding", "passed", "", "f" * 40),
        "scripts/b.py": Attested("e" * 64, "advisory", "warned", "", "f" * 40),
    }
    value = encode_attestation(entries)
    assert value.startswith("v1:")
    assert "=" not in value and " " not in value
    assert decode_attestation(value) == entries


@pytest.mark.parametrize(
    "value",
    ["", "v2:abc", "v1:!!!", "garbage", "v1:" + "A" * 10],
)
def test_decode_rejects_malformed(value: str) -> None:
    assert decode_attestation(value) is None


def test_attestation_match_and_mismatch(tmp_path: Path) -> None:
    proj = _project_with_import(tmp_path / "proj")
    git(proj, "init", "-q", "-b", "main")
    commit_all(proj)
    script = proj / "scripts" / "run.py"
    e = entry(script)
    rel, digest = entry_digest(e, cwd=proj, config=CFG)
    value = encode_attestation({rel: Attested(digest, "finding", "passed", "", "a" * 40)})
    assert match_attestation(value, [e], cwd=proj, level="finding", config=CFG) is not None
    write(proj / "scripts" / "helper.py", "y = 3\n")
    assert match_attestation(value, [e], cwd=proj, level="finding", config=CFG) is None


def test_attestation_weaker_entry_not_skipped(tmp_path: Path) -> None:
    proj = _project_with_import(tmp_path / "proj")
    script = proj / "scripts" / "run.py"
    e = entry(script)
    rel, digest = entry_digest(e, cwd=proj, config=CFG)
    advisory = encode_attestation({rel: Attested(digest, "advisory", "passed", "", "")})
    assert match_attestation(advisory, [e], cwd=proj, level="finding", config=CFG) is None
    assert match_attestation(advisory, [e], cwd=proj, level="advisory", config=CFG) is not None
    warned = encode_attestation({rel: Attested(digest, "finding", "warned", "", "")})
    assert match_attestation(warned, [e], cwd=proj, level="finding", config=CFG) is None
    relaxed = PushedGateConfig(policy="warn")
    assert match_attestation(warned, [e], cwd=proj, level="finding", config=relaxed) is not None
    no_remote = encode_attestation({rel: Attested(digest, "finding", "no_remote", "", "")})
    # Default no_remote = "warn" accepts a no_remote status; no_remote = "refuse" does not.
    assert match_attestation(no_remote, [e], cwd=proj, level="finding", config=CFG) is not None
    strict = PushedGateConfig(no_remote="refuse")
    assert match_attestation(no_remote, [e], cwd=proj, level="finding", config=strict) is None


def test_attestation_missing_entry_not_skipped(tmp_path: Path) -> None:
    proj = _project_with_import(tmp_path / "proj")
    e = entry(proj / "scripts" / "run.py")
    value = encode_attestation({"other.py": Attested("0" * 64, "finding", "passed", "", "")})
    assert match_attestation(value, [e], cwd=proj, level="finding", config=CFG) is None
    assert match_attestation(value, [], cwd=proj, level="finding", config=CFG) is None


# ── Task 3: record and refusal (FR-10, FR-11) ────────────────────────────────


def test_gate_record_fields_local(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    rec = gate_record(cls, CFG, result=res, node_sha=res.head_sha, node_sha_source="git")
    assert rec["v"] == 1 and rec["level"] == "finding" and rec["status"] == "passed"
    assert rec["triggers"] == ["stage"]
    assert rec["checked_by"] == "local"
    assert rec["head_match"] == "verified"
    assert rec["policy"] == "refuse" and rec["policy_source"] == "default"
    assert rec["problems"] == []
    for key in (
        "exempt_reason",
        "head_sha",
        "node_sha",
        "branch",
        "remote_ref",
        "untracked_unchecked",
        "external_files",
        "dynamic_sites",
        "parse_errors",
    ):
        assert key in rec


def test_gate_record_attested_takes_weakest_status() -> None:
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="")
    att = {
        "a.py": Attested("d", "finding", "passed", "", "1" * 40),
        "b.py": Attested("e", "finding", "warned", "", "2" * 40),
    }
    rec = gate_record(cls, CFG, attested=att, node_sha="2" * 40, node_sha_source="provenance")
    assert rec["status"] == "warned"
    assert rec["checked_by"] == "attestation"
    assert rec["head_sha"] == "2" * 40
    assert rec["head_match"] == "claimed"


def test_gate_record_exempt_and_off() -> None:
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="cli:why")
    rec = gate_record(cls, CFG)
    assert rec["status"] == "exempt" and rec["exempt_reason"] == "cli:why"
    rec_off = gate_record(
        Classification(level="advisory", triggers=("benchmark_sidecar",), exempt_reason=""),
        PushedGateConfig(policy="off"),
    )
    assert rec_off["status"] == "off"


def test_gate_record_differs_when_node_sha_differs() -> None:
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="")
    att = {"a.py": Attested("d", "finding", "passed", "", "1" * 40)}
    rec = gate_record(cls, CFG, attested=att, node_sha="9" * 40, node_sha_source="git")
    assert rec["head_match"] == "differs"


def test_refusal_payload_names_flag_except_attestation_conflict() -> None:
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="")
    record = gate_record(cls, CFG)
    record["problems"] = [
        {
            "kind": "head_not_pushed",
            "path": "",
            "repo": "",
            "detail": "main",
            "hint": "git push -u origin main",
        }
    ]
    payload = refusal_payload(record)
    assert payload["error_code"] == "unpushed_run_code"
    assert "git push -u origin main" in payload["resolution_hint"]
    assert "--bth-allow-unpushed-reason" in payload["resolution_hint"]
    assert payload["pushed_gate"] is record

    record["problems"] = [
        {
            "kind": "attestation_conflict",
            "path": "",
            "repo": "",
            "detail": "",
            "hint": "submit the two invocations separately",
        }
    ]
    payload = refusal_payload(record)
    assert payload["resolution_hint"] == "submit the two invocations separately"
    assert "--bth-allow-unpushed-reason" not in payload["resolution_hint"]


def test_unpushed_run_code_error_code_registered() -> None:
    from bathos.errors import RESOLUTION_HINTS

    assert BathosErrorCode.UNPUSHED_RUN_CODE.value == "unpushed_run_code"
    assert RESOLUTION_HINTS[BathosErrorCode.UNPUSHED_RUN_CODE]


def test_no_remote_notice_prints_once(capsys) -> None:
    import bathos.pushed_gate as pg

    assert pg.emit_no_remote_notice() is True
    assert pg.emit_no_remote_notice() is False
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.count("note: pushed-gate: no remote-tracking ref") == 1


# ═══════════════════════════════════════════════════════════════════════════
# Review round 1 (fix round on 01ef5e44). One group per review id.
# ═══════════════════════════════════════════════════════════════════════════


import bathos.pushed_gate as pg  # noqa: E402

# ── C1: no_remote is decided from any remote ref; config.remote only filters step 5 ─


def test_c1_configured_remote_without_refs_is_head_not_pushed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/run.py", "x = 2\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")], cfg=PushedGateConfig(remote="upstream"))
    assert res.status == "refused"
    assert {"modified", "head_not_pushed"} <= statuses(res)


# ── C2: bth run options after the script are read; inner argv drops them ─────


def test_c2_sidecar_after_script_is_read() -> None:
    segs = parse_submit_command(["bth", "run", "train.py", "--sidecar", "v.bth.toml"])
    assert segs[0].sidecar == "v.bth.toml"
    assert segs[0].argv == ("train.py",)
    segs = parse_submit_command(["bth run train.py --sidecar v.bth.toml"])
    assert segs[0].sidecar == "v.bth.toml" and segs[0].argv == ("train.py",)
    segs = parse_submit_command(["bth", "run", "--script-path", "x.py", "--no-sidecar", "a"])
    assert segs[0].no_sidecar and segs[0].argv == ("x.py", "a")


def test_c2_campaign_and_gate_options_are_read_anywhere_before_dash_dash() -> None:
    segs = parse_submit_command(
        [
            "bth",
            "run",
            "a.py",
            "--campaign-id",
            "c9",
            "--deciding-check-for",
            "chk",
            "--bth-allow-unpushed-reason",
            "demo",
            "--",
            "--sidecar",
            "x",
        ]
    )
    seg = segs[0]
    assert (seg.campaign, seg.deciding_check_for, seg.allow_unpushed_reason) == (
        "c9",
        "chk",
        "demo",
    )
    assert seg.sidecar == ""
    assert seg.argv == ("a.py", "--sidecar", "x")


PARSER_CASES = [
    ["bth", "run", "train.py", "--sidecar", "v.bth.toml"],
    ["bth", "run", "--sidecar", "v.bth.toml", "train.py", "--n", "3"],
    ["bth", "run", "train.py", "--", "--sidecar", "x"],
    ["bth", "run", "--script-path", "x.py", "a", "--bth-seed", "4"],
    ["bth", "run", "--no-sidecar", "a.py", "--allow-stale", "--bth-pristine", "b"],
    ["bth", "run", "a.py", "--campaign-id", "c1", "--tags", "t1", "--tags", "t2"],
    ["bth", "run", "--sidecar=v.bth.toml", "--catalog-dir", "/x", "train.py"],
]


@pytest.mark.parametrize("tokens", PARSER_CASES)
def test_c2_parser_matches_real_cyclopts_app(tokens) -> None:
    """The gate's parse and the real `bth run` app bind the same script, args and sidecar."""
    from bathos.cli_cyclopts import app

    _cmd, bound, _ign = app.parse_args(tokens[1:], exit_on_error=False, print_error=False)
    args = dict(bound.arguments)
    script = args.get("script_path")
    expected = ((script,) if script else ()) + tuple(args.get("args", ()))
    (seg,) = parse_submit_command(tokens)
    assert seg.argv == expected
    assert seg.sidecar == (args.get("sidecar") or "")
    assert seg.no_sidecar == bool(args.get("no_sidecar", False))


# ── C3: option lists are checked against the real app, both directions ──────


def _app_bth_run_names() -> tuple[set[str], set[str]]:
    """(value options, flag options) of the real `bth run` app, primary names only.

    A bool option's first name is its positive form; its `--no-...` negation is not listed.
    `--empty-*` companions of list options are left out (C3).
    """
    from bathos.cli_cyclopts import app

    values: set[str] = set()
    flags: set[str] = set()
    for arg in app["run"].assemble_argument_collection(parse_docstring=False):
        if not arg.names or arg.names[0] == "ARGS" or arg.names[0].startswith("--empty-"):
            continue
        if arg.hint is bool:
            flags.add(arg.names[0])
        else:
            values.add(arg.names[0])
    return values, flags


def test_c3_value_options_match_the_app_both_ways() -> None:
    app_values, _ = _app_bth_run_names()
    # `--bth-allow-unpushed-reason` is a real `bth run` option since the gate was wired into the
    # run path (run_cli_tool), so the gate's set is the app's set with _GATE_ONLY_VALUE_OPTS added.
    assert set(pg._GATE_ONLY_VALUE_OPTS) == {"--bth-allow-unpushed-reason"}
    gate_values = set(pg._BTH_RUN_VALUE_OPTS) | set(pg._GATE_ONLY_VALUE_OPTS)
    assert gate_values == app_values, gate_values ^ app_values


def test_c3_flag_options_match_the_app_both_ways() -> None:
    _, app_flags = _app_bth_run_names()
    assert set(pg._BTH_RUN_FLAG_OPTS) == app_flags


# ── W1: finding_dirs normalisation; "." means every script ──────────────────


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("scripts//analysis", "scripts/analysis"),
        ("./scripts/analysis/", "scripts/analysis"),
        ("scripts/./analysis", "scripts/analysis"),
        (".", "."),
    ],
)
def test_w1_finding_dirs_normalised(tmp_path: Path, monkeypatch, raw: str, norm: str) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", f"[run.pushed]\nfinding_dirs = [{raw!r}]\n".replace("'", '"'))
    assert load_config(tmp_path).finding_dirs == (norm,)


@pytest.mark.parametrize("bad", ["/abs/path", "../up", "scripts/../../x", ""])
def test_w1_finding_dirs_rejects_absolute_and_parent(tmp_path: Path, monkeypatch, bad: str) -> None:
    monkeypatch.delenv("BTH_PUSHED_POLICY", raising=False)
    write(tmp_path / ".bth.toml", f'[run.pushed]\nfinding_dirs = ["{bad}"]\n')
    with pytest.raises(PushedGateConfigError):
        load_config(tmp_path)


def test_w1_dot_finding_dir_matches_every_script(tmp_path: Path) -> None:
    cfg = PushedGateConfig(finding_dirs=(".",), project_dir=tmp_path)
    script = write(tmp_path / "anywhere" / "x.py")
    assert classify(sidecars=[], entries=[script], config=cfg).triggers == ("finding_dir",)


# ── W2: entry_files returns Entry objects that carry via_module ─────────────


def test_w2_entry_files_return_entries_with_via_module(tmp_path: Path) -> None:
    write(tmp_path / "lib" / "jobs" / "run.py")
    write(tmp_path / "lib" / "helper.py")
    ents = entry_files(["python", "-m", "jobs.run"], tmp_path / "lib")
    assert len(ents) == 1 and isinstance(ents[0], Entry)
    assert ents[0].via_module is True
    (script,) = entry_files(["python", "helper.py"], tmp_path / "lib")
    assert script.via_module is False


# ── W3: spike exemption only when no effective sidecar declares a finding stage ─


def test_w3_spike_does_not_exempt_a_finding_stage() -> None:
    cls = classify(sidecars=[sc(stage="spike"), sc(stage="validation")], entries=[], config=CFG)
    assert cls.level == "finding"
    assert cls.exempt_reason == ""


def test_w3_spike_alone_still_exempt() -> None:
    cls = classify(sidecars=[sc(stage="spike")], entries=[], config=CFG)
    assert (cls.level, cls.exempt_reason) == ("advisory", "stage:spike")


# ── W4: parentheses and redirections do not swallow the script ──────────────


def test_w4_subshell_and_redirection_keep_the_script() -> None:
    (seg,) = parse_submit_command(["(cd . && bth run new.py)"])[-1:]
    assert seg.is_bth_run and seg.argv == ("new.py",)
    (seg,) = parse_submit_command(["bth run new.py>log"])
    assert seg.argv == ("new.py",)
    (seg,) = parse_submit_command(["bth run new.py 2>&1"])
    assert seg.argv == ("new.py",)


def test_w4_ansi_quote_does_not_swallow_the_next_command() -> None:
    segs = parse_submit_command(["echo $'it\\'s' ; bth run a.py"])
    assert len(segs) == 2
    assert segs[1].is_bth_run and segs[1].argv == ("a.py",)


# ── W5: a no_remote refusal carries a problem, the hint and the override flag ─


def test_w5_no_remote_refuse_names_a_problem(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    cfg = PushedGateConfig(no_remote="refuse")
    res = run_check(repo, [entry(repo / "scripts/run.py")], cfg=cfg)
    assert res.status == "refused"
    assert statuses(res) == {"no_remote"}
    payload = refusal_payload(
        gate_record(
            Classification(level="finding", triggers=("stage",), exempt_reason=""), cfg, result=res
        )
    )
    assert "--bth-allow-unpushed-reason" in payload["resolution_hint"]
    assert payload["error"].endswith("no_remote")


# ── W6: remediation commands are complete, quoted, and run from any directory ─


def _run_hint_commands(hint: str, cwd: Path) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Gate Test",
        "GIT_AUTHOR_EMAIL": "g@example.invalid",
        "GIT_COMMITTER_NAME": "Gate Test",
        "GIT_COMMITTER_EMAIL": "g@example.invalid",
    }
    for line in hint.splitlines():
        if line.startswith("git -C "):
            subprocess.run(
                ["bash", "-c", line], cwd=cwd, check=True, env=env, capture_output=True, text=True
            )


def test_w6_remediation_commands_publish_every_file(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "import helper\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts" / "helper.py", "y = 1\n")
    write(repo / "scripts" / "a b.py", "z = 1\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    hint = refusal_payload(
        gate_record(
            Classification(level="finding", triggers=("stage",), exempt_reason=""), CFG, result=res
        )
    )["resolution_hint"]
    _run_hint_commands(hint, tmp_path)  # cwd is not the repository
    again = run_check(repo, [entry(repo / "scripts/run.py")])
    assert again.status == "passed", again.problems


def test_w6_detached_remediation_creates_a_branch_and_pushes(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts" / "more.py", "y = 1\n")
    commit_all(repo)  # HEAD is now a commit no remote has
    git(repo, "checkout", "-q", "--detach")
    write(repo / "scripts" / "new.py", "y = 1\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    hint = res.problems[0].hint
    assert "git -C " in hint and "branch bth-run-" in hint
    _run_hint_commands(hint, tmp_path)
    assert run_check(repo, [entry(repo / "scripts/run.py")]).status == "passed"


def test_w6_untracked_hint_names_files_with_shell_quoting(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts" / "a b.py", "y = 1\n")  # untracked entry with a space in its name
    res = run_check(repo, [entry(repo / "scripts" / "a b.py")])
    lines = [ln for ln in res.problems[0].hint.splitlines() if ln.startswith("git -C ")]
    assert any("'scripts/a b.py'" in ln for ln in lines)


# ── W7: attestation, names and nesting never crash the gate ─────────────────


def test_w7_deeply_nested_attestation_is_refused_not_raised() -> None:
    import base64
    import zlib

    raw = b"[" * 200_000 + b"]" * 200_000
    value = "v1:" + base64.urlsafe_b64encode(zlib.compress(raw)).decode().rstrip("=")
    assert decode_attestation(value) is None


def test_w7_oversize_attestation_is_refused_not_expanded() -> None:
    import base64
    import zlib

    # Valid version-1 JSON, padded past the cap: only the size bound can refuse it.
    raw = b'{"v":1,"entries":{},"pad":"' + b"x" * (8 << 20) + b'"}'
    value = "v1:" + base64.urlsafe_b64encode(zlib.compress(raw)).decode().rstrip("=")
    assert decode_attestation(value) is None


def test_w7_newline_in_pushed_filename_passes(tmp_path: Path) -> None:
    """A checked file whose name holds a newline is hashed by path, not by a stdin line."""
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    weird = write(repo / "scripts" / "h\nx.bth.toml", '[experiment]\nhypothesis = "h"\n')
    commit_all(repo)
    add_origin(repo, tmp_path / "origin.git")
    res = check(
        [Entry(repo / "scripts/run.py", sidecar=weird)],
        cwd=repo,
        config=CFG,
        level="finding",
        on_host=False,
    )
    assert res.status == "passed", res.problems


def test_w7_non_utf8_filename_does_not_crash(tmp_path: Path) -> None:
    """A checked sidecar whose name is not UTF-8 gets a digest, not a UnicodeError."""
    proj = tmp_path / "proj"
    write(proj / ".bth.toml", "[run]\n")
    write(proj / "run.py", "x = 1\n")
    bad = proj / os.fsdecode(b"bad\xffname.bth.toml")
    write(bad, '[experiment]\nhypothesis = "h"\n')
    rel, digest = entry_digest(Entry(proj / "run.py", sidecar=bad), cwd=proj, config=CFG)
    assert rel == "run.py" and len(digest) == 64


def test_w8_untracked_sidecar_refused_without_entry(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"README.md": "x\n"})
    add_origin(repo, tmp_path / "origin.git")
    side = write(repo / "run.bth.toml", '[experiment]\nhypothesis = "h"\n')
    res = check([], cwd=repo, config=CFG, level="finding", on_host=False, sidecar=side)
    assert res.status == "refused"
    assert statuses(res) == {"untracked"}


# ── C4: -m resolves under cwd, cwd/src and discovered roots; all option forms ─


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-m", "pkg.run", "cfg.py"],
        ["python", "-mpkg.run", "cfg.py"],
        ["python", "-um", "pkg.run", "cfg.py"],
        ["python", "-u", "-m", "pkg.run", "cfg.py"],
        ["python", "--module", "pkg.run", "cfg.py"],
        ["uv", "run", "python", "-m", "pkg.run", "cfg.py"],
        ["uv", "run", "--module", "pkg.run", "cfg.py"],
        ["uv", "run", "--module=pkg.run", "cfg.py"],
    ],
)
def test_c4_module_found_in_src_layout(tmp_path: Path, argv) -> None:
    mod = write(tmp_path / "src" / "pkg" / "run.py")
    write(tmp_path / "cfg.py")
    ents = entry_files(argv, tmp_path)
    assert [e.path for e in ents if e.via_module] == [mod.resolve()], argv


# ── C5: a package __init__ that -m executes is part of the closure and digest ─


def test_c5_editing_package_init_refuses_a_pushed_module_run(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj",
        {"pkg/__init__.py": "x = 1\n", "pkg/run.py": "y = 1\n"},
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "pkg" / "__init__.py", "x = 2\n")
    (ent,) = [e for e in entry_files(["python", "-m", "pkg.run"], repo) if e.via_module]
    res = check([ent], cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert statuses(res) == {"modified"}


def test_c5_digest_changes_when_package_init_changes(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    write(proj / ".bth.toml", "[run]\n")
    write(proj / "pkg" / "__init__.py", "x = 1\n")
    write(proj / "pkg" / "run.py", "y = 1\n")
    (ent,) = [e for e in entry_files(["python", "-m", "pkg.run"], proj) if e.via_module]
    before = entry_digest(ent, cwd=proj, config=CFG)
    write(proj / "pkg" / "__init__.py", "x = 2\n")
    assert entry_digest(ent, cwd=proj, config=CFG) != before


# ── C6, C7: git is not steered by replace, graft or ceiling environment ─────


def test_c6_replace_ref_does_not_make_unpushed_head_pushed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/more.py")
    commit_all(repo)
    origin_main = git(repo, "rev-parse", "origin/main")
    git(repo, "replace", "--graft", origin_main, "HEAD")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused" and "head_not_pushed" in statuses(res)


def test_c6_graft_file_does_not_make_unpushed_head_pushed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/more.py")
    commit_all(repo)
    head = git(repo, "rev-parse", "HEAD")
    origin_main = git(repo, "rev-parse", "origin/main")
    write(repo / ".git" / "info" / "grafts", f"{origin_main} {head}\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused" and "head_not_pushed" in statuses(res)


def test_c7a_ceiling_directories_do_not_hide_the_repository(tmp_path: Path, monkeypatch) -> None:
    # The changed file is below the ceiling, so git run from its folder cannot find the repository.
    repo = make_repo(
        tmp_path / "proj",
        {"scripts/t.py": "import sub.helper\n", "sub/helper.py": "y = 1\n"},
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "sub" / "helper.py", "y = 2\n")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(repo))
    res = run_check(repo, [entry(repo / "scripts/t.py")])
    assert res.status == "refused" and "modified" in statuses(res)


def test_c7b_broken_gitfile_is_git_error(tmp_path: Path) -> None:
    """A nested checkout whose .git file points nowhere is a git error, not 'outside git'."""
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts" / "vendor" / "mod.py", "z = 1\n")
    write(repo / "scripts" / "vendor" / ".git", "gitdir: /nonexistent/nowhere\n")
    res = check(
        [Entry(repo / "scripts" / "vendor" / "mod.py")],
        cwd=repo / "scripts" / "vendor",
        config=CFG,
        level="finding",
        on_host=False,
    )
    assert res.status == "refused"
    assert statuses(res) == {"git_error"}


def test_c7c_missing_head_object_is_git_error_not_no_remote(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/more.py")
    commit_all(repo)
    head = git(repo, "rev-parse", "HEAD")
    obj = repo / ".git" / "objects" / head[:2] / head[2:]
    obj.unlink()
    write(repo / "scripts/run.py", "x = 2\n")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused"
    assert "git_error" in statuses(res)


# ── W9: the surviving mutants, each with a test that fails without it ─────────


def test_w9_symref_to_local_branch_is_not_a_remote_ref(tmp_path: Path) -> None:
    """Step 3: a symref alone under refs/remotes/ is not a remote-tracking ref."""
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/main")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "no_remote"


def test_w9_symref_does_not_count_as_containing_head(tmp_path: Path) -> None:
    """Step 5: a symref that contains HEAD does not make an unpushed HEAD pushed."""
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts/more.py")
    commit_all(repo)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/main")
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused" and "head_not_pushed" in statuses(res)


def test_w9_git_dir_environment_is_scrubbed(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    other = make_repo(tmp_path / "other", {"a.txt": "x\n"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "passed", res.problems


def test_w9_timeout_is_git_error_with_a_fake_git(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})

    def hang(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)

    monkeypatch.setattr(pg.subprocess, "run", hang)
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused" and statuses(res) == {"git_error"}


def test_w9_missing_git_binary_is_git_error(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})

    def missing(*_a, **_k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(pg.subprocess, "run", missing)
    res = run_check(repo, [entry(repo / "scripts/run.py")])
    assert res.status == "refused" and statuses(res) == {"git_error"}


def test_w9_failing_toplevel_is_git_error(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    write(proj / "scripts" / "run.py", "x = 1\n")
    write(proj / ".git", "gitdir: /nowhere\n")  # metadata present, git cannot use it
    res = run_check(proj, [entry(proj / "scripts/run.py")])
    assert res.status != "passed"
    assert "git_error" in statuses(res)


# ── C10 / W7: names the OS refuses never raise from the gate ────────────────


def test_c10_overlong_python_c_argument_is_no_entry(tmp_path: Path) -> None:
    assert entry_paths(["python", "-c", "x" * 300], tmp_path) == []
    assert entry_paths(["bash", "-c", "a" * 5000], tmp_path) == []


# ── S1: an attested exempt skip keeps its reason ─────────────────────────────


def test_s1_attested_exempt_keeps_reason() -> None:
    cls = Classification(level="finding", triggers=("stage",), exempt_reason="")
    att = {"a.py": Attested("d", "finding", "exempt", "cli:demo", "")}
    rec = gate_record(cls, CFG, attested=att)
    assert rec["status"] == "exempt"
    assert rec["exempt_reason"] == "cli:demo"


# ── S3: _scan_script stays in step with runner._find_script_path ─────────────


def test_s3_scan_script_matches_runner_on_common_commands(tmp_path: Path) -> None:
    from bathos.runner import _find_script_path

    write(tmp_path / "scripts" / "run.py")
    write(tmp_path / "sh" / "job.sh")
    common = [
        ["python", "scripts/run.py", "--n", "3"],
        ["python3", "scripts/run.py"],
        ["uv", "run", "python", "scripts/run.py"],
        ["uv", "run", "--no-sync", "python", "scripts/run.py"],
        ["timeout", "900", "python", "scripts/run.py"],
        ["env", "A=1", "python", "scripts/run.py"],
        ["python", "-c", "print(1)"],
        ["python", "-u", "scripts/run.py"],
        ["python", "missing.py"],
        ["bash", "sh/job.sh"],
        [],
    ]
    for argv in common:
        ours, _mod = pg._scan_script(argv, tmp_path)
        theirs = _find_script_path(argv, tmp_path)
        assert ours == theirs, argv


def test_s3_intended_differences_from_runner(tmp_path: Path) -> None:
    from bathos.runner import _find_script_path

    write(tmp_path / "t.py")
    # Intended: a versioned interpreter name counts as python (runner: not a script).
    assert pg._scan_script(["python3.12", "t.py"], tmp_path)[0] == (tmp_path / "t.py").resolve()
    assert _find_script_path(["python3.12", "t.py"], tmp_path) is None
    # Intended: `mypython` is not an interpreter (runner treats any name ending in python as one).
    assert pg._scan_script(["mypython", "t.py"], tmp_path)[0] is None
    assert _find_script_path(["mypython", "t.py"], tmp_path) == (tmp_path / "t.py").resolve()


# ── S5: decoding is capped, and S4 keeps git's messages in English ──────────


def test_s5_decode_has_a_size_cap() -> None:
    import base64
    import zlib

    raw = b'{"v":1,"entries":{},"pad":"' + b"x" * (3 << 20) + b'"}'
    value = "v1:" + base64.urlsafe_b64encode(zlib.compress(raw)).decode().rstrip("=")
    assert decode_attestation(value) is None


# ═══════════════════════════════════════════════════════════════════════════
# Recheck round (report dsp_3144742749796e03.3). One group per finding number.
# ═══════════════════════════════════════════════════════════════════════════

# ── 1: submit splitter: substitutions, nesting, redirections, subshells ─────

SUBMIT_TABLE = [
    # (command, script, sidecar); script None = unresolved (see the unresolved test)
    ("bth run new.py", "new.py", ""),
    ("bth run new.py --sidecar v.bth.toml", "new.py", "v.bth.toml"),
    ("bth run --sidecar v.bth.toml new.py --n 3", "new.py", "v.bth.toml"),
    ("bth run --project_slug foo x.py", "x.py", ""),
    ("bth run --script-path x.py a --bth-seed 4", "x.py", ""),
    ("bth run --empty-tags x.py", "x.py", ""),
    ("bth run --no-coverage-validation x.py", "x.py", ""),
    ("bth run x.py --no-bth-pristine --sidecar s.bth.toml", "x.py", "s.bth.toml"),
    ("bth run -- new.py --sidecar wrong.toml", "new.py", ""),
    ("bth run --campaign-id c1 --deciding-check-for chk new.py", "new.py", ""),
    ("(cd . && bth run new.py)", "new.py", ""),
    ("bth run new.py>log", "new.py", ""),
    ("bth run new.py 2>&1", "new.py", ""),
    ("bth run new.py 2>/dev/null | cat", "new.py", ""),
    ("echo $'it\\'s' && bth run a.py", "a.py", ""),
    ('bth run "new file.py"', "new file.py", ""),
    ("bth run ./scripts/x.py --tags t1 --tags t2", "./scripts/x.py", ""),
    ("bth run --output-paths out_$(date +%F) new.py", "new.py", ""),
    ("bth run --tags $(hostname) new.py", "new.py", ""),
    ("bth run --bth-seed $(( SLURM_ARRAY_TASK_ID + 1 )) new.py", "new.py", ""),
    ("bth run new.py --seed $((1+2)) --sidecar v.bth.toml", "new.py", "v.bth.toml"),
    ('bth run new.py --tags "$(date +%F) x"', "new.py", ""),
    ("bth run new.py --tags `hostname`", "new.py", ""),
    ("bth run ${SCRIPT_DIR}/new.py", None, ""),
    ("bth run $(echo new.py)", None, ""),
    ('bth run "$(printf new.py)"', None, ""),
    ('bth run new.py --tags "unterminated', None, ""),
    ("bth run $(new.py", None, ""),
]

UNRESOLVED_CASES = [c for c, script, _ in SUBMIT_TABLE if script is None]


def _bth_run_segments(command: str):
    return [s for s in pg.parse_submit_command([command]) if s.is_bth_run]


@pytest.mark.parametrize(("command", "script", "sidecar"), SUBMIT_TABLE)
def test_submit_table_script_and_sidecar(command: str, script, sidecar: str) -> None:
    segs = _bth_run_segments(command)
    assert len(segs) == 1, segs
    seg = segs[0]
    got = seg.argv[0] if seg.argv else None
    assert got == script
    assert seg.sidecar == sidecar


@pytest.mark.parametrize("command", UNRESOLVED_CASES)
def test_submit_unknown_or_unterminated_construct_is_flagged(command: str) -> None:
    """The script cannot be read, so the segment says why. It is never silently dropped."""
    segs = _bth_run_segments(command)
    assert len(segs) == 1, segs
    assert segs[0].unresolved != ""


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "bth run new.py && bth run b.py --sidecar s.bth.toml",
            [("new.py", ""), ("b.py", "s.bth.toml")],
        ),
        ("bth run new.py; bth run b.py", [("new.py", ""), ("b.py", "")]),
        ("echo $(bth run inner.py) ; bth run outer.py", [("inner.py", ""), ("outer.py", "")]),
    ],
)
def test_submit_every_bth_run_is_a_segment(command: str, expected) -> None:
    got = [(s.argv[0] if s.argv else None, s.sidecar) for s in _bth_run_segments(command)]
    assert got == expected


def _bash_bth_calls(command: str) -> list[list[str]]:
    """The argv of each `bth` call that bash itself makes, through a stub `bth` function."""
    stub = 'bth() { printf "%s\\0" "$@"; printf "\\036"; }\n'
    proc = subprocess.run(
        ["bash", "-c", stub + command], capture_output=True, text=True, check=True
    )
    calls: list[list[str]] = []
    for record in proc.stdout.split("\x1e"):
        parts = record.split("\0")
        if parts and parts[-1] == "":
            parts = parts[:-1]
        if parts:
            calls.append(parts)
    return calls


BASH_ORACLE_CASES = [
    "bth run new.py",
    "bth run new.py --sidecar v.bth.toml",
    "bth run --project_slug foo x.py",
    "bth run --script-path x.py a --bth-seed 4",
    "bth run --empty-tags x.py",
    "bth run x.py --no-bth-pristine --sidecar s.bth.toml",
    "bth run -- new.py --sidecar wrong.toml",
    "bth run --campaign-id c1 --deciding-check-for chk new.py",
    "(cd . && bth run new.py)",
    "bth run new.py 2>&1",
    "bth run new.py 2>/dev/null | cat",
    'bth run "new file.py"',
]


@pytest.mark.parametrize("command", BASH_ORACLE_CASES)
def test_submit_inner_argv_matches_bash_and_cyclopts(command: str) -> None:
    """Oracle: bash runs the command against a stub `bth`; the real cyclopts app binds the
    arguments it received. The gate's inner argv and sidecar must match that binding."""
    from bathos.cli_cyclopts import app

    oracle = []
    for call in _bash_bth_calls(command):
        if not call or call[0] != "run":
            continue
        _cmd, bound, _ign = app.parse_args(call, exit_on_error=False, print_error=False)
        args = dict(bound.arguments)
        script = args.get("script_path")
        argv = ((script,) if script else ()) + tuple(args.get("args", ()))
        oracle.append((argv, args.get("sidecar") or "", bool(args.get("no_sidecar", False))))
    got = [(s.argv, s.sidecar, s.no_sidecar) for s in _bth_run_segments(command)]
    assert got == oracle


def test_submit_campaign_flag_is_passed_to_the_script() -> None:
    """Debt 4299: `--campaign` is not a bth run option, so it stays in the script's argv."""
    (seg,) = _bth_run_segments("bth run x.py --campaign c1")
    assert seg.campaign == ""
    assert seg.argv == ("x.py", "--campaign", "c1")


# ── 2: -m runs seed the closure with the package __init__ files ────────────


def test_dash_m_package_init_imports_are_checked(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj",
        {
            "pkg/__init__.py": "from . import core\n",
            "pkg/run.py": "x = 1\n",
            "pkg/core.py": "y = 1\n",
        },
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "pkg" / "core.py", "y = 2\n")
    ents = entry_files(["python", "-m", "pkg.run"], repo)
    res = check(ents, cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert "modified" in statuses(res)


def test_dash_m_package_init_imports_change_the_digest(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj",
        {
            "pkg/__init__.py": "from . import core\n",
            "pkg/run.py": "x = 1\n",
            "pkg/core.py": "y = 1\n",
        },
    )
    (ent,) = [e for e in entry_files(["python", "-m", "pkg.run"], repo) if e.via_module]
    before = entry_digest(ent, cwd=repo, config=CFG)
    write(repo / "pkg" / "core.py", "y = 2\n")
    assert entry_digest(ent, cwd=repo, config=CFG) != before


# ── 3 and 8: -m searches cwd, cwd/src, base, base/src, repo top; every match ─


def test_dash_m_found_under_project_src_from_a_subdirectory(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path / "proj",
        {"src/pkg/__init__.py": "", "src/pkg/run.py": "x = 1\n", "scripts/cfg.py": "c = 1\n"},
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "src" / "pkg" / "run.py", "x = 2\n")
    ents = entry_files(["python", "-m", "pkg.run", "cfg.py"], repo / "scripts")
    mods = [e.path for e in ents if e.via_module]
    assert repo.resolve() / "src" / "pkg" / "run.py" in mods
    res = check(ents, cwd=repo / "scripts", config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert "modified" in statuses(res)


def test_dash_m_every_match_is_checked_not_the_first(tmp_path: Path) -> None:
    """A stray namespace directory at cwd does not hide the regular package under src/."""
    repo = make_repo(
        tmp_path / "proj",
        {"src/pkg/__init__.py": "", "src/pkg/run.py": "x = 1\n", "pkg/run.py": "stray = 1\n"},
    )
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "src" / "pkg" / "run.py", "x = 2\n")
    ents = entry_files(["python", "-m", "pkg.run"], repo)
    assert repo.resolve() / "src" / "pkg" / "run.py" in [e.path for e in ents]
    res = check(ents, cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"


# ── 4: remediation for a no-entry run is one sequence that ends in passed ───


def test_no_entry_hints_run_in_order_end_in_passed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "scripts" / "more.py", "y = 1\n")
    commit_all(repo)  # an unpushed commit
    write(repo / "scripts" / "run.py", "x = 2\n")  # and a dirty tracked file
    res = check([], cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert {"head_not_pushed", "dirty_tree"} <= statuses(res)
    # The hint a user sees: refusal_payload's resolution_hint (duplicate lines removed).
    record = gate_record(
        Classification(level="finding", triggers=("stage",), exempt_reason=""), CFG, result=res
    )
    hint = refusal_payload(record)["resolution_hint"]
    # A change the run did not name is listed for the user to commit, never committed for them.
    assert "scripts/run.py" in hint, hint
    assert not any(ln.startswith("git ") and " commit " in ln for ln in hint.splitlines()), hint
    _run_hint_commands(hint, tmp_path)
    commit_all(repo)
    again = check([], cwd=repo, config=CFG, level="finding", on_host=False)
    _run_hint_commands(again.problems[0].hint, tmp_path)
    assert check([], cwd=repo, config=CFG, level="finding", on_host=False).status == "passed"


# ── 5: no_remote = refuse, outside git, no entry: refused ──────────────────


def test_no_entry_outside_git_refuses_under_no_remote_refuse(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    res = check(
        [], cwd=loose, config=PushedGateConfig(no_remote="refuse"), level="finding", on_host=False
    )
    assert res.status == "refused"
    assert "no_remote" in statuses(res)


# ── 6: the package init chain follows the dotted name, not the first gap ───


def test_dash_m_init_above_a_package_without_init_is_checked(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"a/__init__.py": "x = 1\n", "a/b/run.py": "y = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    write(repo / "a" / "__init__.py", "x = 2\n")
    ents = entry_files(["python", "-m", "a.b.run"], repo)
    res = check(ents, cwd=repo, config=CFG, level="finding", on_host=False)
    assert res.status == "refused"
    assert "modified" in statuses(res)


# ── 9: an import of a symlink is followed from each directory it is reached from ─
# (in test_code_closure.py)


# ── 12: classify takes the Entry objects that entry_files returns ───────────


def test_classify_accepts_entries_with_finding_dirs(tmp_path: Path) -> None:
    (tmp_path / ".bth.toml").write_text("[run.pushed]\n", encoding="utf-8")
    cfg = PushedGateConfig(finding_dirs=("scripts",), project_dir=tmp_path)
    ents = [Entry(tmp_path / "scripts" / "a.py")]
    assert classify(sidecars=[], entries=ents, config=cfg).triggers == ("finding_dir",)
