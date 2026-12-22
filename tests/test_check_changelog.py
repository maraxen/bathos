"""Tests for scripts/ci/check_changelog.py, run against temporary git repositories.

Each repository sets its own identity, turns signing off and points hooks at a
directory that does not exist, so the result does not depend on the developer's
git config. The global and system config files are also hidden from the git
processes the tests start.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "ci" / "check_changelog.py"

_BASE_CHANGELOG = """# Changelog

## [Unreleased]

## [0.1.0] - 2026-01-01

### Added
- first entry
"""

_BASE_PYPROJECT = '[project]\nname = "demo"\nversion = "0.1.0"\n'

_ISOLATED_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_ISOLATED_ENV,
    )


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.name", "Changelog Test")
    _git(repo, "config", "user.email", "changelog-test@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "tag.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", str(root / "no-hooks"))
    (repo / "CHANGELOG.md").write_text(_BASE_CHANGELOG, encoding="utf-8")
    (repo / "pyproject.toml").write_text(_BASE_PYPROJECT, encoding="utf-8")
    (repo / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    return repo


def _commit(repo: Path, message: str, edits: dict[str, str]) -> None:
    for name, text in edits.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _run(repo: Path, base: str = "main") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(_SCRIPT), "--base", base, "--repo", str(repo)],
        capture_output=True,
        text=True,
        check=False,
        env=_ISOLATED_ENV,
    )


def test_ordinary_entry_under_unreleased_passes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    text = _BASE_CHANGELOG.replace("## [Unreleased]\n", "## [Unreleased]\n\n- new thing\n")
    _commit(repo, "feat: new thing", {"CHANGELOG.md": text, "code.py": "VALUE = 2\n"})

    result = _run(repo)

    assert result.returncode == 0, result.stderr + result.stdout


def test_unusual_line_separators_do_not_shift_line_numbers(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    text = _BASE_CHANGELOG.replace(
        "# Changelog\n", "# Changelog\n\nIntro\x0c with\u2028breaks\x0c\n"
    )
    _commit(repo, "docs: intro", {"CHANGELOG.md": text})
    _git(repo, "branch", "-f", "main", "HEAD")
    entry = text.replace("## [Unreleased]\n", "## [Unreleased]\n- new thing\n")
    _commit(repo, "feat: new thing", {"CHANGELOG.md": entry})

    result = _run(repo)

    assert result.returncode == 0, result.stderr + result.stdout


def test_entry_added_in_released_section_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    text = _BASE_CHANGELOG.replace("- first entry\n", "- first entry\n- sneaky late entry\n")
    _commit(repo, "fix: late entry", {"CHANGELOG.md": text})

    result = _run(repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "sneaky late entry" in result.stderr
    assert "[section: ## [0.1.0] - 2026-01-01]" in result.stderr
    assert "How to fix" in result.stderr


def test_release_commit_that_bumps_version_passes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    release = _BASE_CHANGELOG.replace(
        "## [0.1.0] - 2026-01-01",
        "## [0.2.0] - 2026-02-01\n\n### Added\n- released thing\n\n## [0.1.0] - 2026-01-01",
    )
    _commit(
        repo,
        "chore(release): 0.2.0",
        {"CHANGELOG.md": release, "pyproject.toml": _BASE_PYPROJECT.replace("0.1.0", "0.2.0")},
    )

    result = _run(repo)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "release commit" in result.stdout


def test_new_release_section_without_version_bump_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    release = _BASE_CHANGELOG.replace(
        "## [0.1.0] - 2026-01-01",
        "## [0.2.0] - 2026-02-01\n\n- released thing\n\n## [0.1.0] - 2026-01-01",
    )
    _commit(repo, "chore: sneak a release heading", {"CHANGELOG.md": release})

    result = _run(repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "released thing" in result.stderr


def test_no_changelog_change_passes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _commit(repo, "refactor: code only", {"code.py": "VALUE = 3\n"})

    result = _run(repo)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "unchanged" in result.stdout


def test_unresolvable_base_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _commit(repo, "feat: entry", {"CHANGELOG.md": _BASE_CHANGELOG + "- x\n"})

    result = _run(repo, base="origin/does-not-exist")

    assert result.returncode == 2, result.stdout + result.stderr
    assert "does not resolve" in result.stderr


def test_base_with_no_merge_base_fails(tmp_path: Path) -> None:
    # An orphan branch shares no history with main, so there is no merge base.
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-q", "--orphan", "island")
    _git(repo, "rm", "-q", "-rf", ".")
    (repo / "CHANGELOG.md").write_text(_BASE_CHANGELOG, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "unrelated root")

    result = _run(repo, base="main")

    assert result.returncode == 2, result.stdout + result.stderr
    assert "no merge base" in result.stderr
