"""Offline-safe branch-aware artifact and catalog ancestry diagnostics (#3351)."""

from __future__ import annotations

import contextlib
import fnmatch
import logging
import os
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from bathos.blast_radius import _UNBOUNDED_SCAN_LIMIT
from bathos.config import default_catalog_dir
from bathos.doc_store import extract_doc_citations, resolve_doc_store
from bathos.git import _GIT_REPO_LOCATION_ENV_VARS
from bathos.index import catalog_readable, connect_read
from bathos.query import list_runs
from bathos.telemetry import event
from bathos.validity import resolve_validity
from bathos.workspace import resolve_workspace

logger = logging.getLogger(__name__)

_DEFAULT_INCLUDE_REMOTES: tuple[str, ...] = ("origin",)
_DEFAULT_MAX_REFS = 64
_DEFAULT_TIMEOUT_S = 5.0
_MAX_HISTORY_COMMITS = 500


@dataclass(frozen=True)
class BranchAwarenessConfig:
    """Configuration parsed from `.bth.toml [branch_awareness]`."""

    include_remotes: tuple[str, ...] = _DEFAULT_INCLUDE_REMOTES
    max_refs: int = _DEFAULT_MAX_REFS
    extra_globs: tuple[str, ...] = ()
    timeout_s: float = _DEFAULT_TIMEOUT_S


@dataclass(frozen=True)
class OffHeadArtifact:
    """An artifact committed on an unmerged branch (or deleted in branch history) absent from HEAD."""

    path: str
    category: str  # "finding" | "closure" | "verdict" | "decision" | "sidecar" | "extra"
    branches: tuple[str, ...]
    commit_sha: str
    deleted_on_branch: bool = False
    entity_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "category": self.category,
            "branches": list(self.branches),
            "commit_sha": self.commit_sha,
            "deleted_on_branch": self.deleted_on_branch,
            "entity_ids": list(self.entity_ids),
        }


@dataclass(frozen=True)
class ClosureDivergence:
    """Divergence between .bth/closures.toml on HEAD vs an unmerged branch."""

    avenue_id: str
    kind: str  # "missing_on_head" | "status_mismatch"
    branches: tuple[str, ...]
    commit_sha: str
    head_status: str = ""
    branch_status: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "avenue_id": self.avenue_id,
            "kind": self.kind,
            "branches": list(self.branches),
            "commit_sha": self.commit_sha,
            "head_status": self.head_status,
            "branch_status": self.branch_status,
        }


@dataclass(frozen=True)
class NonAncestorRun:
    """A project catalog run whose git_hash is locally present and not an ancestor of HEAD."""

    run_id: str
    git_hash: str
    git_branch: str
    stage_name: str
    outcome: str
    hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "git_hash": self.git_hash,
            "git_branch": self.git_branch,
            "stage_name": self.stage_name,
            "outcome": self.outcome,
            "hint": self.hint,
        }


@dataclass(frozen=True)
class NonAncestorCampaign:
    """A project campaign with at least one non-ancestor member run."""

    campaign_id: str
    name: str
    status: str
    run_ids: tuple[str, ...]
    branches: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "name": self.name,
            "status": self.status,
            "run_ids": list(self.run_ids),
            "branches": list(self.branches),
        }


@dataclass(frozen=True)
class OffHeadCitation:
    """A citation on HEAD pointing to an off-HEAD run, campaign, finding, or avenue."""

    source_kind: str  # "doc" | "finding" | "closure"
    source_ref: str
    cited_kind: str  # "run" | "campaign" | "finding" | "avenue"
    cited_id: str
    target_ref: str
    branches: tuple[str, ...] = ()
    commit_sha: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "cited_kind": self.cited_kind,
            "cited_id": self.cited_id,
            "target_ref": self.target_ref,
            "branches": list(self.branches),
            "commit_sha": self.commit_sha,
        }


@dataclass(frozen=True)
class UnresolvableCommitNotice:
    """Advisory for a run commit that cannot be resolved locally (missing object or shallow boundary)."""

    run_id: str
    git_hash: str
    git_branch: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "git_hash": self.git_hash,
            "git_branch": self.git_branch,
            "reason": self.reason,
        }


@dataclass
class BranchArtifactScan:
    """Result of Class A off-HEAD branch artifact scanning."""

    git_available: bool
    head_sha: str = ""
    head_branch: str = ""
    repo_root: str = ""
    reason: str = ""
    artifacts: list[OffHeadArtifact] = field(default_factory=list)
    closure_divergences: list[ClosureDivergence] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    off_head_finding_keys: dict[str, OffHeadArtifact] = field(default_factory=dict)
    off_head_avenue_keys: dict[str, tuple[tuple[str, ...], str]] = field(default_factory=dict)


@dataclass
class CatalogAncestryScan:
    """Result of Class B catalog ancestry & citation scanning."""

    git_available: bool
    is_shallow: bool = False
    excluded_hidden_count: int = 0
    non_ancestor_runs: list[NonAncestorRun] = field(default_factory=list)
    non_ancestor_campaigns: list[NonAncestorCampaign] = field(default_factory=list)
    off_head_citations: list[OffHeadCitation] = field(default_factory=list)
    unresolvable_commits: list[UnresolvableCommitNotice] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


@dataclass
class BranchRecordsReport:
    """Combined Class A + Class B branch-awareness diagnostic report."""

    git_available: bool
    head_sha: str = ""
    head_branch: str = ""
    is_shallow: bool = False
    off_head_files: list[OffHeadArtifact] = field(default_factory=list)
    closure_divergences: list[ClosureDivergence] = field(default_factory=list)
    non_ancestor_runs: list[NonAncestorRun] = field(default_factory=list)
    non_ancestor_campaigns: list[NonAncestorCampaign] = field(default_factory=list)
    off_head_citations: list[OffHeadCitation] = field(default_factory=list)
    unresolvable_commits: list[UnresolvableCommitNotice] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    branch_warnings: list[str] = field(default_factory=list)

    @property
    def branch_warning_count(self) -> int:
        return len(self.branch_warnings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "git_available": self.git_available,
            "head_sha": self.head_sha,
            "head_branch": self.head_branch,
            "is_shallow": self.is_shallow,
            "off_head_files": [a.to_dict() for a in self.off_head_files],
            "closure_divergences": [d.to_dict() for d in self.closure_divergences],
            "non_ancestor_runs": [r.to_dict() for r in self.non_ancestor_runs],
            "non_ancestor_campaigns": [c.to_dict() for c in self.non_ancestor_campaigns],
            "off_head_citations": [c.to_dict() for c in self.off_head_citations],
            "unresolvable_commits": [u.to_dict() for u in self.unresolvable_commits],
            "notices": list(self.notices),
        }


def load_branch_awareness_config(project_root: Path) -> BranchAwarenessConfig:
    """Parse optional `.bth.toml [branch_awareness]` settings with safe defaults."""
    cfg_path = project_root / ".bth.toml"
    if not cfg_path.is_file():
        return BranchAwarenessConfig()
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return BranchAwarenessConfig()

    sec = data.get("branch_awareness")
    if not isinstance(sec, dict):
        return BranchAwarenessConfig()

    raw_remotes = sec.get("include_remotes", list(_DEFAULT_INCLUDE_REMOTES))
    remotes: tuple[str, ...]
    if isinstance(raw_remotes, list):
        remotes = tuple(str(r).strip() for r in raw_remotes if isinstance(r, str) and r.strip())
    else:
        remotes = _DEFAULT_INCLUDE_REMOTES

    raw_max = sec.get("max_refs", _DEFAULT_MAX_REFS)
    if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 1:
        max_refs = raw_max
    else:
        max_refs = _DEFAULT_MAX_REFS

    raw_globs = sec.get("extra_globs", [])
    extra_globs: tuple[str, ...]
    if isinstance(raw_globs, list):
        extra_globs = tuple(str(g).strip() for g in raw_globs if isinstance(g, str) and g.strip())
    else:
        extra_globs = ()

    raw_timeout = sec.get("timeout_s", _DEFAULT_TIMEOUT_S)
    if (
        isinstance(raw_timeout, (int, float))
        and not isinstance(raw_timeout, bool)
        and raw_timeout > 0
    ):
        timeout_s = float(raw_timeout)
    else:
        timeout_s = _DEFAULT_TIMEOUT_S

    return BranchAwarenessConfig(
        include_remotes=remotes,
        max_refs=max_refs,
        extra_globs=extra_globs,
        timeout_s=timeout_s,
    )


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_LOCATION_ENV_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(
    args: list[str],
    cwd: Path,
    timeout_s: float,
) -> tuple[int, bytes, bool, bool]:
    """Run git offline with clean env.

    Returns (returncode, stdout_bytes, timed_out, git_missing).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            timeout=timeout_s,
            env=_clean_git_env(),
        )
        return proc.returncode, proc.stdout, False, False
    except subprocess.TimeoutExpired:
        return -1, b"", True, False
    except (FileNotFoundError, NotADirectoryError, OSError):
        return -1, b"", False, True


def _resolve_git_context(
    project_root: Path,
    timeout_s: float,
) -> tuple[Path | None, str, str, str, list[str]]:
    """Resolve (repo_toplevel, head_sha, head_branch, fail_reason, notices)."""
    notices: list[str] = []
    if not project_root.exists():
        return None, "", "", "root_missing", notices

    rc, out, timed_out, missing = _run_git(
        ["rev-parse", "--show-toplevel"], project_root, timeout_s
    )
    if missing:
        return None, "", "", "git_unavailable", notices
    if timed_out:
        notices.append("scan_timed_out")
        return None, "", "", "scan_timed_out", notices
    if rc != 0:
        return None, "", "", "not_a_git_repo", notices

    toplevel = Path(out.decode("utf-8", errors="replace").strip())

    rc_head, out_head, timed_out, _ = _run_git(
        ["rev-parse", "--verify", "HEAD"], toplevel, timeout_s
    )
    if timed_out:
        notices.append("scan_timed_out")
        return None, "", "", "scan_timed_out", notices
    if rc_head != 0:
        return None, "", "", "unborn_head", notices

    head_sha = out_head.decode("utf-8", errors="replace").strip()

    rc_br, out_br, timed_out_br, _ = _run_git(
        ["symbolic-ref", "--short", "-q", "HEAD"], toplevel, timeout_s
    )
    if timed_out_br:
        notices.append("scan_timed_out")
    head_branch = out_br.decode("utf-8", errors="replace").strip() if rc_br == 0 else "(detached)"
    if not head_branch:
        head_branch = "(detached)"

    return toplevel, head_sha, head_branch, "", notices


def _split_z(raw: bytes) -> list[str]:
    return [tok.decode("utf-8", errors="replace") for tok in raw.split(b"\x00") if tok]


def _classify_artifact_path(rel_path: str, extra_globs: tuple[str, ...] = ()) -> str | None:
    """Classify a repo-relative POSIX path into one of the 5 artifact categories or extra."""
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return None
    parts = norm.split("/")
    name = parts[-1]

    # Global exclusions
    if norm.startswith("tests/fixtures/") or norm.startswith(".bth/cache/"):
        return None

    # 1. finding: .bth/findings/*.toml
    if len(parts) == 3 and parts[0] == ".bth" and parts[1] == "findings" and name.endswith(".toml"):
        return "finding"

    # 2. closure: .bth/closures.toml, .bth/closures/*.toml
    if norm == ".bth/closures.toml":
        return "closure"
    if len(parts) == 3 and parts[0] == ".bth" and parts[1] == "closures" and name.endswith(".toml"):
        return "closure"

    # 3. verdict
    if (
        name.endswith(".bth.postmortem.toml")
        or name.endswith(".claim.toml")
        or name.endswith(".claim.bth.toml")
        or name.endswith(".attestation.bth.toml")
        or norm == ".bth/charter.toml"
        or (
            len(parts) >= 2
            and parts[-2] == "verdicts"
            and (name.endswith(".md") or name.endswith(".toml"))
        )
    ):
        return "verdict"

    # 4. decision: .praxia/docs/decisions/**/*.md, .bth/docs/**/*.md (excluding */archive/*)
    if (
        name.endswith(".md")
        and "archive" not in parts[:-1]
        and (norm.startswith(".praxia/docs/decisions/") or norm.startswith(".bth/docs/"))
    ):
        return "decision"

    # 5. sidecar: **/*.bth.toml (excluding root .bth.toml and runtime/parity files)
    if name.endswith(".bth.toml"):
        if (
            norm == ".bth.toml"
            or name.endswith(".bth.lock.toml")
            or name.endswith(".parity.bth.toml")
            or name.endswith(".discrepancies.bth.toml")
            or norm.startswith(".bth/log/")
        ):
            return None
        return "sidecar"

    # 6. extra_globs from [branch_awareness]
    if extra_globs:
        pp = PurePosixPath(norm)
        for pat in extra_globs:
            with contextlib.suppress(ValueError):
                if pp.full_match(pat) or fnmatch.fnmatchcase(norm, pat):
                    return "extra"

    return None


def _short_ref_label(refname: str) -> str:
    if refname.startswith("refs/heads/"):
        return refname.removeprefix("refs/heads/")
    if refname.startswith("refs/remotes/"):
        return refname.removeprefix("refs/remotes/")
    return refname


def _extract_toml_entity_ids(
    toplevel: Path,
    commit_sha: str,
    rel_path: str,
    category: str,
    timeout_s: float,
) -> tuple[str, ...]:
    if category not in ("finding", "closure"):
        return ()
    rc, raw, _, _ = _run_git(["show", f"{commit_sha}:{rel_path}"], toplevel, timeout_s)
    if rc != 0:
        return ()
    try:
        data = tomllib.loads(raw.decode("utf-8", errors="replace"))
    except tomllib.TOMLDecodeError:
        return ()

    ids: list[str] = []
    if category == "finding":
        for key in ("id", "question_slug"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                ids.append(val.strip())
    elif category == "closure":
        for av in data.get("avenues", []):
            if isinstance(av, dict):
                aid = av.get("id")
                if isinstance(aid, str) and aid.strip():
                    ids.append(aid.strip())
    return tuple(ids)


def _scan_closure_divergences(
    toplevel: Path,
    head_closures_blob: str,
    head_avenues: dict[str, str],
    tip_refs: list[tuple[str, tuple[str, ...]]],
    timeout_s: float,
) -> tuple[list[ClosureDivergence], dict[str, tuple[tuple[str, ...], str]], bool]:
    """Compare .bth/closures.toml between HEAD and unmerged branch tips in memory."""
    divergences: list[ClosureDivergence] = []
    off_head_avenue_keys: dict[str, tuple[tuple[str, ...], str]] = {}
    timed_out_any = False

    for sha, refs in tip_refs:
        rc_blob, out_blob, to_b, _ = _run_git(
            ["rev-parse", "--verify", f"{sha}:.bth/closures.toml"], toplevel, timeout_s
        )
        if to_b:
            timed_out_any = True
            continue
        if rc_blob != 0:
            continue
        branch_blob = out_blob.decode("utf-8", errors="replace").strip()
        if branch_blob == head_closures_blob:
            continue

        rc_show, raw_show, to_s, _ = _run_git(
            ["show", f"{sha}:.bth/closures.toml"], toplevel, timeout_s
        )
        if to_s:
            timed_out_any = True
            continue
        if rc_show != 0:
            continue
        try:
            data = tomllib.loads(raw_show.decode("utf-8", errors="replace"))
        except tomllib.TOMLDecodeError:
            continue

        for av in data.get("avenues", []):
            if not isinstance(av, dict):
                continue
            aid = str(av.get("id", "")).strip()
            bst = str(av.get("status", "")).strip()
            if not aid:
                continue
            if aid not in head_avenues:
                off_head_avenue_keys.setdefault(aid, (refs, sha))
                divergences.append(
                    ClosureDivergence(
                        avenue_id=aid,
                        kind="missing_on_head",
                        branches=refs,
                        commit_sha=sha,
                        head_status="",
                        branch_status=bst,
                    )
                )
            elif head_avenues[aid] != bst:
                divergences.append(
                    ClosureDivergence(
                        avenue_id=aid,
                        kind="status_mismatch",
                        branches=refs,
                        commit_sha=sha,
                        head_status=head_avenues[aid],
                        branch_status=bst,
                    )
                )

    return divergences, off_head_avenue_keys, timed_out_any


def scan_branch_artifacts(
    project_root: Path | str,
    *,
    include_history: bool = False,
) -> BranchArtifactScan:
    """Class A: detect verdict/finding/closure/decision/sidecar files on unmerged branches."""
    root = Path(project_root).resolve()
    cfg = load_branch_awareness_config(root)

    toplevel, head_sha, head_branch, fail_reason, notices = _resolve_git_context(
        root, cfg.timeout_s
    )
    if toplevel is None:
        return BranchArtifactScan(
            git_available=False,
            reason=fail_reason,
            notices=notices,
        )

    # 1. Enumerate HEAD tree paths once
    rc_head_tree, out_head_tree, to_ht, _ = _run_git(
        ["ls-tree", "-r", "--name-only", "-z", "HEAD"], toplevel, cfg.timeout_s
    )
    if to_ht:
        notices.append("scan_timed_out")
        return BranchArtifactScan(
            git_available=True,
            head_sha=head_sha,
            head_branch=head_branch,
            repo_root=str(toplevel),
            notices=notices,
        )
    head_paths: set[str] = set(_split_z(out_head_tree)) if rc_head_tree == 0 else set()

    # 2. Enumerate unmerged refs sorted by -committerdate
    ref_namespaces = ["refs/heads", *[f"refs/remotes/{r}" for r in cfg.include_remotes]]
    rc_refs, out_refs, to_refs, _ = _run_git(
        [
            "for-each-ref",
            "--no-merged=HEAD",
            "--sort=-committerdate",
            "--format=%(refname)%00%(objectname)",
            *ref_namespaces,
        ],
        toplevel,
        cfg.timeout_s,
    )
    if to_refs:
        notices.append("scan_timed_out")
        return BranchArtifactScan(
            git_available=True,
            head_sha=head_sha,
            head_branch=head_branch,
            repo_root=str(toplevel),
            notices=notices,
        )

    refs_by_sha: dict[str, list[str]] = {}
    ordered_shas: list[str] = []
    if rc_refs == 0:
        for line in out_refs.decode("utf-8", errors="replace").splitlines():
            if "\x00" not in line:
                continue
            refname, sha = line.split("\x00", 1)
            refname = refname.strip()
            sha = sha.strip()
            if not refname or not sha or refname.endswith("/HEAD"):
                continue
            label = _short_ref_label(refname)
            if sha not in refs_by_sha:
                refs_by_sha[sha] = []
                ordered_shas.append(sha)
            if label not in refs_by_sha[sha]:
                refs_by_sha[sha].append(label)

    if len(ordered_shas) > cfg.max_refs:
        ordered_shas = ordered_shas[: cfg.max_refs]
        notices.append("refs_truncated")

    tip_refs: list[tuple[str, tuple[str, ...]]] = [
        (sha, tuple(refs_by_sha[sha])) for sha in ordered_shas
    ]

    artifacts: list[OffHeadArtifact] = []
    seen_artifact_keys: set[tuple[str, str]] = set()
    off_head_finding_keys: dict[str, OffHeadArtifact] = {}
    off_head_avenue_keys: dict[str, tuple[tuple[str, ...], str]] = {}

    # 3. Inspect each unmerged branch tip
    for sha, refs in tip_refs:
        rc_dt, out_dt, to_dt, _ = _run_git(
            [
                "diff-tree",
                "-r",
                "--no-renames",
                "--no-commit-id",
                "--name-only",
                "-z",
                "--diff-filter=A",
                "HEAD",
                sha,
            ],
            toplevel,
            cfg.timeout_s,
        )
        if to_dt:
            if "scan_timed_out" not in notices:
                notices.append("scan_timed_out")
            continue
        if rc_dt == 0:
            candidate_paths = [p for p in _split_z(out_dt) if p not in head_paths]
        else:
            rc_lt, out_lt, to_lt, _ = _run_git(
                ["ls-tree", "-r", "--name-only", "-z", sha], toplevel, cfg.timeout_s
            )
            if to_lt:
                if "scan_timed_out" not in notices:
                    notices.append("scan_timed_out")
                continue
            candidate_paths = (
                [p for p in _split_z(out_lt) if p not in head_paths] if rc_lt == 0 else []
            )

        for rel_path in candidate_paths:
            cat = _classify_artifact_path(rel_path, cfg.extra_globs)
            if cat is None:
                continue
            key = (rel_path, sha)
            if key in seen_artifact_keys:
                continue
            seen_artifact_keys.add(key)
            ent_ids = _extract_toml_entity_ids(toplevel, sha, rel_path, cat, cfg.timeout_s)
            art = OffHeadArtifact(
                path=rel_path,
                category=cat,
                branches=refs,
                commit_sha=sha,
                deleted_on_branch=False,
                entity_ids=ent_ids,
            )
            artifacts.append(art)
            if cat == "finding":
                stem = PurePosixPath(rel_path).stem
                off_head_finding_keys.setdefault(stem, art)
                for eid in ent_ids:
                    off_head_finding_keys.setdefault(eid, art)
            elif cat == "closure":
                for eid in ent_ids:
                    off_head_avenue_keys.setdefault(eid, (refs, sha))

    # 4. Content-divergent .bth/closures.toml when present on HEAD
    closure_divergences: list[ClosureDivergence] = []
    if ".bth/closures.toml" in head_paths and tip_refs:
        rc_hb, out_hb, to_hb, _ = _run_git(
            ["rev-parse", "--verify", "HEAD:.bth/closures.toml"], toplevel, cfg.timeout_s
        )
        rc_hs, out_hs, to_hs, _ = _run_git(
            ["show", "HEAD:.bth/closures.toml"], toplevel, cfg.timeout_s
        )
        if to_hb or to_hs:
            if "scan_timed_out" not in notices:
                notices.append("scan_timed_out")
        elif rc_hb == 0 and rc_hs == 0:
            head_blob = out_hb.decode("utf-8", errors="replace").strip()
            head_avenues: dict[str, str] = {}
            with contextlib.suppress(tomllib.TOMLDecodeError):
                hdata = tomllib.loads(out_hs.decode("utf-8", errors="replace"))
                for av in hdata.get("avenues", []):
                    if isinstance(av, dict) and av.get("id"):
                        head_avenues[str(av["id"]).strip()] = str(av.get("status", "")).strip()
            closure_divergences, div_av_keys, div_to = _scan_closure_divergences(
                toplevel, head_blob, head_avenues, tip_refs, cfg.timeout_s
            )
            if div_to and "scan_timed_out" not in notices:
                notices.append("scan_timed_out")
            for aid, info in div_av_keys.items():
                off_head_avenue_keys.setdefault(aid, info)

    # 5. Optional bounded branch history scan (--all-history)
    if include_history:
        rc_all_refs, out_all_refs, to_ar, _ = _run_git(
            ["for-each-ref", "--format=%(refname)", *ref_namespaces], toplevel, cfg.timeout_s
        )
        if to_ar:
            if "scan_timed_out" not in notices:
                notices.append("scan_timed_out")
        elif rc_all_refs == 0:
            concrete_refs = [
                ln.strip()
                for ln in out_all_refs.decode("utf-8", errors="replace").splitlines()
                if ln.strip() and not ln.strip().endswith("/HEAD")
            ]
            if concrete_refs:
                rc_log, out_log, to_log, _ = _run_git(
                    [
                        "log",
                        "--diff-filter=A",
                        f"--max-count={_MAX_HISTORY_COMMITS}",
                        "--name-only",
                        "-z",
                        "--format=",
                        *concrete_refs[: cfg.max_refs],
                        "--not",
                        "HEAD",
                    ],
                    toplevel,
                    cfg.timeout_s,
                )
                if to_log:
                    if "scan_timed_out" not in notices:
                        notices.append("scan_timed_out")
                elif rc_log == 0:
                    active_paths = {a.path for a in artifacts}
                    seen_hist: set[str] = set()
                    for rel_path in _split_z(out_log):
                        if (
                            rel_path in head_paths
                            or rel_path in active_paths
                            or rel_path in seen_hist
                        ):
                            continue
                        cat = _classify_artifact_path(rel_path, cfg.extra_globs)
                        if cat is None:
                            continue
                        seen_hist.add(rel_path)
                        artifacts.append(
                            OffHeadArtifact(
                                path=rel_path,
                                category=cat,
                                branches=("branch-history",),
                                commit_sha="",
                                deleted_on_branch=True,
                            )
                        )

    return BranchArtifactScan(
        git_available=True,
        head_sha=head_sha,
        head_branch=head_branch,
        repo_root=str(toplevel),
        artifacts=artifacts,
        closure_divergences=closure_divergences,
        notices=notices,
        off_head_finding_keys=off_head_finding_keys,
        off_head_avenue_keys=off_head_avenue_keys,
    )


def _read_head_doc_citations(
    toplevel: Path,
    project_root: Path,
    doc_store: str,
    timeout_s: float,
) -> tuple[list[tuple[str, Any]], bool]:
    """Read tracked decision docs at HEAD and extract citations (skipping superseded/archived/void)."""
    paths_to_check = [".praxia/docs/decisions", ".bth/docs"]
    if doc_store:
        resolved_ds, _ = resolve_doc_store(project_root, doc_store)
        with contextlib.suppress(ValueError):
            rel_ds = str(resolved_ds.resolve().relative_to(toplevel))
            if rel_ds not in paths_to_check:
                paths_to_check.append(rel_ds)

    rc, out, timed_out, _ = _run_git(
        ["ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths_to_check],
        toplevel,
        timeout_s,
    )
    if timed_out:
        return [], True
    if rc != 0:
        return [], False

    docs: list[tuple[str, Any]] = []
    for rel_path in _split_z(out):
        if not rel_path.endswith(".md"):
            continue
        if "archive" in PurePosixPath(rel_path).parts[:-1]:
            continue
        rc_s, raw_s, to_s, _ = _run_git(["show", f"HEAD:{rel_path}"], toplevel, timeout_s)
        if to_s:
            return docs, True
        if rc_s != 0:
            continue
        cites = extract_doc_citations(raw_s.decode("utf-8", errors="replace"))
        if cites.doc_status.lower() in {"superseded", "archived", "void"}:
            continue
        docs.append((rel_path, cites))

    return docs, False


def _match_run_prefix(
    cited: str, non_ancestor_by_id: dict[str, NonAncestorRun]
) -> NonAncestorRun | None:
    cl = cited.strip().lower()
    if not cl:
        return None
    if cl in non_ancestor_by_id:
        return non_ancestor_by_id[cl]
    if len(cl) >= 8:
        for rid, nr in non_ancestor_by_id.items():
            if rid.lower().startswith(cl):
                return nr
    return None


def _warn_scan_notice(notices: list[str], message: str, exc: BaseException) -> None:
    """Log a scan failure and append a structured diagnostic to ``notices``."""
    logger.warning("%s: %s", message, exc)
    notices.append(f"{message}: {exc}")


def _load_toml_or_notice(path: Path, notices: list[str], *, kind: str) -> dict[str, Any] | None:
    """Load TOML, treating a missing file as clean and warning on corrupt/unreadable files."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError, ValueError) as exc:
        _warn_scan_notice(notices, f"{kind}_unreadable:{path.name}", exc)
        return None
    return data if isinstance(data, dict) else None


def _toml_list_field(
    value: Any,
    notices: list[str],
    *,
    kind: str,
    field: str,
    source: str,
) -> list[Any]:
    """Return a TOML array field, warning and continuing when the parsed shape is wrong."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    _warn_scan_notice(
        notices,
        f"{kind}_invalid_shape:{source}:{field}",
        TypeError(f"expected a list, got {type(value).__name__}"),
    )
    return []


def _safe_project_slug(root: Path, project: str | None) -> tuple[str | None, bool]:
    """Resolve project_slug without letting git-based workspace detection raise on timeout/error."""
    if project:
        return project, False
    try:
        return resolve_workspace(root).slug, False
    except subprocess.TimeoutExpired:
        env_slug = os.environ.get("BTH_PROJECT_SLUG")
        if env_slug:
            return env_slug, True
        from bathos.config import find_project_config, load_project_config

        cfg_path = find_project_config(root)
        if cfg_path is not None:
            with contextlib.suppress(Exception):
                return load_project_config(cfg_path).slug, True
        return None, True
    except OSError:
        return os.environ.get("BTH_PROJECT_SLUG"), False


def scan_catalog_branch_ancestry(
    project_root: Path | str,
    catalog_dir: Path | str | None = None,
    *,
    project: str | None = None,
    exclude_hidden: bool = True,
    artifact_scan: BranchArtifactScan | None = None,
    doc_store: str = "",
) -> CatalogAncestryScan:
    """Class B: detect project catalog runs/campaigns/citations not an ancestor of HEAD."""
    root = Path(project_root).resolve()
    cfg = load_branch_awareness_config(root)

    project_slug, ws_timed_out = _safe_project_slug(root, project)
    notices: list[str] = []
    if ws_timed_out:
        notices.append("scan_timed_out")

    if not project_slug:
        notices.append("unaffiliated_workspace_skipped")
        return CatalogAncestryScan(git_available=True, notices=notices)

    toplevel, _, _, fail_reason, git_notices = _resolve_git_context(root, cfg.timeout_s)
    notices.extend(n for n in git_notices if n not in notices)
    if toplevel is None:
        return CatalogAncestryScan(
            git_available=False,
            notices=notices or ([fail_reason] if fail_reason else []),
        )

    rc_sh, out_sh, to_sh, _ = _run_git(
        ["rev-parse", "--is-shallow-repository"], toplevel, cfg.timeout_s
    )
    if to_sh and "scan_timed_out" not in notices:
        notices.append("scan_timed_out")
    is_shallow = rc_sh == 0 and out_sh.decode("utf-8", errors="replace").strip() == "true"

    cat_dir = Path(catalog_dir or os.environ.get("BTH_CATALOG_DIR") or default_catalog_dir())
    has_cat = catalog_readable(cat_dir) or (cat_dir / "runs").is_dir()

    non_ancestor_runs: list[NonAncestorRun] = []
    unresolvable_commits: list[UnresolvableCommitNotice] = []
    non_ancestor_campaigns: list[NonAncestorCampaign] = []
    excluded_hidden_count = 0

    all_project_runs = []
    if has_cat:
        try:
            all_project_runs = [
                r
                for r in list_runs(
                    cat_dir,
                    project=project_slug,
                    limit=_UNBOUNDED_SCAN_LIMIT,
                    include_superseded=not exclude_hidden,
                )
                if r.project_slug == project_slug
            ]
        except Exception as exc:
            _warn_scan_notice(notices, "catalog_list_runs_failed", exc)

    if all_project_runs:
        if exclude_hidden:
            validity_map = resolve_validity(
                [r.id for r in all_project_runs], catalog_dir=cat_dir, workspace_root=root
            )
            visible_runs = []
            for r in all_project_runs:
                vr = validity_map.get(r.id)
                if vr is not None and vr.is_hidden:
                    excluded_hidden_count += 1
                    continue
                visible_runs.append(r)
        else:
            visible_runs = all_project_runs

        # Memoize git checks per unique SHA
        commit_class_cache: dict[str, tuple[str, str]] = {}

        def _classify_sha(sha: str) -> tuple[str, str]:
            if sha in commit_class_cache:
                return commit_class_cache[sha]
            if not sha or sha in ("unknown", "nogit"):
                res = ("unverifiable_commit", "")
                commit_class_cache[sha] = res
                return res

            rc_cf, out_cf, to_cf, _ = _run_git(["cat-file", "-t", sha], toplevel, cfg.timeout_s)
            if to_cf:
                if "scan_timed_out" not in notices:
                    notices.append("scan_timed_out")
                res = ("commit_unresolvable_locally", "scan_timed_out")
                commit_class_cache[sha] = res
                return res
            if rc_cf != 0 or out_cf.decode("utf-8", errors="replace").strip() != "commit":
                res = ("commit_unresolvable_locally", "missing_commit_object")
                commit_class_cache[sha] = res
                return res

            rc_mb, _, to_mb, _ = _run_git(
                ["merge-base", "--is-ancestor", sha, "HEAD"], toplevel, cfg.timeout_s
            )
            if to_mb:
                if "scan_timed_out" not in notices:
                    notices.append("scan_timed_out")
                res = ("commit_unresolvable_locally", "scan_timed_out")
                commit_class_cache[sha] = res
                return res
            if rc_mb == 0:
                res = ("on_lineage", "")
            elif rc_mb == 1:
                if is_shallow:
                    res = ("commit_unresolvable_locally", "shallow_boundary")
                else:
                    res = ("non_ancestor_run", "")
            else:
                res = ("commit_unresolvable_locally", f"merge_base_rc_{rc_mb}")
            commit_class_cache[sha] = res
            return res

        for r in visible_runs:
            kind, reason = _classify_sha(r.git_hash)
            if kind == "non_ancestor_run":
                non_ancestor_runs.append(
                    NonAncestorRun(
                        run_id=r.id,
                        git_hash=r.git_hash,
                        git_branch=r.git_branch or "",
                        stage_name=r.stage_name or "",
                        outcome=r.outcome or "",
                        hint=(
                            f"Run {r.id[:8]} was recorded at {r.git_hash[:8]} "
                            f"(branch {r.git_branch or '?'}), which is not an ancestor of HEAD. "
                            f"Inspect with `git show {r.git_hash[:8]}` or re-run on HEAD."
                        ),
                    )
                )
            elif kind == "commit_unresolvable_locally":
                unresolvable_commits.append(
                    UnresolvableCommitNotice(
                        run_id=r.id,
                        git_hash=r.git_hash,
                        git_branch=r.git_branch or "",
                        reason=reason,
                    )
                )

    non_ancestor_by_id: dict[str, NonAncestorRun] = {
        nr.run_id.lower(): nr for nr in non_ancestor_runs
    }

    # Campaigns
    if has_cat and non_ancestor_by_id:
        try:
            from bathos.campaigns import list_campaigns

            con = connect_read(cat_dir, missing="empty", wire_validity=False)
            try:
                campaigns = list_campaigns(con, project_slug=project_slug, catalog_dir=cat_dir)
                campaign_members: dict[str, set[str]] = {}
                try:
                    has_cr = con.execute(
                        "SELECT count(*) FROM duckdb_tables() WHERE table_name = 'campaign_runs'"
                    ).fetchone()
                    if has_cr and has_cr[0] > 0:
                        for cid, rid in con.execute(
                            "SELECT campaign_id, run_id FROM campaign_runs"
                        ).fetchall():
                            if cid and rid:
                                campaign_members.setdefault(str(cid), set()).add(str(rid))
                except Exception as exc:
                    _warn_scan_notice(notices, "catalog_campaign_runs_query_failed", exc)
                for r in all_project_runs:
                    if r.campaign_id:
                        campaign_members.setdefault(r.campaign_id, set()).add(r.id)

                for c in campaigns:
                    members = campaign_members.get(c.id, set())
                    bad_runs = [
                        non_ancestor_by_id[m.lower()]
                        for m in sorted(members)
                        if m.lower() in non_ancestor_by_id
                    ]
                    if bad_runs:
                        branches = tuple(
                            sorted({nr.git_branch for nr in bad_runs if nr.git_branch})
                        )
                        non_ancestor_campaigns.append(
                            NonAncestorCampaign(
                                campaign_id=c.id,
                                name=c.name,
                                status=c.status,
                                run_ids=tuple(nr.run_id for nr in bad_runs),
                                branches=branches,
                            )
                        )
            finally:
                con.close()
        except Exception as exc:
            _warn_scan_notice(notices, "catalog_list_campaigns_failed", exc)

    non_ancestor_campaign_by_key: dict[str, NonAncestorCampaign] = {}
    for nc in non_ancestor_campaigns:
        non_ancestor_campaign_by_key[nc.campaign_id.lower()] = nc
        if nc.name:
            non_ancestor_campaign_by_key[nc.name.lower()] = nc

    # Citations scan (docs at HEAD, local findings, local closures)
    off_head_citations: list[OffHeadCitation] = []
    seen_cite_keys: set[tuple[str, str, str, str]] = set()
    finding_keys = artifact_scan.off_head_finding_keys if artifact_scan else {}
    avenue_keys = artifact_scan.off_head_avenue_keys if artifact_scan else {}

    def _add_cite(
        source_kind: str,
        source_ref: str,
        cited_kind: str,
        cited_id: str,
        target_ref: str,
        branches: tuple[str, ...] = (),
        commit_sha: str = "",
    ) -> None:
        key = (source_kind, source_ref, cited_kind, cited_id)
        if key in seen_cite_keys:
            return
        seen_cite_keys.add(key)
        off_head_citations.append(
            OffHeadCitation(
                source_kind=source_kind,
                source_ref=source_ref,
                cited_kind=cited_kind,
                cited_id=cited_id,
                target_ref=target_ref,
                branches=branches,
                commit_sha=commit_sha,
            )
        )

    # Local finding / avenue IDs on HEAD/workspace so we don't flag things present locally
    local_finding_keys: set[str] = set()
    fdir = root / ".bth" / "findings"
    if fdir.is_dir():
        for p in fdir.glob("*.toml"):
            local_finding_keys.add(p.stem.lower())
            fdata = _load_toml_or_notice(p, notices, kind="findings_toml")
            if fdata is None:
                continue
            if fdata.get("id"):
                local_finding_keys.add(str(fdata["id"]).strip().lower())
            if fdata.get("question_slug"):
                local_finding_keys.add(str(fdata["question_slug"]).strip().lower())

    local_avenue_ids: set[str] = set()
    closures_path = root / ".bth" / "closures.toml"
    if closures_path.is_file():
        cdata = _load_toml_or_notice(closures_path, notices, kind="closures_toml")
        if cdata is not None:
            for av in _toml_list_field(
                cdata.get("avenues", []),
                notices,
                kind="closures_toml",
                field="avenues",
                source=closures_path.name,
            ):
                if not isinstance(av, dict):
                    _warn_scan_notice(
                        notices,
                        f"closures_toml_invalid_shape:{closures_path.name}:avenues[]",
                        TypeError(f"expected a table, got {type(av).__name__}"),
                    )
                    continue
                if av.get("id"):
                    local_avenue_ids.add(str(av["id"]).strip().lower())

    # 1. Tracked decision docs at HEAD
    head_docs, doc_to = _read_head_doc_citations(toplevel, root, doc_store, cfg.timeout_s)
    if doc_to and "scan_timed_out" not in notices:
        notices.append("scan_timed_out")

    for doc_path, cites in head_docs:
        for rid in cites.run_ids:
            nr = _match_run_prefix(rid, non_ancestor_by_id)
            if nr is not None:
                _add_cite(
                    "doc",
                    doc_path,
                    "run",
                    rid,
                    nr.run_id,
                    (nr.git_branch,) if nr.git_branch else (),
                    nr.git_hash,
                )
        for cid in cites.campaign_ids:
            nc = non_ancestor_campaign_by_key.get(cid.lower())
            if nc is not None:
                _add_cite("doc", doc_path, "campaign", cid, nc.campaign_id, nc.branches)
        for fid in cites.finding_ids:
            if fid.lower() not in local_finding_keys:
                art = next((v for k, v in finding_keys.items() if k.lower() == fid.lower()), None)
                if art is not None:
                    _add_cite(
                        "doc",
                        doc_path,
                        "finding",
                        fid,
                        art.path,
                        art.branches,
                        art.commit_sha,
                    )
        for aid in cites.avenue_ids:
            if aid.lower() not in local_avenue_ids:
                info = next((v for k, v in avenue_keys.items() if k.lower() == aid.lower()), None)
                if info is not None:
                    _add_cite(
                        "doc",
                        doc_path,
                        "avenue",
                        aid,
                        ".bth/closures.toml",
                        info[0],
                        info[1],
                    )

    # 2. Local .bth/findings/*.toml (supporting_runs)
    if fdir.is_dir():
        for p in sorted(fdir.glob("*.toml")):
            fdata = _load_toml_or_notice(p, notices, kind="findings_toml")
            if fdata is None:
                continue
            st = str(fdata.get("status", "")).lower()
            if st in ("superseded", "void"):
                continue
            f_slug = str(fdata.get("question_slug") or p.stem)
            for s_rid in _toml_list_field(
                fdata.get("supporting_runs", []),
                notices,
                kind="findings_toml",
                field="supporting_runs",
                source=p.name,
            ):
                nr = _match_run_prefix(str(s_rid), non_ancestor_by_id)
                if nr is not None:
                    _add_cite(
                        "finding",
                        f_slug,
                        "run",
                        str(s_rid),
                        nr.run_id,
                        (nr.git_branch,) if nr.git_branch else (),
                        nr.git_hash,
                    )

    # 3. Local .bth/closures.toml (run_ids, finding_ids, verdict_ids)
    if closures_path.is_file():
        cdata = _load_toml_or_notice(closures_path, notices, kind="closures_toml")
        if cdata is not None:
            for av in _toml_list_field(
                cdata.get("avenues", []),
                notices,
                kind="closures_toml",
                field="avenues",
                source=closures_path.name,
            ):
                if not isinstance(av, dict):
                    _warn_scan_notice(
                        notices,
                        f"closures_toml_invalid_shape:{closures_path.name}:avenues[]",
                        TypeError(f"expected a table, got {type(av).__name__}"),
                    )
                    continue
                aid = str(av.get("id", "")).strip()
                if not aid:
                    continue
                for s_rid in _toml_list_field(
                    av.get("run_ids", []),
                    notices,
                    kind="closures_toml",
                    field="run_ids",
                    source=closures_path.name,
                ):
                    nr = _match_run_prefix(str(s_rid), non_ancestor_by_id)
                    if nr is not None:
                        _add_cite(
                            "closure",
                            aid,
                            "run",
                            str(s_rid),
                            nr.run_id,
                            (nr.git_branch,) if nr.git_branch else (),
                            nr.git_hash,
                        )
                for fid in _toml_list_field(
                    av.get("finding_ids", []),
                    notices,
                    kind="closures_toml",
                    field="finding_ids",
                    source=closures_path.name,
                ):
                    f_str = str(fid).strip()
                    if f_str.lower() not in local_finding_keys:
                        art = next(
                            (v for k, v in finding_keys.items() if k.lower() == f_str.lower()),
                            None,
                        )
                        if art is not None:
                            _add_cite(
                                "closure",
                                aid,
                                "finding",
                                f_str,
                                art.path,
                                art.branches,
                                art.commit_sha,
                            )
                for vid in _toml_list_field(
                    av.get("verdict_ids", []),
                    notices,
                    kind="closures_toml",
                    field="verdict_ids",
                    source=closures_path.name,
                ):
                    v_str = str(vid).strip()
                    nc = non_ancestor_campaign_by_key.get(v_str.lower())
                    if nc is not None:
                        _add_cite(
                            "closure",
                            aid,
                            "campaign",
                            v_str,
                            nc.campaign_id,
                            nc.branches,
                        )

    return CatalogAncestryScan(
        git_available=True,
        is_shallow=is_shallow,
        excluded_hidden_count=excluded_hidden_count,
        non_ancestor_runs=non_ancestor_runs,
        non_ancestor_campaigns=non_ancestor_campaigns,
        off_head_citations=off_head_citations,
        unresolvable_commits=unresolvable_commits,
        notices=notices,
    )


def _format_branch_warnings(
    art_scan: BranchArtifactScan,
    cat_scan: CatalogAncestryScan,
    notices: list[str],
) -> list[str]:
    warnings: list[str] = []

    if "scan_timed_out" in notices:
        warnings.append(
            "scan_timed_out: git branch inspection exceeded timeout_s; results may be partial. "
            "Increase [branch_awareness].timeout_s in .bth.toml if needed."
        )

    for art in art_scan.artifacts:
        br_str = ", ".join(art.branches) if art.branches else "unknown"
        if art.deleted_on_branch:
            warnings.append(
                f"Off-HEAD {art.category} artifact in branch history (deleted on branch): "
                f"{art.path} ({br_str}). Inspect with `git log --all --full-history -- {art.path}`."
            )
        else:
            ref0 = art.branches[0] if art.branches else art.commit_sha[:8]
            warnings.append(
                f"Off-HEAD {art.category} record: {art.path} on branch(es) [{br_str}] "
                f"absent from HEAD. Inspect with `git show {ref0}:{art.path}`."
            )

    for div in art_scan.closure_divergences:
        br_str = ", ".join(div.branches) if div.branches else "unknown"
        ref0 = div.branches[0] if div.branches else div.commit_sha[:8]
        if div.kind == "missing_on_head":
            warnings.append(
                f"closure_divergence: avenue '{div.avenue_id}' ({div.branch_status}) exists on "
                f"[{br_str}] but is absent from HEAD .bth/closures.toml. "
                f"Inspect with `git show {ref0}:.bth/closures.toml` or `bth avenue show {div.avenue_id}`."
            )
        else:
            warnings.append(
                f"closure_divergence: avenue '{div.avenue_id}' status differs "
                f"(HEAD={div.head_status!r} vs [{br_str}]={div.branch_status!r}). "
                f"Inspect with `bth avenue show {div.avenue_id}` and `git show {ref0}:.bth/closures.toml`."
            )

    for nr in cat_scan.non_ancestor_runs:
        warnings.append(
            f"non_ancestor_run: run {nr.run_id[:8]} (branch={nr.git_branch or '?'}, "
            f"commit={nr.git_hash[:8]}, stage={nr.stage_name or '?'}, outcome={nr.outcome or '?'}) "
            f"is not an ancestor of HEAD. Run `bth check --status-filter STALE` or `git show {nr.git_hash[:8]}`."
        )

    for nc in cat_scan.non_ancestor_campaigns:
        br_str = ", ".join(nc.branches) if nc.branches else "unknown"
        rids = ", ".join(r[:8] for r in nc.run_ids[:3])
        warnings.append(
            f"non_ancestor_campaign: campaign '{nc.name}' ({nc.campaign_id[:8]}, status={nc.status}) "
            f"includes off-HEAD run(s) [{rids}] on [{br_str}]."
        )

    for cite in cat_scan.off_head_citations:
        br_str = ", ".join(cite.branches) if cite.branches else "off-HEAD"
        warnings.append(
            f"off_head_citation: {cite.source_kind} '{cite.source_ref}' cites {cite.cited_kind} "
            f"'{cite.cited_id}' residing on [{br_str}] ({cite.target_ref}), not on HEAD."
        )

    return warnings


def scan_branch_records(
    project_root: Path | str,
    catalog_dir: Path | str | None = None,
    *,
    project: str | None = None,
    include_history: bool = False,
    exclude_hidden: bool = True,
    doc_store: str = "",
) -> BranchRecordsReport:
    """Combined offline-safe Class A + Class B branch-awareness scan."""
    root = Path(project_root).resolve()
    art_scan = scan_branch_artifacts(root, include_history=include_history)
    cat_scan = scan_catalog_branch_ancestry(
        root,
        catalog_dir,
        project=project,
        exclude_hidden=exclude_hidden,
        artifact_scan=art_scan,
        doc_store=doc_store,
    )

    notices: list[str] = []
    for n in [*art_scan.notices, *cat_scan.notices]:
        if n not in notices:
            notices.append(n)
    if art_scan.reason and art_scan.reason not in notices:
        notices.append(art_scan.reason)
    if cat_scan.excluded_hidden_count > 0:
        notices.append(f"excluded_hidden_runs:{cat_scan.excluded_hidden_count}")

    branch_warnings = _format_branch_warnings(art_scan, cat_scan, notices)

    with contextlib.suppress(Exception):
        event(
            "branch_records.scanned",
            git_available=art_scan.git_available,
            off_head_files=len(art_scan.artifacts),
            closure_divergences=len(art_scan.closure_divergences),
            non_ancestor_runs=len(cat_scan.non_ancestor_runs),
            non_ancestor_campaigns=len(cat_scan.non_ancestor_campaigns),
            off_head_citations=len(cat_scan.off_head_citations),
            warning_count=len(branch_warnings),
        )

    return BranchRecordsReport(
        git_available=art_scan.git_available,
        head_sha=art_scan.head_sha,
        head_branch=art_scan.head_branch,
        is_shallow=cat_scan.is_shallow,
        off_head_files=art_scan.artifacts,
        closure_divergences=art_scan.closure_divergences,
        non_ancestor_runs=cat_scan.non_ancestor_runs,
        non_ancestor_campaigns=cat_scan.non_ancestor_campaigns,
        off_head_citations=cat_scan.off_head_citations,
        unresolvable_commits=cat_scan.unresolvable_commits,
        notices=notices,
        branch_warnings=branch_warnings,
    )
