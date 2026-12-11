"""Tests for clean-room git values (AC-1.7): tree hash, missing paths, refs snapshot."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from bathos.parity.cleanroom_git import (
    GIT_ENV_KEEP,
    CleanroomGitError,
    _ls_tree_entries,
    commits_since,
    commits_since_detail,
    dirty_paths,
    empty_tree_sha256,
    head_commit,
    impl_tree_sha256,
    missing_paths,
    refs_snapshot,
    safe_text,
    scrubbed_git_env,
)


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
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
    assert impl_tree_sha256(repo, "HEAD", ["src/a"]) == impl_tree_sha256(only_a, "HEAD", ["src/a"])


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


def _git_clean(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    )
    return out.stdout.strip()


def test_dirty_paths_from_subdirectory(repo: Path) -> None:
    # git status pathspecs are cwd-relative; the functions must resolve the top level first.
    (repo / "src/a/x.py").write_text("changed\n")
    assert dirty_paths(repo / "src", ["src/a"]) == ("src/a/x.py",)
    assert dirty_paths(repo / "src/a/deep", ["src/a"]) == ("src/a/x.py",)
    assert impl_tree_sha256(repo / "src", "HEAD", ["src/a"]) == impl_tree_sha256(
        repo, "HEAD", ["src/a"]
    )


def test_git_dir_env_does_not_redirect(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = _init_repo(tmp_path / "other", {"other.txt": "o\n"})
    expected = _git_clean(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert head_commit(repo) == expected
    assert impl_tree_sha256(repo, "HEAD", ["src/a"]) != empty_tree_sha256(["src/a"])


def test_git_timeout_raises_cleanroom_git_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.cleanroom_git as mod

    def boom(*_args: object, **kwargs: object) -> None:
        assert kwargs.get("timeout") == 60
        raise subprocess.TimeoutExpired(cmd="git", timeout=60)

    monkeypatch.setattr(mod.subprocess, "run", boom)
    with pytest.raises(CleanroomGitError):
        head_commit(repo)


def test_status_disables_fsmonitor_and_optional_locks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.cleanroom_git as mod

    seen: list[list[str]] = []
    real = mod.subprocess.run

    def spy(cmd: list[str], *args: object, **kwargs: object):
        seen.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", spy)
    dirty_paths(repo, ["src/a"])
    status = next(c for c in seen if "status" in c)
    assert "core.fsmonitor=false" in status
    assert "--no-optional-locks" in status


def test_commits_since_survives_pruned_snapshot_objects(repo: Path) -> None:
    _git(repo, "switch", "-q", "-c", "doomed")
    (repo / "doomed.txt").write_text("d\n")
    _git(repo, "add", "doomed.txt")
    _git(repo, "commit", "-q", "-m", "doomed")
    doomed = _git(repo, "rev-parse", "HEAD")
    snapshot = refs_snapshot(repo)
    assert doomed.encode() in snapshot
    _git(repo, "switch", "-q", "-")
    _git(repo, "branch", "-q", "-D", "doomed")
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "gc", "-q", "--prune=now")
    probe = subprocess.run(
        ["git", "cat-file", "-e", doomed], cwd=repo, capture_output=True, check=False
    )
    assert probe.returncode != 0, "setup failed: object still present"
    (repo / "main.txt").write_text("m\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-q", "-m", "main")
    main_sha = _git(repo, "rev-parse", "HEAD")
    assert commits_since(repo, snapshot) == (main_sha,)


def test_non_utf8_path_is_handled(tmp_path: Path) -> None:
    root = tmp_path / "nonutf"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    bad = os.path.join(os.fsencode(root), b"src", b"\xff\xfe.py")
    try:
        os.makedirs(os.path.dirname(bad))
        with open(bad, "wb") as fh:
            fh.write(b"x\n")
    except OSError:
        pytest.skip("filesystem refuses non-UTF-8 file names")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "bad name")
    first = impl_tree_sha256(root, "HEAD", ["src"])
    assert first == impl_tree_sha256(root, "HEAD", ["src"])
    assert missing_paths(root, "HEAD", ["src"]) == ()
    with open(bad, "wb") as fh:
        fh.write(b"changed\n")
    assert len(dirty_paths(root, ["src"])) == 1


# --------------------------------------------------------------------------- B3: pruned snapshot shas


def test_pruned_snapshot_shas_are_counted_and_none_when_all_present(repo: Path) -> None:
    commits, pruned = commits_since_detail(repo, refs_snapshot(repo))
    assert (commits, pruned) == ((), 0)


def test_surviving_ancestor_of_a_pruned_sha_is_over_reported(repo: Path) -> None:
    """Documents the cost of dropping a pruned sha: its surviving ancestor reads as a new commit."""
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    base = _git(repo, "rev-parse", "HEAD")
    # ancestor -> tip, built with commit-tree so no ref or reflog entry ever names the ancestor
    ancestor = _git(repo, "commit-tree", tree, "-p", base, "-m", "ancestor")
    tip = _git(repo, "commit-tree", tree, "-p", ancestor, "-m", "tip")
    _git(repo, "update-ref", "refs/heads/doomed", tip)
    snapshot = refs_snapshot(repo)
    assert tip.encode() in snapshot and ancestor.encode() not in snapshot
    assert commits_since_detail(repo, snapshot) == ((), 0)
    # Afterwards the ancestor survives through a new ref while the tip is pruned.
    _git(repo, "update-ref", "refs/heads/keep", ancestor)
    _git(repo, "update-ref", "-d", "refs/heads/doomed")
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "gc", "-q", "--prune=now")
    gone = subprocess.run(
        ["git", "cat-file", "-e", tip], cwd=repo, capture_output=True, check=False
    )
    assert gone.returncode != 0, "setup failed: tip still present"
    commits, pruned = commits_since_detail(repo, snapshot)
    assert pruned == 1
    assert commits == (ancestor,)  # over-report: the ancestor predates the snapshot
    assert commits_since(repo, snapshot) == commits


# --------------------------------------------------------------------------- B4: GIT_* scrub


def test_scrub_keeps_only_the_listed_git_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in GIT_ENV_KEEP:
        monkeypatch.setenv(name, "kept")
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
    ):
        monkeypatch.setenv(name, "dropped")
    monkeypatch.setenv("NOT_GIT", "yes")
    env = scrubbed_git_env()
    assert {k for k in env if k.startswith("GIT_")} == set(GIT_ENV_KEEP)
    assert env["NOT_GIT"] == "yes"
    assert {
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_EXEC_PATH",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    } == GIT_ENV_KEEP


def test_git_config_global_still_reaches_git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = repo.parent / "gitconfig"
    cfg.write_text("[safe]\n\tdirectory = *\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    seen: list[dict[str, str]] = []
    import bathos.parity.cleanroom_git as mod

    real = mod.subprocess.run

    def spy(cmd: list[str], *args: object, **kwargs: object):
        seen.append(dict(kwargs["env"]))  # type: ignore[arg-type]
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", spy)
    head_commit(repo)
    assert seen and all(e.get("GIT_CONFIG_GLOBAL") == str(cfg) for e in seen)


# --------------------------------------------------------------------------- B5: timeouts


def test_timeout_has_its_own_reason_and_names_the_real_subcommand(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.cleanroom_git as mod

    real = mod.subprocess.run

    def boom(cmd: list[str], *args: object, **kwargs: object):
        if "status" in cmd:
            raise subprocess.TimeoutExpired(cmd="git", timeout=60)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(mod.subprocess, "run", boom)
    with pytest.raises(CleanroomGitError) as excinfo:
        dirty_paths(repo, ["src/a"])
    assert excinfo.value.reason == "git_timeout"
    assert "git status timed out" in str(excinfo.value)
    assert "--no-optional-locks" not in str(excinfo.value)


def test_subcommand_skips_options_and_dash_c_values() -> None:
    from bathos.parity.cleanroom_git import _subcommand

    assert (
        _subcommand(["-c", "core.fsmonitor=false", "--literal-pathspecs", "ls-tree"]) == "ls-tree"
    )
    assert _subcommand(["rev-parse"]) == "rev-parse"


# --------------------------------------------------------------------------- B6: non-UTF-8 ref names


def test_branch_with_a_non_utf8_name_is_snapshotted(repo: Path) -> None:
    bad = b"bad-\xff\xfe"
    made = subprocess.run(["git", "branch", bad], cwd=repo, capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip(f"git refuses the branch name: {made.stderr!r}")
    snapshot = refs_snapshot(repo)
    assert b"bad-\xff\xfe" in snapshot  # the raw bytes survive
    assert commits_since(repo, snapshot) == ()
    assert commits_since_detail(repo, snapshot) == ((), 0)


def test_safe_text_makes_lone_surrogates_encodable() -> None:
    text = os.fsdecode(b"src/\xff.py")
    with pytest.raises(UnicodeEncodeError):
        text.encode("utf-8")
    assert safe_text(text) == "src/\\udcff.py"
    assert str(CleanroomGitError("bad_commit", text)).encode("utf-8")
