"""Which file a side's command or callable is, and the repository commit that file belongs to.

Only the program that parity-run starts is looked at. What that program calls is not seen.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bathos_parity_runner.adapter import ENTRY_FILE_NAME, ParsedAdapter, _cli_base_argv

_GIT_TIMEOUT_S = 10.0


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
    """The digest bathos compares repositories by: sha256 of ``host/path``, without credentials."""
    scp = re.fullmatch(r"(?:[^@/\s]+@)?([^:/\s]+\.[^:/\s]+):(?!//)(\S+)", url)
    if scp:
        host, path = scp[1], scp[2]
    else:
        try:
            parts = urlsplit(url)
            host, path = parts.hostname or "", parts.path
        except ValueError:
            return None
        if parts.scheme not in ("http", "https", "ssh", "git"):
            return None
    path = path.strip("/").removesuffix(".git").strip("/")
    if not host or not path:
        return None
    return hashlib.sha256(f"{host.lower()}/{path.lower()}".encode()).hexdigest()


def file_origin(file: Path) -> dict[str, Any] | None:
    """Commit and path of a file that git tracks, else None. An installed package is None."""
    real = file.resolve()
    if not real.is_file() or {"site-packages", "dist-packages"} & set(real.parts):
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
    return out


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
