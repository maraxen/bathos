"""Smoke-test round (#4272, review dsp_4a57bd2980686d17): output size, hints that work when
followed, visibility of weakened settings, advisory and shell-job notes."""

# pytest fixtures (pushed, cat) are imported by name; that is F811 by design.
# ruff: noqa: F811

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from bathos import pushed_gate as pg
from tests.test_pushed_gate import git, write
from tests.test_pushed_gate_wiring import (
    FIN_REL,
    FIN_SIDECAR,
    GITIGNORE,
    PY,
    SCRIPT,
    _cli,
    _commit_push,
    _push_project,
    _run,
    _untracked_finding,
    cat,  # noqa: F401 - fixture
    pushed,  # noqa: F401 - fixture
)


def _refusal_text(capsys) -> str:
    cap = capsys.readouterr()
    return cap.out + cap.err


def _hint_commands(err: str) -> list[str]:
    lines = [ln.strip() for ln in err.splitlines() if ln.strip().startswith("git -C")]
    return [command for ln in lines for command in ln.split(" && ")]


# ── M2: one summary, commands once, compact stdout ──────────────────────────


def test_refusal_stderr_is_one_summary_and_commands_once(pushed, cat, capsys) -> None:
    new = _untracked_finding(pushed)
    assert _run(pushed, cat, new) == 1
    cap = capsys.readouterr()
    commands = [ln for ln in cap.err.splitlines() if ln.startswith("git -C")]
    assert 1 <= len(commands) <= 3 and len(set(commands)) == len(commands), cap.err
    assert cap.err.count("\n") <= 8, cap.err


def test_refusal_stdout_is_one_compact_object(pushed, cat, capsys) -> None:
    new = _untracked_finding(pushed)
    assert _run(pushed, cat, new) == 1
    cap = capsys.readouterr()
    obj = json.loads(cap.out)
    assert obj["error_code"] == "unpushed_run_code"
    assert len(cap.out) < 1500, cap.out


def _refusal_bytes(pushed: Path, cat: Path, capsys, n: int) -> int:
    fin = pushed / FIN_REL
    imports = "".join(f"import mod_{i}\n" for i in range(n))
    _commit_push(pushed, FIN_REL, imports + SCRIPT)
    for i in range(n):
        p = pushed / "scripts/analysis" / f"mod_{i}.py"
        if not p.exists():
            write(p, "X = 1\n")
    capsys.readouterr()
    assert _run(pushed, cat, fin) == 1
    cap = capsys.readouterr()
    return len(cap.out) + len(cap.err)


def test_refusal_size_is_small_and_linear_for_100_untracked_imports(pushed, cat, capsys) -> None:
    size10 = _refusal_bytes(pushed, cat, capsys, 10)
    size100 = _refusal_bytes(pushed, cat, capsys, 100)
    assert size100 < 8000, size100
    assert size100 < 12 * size10, (size10, size100)


# ── M3/M4: hints that converge when followed ────────────────────────────────


def _shell(cmd: str) -> None:
    subprocess.run(cmd, shell=True, check=True, capture_output=True, text=True)


def test_hinted_push_after_amend_converges(pushed, cat, capsys) -> None:
    # Rewrite the pushed commit locally: the remote tip is no longer an ancestor of HEAD.
    write(pushed / FIN_REL, SCRIPT + "# amended\n")
    git(pushed, "commit", "-q", "--amend", "-a", "--no-edit")
    assert _run(pushed, cat, pushed / FIN_REL) == 1
    err = capsys.readouterr().err
    pushes = [c for c in _hint_commands(err) if " push " in c]
    assert pushes, err
    assert all("--force" not in c and " -f " not in c for c in pushes), pushes
    assert any("HEAD:refs/heads/bth-run-" in c for c in pushes), pushes
    assert not any(" -u " in c for c in pushes), pushes
    for c in pushes:
        _shell(c)
    assert _run(pushed, cat, pushed / FIN_REL) == 0


def test_hinted_commit_names_its_files_and_quotes_spaces(pushed, cat, capsys) -> None:
    spaced = pushed / "scripts/analysis/my fin.py"
    write(spaced, SCRIPT)
    write(pushed / "scripts/analysis/my fin.bth.toml", FIN_SIDECAR)
    write(pushed / "notes/wip.txt", "unrelated\n")
    assert _run(pushed, cat, spaced) == 1
    err = capsys.readouterr().err
    commits = [c for c in _hint_commands(err) if " commit " in c]
    assert commits, err
    tokens = shlex.split(commits[0])
    assert "--" in tokens, commits[0]
    assert sorted(tokens[tokens.index("--") + 1 :]) == [
        "scripts/analysis/my fin.bth.toml",
        "scripts/analysis/my fin.py",
    ], commits[0]
    assert "notes/wip.txt" not in commits[0]


def test_hinted_push_uses_the_upstream_remote(pushed, cat, capsys, tmp_path) -> None:
    alpha = tmp_path / "alpha.git"
    subprocess.run(["git", "init", "-q", "--bare", str(alpha)], check=True)
    git(pushed, "remote", "add", "alpha", str(alpha))
    git(pushed, "push", "-q", "-u", "alpha", "main")
    write(pushed / "scripts/analysis/later.py", SCRIPT)
    write(pushed / "scripts/analysis/later.bth.toml", FIN_SIDECAR)
    git(pushed, "add", "scripts/analysis/later.py", "scripts/analysis/later.bth.toml")
    git(pushed, "commit", "-q", "-m", "later")
    assert _run(pushed, cat, pushed / "scripts/analysis/later.py") == 1
    err = capsys.readouterr().err
    pushes = [c for c in _hint_commands(err) if " push " in c]
    assert pushes, err
    assert " alpha " in pushes[0] and " origin " not in pushes[0], pushes[0]
    assert not any(c.startswith("git ") and " fetch " in c for c in _hint_commands(err)), err


# ── M5: a weakened setting is visible on one line, and is not a full pass ───


def test_check_imports_false_is_visible_on_one_line(pushed, cat, capsys) -> None:
    write(
        pushed / ".bth.toml",
        '[project]\nslug = "gateproj"\n\n[run.pushed]\ncheck_imports = false\n',
    )
    assert _run(pushed, cat, pushed / FIN_REL) == 0
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if "check_imports" in ln]
    assert len(lines) == 1 and "uncommitted" in lines[0], err
    assert "imports are not checked" in lines[0], lines[0]


# ── M6: advisory runs print one short line and nothing on stdout ────────────


def test_advisory_run_prints_one_line_and_no_stdout(pushed, cat, capsys) -> None:
    spike = write(pushed / "work/adv.py", SCRIPT)
    write(
        pushed / "work/adv.bth.toml",
        "\n".join(line for line in FIN_SIDECAR.splitlines() if not line.startswith("stage_name"))
        + "\n",
    )
    assert _run(pushed, cat, spike) == 0
    cap = capsys.readouterr()
    gate = [ln for ln in cap.err.splitlines() if "pushed-gate" in ln]
    assert len(gate) == 1, cap.err
    assert "policy = refuse" not in gate[0], gate[0]
    assert "pushed-gate" not in cap.out, cap.out


# ── M7: shell job not inspected; no notice for a command with no script ─────


def test_shell_job_prints_one_not_inspected_line(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    write(pushed / "job.sh", "echo hi\n")
    res, _push, _job = _cli(pushed, cat, monkeypatch, ["--", "bash", str(pushed / "job.sh")])
    notes = [ln for ln in res.output.splitlines() if "job.sh" in ln and "inspected" in ln]
    assert len(notes) == 1, res.output
    assert "--bth-attest" in notes[0], notes[0]


def test_echo_prints_no_gate_line(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    res, _push, _job = _cli(pushed, cat, monkeypatch, ["--", "echo", "hi"])
    assert "pushed-gate" not in res.output, res.output


# ── M8: an override or off policy says the run was not checked ──────────────


def test_override_prints_not_checked_line(pushed, cat, capsys) -> None:
    new = _untracked_finding(pushed)
    assert _run(pushed, cat, new, allow_unpushed_reason="one-off") == 0
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if "not checked" in ln]
    assert len(lines) == 1 and "recorded" in lines[0], err


# ── M9: wording of the hints that name flags, timeouts and config typos ─────


def test_git_timeout_hint_says_retry(pushed, cat, capsys, monkeypatch) -> None:
    def slow(_root, _args, **_kw):
        raise pg._GitError("git rev-parse did not finish: timed out after 30 s")

    monkeypatch.setattr(pg, "_git", slow)
    assert _run(pushed, cat, pushed / FIN_REL) == 1
    err = capsys.readouterr().err
    assert "retry the same command" in err, err


def test_mcp_refusal_names_allow_unpushed_reason(pushed) -> None:
    new = _untracked_finding(pushed)
    record = pg.gate_record(
        pg.classify(
            sidecars=[],
            entries=[new],
            config=pg.load_config(new),
            campaign="c",
        ),
        pg.load_config(new),
        result=pg.check(
            [pg.Entry(new)], cwd=pushed, config=pg.load_config(new), level="finding", on_host=False
        ),
    )
    payload = pg.refusal_payload(record, surface="mcp")
    assert "allow_unpushed_reason" in payload["resolution_hint"], payload
    assert "--bth-allow" not in payload["resolution_hint"], payload


def test_config_typo_names_the_line_and_file(pushed, cat, capsys) -> None:
    write(pushed / ".bth.toml", '[project]\nslug = "gateproj"\n\n[run.pushed]\npolcy = "warn"\n')
    assert _run(pushed, cat, pushed / FIN_REL) == 1
    err = capsys.readouterr().err
    assert ".bth.toml:5" in err and "polcy" in err, err
    assert "fix that line" in err, err
    assert "Verify all required parameters" not in err, err


# ── M10: campaign add warns on an unpushed run; it does not refuse ──────────


def test_campaign_add_warns_on_a_run_whose_code_was_not_pushed(pushed, cat) -> None:
    new = _untracked_finding(pushed)
    assert _run(pushed, cat, new, allow_unpushed_reason="one-off") == 0
    from bathos.campaigns import campaign_add_warnings_for_run  # new seam, see implementation
    from bathos.catalog import read_runs

    run = read_runs(cat)[-1]
    warnings = campaign_add_warnings_for_run(run)
    assert len(warnings) == 1 and "not verified as pushed" in warnings[0], warnings
    assert campaign_add_warnings_for_run({"metadata": "{}"}) == []


# ── sys.path: keep the import used ──
_ = (PY, GITIGNORE, sys, pytest, _cli, _shell)


def test_bth_show_says_the_run_was_not_checked(pushed, cat) -> None:
    new = _untracked_finding(pushed)
    assert _run(pushed, cat, new, allow_unpushed_reason="one-off") == 0
    from bathos.catalog import read_runs
    from bathos.mcp import get_run_tool

    run = read_runs(cat)[-1]
    out = get_run_tool(run_id=run.id, catalog_dir=str(cat))
    assert "not checked" in out.get("pushed_gate", ""), out
    assert "one-off" in out["pushed_gate"] and "recorded" in out["pushed_gate"], out
