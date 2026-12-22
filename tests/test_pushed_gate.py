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
    assert entry_files(["python", "scripts/run.py", "--n", "3"], tmp_path) == [script.resolve()]


def test_entry_files_wrapper_and_uv(tmp_path: Path) -> None:
    script = write(tmp_path / "run.py")
    assert entry_files(["uv", "run", "--no-sync", "python", "run.py"], tmp_path) == [
        script.resolve()
    ]
    assert entry_files(["timeout", "900", "python", "run.py"], tmp_path) == [script.resolve()]


def test_dash_m_package_and_versioned_python(tmp_path: Path) -> None:
    main = write(tmp_path / "pkg" / "run" / "__main__.py")
    assert entry_files(["python3.12", "-m", "pkg.run"], tmp_path) == [main.resolve()]
    assert entry_files(["uv", "run", "python3.12", "-m", "pkg.run"], tmp_path) == [main.resolve()]
    mod = write(tmp_path / "pkg" / "tool.py")
    assert entry_files(["python", "-m", "pkg.tool"], tmp_path) == [mod.resolve()]


def test_dash_m_with_py_argument_checks_module(tmp_path: Path) -> None:
    mod = write(tmp_path / "pkg" / "run.py")
    cfg = write(tmp_path / "cfg.py")
    got = entry_files(["python", "-m", "pkg.run", "cfg.py"], tmp_path)
    assert got == [cfg.resolve(), mod.resolve()]


def test_bathos_module_is_never_an_entry(tmp_path: Path) -> None:
    write(tmp_path / "bathos" / "run.py")
    assert entry_files(["python", "-m", "bathos.run"], tmp_path) == []


def test_entry_files_rule_three_for_pytest(tmp_path: Path) -> None:
    test_file = write(tmp_path / "tests" / "x.py", "def test_x(): pass\n")
    got = entry_files(["uv", "run", "pytest", "tests/x.py"], tmp_path)
    assert got == [test_file.resolve()]


def test_entry_files_non_python_suffixes(tmp_path: Path) -> None:
    job = write(tmp_path / "job.slurm")
    assert entry_files(["bash", "job.slurm"], tmp_path) == [job.resolve()]


def test_entry_files_none_for_missing(tmp_path: Path) -> None:
    assert entry_files(["python", "missing.py"], tmp_path) == []
    assert entry_files([], tmp_path) == []


def test_harness_run_checks_harness_not_adapter(tmp_path: Path) -> None:
    adapter = (
        Path(__file__).resolve().parents[1] / "src/bathos/harness_adapters/port_parity_adapter.py"
    )
    assert adapter.is_file()
    harness = write(tmp_path / "harness.py")
    got = entry_files(["python", str(adapter), "harness.py"], tmp_path)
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
    segs = parse_submit_command(["bth", "run", "--campaign", "c1", "--", "python", "x.py"])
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
    assert len(segs) == 1 and segs[0].argv == ("python", "a.py", "2>&1")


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
    assert "git push -u origin main" in hint and "git fetch origin" in hint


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
    assert "git branch <new-branch>" in hint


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
    assert "check_imports = false" in by_path[gen].hint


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
    assert "git fetch --unshallow" in res.problems[0].hint


def test_matrix_remote_name_filter(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "proj", {"scripts/run.py": "x = 1\n"})
    add_origin(repo, tmp_path / "origin.git")
    # No ref under refs/remotes/upstream/: the repository is a no_remote group, not pushed.
    cfg = PushedGateConfig(remote="upstream")
    assert run_check(repo, [entry(repo / "scripts/run.py")], cfg=cfg).status == "no_remote"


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
