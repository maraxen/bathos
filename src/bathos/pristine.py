"""Cleanliness attribution and `--bth-pristine` isolated worktree execution (#4134)."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from bathos.errors import (
    DirtyWorkingTreeError,
    PristineRequiresCommittedCodeError,
    PristineUnsupportedError,
)
from bathos.git_pin import _run_check_ignore_verbose, repo_root

CleanlinessPolicy = Literal["warn", "refuse_cited", "refuse"]
_VALID_CLEANLINESS: frozenset[str] = frozenset({"warn", "refuse_cited", "refuse"})


@dataclasses.dataclass(frozen=True)
class RunPristineConfig:
    """Project-level `[run]` and `[run.pristine]` settings from `.bth.toml`."""

    default_pristine: bool = False
    require_clean_for_cited: bool = False
    cleanliness: CleanlinessPolicy = "warn"
    pristine_root: str = ""
    share_untracked: tuple[str, ...] = ()

    @property
    def effective_cleanliness(self) -> CleanlinessPolicy:
        if self.cleanliness != "warn":
            return self.cleanliness
        if self.require_clean_for_cited:
            return "refuse_cited"
        return "warn"


@dataclasses.dataclass(frozen=True)
class DirtyEntry:
    path: str
    status: str


@dataclasses.dataclass(frozen=True)
class UntrackedEntry:
    path: str
    tool_owner: str


@dataclasses.dataclass(frozen=True)
class TreeCleanlinessReport:
    in_git_repo: bool
    repo_root: Path | None
    clean: bool
    tracked_dirty: tuple[DirtyEntry, ...]
    untracked: tuple[UntrackedEntry, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "in_git_repo": self.in_git_repo,
            "repo_root": str(self.repo_root) if self.repo_root is not None else None,
            "clean": self.clean,
            "tracked_dirty": [dataclasses.asdict(e) for e in self.tracked_dirty],
            "untracked": [dataclasses.asdict(e) for e in self.untracked],
        }


@dataclasses.dataclass(frozen=True)
class PristineContext:
    src_repo: Path
    exec_root: Path
    head_sha: str
    argv: list[str]
    script_path: Path | None
    sidecar_path: Path | None
    env_overrides: dict[str, str]
    shared_paths: tuple[str, ...]


def load_run_pristine_config(project_root: Path) -> RunPristineConfig:
    """Load `[run]` and `[run.pristine]` settings from the nearest `.bth.toml`."""
    from bathos.config import find_project_config

    cfg_path = find_project_config(project_root)
    if cfg_path is None:
        return RunPristineConfig()
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return RunPristineConfig()
    run_tbl = data.get("run")
    if run_tbl is None:
        return RunPristineConfig()
    if not isinstance(run_tbl, dict):
        raise PristineUnsupportedError(f"{cfg_path}: [run] must be a TOML table")

    default_pristine = bool(run_tbl.get("default_pristine", False))
    require_clean_for_cited = bool(run_tbl.get("require_clean_for_cited", False))
    raw_cleanliness = run_tbl.get("cleanliness", "warn")
    if not isinstance(raw_cleanliness, str) or raw_cleanliness not in _VALID_CLEANLINESS:
        raise PristineUnsupportedError(
            f"{cfg_path}: [run].cleanliness must be one of {sorted(_VALID_CLEANLINESS)}, "
            f"got {raw_cleanliness!r}"
        )
    cleanliness: CleanlinessPolicy = raw_cleanliness  # type: ignore[assignment]

    pristine_tbl = run_tbl.get("pristine") or {}
    if not isinstance(pristine_tbl, dict):
        raise PristineUnsupportedError(f"{cfg_path}: [run.pristine] must be a TOML table")
    raw_root = pristine_tbl.get("root", "")
    if not isinstance(raw_root, str):
        raise PristineUnsupportedError(f"{cfg_path}: [run.pristine].root must be a string")
    raw_share = pristine_tbl.get("share_untracked", [])
    if not isinstance(raw_share, list) or not all(
        isinstance(x, str) and x.strip() for x in raw_share
    ):
        raise PristineUnsupportedError(
            f"{cfg_path}: [run.pristine].share_untracked must be a list of non-empty strings"
        )
    return RunPristineConfig(
        default_pristine=default_pristine,
        require_clean_for_cited=require_clean_for_cited,
        cleanliness=cleanliness,
        pristine_root=raw_root.strip(),
        share_untracked=tuple(x.strip() for x in raw_share),
    )


def classify_tool_owner(relpath: str) -> str:
    """Attribute an untracked path to its likely producing tool."""
    norm = relpath.strip().removeprefix("./")
    parts = [p for p in norm.split("/") if p]
    if norm == ".praxia" or norm.startswith(".praxia/"):
        return "praxia"
    if norm == ".claude" or norm.startswith(".claude/"):
        return "claude-code"
    if norm == ".gemini" or norm.startswith(".gemini/"):
        return "gemini/antigravity"
    if norm == ".bth" or norm.startswith(".bth/"):
        return "bathos (unregistered/unignored subpath)"
    if norm == "outputs" or norm.startswith("outputs/"):
        return "bathos outputs (enable ignore_outputs=true)"
    if ".pytest_cache" in parts or "__pycache__" in parts:
        return "python/pytest"
    return "unknown"


def assess_tree_cleanliness(repo_root_path: Path) -> TreeCleanlinessReport:
    """Classify tracked dirt and attributed untracked files via porcelain-z git status."""
    root = repo_root(repo_root_path)
    if root is None:
        return TreeCleanlinessReport(
            in_git_repo=False,
            repo_root=None,
            clean=True,
            tracked_dirty=(),
            untracked=(),
        )
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            capture_output=True,
        )
    except OSError:
        return TreeCleanlinessReport(
            in_git_repo=True,
            repo_root=root,
            clean=False,
            tracked_dirty=(DirtyEntry(path=".", status="??"),),
            untracked=(),
        )
    if res.returncode != 0:
        return TreeCleanlinessReport(
            in_git_repo=True,
            repo_root=root,
            clean=False,
            tracked_dirty=(DirtyEntry(path=".", status="??"),),
            untracked=(),
        )

    tokens = res.stdout.decode("utf-8", errors="replace").split("\x00")
    tracked: list[DirtyEntry] = []
    untracked: list[UntrackedEntry] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        # Rename/copy entries carry an extra NUL-separated source path token.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            idx += 1
        if xy == "??":
            untracked.append(UntrackedEntry(path=path, tool_owner=classify_tool_owner(path)))
        elif xy == "!!":
            continue
        else:
            tracked.append(DirtyEntry(path=path, status=xy))

    return TreeCleanlinessReport(
        in_git_repo=True,
        repo_root=root,
        clean=not tracked and not untracked,
        tracked_dirty=tuple(tracked),
        untracked=tuple(untracked),
    )


def format_cleanliness_summary(report: TreeCleanlinessReport) -> str:
    """Format a concise human-readable summary of tracked and attributed untracked paths."""
    parts: list[str] = []
    if report.tracked_dirty:
        sample = ", ".join(
            f"{e.path} ({e.status.strip() or e.status})" for e in report.tracked_dirty[:10]
        )
        if len(report.tracked_dirty) > 10:
            sample += f" (+{len(report.tracked_dirty) - 10} more)"
        parts.append(f"tracked changes: {sample}")
    if report.untracked:
        sample = ", ".join(f"{u.path} [{u.tool_owner}]" for u in report.untracked[:10])
        if len(report.untracked) > 10:
            sample += f" (+{len(report.untracked) - 10} more)"
        parts.append(f"untracked files: {sample}")
    return "; ".join(parts) if parts else "clean"


def should_refuse_dirty(
    report: TreeCleanlinessReport,
    *,
    require_clean: bool,
    config: RunPristineConfig,
    is_cited: bool,
    allow_dirty_reason: str = "",
) -> bool:
    """Return True when cleanliness policy must block run launch before subprocess spawn."""
    if report.clean or allow_dirty_reason.strip():
        return False
    policy = config.effective_cleanliness
    if require_clean or policy == "refuse":
        return True
    return bool(policy == "refuse_cited" and is_cited)


def _rel_inside(path: Path, root: Path) -> str | None:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return None


def _check_submodules_clean(src_repo: Path, allow_dirty_reason: str) -> None:
    if not (src_repo / ".gitmodules").exists():
        return
    res = subprocess.run(
        ["git", "-C", str(src_repo), "submodule", "status"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        if allow_dirty_reason.strip():
            return
        raise PristineRequiresCommittedCodeError(
            f"Could not inspect git submodules in {src_repo}: {res.stderr.strip()}"
        )
    dirty_subs: list[str] = []
    for line in res.stdout.splitlines():
        if not line:
            continue
        marker = line[0]
        rest = line[1:].strip().split()
        sub_path = rest[1] if len(rest) >= 2 else line.strip()
        if marker in ("-", "+", "U"):
            dirty_subs.append(f"{sub_path} (state={marker})")
        else:
            sub_dir = src_repo / sub_path
            if sub_dir.is_dir():
                st = subprocess.run(
                    ["git", "-C", str(sub_dir), "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                )
                if st.returncode == 0 and st.stdout.strip():
                    dirty_subs.append(f"{sub_path} (uncommitted changes)")
    if dirty_subs and not allow_dirty_reason.strip():
        raise PristineRequiresCommittedCodeError(
            f"Cannot run --bth-pristine with dirty/uninitialized submodules: {', '.join(dirty_subs)}. "
            "Commit/initialize submodules or pass --bth-allow-dirty-reason."
        )


def _is_gitignored_share_target(src_repo: Path, rel: str) -> bool:
    """True if *rel* (file or directory) is matched by a non-negation gitignore rule."""
    probes = [rel]
    target = src_repo / rel
    if target.is_dir():
        probes.append(f"{rel}/probe")
    else:
        probes.append(f"{rel}/probe")
    hits = _run_check_ignore_verbose(src_repo, probes)
    for probe in probes:
        hit = hits.get(probe)
        if hit is not None and not hit.is_negation:
            return True
    return False


def _validate_share_untracked(
    src_repo: Path,
    entries: Sequence[str],
    declared_output_roots: Sequence[str] = (),
) -> tuple[str, ...]:
    """Validate `[run.pristine].share_untracked` / `--bth-pristine-share` entries fail-closed."""
    seen: list[str] = []
    forbidden_roots = {".bth", "outputs"}
    norm_output_roots = [r.strip().strip("/") for r in declared_output_roots if r.strip()]
    for raw in entries:
        cleaned = raw.strip().rstrip("/")
        if not cleaned:
            continue
        if cleaned.startswith("/") or "\\" in cleaned:
            raise DirtyWorkingTreeError(
                f"share_untracked entry {raw!r} must be a relative POSIX path without leading '/' or '\\'"
            )
        parts = [p for p in cleaned.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            raise DirtyWorkingTreeError(
                f"share_untracked entry {raw!r} must not contain '.' or '..' segments"
            )
        norm = "/".join(parts)
        if parts[0] in forbidden_roots:
            raise DirtyWorkingTreeError(
                f"share_untracked entry {raw!r} targets forbidden directory {parts[0]!r}"
            )
        for out_root in norm_output_roots:
            if (
                norm == out_root
                or norm.startswith(out_root + "/")
                or out_root.startswith(norm + "/")
            ):
                raise DirtyWorkingTreeError(
                    f"share_untracked entry {raw!r} overlaps declared [outputs].roots {out_root!r}"
                )
        ls = subprocess.run(
            ["git", "-C", str(src_repo), "ls-files", "--", norm],
            capture_output=True,
            text=True,
        )
        if ls.returncode != 0 or ls.stdout.strip():
            raise DirtyWorkingTreeError(
                f"share_untracked entry {raw!r} overlaps tracked git files in {src_repo}"
            )
        if not _is_gitignored_share_target(src_repo, norm):
            raise DirtyWorkingTreeError(
                f"share_untracked entry {raw!r} must already be gitignored in {src_repo}"
            )
        if norm not in seen:
            seen.append(norm)
    return tuple(seen)


def _discover_python_source_roots(exec_root: Path) -> tuple[list[Path], list[str]]:
    """Discover source/package roots inside *exec_root* and candidate top-level package names."""
    roots: list[Path] = []
    pkg_names: list[str] = []

    def _add_root(candidate: Path) -> None:
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)

    _add_root(exec_root / "src")
    pyproject = exec_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            pdata = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            pdata = {}
        tool = pdata.get("tool") or {}
        if isinstance(tool, dict):
            hatch_pkgs = (
                (((tool.get("hatch") or {}).get("build") or {}).get("targets") or {})
                .get("wheel", {})
                .get("packages", [])
            )
            if isinstance(hatch_pkgs, list):
                for entry in hatch_pkgs:
                    if isinstance(entry, str) and entry.strip():
                        p = exec_root / entry.strip()
                        if p.is_dir():
                            _add_root(p.parent)
            st_where = (
                ((tool.get("setuptools") or {}).get("packages") or {}).get("find") or {}
            ).get("where", [])
            if isinstance(st_where, list):
                for entry in st_where:
                    if isinstance(entry, str) and entry.strip():
                        _add_root(exec_root / entry.strip())
            pkg_dir = (tool.get("setuptools") or {}).get("package-dir")
            if isinstance(pkg_dir, dict):
                for val in pkg_dir.values():
                    if isinstance(val, str):
                        _add_root(exec_root / val if val else exec_root)
            flit_mod = (tool.get("flit") or {}).get("module", {}).get("name")
            if isinstance(flit_mod, str) and flit_mod.strip():
                if (exec_root / "src" / flit_mod.strip()).is_dir():
                    _add_root(exec_root / "src")
                elif (exec_root / flit_mod.strip()).is_dir():
                    _add_root(exec_root)

    # Include exec_root itself if it directly hosts packages or .py modules.
    has_root_pkg = any(
        d.is_dir() and not d.name.startswith(".") and (d / "__init__.py").is_file()
        for d in exec_root.iterdir()
    )
    if has_root_pkg:
        _add_root(exec_root)

    for root in roots:
        for child in sorted(root.iterdir()):
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / "__init__.py").is_file()
                and child.name not in pkg_names
            ):
                pkg_names.append(child.name)

    return roots, pkg_names


def _is_uv_run(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    return Path(argv[0]).name == "uv" and len(argv) >= 2 and argv[1] == "run"


def _rewrite_pristine_argv(
    argv: Sequence[str],
    src_repo: Path,
    exec_root: Path,
) -> list[str]:
    """Rewrite path tokens inside *src_repo* to *exec_root* and inject ``--no-sync`` for ``uv run``."""
    src_resolved = src_repo.resolve()
    out: list[str] = []
    for tok in argv:
        rewritten = tok
        if not tok.startswith("-"):
            cand = Path(tok)
            if cand.is_absolute():
                resolved = cand.resolve()
                if resolved.is_relative_to(src_resolved):
                    rewritten = str(exec_root / resolved.relative_to(src_resolved))
            else:
                rel_cand = (src_resolved / tok).resolve()
                if (src_resolved / tok).exists() and rel_cand.is_relative_to(src_resolved):
                    rewritten = str(exec_root / rel_cand.relative_to(src_resolved))
        elif "=" in tok:
            flag, val = tok.split("=", 1)
            cand = Path(val)
            if cand.is_absolute():
                resolved = cand.resolve()
                if resolved.is_relative_to(src_resolved):
                    rewritten = f"{flag}={exec_root / resolved.relative_to(src_resolved)}"
            elif (src_resolved / val).exists():
                rel_cand = (src_resolved / val).resolve()
                if rel_cand.is_relative_to(src_resolved):
                    rewritten = f"{flag}={exec_root / rel_cand.relative_to(src_resolved)}"
        out.append(rewritten)

    if _is_uv_run(out):
        # Ensure `--no-sync` appears right after `uv run` so uv never creates `.venv` in exec_root.
        has_no_sync = any(t == "--no-sync" for t in out[2:])
        if not has_no_sync:
            out = [out[0], out[1], "--no-sync", *out[2:]]
    return out


def _verify_prelaunch_imports(
    *,
    argv: Sequence[str],
    src_repo: Path,
    exec_root: Path,
    env: dict[str, str],
    pkg_names: Sequence[str],
) -> None:
    """Verify top-level package imports resolve inside *exec_root* rather than *src_repo*."""
    if not pkg_names:
        return
    probe_py: str | None = None
    venv_py = src_repo / ".venv" / "bin" / "python"
    if _is_uv_run(argv) and venv_py.is_file():
        probe_py = str(venv_py)
    elif argv and Path(argv[0]).name.startswith("python"):
        probe_py = argv[0]
    if probe_py is None:
        return

    src_resolved = src_repo.resolve()
    exec_resolved = exec_root.resolve()
    for pkg in pkg_names[:5]:
        try:
            chk = subprocess.run(
                [
                    probe_py,
                    "-c",
                    f"import importlib.util; s = importlib.util.find_spec({pkg!r}); print(getattr(s, 'origin', '') or '')",
                ],
                cwd=exec_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if chk.returncode != 0:
            continue
        origin = chk.stdout.strip()
        if not origin or origin in ("namespace", "built-in", "frozen"):
            continue
        origin_path = Path(origin).resolve()
        if origin_path.is_relative_to(src_resolved) and not origin_path.is_relative_to(
            exec_resolved
        ):
            raise DirtyWorkingTreeError(
                f"Pristine isolation leak: package {pkg!r} resolved to {origin_path} inside dirty "
                f"source repo {src_resolved} instead of pristine worktree {exec_resolved}."
            )


def prepare_pristine_worktree(
    *,
    durable_root: Path,
    argv: Sequence[str],
    script_path: Path | None,
    sidecar_path: Path | None,
    run_id: str,
    project_slug: str,
    base_env: dict[str, str],
    on_remote: str | None = None,
    pristine_root: str | None = None,
    cli_share_untracked: Sequence[str] = (),
    declared_output_roots: Sequence[str] = (),
    allow_dirty_reason: str = "",
) -> PristineContext:
    """Validate preflight constraints and materialize an isolated detached worktree at HEAD."""
    if on_remote:
        raise PristineUnsupportedError(
            "--bth-pristine cannot be combined with --bth-on-remote; push a clean commit and run remotely instead."
        )

    src_repo = repo_root(durable_root)
    if src_repo is None:
        raise PristineRequiresCommittedCodeError(
            f"--bth-pristine requires a git repository with a committed HEAD (cwd={durable_root})."
        )

    head_res = subprocess.run(
        ["git", "-C", str(src_repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    if head_res.returncode != 0 or not head_res.stdout.strip():
        raise PristineRequiresCommittedCodeError(
            f"--bth-pristine requires a committed HEAD in {src_repo}; commit your changes first."
        )
    head_sha = head_res.stdout.strip()

    if script_path is not None and _rel_inside(script_path, src_repo) is None:
        raise PristineUnsupportedError(
            f"--bth-pristine cannot isolate script {script_path} outside git repository {src_repo}."
        )

    cleanliness = assess_tree_cleanliness(src_repo)
    if cleanliness.tracked_dirty:
        raise PristineRequiresCommittedCodeError(
            f"--bth-pristine requires committed tracked files in {src_repo}; found "
            f"{format_cleanliness_summary(cleanliness)}. Commit or stash tracked changes first."
        )

    untracked_paths = {u.path for u in cleanliness.untracked}
    if script_path is not None:
        script_rel = _rel_inside(script_path, src_repo)
        if script_rel is not None and script_rel in untracked_paths:
            raise PristineRequiresCommittedCodeError(
                f"--bth-pristine refuses untracked target script {script_rel!r}; commit it first."
            )
        companion = script_path.with_suffix(".bth.toml")
        comp_rel = _rel_inside(companion, src_repo)
        if comp_rel is not None and comp_rel in untracked_paths:
            raise PristineRequiresCommittedCodeError(
                f"--bth-pristine refuses untracked companion sidecar {comp_rel!r}; commit it first."
            )
    if sidecar_path is not None:
        sc_rel = _rel_inside(sidecar_path, src_repo)
        if sc_rel is not None and sc_rel in untracked_paths:
            raise PristineRequiresCommittedCodeError(
                f"--bth-pristine refuses untracked sidecar {sc_rel!r}; commit it first."
            )

    _check_submodules_clean(src_repo, allow_dirty_reason)

    cfg = load_run_pristine_config(src_repo)
    merged_shares = [*cfg.share_untracked, *cli_share_untracked]
    validated_shares = _validate_share_untracked(
        src_repo, merged_shares, declared_output_roots=declared_output_roots
    )

    raw_base = (
        (pristine_root or "").strip()
        or os.environ.get("BTH_PRISTINE_ROOT", "").strip()
        or cfg.pristine_root
    )
    base_dir = (
        Path(raw_base).expanduser() if raw_base else (Path.home() / ".bth" / "tmp" / "pristine")
    )
    safe_slug = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (project_slug or "default")
    )
    exec_root = (base_dir / safe_slug / f"pristine_{run_id[:8]}").resolve()
    exec_root.parent.mkdir(parents=True, exist_ok=True)
    if exec_root.exists():
        exec_root = (base_dir / safe_slug / f"pristine_{run_id[:12]}_{os.getpid()}").resolve()

    wt_res = subprocess.run(
        ["git", "-C", str(src_repo), "worktree", "add", "--detach", str(exec_root), head_sha],
        capture_output=True,
        text=True,
    )
    if wt_res.returncode != 0:
        shutil.rmtree(exec_root, ignore_errors=True)
        raise DirtyWorkingTreeError(
            f"Failed to create detached pristine worktree at {exec_root}: {wt_res.stderr.strip()}"
        )

    try:
        for rel in validated_shares:
            src_target = src_repo / rel
            if not src_target.exists():
                continue
            dest_link = exec_root / rel
            dest_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(src_target, dest_link)

        rewritten_argv = _rewrite_pristine_argv(argv, src_repo, exec_root)
        pristine_script: Path | None = None
        if script_path is not None:
            s_rel = _rel_inside(script_path, src_repo)
            pristine_script = (exec_root / s_rel) if s_rel is not None else script_path

        pristine_sidecar: Path | None = None
        if sidecar_path is not None:
            sc_rel = _rel_inside(sidecar_path, src_repo)
            pristine_sidecar = (exec_root / sc_rel) if sc_rel is not None else sidecar_path

        pkg_roots, pkg_names = _discover_python_source_roots(exec_root)
        env_overrides: dict[str, str] = {"BTH_SOURCE_WORKSPACE": str(src_repo)}
        if (
            _is_uv_run(rewritten_argv)
            and (src_repo / ".venv").is_dir()
            and not base_env.get("UV_PROJECT_ENVIRONMENT")
        ):
            env_overrides["UV_PROJECT_ENVIRONMENT"] = str(src_repo / ".venv")

        existing_pp = base_env.get("PYTHONPATH", "")
        root_strs = [str(r) for r in pkg_roots]
        if existing_pp:
            env_overrides["PYTHONPATH"] = os.pathsep.join([*root_strs, existing_pp])
        elif root_strs:
            env_overrides["PYTHONPATH"] = os.pathsep.join(root_strs)

        probe_env: dict[str, str] = {**base_env, **env_overrides}
        probe_env.pop("BTH_WORKSPACE_ROOT", None)
        _verify_prelaunch_imports(
            argv=rewritten_argv,
            src_repo=src_repo,
            exec_root=exec_root,
            env=probe_env,
            pkg_names=pkg_names,
        )
    except Exception:
        cleanup_pristine_worktree(src_repo, exec_root)
        raise

    return PristineContext(
        src_repo=src_repo,
        exec_root=exec_root,
        head_sha=head_sha,
        argv=rewritten_argv,
        script_path=pristine_script,
        sidecar_path=pristine_sidecar,
        env_overrides=env_overrides,
        shared_paths=validated_shares,
    )


def harvest_pristine_outputs(
    *,
    durable_root: Path,
    exec_root: Path,
    output_paths: Sequence[str],
    declared_roots: Sequence[str],
) -> list[str]:
    """Copy newly created non-symlink output files from *exec_root* into *durable_root* before cleanup."""
    exec_resolved = exec_root.resolve()
    durable_resolved = durable_root.resolve()

    def _has_symlink_ancestor(p: Path) -> bool:
        cur = p
        while cur != exec_resolved and exec_resolved in cur.parents:
            if cur.is_symlink():
                return True
            cur = cur.parent
        return False

    candidate_rels: set[str] = set()

    def _collect_dir(base: Path) -> None:
        if not base.exists() or base.is_symlink() or not base.is_dir():
            return
        for item in base.rglob("*"):
            if item.is_symlink() or not item.is_file() or _has_symlink_ancestor(item):
                continue
            rel = _rel_inside(item, exec_resolved)
            if rel is not None:
                candidate_rels.add(rel)

    # (c) <exec_root>/outputs/
    _collect_dir(exec_resolved / "outputs")

    # (b) declared [outputs].roots
    for raw_root in declared_roots:
        r_clean = raw_root.strip().lstrip("/")
        if not r_clean:
            continue
        p = exec_resolved / r_clean
        if p.is_dir():
            _collect_dir(p)
        elif p.is_file() and not p.is_symlink() and not _has_symlink_ancestor(p):
            rel = _rel_inside(p, exec_resolved)
            if rel is not None:
                candidate_rels.add(rel)

    # (a) explicit --output-paths
    remapped_output_paths: list[str] = []
    for out_str in output_paths:
        p = Path(out_str)
        if p.is_absolute():
            rel = _rel_inside(p, exec_resolved)
            if rel is not None:
                target = exec_resolved / rel
                if (
                    target.is_file()
                    and not target.is_symlink()
                    and not _has_symlink_ancestor(target)
                ):
                    candidate_rels.add(rel)
                remapped_output_paths.append(rel)
            else:
                remapped_output_paths.append(out_str)
        else:
            target = exec_resolved / p
            rel = _rel_inside(target, exec_resolved)
            if rel is not None:
                if (
                    target.is_file()
                    and not target.is_symlink()
                    and not _has_symlink_ancestor(target)
                ):
                    candidate_rels.add(rel)
                remapped_output_paths.append(out_str)
            else:
                remapped_output_paths.append(out_str)

    # Also capture any newly created untracked/modified file under outputs/ or declared_roots via git status.
    cleanliness = assess_tree_cleanliness(exec_resolved)
    norm_roots = [r.strip().strip("/") for r in declared_roots if r.strip()]
    for rel_path in [
        *(u.path for u in cleanliness.untracked),
        *(d.path for d in cleanliness.tracked_dirty),
    ]:
        cand = exec_resolved / rel_path
        if not cand.is_file() or cand.is_symlink() or _has_symlink_ancestor(cand):
            continue
        if (
            rel_path == "outputs"
            or rel_path.startswith("outputs/")
            or any(rel_path == nr or rel_path.startswith(nr + "/") for nr in norm_roots)
        ):
            candidate_rels.add(rel_path)

    for rel in sorted(candidate_rels):
        src_file = exec_resolved / rel
        dst_file = durable_resolved / rel
        if dst_file.is_symlink() or dst_file.is_dir():
            raise DirtyWorkingTreeError(
                f"Pristine output harvest conflict: destination {dst_file} already exists as non-file"
            )
        if dst_file.exists():
            if dst_file.read_bytes() == src_file.read_bytes():
                continue
            raise DirtyWorkingTreeError(
                f"Pristine output harvest conflict: {dst_file} already exists in {durable_resolved} "
                "with differing bytes"
            )
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)

    return remapped_output_paths


def cleanup_pristine_worktree(src_repo: Path, exec_root: Path) -> None:
    """Remove detached pristine worktree and prune stale git worktree metadata."""
    with contextlib.suppress(OSError):
        subprocess.run(
            ["git", "-C", str(src_repo), "worktree", "remove", "--force", str(exec_root)],
            capture_output=True,
            text=True,
        )
    if exec_root.exists():
        shutil.rmtree(exec_root, ignore_errors=True)
    with contextlib.suppress(OSError):
        subprocess.run(
            ["git", "-C", str(src_repo), "worktree", "prune"],
            capture_output=True,
            text=True,
        )


def validate_submit_pristine(
    *,
    project_root: Path,
    command: Sequence[str],
    script_path: Path | None,
    sidecar_path: Path | None,
    push_first: bool,
) -> Path:
    """Fail closed for `bth submit --bth-pristine` when tree or command references uncommitted/untracked files."""
    src_repo = repo_root(project_root)
    if src_repo is None:
        raise PristineRequiresCommittedCodeError(
            f"bth submit --bth-pristine requires a git repository (cwd={project_root})."
        )
    head_res = subprocess.run(
        ["git", "-C", str(src_repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    if head_res.returncode != 0 or not head_res.stdout.strip():
        raise PristineRequiresCommittedCodeError(
            f"bth submit --bth-pristine requires a committed HEAD in {src_repo}."
        )

    cleanliness = assess_tree_cleanliness(src_repo)
    if cleanliness.tracked_dirty:
        raise PristineRequiresCommittedCodeError(
            f"bth submit --bth-pristine refused: uncommitted tracked changes in {src_repo}: "
            f"{format_cleanliness_summary(cleanliness)}"
        )

    untracked_set = {u.path for u in cleanliness.untracked}
    if script_path is not None:
        s_rel = _rel_inside(script_path, src_repo)
        if s_rel is not None and s_rel in untracked_set:
            raise PristineRequiresCommittedCodeError(
                f"bth submit --bth-pristine refused: target script {s_rel!r} is untracked."
            )
    if sidecar_path is not None:
        sc_rel = _rel_inside(sidecar_path, src_repo)
        if sc_rel is not None and sc_rel in untracked_set:
            raise PristineRequiresCommittedCodeError(
                f"bth submit --bth-pristine refused: target sidecar {sc_rel!r} is untracked."
            )

    for tok in command:
        if tok.startswith("-"):
            continue
        cand = Path(tok) if Path(tok).is_absolute() else (src_repo / tok)
        if cand.exists():
            t_rel = _rel_inside(cand, src_repo)
            if t_rel is not None and t_rel in untracked_set:
                raise DirtyWorkingTreeError(
                    f"bth submit --bth-pristine refused: command references untracked path {t_rel!r}."
                )

    if push_first and cleanliness.untracked:
        raise DirtyWorkingTreeError(
            "bth submit --bth-pristine refused: myxcel push would transfer unignored untracked "
            f"files onto the remote scratch root ({format_cleanliness_summary(cleanliness)}). "
            "Clean/ignore them or build from a clean committed checkout."
        )

    return src_repo
