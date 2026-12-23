#!/usr/bin/env python3
"""Keep CHANGELOG.md additions under ``## [Unreleased]``.

Stdlib-only Python (>=3.11). Diffs ``CHANGELOG.md`` at HEAD against its merge
base with ``--base`` (default ``origin/main``) and fails when an added line sits
outside the ``## [Unreleased]`` section. A diff that also changes the
``[project] version`` in ``pyproject.toml`` is a release commit, and may add the
new version's section.

Each added line is judged by its line number in the new file: the section it is
reported under is the ``## `` heading above it after the change. Added lines that
are blank are ignored.

Exit codes: 0 pass, 1 offending lines found, 2 the base ref or merge base could
not be resolved (or git could not run), so nothing was checked.
"""

from __future__ import annotations

import argparse
import bisect
import re
import subprocess
import sys
import tomllib
from pathlib import Path

CHANGELOG = "CHANGELOG.md"
PYPROJECT = "pyproject.toml"
DEFAULT_BASE = "origin/main"
UNRELEASED_RE = re.compile(r"^##\s+\[Unreleased\]\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^## ")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class CheckError(RuntimeError):
    """The check could not run; the message says what to fix."""


def git(repo: Path, *args: str) -> str:
    """Run ``git`` in ``repo`` and return stdout; raise CheckError on failure."""
    cmd = ["git", "-C", str(repo), *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise CheckError(f"could not run git: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise CheckError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def resolve_commit(repo: Path, ref: str) -> str:
    """Return the commit SHA for ``ref``; raise CheckError if it does not resolve."""
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except CheckError as exc:
        raise CheckError(
            f"base ref {ref!r} does not resolve to a commit ({exc}). In CI the checkout "
            "needs full history and the base branch fetched: use fetch-depth: 0."
        ) from exc


def merge_base(repo: Path, base_sha: str, head_sha: str, base_ref: str) -> str:
    """Return the merge base of two commits; raise CheckError if there is none."""
    try:
        return git(repo, "merge-base", base_sha, head_sha).strip()
    except CheckError as exc:
        raise CheckError(
            f"no merge base between {base_ref!r} and HEAD ({exc}). The history is "
            "probably shallow or unrelated: use fetch-depth: 0."
        ) from exc


def read_at(repo: Path, rev: str, path: str) -> str | None:
    """Return the file's text at ``rev``, or None if the file is absent there."""
    try:
        git(repo, "cat-file", "-e", f"{rev}:{path}")
    except CheckError:
        return None
    return git(repo, "show", f"{rev}:{path}")


def added_lines(diff: str) -> list[tuple[int, str]]:
    """Return ``(new_line_number, text)`` for each added line in a ``-U0`` diff."""
    added: list[tuple[int, str]] = []
    new_no: int | None = None
    # Split on newlines only, as git does; splitlines() also breaks on form feeds and U+2028.
    for line in diff.split("\n"):
        hunk = HUNK_RE.match(line)
        if hunk:
            new_no = int(hunk.group(1))
            continue
        if new_no is None or line.startswith("\\"):
            continue
        if line.startswith("+"):
            added.append((new_no, line[1:]))
            new_no += 1
        elif line.startswith(" "):
            new_no += 1
        # Removed lines ("-") do not exist in the new file, so they do not advance it.
    return added


def heading_index(lines: list[str]) -> tuple[list[int], list[str]]:
    """Return the line numbers (1-based) and texts of every ``## `` heading."""
    numbers: list[int] = []
    texts: list[str] = []
    for no, line in enumerate(lines, start=1):
        if HEADING_RE.match(line):
            numbers.append(no)
            texts.append(line.strip())
    return numbers, texts


def section_at(numbers: list[int], texts: list[str], lineno: int) -> str | None:
    """Return the ``## `` heading above ``lineno``, or None before the first one."""
    idx = bisect.bisect_right(numbers, lineno) - 1
    return texts[idx] if idx >= 0 else None


def project_version(pyproject_text: str | None) -> str | None:
    if pyproject_text is None:
        return None
    data = tomllib.loads(pyproject_text)
    version = data.get("project", {}).get("version")
    return version if isinstance(version, str) else None


def check(repo: Path, base: str, head: str = "HEAD") -> tuple[int, list[str]]:
    """Return ``(exit_code, messages)`` for the changelog placement check."""
    base_sha = resolve_commit(repo, base)
    head_sha = resolve_commit(repo, head)
    base_mb = merge_base(repo, base_sha, head_sha, base)

    diff = git(
        repo, "diff", "-U0", "--no-color", "--no-ext-diff", base_mb, head_sha, "--", CHANGELOG
    )
    if not diff.strip():
        return 0, [f"{CHANGELOG} unchanged since merge base {base_mb[:12]}: nothing to check"]

    new_text = read_at(repo, head_sha, CHANGELOG) or ""
    numbers, texts = heading_index(new_text.split("\n"))
    offenders: list[tuple[int, str | None, str]] = []
    for lineno, text in added_lines(diff):
        if not text.strip():
            continue
        section = section_at(numbers, texts, lineno)
        if section is None or not UNRELEASED_RE.match(section):
            offenders.append((lineno, section, text))

    if not offenders:
        return 0, [f"{CHANGELOG}: every added line is under '## [Unreleased]'"]

    old_version = project_version(read_at(repo, base_mb, PYPROJECT))
    new_version = project_version(read_at(repo, head_sha, PYPROJECT))
    if old_version != new_version:
        return 0, [
            f"{CHANGELOG}: release commit (version {old_version!r} -> {new_version!r} "
            "in pyproject.toml); additions to a released section are allowed."
        ]

    messages = [f"{CHANGELOG}: {len(offenders)} added line(s) outside '## [Unreleased]':"]
    for lineno, section, text in offenders:
        where = section if section is not None else "(before the first '## ' heading)"
        messages.append(f"  line {lineno} [section: {where}]: {text.strip()}")
    messages.append(
        "How to fix: move the entry under '## [Unreleased]'. If this commit is a release, "
        "bump the version in pyproject.toml's [project] table in the same commit."
    )
    return 1, messages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--base",
        default=DEFAULT_BASE,
        help=f"base ref to diff against (default: {DEFAULT_BASE})",
    )
    parser.add_argument("--head", default="HEAD", help="head ref (default: HEAD)")
    parser.add_argument(
        "--repo", type=Path, default=Path("."), help="repository directory (default: .)"
    )
    args = parser.parse_args(argv)
    try:
        code, messages = check(args.repo, args.base, args.head)
    except CheckError as exc:
        print(f"check_changelog: cannot check CHANGELOG.md placement: {exc}", file=sys.stderr)
        return 2
    stream = sys.stdout if code == 0 else sys.stderr
    for message in messages:
        print(message, file=stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
