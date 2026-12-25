"""Wiring of the pushed-branch gate into `bth run` and the MCP run tools (#4272, Task 5).

Covers the local-run and MCP rows of the spec's test matrix, the attestation consumer on a
local run, the stderr contract, and the metadata record. Submit and `--bth-on-remote` rows are
Task 6. Git fixtures use a throwaway identity, and every run uses a temporary catalog.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from bathos import pushed_gate as pg
from bathos import remote_run, runner
from bathos.catalog import init_catalog, read_runs
from bathos.cluster import build_submit_command
from bathos.errors import BathosErrorCode, UnpushedRunCodeError
from bathos.mcp import mcp_run_tool, run_cli_tool, run_tool
from bathos.pushed_gate import (
    Attested,
    CheckResult,
    Entry,
    adjacent_sidecar,
    decode_attestation,
    encode_attestation,
    entry_digest,
    entry_files,
    load_config,
    submit_gate,
)
from bathos.runner import run_script
from tests._cyclopts_runner import CyclopticRunner
from tests.test_bth_submit import _SUBMIT_RESULT
from tests.test_pushed_gate import add_origin, commit_all, git, make_repo, write

NO_REMOTE_LINE = (
    'note: pushed-gate: no remote-tracking ref confirms this code is pushed (no_remote = "warn"); '
    "running anyway"
)
NO_ENTRY_PREFIX = "note: pushed-gate: this run has no entry file"

FIN_SIDECAR = """\
[experiment]
hypothesis = "wiring fixture"
stage_name = "validation"

[outcomes.pass]
condition = "1 = 1"
decision = "proceed"

[result_schema]
ok = "bool"
"""

BENCH_SIDECAR = """\
[benchmark]
baseline_ref = "run_none"
metric = "ns_per_day"
regression_threshold = 0.05
target = "> 1 ns/day"

[result_schema]
ns_per_day = "float"
"""

# Writes a marker next to itself (so a refused run leaves no trace) and a result file.
SCRIPT = """\
import json
import os
from pathlib import Path

Path(__file__).with_name("ran.marker").write_text("ran", encoding="utf-8")
with open(os.environ["BTH_RESULTS_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"ok": True}, fh)
"""

GITIGNORE = "outputs/\n.bth/\n"


def _stdout_json(out: str) -> dict:
    """The compact refusal object (#4272 M2): one JSON line on stdout. The fix commands are on
    stderr, once, and the stored record keeps every problem."""
    lines = [ln for ln in out.splitlines() if ln.startswith("{") and "error_code" in ln]
    assert lines, f"no refusal JSON on stdout: {out!r}"
    return json.loads(lines[-1])


def _meta(cat: Path) -> dict:
    runs = read_runs(cat)
    assert len(runs) == 1, len(runs)
    return json.loads(runs[0].metadata)


def _metas(cat: Path) -> list[dict]:
    return [json.loads(r.metadata) for r in read_runs(cat)]


def _head(repo: Path) -> str:
    """HEAD of ``repo``, or "" when it has no commit (an unborn HEAD)."""
    try:
        return git(repo, "rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return ""


@pytest.fixture
def cat(tmp_path: Path) -> Path:
    catalog = tmp_path / "catalog"
    init_catalog(catalog)
    return catalog


@pytest.fixture
def pushed(tmp_path: Path) -> Path:
    """A repository whose HEAD is pushed to a local bare origin, with a finding and an exploratory script."""
    repo = make_repo(
        tmp_path / "repo",
        {
            ".gitignore": GITIGNORE,
            "scripts/analysis/fin.py": SCRIPT,
            "scripts/analysis/fin.bth.toml": FIN_SIDECAR,
            "scripts/exp.py": SCRIPT,
        },
    )
    add_origin(repo, tmp_path / "origin.git")
    return repo


def _run(repo: Path, cat: Path, script: Path, **kw) -> int:
    return run_script(
        argv=[sys.executable, str(script)],
        project_slug="gateproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=repo,
        **kw,
    )


def _unpushed_finding(repo: Path) -> Path:
    """Commit a finding script and its sidecar without pushing them: HEAD is not on a remote."""
    write(repo / "scripts/analysis/new.py", SCRIPT)
    write(repo / "scripts/analysis/new.bth.toml", FIN_SIDECAR)
    commit_all(repo, "unpushed finding")
    return repo / "scripts/analysis/new.py"


# ── local run: refusal leaves no trace (FR-5) ────────────────────────────────


def test_local_run_refuses_unpushed(pushed: Path, cat: Path, capsys) -> None:
    script = _unpushed_finding(pushed)
    rc = _run(pushed, cat, script)
    assert rc == 1
    cap = capsys.readouterr()
    payload = _stdout_json(cap.out)
    assert payload["error_code"] == "unpushed_run_code"
    assert "head_not_pushed" in payload["kinds"]
    assert "--bth-allow-unpushed-reason" in cap.err


def test_refusal_leaves_no_trace(pushed: Path, cat: Path, capsys) -> None:
    script = _unpushed_finding(pushed)
    assert _run(pushed, cat, script) == 1
    capsys.readouterr()
    assert read_runs(cat) == []
    assert not (script.parent / "ran.marker").exists()
    assert not (pushed / "outputs").exists()
    assert git(pushed, "for-each-ref", "refs/bathos").strip() == ""
    assert len(git(pushed, "worktree", "list").splitlines()) == 1


def test_pristine_keeps_branch(pushed: Path, cat: Path, tmp_path: Path, capsys) -> None:
    git(pushed, "checkout", "-q", "-b", "feat-x")
    script = _unpushed_finding(pushed)
    rc = _run(pushed, cat, script, pristine=True, pristine_root=str(tmp_path / "pristine"))
    assert rc == 1
    cap = capsys.readouterr()
    _stdout_json(cap.out)
    assert "detached" not in cap.err.lower()
    assert "feat-x" in cap.err
    assert len(git(pushed, "worktree", "list").splitlines()) == 1


def test_pushed_run_records_metadata(pushed: Path, cat: Path) -> None:
    rc = _run(pushed, cat, pushed / "scripts/analysis/fin.py")
    assert rc == 0
    rec = _meta(cat)["pushed_gate"]
    assert rec["v"] == 1
    assert rec["level"] == "finding"
    assert rec["status"] == "passed"
    assert rec["checked_by"] == "local"
    assert rec["triggers"] == ["stage"]
    assert rec["head_sha"] == git(pushed, "rev-parse", "HEAD")
    assert rec["branch"] == "main"


def test_exploratory_run_adds_no_metadata(pushed: Path, cat: Path, monkeypatch) -> None:
    import bathos.pushed_gate as pg

    def no_git(*_a, **_k):  # a `none` run makes no git call
        raise AssertionError("git called for an exploratory run")

    monkeypatch.setattr(pg, "_git", no_git)
    rc = _run(pushed, cat, pushed / "scripts/exp.py")
    assert rc == 0
    assert "pushed_gate" not in _meta(cat)


def test_script_forged_pushed_gate_key_is_replaced(pushed: Path, cat: Path) -> None:
    forged = pushed / "scripts/analysis/forge.py"
    write(
        forged,
        "import json, os\n"
        'with open(os.environ["BTH_RESULTS_PATH"], "w") as fh:\n'
        '    json.dump({"ok": True, "pushed_gate": {"status": "forged"}}, fh)\n',
    )
    write(pushed / "scripts/analysis/forge.bth.toml", FIN_SIDECAR)
    commit_all(pushed, "forge fixture")
    git(pushed, "push", "-q", "origin", "main")
    assert _run(pushed, cat, forged) == 0
    assert _meta(cat)["pushed_gate"]["status"] == "passed"


def test_metadata_survives_nondict_result(pushed: Path, cat: Path) -> None:
    listy = pushed / "scripts/analysis/listy.py"
    write(
        listy,
        "import json, os\n"
        'with open(os.environ["BTH_RESULTS_PATH"], "w") as fh:\n'
        "    json.dump([1, 2], fh)\n",
    )
    write(pushed / "scripts/analysis/listy.bth.toml", FIN_SIDECAR)
    commit_all(pushed, "listy fixture")
    git(pushed, "push", "-q", "origin", "main")
    _run(pushed, cat, listy)
    assert _meta(cat)["pushed_gate"]["status"] == "passed"


# ── stderr contract (FR-10) ──────────────────────────────────────────────────


def test_no_remote_prints_one_stderr_line(no_remote_repo: Path, cat: Path, capsys) -> None:
    script = no_remote_repo / "scripts/analysis/fin.py"
    write(script, SCRIPT)
    write(no_remote_repo / "scripts/analysis/fin.bth.toml", FIN_SIDECAR)
    assert _run(no_remote_repo, cat, script) == 0
    assert _run(no_remote_repo, cat, script) == 0
    captured = capsys.readouterr()
    assert captured.err.count(NO_REMOTE_LINE) == 1
    assert NO_REMOTE_LINE not in captured.out
    assert [m["pushed_gate"]["status"] for m in _metas(cat)] == ["no_remote", "no_remote"]


def test_no_remote_off_prints_nothing(tmp_path: Path, cat: Path, capsys) -> None:
    repo = make_repo(
        tmp_path / "repo",
        {
            ".gitignore": GITIGNORE,
            ".bth.toml": f'[project]\nslug = "gateproj"\nroot = "{tmp_path / "repo"}"\n'
            '\n[run.pushed]\nno_remote = "off"\n',
            "scripts/analysis/fin.py": SCRIPT,
            "scripts/analysis/fin.bth.toml": FIN_SIDECAR,
        },
    )
    assert _run(repo, cat, repo / "scripts/analysis/fin.py") == 0
    assert NO_REMOTE_LINE not in capsys.readouterr().err
    assert _meta(cat)["pushed_gate"]["status"] == "no_remote"


def test_no_entry_file_local_level_none_prints_nothing(pushed: Path, cat: Path, capsys) -> None:
    """Locally the arguments are resolved, so a level-none run with no entry file says nothing."""
    rc = run_script(
        argv=[sys.executable, "-c", "print('hi')"],
        project_slug="gateproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=pushed,
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert NO_ENTRY_PREFIX not in captured.err
    assert "pushed-gate" not in captured.err


def test_no_entry_file_finding_prints_notice(pushed: Path, cat: Path, capsys) -> None:
    """A finding with no entry file (a pushed validation sidecar) still prints the one note."""
    rc = run_script(
        argv=[sys.executable, "-c", "print('hi')"],
        project_slug="gateproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=pushed,
        sidecar_path=str(pushed / "scripts/analysis/fin.bth.toml"),
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err.count(NO_ENTRY_PREFIX) == 1
    assert NO_ENTRY_PREFIX not in captured.out


def test_missing_sidecar_exits_before_gate(pushed: Path, cat: Path, capsys) -> None:
    rc = _run(pushed, cat, pushed / "scripts/exp.py", sidecar_path="nope.bth.toml")
    assert rc == 1
    assert "sidecar not found" in capsys.readouterr().err


# ── advisory runs (FR-13) ────────────────────────────────────────────────────


def test_advisory_unpushed_warns_and_runs(pushed: Path, cat: Path, capsys) -> None:
    write(pushed / "scripts/analysis/bench.py", SCRIPT)
    write(pushed / "scripts/analysis/bench.bth.toml", BENCH_SIDECAR)
    commit_all(pushed, "bench unpushed")
    assert _run(pushed, cat, pushed / "scripts/analysis/bench.py") == 0
    err = capsys.readouterr().err
    assert err.count("pushed-gate:") == 1, err
    assert "advisory run, not blocked" in err
    rec = _meta(cat)["pushed_gate"]
    assert rec["level"] == "advisory"
    assert rec["status"] == "warned"


def test_advisory_outside_git_warns(tmp_path: Path, cat: Path, capsys) -> None:
    script = tmp_path / "loose" / "bench.py"
    write(script, SCRIPT)
    write(tmp_path / "loose" / "bench.bth.toml", BENCH_SIDECAR)
    assert _run(tmp_path / "loose", cat, script) == 0
    err = capsys.readouterr().err
    assert "advisory run, not blocked" in err, err
    assert _meta(cat)["pushed_gate"]["status"] == "warned"


def test_advisory_under_policy_off_records_only(
    pushed: Path, cat: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BTH_PUSHED_POLICY", "off")
    write(pushed / "scripts/analysis/bench.py", SCRIPT)
    write(pushed / "scripts/analysis/bench.bth.toml", BENCH_SIDECAR)
    commit_all(pushed, "bench unpushed")
    assert _run(pushed, cat, pushed / "scripts/analysis/bench.py") == 0
    err = capsys.readouterr().err
    assert err.count("pushed-gate:") == 1, err
    assert "this run was not checked" in err
    assert _meta(cat)["pushed_gate"]["status"] == "off"


# ── refusals outside git, config, and git failures ───────────────────────────


def test_finding_outside_git_refused(tmp_path: Path, cat: Path, capsys) -> None:
    script = tmp_path / "loose" / "fin.py"
    write(script, SCRIPT)
    write(tmp_path / "loose" / "fin.bth.toml", FIN_SIDECAR)
    assert _run(tmp_path / "loose", cat, script) == 1
    payload = _stdout_json(capsys.readouterr().out)
    assert set(payload["kinds"]) == {"outside_repo"}


def test_override_reason_records_exempt(pushed: Path, cat: Path) -> None:
    script = _unpushed_finding(pushed)
    rc = _run(pushed, cat, script, allow_unpushed_reason="one-off rerun")
    assert rc == 0
    rec = _meta(cat)["pushed_gate"]
    assert rec["status"] == "exempt"
    assert rec["exempt_reason"] == "cli:one-off rerun"


def test_config_error_is_invalid_param_for_none_runs(pushed: Path, cat: Path, capsys) -> None:
    write(pushed / ".bth.toml", '[run.pushed]\npolicy = "maybe"\n')
    rc = run_script(
        argv=[sys.executable, "-c", "print(1)"],
        project_slug="gateproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=pushed,
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert payload["error_code"] == BathosErrorCode.INVALID_PARAM.value


def test_git_error_is_refusal_not_traceback(pushed: Path, cat: Path, monkeypatch, capsys) -> None:
    import bathos.pushed_gate as pg

    def broken(*_a, **_k):
        raise pg._GitError("git timed out")

    monkeypatch.setattr(pg, "_git", broken)
    script = pushed / "scripts/analysis/fin.py"
    assert _run(pushed, cat, script) == 1
    payload = _stdout_json(capsys.readouterr().out)
    assert set(payload["kinds"]) == {"git_error"}


def test_exploratory_dash_m_run_ignores_git_failure(pushed: Path, cat: Path, monkeypatch) -> None:
    import bathos.pushed_gate as pg

    write(pushed / "pkg/__init__.py", "")
    write(pushed / "pkg/run.py", "print('ok')\n")
    commit_all(pushed, "pkg")

    def broken(*_a, **_k):
        raise pg._GitError("git timed out")

    monkeypatch.setattr(pg, "_git", broken)
    rc = run_script(
        argv=[sys.executable, "-m", "pkg.run"],
        project_slug="gateproj",
        catalog_dir=cat,
        output_paths=[],
        tags=[],
        cwd=pushed,
    )
    assert rc == 0


# ── attestation consumer on a local run (FR-7) ───────────────────────────────


def _attest(repo: Path, script: Path, *, level: str, status: str) -> str:
    """The attestation a submit would send for ``script``: digests computed as the node will (no git)."""
    cfg = load_config(script)
    entries = [
        dataclasses.replace(e, sidecar=adjacent_sidecar(e.path))
        for e in entry_files([sys.executable, str(script)], repo)
    ]
    head = _head(repo)
    attested: dict[str, Attested] = {}
    for entry in entries:
        rel, digest = entry_digest(entry, cwd=repo, config=cfg)
        attested[rel] = Attested(
            digest=digest, level=level, status=status, reason="", head_sha=head
        )
    return encode_attestation(attested)


def test_node_attestation_skip_and_mismatch(pushed: Path, cat: Path, monkeypatch) -> None:
    script = _unpushed_finding(pushed)
    monkeypatch.setenv(
        "BTH_PUSHED_ATTESTATION", _attest(pushed, script, level="finding", status="passed")
    )
    assert _run(pushed, cat, script) == 0
    assert _meta(cat)["pushed_gate"]["checked_by"] == "attestation"


def test_node_attestation_mismatch_checks_locally(
    pushed: Path, cat: Path, monkeypatch, capsys
) -> None:
    script = _unpushed_finding(pushed)
    monkeypatch.setenv(
        "BTH_PUSHED_ATTESTATION", _attest(pushed, script, level="finding", status="passed")
    )
    script.write_text(SCRIPT + "# changed after attestation\n", encoding="utf-8")
    assert _run(pushed, cat, script) == 1
    assert _stdout_json(capsys.readouterr().out)["error_code"] == "unpushed_run_code"


def test_attestation_weaker_entry_not_skipped(pushed: Path, cat: Path, monkeypatch) -> None:
    script = _unpushed_finding(pushed)
    monkeypatch.setenv(
        "BTH_PUSHED_ATTESTATION", _attest(pushed, script, level="advisory", status="passed")
    )
    assert _run(pushed, cat, script) == 1


def test_attested_no_remote_prints_one_stderr_line(
    no_remote_repo: Path, cat: Path, monkeypatch, capsys
) -> None:
    script = no_remote_repo / "scripts/analysis/fin.py"
    write(script, SCRIPT)
    write(no_remote_repo / "scripts/analysis/fin.bth.toml", FIN_SIDECAR)
    monkeypatch.setenv(
        "BTH_PUSHED_ATTESTATION",
        _attest(no_remote_repo, script, level="finding", status="no_remote"),
    )
    assert _run(no_remote_repo, cat, script) == 0
    assert capsys.readouterr().err.count(NO_REMOTE_LINE) == 1
    assert _meta(cat)["pushed_gate"]["checked_by"] == "attestation"


def test_node_sha_differs_skips(pushed: Path, cat: Path, tmp_path: Path, monkeypatch) -> None:
    """A copy without .git, claiming another commit: the attestation still skips; head_match says differs."""
    script = pushed / "scripts/analysis/fin.py"
    value = _attest(pushed, script, level="finding", status="passed")
    copy = tmp_path / "node_copy"
    shutil.copytree(pushed / "scripts", copy / "scripts")
    (copy / ".myxcel_provenance.json").write_text(
        json.dumps({"git_sha": "0" * 40}), encoding="utf-8"
    )
    monkeypatch.setenv("BTH_PUSHED_ATTESTATION", value)
    assert _run(copy, cat, copy / "scripts/analysis/fin.py") == 0
    rec = _meta(cat)["pushed_gate"]
    assert rec["checked_by"] == "attestation"
    assert rec["head_match"] == "differs"


@pytest.mark.parametrize(
    ("source", "expected"),
    [("git", "git"), ("myxcel-sidecar", "claimed"), ("myxcel-env", "claimed")],
)
def test_only_a_commit_read_from_git_counts_as_git(
    tmp_path: Path, monkeypatch, source: str, expected: str
) -> None:
    """On a real node a verified push manifest supplies the commit; the record must not say git did."""
    from bathos.git import GitState

    state = GitState(hash="a" * 40, branch="main", dirty=False, provenance_source=source)
    monkeypatch.setattr(runner, "capture_run_git_state", lambda *_: state)
    assert runner._pushed_node_sha(tmp_path / "x.py", tmp_path) == ("a" * 40, expected)


def test_slurm_without_attestation_no_git_refused(tmp_path: Path, cat: Path, monkeypatch) -> None:
    loose = tmp_path / "loose"
    write(loose / "fin.py", SCRIPT)
    write(loose / "fin.bth.toml", FIN_SIDECAR)
    monkeypatch.setenv("SLURM_JOB_ID", "12345")
    assert _run(loose, cat, loose / "fin.py") == 1


# ── MCP run tools (FR-11) ────────────────────────────────────────────────────


def test_mcp_refusal_envelope(pushed: Path, cat: Path) -> None:
    script = _unpushed_finding(pushed)
    res = run_tool(
        script_path=str(script),
        project_slug="gateproj",
        catalog_dir=str(cat),
        project_root=str(pushed),
    )
    assert res["ok"] is False
    assert res["error_code"] == "unpushed_run_code"
    assert res["resolution_hint"]
    assert "pushed_gate" not in res and res["kinds"] == ["head_not_pushed"]
    assert read_runs(cat) == []


def test_override_flag_records_exempt(pushed: Path, cat: Path) -> None:
    script = _unpushed_finding(pushed)
    res = run_tool(
        script_path=str(script),
        project_slug="gateproj",
        catalog_dir=str(cat),
        project_root=str(pushed),
        allow_unpushed_reason="rerun for figure 3",
    )
    assert res["success"] is True
    assert _meta(cat)["pushed_gate"]["status"] == "exempt"


def test_config_error_envelope_is_ok_false(pushed: Path, cat: Path) -> None:
    write(pushed / ".bth.toml", '[run.pushed]\npolicy = "maybe"\n')
    res = run_tool(
        script_path=str(pushed / "scripts/exp.py"),
        project_slug="gateproj",
        catalog_dir=str(cat),
        project_root=str(pushed),
    )
    assert res["ok"] is False
    assert res["error_code"] == "invalid_param"


def test_run_cli_tool_new_params_wire() -> None:
    for fn in (run_tool, run_cli_tool, mcp_run_tool):
        name = "bth_allow_unpushed_reason" if fn is run_cli_tool else "allow_unpushed_reason"
        param = inspect.signature(fn).parameters[name]
        assert param.default == ""
        assert param.annotation in (str, "str"), (fn.__name__, param.annotation)


# ── submit and remote launch (#4272, Task 6, FR-6 to FR-8) ───────────────────

FIN_REL = "scripts/analysis/fin.py"
NEW_REL = "scripts/analysis/new.py"


def _submit(repo: Path, command: list[str], **kw) -> object:
    return submit_gate(command, cwd=repo, config_start=repo, submit_sidecar=None, **kw)


def test_submit_gate_refuses_unpushed_finding(pushed: Path) -> None:
    script = _unpushed_finding(pushed)
    res = _submit(pushed, [sys.executable, str(script)])
    assert res.attestation is None
    assert res.refusal is not None
    assert res.refusal["error_code"] == "unpushed_run_code"


def test_submit_gate_pushed_finding_attests_its_entry(pushed: Path) -> None:
    res = _submit(pushed, [sys.executable, str(pushed / FIN_REL)])
    assert res.refusal is None
    att = decode_attestation(res.attestation or "")
    assert att is not None and set(att) == {FIN_REL}
    assert att[FIN_REL].level == "finding"
    assert att[FIN_REL].status == "passed"


def test_submit_gate_override_covers_every_entry(pushed: Path) -> None:
    script = _unpushed_finding(pushed)
    res = _submit(pushed, [sys.executable, str(script)], submit_override="one-off reason")
    assert res.refusal is None
    att = decode_attestation(res.attestation or "")
    assert att is not None and att[NEW_REL].status == "exempt"


def test_submit_gate_no_entry_file_notes_and_attests_nothing(pushed: Path) -> None:
    fin_sidecar = pushed / "scripts/analysis/fin.bth.toml"
    res = _submit(
        pushed,
        ["bth", "run", "--sidecar", str(fin_sidecar), "--", sys.executable, "-c", "print(1)"],
    )
    assert res.refusal is None
    assert res.attestation is None
    assert any("has no entry file" in line for line in res.lines)


def test_submit_gate_unreadable_segment_notes_and_attests_nothing(pushed: Path) -> None:
    res = _submit(pushed, ['bth run "unterminated'])
    assert res.refusal is None
    assert res.attestation is None
    assert any("cannot be read" in line for line in res.lines)


def test_submit_gate_sidecar_not_a_file_gets_no_attestation(pushed: Path) -> None:
    res = _submit(
        pushed,
        ["bth", "run", "--sidecar", "${SD}/v.toml", "--", sys.executable, str(pushed / FIN_REL)],
    )
    assert res.attestation is None
    assert any("not a file" in line for line in res.lines)


def test_submit_gate_missing_sidecar_on_a_finding_gets_no_attestation(pushed: Path) -> None:
    """A campaign makes the run a finding even though its sidecar is missing, so the
    no-attestation rule for a sidecar that is not a file is what this test isolates."""
    res = _submit(
        pushed,
        [
            "bth",
            "run",
            "--sidecar",
            "${SD}/v.toml",
            "--campaign-id",
            "holiday",
            "--",
            sys.executable,
            str(pushed / FIN_REL),
        ],
    )
    assert res.attestation is None
    assert any("not a file" in line for line in res.lines)


def test_submit_gate_unparseable_sidecar_blocks(pushed: Path) -> None:
    bad = write(pushed / "scripts/analysis/bad.bth.toml", "[experiment\n")
    res = _submit(
        pushed,
        ["bth", "run", "--sidecar", str(bad), "--", sys.executable, str(pushed / FIN_REL)],
    )
    assert res.refusal is not None
    assert res.refusal["error_code"] == "sidecar_invalid"


def test_submit_gate_same_script_two_sidecars_is_a_conflict(pushed: Path) -> None:
    _commit_push(
        pushed,
        "scripts/analysis/other.bth.toml",
        FIN_SIDECAR.replace("wiring fixture", "a second invocation"),
    )
    other = pushed / "scripts/analysis/other.bth.toml"
    fin_sidecar = pushed / "scripts/analysis/fin.bth.toml"
    line = (
        f"bth run --sidecar {fin_sidecar} -- {sys.executable} {pushed / FIN_REL} && "
        f"bth run --sidecar {other} -- {sys.executable} {pushed / FIN_REL}"
    )
    res = _submit(pushed, [line])
    assert res.refusal is not None
    assert "attestation_conflict" in res.refusal["error"]
    assert res.attestation is None


def test_submit_gate_inline_override_is_not_shared_across_segments(pushed: Path) -> None:
    unpushed = _unpushed_finding(pushed)
    line = (
        f"bth run --bth-allow-unpushed-reason why -- {sys.executable} {pushed / FIN_REL} && "
        f"bth run -- {sys.executable} {unpushed}"
    )
    res = _submit(pushed, [line])
    assert any("is ignored" in ln for ln in res.lines)
    assert res.refusal is not None
    assert res.refusal["error_code"] == "unpushed_run_code"


def test_submit_attestation_prefix_is_stable() -> None:
    plain = build_submit_command(["python", "x.py"])
    prefixed = build_submit_command(["python", "x.py"], attestation="v1:abc")
    assert prefixed == "export BTH_PUSHED_ATTESTATION=v1:abc;\n" + plain
    assert build_submit_command(["python", "x.py"], attestation=None) == plain


def test_submit_cli_refuses_unpushed_before_any_push(pushed: Path, cat: Path, monkeypatch) -> None:
    """The CLI runs the gate before resolve_cluster_config: no push and no submit_job call."""
    from bathos import cluster
    from bathos import epistemic as epistemic_mod
    from bathos.cli_cyclopts import submit

    script = _unpushed_finding(pushed)
    (pushed / ".bth.toml").write_text(
        '[project]\nslug = "gateproj"\n'
        f'root = "{pushed}"\n\n[slurm]\nremote = "engaging"\npreset = "gpu"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(pushed)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setattr(epistemic_mod, "check_epistemic_blockers_for_run", lambda **_kw: None)
    pushes: list[tuple] = []
    jobs: list[tuple] = []
    monkeypatch.setattr(cluster, "push_project", lambda *a, **_kw: pushes.append(a))
    monkeypatch.setattr(cluster, "submit_job", lambda *a, **_kw: jobs.append(a))
    with pytest.raises(SystemExit) as exc:
        submit(command=[sys.executable, str(script)])
    assert exc.value.code == 1
    assert pushes == []
    assert jobs == []


def _commit_push(repo: Path, rel: str, text: str) -> None:
    """Commit and push one file: the pushed check needs it tracked and on the remote."""
    write(repo / rel, text)
    commit_all(repo, f"add {rel}")
    git(repo, "push", "-q", "origin", "HEAD")


def _project_toml(repo: Path) -> None:
    """The project's .bth.toml. The node resolves its base from it, as the submit side does."""
    _commit_push(repo, ".bth.toml", f'[project]\nslug = "gateproj"\nroot = "{repo}"\n')


def _copy_without_git(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git"))
    return dst


def test_node_copy_without_git_skips_on_matching_attestation(
    pushed: Path, tmp_path: Path, monkeypatch
) -> None:
    """Submit side in a pushed repository; node side on a copy with no .git: skipped, not re-checked."""
    _project_toml(pushed)
    att = _submit(pushed, [sys.executable, str(pushed / FIN_REL)]).attestation
    assert att
    node = _copy_without_git(pushed, tmp_path / "node")
    node_cat = tmp_path / "node_cat"
    init_catalog(node_cat)
    monkeypatch.setenv("BTH_PUSHED_ATTESTATION", att)
    rc = _run(node, node_cat, node / FIN_REL)
    assert rc == 0
    assert _meta(node_cat)["pushed_gate"]["checked_by"] == "attestation"


def test_node_copy_without_git_refuses_after_an_edit(
    pushed: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    """One file edited on the node: the digest differs, so nothing is skipped and the copy has no git."""
    _project_toml(pushed)
    att = _submit(pushed, [sys.executable, str(pushed / FIN_REL)]).attestation
    assert att
    node = _copy_without_git(pushed, tmp_path / "node")
    (node / FIN_REL).write_text(SCRIPT + "\n# edited on the node\n", encoding="utf-8")
    node_cat = tmp_path / "node_cat"
    init_catalog(node_cat)
    monkeypatch.setenv("BTH_PUSHED_ATTESTATION", att)
    rc = _run(node, node_cat, node / FIN_REL)
    assert rc == 1
    assert _stdout_json(capsys.readouterr().out)["error_code"] == "unpushed_run_code"
    assert not (node / "ran.marker").exists()


def _launch_stubs(monkeypatch, *, on_preflight=None) -> None:
    monkeypatch.setattr(
        remote_run,
        "_resolve_remote_config",
        lambda _name, _cwd: ("host.example", "/remote/root", "gateproj"),
    )
    monkeypatch.setattr(
        remote_run,
        "_run_remote_preflight",
        on_preflight
        or (
            lambda **_kw: {
                "bth_cmd": ["bth"],
                "remote_worktree": "/remote/root",
                "remote_log_mode": False,
                "worktree_exists": True,
            }
        ),
    )


def test_launch_refuses_unpushed_before_stub_and_ssh(pushed: Path, cat: Path, monkeypatch) -> None:
    script = _unpushed_finding(pushed)
    _launch_stubs(monkeypatch, on_preflight=lambda **_kw: pytest.fail("ssh preflight ran"))
    monkeypatch.setattr(
        remote_run,
        "_emit_remote_dispatched_stub",
        lambda **_kw: pytest.fail("stub written before the gate"),
    )
    with pytest.raises(UnpushedRunCodeError) as exc:
        remote_run.launch_remote_run(
            script_path=str(script),
            remote_name="engaging",
            cwd=pushed,
            catalog_dir=cat,
            allow_unbound_outputs=True,
        )
    assert exc.value.payload["error_code"] == "unpushed_run_code"


def test_launch_forwards_attestation_and_override(pushed: Path, cat: Path, monkeypatch) -> None:
    class _Stop(Exception):
        pass

    seen: dict = {}

    def capture_shell(**kw):
        seen.update(kw)
        raise _Stop()

    _launch_stubs(monkeypatch)
    monkeypatch.setattr(remote_run, "_build_remote_bth_run_shell", capture_shell)
    with pytest.raises(_Stop):
        remote_run.launch_remote_run(
            script_path=str(pushed / FIN_REL),
            remote_name="engaging",
            cwd=pushed,
            catalog_dir=cat,
            allow_unbound_outputs=True,
        )
    assert seen["pushed_attestation"].startswith("v1:")
    assert seen["allow_unpushed_reason"] == ""


def test_launch_override_reaches_the_remote_shell(pushed: Path, cat: Path, monkeypatch) -> None:
    class _Stop(Exception):
        pass

    seen: dict = {}

    def capture_shell(**kw):
        seen.update(kw)
        raise _Stop()

    script = _unpushed_finding(pushed)
    _launch_stubs(monkeypatch)
    monkeypatch.setattr(remote_run, "_build_remote_bth_run_shell", capture_shell)
    with pytest.raises(_Stop):
        remote_run.launch_remote_run(
            script_path=str(script),
            remote_name="engaging",
            cwd=pushed,
            catalog_dir=cat,
            allow_unbound_outputs=True,
            allow_unpushed_reason="one-off reason",
        )
    assert seen["allow_unpushed_reason"] == "one-off reason"
    assert seen["pushed_attestation"].startswith("v1:")


# ── PR 283 review round: CLI single strings, non-bth segments, W1/W3/W4, digest order, kill tests ──
def _untracked_finding(repo: Path) -> Path:
    """A finding script and its sidecar written but never added: the gate names each file as untracked."""
    write(repo / NEW_REL, SCRIPT)
    write(repo / "scripts/analysis/new.bth.toml", FIN_SIDECAR)
    return repo / NEW_REL


PY = sys.executable
WORK_EXP = "work/exp.py"


def _push_project(repo: Path) -> None:
    """Commit and push the project .bth.toml with a cluster section. Call before writing unpushed files."""
    _commit_push(
        repo,
        ".bth.toml",
        f'[project]\nslug = "gateproj"\nroot = "{repo}"\n\n[slurm]\nremote = "engaging"\npreset = "gpu"\n',
    )


def _cli(repo: Path, cat: Path, monkeypatch, args: list[str]):
    """Run `bth submit --no-wait ARGS` through the real CLI app; cluster calls are spies."""
    from bathos import epistemic as epistemic_mod
    from bathos.cli_cyclopts import app

    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    monkeypatch.setattr(epistemic_mod, "check_epistemic_blockers_for_run", lambda **_kw: None)
    with (
        patch("bathos.cluster.push_project") as push,
        patch("bathos.cluster.submit_job", return_value=_SUBMIT_RESULT) as job,
    ):
        res = CyclopticRunner().invoke(app, ["submit", "--no-wait", *args])
    return res, push, job


def _sent_attestation(job) -> dict | None:
    """The attestation the submit put on the command line, decoded, or None."""
    assert job.called, "submit_job was not called"
    for line in job.call_args.args[3].splitlines():
        if line.startswith("export BTH_PUSHED_ATTESTATION="):
            return decode_attestation(line.split("=", 1)[1].rstrip(";"))
    return None


@pytest.mark.parametrize("sep", [" && ", " ; ", "\n"])
def test_cli_single_string_compound_refuses_unpushed_second(pushed, cat, monkeypatch, sep) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {pushed / FIN_REL}{sep}{PY} {new}"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output
    job.assert_not_called()


def test_cli_two_bth_runs_refuses_unpushed_second(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(
        pushed, cat, monkeypatch, [f"bth run {pushed / FIN_REL} && bth run {new}"]
    )
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output
    job.assert_not_called()


def test_cli_override_on_second_run_does_not_cover_first(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    line = f"bth run {new} && bth run {pushed / FIN_REL} --bth-allow-unpushed-reason 'for ok only'"
    res, _push, job = _cli(pushed, cat, monkeypatch, [line])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output
    job.assert_not_called()


def test_cli_sidecar_on_later_run_does_not_apply_to_first(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    _commit_push(pushed, "work/c.py", "print('c')\n")
    write(pushed / "work/a.py", "print('a')\n")  # unpushed, no sidecar: level none on its own
    fin_sidecar = pushed / "scripts/analysis/fin.bth.toml"
    line = (
        f"bth run {pushed / 'work/a.py'} && bth run --sidecar {fin_sidecar} {pushed / 'work/c.py'}"
    )
    res, _push, job = _cli(pushed, cat, monkeypatch, [line])
    assert res.exit_code == 0, res.output
    assert set(_sent_attestation(job) or {}) == {"work/c.py"}


def test_cli_single_plain_bth_run_is_attested(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"bth run {pushed / FIN_REL}"])
    assert res.exit_code == 0, res.output
    assert set(_sent_attestation(job) or {}) == {FIN_REL}


def test_cli_extra_py_argument_with_sidecar_is_checked(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {pushed / FIN_REL} --config {new}"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_driver_checks_the_finding_it_is_given(pushed, cat, monkeypatch) -> None:
    write(pushed / "work/driver.py", "print('driver')\n")
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {pushed / 'work/driver.py'} {new}"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_dash_m_module_is_checked(pushed, cat, monkeypatch) -> None:
    write(pushed / "pkg/__init__.py", "")
    _push_project(pushed)
    write(pushed / "pkg/mod.py", "print('mod')\n")
    write(pushed / "pkg/mod.bth.toml", FIN_SIDECAR)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} -m pkg.mod"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_submit_sidecar_applies_when_inner_run_says_no_sidecar(
    pushed, cat, monkeypatch
) -> None:
    _push_project(pushed)
    plain = write(pushed / "work/n.py", "print('n')\n")  # unpushed, no adjacent sidecar
    fin_sidecar = pushed / "scripts/analysis/fin.bth.toml"
    res, _push, job = _cli(
        pushed,
        cat,
        monkeypatch,
        ["--sidecar", str(fin_sidecar), "--", "bth", "run", "--no-sidecar", str(plain)],
    )
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_override_with_unreadable_import_attests_nothing_and_does_not_traceback(
    pushed, cat, monkeypatch
) -> None:
    _push_project(pushed)
    helper = write(pushed / "scripts/analysis/helper.py", "X = 1\n")
    imp = write(pushed / "scripts/analysis/imp.py", "import helper\n" + SCRIPT)
    write(pushed / "scripts/analysis/imp.bth.toml", FIN_SIDECAR)
    helper.chmod(0)
    try:
        res, _push, job = _cli(
            pushed, cat, monkeypatch, ["--bth-allow-unpushed-reason", "one-off", f"{PY} {imp}"]
        )
    finally:
        helper.chmod(0o644)
    assert res.exception is None or isinstance(res.exception, SystemExit), repr(res.exception)
    assert "could not read" in res.output
    assert _sent_attestation(job) is None


def test_unparseable_adjacent_sidecar_is_sidecar_invalid_not_a_traceback(
    pushed, cat, monkeypatch
) -> None:
    _push_project(pushed)
    bad = write(pushed / "scripts/analysis/bad.py", "print('bad')\n")
    write(pushed / "scripts/analysis/bad.bth.toml", "[experiment\n")
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {bad}"])
    assert res.exception is None or isinstance(res.exception, SystemExit), repr(res.exception)
    assert res.exit_code == 1
    assert "BLOCKED [sidecar_invalid]" in res.output
    job.assert_not_called()


def test_digest_is_taken_before_the_check(pushed, monkeypatch) -> None:
    fin = pushed / FIN_REL
    expected = entry_digest(
        Entry(path=fin, sidecar=adjacent_sidecar(fin)), cwd=pushed, config=load_config(fin)
    )[1]

    def edit_then_pass(_entries, **_kw):
        fin.write_text(SCRIPT + "# edited between the digest and the check\n", encoding="utf-8")
        return CheckResult(status="passed")

    monkeypatch.setattr(pg, "check", edit_then_pass)
    res = _submit(pushed, [PY, str(fin)])
    att = decode_attestation(res.attestation or "")
    assert att is not None and att[FIN_REL].digest == expected


def test_exploratory_run_strips_script_forged_pushed_gate_key(pushed, cat) -> None:
    forged = write(
        pushed / "work/forge_exp.py",
        "import json, os\n"
        'with open(os.environ["BTH_RESULTS_PATH"], "w") as fh:\n'
        '    json.dump({"ok": True, "pushed_gate": {"status": "forged"}}, fh)\n',
    )
    commit_all(pushed, "forge exploratory fixture")
    git(pushed, "push", "-q", "origin", "main")
    assert _run(pushed, cat, forged) == 0
    assert "pushed_gate" not in _meta(cat)


def test_slurm_host_refuses_no_remote_finding_when_policy_is_warn(
    tmp_path: Path, cat, monkeypatch
) -> None:
    root = tmp_path / "nr"
    repo = make_repo(
        root,
        {
            ".gitignore": GITIGNORE,
            ".bth.toml": f'[project]\nslug = "gateproj"\nroot = "{root}"\n\n[run.pushed]\nno_remote = "warn"\n',
            "scripts/analysis/fin.py": SCRIPT,
            "scripts/analysis/fin.bth.toml": FIN_SIDECAR,
        },
    )
    assert _run(repo, cat, repo / FIN_REL) == 0  # off a host: no_remote warns and runs
    monkeypatch.setenv("SLURM_JOB_ID", "4242")
    assert _run(repo, cat, repo / FIN_REL) == 1  # on a host: unverifiable, refused


def test_cli_sends_no_attestation_only_when_nothing_is_checked(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {pushed / 'work/driver.py'}"])
    assert res.exit_code == 0, res.output
    assert _sent_attestation(job) is None


def test_cli_override_covers_every_entry(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(
        pushed, cat, monkeypatch, ["--bth-allow-unpushed-reason", "one-off", f"{PY} {new}"]
    )
    assert res.exit_code == 0, res.output
    assert _sent_attestation(job)[NEW_REL].status == "exempt"


def test_cli_campaign_id_on_a_plain_script_makes_it_a_finding(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    exp = write(pushed / WORK_EXP, "print('e')\n")
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {exp} --campaign-id holiday"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_deciding_check_on_a_plain_script_makes_it_a_finding(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    exp = write(pushed / WORK_EXP, "print('e')\n")
    res, _push, job = _cli(pushed, cat, monkeypatch, [f"{PY} {exp} --deciding-check-for check1"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_bth_attest_names_a_script_behind_a_wrapper(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    res, _push, job = _cli(pushed, cat, monkeypatch, ["--bth-attest", str(new), "bash job.sh"])
    assert res.exit_code == 1, res.output
    assert "BLOCKED [unpushed_run_code]" in res.output


def test_cli_submit_sidecar_is_injected_into_a_bare_bth_run(pushed, cat, monkeypatch) -> None:
    n = write(pushed / "work/n2.py", "print('n2')\n")
    _push_project(pushed)
    sidecar = write(
        pushed / "work/untracked.bth.toml", FIN_SIDECAR
    )  # untracked: refused if checked
    res, _push, job = _cli(
        pushed, cat, monkeypatch, ["--sidecar", str(sidecar), "bth", "run", str(n)]
    )
    assert res.exit_code == 1, res.output
    assert "untracked" in res.output


def test_launch_deciding_check_makes_a_plain_script_a_finding(pushed, cat, monkeypatch) -> None:
    exp = write(pushed / WORK_EXP, "print('e')\n")
    _launch_stubs(monkeypatch)

    def _stop(**_kw):
        raise AssertionError("launch went on past the gate")

    monkeypatch.setattr(remote_run, "_build_remote_bth_run_shell", _stop)
    with pytest.raises(UnpushedRunCodeError):
        remote_run.launch_remote_run(
            script_path=str(exp),
            remote_name="engaging",
            cwd=pushed,
            catalog_dir=cat,
            allow_unbound_outputs=True,
            deciding_check_for="check1",
        )


def test_launch_campaign_makes_a_plain_script_a_finding(pushed, cat, monkeypatch) -> None:
    exp = write(pushed / WORK_EXP, "print('e')\n")
    _launch_stubs(monkeypatch)

    def _stop(**_kw):
        raise AssertionError("launch went on past the gate")

    monkeypatch.setattr(remote_run, "_build_remote_bth_run_shell", _stop)
    with pytest.raises(UnpushedRunCodeError):
        remote_run.launch_remote_run(
            script_path=str(exp),
            remote_name="engaging",
            cwd=pushed,
            catalog_dir=cat,
            allow_unbound_outputs=True,
            campaign_id="holiday",
        )


def test_launch_returns_the_gate_advisories(tmp_path: Path, cat, monkeypatch) -> None:
    """A finding with no remote and no_remote = "warn" is a gate advisory the launch must return."""
    root = tmp_path / "nr2"
    repo = make_repo(
        root,
        {
            ".gitignore": GITIGNORE,
            ".bth.toml": f'[project]\nslug = "gateproj"\nroot = "{root}"\n\n[run.pushed]\nno_remote = "warn"\n',
            "scripts/analysis/fin.py": SCRIPT,
            "scripts/analysis/fin.bth.toml": FIN_SIDECAR,
        },
    )
    _launch_stubs(monkeypatch)
    real_run = subprocess.run

    def ssh_only(cmd, *args, **kwargs):
        if list(cmd)[0] == "ssh":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(remote_run.subprocess, "run", ssh_only)

    def fake_pull(_host, _rel, dest):
        (Path(dest) / "run.bthbundle").write_bytes(b"x")

    monkeypatch.setattr(remote_run, "pull_path", fake_pull)
    monkeypatch.setattr(
        remote_run,
        "import_run_bundle",
        lambda *_a, **_kw: {
            "status": "imported",
            "bundle_sha256": "",
            "local_sidecar_path": "",
            "local_worktree_root": "",
        },
    )
    res = remote_run.launch_remote_run(
        script_path=str(repo / FIN_REL),
        remote_name="engaging",
        cwd=repo,
        catalog_dir=cat,
        allow_unbound_outputs=True,
    )
    assert res["advisories"], res
    assert res["advisories"][0]["code"] == "pushed_gate"


class _Stop(Exception):
    pass


def test_mcp_on_remote_forwards_the_override(pushed, cat, monkeypatch) -> None:
    _push_project(pushed)
    new = _untracked_finding(pushed)
    seen: dict = {}

    def spy(**kw):
        seen.update(kw)
        raise _Stop()

    monkeypatch.setattr(remote_run, "launch_remote_run", spy)
    with pytest.raises(_Stop):
        run_tool(
            script_path=str(new),
            project_root=str(pushed),
            catalog_dir=str(cat),
            on_remote="engaging",
            allow_unpushed_reason="one-off",
        )
    assert seen["allow_unpushed_reason"] == "one-off"


def test_run_script_on_remote_forwards_the_override(pushed, cat, monkeypatch) -> None:
    new = _untracked_finding(pushed)
    seen: dict = {}

    def spy(**kw):
        seen.update(kw)
        raise _Stop()

    monkeypatch.setattr(remote_run, "launch_remote_run", spy)
    with pytest.raises(_Stop):
        run_script(
            argv=[str(new)],
            project_slug="gateproj",
            catalog_dir=cat,
            output_paths=[],
            tags=[],
            cwd=pushed,
            on_remote="engaging",
            allow_unpushed_reason="one-off",
        )
    assert seen["allow_unpushed_reason"] == "one-off"


def test_same_digest_merge_keeps_the_less_permissive_status() -> None:
    def a(status: str, level: str = "finding") -> Attested:
        return Attested(digest="d", level=level, status=status, reason="", head_sha="")

    assert pg._merge_same_digest([a("passed"), a("exempt")]).status == "exempt"
    assert pg._merge_same_digest([a("passed"), a("no_remote")]).status == "no_remote"
    assert pg._merge_same_digest([a("warned"), a("off")]).status == "warned"


def test_same_digest_merge_keeps_the_stronger_level() -> None:
    adv = Attested(digest="d", level="advisory", status="passed", reason="", head_sha="")
    fin = Attested(digest="d", level="finding", status="passed", reason="", head_sha="")
    assert pg._merge_same_digest([adv, fin]).level == "finding"
    assert pg._merge_same_digest([fin, adv]).level == "finding"


def test_submit_gate_bad_adjacent_sidecar_refuses(pushed) -> None:
    bad = write(pushed / "scripts/analysis/bad2.py", "print('bad')\n")
    write(pushed / "scripts/analysis/bad2.bth.toml", "[experiment\n")
    res = _submit(pushed, [PY, str(bad)])
    assert res.refusal is not None and res.refusal["error_code"] == "sidecar_invalid"
    assert res.attestation is None
