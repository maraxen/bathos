"""PreToolUse fast-path for clean-room policy enforcement.

Stdlib-only at import time. Unmarked sessions with no active latch exit immediately.
When a `.bathos-cleanroom.toml` marker or session latch is present, policy evaluation
runs and internal errors fail closed with a PreToolUse deny.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

MARKER_NAME = ".bathos-cleanroom.toml"


class HookInternalError(Exception):
    """Clean-room hook failure while a marker or latch is active."""


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def find_marker(start: str | os.PathLike[str] | None) -> Path | None:
    """Walk parents of *start* for `.bathos-cleanroom.toml`, stopping at a `.git` root."""
    try:
        cur = Path(start).expanduser().resolve() if start else Path.cwd().resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for directory in (cur, *cur.parents):
        candidate = directory / MARKER_NAME
        if candidate.is_file():
            return candidate
        if os.path.lexists(directory / ".git"):
            return None
    return None


def _store_candidates(cwd: Path, marker: Path | None) -> list[Path]:
    stores: list[Path] = []
    env = os.environ.get("BTH_PARITY_STORE", "").strip()
    if env and env.lower() != "none":
        stores.append(Path(env).expanduser())
    if marker is not None:
        try:
            raw = tomllib.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            raw = {}
        nested = raw.get("cleanroom") if isinstance(raw, dict) else None
        table = nested if isinstance(nested, dict) else raw if isinstance(raw, dict) else {}
        store = table.get("parity_store") if isinstance(table, dict) else None
        if isinstance(store, str) and store.strip():
            stores.append(Path(store).expanduser())
    pyproject = None
    for directory in (cwd, *cwd.parents):
        cand = directory / "pyproject.toml"
        if cand.is_file():
            pyproject = cand
            break
        if os.path.lexists(directory / ".git"):
            break
    if pyproject is not None:
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            store = (
                data.get("tool", {}).get("bathos", {}).get("parity", {}).get("store")
                if isinstance(data, dict)
                else None
            )
            if isinstance(store, str) and store.strip() and store.strip().lower() != "none":
                stores.append(Path(store).expanduser())
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    cfg = xdg / "bathos" / "config.toml"
    if cfg.is_file():
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
            store = data.get("parity", {}).get("store") if isinstance(data, dict) else None
            if isinstance(store, str) and store.strip() and store.strip().lower() != "none":
                stores.append(Path(store).expanduser())
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
    return stores


def latch_is_active(session_id: str, cwd: Path, marker: Path | None) -> bool:
    sid = (session_id or "").strip()
    if not sid:
        return False
    for store in _store_candidates(cwd, marker):
        latch = store / "cleanroom" / "latches" / f"{sid}.json"
        try:
            if latch.is_file():
                return True
        except OSError:
            continue
    return False


def is_cleanroom_active(payload: dict[str, Any]) -> bool:
    cwd_raw = payload.get("cwd") or os.getcwd()
    cwd = Path(str(cwd_raw))
    marker = find_marker(cwd if cwd.exists() else os.getcwd())
    session_id = str(payload.get("session_id") or "")
    search_cwd = cwd if cwd.is_dir() else Path.cwd()
    return marker is not None or latch_is_active(session_id, search_cwd, marker)


def _evaluate_active(payload: dict[str, Any]) -> dict[str, Any] | None:
    from bathos.parity.cleanroom_policy import evaluate_cleanroom_hook

    result = evaluate_cleanroom_hook(payload, surface="claude_code")
    if result.hook_output is not None:
        return result.hook_output
    if result.active and not result.allowed:
        return _deny("Clean-room policy denied this tool call")
    return None


def run(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        cwd_marker = find_marker(os.getcwd())
        if cwd_marker is not None:
            return _deny("Clean-room policy hook failed closed: stdin payload is not a JSON object")
        return None
    try:
        active = is_cleanroom_active(payload)
    except Exception as exc:  # noqa: BLE001
        if find_marker(payload.get("cwd") or os.getcwd()) is not None:
            return _deny(f"Clean-room policy hook failed closed: {type(exc).__name__}: {exc}")
        raise
    if not active:
        return None
    try:
        return _evaluate_active(payload)
    except Exception as exc:  # noqa: BLE001 - fail closed when clean-room is active
        return _deny(f"Clean-room policy hook failed closed: {type(exc).__name__}: {exc}")


def main() -> None:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        marker = find_marker(os.getcwd())
        sys.stderr.write(f"bth-cleanroom-hook: invalid JSON: {exc}\n")
        if marker is not None:
            sys.stdout.write(
                json.dumps(_deny("Clean-room policy hook failed closed: invalid JSON payload"))
                + "\n"
            )
        return
    try:
        out = run(payload)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"bth-cleanroom-hook: internal error: {type(exc).__name__}: {exc}\n")
        if isinstance(payload, dict) and is_cleanroom_active(payload):
            sys.stdout.write(
                json.dumps(
                    _deny(f"Clean-room policy hook failed closed: {type(exc).__name__}: {exc}")
                )
                + "\n"
            )
        return
    if out is not None:
        sys.stdout.write(json.dumps(out) + "\n")


if __name__ == "__main__":
    main()
