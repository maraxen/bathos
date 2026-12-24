"""The pushed-branch gate (#4272) as a user or an agent meets it: the real `bth` program, the
commands it suggests run in a real shell, and the MCP and campaign surfaces (PR 283 review)."""

# pytest fixtures (pushed, cat) are imported by name; that is F811 by design.
# ruff: noqa: F811

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from bathos import closing
from bathos import pushed_gate as pg
from bathos.mcp import (
    campaign_add_tool,
    campaign_create_tool,
    closing_dry_run_tool,
    get_run_tool,
    run_tool,
)
from bathos.runner import run_script
from tests.test_pushed_gate import git, write
from tests.test_pushed_gate_wiring import (
    BENCH_SIDECAR,
    FIN_REL,
    FIN_SIDECAR,
    SCRIPT,
    _cli,
    _launch_stubs,
    _push_project,
    cat,  # noqa: F401 - fixture
    pushed,  # noqa: F401 - fixture
)

BTH = str(Path(sys.executable).parent / "bth")
PROJECT = '[project]\nslug = "gateproj"\nroot = "."\n\n'


def _env(cat: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("BTH_", "SLURM_")) and k not in ("GIT_DIR", "GIT_WORK_TREE")
    }
    env.update(
        BTH_CATALOG_DIR=str(cat),
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    env.update(extra)
    return env


def bth(cwd: Path, cat: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BTH, *args], cwd=cwd, env=_env(cat, **extra), capture_output=True, text=True, timeout=90
    )


def bth_run(repo: Path, cat: Path, script: Path | str, *opts: str, **extra: str):
    slug = () if "--project-slug" in opts else ("--project-slug", "gateproj")
    return bth(repo, cat, "run", *slug, *opts, "--", sys.executable, str(script), **extra)


def one_object(out: str) -> dict:
    """stdout must be exactly one JSON value."""
    return json.loads(out)


def paste(err: str, cwd: Path, cat: Path) -> str:
    """Paste every gate line of stderr, except the summary and warnings, into a shell. Comment
    lines must be harmless; a command may fail (a rejected push), which is returned as text."""
    lines = [ln for ln in err.splitlines() if ln.startswith(("git ", "# "))]
    assert any(ln.startswith("git ") for ln in lines), err
    proc = subprocess.run(
        ["bash", "-c", "\n".join(lines)],
        cwd=cwd,
        env=_env(cat),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "syntax error" not in proc.stderr, proc.stderr
    return proc.stdout + proc.stderr


def converge(repo: Path, cat: Path, script: Path | str, *opts: str) -> None:
    """Refused, then: follow the printed commands, rerun, pass."""
    first = bth_run(repo, cat, script, *opts)
    assert first.returncode == 1, first.stderr
    paste(first.stderr, repo, cat)
    again = bth_run(repo, cat, script, *opts)
    assert again.returncode == 0, again.stderr


def new_finding(repo: Path, name: str = "new", body: str = SCRIPT) -> Path:
    script = write(repo / f"scripts/analysis/{name}.py", body)
    write(repo / f"scripts/analysis/{name}.bth.toml", FIN_SIDECAR)
    return script


def commit_new(repo: Path, name: str = "new") -> Path:
    script = new_finding(repo, name)
    git(repo, "add", "-A", "scripts")
    git(repo, "commit", "-q", "-m", name)
    return script


# ── B1: one short object on stdout, with the right flag name ────────────────


def test_cli_refusal_is_one_short_object(pushed: Path, cat: Path) -> None:
    for i in range(100):
        write(pushed / f"scripts/analysis/mod_{i}.py", "X = 1\n")
    script = new_finding(pushed, body="".join(f"import mod_{i}\n" for i in range(100)) + SCRIPT)
    res = bth_run(pushed, cat, script)
    assert res.returncode == 1
    obj = one_object(res.stdout)
    assert len(res.stdout.encode()) < 2048, len(res.stdout)
    assert len(res.stderr.encode()) < 2048, len(res.stderr)
    assert obj["ok"] is False and obj["error_code"] == "unpushed_run_code"
    assert obj["count"] >= 100 and len(obj["paths"]) == 3
    assert "--bth-allow-unpushed-reason" in obj["resolution_hint"]
    assert "allow_unpushed_reason=" not in res.stdout + res.stderr
    assert "pushed_gate" not in obj and "problems" not in res.stdout
    paste(res.stderr, pushed, cat)
    assert bth_run(pushed, cat, script).returncode == 0
    tracked = git(pushed, "ls-files", "scripts/analysis").splitlines()
    assert len([p for p in tracked if "mod_" in p]) == 100


def test_mcp_refusal_is_the_same_short_form(pushed: Path, cat: Path) -> None:
    script = new_finding(pushed)
    res = run_tool(
        script_path=str(script),
        project_slug="gateproj",
        catalog_dir=str(cat),
        project_root=str(pushed),
    )
    text = json.dumps(res)
    assert res["ok"] is False and res["error_code"] == "unpushed_run_code"
    assert "allow_unpushed_reason=" in res["resolution_hint"]
    assert "--bth-allow" not in text
    assert "pushed_gate" not in res and len(text) < 2048, len(text)


# ── B2: entry-less runs, ordinary file names ────────────────────────────────


def test_no_entry_hint_converges_with_spaces_rename_and_untracked_sidecar(
    pushed: Path, cat: Path
) -> None:
    write(pushed / "my file.txt", "a\n")
    write(pushed / "old.txt", "b\n" * 5)
    write(pushed / "gone.txt", "c\n")
    git(pushed, "add", "-A", "my file.txt", "old.txt", "gone.txt")
    git(pushed, "commit", "-q", "-m", "files")
    git(pushed, "push", "-q")
    write(pushed / "my file.txt", "changed\n")
    git(pushed, "mv", "old.txt", "new name.txt")
    (pushed / "gone.txt").unlink()
    side = write(pushed / "extra.bth.toml", FIN_SIDECAR)  # untracked, with tracked changes too
    args = ("run", "--project-slug", "gateproj", "--sidecar", str(side), "--", "echo", "hi")
    first = bth(pushed, cat, *args)
    assert first.returncode == 1, first.stderr
    assert "gone.txt" in first.stderr and "new name.txt" in first.stderr, first.stderr
    paste(first.stderr, pushed, cat)
    # Tracked changes are listed, not committed for the user (PR 283, C1): commit them, then
    # the next hint pushes that commit.
    git(pushed, "commit", "-q", "-a", "-m", "mine")
    second = bth(pushed, cat, *args)
    assert second.returncode == 1, second.stderr
    paste(second.stderr, pushed, cat)
    again = bth(pushed, cat, *args)
    assert again.returncode == 0, again.stderr


# ── B3, W1, W2, W11: the push hint ──────────────────────────────────────────


def test_rejected_push_converges_after_the_fetch_line(
    pushed: Path, cat: Path, tmp_path: Path
) -> None:
    git(pushed, "checkout", "-q", "-b", "feat")  # not the default branch: pushed by name
    git(pushed, "push", "-q", "-u", "origin", "feat")
    git(pushed, "remote", "set-head", "origin", "main")  # as in a clone
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-q", "-b", "feat", str(tmp_path / "origin.git"), str(other)], check=True
    )
    write(other / "theirs.txt", "x\n")
    git(other, "add", "theirs.txt")
    git(other, "commit", "-q", "-m", "colleague")
    git(other, "push", "-q", "origin", "HEAD:feat")
    script = commit_new(pushed)
    first = bth_run(pushed, cat, script)
    assert first.returncode == 1
    fetch = [ln for ln in first.stderr.splitlines() if "push is rejected" in ln]
    assert len(fetch) == 1 and fetch[0].startswith("# ") and "fetch origin" in fetch[0], (
        first.stderr
    )
    assert "rejected" in paste(first.stderr, pushed, cat)
    git(pushed, "fetch", "-q", "origin")
    converge(pushed, cat, script)


def test_local_upstream_hint_converges(pushed: Path, cat: Path) -> None:
    git(pushed, "checkout", "-q", "--track", "-b", "feat", "main")
    script = commit_new(pushed)
    converge(pushed, cat, script)


def test_no_upstream_prefers_origin_over_the_first_remote(
    pushed: Path, cat: Path, tmp_path: Path
) -> None:
    alpha = tmp_path / "alpha.git"
    subprocess.run(["git", "init", "-q", "--bare", str(alpha)], check=True)
    git(pushed, "remote", "add", "alpha", str(alpha))
    git(pushed, "push", "-q", "alpha", "main")
    git(pushed, "remote", "set-head", "origin", "main")  # as in a clone
    git(pushed, "checkout", "-q", "--no-track", "-b", "feat")
    script = commit_new(pushed)
    first = bth_run(pushed, cat, script)
    assert " push -u origin refs/heads/feat:refs/heads/feat" in first.stderr, first.stderr
    converge(pushed, cat, script)


def test_detached_head_hint_converges(pushed: Path, cat: Path) -> None:
    git(pushed, "checkout", "-q", "--detach")
    converge(pushed, cat, commit_new(pushed))


def test_suggested_commands_carry_no_trailing_comment(pushed: Path, cat: Path) -> None:
    write(pushed / FIN_REL, SCRIPT + "# amended\n")
    git(pushed, "commit", "-q", "--amend", "-a", "--no-edit")
    res = bth_run(pushed, cat, pushed / FIN_REL)
    commands = [ln for ln in res.stderr.splitlines() if ln.startswith("git ")]
    assert commands and not any("  #" in ln for ln in commands), res.stderr
    converge(pushed, cat, pushed / FIN_REL)


# ── W5: git-ignored files ───────────────────────────────────────────────────


def test_all_ignored_files_are_in_one_hint_with_no_push(pushed: Path, cat: Path) -> None:
    write(pushed / ".gitignore", "outputs/\n.bth/\ngen_*.py\n")
    write(pushed / FIN_REL, "import gen_a\nimport gen_b\n" + SCRIPT)
    git(pushed, "commit", "-q", "-a", "-m", "imports")
    git(pushed, "push", "-q")
    write(pushed / "scripts/analysis/gen_a.py", "A = 1\n")
    write(pushed / "scripts/analysis/gen_b.py", "B = 1\n")
    res = bth_run(pushed, cat, pushed / FIN_REL)
    assert res.returncode == 1
    hint = [ln for ln in res.stderr.splitlines() if "git-ignored" in ln]
    assert len(hint) == 1 and "gen_a.py" in hint[0] and "gen_b.py" in hint[0], res.stderr
    assert not any(ln.startswith("git ") for ln in res.stderr.splitlines()), res.stderr
    git(pushed, "add", "-f", "scripts/analysis/gen_a.py", "scripts/analysis/gen_b.py")
    converge(pushed, cat, pushed / FIN_REL)


# ── W3, W4: git and config errors ───────────────────────────────────────────


def test_git_error_text_is_shown(cat: Path, tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    write(broken / ".git", "gitdir: /nonexistent/gitdir\n")
    write(broken / "fin.py", SCRIPT)
    write(broken / "fin.bth.toml", FIN_SIDECAR)
    # git's wording differs between versions: what matters is that this git's own text arrives.
    said = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=broken,
        env=_env(cat),
        capture_output=True,
        text=True,
        timeout=30,
    ).stderr
    said = " ".join(said.split())
    assert said
    res = bth_run(broken, cat, broken / "fin.py")
    assert res.returncode == 1
    assert said in res.stderr, res.stderr
    assert said in one_object(res.stdout)["error"]


def test_missing_git_is_not_reported_as_a_timeout(pushed: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")
    res = pg.check(
        [pg.Entry(pushed / FIN_REL)],
        cwd=pushed,
        config=pg.PushedGateConfig(),
        level="finding",
        on_host=False,
    )
    assert res.problems
    assert not any("30 s" in p.hint for p in res.problems), res.problems


@pytest.mark.parametrize(
    ("toml", "env", "want", "unwanted"),
    [
        ("", {"BTH_PUSHED_POLICY": "wran"}, "unset BTH_PUSHED_POLICY", "file named above"),
        (
            '[project]\nslug = "gateproj"\nroot = "."\n[run.pushed]\nslug = "x"\n',
            {},
            ".bth.toml:5",
            ".bth.toml:2",
        ),
        (
            '[project]\nslug = "gateproj"\nroot = "."\n[run.pushed]\npolicy = "wran"\n',
            {},
            ".bth.toml:5",
            "file named above",
        ),
    ],
)
def test_config_errors_point_at_the_fault(
    pushed: Path, cat: Path, monkeypatch, toml: str, env: dict, want: str, unwanted: str
) -> None:
    if toml:
        write(pushed / ".bth.toml", toml)
    res = bth_run(pushed, cat, pushed / FIN_REL, "--project-slug", "gateproj", **env)
    assert res.returncode == 1
    obj = one_object(res.stdout)
    assert obj["error_code"] == "invalid_param"
    text = obj["error"] + " " + obj["resolution_hint"]
    assert want in text and unwanted not in text, text
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _push_project(pushed) if not toml else None
    sub, _push, _job = _cli(pushed, cat, monkeypatch, ["--", "bth", "run", "--", "python", FIN_REL])
    assert want in sub.output and "Verify all required" not in sub.output, sub.output


# ── W6: weakened settings are visible afterwards ────────────────────────────


def _show(cat: Path) -> str:
    from bathos.catalog import read_runs

    return get_run_tool(run_id=read_runs(cat)[-1].id, catalog_dir=str(cat)).get("pushed_gate", "")


def test_show_names_check_imports_false(pushed: Path, cat: Path) -> None:
    write(pushed / ".bth.toml", PROJECT + "[run.pushed]\ncheck_imports = false\n")
    write(pushed / ".gitignore", "outputs/\n.bth/\n.bth.toml\n")
    git(pushed, "commit", "-q", "-a", "-m", "ignore config")
    git(pushed, "push", "-q")
    res = bth_run(pushed, cat, pushed / FIN_REL, "--project-slug", "gateproj")
    assert res.returncode == 0, res.stderr
    assert "imports are not checked" in res.stderr, res.stderr
    assert "imports" in _show(cat)


@pytest.mark.parametrize(("toml", "want"), [('policy = "warn"', "warn"), ("", "no remote")])
def test_show_names_warned_and_no_remote(pushed: Path, cat: Path, toml: str, want: str) -> None:
    write(pushed / ".bth.toml", PROJECT + f"[run.pushed]\n{toml}\n")
    if toml:
        script = commit_new(pushed)
    else:
        git(pushed, "remote", "remove", "origin")
        script = pushed / FIN_REL
    res = bth_run(pushed, cat, script, "--project-slug", "gateproj")
    assert res.returncode == 0, res.stderr
    assert want in _show(cat), _show(cat)


# ── W7, W8: submit ──────────────────────────────────────────────────────────


def _submit(pushed: Path, cat: Path, monkeypatch, args: list[str]):
    res, _push, job = _cli(pushed, cat, monkeypatch, args)
    return res, job


def test_submit_refusal_prints_the_paths(pushed: Path, cat: Path, monkeypatch) -> None:
    _push_project(pushed)
    new_finding(pushed)
    res, job = _submit(
        pushed, cat, monkeypatch, ["--", "bth", "run", "--", "python", "scripts/analysis/new.py"]
    )
    assert not job.called and "not pushed:" in res.output and "new.py" in res.output, res.output


@pytest.mark.parametrize(
    ("opts", "env", "want"),
    [
        (["--bth-allow-unpushed-reason", "why"], {}, "was not checked"),
        ([], {"BTH_PUSHED_POLICY": "off"}, "was not checked"),
        ([], {"BTH_PUSHED_POLICY": "warn"}, "not pushed ("),
    ],
)
def test_submit_says_what_it_did_not_check(
    pushed: Path, cat: Path, monkeypatch, opts: list[str], env: dict, want: str
) -> None:
    _push_project(pushed)
    new_finding(pushed)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    res, job = _submit(
        pushed,
        cat,
        monkeypatch,
        [*opts, "--", "bth", "run", "--", "python", "scripts/analysis/new.py"],
    )
    assert job.called and want in res.output, res.output


def test_attested_warned_line_is_not_empty(pushed: Path, cat: Path) -> None:
    script = new_finding(pushed)
    config = pg.PushedGateConfig(policy="warn")
    entry = pg.Entry(script, sidecar=script.with_name("new.bth.toml"))
    rel, digest = pg.entry_digest(entry, cwd=pushed, config=pg.load_config(script))
    token = pg.encode_attestation({rel: pg.Attested(digest, "finding", "warned", "", "0" * 40)})
    res = bth_run(
        pushed,
        cat,
        script,
        BTH_PUSHED_ATTESTATION=token,
        BTH_PUSHED_POLICY=config.policy,
        SLURM_JOB_ID="1",
    )
    assert res.returncode == 0, res.stderr
    assert "()" not in res.stderr and "at submit" in res.stderr, res.stderr


@pytest.mark.parametrize(
    "command",
    [
        ["bash", "job.slurm"],
        ["bash", "runall"],
        ["bash job.sh && bth run -- python scripts/analysis/fin.py"],
    ],
)
def test_uninspected_shell_script_is_named(
    pushed: Path, cat: Path, monkeypatch, command: list[str]
) -> None:
    _push_project(pushed)
    for name in ("job.slurm", "runall", "job.sh"):
        write(pushed / name, "echo hi\n")
    res, job = _submit(pushed, cat, monkeypatch, ["--", *command])
    assert job.called and "was not inspected" in res.output, res.output


def test_no_uninspected_note_when_attest_is_given(pushed: Path, cat: Path, monkeypatch) -> None:
    _push_project(pushed)
    write(pushed / "job.sh", "echo hi\n")
    res, _job = _submit(pushed, cat, monkeypatch, ["--bth-attest", FIN_REL, "--", "bash", "job.sh"])
    assert "was not inspected" not in res.output, res.output


# ── W9: a node that cannot verify says so ───────────────────────────────────


@pytest.mark.parametrize("token", ["", "v1:bm90IGEgdG9rZW4"])
def test_node_refusal_says_cannot_verify(tmp_path: Path, cat: Path, token: str) -> None:
    loose = tmp_path / "node"
    script = write(loose / "fin.py", SCRIPT)
    write(loose / "fin.bth.toml", FIN_SIDECAR)
    res = bth_run(
        loose,
        cat,
        script,
        "--project-slug",
        "gateproj",
        SLURM_JOB_ID="1",
        BTH_PUSHED_ATTESTATION=token,
    )
    assert res.returncode == 1
    assert "cannot verify" in res.stderr and "not pushed:" not in res.stderr, res.stderr
    assert "--bth-attest" in res.stderr, res.stderr
    # The review's complaint: a submitted job being told to submit it with bth submit.
    assert "submit it with bth submit" not in res.stderr, res.stderr
    assert "submit the run with bth submit" not in res.stderr, res.stderr


def test_submit_hint_lines_paste_and_converge(pushed: Path, cat: Path, monkeypatch) -> None:
    _push_project(pushed)
    new_finding(pushed)
    args = ["--", "bth", "run", "--", "python", "scripts/analysis/new.py"]
    first, job = _submit(pushed, cat, monkeypatch, args)
    assert first.exit_code == 1 and not job.called, first.output
    paste(first.output, pushed, cat)
    again, job = _submit(pushed, cat, monkeypatch, args)
    assert job.called, again.output


def test_closing_dry_run_refusal_keeps_the_protocol_stream_clean(
    pushed: Path, cat: Path, monkeypatch, capsys
) -> None:
    script = new_finding(pushed)

    class _Result:
        ok = False
        errors = ["no run"]
        error_code = "closing_dry_run_failed"

        def to_dict(self) -> dict:
            return {"ok": False}

    def fake(*_a, **_kw):
        run_script(
            argv=[sys.executable, str(script)],
            project_slug="gateproj",
            catalog_dir=cat,
            output_paths=[],
            tags=[],
            cwd=pushed,
        )
        return _Result()

    monkeypatch.setattr(closing, "run_closing_dry_run", fake)
    res = closing_dry_run_tool(spec_path="spec.md", project_root=str(pushed), catalog_dir=str(cat))
    assert capsys.readouterr().out == ""
    assert res["error_code"] == "unpushed_run_code", res
    assert "git -C" in res["resolution_hint"], res
    assert "allow_unpushed_reason" not in res["resolution_hint"], res


# ── B4, W10: the record survives log mode and campaign add sees it ──────────


def _campaign(cat: Path) -> str:
    res = campaign_create_tool(name="c", project_slug="gateproj", catalog_dir=str(cat))
    return res.get("campaign_id") or res["id"]


@pytest.mark.parametrize("log_mode", ["0", "1"])
@pytest.mark.parametrize("kind", ["override", "advisory"])
def test_show_and_campaign_add_see_the_record(
    pushed: Path, cat: Path, log_mode: str, kind: str
) -> None:
    if log_mode == "1":
        (cat / "cutover.json").write_text("{}", encoding="utf-8")
    env: dict[str, str] = {}
    cid = _campaign(cat)
    script = new_finding(pushed)
    if kind == "advisory":
        write(script.with_name("new.bth.toml"), BENCH_SIDECAR)
        opts: tuple[str, ...] = ()
    else:
        opts = ("--bth-allow-unpushed-reason", "one-off")
    res = bth_run(pushed, cat, script, *opts, **env)
    run_id = one_object(res.stdout)["run_id"]
    assert run_id, res.stderr
    for step in ("before", "after"):
        shown = get_run_tool(run_id=run_id, catalog_dir=str(cat))
        assert "not" in shown.get("pushed_gate", ""), (step, shown)
        bth(pushed, cat, "compact", **env)
    added = campaign_add_tool(run_id=run_id, campaign_id=cid, catalog_dir=str(cat))
    assert added["ok"] is True, added
    assert any("not verified as pushed" in w for w in added.get("warnings", [])), added


# ── B1 for --bth-on-remote: refused before any SSH call, same short form ────


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_remote_launch_refusal_is_the_short_form(
    pushed: Path, cat: Path, monkeypatch, surface: str
) -> None:
    script = new_finding(pushed)
    _launch_stubs(monkeypatch, on_preflight=lambda **_kw: pytest.fail("ssh preflight ran"))
    token = pg.surface_var.set("cli" if surface == "cli" else "")
    try:
        res = run_tool(
            script_path=str(script),
            project_slug="gateproj",
            catalog_dir=str(cat),
            project_root=str(pushed),
            on_remote="engaging",
            allow_unbound_outputs=True,
        )
    finally:
        pg.surface_var.reset(token)
    flag = "--bth-allow-unpushed-reason" if surface == "cli" else "allow_unpushed_reason="
    assert res["error_code"] == "unpushed_run_code" and flag in res["resolution_hint"], res
    assert "pushed_gate" not in res and len(json.dumps(res)) < 2048, res
