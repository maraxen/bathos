"""Git values for clean-room implementer sessions (AC-1.7).

Git subprocess only: no ledger, no sessions. Every function here reads git state and returns
a value; none of them write to the repository.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from bathos.parity.schema import canonical_json

__all__ = [
    "CleanroomGitError",
    "GIT_ENV_KEEP",
    "commits_since",
    "commits_since_detail",
    "dirty_paths",
    "empty_tree_sha256",
    "head_commit",
    "impl_tree_sha256",
    "is_ancestor",
    "missing_paths",
    "resolve_commit",
    "refs_snapshot",
    "safe_text",
    "scrubbed_git_env",
    "worktree_toplevel",
]


class CleanroomGitError(RuntimeError):
    """A git value could not be read.

    ``reason`` is ``worktree_missing``, ``not_a_worktree``, ``bad_commit`` or ``git_timeout``.
    The message is safe to print and to JSON-encode: lone surrogates from non-UTF-8 git output
    are written as backslash escapes (:func:`safe_text`).
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(safe_text(message))
        self.reason = reason


def safe_text(text: str) -> str:
    """*text* with lone surrogates (non-UTF-8 bytes kept by ``surrogateescape``) as backslash escapes,
    so it can be printed, put in an exception message or JSON-encoded as UTF-8 without raising."""
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


_GIT_TIMEOUT_SECONDS = 60


#: ``GIT_*`` variables that configure how git runs without redirecting which repository it reads, so a
#: legitimate setup needs them: config files, the exec path and filesystem discovery.
GIT_ENV_KEEP = frozenset(
    {
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_EXEC_PATH",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)


def scrubbed_git_env() -> dict[str, str]:
    """The process environment without any ``GIT_*`` variable except :data:`GIT_ENV_KEEP`, so no
    inherited ``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_INDEX_FILE`` or ``GIT_CONFIG_COUNT`` redirects git."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_ENV_KEEP}


def _subcommand(args: Sequence[str]) -> str:
    """The git subcommand in *args*: the first argument that is not an option, skipping the value of
    ``-c``."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg == "-c":
            skip = True
        elif not arg.startswith("-"):
            return arg
    return "git"


def _git(
    repo: Path,
    args: Sequence[str],
    *,
    stdin: bytes | None = None,
    pre: Sequence[str] = (),
) -> subprocess.CompletedProcess[bytes]:
    """Run git in ``repo`` with a clean environment and a timeout; a timeout is a CleanroomGitError."""
    cmd = ["git", *pre, "-C", str(repo), *args]
    try:
        return subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            check=False,
            env=scrubbed_git_env(),
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise CleanroomGitError(
            "git_timeout",
            f"git {_subcommand(args)} timed out after {_GIT_TIMEOUT_SECONDS}s in {repo}",
        ) from exc


def _run(
    repo: Path, args: Sequence[str], *, stdin: bytes | None = None, pre: Sequence[str] = ()
) -> bytes:
    proc = _git(repo, args, stdin=stdin, pre=pre)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise CleanroomGitError("bad_commit", f"git {_subcommand(args)} failed in {repo}: {detail}")
    return proc.stdout


def _require_repo(repo: Path) -> Path:
    """The top level of the working tree containing ``repo`` (which may be a subdirectory)."""
    repo = Path(repo)
    if not repo.is_dir():
        raise CleanroomGitError("worktree_missing", f"no such directory: {repo}")
    proc = _git(repo, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        raise CleanroomGitError("not_a_worktree", f"not a git working tree: {repo}")
    return Path(os.fsdecode(proc.stdout).rstrip("\n"))


def _resolve(repo: Path, commit: str) -> str:
    if not commit or commit.startswith("-"):
        raise CleanroomGitError("bad_commit", f"not a commit: {commit!r}")
    out = _git(repo, ["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"])
    if out.returncode != 0:
        raise CleanroomGitError("bad_commit", f"not a commit in {repo}: {commit!r}")
    return out.stdout.decode("ascii").strip()


def _path_str(raw: bytes) -> str:
    """A git path as ``str``; bytes that are not UTF-8 survive as surrogate escapes."""
    return raw.decode("utf-8", errors="surrogateescape")


def _under(path: str, paths: Sequence[str]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in paths)


def _ls_tree_entries(
    repo: Path, commit: str, paths: Sequence[str]
) -> list[tuple[str, str, str, str]]:
    """(mode, type, object, path) for every entry at or below each declared path, sorted by path bytes.

    A declared path with no entry contributes nothing and does not raise.
    """
    repo = _require_repo(repo)
    if not paths:
        return []
    sha = _resolve(repo, commit)
    out = _run(
        repo,
        ["--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", sha, "--", *paths],
    )
    entries: list[tuple[str, str, str, str]] = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, obj_type, obj_sha = meta.decode("ascii").split(" ")
        entries.append((mode, obj_type, obj_sha, _path_str(path)))
    entries.sort(key=lambda entry: entry[3].encode("utf-8", errors="surrogateescape"))
    return entries


def _hash_payload(paths: Sequence[str], entries: Sequence[Sequence[str]]) -> str:
    payload = {"paths": sorted(paths), "entries": [list(e) for e in entries]}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def impl_tree_sha256(repo: Path, commit: str, paths: Sequence[str]) -> str:
    """sha256 over the entries under ``paths`` at ``commit``, with the path list inside the hash."""
    entries = _ls_tree_entries(repo, commit, paths)
    return _hash_payload(paths, entries)


def empty_tree_sha256(paths: Sequence[str]) -> str:
    """The ``impl_tree_sha256`` value when no declared path has any entry."""
    return _hash_payload(paths, [])


def missing_paths(repo: Path, commit: str, paths: Sequence[str]) -> tuple[str, ...]:
    """Declared paths with no entry at ``commit``, sorted."""
    entry_paths = [entry[3] for entry in _ls_tree_entries(repo, commit, paths)]
    missing = {p for p in paths if not any(_under(e, [p]) for e in entry_paths)}
    return tuple(sorted(missing))


def commits_in_history(wt: Path, commit: str, paths: Sequence[str]) -> tuple[str, ...]:
    """Commits reachable from *commit* that changed *paths*, newest first."""
    wt = _require_repo(wt)
    out = _run(
        wt, ["log", "--format=%H", _resolve(wt, commit), "--", *paths], pre=["--literal-pathspecs"]
    )
    return tuple(out.decode("ascii").split())


def commits_touching(worktree: Path, base: str, tip: str, paths: Sequence[str]) -> tuple[str, ...]:
    """Commits in ``base..tip`` that touch ``paths``, newest first. Paths are taken literally."""
    worktree = _require_repo(worktree)
    span = f"{_resolve(worktree, base)}..{_resolve(worktree, tip)}"
    out = _run(worktree, ["log", "--format=%H", span, "--", *paths], pre=["--literal-pathspecs"])
    return tuple(out.decode("ascii").split())


def resolve_commit(worktree: Path, commit: str) -> str:
    """The full sha of *commit* in ``worktree``."""
    return _resolve(_require_repo(worktree), commit)


def is_ancestor(worktree: Path, commit: str, descendant: str) -> bool:
    """Whether *commit* is in the history of *descendant*."""
    worktree = _require_repo(worktree)
    proc = _git(
        worktree,
        ["merge-base", "--is-ancestor", _resolve(worktree, commit), _resolve(worktree, descendant)],
    )
    return proc.returncode == 0


def head_commit(worktree: Path) -> str:
    """The commit at HEAD of ``worktree``."""
    worktree = _require_repo(worktree)
    return _resolve(worktree, "HEAD")


def worktree_toplevel(worktree: Path) -> Path:
    """Return the resolved git working tree root containing *worktree*."""
    return _require_repo(worktree).resolve()


def dirty_paths(worktree: Path, paths: Sequence[str]) -> tuple[str, ...]:
    """Uncommitted changes (staged, unstaged or untracked) under any of ``paths``, sorted."""
    worktree = _require_repo(worktree)
    if not paths:
        return ()
    out = _run(
        worktree,
        [
            "--no-optional-locks",
            "--literal-pathspecs",
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--",
            *paths,
        ],
        pre=("-c", "core.fsmonitor=false"),
    )
    changed: set[str] = set()
    tokens = out.split(b"\0")
    i = 0
    while i < len(tokens):
        record = tokens[i]
        i += 1
        if len(record) < 4:
            continue
        status, path = record[:2].decode("ascii"), _path_str(record[3:])
        changed.add(path)
        if status[0] in "RC" and i < len(tokens):
            # Rename or copy: the next NUL-separated token is the original path.
            origin = _path_str(tokens[i])
            i += 1
            if _under(origin, paths):
                changed.add(origin)
    return tuple(sorted(changed))


def refs_snapshot(repo: Path) -> bytes:
    """Sorted ``<refname> <sha>`` lines for every ref, plus ``reflog <sha>`` for every reflog entry.

    Recording every reflog entry (not only the current tips) keeps history that predates the
    snapshot out of ``commits_since``.
    """
    repo = _require_repo(repo)
    refs = _run(repo, ["for-each-ref", "--format=%(refname) %(objectname)"])
    reflog = _run(repo, ["log", "--walk-reflogs", "--all", "--format=%H"])
    lines = {line for line in _path_str(refs).splitlines() if line}
    lines.update(f"reflog {sha}" for sha in reflog.decode("ascii").split() if sha)
    return "".join(f"{line}\n" for line in sorted(lines)).encode("utf-8", errors="surrogateescape")


def commits_since(repo: Path, snapshot: bytes) -> tuple[str, ...]:
    """Commits reachable from any ref or reflog entry now, but not from the snapshot's shas.

    Over-reports when snapshot shas were pruned; see :func:`commits_since_detail`.
    """
    return commits_since_detail(repo, snapshot)[0]


def commits_since_detail(repo: Path, snapshot: bytes) -> tuple[tuple[str, ...], int]:
    """``(commits, pruned)``: :func:`commits_since` and the number of snapshot shas that no longer
    exist in the repository.

    A pruned sha cannot be excluded (it makes ``rev-list`` fail), so it is dropped. That is not free:
    an ancestor of a pruned sha that survives through another ref, and that no snapshot line names
    itself, is no longer excluded and is reported as a new commit. A non-zero ``pruned`` therefore
    means ``commits`` may over-report (it never under-reports).
    """
    repo = _require_repo(repo)
    shas: set[str] = set()
    for line in snapshot.decode("utf-8", errors="surrogateescape").splitlines():
        parts = line.split()
        if parts:
            shas.add(parts[-1])
    check = _run(
        repo,
        ["cat-file", "--batch-check"],
        stdin="".join(f"{sha}\n" for sha in sorted(shas)).encode("ascii", errors="replace"),
    )
    present = {
        line.split()[0]
        for line in check.decode("ascii", errors="replace").splitlines()
        if not line.endswith(" missing")
    }
    pruned = len(shas) - len(present)
    stdin = "".join(f"^{sha}\n" for sha in sorted(present)).encode("ascii")
    out = _run(repo, ["rev-list", "--all", "--reflog", "--stdin"], stdin=stdin)
    return tuple(sorted({line for line in out.decode("ascii").split() if line})), pruned
