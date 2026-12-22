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

import pytest

from bathos.catalog import init_catalog, read_runs
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_run_tool, run_cli_tool, run_tool
from bathos.pushed_gate import (
    Attested,
    adjacent_sidecar,
    encode_attestation,
    entry_digest,
    entry_files,
    load_config,
)
from bathos.runner import run_script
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


def _stderr_json(err: str) -> dict:
    lines = [ln for ln in err.splitlines() if ln.startswith("{") and "error_code" in ln]
    assert lines, f"no refusal JSON on stderr: {err!r}"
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
    payload = _stderr_json(capsys.readouterr().err)
    assert payload["error_code"] == "unpushed_run_code"
    kinds = {p["kind"] for p in payload["pushed_gate"]["problems"]}
    assert "head_not_pushed" in kinds
    assert "--bth-allow-unpushed-reason" in payload["resolution_hint"]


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
    payload = _stderr_json(capsys.readouterr().err)
    assert payload["pushed_gate"]["branch"] == "feat-x"
    assert "detached" not in payload["resolution_hint"].lower()
    assert "feat-x" in payload["resolution_hint"]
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


def test_no_entry_file_notice_prints_at_level_none(pushed: Path, cat: Path, capsys) -> None:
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
    assert err.count("WARNING: pushed-gate:") == 1
    rec = _meta(cat)["pushed_gate"]
    assert rec["level"] == "advisory"
    assert rec["status"] == "warned"


def test_advisory_outside_git_warns(tmp_path: Path, cat: Path, capsys) -> None:
    script = tmp_path / "loose" / "bench.py"
    write(script, SCRIPT)
    write(tmp_path / "loose" / "bench.bth.toml", BENCH_SIDECAR)
    assert _run(tmp_path / "loose", cat, script) == 0
    assert "WARNING: pushed-gate:" in capsys.readouterr().err
    assert _meta(cat)["pushed_gate"]["status"] == "warned"


def test_advisory_under_policy_off_records_only(
    pushed: Path, cat: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BTH_PUSHED_POLICY", "off")
    write(pushed / "scripts/analysis/bench.py", SCRIPT)
    write(pushed / "scripts/analysis/bench.bth.toml", BENCH_SIDECAR)
    commit_all(pushed, "bench unpushed")
    assert _run(pushed, cat, pushed / "scripts/analysis/bench.py") == 0
    assert "pushed-gate" not in capsys.readouterr().err
    assert _meta(cat)["pushed_gate"]["status"] == "off"


# ── refusals outside git, config, and git failures ───────────────────────────


def test_finding_outside_git_refused(tmp_path: Path, cat: Path, capsys) -> None:
    script = tmp_path / "loose" / "fin.py"
    write(script, SCRIPT)
    write(tmp_path / "loose" / "fin.bth.toml", FIN_SIDECAR)
    assert _run(tmp_path / "loose", cat, script) == 1
    payload = _stderr_json(capsys.readouterr().err)
    assert {p["kind"] for p in payload["pushed_gate"]["problems"]} == {"outside_repo"}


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
    payload = _stderr_json(capsys.readouterr().err)
    assert payload["error_code"] == BathosErrorCode.INVALID_PARAM.value


def test_git_error_is_refusal_not_traceback(pushed: Path, cat: Path, monkeypatch, capsys) -> None:
    import bathos.pushed_gate as pg

    def broken(*_a, **_k):
        raise pg._GitError("git timed out")

    monkeypatch.setattr(pg, "_git", broken)
    script = pushed / "scripts/analysis/fin.py"
    assert _run(pushed, cat, script) == 1
    payload = _stderr_json(capsys.readouterr().err)
    assert {p["kind"] for p in payload["pushed_gate"]["problems"]} == {"git_error"}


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
    assert _stderr_json(capsys.readouterr().err)["error_code"] == "unpushed_run_code"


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
    assert res["pushed_gate"]["status"] == "refused"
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
