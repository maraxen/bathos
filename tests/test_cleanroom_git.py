"""Tests for clean-room git values (AC-1.7): tree hash, missing paths, refs snapshot."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from bathos.parity.cleanroom_git import (
    CleanroomGitError,
    commits_since,
    dirty_paths,
    empty_tree_sha256,
    head_commit,
    impl_tree_sha256,
    missing_paths,
    refs_snapshot,
    _ls_tree_entries,
)


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "author@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _init_repo(
        tmp_path / "repo",
        {
            "src/a/x.py": "x\n",
            "src/a*b/x.py": "star\n",
            "src/ab/y.py": "y\n",
            "src/a/deep/z.py": "z\n",
        },
    )


def test_argument_order_does_not_matter(repo: Path) -> None:
    assert impl_tree_sha256(repo, "HEAD", ["src/a", "src/ab"]) == impl_tree_sha256(
        repo, "HEAD", ["src/ab", "src/a"]
    )


def test_path_matches_itself_and_below_only(tmp_path: Path, repo: Path) -> None:
    # Only src/a and its descendants may contribute; src/ab and src/a*b must not.
    only_a = _init_repo(
        tmp_path / "only_a",
        {"src/a/x.py": "x\n", "src/a/deep/z.py": "z\n"},
    )
    entries = _ls_tree_entries(repo, "HEAD", ["src/a"])
    assert sorted(e[-1] for e in entries) == ["src/a/deep/z.py", "src/a/x.py"]
    assert impl_tree_sha256(repo, "HEAD", ["src/a"]) == impl_tree_sha256(
        only_a, "HEAD", ["src/a"]
    )


def test_star_in_name_is_literal(tmp_path: Path, repo: Path) -> None:
    entries = _ls_tree_entries(repo, "HEAD", ["src/a*b"])
    assert [e[-1] for e in entries] == ["src/a*b/x.py"]
    only_star = _init_repo(tmp_path / "only_star", {"src/a*b/x.py": "star\n"})
    assert impl_tree_sha256(repo, "HEAD", ["src/a*b"]) == impl_tree_sha256(
        only_star, "HEAD", ["src/a*b"]
    )


def test_missing_path_contributes_nothing(repo: Path) -> None:
    assert _ls_tree_entries(repo, "HEAD", ["src/a", "nope"]) == _ls_tree_entries(
        repo, "HEAD", ["src/a"]
    )
    # The path list is hashed, so the value still differs from the one without it.
    assert impl_tree_sha256(repo, "HEAD", ["src/a", "nope"]) != impl_tree_sha256(
        repo, "HEAD", ["src/a"]
    )


def test_missing_paths_lists_them(repo: Path) -> None:
    assert missing_paths(repo, "HEAD", ["src/a", "nope"]) == ("nope",)


def test_no_entry_at_all_equals_empty_tree_value(repo: Path) -> None:
    assert impl_tree_sha256(repo, "HEAD", ["nope"]) == empty_tree_sha256(["nope"])


def test_mode_change_alone_changes_value(repo: Path) -> None:
    before = impl_tree_sha256(repo, "HEAD", ["src/a"])
    (repo / "src/a/x.py").chmod(0o755)
    _git(repo, "commit", "-q", "-am", "chmod")
    assert impl_tree_sha256(repo, "HEAD", ["src/a"]) != before


def test_paths_are_inside_the_hash(repo: Path) -> None:
    # Same entries under both lists, different path lists, so different values.
    assert impl_tree_sha256(repo, "HEAD", ["src"]) != impl_tree_sha256(
        repo, "HEAD", ["src/a", "src/ab", "src/a*b"]
    )


def test_commits_since_lists_only_new_commits(repo: Path) -> None:
    snapshot = refs_snapshot(repo)
    _git(repo, "switch", "-q", "-c", "side")
    (repo / "side.txt").write_text("side\n")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-q", "-m", "side")
    side_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-")
    _git(repo, "branch", "-q", "-D", "side")
    (repo / "main.txt").write_text("main\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-q", "-m", "main")
    main_sha = _git(repo, "rev-parse", "HEAD")
    assert set(commits_since(repo, snapshot)) == {side_sha, main_sha}


def test_dirty_paths_ignores_changes_outside_paths(repo: Path) -> None:
    (repo / "src/a/x.py").write_text("changed\n")
    (repo / "src/ab/y.py").write_text("changed\n")
    (repo / "README.md").write_text("untracked\n")
    assert dirty_paths(repo, ["src/a"]) == ("src/a/x.py",)


def test_dirty_star_path_is_literal(repo: Path) -> None:
    # git status expands a bare '*' as a glob unless pathspecs are literal.
    (repo / "src/a/x.py").write_text("changed\n")
    assert dirty_paths(repo, ["src/a*"]) == ()
    assert dirty_paths(repo, ["src/a*b"]) == ()


def test_head_commit_matches_git(repo: Path) -> None:
    assert head_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_bad_commit_reason(repo: Path) -> None:
    with pytest.raises(CleanroomGitError) as excinfo:
        impl_tree_sha256(repo, "no-such-commit", ["src/a"])
    assert excinfo.value.reason == "bad_commit"


def test_missing_worktree_reason(tmp_path: Path) -> None:
    with pytest.raises(CleanroomGitError) as excinfo:
        head_commit(tmp_path / "absent")
    assert excinfo.value.reason == "worktree_missing"
