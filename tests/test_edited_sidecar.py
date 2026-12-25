"""A stored run is judged by the sidecar it ran with, not by the file now on disk."""

# ruff: noqa: F811 - `project` is an imported fixture, requested by parameter name
from __future__ import annotations

import shutil

import pytest

from bathos import sidecar as sidecar_mod
from tests._failed_run_project import (
    project,  # noqa: F401 - a fixture, requested by parameter name
)
from tests.test_failed_run_consumers import _claim_without_parity, _conclude

UNAVAILABLE = "the sidecar declaration recorded for it is not available"
CONTRADICTED = '"outcome_label": "confounded"'
COVERED = '"outcome_label": "success"'
ALLOW = '\n[controls]\npositive_outcome = ["hypothesis_rejected"]\n'


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch) -> None:
    """``bth run`` caches sidecar bytes under HOME; a test here deletes that cache."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _member(project, label: str, x: float = 3.0) -> tuple[str, str, object]:
    cid, _ = _claim_without_parity(project)
    run = project.run(
        "main", exit_code=0, x=x, discriminates=True, stage="validation", label=label
    )
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    return cid, run.id, project.root / "scripts" / "experiments" / "main.bth.toml"


def _forget_frozen_copies(project, tmp_path) -> None:
    shutil.rmtree(project.catalog / "sidecars" / "snapshots", ignore_errors=True)
    shutil.rmtree(tmp_path / "home" / ".bth" / "sidecar-cache", ignore_errors=True)


def _edit(path, how: str) -> None:
    text = path.read_text(encoding="utf-8")
    if how == "allow":
        path.write_text(text + ALLOW, encoding="utf-8")
    elif how == "broken":
        path.write_text(text + "\n[controls\n", encoding="utf-8")
    elif how == "comment":
        path.write_text(text + "\n# a later note\n", encoding="utf-8")
    elif how == "rename":
        renamed = text.replace("[outcomes.confirmed]", "[outcomes.supported]")
        path.write_text(renamed, encoding="utf-8")
    elif how == "deleted":
        path.unlink()
    else:
        raise AssertionError(how)


def _conclude_after_each(project, cid: str, path, edits):
    """Apply each edit to the original file in turn and conclude again."""
    original = path.read_bytes()
    for how in edits:
        sidecar_mod._WARNED_UNAVAILABLE.clear()  # one line per process otherwise
        _edit(path, how)
        yield how, _conclude(project, cid)
        path.write_bytes(original)


def test_a_later_edit_does_not_change_a_contradiction(project) -> None:
    cid, _, path = _member(project, "hypothesis_rejected")
    assert CONTRADICTED in _conclude(project, cid)
    for how, out in _conclude_after_each(
        project, cid, path, ["allow", "broken", "comment", "deleted"]
    ):
        assert CONTRADICTED in out, how


def test_a_later_edit_does_not_change_a_pass(project) -> None:
    cid, _, path = _member(project, "confirmed")
    for how, out in _conclude_after_each(project, cid, path, ["rename", "comment", "broken"]):
        assert COVERED in out, how


def test_with_no_frozen_copy_the_edited_file_gives_no_support(project, tmp_path) -> None:
    cid, run_id, path = _member(project, "hypothesis_rejected")
    _forget_frozen_copies(project, tmp_path)
    # log mode keeps the declaration in the run's own events, so it is never lost there
    lost = not (project.catalog / "index.db").exists()
    for how, out in _conclude_after_each(project, cid, path, ["allow", "broken", "deleted"]):
        assert CONTRADICTED in out, how
        assert (UNAVAILABLE in out and run_id[:8] in out) is lost, how
        assert ("so the label rules decide" in out) is lost, how


def test_with_no_frozen_copy_a_residual_outcome_still_does_not_support(project, tmp_path) -> None:
    """The label rules know nothing of ``is_residual``; the changed file may only be stricter."""
    cid, _, path = _member(project, "confirmed", x=0.5)
    _forget_frozen_copies(project, tmp_path)
    ((_, out),) = _conclude_after_each(project, cid, path, ["comment"])
    assert CONTRADICTED in out


def test_compact_keeps_the_evalue_of_the_declaration_the_run_used(project) -> None:
    run = project.run("seq", exit_code=0)
    cid = project.campaign("seq", "sequential")
    project.bth("campaign", "add", "--run-id", run.id, "--campaign-id", cid)
    project.bth("compact")

    def evalue() -> float:
        db = project.db()
        try:
            return db.execute("SELECT evalue FROM campaign_runs").fetchone()[0]
        finally:
            db.close()

    before = evalue()
    path = project.root / "scripts" / "experiments" / "seq.bth.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("alt_mean = 3.0", "alt_mean = 9.0"), encoding="utf-8")
    rebuild = ["--rebuild-index"] if (project.catalog / "index.db").exists() else []
    assert "rewrote" not in project.bth("compact", *rebuild)
    assert evalue() == before


def test_a_run_with_no_recorded_sha_is_read_from_disk_with_a_line(tmp_path, capsys) -> None:
    path = tmp_path / "old.bth.toml"
    path.write_text(
        '[experiment]\nhypothesis = "h"\n[outcomes.ok]\ncondition = "x > 1"\n'
        'decision = "go"\nreasoning = "r"\n[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    found = sidecar_mod.resolve_sidecar_for_run(path, run_id="0123456789abcdef")
    assert found is not None and "ok" in found.outcomes
    err = capsys.readouterr().err
    assert UNAVAILABLE in err and "01234567" in err


def test_one_sidecar_is_read_once_for_many_runs(tmp_path, monkeypatch) -> None:
    path = tmp_path / "big.bth.toml"
    path.write_text(
        '[experiment]\nhypothesis = "h"\n[outcomes.ok]\ncondition = "x > 1"\n'
        'decision = "go"\nreasoning = "r"\n[result_schema]\nx = "float"\n',
        encoding="utf-8",
    )
    sha = sidecar_mod.parse_sidecar(path).source_sha256
    calls = []
    real = sidecar_mod.parse_sidecar
    monkeypatch.setattr(sidecar_mod, "parse_sidecar", lambda p: calls.append(p) or real(p))
    for index in range(20):
        found = sidecar_mod.resolve_sidecar_for_run(
            path, catalog_dir=tmp_path / "cat", sidecar_sha256=sha, run_id=f"run{index:05d}"
        )
        assert found is not None and found.source_sha256 == sha
    assert len(calls) <= 2, len(calls)


def test_refusals_name_a_bypass_that_exists() -> None:
    from pathlib import Path

    from bathos import campaigns

    source = Path(campaigns.__file__).read_text(encoding="utf-8")
    assert "pass --force-verdict" not in source
    assert '"--force-verdict to record' not in source
