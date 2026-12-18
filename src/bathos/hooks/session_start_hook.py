"""SessionStart fast-path hook for Claude Code.

Stdlib-only entry point (<15ms cold start) reading pre-rendered
`<main_root>/.bth/cache/session_start.json` and emitting:
{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}

Spec: 261106 §1.2 I4, §1.4.C.6, §4.5, AC-P2-07, AC-P2-15.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from bathos.hooks.latch_index import indexed_store_for_session, write_latch_index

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
_BATHOS_PIN_RE = re.compile(r"^bathos==([A-Za-z0-9_.+-]+)$")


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
    latch_cmd = [
        bth,
        "cleanroom",
        "policy",
        "latch",
        "--session-id",
        session_id,
        "--worktree",
        worktree,
    ]
    # Marker parity_store is a fallback only: pass it when env/pyproject/XDG do not override
    # at the worktree passed as `--worktree` (`marker.parent`).
    if _configured_parity_store(marker.parent) is None:
        marker_store = _marker_parity_store(marker)
        if marker_store is not None:
            latch_cmd.extend(["--parity-store", str(marker_store)])
    try:
        proc = subprocess.run(
            latch_cmd,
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
        return
    # `bth cleanroom policy latch` already writes the authoritative index. Only fill
    # a missing/unlive record so mocked-subprocess tests still get a fallback write.
    if indexed_store_for_session(session_id) is None:
        store = _resolve_marker_store(marker, marker.parent)
        if store is not None:
            write_latch_index(session_id, store, worktree=worktree)


def _resolve_store_path(raw: str, *, base_dir: Path) -> Path:
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    try:
        return expanded.resolve()
    except OSError:
        return expanded


def _marker_parity_store(marker: Path) -> Path | None:
    try:
        raw = tomllib.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    nested = raw.get("cleanroom") if isinstance(raw, dict) else None
    table = nested if isinstance(nested, dict) else raw if isinstance(raw, dict) else {}
    store = table.get("parity_store") if isinstance(table, dict) else None
    if isinstance(store, str) and store.strip():
        return _resolve_store_path(store.strip(), base_dir=marker.parent)
    return None


def _configured_parity_store(start_dir: Path) -> Path | None:
    """Resolve env -> pyproject.toml -> XDG, matching cleanroom_mcp policy_latch_payload."""
    env = os.environ.get("BTH_PARITY_STORE", "").strip()
    if env and env.lower() != "none":
        return _resolve_store_path(env, base_dir=start_dir)
    try:
        search_from = start_dir.resolve()
    except OSError:
        search_from = start_dir
    for directory in (search_from, *search_from.parents):
        cand = directory / "pyproject.toml"
        if not cand.is_file():
            continue
        try:
            data = tomllib.loads(cand.read_text(encoding="utf-8"))
            pinned = (
                data.get("tool", {}).get("bathos", {}).get("parity", {}).get("store")
                if isinstance(data, dict)
                else None
            )
            if isinstance(pinned, str) and pinned.strip() and pinned.strip().lower() != "none":
                return _resolve_store_path(pinned.strip(), base_dir=cand.parent)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
        break
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    cfg = xdg / "bathos" / "config.toml"
    if cfg.is_file():
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
            pinned = data.get("parity", {}).get("store") if isinstance(data, dict) else None
            if isinstance(pinned, str) and pinned.strip() and pinned.strip().lower() != "none":
                return _resolve_store_path(pinned.strip(), base_dir=cfg.parent)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
    return None


def _resolve_marker_store(marker: Path, start_dir: Path) -> Path | None:
    configured = _configured_parity_store(start_dir)
    if configured is not None:
        return configured
    return _marker_parity_store(marker)


def _mcp_config_paths(home: Path) -> list[Path]:
    paths = [
        home / ".gemini" / "config" / "plugins" / "bathos" / "mcp_config.json",
        home / ".claude.json",
    ]
    plugins = home / ".claude" / "plugins"
    if plugins.is_dir():
        paths.extend(sorted(plugins.rglob("mcp*.json")))
    return paths


def _pinned_bathos_versions(config_path: Path) -> list[str]:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _diag(f"could not read MCP config {config_path}: {exc}")
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return []
    pinned: list[str] = []
    for server in servers.values():
        if not isinstance(server, dict):
            continue
        args = server.get("args") or []
        if isinstance(args, list):
            for arg in args:
                match = _BATHOS_PIN_RE.match(str(arg))
                if match:
                    pinned.append(match.group(1))
        command = str(server.get("command") or "")
        match = _BATHOS_PIN_RE.match(command)
        if match:
            pinned.append(match.group(1))
    return pinned


def _warn_mcp_version_skew() -> None:
    """Light stdlib scan of exported MCP configs for a stale bathos== pin."""
    try:
        from importlib.metadata import version as pkg_version

        installed = pkg_version("bathos")
    except Exception:  # noqa: BLE001
        return
    home = Path.home()
    for path in _mcp_config_paths(home):
        try:
            if not path.is_file():
                continue
        except OSError as exc:
            _diag(f"could not read MCP config {path}: {exc}")
            continue
<<<<<<< HEAD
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
=======
        for pinned in _pinned_bathos_versions(path):
            if pinned and pinned != installed:
                _diag(
                    f"MCP version skew: {path} pins bathos=={pinned} "
                    f"but installed bathos is {installed}"
                )
>>>>>>> 60da2467 (fix(hooks,cleanroom,capability): close W1-C review findings and forward capability_probe warnings (#4153, #4204, #4180))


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
