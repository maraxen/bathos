"""SessionStart fast-path hook for Claude Code.

Stdlib-only entry point (<15ms cold start) reading pre-rendered
`<main_root>/.bth/cache/session_start.json` and emitting:
{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}

Spec: 261106 §1.2 I4, §1.4.C.6, §4.5, AC-P2-07, AC-P2-15.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Hard ceiling on what this hook injects into the session (matches the generator's default
# `byte_cap`). The cache is already packed within the cap, but a hand-edited or stale cache from
# an older generator must not be able to flood the session with step-back holds or anything else.
BYTE_CAP = 2048


def _cap_context(text: object, cap: int = BYTE_CAP) -> object:
    """Trim ``text`` to ``cap`` UTF-8 bytes on a line boundary (priority order is line order)."""
    if not isinstance(text, str) or len(text.encode("utf-8")) <= cap:
        return text
    kept: list[str] = []
    used = 0
    for line in text.split("\n"):
        size = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + size > cap:
            break
        kept.append(line)
        used += size
    return "\n".join(kept)


MARKER_NAME = ".bathos-cleanroom.toml"
_PIN_PREFIX = "bathos=="


def _diag(message: str) -> None:
    sys.stderr.write(f"bth-session-start-hook: {message}\n")


def _find_cleanroom_marker(start_dir: Path) -> Path | None:
    try:
        curr = start_dir.resolve()
    except OSError as exc:
        _diag(f"could not resolve cwd {start_dir}: {exc}")
        return None
    for directory in (curr, *curr.parents):
        cand = directory / MARKER_NAME
        if cand.is_file():
            return cand
        if os.path.lexists(directory / ".git"):
            return None
    return None


def _maybe_latch_cleanroom(payload: dict, start_dir: Path) -> None:
    marker = _find_cleanroom_marker(start_dir)
    if marker is None:
        return
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id:
        _diag(
            f"{MARKER_NAME} found at {marker} but session_id is missing; "
            "clean-room policy was not latched"
        )
        return
    bth = shutil.which("bth")
    if bth is None:
        _diag("bth is not on PATH; cannot latch clean-room session")
        return
    worktree = str(marker.parent)
    try:
        proc = subprocess.run(
            [
                bth,
                "cleanroom",
                "policy",
                "latch",
                "--session-id",
                session_id,
                "--worktree",
                worktree,
            ],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _diag(f"clean-room latch failed: {exc}")
        return
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        _diag(f"clean-room latch exited {proc.returncode}: {detail}")


def _warn_mcp_version_skew() -> None:
    """Light stdlib scan of exported MCP configs for a stale bathos== pin."""
    try:
        from importlib.metadata import version as pkg_version

        installed = pkg_version("bathos")
    except Exception:  # noqa: BLE001
        return
    home = Path.home()
    candidates = [
        home / ".gemini" / "config" / "plugins" / "bathos" / "mcp_config.json",
        home / ".claude.json",
    ]
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _diag(f"could not read MCP config {path}: {exc}")
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            continue
        bathos_cfg = servers.get("bathos")
        if not isinstance(bathos_cfg, dict):
            continue
        args = bathos_cfg.get("args") or []
        if not isinstance(args, list):
            continue
        for arg in args:
            text = str(arg)
            if text.startswith(_PIN_PREFIX):
                pinned = text[len(_PIN_PREFIX) :]
                    if pinned and pinned != installed:
                        _diag(
                            f"MCP version skew: {path} pins bathos=={pinned} "
                            f"but installed bathos is {installed}"
                        )


def _find_cache_file(start_dir: Path) -> Path | None:
    env_root = os.environ.get("BTH_WORKSPACE_ROOT")
    if env_root:
        p = Path(env_root) / ".bth" / "cache" / "session_start.json"
        if p.is_file():
            return p

    try:
        curr = start_dir.resolve()
    except OSError as exc:
        _diag(f"could not resolve cwd {start_dir}: {exc}")
        return None
    for d in [curr, *curr.parents]:
        cand = d / ".bth" / "cache" / "session_start.json"
        if cand.is_file():
            return cand
        git_file = d / ".git"
        if git_file.is_file():
            try:
                line = git_file.read_text(encoding="utf-8").strip()
                if line.startswith("gitdir:"):
                    gitdir = Path(line.split(":", 1)[1].strip())
                    if not gitdir.is_absolute():
                        gitdir = (d / gitdir).resolve()
                    commondir_file = gitdir / "commondir"
                    if commondir_file.is_file():
                        commondir = Path(commondir_file.read_text(encoding="utf-8").strip())
                        if not commondir.is_absolute():
                            commondir = (gitdir / commondir).resolve()
                        cand = commondir.parent / ".bth" / "cache" / "session_start.json"
                        if cand.is_file():
                            return cand
            except OSError as exc:
                _diag(f"could not read git worktree metadata at {git_file}: {exc}")
            except Exception as exc:  # noqa: BLE001
                _diag(f"git-root cache lookup failed at {d}: {type(exc).__name__}: {exc}")
    return None


def main() -> None:
    try:
        payload: dict = {}
        if not sys.stdin.isatty():
            try:
                raw = sys.stdin.read()
                if raw.strip():
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        payload = loaded
                    else:
                        _diag("stdin JSON is not an object")
            except json.JSONDecodeError as exc:
                _diag(f"malformed stdin JSON: {exc}")
            except OSError as exc:
                _diag(f"could not read stdin: {exc}")

        cwd_str = payload.get("cwd") if isinstance(payload, dict) else None
        try:
            start_dir = Path(cwd_str).resolve() if cwd_str else Path.cwd()
        except OSError as exc:
            _diag(f"could not resolve session cwd: {exc}")
            start_dir = Path.cwd()

        _maybe_latch_cleanroom(payload, start_dir)
        _warn_mcp_version_skew()

        cache_path = _find_cache_file(start_dir)
        if cache_path is None or not cache_path.is_file():
            sys.exit(0)

        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if "hookSpecificOutput" in data:
                hso = data["hookSpecificOutput"]
                if isinstance(hso, dict) and "additionalContext" in hso:
                    hso["additionalContext"] = _cap_context(hso["additionalContext"])
                sys.stdout.write(json.dumps(data) + "\n")
            elif "additionalContext" in data:
                sys.stdout.write(
                    json.dumps(
                        {
                            "hookSpecificOutput": {
                                "hookEventName": "SessionStart",
                                "additionalContext": _cap_context(data["additionalContext"]),
                            }
                        }
                    )
                    + "\n"
                )
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"bth-session-start-hook: {exc}\n")
        sys.exit(0)


if __name__ == "__main__":
    main()
