"""Which file a side's command or callable is, its sha256, and the commit or package it is from.

Only the program that parity-run starts is looked at. What that program calls is not seen.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import posixpath
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from bathos_parity_runner.adapter import ENTRY_FILE_NAME, ParsedAdapter, _cli_base_argv

_GIT_TIMEOUT_S = 10.0
_PACKAGE_DIRS = {"site-packages", "dist-packages"}


def _git(root: Path, *args: str) -> str | None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            env=env,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _remote_sha256(url: str) -> str | None:
    """The digest bathos compares repositories by (``bathos.parity.code_origin.normalised_repo``)."""
    if url.startswith("/"):
        return _local_sha256(url)
    if "://" in url:
        try:
            parts = urlsplit(url)
            host, path = parts.hostname or "", parts.path
        except ValueError:
            return None
        if parts.scheme == "file" and host in ("", "localhost"):
            return _local_sha256(unquote(path))
        if parts.scheme not in ("http", "https", "ssh", "git"):
            return None
    else:
        scp = re.fullmatch(r"(?:[^@/:\s]+@)?([^@/:\s]{2,}):(\S+)", url)
        if not scp:
            return None
        host, path = scp[1], scp[2]
    path = path.strip("/").removesuffix(".git").strip("/")
    if not host or not path:
        return None
    return hashlib.sha256(f"{host.lower()}/{path.lower()}".encode()).hexdigest()


def _local_sha256(path: str) -> str | None:
    path = posixpath.normpath("/" + path.lstrip("/")).removesuffix("/.git").removesuffix(".git")
    return hashlib.sha256(f"file:{path}".encode()).hexdigest() if path.strip("/") else None


def _package_origin(real: Path) -> dict[str, Any] | None:
    """The installed package that holds *real*, a module or a console script, else None."""
    index = next((i for i, p in enumerate(real.parts) if p in _PACKAGE_DIRS), None)
    if index is not None:
        sites = [Path(*real.parts[: index + 1])]
        listed = "/".join(real.parts[index + 1 :])
    else:  # a console script is listed as ../../../bin/<name>
        sites = list(real.parent.parent.glob("lib/python*/site-packages"))
        listed = f"../../../{real.parent.name}/{real.name}"
    for dist in importlib.metadata.distributions(path=[str(s) for s in sites]):
        if f"\n{listed}," not in "\n" + (dist.read_text("RECORD") or ""):
            continue
        out = {"kind": "package", "name": str(dist.metadata["Name"]), "version": dist.version}
        direct = dist.read_text("direct_url.json") or ""
        if commit := re.search(r'"commit_id"\s*:\s*"([0-9a-f]{40,64})"', direct):
            out["commit"] = commit[1]
        return {**out, "path": listed.removeprefix("../../../")}
    return None


def _repository_origin(real: Path) -> dict[str, Any] | None:
    """Commit and path of a file that git tracks, else None."""
    if _PACKAGE_DIRS & set(real.parts):
        return None
    root = _git(real.parent, "rev-parse", "--show-toplevel")
    if not root or _git(real.parent, "ls-files", "--error-unmatch", "--", real.name) is None:
        return None
    commit = _git(real.parent, "rev-parse", "HEAD")
    if not commit:
        return None
    out: dict[str, Any] = {
        "kind": "repository",
        "commit": commit,
        "path": os.path.relpath(real, os.path.realpath(root)).replace(os.sep, "/"),
    }
    remote = _remote_sha256(_git(real.parent, "config", "--get", "remote.origin.url") or "")
    if remote:
        out["remote_sha256"] = remote
    if folder := _local_sha256(os.path.realpath(root)):
        out["checkout_sha256"] = folder
    return out


def file_origin(file: Path) -> dict[str, Any] | None:
    """Where *file* is from and its sha256. ``kind`` is ``unknown`` for neither commit nor package."""
    real = file.resolve()
    if not real.is_file():
        return None
    try:
        found = _repository_origin(real) or _package_origin(real) or {"kind": "unknown"}
    except Exception:  # noqa: BLE001 - broken package metadata must not fail the unit
        found = {"kind": "unknown"}
    with real.open("rb") as fh:
        return {**found, "file_sha256": hashlib.file_digest(fh, "sha256").hexdigest()}


def _cli_file(adapter: ParsedAdapter, base_dir: Path | None) -> Path | None:
    argv = _cli_base_argv(adapter.target, base_dir=base_dir)
    program = shutil.which(argv[0])
    if program is None:
        return None
    if not re.match(r"python[\d.]*$", Path(program).name):
        return Path(program)
    script = Path(argv[1]) if len(argv) > 1 else None
    return script if script is not None and script.is_absolute() and script.is_file() else None


def entry_origin(
    adapter: ParsedAdapter, *, workdir: Path, base_dir: Path | None
) -> dict[str, Any] | None:
    """Origin of the file *adapter* ran in *workdir*, or None when it cannot be told."""
    file: Path | None = None
    if adapter.kind == "cli":
        file = _cli_file(adapter, base_dir)
    elif adapter.kind == "python_callable":
        try:
            file = Path(json.loads((workdir / ENTRY_FILE_NAME).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            return None
    return file_origin(file) if file is not None else None
