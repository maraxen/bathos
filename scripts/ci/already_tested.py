#!/usr/bin/env python3
"""Decide whether a push to main may skip bathos test shards because its PR run already tested the same tree.

Fail-closed: every exception, non-200 response, missing field, or ambiguity decides
`already_tested=false`.
The only output line is `already_tested=true|false`, written to $GITHUB_OUTPUT when set, else stdout.
Exit 0 in every decision case; exit 2 only on bad command-line arguments.

Inputs: --sha (pushed commit), --tree (tree of that commit), --changed FILE (one path per line),
--repo owner/name, optional --api-base. Token from GITHUB_TOKEN. API base from --api-base or
GITHUB_API_URL (default https://api.github.com). Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.request
from collections.abc import Callable
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

STATUS_CONTEXT = "bathos-ci/tested-tree"
BOT_LOGIN = "github-actions[bot]"
DEFAULT_API_BASE = "https://api.github.com"
REQUEST_TIMEOUT_S = 15

# A PR run executes the PR's own workflow/CI scripts, so a PR that edits CI machinery
# must never vouch for itself.
CI_MACHINERY_PREFIXES = (".github/", "scripts/ci/")

SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")

# fetch(url, token) -> parsed JSON. Injected in tests; the default performs the HTTP call.
Fetch = Callable[[str, str], Any]


class Decision(NamedTuple):
    already_tested: bool
    reason: str
    pr_number: int | None = None
    head_sha: str | None = None
    status_url: str | None = None


def _no(reason: str) -> Decision:
    return Decision(False, reason)


def is_ci_machinery(path: str) -> bool:
    return path.startswith(CI_MACHINERY_PREFIXES)


def parse_json_body(raw: bytes) -> Any:
    """Parse a response body as JSON. Raises ValueError on malformed input."""
    return json.loads(raw.decode("utf-8"))


def default_fetch(url: str, token: str) -> Any:
    """GET a GitHub API URL with the token. Raises on any non-200 status, transport error, or bad JSON."""
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bathos-ci-already-tested",
        },
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        if resp.status != 200:
            raise OSError(f"GET {url} returned HTTP {resp.status}")
        return parse_json_body(resp.read())


def _decide(
    sha: str,
    tree: str,
    changed: list[str],
    repo: str,
    token: str,
    api_base: str,
    fetch: Fetch,
) -> Decision:
    if not token:
        return _no("GITHUB_TOKEN is not set")
    if not SHA_RE.fullmatch(sha):
        return _no("--sha is not a 40-character lowercase hex commit id")
    if not SHA_RE.fullmatch(tree):
        return _no("--tree is not a 40-character lowercase hex tree id")
    if not REPO_RE.fullmatch(repo):
        return _no("--repo is not owner/name")
    if not api_base:
        return _no("API base URL is empty")

    paths = [p.strip() for p in changed if p.strip()]
    if not paths:
        return _no("no changed paths")
    for p in paths:
        if is_ci_machinery(p):
            return _no(f"changed path {p} is CI machinery; a PR run cannot vouch for it")

    pulls = fetch(f"{api_base}/repos/{repo}/commits/{sha}/pulls", token)
    if not isinstance(pulls, list):
        return _no("pulls response is not a list")
    merged = [
        pr
        for pr in pulls
        if isinstance(pr, dict)
        and pr.get("merged_at")
        and pr.get("merge_commit_sha") == sha
    ]
    if len(merged) != 1:
        return _no(f"{len(merged)} merged PRs have merge_commit_sha == sha; need exactly one")
    pr = merged[0]

    head = pr.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return _no("merged PR has no usable head.sha")
    number = pr.get("number") if isinstance(pr.get("number"), int) else None

    statuses = fetch(f"{api_base}/repos/{repo}/commits/{head_sha}/statuses?per_page=100", token)
    if not isinstance(statuses, list):
        return _no("statuses response is not a list")
    for st in statuses:
        if not isinstance(st, dict):
            continue
        creator = st.get("creator")
        login = creator.get("login") if isinstance(creator, dict) else None
        if (
            st.get("context") == STATUS_CONTEXT
            and st.get("state") == "success"
            and login == BOT_LOGIN
            and st.get("description") == tree
        ):
            url = st.get("target_url") if isinstance(st.get("target_url"), str) else None
            return Decision(True, "PR run tested this tree", number, head_sha, url)
    return _no(f"no {STATUS_CONTEXT} status on PR head {head_sha} with the pushed tree")


def decide(
    *,
    sha: str,
    tree: str,
    changed: list[str] | None,
    repo: str,
    token: str,
    api_base: str,
    fetch: Fetch,
) -> Decision:
    """Fail-closed wrapper: any unexpected exception is a `false` decision."""
    if changed is None:
        return _no("cannot read the changed-paths file")
    try:
        return _decide(sha, tree, changed, repo, token, api_base, fetch)
    except Exception as exc:  # fail closed on anything unforeseen
        return _no(f"unexpected {type(exc).__name__}: {exc}")


def _write_output(decision: Decision, output_path: str | None, stdout) -> None:
    line = f"already_tested={'true' if decision.already_tested else 'false'}\n"
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    else:
        stdout.write(line)


def _write_summary(decision: Decision, summary_path: str) -> None:
    lines = [
        "### Post-merge dedup",
        "",
        f"Decision: `already_tested={'true' if decision.already_tested else 'false'}`",
        "",
        f"Reason: {decision.reason}",
    ]
    if decision.pr_number is not None:
        lines.append(f"PR: #{decision.pr_number}")
    if decision.head_sha is not None:
        lines.append(f"PR head: `{decision.head_sha}`")
    if decision.status_url is not None:
        lines.append(f"Matched status: {decision.status_url}")
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _read_changed(path: str) -> list[str] | None:
    try:
        with open(path, encoding="utf-8", errors="strict") as fh:
            return fh.read().splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("cannot read changed-paths file %s: %s", path, exc)
        return None


def main(
    argv: list[str] | None = None,
    *,
    env=None,
    fetch: Fetch | None = None,
    stdout=None,
) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sha", required=True, help="pushed commit (M)")
    parser.add_argument("--tree", required=True, help="tree id of the pushed commit")
    parser.add_argument("--changed", required=True, metavar="FILE", help="changed paths, one per line")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument(
        "--api-base",
        default=None,
        help="GitHub API base URL (overrides GITHUB_API_URL; default https://api.github.com)",
    )
    args = parser.parse_args(argv)

    env = os.environ if env is None else env
    fetch = default_fetch if fetch is None else fetch
    stdout = sys.stdout if stdout is None else stdout
    token = env.get("GITHUB_TOKEN", "")
    raw_api_base = args.api_base if args.api_base is not None else (env.get("GITHUB_API_URL") or DEFAULT_API_BASE)
    api_base = raw_api_base.rstrip("/")

    decision = decide(
        sha=args.sha,
        tree=args.tree,
        changed=_read_changed(args.changed),
        repo=args.repo,
        token=token,
        api_base=api_base,
        fetch=fetch,
    )
    logger.info(
        "decision already_tested=%s reason=%s",
        "true" if decision.already_tested else "false",
        decision.reason,
    )

    try:
        _write_output(decision, env.get("GITHUB_OUTPUT") or None, stdout)
    except OSError as exc:
        logger.error("cannot write the decision output: %s", exc)
        return 1

    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            _write_summary(decision, summary)
        except OSError as exc:
            logger.error("cannot write the step summary: %s", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
