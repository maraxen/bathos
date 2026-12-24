"""Second review of PR 283 (#4272): each finding, reproduced with the real `bth` program or the
public gate functions against local bare remotes."""

# pytest fixtures (pushed, cat) are imported by name; that is F811 by design.
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bathos import pushed_gate as pg
from bathos.campaigns import campaign_add_warnings
from bathos.mcp import campaign_create_tool, mcp_run_tool
from tests.test_pushed_gate import add_origin, git, make_repo, write
from tests.test_pushed_gate_cli import (
    bth,
    bth_run,
    commit_new,
    converge,
    new_finding,
    paste,
)
from tests.test_pushed_gate_wiring import (
    FIN_SIDECAR,
    SCRIPT,
    _cli,
    _push_project,
    cat,  # noqa: F401 - fixture
    pushed,  # noqa: F401 - fixture
)


def remote_heads(repo: Path) -> dict[str, str]:
    out = git(repo, "ls-remote", "--heads", "origin")
    return {ln.split("\t")[1]: ln.split("\t")[0] for ln in out.splitlines()}


def refused(repo: Path, cat: Path, script: Path, *opts: str) -> str:
    res = bth_run(repo, cat, script, *opts)
    assert res.returncode == 1, res.stderr
    return res.stderr


def commands(err: str) -> list[str]:
    return [ln for ln in err.splitlines() if ln.startswith("git ")]


# ── C1: the pasted hint publishes nothing that was not asked for ────────────


def test_main_is_never_pushed(pushed: Path, cat: Path) -> None:
    before = remote_heads(pushed)["refs/heads/main"]
    script = new_finding(pushed)
    converge(pushed, cat, script)
    heads = remote_heads(pushed)
    assert heads["refs/heads/main"] == before, heads
    assert any(h.startswith("refs/heads/bth-run-") for h in heads), heads


def test_remote_default_branch_is_never_pushed(pushed: Path, cat: Path) -> None:
    git(pushed, "checkout", "-q", "-b", "trunk")
    git(pushed, "push", "-q", "-u", "origin", "trunk")
    git(pushed, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    before = remote_heads(pushed)["refs/heads/trunk"]
    converge(pushed, cat, new_finding(pushed))
    assert remote_heads(pushed)["refs/heads/trunk"] == before


def test_failed_commit_pushes_nothing(pushed: Path, cat: Path) -> None:
    write(pushed / "wip.txt", "local wip\n")
    git(pushed, "add", "wip.txt")
    git(pushed, "commit", "-q", "-m", "local wip not meant to publish")
    hook = write(pushed / ".git/hooks/pre-commit", "#!/bin/sh\necho hook refuses >&2\nexit 1\n")
    hook.chmod(0o755)
    before = remote_heads(pushed)
    paste(refused(pushed, cat, new_finding(pushed)), pushed, cat)
    assert remote_heads(pushed) == before


def test_earlier_commits_and_secrets_are_announced(pushed: Path, cat: Path) -> None:
    write(pushed / "wip.txt", "x\n")
    git(pushed, "add", "wip.txt")
    git(pushed, "commit", "-q", "-m", "wip")
    err = refused(pushed, cat, new_finding(pushed))
    assert "publishes 1 earlier unpushed commit" in err, err
    assert "secrets" in err, err


def test_dirty_tree_gets_no_commit_command(pushed: Path, cat: Path) -> None:
    write(pushed / "notes.txt", "a\n")
    git(pushed, "add", "notes.txt")
    git(pushed, "commit", "-q", "-m", "notes")
    git(pushed, "push", "-q")
    write(pushed / "notes.txt", "secret\n")
    made = campaign_create_tool(name="c", project_slug="gateproj", catalog_dir=str(cat))
    campaign = made.get("campaign_id") or made["id"]
    res = bth(
        pushed,
        cat,
        "run",
        "--project-slug",
        "gateproj",
        "--campaign-id",
        campaign,
        "--",
        sys.executable,
        "-c",
        "print(1)",
    )
    assert res.returncode == 1, res.stderr
    assert "notes.txt" in res.stderr, res.stderr
    assert not any(" commit " in c for c in commands(res.stderr)), res.stderr


def test_bracket_name_commits_only_itself(pushed: Path, cat: Path) -> None:
    write(pushed / "scripts/analysis/a1.py", "unrelated = 1\n")
    script = new_finding(pushed, "a[1]")
    paste(refused(pushed, cat, script), pushed, cat)
    assert "a1.py" in git(pushed, "status", "--porcelain", "--untracked-files=all")


# ── Open points ─────────────────────────────────────────────────────────────


def test_single_branch_clone_converges(pushed: Path, cat: Path, tmp_path: Path) -> None:
    git(pushed, "checkout", "-q", "-b", "feature")
    git(pushed, "push", "-q", "-u", "origin", "feature")
    clone = tmp_path / "single"
    subprocess.run(
        ["git", "clone", "-q", "--single-branch", "-b", "main", str(tmp_path / "origin.git"),
         str(clone)],
        check=True,
    )  # fmt: skip
    git(clone, "checkout", "-q", "-b", "topic")
    converge(clone, cat, new_finding(clone))


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge"])
def test_operation_in_progress_prints_no_commands(pushed: Path, cat: Path, marker: str) -> None:
    script = new_finding(pushed)
    target = pushed / ".git" / marker
    if marker.endswith("HEAD"):
        target.write_text(git(pushed, "rev-parse", "HEAD") + "\n")
    else:
        target.mkdir()
    err = refused(pushed, cat, script)
    assert "finish or abort" in err and not commands(err), err


# ── C2, C3: the node ────────────────────────────────────────────────────────


def node_copy(repo: Path, dst: Path) -> Path:
    """What a push leaves on a node: tracked and untracked-not-ignored files, added over older
    copies, without .git."""
    names = git(repo, "ls-files", "-co", "--exclude-standard").splitlines()
    for rel in names:
        if (repo / rel).is_file():
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(repo / rel, dst / rel)
    return dst


def on_node(node: Path, tmp_path: Path, token: str):
    return bth_run(
        node, tmp_path / "node_cat", node / "scripts/analysis/gen.py",
        SLURM_JOB_ID="1", BTH_PUSHED_ATTESTATION=token,
    )  # fmt: skip


def gen_project(repo: Path) -> None:
    write(repo / ".gitignore", (repo / ".gitignore").read_text() + "_version.py\n")
    write(repo / "scripts/analysis/gen.py", "import _version\nimport hlp\n" + SCRIPT)
    write(repo / "scripts/analysis/gen.bth.toml", FIN_SIDECAR)
    write(repo / "scripts/analysis/hlp.py", "H = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "gen")
    git(repo, "push", "-q")
    write(repo / "scripts/analysis/_version.py", "V = 1\n")


GEN = ["--", "bth", "run", "--", "python", "scripts/analysis/gen.py"]


def submit_token(repo: Path, cat: Path, monkeypatch, *opts: str) -> str:
    res, _push, job = _cli(repo, cat, monkeypatch, [*opts, *GEN])
    assert job.called, res.output
    for line in job.call_args.args[3].splitlines():
        if line.startswith("export BTH_PUSHED_ATTESTATION="):
            return line.split("=", 1)[1].rstrip(";").strip("'\"")
    raise AssertionError("no attestation")


def test_submit_override_works_on_the_node(
    pushed: Path, cat: Path, tmp_path: Path, monkeypatch
) -> None:
    _push_project(pushed)
    gen_project(pushed)
    token = submit_token(pushed, cat, monkeypatch, "--bth-allow-unpushed-reason", "generated")
    node = node_copy(pushed, tmp_path / "node")
    write(node / "scripts/analysis/_version.py", "V = 2\n")  # rebuilt there, other bytes
    res = on_node(node, tmp_path, token)
    assert res.returncode == 0, res.stderr
    assert "differs from the code that was submitted" in res.stderr, res.stderr
    assert "differs from the code" in shown(tmp_path / "node_cat")


def test_stale_file_on_the_node_is_named(
    pushed: Path, cat: Path, tmp_path: Path, monkeypatch
) -> None:
    _push_project(pushed)
    gen_project(pushed)
    node = node_copy(pushed, tmp_path / "node")
    git(pushed, "mv", "scripts/analysis/hlp.py", "scripts/hlp.py")
    git(pushed, "commit", "-q", "-m", "move")
    git(pushed, "push", "-q")
    (pushed / "scripts/analysis/_version.py").unlink()
    (node / "scripts/analysis/_version.py").unlink(missing_ok=True)
    token = submit_token(pushed, cat, monkeypatch)
    res = on_node(node_copy(pushed, node), tmp_path, token)
    assert res.returncode == 1, res.stderr
    assert "scripts/analysis/hlp.py" in res.stderr and "remove it" in res.stderr, res.stderr


# ── W1, W2, W3, W8: limits are recorded and shown ───────────────────────────


def shown(cat: Path) -> str:
    from bathos.catalog import read_runs

    run = read_runs(cat)[-1]
    meta = run.metadata if isinstance(run.metadata, dict) else json.loads(run.metadata)
    return pg.gate_state_line(meta["pushed_gate"])


def committed(repo: Path, name: str, body: str) -> Path:
    script = new_finding(repo, name, body)
    git(repo, "add", "-A", "scripts")
    git(repo, "commit", "-q", "-m", name)
    git(repo, "push", "-q")
    return script


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ("import sys\nsys.path.insert(0, 'lib')\nimport extra  # noqa\n" + SCRIPT, "sys.path"),
        ("import runpy\nif False:\n    runpy.run_path('o.py')\n" + SCRIPT, "dynamic"),
    ],
)
def test_limits_are_shown(pushed: Path, cat: Path, body: str, want: str) -> None:
    write(pushed / "lib/extra.py", "x = 1\n")  # untracked: the import check does not see it
    res = bth_run(pushed, cat, committed(pushed, "lim", body))
    assert res.returncode == 0, res.stderr
    assert want in shown(cat), shown(cat)
    assert "local path" in shown(cat), shown(cat)


def test_outside_project_base_is_a_limit_on_the_node(
    tmp_path: Path, cat: Path, monkeypatch
) -> None:
    """A file outside the project is not compared on the node, and the node's record says so."""
    head = 'import sys\n\nsys.path.insert(0, "../src")\nimport shared  # noqa\n'
    repo = make_repo(
        tmp_path / "mono",
        {
            "proj/.bth.toml": '[project]\nslug = "gateproj"\nroot = "."\n',
            "proj/.gitignore": "*.marker\n",
            "proj/fin.py": head + SCRIPT,
            "proj/fin.bth.toml": FIN_SIDECAR,
            "proj/pyproject.toml": '[project]\nname = "p"\nversion = "0"\n\n'
            '[tool.uv.sources]\nshared = { path = "../src" }\n',
            "src/shared.py": "V = 1\n",
        },
    )
    add_origin(repo, tmp_path / "mono.git")
    _push_project(repo / "proj")
    res, _push, job = _cli(
        repo / "proj", cat, monkeypatch, ["--", "bth", "run", "--", "python", "fin.py"]
    )
    assert job.called, res.output
    line = next(
        x for x in job.call_args.args[3].splitlines() if x.startswith("export BTH_PUSHED_ATT")
    )
    token = line.split("=", 1)[1].rstrip(";").strip("'\"")
    node = node_copy(repo, tmp_path / "node")
    write(node / "src/shared.py", "V = 2\n")  # stale or edited there
    ran = bth_run(
        node / "proj", tmp_path / "node_cat", node / "proj/fin.py",
        SLURM_JOB_ID="1", BTH_PUSHED_ATTESTATION=token,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    said = shown(tmp_path / "node_cat")
    assert "outside the project" in said and "shared.py" in said, said
    from bathos.catalog import read_runs

    meta = read_runs(tmp_path / "node_cat")[-1].metadata
    meta = meta if isinstance(meta, dict) else json.loads(meta)
    assert meta["pushed_gate"]["imports_checked"] is False, meta


def test_unknown_launcher_does_not_skip_the_gate(pushed: Path, cat: Path) -> None:
    launcher = write(pushed / "bin/launch", f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    launcher.chmod(0o755)
    script = write(pushed / "scripts/analysis/val.py", SCRIPT)
    write(
        pushed / "scripts/analysis/val.bth.toml",
        FIN_SIDECAR,
    )
    res = bth(pushed, cat, "run", "--project-slug", "gateproj", "--", "bin/launch", str(script))
    assert res.returncode == 1 and "pushed-gate: refused" in res.stderr, res.stderr


def test_quoted_command_says_nothing_was_checked(pushed: Path, cat: Path) -> None:
    res = bth(
        pushed, cat, "run", "--project-slug", "gateproj", "--",
        "bash", "-c", f"{sys.executable} scripts/exp.py",
    )  # fmt: skip
    assert "nothing was checked" in res.stderr, res.stderr


@pytest.mark.parametrize(
    "command",
    [
        "cd scripts/analysis && bth run -- python new.py",
        "bash -lc 'bth run -- python scripts/analysis/new.py'",
        'bash -c "python scripts/analysis/new.py"',
    ],
)
def test_submit_sees_through_cd_and_shell_strings(
    pushed: Path, cat: Path, monkeypatch, command: str
) -> None:
    _push_project(pushed)
    new_finding(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, ["--", command])
    assert not job.called and "not pushed" in res.output, res.output


# ── W9, S1, S2 ──────────────────────────────────────────────────────────────


def test_campaign_add_names_a_run_with_no_record(pushed: Path, cat: Path) -> None:
    res = bth_run(pushed, cat, pushed / "scripts/exp.py")
    assert res.returncode == 0, res.stderr
    from bathos.catalog import read_runs

    warnings = campaign_add_warnings(read_runs(cat)[-1].id, cat)
    assert warnings and "nothing was checked" in warnings[0], warnings


def test_wrong_remote_name_is_reported(pushed: Path, cat: Path) -> None:
    write(
        pushed / ".bth.toml",
        '[project]\nslug = "gateproj"\nroot = "."\n[run.pushed]\nremote = "orign"\n',
    )
    err = refused(pushed, cat, new_finding(pushed))
    assert "'orign' is not a git remote" in err and not commands(err), err


def test_synced_copy_is_called_one(tmp_path: Path, cat: Path) -> None:
    copy = tmp_path / "synced"
    write(copy / ".myxcel_provenance.json", '{"git_sha": "abc"}')
    write(copy / "fin.py", SCRIPT)
    write(copy / "fin.bth.toml", FIN_SIDECAR)
    err = refused(copy, cat, copy / "fin.py")
    assert "synced copy" in err and "move the script" not in err, err


# ── Sonnet W1, W2, W5, S1, W3 ───────────────────────────────────────────────


def test_refusal_says_why_and_names_the_setting(pushed: Path, cat: Path) -> None:
    err = refused(pushed, cat, new_finding(pushed))
    assert "is a finding (" in err and "policy" in err, err


def test_ignored_hint_names_the_settings(pushed: Path, cat: Path) -> None:
    gen_project(pushed)
    err = refused(pushed, cat, pushed / "scripts/analysis/gen.py")
    assert "policy = warn" in err.split("git-ignored")[1].splitlines()[0], err


def test_advisory_line_reads() -> None:
    config = pg.PushedGateConfig()
    record = {"status": "warned", "problems": [{"kind": "head_not_pushed", "path": ""}]}
    (_code, msg), *_ = pg.gate_lines(config, record, "advisory")
    assert "head_not_pushed not pushed" not in msg and "commit is not pushed" in msg, msg


def test_refused_json_has_no_interpreter_warning(pushed: Path, cat: Path) -> None:
    res = bth(pushed, cat, "run", "--project-slug", "gateproj", "--", str(new_finding(pushed)))
    assert res.returncode == 1 and "interpreter" not in res.stdout, res.stdout


def test_mcp_run_passes_the_override_on(pushed: Path, cat: Path, monkeypatch) -> None:
    """From the MCP tool down to the gate: an unpushed finding script runs with the reason."""
    script = commit_new(pushed)
    monkeypatch.chdir(pushed)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setenv("BTH_PROJECT_SLUG", "gateproj")
    body = inspect.unwrap(mcp_run_tool)  # past the token and telemetry decorators
    rel = str(script.relative_to(pushed))
    res = asyncio.run(
        body(script_path=rel, project_root=str(pushed), allow_unpushed_reason="one-off")
    )
    assert script.with_name("ran.marker").is_file(), res


def test_many_new_files_are_all_named(pushed: Path, cat: Path) -> None:
    script = commit_new(pushed)
    git(pushed, "reset", "-q", "HEAD~1")  # leave them untracked
    names = [f"m{i}" for i in range(10)]
    for name in names:
        write(script.parent / f"{name}.py", "x = 1\n")
    script.write_text("".join(f"import {n}\n" for n in names) + script.read_text())
    res = bth_run(pushed, cat, script)
    assert res.returncode == 1, res.stderr
    note = [ln for ln in res.stderr.splitlines() if "check them for secrets" in ln]
    assert note and "list them: " in note[0], res.stderr
    shown_list = subprocess.run(
        ["bash", "-c", note[0].split("list them: ", 1)[1]], capture_output=True, text=True
    ).stdout
    assert all(f"{n}.py" in shown_list for n in names), shown_list


def test_pythonpath_import_is_a_limit(pushed: Path, cat: Path, monkeypatch) -> None:
    write(pushed / "lib/hlp.py", "x = 1\n")  # untracked, found only through PYTHONPATH
    script = committed(pushed, "pp", "import hlp  # noqa\n" + SCRIPT)
    path = [str(pushed / "lib"), os.environ.get("PYTHONPATH", "")]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(p for p in path if p))
    res = bth_run(pushed, cat, script)
    assert res.returncode == 0, res.stderr
    assert "PYTHONPATH" in shown(cat), shown(cat)


def test_broken_sidecar_under_a_launcher_is_said(pushed: Path, cat: Path) -> None:
    script = commit_new(pushed)
    script.with_name(f"{script.stem}.bth.toml").write_text("not = [toml")
    launcher = write(pushed / "bin/launch", "#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    res = bth(pushed, cat, "run", "--project-slug", "gateproj", "--", "bin/launch", str(script))
    assert "nothing was checked" in res.stderr, res.stderr


def test_unknown_default_branch_is_not_pushed_by_name(pushed: Path, cat: Path) -> None:
    git(pushed, "checkout", "-q", "-b", "trunk")
    git(pushed, "push", "-q", "-u", "origin", "trunk")
    script = commit_new(pushed)
    res = bth_run(pushed, cat, script)
    assert res.returncode == 1
    assert "HEAD:refs/heads/bth-run-" in res.stderr, res.stderr
    assert "push -u origin trunk" not in res.stderr, res.stderr


@pytest.mark.parametrize("start", ["origin/main", "HEAD"])
def test_push_names_both_sides(pushed: Path, cat: Path, start: str) -> None:
    """push.default = upstream must not send a feature branch to main."""
    git(pushed, "remote", "set-head", "origin", "main")
    git(pushed, "config", "push.default", "upstream")
    git(pushed, "checkout", "-q", "-b", "feat2", start)
    if start == "HEAD":
        git(pushed, "branch", "-q", "--set-upstream-to=origin/main")
    before = remote_heads(pushed)["refs/heads/main"]
    script = commit_new(pushed)
    err = refused(pushed, cat, script)
    paste(err, pushed, cat)
    assert remote_heads(pushed)["refs/heads/main"] == before, err
    assert "refs/heads/feat2" in remote_heads(pushed), err


def test_unfetched_default_branch_is_not_pushed(pushed: Path, cat: Path, tmp_path: Path) -> None:
    """A remote with no HEAD and no tracking ref: its default may be the current branch."""
    fork = tmp_path / "fork.git"
    subprocess.run(["git", "init", "-q", "--bare", str(fork)], check=True)
    git(pushed, "checkout", "-q", "-b", "trunk")
    git(pushed, "remote", "add", "fork", str(fork))
    settings = '[project]\nslug = "gateproj"\nroot = "."\n\n[run.pushed]\nremote = "fork"\n'
    write(pushed / ".bth.toml", settings)
    script = commit_new(pushed)
    err = refused(pushed, cat, script)
    assert "HEAD:refs/heads/bth-run-" in err, err
    assert "push -u fork" not in err, err
