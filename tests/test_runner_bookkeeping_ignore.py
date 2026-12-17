"""`bth run` ignores bookkeeping paths in the right repo(s) and warns per path (spec 261026 P2, T3)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from bathos import runner
from bathos.catalog import init_catalog
from bathos.git_pin import BOOKKEEPING_IGNORE_LINES, OUTPUTS_IGNORE_LINE
from bathos.runner import run_script

_SIDECAR = (
    "[experiment]\nhypothesis = 'h'\n[outcomes.pass]\ncondition = 'x == 1'\ndecision = 'good'\n"
    "reasoning = 'r'\n[outcomes.fallback]\ncondition = '1==1'\ndecision = 'o'\nreasoning = 'c'\n"
    "is_residual = true\n[result_schema]\nx = 'float'\n"
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("BTH_LOCK_LOCATION", "BTH_LOCK_DIR", "BTH_IGNORE_OUTPUTS"):
        monkeypatch.delenv(var, raising=False)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path) -> Path:
    exp = path / "scripts" / "experiments"
    exp.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@t.com")
    _git(path, "config", "user.name", "T")
    (exp / "run_x.py").write_text("print('hi')\n")
    (exp / "run_x.bth.toml").write_text(_SIDECAR)
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return exp / "run_x.py"


def _exclude(repo: Path) -> list[str]:
    out = _git(repo, "rev-parse", "--git-path", "info/exclude")
    path = Path(out) if Path(out).is_absolute() else repo / out
    return path.read_text().splitlines() if path.exists() else []


def _run(script: Path, cwd: Path, catalog: Path) -> int:
    init_catalog(catalog)
    return run_script(
        argv=[sys.executable, str(script)],
        project_slug="p",
        catalog_dir=catalog,
        output_paths=[],
        tags=[],
        cwd=cwd,
    )


def test_run_ignores_every_bookkeeping_path(tmp_path: Path):
    from bathos.git_pin import BTH_PATH_ROLES

    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)

    assert _run(script, repo, tmp_path / "cat") == 0

    exclude = _exclude(repo)
    expected = {
        spec.ignore_line
        for spec in BTH_PATH_ROLES
        if spec.role in ("local_bookkeeping", "runtime_cache") and spec.ignore_line is not None
    } | {"/outputs/provenance/"}
    assert set(BOOKKEEPING_IGNORE_LINES) == expected
    for line in BOOKKEEPING_IGNORE_LINES:
        assert line in exclude
    assert OUTPUTS_IGNORE_LINE not in exclude


def test_ignore_outputs_setting_reaches_the_exclude_file(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BTH_IGNORE_OUTPUTS", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)

    assert _run(script, repo, tmp_path / "cat") == 0

    assert OUTPUTS_IGNORE_LINE in _exclude(repo)


def test_both_roots_are_covered_when_script_repo_differs_from_cwd_repo(tmp_path: Path):
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    repo_a.mkdir()
    repo_b.mkdir()
    script = _repo(repo_a)
    _repo(repo_b)

    assert _run(script, repo_b, tmp_path / "cat") == 0

    for repo in (repo_a, repo_b):
        for line in BOOKKEEPING_IGNORE_LINES:
            assert line in _exclude(repo), (repo, line)


def test_one_warning_per_unignorable_path(tmp_path: Path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)
    monkeypatch.setattr(
        runner,
        "ensure_bookkeeping_ignored",
        lambda *_a, **_k: {
            "/.bth/refs/manifest.jsonl": False,
            "/.bth/log/": False,
            "/outputs/provenance/": True,
            "/.bth/refs/.manifest.lock": True,
        },
    )

    assert _run(script, repo, tmp_path / "cat") == 0

    err = capsys.readouterr().err
    assert err.count("could not ensure") == 2
    assert "/.bth/refs/manifest.jsonl" in err and "/.bth/log/" in err
    assert "/outputs/provenance/" not in err


@pytest.mark.parametrize(
    ("var", "value"), [("BTH_IGNORE_OUTPUTS", "maybe"), ("BTH_LOCK_LOCATION", "elsewhere")]
)
def test_invalid_lock_setting_fails_the_run_before_anything_is_recorded(
    tmp_path: Path, monkeypatch, capsys, var, value
):
    """Not swallowed by the best-effort pin block, and not raised after `run.start`: a bad setting stops the
    run up front, so no run record or event exists for it."""
    from bathos.catalog import read_runs

    monkeypatch.setenv(var, value)
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)
    catalog = tmp_path / "cat"
    events: list[str] = []
    monkeypatch.setattr(runner, "event", lambda name, **_k: events.append(name))

    assert _run(script, repo, catalog) == 1

    assert var in capsys.readouterr().err
    assert read_runs(catalog) == []
    assert "run.start" not in events and "run.lock_written" not in events


# -- run-time warnings about legacy in-tree bookkeeping (spec 261026 P3) -------------------------


@pytest.fixture
def fresh_warning_state(monkeypatch):
    monkeypatch.setattr(runner, "_LEGACY_BOOKKEEPING_WARNED", False)


@pytest.mark.usefixtures("fresh_warning_state")
def test_run_warns_about_tracked_manifest(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)
    manifest = repo / ".bth" / "refs" / "manifest.jsonl"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}\n")
    _git(repo, "add", "-f", ".bth/refs/manifest.jsonl")
    _git(repo, "commit", "-qm", "legacy")

    assert _run(script, repo, tmp_path / "cat") == 0

    err = capsys.readouterr().err
    assert "bth lock untrack" in err and "G31" in err


@pytest.mark.usefixtures("fresh_warning_state")
def test_run_warns_about_untracked_locks_in_tree(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)
    (script.parent / "run_x.run_x.old-id.bth.lock.toml").write_text("[manifest]\n")

    assert _run(script, repo, tmp_path / "cat") == 0

    assert "bth lock relocate" in capsys.readouterr().err


@pytest.mark.usefixtures("fresh_warning_state")
def test_legacy_warning_is_once_per_process(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)
    (script.parent / "run_x.run_x.old-id.bth.lock.toml").write_text("[manifest]\n")

    _run(script, repo, tmp_path / "cat")
    first = capsys.readouterr().err
    _run(script, repo, tmp_path / "cat")
    second = capsys.readouterr().err

    assert "bth lock relocate" in first
    assert "bth lock relocate" not in second


@pytest.mark.usefixtures("fresh_warning_state")
def test_clean_repo_gets_no_legacy_warning(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)

    assert _run(script, repo, tmp_path / "cat") == 0

    err = capsys.readouterr().err
    assert "bth lock" not in err


def test_run_warns_with_supersession_guidance_when_outputs_unignored(tmp_path: Path, capsys):
    """#6976: writing outputs/<run8>/ into an unignored git repo emits clear gitignore + supersession guidance."""
    repo = tmp_path / "repo"
    repo.mkdir()
    script = _repo(repo)

    assert _run(script, repo, tmp_path / "cat") == 0

    err = capsys.readouterr().err
    assert "outputs/ is not gitignored" in err
    assert "/outputs/" in err
    assert "ignore_outputs = true" in err
    assert "bth supersede add run" in err


def test_run_does_not_warn_when_outputs_gitignored_or_ignore_outputs_enabled(
    tmp_path: Path, monkeypatch, capsys
):
    repo = tmp_path / "repo_ignored"
    repo.mkdir()
    script = _repo(repo)
    (repo / ".gitignore").write_text("/outputs/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "ignore outputs")

    assert _run(script, repo, tmp_path / "cat1") == 0
    assert "outputs/ is not gitignored" not in capsys.readouterr().err

    monkeypatch.setenv("BTH_IGNORE_OUTPUTS", "1")
    repo2 = tmp_path / "repo_optin"
    repo2.mkdir()
    script2 = _repo(repo2)
    assert _run(script2, repo2, tmp_path / "cat2") == 0
    assert "outputs/ is not gitignored" not in capsys.readouterr().err


def test_run_outside_git_repo_emits_no_outputs_gitignore_warning(tmp_path: Path, capsys):
    work = tmp_path / "plain_dir"
    exp = work / "scripts" / "experiments"
    exp.mkdir(parents=True)
    script = exp / "run_x.py"
    script.write_text("print('hi')\n")
    (exp / "run_x.bth.toml").write_text(_SIDECAR)

    assert _run(script, work, tmp_path / "cat") == 0
    assert "outputs/ is not gitignored" not in capsys.readouterr().err


def test_run_routes_unignored_outputs_warning_via_run_advisories_var(tmp_path: Path, capsys):
    """MCP/CLI JSON callers using run_advisories_var receive the warning without corrupting stdout/stderr JSON."""
    from bathos.telemetry import run_advisories_var

    repo = tmp_path / "repo_adv"
    repo.mkdir()
    script = _repo(repo)
    advisories: list[dict] = []
    token = run_advisories_var.set(advisories)
    try:
        assert _run(script, repo, tmp_path / "cat") == 0
    finally:
        run_advisories_var.reset(token)

    err = capsys.readouterr().err
    assert "outputs/ is not gitignored" not in err
    assert any(a.get("code") == "outputs_unignored" for a in advisories)
