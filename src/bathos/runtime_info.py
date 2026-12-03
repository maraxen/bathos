"""Stdlib-only bathos runtime identity and parity capability registry (WP12a/WP19, #6928).

Strictly standard-library only: MUST NEVER import numpy, jax, torch, duckdb, pyarrow,
cyclopts, pydantic, fastmcp, or cisternal.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.metadata
import json
import os
import signal
import subprocess
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos import __version__

PARITY_RING: int = 1

PARITY_CAPABILITIES: tuple[str, ...] = (
    "parity_amend_wp04",
    "parity_anchoring_wp19",
    "parity_audit_wp02",
    "parity_compared_call_wp12c",
    "parity_env_capture_wp12a",
    "parity_exit_shim_wp56",
    "parity_gpu_determinism_g07",
    "parity_sealed_dump_v1",
    "parity_strict_declare_wp03a",
    "parity_torch_dtype_g07",
)

_GIT_TIMEOUT_S: float = 2.0


@dataclass(frozen=True, slots=True)
class BathosIdentity:
    """Running bathos version, VCS commit provenance, parity ring, and capabilities."""

    version: str
    commit: str | None
    commit_dirty: bool | None
    commit_source: str
    parity_ring: int = PARITY_RING
    capabilities: tuple[str, ...] = PARITY_CAPABILITIES

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "commit": self.commit,
            "commit_dirty": self.commit_dirty,
            "commit_source": self.commit_source,
            "parity_ring": self.parity_ring,
            "capabilities": list(self.capabilities),
        }


def _scrubbed_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _has_git_ancestor(directory: Path) -> bool:
    return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(OSError):
            proc.kill()


def _run_git_bounded(args: list[str], cwd: Path) -> tuple[int, str] | None:
    """Run git in a new session with GIT_* scrubbed and a 2.0s deadline. Never raises."""
    try:
        proc = subprocess.Popen(
            ["git", "-c", "core.useReplaceRefs=false", *args],
            cwd=str(cwd),
            env=_scrubbed_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        out, _err = proc.communicate(timeout=_GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        with contextlib.suppress(OSError):
            proc.communicate()
        return None
    except OSError:
        return None
    return proc.returncode, out.decode("utf-8", errors="replace")


def _same_git_repo(path_a: Path, path_b: Path) -> bool:
    """True when both paths belong to the same git common dir (e.g. a git worktree)."""
    if not (_has_git_ancestor(path_a) and _has_git_ancestor(path_b)):
        return False
    res_a = _run_git_bounded(["rev-parse", "--path-format=absolute", "--git-common-dir"], path_a)
    res_b = _run_git_bounded(["rev-parse", "--path-format=absolute", "--git-common-dir"], path_b)
    if res_a is None or res_b is None or res_a[0] != 0 or res_b[0] != 0:
        return False
    dir_a = res_a[1].strip()
    dir_b = res_b[1].strip()
    return bool(dir_a) and dir_a == dir_b


def _resolve_editable_git(probe_dir: Path) -> tuple[str | None, bool | None]:
    if not probe_dir.exists() or not _has_git_ancestor(probe_dir):
        return None, None
    head_res = _run_git_bounded(["rev-parse", "HEAD"], probe_dir)
    if head_res is None or head_res[0] != 0:
        return None, None
    commit = head_res[1].strip().lower() or None
    if commit is None:
        return None, None
    status_res = _run_git_bounded(["status", "--porcelain", "--untracked-files=no"], probe_dir)
    if status_res is None or status_res[0] != 0:
        return commit, None
    return commit, bool(status_res[1].strip())


def _file_url_to_path(url: str) -> Path | None:
    if not url.startswith("file://"):
        return None
    parsed = urllib.parse.urlparse(url)
    path_str = urllib.parse.unquote(parsed.path)
    if not path_str:
        return None
    return Path(path_str)


@functools.lru_cache(maxsize=1)
def get_bathos_identity() -> BathosIdentity:
    """Resolve the running bathos package version, commit, parity ring, and capabilities.

    Never raises. Resolution order:
    1. ``importlib.metadata.distribution("bathos")`` ``direct_url.json`` ``vcs_info.commit_id``
    2. Editable ``dir_info.editable`` or ``PackageNotFoundError`` -> bounded git above checkout
    3. Wheel release fallback (``commit=None``, ``commit_source="wheel_release"``)
    """
    dist = None
    version = __version__
    direct_url: dict[str, Any] | None = None

    try:
        dist = importlib.metadata.distribution("bathos")
    except importlib.metadata.PackageNotFoundError:
        dist = None
    except Exception:  # noqa: BLE001 - identity probe must never raise
        dist = None

    if dist is not None:
        with contextlib.suppress(Exception):
            if dist.version:
                version = str(dist.version)
        with contextlib.suppress(Exception):
            raw_direct = dist.read_text("direct_url.json")
            if raw_direct:
                parsed = json.loads(raw_direct)
                if isinstance(parsed, dict):
                    direct_url = parsed

    if isinstance(direct_url, dict):
        vcs_info = direct_url.get("vcs_info")
        if isinstance(vcs_info, dict):
            raw_commit = vcs_info.get("commit_id")
            if isinstance(raw_commit, str) and raw_commit.strip():
                return BathosIdentity(
                    version=version,
                    commit=raw_commit.strip().lower(),
                    commit_dirty=False,
                    commit_source="direct_url_vcs",
                )

    is_editable = (
        isinstance(direct_url, dict)
        and isinstance(direct_url.get("dir_info"), dict)
        and bool(direct_url["dir_info"].get("editable"))
    )

    if is_editable or dist is None:
        module_dir = Path(__file__).resolve().parent
        probe_dir = module_dir
        if is_editable and isinstance(direct_url, dict) and isinstance(direct_url.get("url"), str):
            direct_path = _file_url_to_path(direct_url["url"])
            if direct_path is not None and not _same_git_repo(module_dir, direct_path):
                probe_dir = direct_path
        commit, dirty = _resolve_editable_git(probe_dir)
        return BathosIdentity(
            version=version,
            commit=commit,
            commit_dirty=dirty,
            commit_source="editable_git",
        )

    return BathosIdentity(
        version=version,
        commit=None,
        commit_dirty=None,
        commit_source="wheel_release",
    )


def parse_capability_list(raw: Sequence[str] | str | None) -> tuple[str, ...]:
    """Normalize a CSV string or sequence of capability names into a tuple."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    out: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            stripped = part.strip()
            if stripped:
                out.append(stripped)
    return tuple(out)


def check_identity_requirements(
    identity: BathosIdentity,
    *,
    min_parity_ring: int | None = None,
    required_capabilities: Sequence[str] | str = (),
    required_commit: str | None = None,
) -> tuple[list[str], list[str]]:
    """Verify ``identity`` against ring, capability, and commit requirements.

    Returns ``(failures, missing_capabilities)``.
    """
    failures: list[str] = []
    missing_caps: list[str] = []

    if min_parity_ring is not None and identity.parity_ring < min_parity_ring:
        failures.append(f"parity_ring {identity.parity_ring} < required {min_parity_ring}")

    req_caps = parse_capability_list(required_capabilities)
    if req_caps:
        have = set(identity.capabilities)
        missing_caps = [cap for cap in req_caps if cap not in have]
        if missing_caps:
            failures.append(f"missing parity capabilities: {', '.join(missing_caps)}")

    if required_commit is not None and required_commit.strip():
        want = required_commit.strip().lower()
        if not identity.commit:
            failures.append(
                f"bathos_commit is unavailable (required {want}, commit_source={identity.commit_source})"
            )
        else:
            actual = identity.commit.strip().lower()
            matches = (
                actual.startswith(want) if 7 <= len(want) < len(actual) else actual == want
            )
            if not matches:
                failures.append(f"bathos_commit {actual} != required {want}")

    return failures, missing_caps


__all__ = [
    "PARITY_CAPABILITIES",
    "PARITY_RING",
    "BathosIdentity",
    "check_identity_requirements",
    "get_bathos_identity",
    "parse_capability_list",
]
