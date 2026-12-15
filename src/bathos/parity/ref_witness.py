"""Stdlib-only reference revision & checkout witness helpers (WP05a, A101 & A105).

This module MUST remain strictly Python standard-library only (never import ``numpy``, ``jax``, or
``torch``), because evidence-producing scripts and lightweight wrappers call it directly.

A101 verification (spec §3.3, §15):
- For a wheel release reference (``kind = "upstream_live"`` with ``package``, ``version``,
  ``artifact_sha256``), :func:`verify_wheel_release` verifies three witnesses:
  1. ``wheel_sha256`` of the wheel file matches ``artifact_sha256``;
  2. ``importlib.metadata.distribution(package)`` matches ``package`` and ``version``;
  3. the installed defining file's sha256 matches the ``sha256=`` entry in the wheel's ``RECORD``.
- For an executable release reference, :func:`verify_executable_release` resolves symlinks and
  computes the launched binary's sha256.

A105 verification (spec §15):
- ``refs/bathos/wip/`` refs do not travel on plain ``git clone``; ``git_pin.export_bundle`` and
  ``git_pin.import_bundles`` transfer them explicitly. The grader reads the stored ``pin_copy``
  in the parity store and never resolves ``refs/bathos/wip/`` at grading time.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

_CHUNK_BYTES = 1024 * 1024
_COMMIT_40_RE = re.compile(r"^[0-9a-f]{40}\Z")
_SIDECAR_FILENAMES = (".cisternal_provenance.json", ".myxcel_provenance.json")
_SIDECAR_PROVENANCE_SOURCES = frozenset({"cisternal-sidecar", "myxcel-sidecar"})
_KEEP_GIT_ENV_KEYS = frozenset({"GIT_TERMINAL_PROMPT"})


def _scrubbed_git_env() -> dict[str, str]:
    """Return environment without GIT_* repo/worktree override variables."""
    return {
        k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in _KEEP_GIT_ENV_KEYS
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _decode_record_sha256(hash_field: str) -> str | None:
    if not hash_field.startswith("sha256="):
        return None
    b64 = hash_field[len("sha256=") :].strip()
    if not b64:
        return None
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return None
    if len(raw) != 32:
        return None
    return raw.hex()


def _read_wheel_record(wheel_path: Path) -> dict[str, str]:
    """Return mapping of ``record_rel_path -> hex_sha256`` from ``*.dist-info/RECORD``."""
    out: dict[str, str] = {}
    with zipfile.ZipFile(wheel_path, "r") as zf:
        record_names = [n for n in zf.namelist() if n.endswith(".dist-info/RECORD")]
        if not record_names:
            return out
        raw = zf.read(record_names[0]).decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(raw))
    for row in reader:
        if not row:
            continue
        rel = row[0].replace("\\", "/")
        hash_col = row[1] if len(row) > 1 else ""
        digest = _decode_record_sha256(hash_col)
        if digest is not None:
            out[rel] = digest
    return out


def verify_wheel_release(
    wheel_path: Path | str,
    *,
    package: str,
    version: str,
    entry_file: Path | str,
) -> dict[str, Any]:
    """Collect A101 wheel-release witnesses for a live wheel reference."""
    resolved_wheel = Path(wheel_path).resolve()
    resolved_entry = Path(entry_file).resolve()

    wheel_sha256: str | None = None
    record_map: dict[str, str] = {}
    if resolved_wheel.is_file():
        try:
            wheel_sha256 = _sha256_file(resolved_wheel)
            record_map = _read_wheel_record(resolved_wheel)
        except (OSError, zipfile.BadZipFile):
            wheel_sha256 = None
            record_map = {}

    installed_name: str | None = None
    installed_version: str | None = None
    dist_matched_rel: str | None = None
    try:
        dist = importlib.metadata.distribution(package)
        raw_name = dist.metadata.get("Name")
        installed_name = str(raw_name) if raw_name is not None else dist.name
        installed_version = str(dist.version)
        if dist.files:
            for pkg_file in dist.files:
                try:
                    located = Path(str(dist.locate_file(pkg_file))).resolve()
                except OSError:
                    continue
                if located == resolved_entry:
                    dist_matched_rel = pkg_file.as_posix().replace("\\", "/")
                    break
    except importlib.metadata.PackageNotFoundError:
        pass

    entry_file_sha256: str | None = None
    if resolved_entry.is_file():
        try:
            entry_file_sha256 = _sha256_file(resolved_entry)
        except OSError:
            entry_file_sha256 = None

    entry_record_path: str | None = None
    record_entry_sha256: str | None = None
    if dist_matched_rel and dist_matched_rel in record_map:
        entry_record_path = dist_matched_rel
        record_entry_sha256 = record_map[dist_matched_rel]
    else:
        entry_posix = resolved_entry.as_posix()
        suffix_matches = [
            rel for rel in record_map if entry_posix.endswith("/" + rel) or entry_posix == rel
        ]
        if len(suffix_matches) == 1:
            entry_record_path = suffix_matches[0]
            record_entry_sha256 = record_map[entry_record_path]
        elif len(suffix_matches) > 1:
            longest = max(suffix_matches, key=len)
            entry_record_path = longest
            record_entry_sha256 = record_map[longest]

    record_match = bool(
        entry_file_sha256 is not None
        and record_entry_sha256 is not None
        and entry_file_sha256 == record_entry_sha256
    )

    return {
        "kind": "wheel",
        "wheel_sha256": wheel_sha256,
        "package": str(package),
        "version": str(version),
        "installed_name": installed_name,
        "installed_version": installed_version,
        "entry_file_sha256": entry_file_sha256,
        "record_entry_sha256": record_entry_sha256,
        "entry_record_path": entry_record_path,
        "record_match": record_match,
    }


def verify_executable_release(executable_path: Path | str) -> dict[str, Any]:
    """Collect A101 executable-release witness after resolving symlinks."""
    resolved = Path(executable_path).resolve()
    exe_sha: str | None = None
    if resolved.is_file():
        try:
            exe_sha = _sha256_file(resolved)
        except OSError:
            exe_sha = None
    return {
        "kind": "executable",
        "executable_sha256": exe_sha,
        "resolved_path": str(resolved),
    }


def _verify_checkout_fallback(repo: Path) -> dict[str, Any]:
    """Fall back to direct cisternal tree-manifest verification when git rev-parse fails (#3952)."""
    if not repo.is_dir():
        return {"commit": None, "dirty": None, "status": "failed:not_a_repo"}
    if os.path.lexists(repo / ".git"):
        return {"commit": None, "dirty": None, "status": "failed:corrupt_git_checkout"}

    sidecar_path = next((repo / fn for fn in _SIDECAR_FILENAMES if (repo / fn).is_file()), None)
    if sidecar_path is None:
        return {"commit": None, "dirty": None, "status": "failed:not_a_repo"}

    try:
        sidecar_raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {"commit": None, "dirty": None, "status": "failed:invalid_sidecar"}
    if not isinstance(sidecar_raw, dict):
        return {"commit": None, "dirty": None, "status": "failed:invalid_sidecar"}

    raw_root = sidecar_raw.get("provenance_root")
    if not isinstance(raw_root, str) or not raw_root.strip():
        return {"commit": None, "dirty": None, "status": "failed:unverified_root"}
    try:
        if Path(raw_root).resolve() != repo.resolve():
            return {"commit": None, "dirty": None, "status": "failed:provenance_root_mismatch"}
    except OSError:
        return {"commit": None, "dirty": None, "status": "failed:unverified_root"}

    try:
        import cisternal.provenance as _cis_prov

        state = _cis_prov.capture_git_state(repo)
    except Exception as exc:
        return {"commit": None, "dirty": None, "status": f"failed:{type(exc).__name__}"}

    source = str(getattr(state, "provenance_source", "") or "")
    if source not in _SIDECAR_PROVENANCE_SOURCES:
        reason = f"disallowed_source:{source}" if source else "disallowed_source"
        return {"commit": None, "dirty": None, "status": f"failed:{reason}"}

    verification = getattr(state, "verification", None)
    if getattr(state, "code_verified", None) is not True or not getattr(
        verification, "verified", False
    ):
        return {"commit": None, "dirty": None, "status": f"failed:unverified:{source}"}

    commit = str(getattr(state, "hash", "") or "").strip().lower()
    if not _COMMIT_40_RE.fullmatch(commit):
        return {"commit": None, "dirty": None, "status": "failed:invalid_head"}

    return {
        "commit": commit,
        "dirty": bool(getattr(state, "dirty", False)),
        "status": "ok",
        "provenance_source": source,
    }


def verify_checkout_commit(repo_path: Path | str, *, timeout_s: float = 10.0) -> dict[str, Any]:
    """Collect git HEAD commit and dirtiness for a reference checkout. Never raises."""
    repo = Path(repo_path)
    git_env = _scrubbed_git_env()
    try:
        head_proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=git_env,
        )
    except subprocess.TimeoutExpired:
        return {"commit": None, "dirty": None, "status": "failed:timeout"}
    except OSError as exc:
        return {"commit": None, "dirty": None, "status": f"failed:{type(exc).__name__}"}

    if head_proc.returncode != 0:
        return _verify_checkout_fallback(repo)
    commit = head_proc.stdout.strip().lower()
    if not _COMMIT_40_RE.fullmatch(commit):
        return {"commit": None, "dirty": None, "status": "failed:invalid_head"}

    try:
        st_proc = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=git_env,
        )
    except subprocess.TimeoutExpired:
        return {"commit": commit, "dirty": None, "status": "failed:status_timeout"}
    except OSError as exc:
        return {"commit": commit, "dirty": None, "status": f"failed:{type(exc).__name__}"}

    if st_proc.returncode != 0:
        return {"commit": commit, "dirty": None, "status": "failed:status_error"}

    return {
        "commit": commit,
        "dirty": bool(st_proc.stdout.strip()),
        "status": "ok",
    }
