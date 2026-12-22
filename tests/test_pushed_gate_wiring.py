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

from bathos import remote_run
from bathos.catalog import init_catalog, read_runs
from bathos.cluster import build_submit_command
from bathos.errors import BathosErrorCode, UnpushedRunCodeError
from bathos.mcp import mcp_run_tool, run_cli_tool, run_tool
from bathos.pushed_gate import (
    Attested,
    adjacent_sidecar,
    decode_attestation,
    encode_attestation,
    entry_digest,
    entry_files,
    load_config,
    submit_gate,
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
    assert _stderr_json(capsys.readouterr().err)["error_code"] == "unpushed_run_code"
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
