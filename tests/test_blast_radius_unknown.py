"""`assess --commit` must not call a run unaffected when it may import the changed file (debt 4437)."""

from __future__ import annotations

import json
import shlex
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from bathos.blast_radius import (
    BlastRadiusMatch,
    BlastRadiusRecord,
    BlastRadiusReport,
    _after,
    append_ledger_record,
    clear_blast_radius_flag,
    entity_history,
    fold_blast_radius_state,
    propagate_to_campaigns,
    read_ledger_fragments,
)
from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.mcp import blast_radius_assess_tool
from bathos.parity.pins import fold_active_blast_anchors
from bathos.runlog.emit import emit_event, run_event_data, unit_of_work
from bathos.runlog.ingest import ingest_after_write
from bathos.runlog.mode import cutover_marker_path
from bathos.runlog.project_id import assign_project_id, register_main_root
from bathos.schema import Run
from bathos.validity import resolve_validity
from tests._cyclopts_runner import CyclopticRunner

runner = CyclopticRunner()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, rel: str, content: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(content)
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", f"fix {rel}")
    return _git(repo, "rev-parse", "HEAD")


def _record(cat: Path, run: Run) -> None:
    with unit_of_work(cat):
        emit_event(kind="run.finished", entity=[run.id], data=run_event_data(run))
    ingest_after_write(cat)


def _new_run(sha: str, command: str, **extra) -> Run:
    fields = {
        "project_slug": "p",
        "command": command,
        "argv": command.split(),
        "git_hash": sha,
        "git_branch": "main",
        "git_dirty": False,
        **extra,
    }
    return Run(**fields)


def _add(cat: Path, sha: str, command: str, **extra) -> str:
    """Catalog one run in whichever storage mode *cat* is in; return its id."""
    run = _new_run(sha, command, **extra)
    if cutover_marker_path(cat).exists():
        _record(cat, run)
    else:
        write_run(run, cat)
    return run.id


@pytest.fixture(params=[False, True], ids=["legacy", "log"])
def world(request, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _commit(repo, ".bth.toml", f'[project]\nslug = "p"\nroot = "{repo}"\n')
    _commit(repo, "scripts/exp.py", "import lib.signal\n")
    pre = _commit(repo, "lib/signal.py", "x = 1\n")
    _git(repo, "branch", "side")
    fix = _commit(repo, "lib/signal.py", "x = 2\n")
    post = _commit(repo, "notes.txt", "later\n")
    _git(repo, "checkout", "side")
    side = _commit(repo, "other.txt", "side\n")
    _git(repo, "checkout", "main")

    cat = tmp_path / "catalog"
    init_catalog(cat)
    log_mode = request.param
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BTH_CATALOG_DIR", str(cat))
    if log_mode:
        assign_project_id(repo)
        register_main_root(repo)
        cutover_marker_path(cat).write_text(
            json.dumps(
                {"at": "2020-01-01T00:00:00Z", "bathos": "t", "attempt": "t", "segments": []}
            )
        )
    runs = {}
    # One unit of work: in log mode each separate run costs its own index refresh.
    pending: list[Run] = []
    for name, sha, extra in (
        ("pre", pre, {}),
        ("post", post, {}),
        ("side", side, {}),
        ("dirty", post, {"git_dirty": True}),
        ("foreign", "0" * 40, {"project_slug": "elsewhere"}),
    ):
        run = _new_run(sha, "python scripts/exp.py", **extra)
        runs[name] = run.id
        pending.append(run)
    if log_mode:
        with unit_of_work(cat):
            for run in pending:
                emit_event(kind="run.finished", entity=[run.id], data=run_event_data(run))
        ingest_after_write(cat)
    else:
        for run in pending:
            write_run(run, cat)
    return repo, cat, fix, runs


# For behaviour that does not depend on how the catalog is stored: one mode is enough.
one_mode = pytest.mark.parametrize("world", [False], indirect=True, ids=["legacy"])


def _assess(commit: str, *flags: str) -> tuple[dict, str]:
    res = runner.invoke(app, ["blast-radius", "assess", "--commit", commit, *flags])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout), res.stderr


def _save(commit: str) -> tuple[dict, str]:
    return _assess(commit, "--save-unknown")


def _status(run_id: str) -> str:
    res = runner.invoke(app, ["query", "blast-status", "run", run_id])
    return json.loads(res.stdout)["status"]


def _clear(run_id: str) -> dict:
    res = runner.invoke(
        app, ["blast-radius", "clear", "run", run_id, "--reason", "checked by hand"]
    )
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _flag_affected(cat: Path, run_id: str, anchor: str = "scripts/exp.py") -> None:
    record = BlastRadiusRecord(
        entity_type="run",
        entity_id=run_id,
        to_state="affected",
        anchor_kind="file",
        anchor_value=anchor,
    )
    # Dated after what is on record, as bathos writes it: the clock here can step back.
    append_ledger_record(_after(record, entity_history(cat, "run", run_id)), cat)


def _state(cat: Path, run_id: str) -> str:
    return resolve_validity([run_id], cat)[run_id].state


def test_by_default_unknown_runs_are_reported_and_not_saved(world):
    _, cat, fix, runs = world
    out, err = _assess(fix)

    unknown = {runs[n] for n in ("pre", "side", "dirty", "foreign")}
    assert set(out["unknown_run_ids"]) == unknown
    assert out["unknown_count"] == 4
    assert out["unknown_changed_files"] == ["lib/signal.py"]
    assert out["unknown_saved"] is False
    assert next(iter(out)) == "unknown_notice"
    assert out["unaffected_run_ids"] == [runs["post"]]
    assert out["affected"] == []
    assert out["flagged_count"] == 0
    for text in ("NOT SAVED", "lib/signal.py", "--save-unknown", "--ack-unverifiable"):
        assert text in out["unknown_notice"], text
    # The notice is the last thing printed, after the payload, with the run ids.
    assert "NOT SAVED" in err
    assert all(run_id in err for run_id in unknown)

    for name, run_id in runs.items():
        assert _status(run_id) == "clean", name
        assert _state(cat, run_id) == "current", name


def test_save_unknown_records_them(world):
    _, cat, fix, runs = world
    out, err = _save(fix)

    assert out["unknown_saved"] is True
    assert out["flagged_count"] == 3
    assert "SAVED" in err and "NOT SAVED" not in err
    for name in ("pre", "side", "dirty"):
        assert _status(runs[name]) == "unknown", name
    assert _status(runs["post"]) == "clean"
    # Another project's run is reported, not written into the ledger.
    assert _status(runs["foreign"]) == "clean"

    result = resolve_validity([runs["pre"]], cat)[runs["pre"]]
    assert result.state == "unverifiable"
    assert not result.is_hidden
    assert _state(cat, runs["post"]) == "current"


def test_the_mcp_tool_says_the_same(world):
    repo, cat, fix, runs = world
    call = {"catalog_dir": str(cat), "project_root": str(repo), "commit": fix}

    res = blast_radius_assess_tool(**call)
    assert next(iter(res)) == "unknown_notice"
    assert "NOT SAVED" in res["unknown_notice"]
    assert "save_unknown=true" in res["unknown_notice"]
    assert runs["pre"] in res["unknown_run_ids"]
    assert any("lib/signal.py" in w for w in res["warnings"])
    assert _status(runs["pre"]) == "clean"

    assert "error" in blast_radius_assess_tool(**call, flag=False, save_unknown=True)

    saved = blast_radius_assess_tool(**call, save_unknown=True)
    assert saved["unknown_saved"] is True
    assert _status(runs["pre"]) == "unknown"


def test_a_run_naming_the_changed_file_from_a_side_branch_is_unknown(world):
    """It neither predates the fix nor contains it."""
    repo, cat, fix, runs = world
    before = _git(repo, "rev-parse", f"{fix}^")
    command = "python lib/signal.py"
    old = _add(cat, before, command)
    fixed = _add(cat, fix, command)
    side = _add(cat, _git(repo, "rev-parse", "side"), command)

    out, _ = _assess(fix)
    assert [m["run_id"] for m in out["affected"]] == [old]
    assert side in out["unknown_run_ids"]
    assert side not in out["unaffected_run_ids"]
    assert fixed in out["unaffected_run_ids"]
    reason = next(m["reason"] for m in out["unknown"] if m["run_id"] == side)
    assert "contains the fix" in reason
    # `affected` is saved as before; `unknown` is not.
    assert _status(old) == "affected"
    assert _status(side) == "clean"


@one_mode
def test_a_documentation_change_cannot_be_imported(world):
    repo, _, _, runs = world
    doc = _commit(repo, "docs/guide.md", "words\n")
    out, err = _assess(doc)
    assert out["unknown_run_ids"] == []
    assert "unknown_notice" not in out
    assert "UNKNOWN" not in err
    assert set(out["unaffected_run_ids"]) == set(runs.values())


def test_clearing_one_commit_keeps_the_saved_unknown_of_another(world):
    _, cat, fix, runs = world
    run = runs["pre"]
    _flag_affected(cat, run)
    _save(fix)
    assert fold_blast_radius_state(cat, "run", run) == "affected"
    assert _state(cat, run) == "affected"

    first = _clear(run)
    assert fix in first["still_unknown"]
    assert _status(run) == "unknown"
    assert _state(cat, run) == "unverifiable"
    active = fold_active_blast_anchors(
        [r for r in read_ledger_fragments(cat) if r.entity_id == run]
    )
    if active:  # legacy mode keeps fragments; log mode keeps events
        assert [(r.to_state, r.anchor_value) for r in active] == [("unknown", fix)]

    second = _clear(run)
    assert "still_unknown" not in second
    assert _state(cat, run) == "current"


def test_clearing_keeps_an_unknown_saved_before_the_flag(world):
    _, cat, fix, runs = world
    run = runs["pre"]
    _save(fix)
    _flag_affected(cat, run)
    _clear(run)
    assert _status(run) == "unknown"


def test_without_saving_there_is_nothing_to_keep(world):
    _, cat, fix, runs = world
    run = runs["pre"]
    _flag_affected(cat, run)
    _assess(fix)
    _clear(run)
    assert _state(cat, run) == "current"


def test_a_campaign_keeps_its_saved_unknown_too(world):
    _, cat, fix, runs = world
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="campaign",
            entity_id="c1",
            to_state="affected",
            anchor_kind="file",
            anchor_value="scripts/exp.py",
        ),
        cat,
    )
    report = BlastRadiusReport(
        anchor_kind="commit",
        anchor_value=fix,
        changed_files=["lib/signal.py"],
        affected=[],
        unverifiable=[],
        unaffected_run_ids=[],
        unknown=[BlastRadiusMatch(runs["pre"], fix, "x", [], "may import it", "c1")],
    )
    assert propagate_to_campaigns(report, cat) == []
    propagate_to_campaigns(report, cat, save_unknown=True)
    assert fold_blast_radius_state(cat, "campaign", "c1") == "affected"
    clear_blast_radius_flag(cat, "campaign", "c1", reason="checked")
    assert fold_blast_radius_state(cat, "campaign", "c1") == "unknown"


def test_the_shadow_trigger_saves_no_unknown(world):
    _, cat, fix, runs = world
    res = runner.invoke(app, ["blast-radius", "shadow-check", fix])
    assert res.exit_code == 0, res.output
    for name, run_id in runs.items():
        assert _status(run_id) == "clean", name


def test_a_dependency_exemption_does_not_clear_unknown(world):
    """A `dependency_range` clearance exempts one defect revision, nothing else."""
    _, cat, fix, runs = world
    _save(fix)
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id=runs["pre"],
            to_state="cleared",
            anchor_kind="dependency_range",
            anchor_value="D-1@r1",
        ),
        cat,
    )
    assert resolve_validity([runs["pre"]], cat)[runs["pre"]].state == "unverifiable"


def test_assessing_twice_records_unknown_once(world):
    _, cat, fix, runs = world
    first, _ = _save(fix)
    second, _ = _save(fix)
    assert first["flagged_count"] == 3
    assert second["flagged_count"] == 0
    assert _status(runs["pre"]) == "unknown"


def test_unknown_counts_for_parity_cells():
    rec = BlastRadiusRecord(
        entity_type="run", entity_id="r", to_state="unknown", anchor_kind="commit", anchor_value="a"
    )
    assert fold_active_blast_anchors([rec]) == [rec]


def test_a_run_already_flagged_is_still_assessed_against_a_second_commit(world):
    """It is hidden as `affected`; skipping it would leave it clean once that flag is cleared."""
    repo, cat, fix, _ = world
    named = _add(cat, _git(repo, "rev-parse", f"{fix}^"), "python lib/signal.py")
    _flag_affected(cat, named)
    assert _state(cat, named) == "affected"

    out, _ = _assess(fix)
    assert named in [m["run_id"] for m in out["affected"]]
    before = len(read_ledger_fragments(cat))
    again, _ = _assess(fix)
    assert named in [m["run_id"] for m in again["affected"]]
    assert again["flagged_count"] == 0
    assert len(read_ledger_fragments(cat)) == before


def test_a_clock_that_steps_back_does_not_reorder_the_ledger(world):
    """Latest-wins reads `amended_at`; WSL clocks step back by tens of seconds."""
    _, cat, fix, runs = world
    run = runs["pre"]
    ahead = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="run",
            entity_id=run,
            to_state="affected",
            anchor_kind="file",
            anchor_value="scripts/exp.py",
            amended_at=ahead,
        ),
        cat,
    )
    _save(fix)
    assert fold_blast_radius_state(cat, "run", run) == "affected"
    _clear(run)
    assert _status(run) == "unknown"
    _clear(run)
    assert _status(run) == "clean" or _status(run) == "cleared"


def test_a_later_unverifiable_match_does_not_unhide_an_affected_run(world):
    repo, cat, fix, _ = world
    before = _git(repo, "rev-parse", f"{fix}^")
    dirty = _add(cat, before, "python lib/signal.py", git_dirty=True)
    _flag_affected(cat, dirty)

    out, _ = _assess(fix)
    assert dirty in out["unverifiable_run_ids"]
    result = resolve_validity([dirty], cat)[dirty]
    assert (result.state, result.is_hidden) == ("affected", True)


def test_clearing_one_saved_unknown_keeps_the_other(world):
    repo, cat, fix, runs = world
    second = _commit(repo, "lib/signal.py", "x = 3\n")
    run = runs["pre"]
    _save(fix)
    _save(second)

    first = _clear(run)
    assert fix in first["still_unknown"]
    assert _state(cat, run) == "unverifiable"
    _clear(run)
    assert _state(cat, run) == "current"


def test_clearing_works_on_a_ledger_without_the_newer_columns(tmp_path):
    cat = tmp_path / "catalog"
    init_catalog(cat)
    with duckdb.connect(str(cat / "bathos.db")) as con:
        con.execute(
            "CREATE TABLE blast_radius_ledger (id VARCHAR, entity_type VARCHAR, "
            "entity_id VARCHAR, from_state VARCHAR, to_state VARCHAR, anchor_kind VARCHAR, "
            "anchor_value VARCHAR, matched_files VARCHAR, match_reason VARCHAR, "
            "reason VARCHAR, amended_at VARCHAR)"
        )
        con.execute(
            "INSERT INTO blast_radius_ledger VALUES ('1', 'run', 'r', 'clean', 'affected', "
            "'file', 'a', '[]', 'x', NULL, '2026-01-01T00:00:00+00:00')"
        )
    clear_blast_radius_flag(cat, "run", "r", reason="checked")
    assert fold_blast_radius_state(cat, "run", "r") == "cleared"


# -- hidden runs, anchors written by name, and what `clear` clears --


def _supersede(run_id: str, by: str) -> None:
    res = runner.invoke(
        app,
        ["supersede", "add", "run", run_id, "run", by, "--reason", "rerun"],
    )
    assert res.exit_code == 0, res.output


def _clear_anchor(run_id: str, kind: str, value: str) -> dict:
    res = runner.invoke(
        app,
        ["blast-radius", "clear", "run", run_id, "--reason", "checked",
         "--anchor-kind", kind, "--anchor-value", value],
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _run_assess(*args: str) -> dict:
    res = runner.invoke(app, ["blast-radius", "assess", *args])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_a_superseded_run_is_listed_and_warned_about(world):
    _, _, fix, runs = world
    _supersede(runs["pre"], runs["post"])

    out, err = _assess(fix)

    assert out["not_assessed_run_ids"] == [runs["pre"]]
    assert any("NOT assessed" in w for w in out["warnings"])
    assert runs["pre"] in err and "NOT assessed" in err


def test_a_commit_named_by_a_ref_is_stored_as_the_commit_it_was(world):
    repo, cat, _, runs = world
    run = runs["pre"]
    first = _git(repo, "rev-parse", "HEAD~1")
    out, _ = _assess("HEAD~1", "--save-unknown")
    assert out["anchor_value"] == first

    second = _commit(repo, "lib/signal.py", "x = 3\n")
    out, _ = _assess("HEAD", "--save-unknown")

    assert out["anchor_value"] == second
    assert out["flagged_count"] == 4
    assert "4 UNKNOWN run(s) SAVED" in out["unknown_notice"]
    _clear(run)
    assert _state(cat, run) == "unverifiable"


def test_the_saved_notice_counts_what_was_written(world):
    _, _, fix, _ = world
    _save(fix)
    out, _ = _save(fix[:10])

    assert out["anchor_value"] == fix
    assert out["flagged_count"] == 0
    assert "0 UNKNOWN run(s) SAVED" in out["unknown_notice"]
    assert "3 more were already on record" in out["unknown_notice"]


@one_mode
def test_a_range_is_stored_with_full_hashes(world):
    repo, _, fix, _ = world
    out = _run_assess("--commit-range", "HEAD~2..HEAD")
    assert (
        out["anchor_value"]
        == f"{_git(repo, 'rev-parse', 'HEAD~2')}..{_git(repo, 'rev-parse', 'HEAD')}"
    )


def test_an_unverifiable_match_behind_affected_survives_the_clear(world):
    _, cat, _, runs = world
    run = runs["pre"]
    _flag_affected(cat, run)

    out = _run_assess("--package", "numpy==1.0")
    assert run in out["unverifiable_run_ids"]
    assert _state(cat, run) == "affected"

    cleared = _clear(run)
    assert "numpy" in cleared["still_unverifiable"]
    assert _state(cat, run) == "unverifiable"
    _clear(run)
    assert _state(cat, run) == "current"


def test_an_exempted_affected_run_is_still_assessed_against_a_later_commit(world):
    repo, cat, fix, runs = world
    run = runs["pre"]
    _flag_affected(cat, run)
    _clear_anchor(run, "dependency_range", "d1@r1")
    assert _state(cat, run) == "affected"

    second = _commit(repo, "scripts/exp.py", "import lib.signal  # 2\n")
    out, _ = _assess(second)

    assert run in [m["run_id"] for m in out["affected"]]


def test_an_exemption_does_not_lose_a_saved_unknown(world):
    _, cat, fix, runs = world
    run = runs["pre"]
    _save(fix)
    _flag_affected(cat, run)
    _clear_anchor(run, "dependency_range", "d1@r1")
    _clear(run)
    assert _status(run) == "unknown"


def test_a_campaign_stays_affected_after_a_weaker_match(world):
    _, cat, _, runs = world
    append_ledger_record(
        BlastRadiusRecord(
            entity_type="campaign",
            entity_id="c1",
            to_state="affected",
            anchor_kind="file",
            anchor_value="scripts/exp.py",
        ),
        cat,
    )
    report = BlastRadiusReport(
        anchor_kind="package",
        anchor_value="numpy==1.0",
        changed_files=[],
        affected=[],
        unverifiable=[BlastRadiusMatch("r9", "abc", "python x.py", [], "no env", "c1")],
        unaffected_run_ids=[],
        warnings=[],
    )
    propagate_to_campaigns(report, cat)

    assert fold_blast_radius_state(cat, "campaign", "c1") == "affected"
    clear_blast_radius_flag(cat, "campaign", "c1", reason="checked")
    assert fold_blast_radius_state(cat, "campaign", "c1") == "unverifiable"


@one_mode
def test_a_renamed_file_still_matches_its_old_name(world):
    repo, cat, _, _ = world
    old = _add(cat, _git(repo, "rev-parse", "HEAD"), "python scripts/exp.py lib/signal.py")
    _git(repo, "mv", "lib/signal.py", "lib/signal_notes.md")
    _git(repo, "commit", "-m", "rename")

    out, _ = _assess(_git(repo, "rev-parse", "HEAD"))

    assert "lib/signal.py" in out["changed_files"]
    assert old in [m["run_id"] for m in out["affected"]]


@one_mode
def test_a_non_english_file_name_is_not_quoted(world):
    repo, _, _, _ = world
    sha = _commit(repo, "lib/données.py", "x = 1\n")
    out, _ = _assess(sha)
    assert out["changed_files"] == ["lib/données.py"]


def test_clear_lists_the_other_commits_it_clears(world):
    repo, cat, fix, runs = world
    run = _add(cat, _git(repo, "rev-parse", f"{fix}^"), "python lib/signal.py")
    second = _commit(repo, "lib/signal.py", "x = 3\n")
    _assess(fix)
    _assess(second)

    res = runner.invoke(
        app,
        ["blast-radius", "clear", "run", run, "--reason", "checked",
         "--anchor-kind", "commit", "--anchor-value", fix[:10]],
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)

    assert out["anchor_value"] == fix
    assert [(m["anchor_kind"], m["anchor_value"]) for m in out["also_cleared"]] == [
        ("commit", second)
    ]
    assert out["also_cleared"][0]["assess_again"] == f"bth blast-radius assess --commit {second}"
    assert f"--commit {second}" in res.stderr


def test_clear_naming_the_only_mark_lists_nothing_else(world):
    _, cat, _, runs = world
    _flag_affected(cat, runs["pre"])
    res = runner.invoke(
        app,
        ["blast-radius", "clear", "run", runs["pre"], "--reason", "checked",
         "--anchor-kind", "file", "--anchor-value", "scripts/exp.py"],
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    assert "also_cleared" not in json.loads(res.stdout)


def test_a_voided_run_is_listed_as_not_assessed(world):
    repo, _, fix, runs = world
    register_main_root(repo)  # where the resolver looks for the registry
    instruments = repo / ".bth" / "instruments"
    instruments.mkdir(parents=True)
    (instruments / "p.toml").write_text(
        'package = "p"\n\n[[entries]]\nid = "D-1"\nseverity = "void"\n'
        'ranges = [{type = "ECOSYSTEM", events = [{introduced = "0"}, {fixed = "2.0"}]}]\n'
    )
    voided = _add(
        repo.parent / "catalog",
        fix,
        "python scripts/exp.py",
        dependency_provenance=json.dumps({"p_version": "1.0"}),
    )
    out, _ = _assess(fix)
    assert voided in out["not_assessed_run_ids"]


def test_assess_again_splits_a_where_predicate():
    from bathos.mcp import _also_cleared

    mark = BlastRadiusRecord(
        entity_type="run",
        entity_id="r",
        to_state="affected",
        anchor_kind="instrument",
        anchor_value="aminx<0.5.6 [where: seed = 1]",
    )
    other = BlastRadiusRecord(
        entity_type="run",
        entity_id="r",
        to_state="cleared",
        anchor_kind="file",
        anchor_value="a.py",
    )
    out = _also_cleared(
        other,
        {("instrument", mark.anchor_value): mark, ("file", "a.py"): mark},
        [mark, other],
    )
    assert (
        "--instrument 'aminx<0.5.6' --where 'seed = 1'"
        in out[-1]["assess_again"] + out[0]["assess_again"]
    )


def _clear_printed(command: str, run_id: str):
    """Run the `clear` command a notice prints, with its placeholders filled in."""
    words = shlex.split(command.replace("<run_id>", run_id).replace("<why>", "checked"))
    res = runner.invoke(app, words[1:])
    assert res.exit_code == 0, res.output
    return res


def _marks(out: dict) -> set[tuple[str, str]]:
    return {(m["anchor_kind"], m["anchor_value"]) for m in out.get("also_cleared", [])}


def test_clear_without_an_anchor_lists_every_mark_it_removed(world):
    """`affected` for one commit, `unknown` saved for another: the flag must be named."""
    _, cat, fix, runs = world
    run = runs["pre"]
    _flag_affected(cat, run, "a.py")
    _flag_affected(cat, run, "b.py")
    _save(fix)
    res = runner.invoke(app, ["blast-radius", "clear", "run", run, "--reason", "about the fix"])
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert _marks(out) == {("file", "a.py"), ("file", "b.py")}
    assert "a.py" in res.stderr and "b.py" in res.stderr


def test_clear_naming_an_anchor_with_no_mark_lists_every_mark_it_removed(world):
    _, cat, _, runs = world
    run = runs["pre"]
    _flag_affected(cat, run, "a.py")
    _flag_affected(cat, run, "b.py")
    res = runner.invoke(
        app,
        ["blast-radius", "clear", "run", run, "--reason", "checked",
         "--anchor-kind", "file", "--anchor-value", "nothing.py"],
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    assert _marks(json.loads(res.stdout)) == {("file", "a.py"), ("file", "b.py")}


def test_the_clear_command_in_the_notice_names_its_anchor(world):
    _, cat, fix, runs = world
    run = runs["pre"]
    _flag_affected(cat, run, "a.py")
    out, _ = _save(fix)
    notice = out["unknown_notice"]
    assert "unless" in notice  # a run with a stronger flag does not read as unverifiable
    command = notice[notice.index("bth blast-radius clear run") :].split("<why>")[0] + "<why>"
    assert "--anchor-kind commit" in command and fix in command
    cleared = json.loads(_clear_printed(command, run).stdout)
    assert cleared["anchor_value"] == fix
    assert _marks(cleared) == {("file", "a.py")}


def _query_status(run_id: str) -> tuple[int, dict]:
    res = runner.invoke(app, ["query", "blast-status", "run", run_id])
    return res.exit_code, json.loads(res.stdout)


def test_status_and_clear_take_a_short_run_id(world):
    _, cat, _, runs = world
    run = runs["pre"]
    _flag_affected(cat, run)
    code, out = _query_status(run[:8])
    assert code == 0 and out["status"] == "affected" and out["entity_id"] == run

    cleared = _clear(run[:8])
    assert cleared["entity_id"] == run and cleared["from_state"] == "affected"
    assert _state(cat, run) == "current"


def test_status_and_clear_refuse_an_unknown_or_ambiguous_run_id(world):
    _, cat, fix, _ = world
    for prefix in ("ab000000-1", "ab000000-2"):
        _add(cat, fix, "python x.py", id=f"{prefix}111-4111-8111-111111111111")
    for bad, word in (("nonsense", "nonsense"), ("ab000000", "ambiguous")):
        for command in (
            ["query", "blast-status", "run", bad],
            ["blast-radius", "clear", "run", bad, "--reason", "x"],
        ):
            res = runner.invoke(app, command)
            assert res.exit_code != 0 and not res.stdout.strip(), res.output
            assert word in res.stderr.lower(), res.stderr
        assert entity_history(cat, "run", bad) == []


def test_show_says_a_superseded_run_is_superseded(world):
    _, cat, _, runs = world
    _supersede(runs["pre"], runs["post"])

    res = runner.invoke(app, ["show", runs["pre"], "--include-superseded"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["is_superseded"] is True
    res = runner.invoke(app, ["show", runs["post"]])
    assert json.loads(res.stdout)["is_superseded"] is False

    refused = runner.invoke(app, ["show", runs["pre"]])
    assert "--include-superseded" in refused.output + refused.stderr
