"""PreToolUse fast-path for clean-room policy enforcement.

Stdlib-only at import time. Unmarked sessions with no active latch exit immediately.
When a `.bathos-cleanroom.toml` marker or session latch is present, policy evaluation
runs and internal errors fail closed with a PreToolUse deny.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

from bathos.hooks.latch_index import (
    any_live_latch_index,
    indexed_store_for_session,
    safe_session_id,
    store_latch_file,
    write_latch_index,
)

MARKER_NAME = ".bathos-cleanroom.toml"
_SESSION_ID_JSON_RE = re.compile(r'"session_id"\s*:\s*"([^"]*)"')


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


def _store_candidates(cwd: Path, marker: Path | None) -> list[Path]:
    stores: list[Path] = []
    env = os.environ.get("BTH_PARITY_STORE", "").strip()
    if env and env.lower() != "none":
        stores.append(_resolve_store_path(env, base_dir=cwd))
    if marker is not None:
        marker_store = _marker_parity_store(marker)
        if marker_store is not None:
            stores.append(marker_store)
    pyproject = None
    try:
        search_from = cwd.resolve()
    except OSError:
        search_from = cwd
    for directory in (search_from, *search_from.parents):
        cand = directory / "pyproject.toml"
        if cand.is_file():
            pyproject = cand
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
                stores.append(_resolve_store_path(store.strip(), base_dir=pyproject.parent))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    cfg = xdg / "bathos" / "config.toml"
    if cfg.is_file():
        try:
            data = tomllib.loads(cfg.read_text(encoding="utf-8"))
            store = data.get("parity", {}).get("store") if isinstance(data, dict) else None
            if isinstance(store, str) and store.strip() and store.strip().lower() != "none":
                stores.append(_resolve_store_path(store.strip(), base_dir=cfg.parent))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError):
            pass
    return stores


def _search_cwd(payload_cwd: str | os.PathLike[str] | None) -> Path:
    if payload_cwd:
        candidate = Path(str(payload_cwd))
        if candidate.is_dir():
            return candidate
    return Path.cwd()


def latch_is_active(session_id: str, cwd: Path, marker: Path | None) -> bool:
    sid = safe_session_id(session_id)
    if sid is None:
        return False
    if indexed_store_for_session(sid) is not None:
        return True
    for store in _store_candidates(cwd, marker):
        latch = store_latch_file(store, sid)
        try:
            if latch is not None and latch.is_file():
                return True
        except OSError:
            continue
    return False


def resolved_latch_store(session_id: str, cwd: Path, marker: Path | None) -> Path | None:
    sid = safe_session_id(session_id)
    if sid is None:
        if marker is not None:
            return _marker_parity_store(marker)
        return None
    indexed = indexed_store_for_session(sid)
    if indexed is not None:
        return indexed
    for store in _store_candidates(cwd, marker):
        latch = store_latch_file(store, sid)
        try:
            if latch is not None and latch.is_file():
                return store
        except OSError:
            continue
    if marker is not None:
        return _marker_parity_store(marker)
    return None


def is_cleanroom_active(payload: dict[str, Any]) -> bool:
    cwd_raw = payload.get("cwd") or os.getcwd()
    cwd = Path(str(cwd_raw))
    marker = find_marker(cwd if cwd.exists() else os.getcwd())
    session_id = str(payload.get("session_id") or "")
    search_cwd = _search_cwd(cwd_raw)
    return marker is not None or latch_is_active(session_id, search_cwd, marker)


def _payload_session_id(payload: Any, raw: str = "") -> str:
    if isinstance(payload, dict):
        return str(payload.get("session_id") or "")
    match = _SESSION_ID_JSON_RE.search(raw or "")
    return match.group(1) if match else ""


def cleanroom_in_play(payload: Any = None, *, raw: str = "") -> bool:
    """True when a marker or latched session means the hook must fail closed."""
    cwd_candidates: list[str | os.PathLike[str] | None] = [os.getcwd()]
    if isinstance(payload, dict) and payload.get("cwd"):
        cwd_candidates.append(payload.get("cwd"))
    for start in cwd_candidates:
        if find_marker(start) is not None:
            return True
    session_id = _payload_session_id(payload, raw)
    search = Path.cwd()
    if isinstance(payload, dict):
        search = _search_cwd(payload.get("cwd"))
        marker = find_marker(search)
        if latch_is_active(session_id, search, marker):
            return True
    elif session_id and latch_is_active(session_id, search, find_marker(search)):
        return True
    return any_live_latch_index()


def _maintain_latch_index(payload: dict[str, Any], store: Path | None) -> None:
    session_id = str(payload.get("session_id") or "")
    if store is None or safe_session_id(session_id) is None:
        return
    cwd = _search_cwd(payload.get("cwd"))
    marker = find_marker(payload.get("cwd") or cwd)
    worktree = str(marker.parent) if marker is not None else ""
    write_latch_index(session_id, store, worktree=worktree)


def _evaluate_active(payload: dict[str, Any]) -> dict[str, Any] | None:
    from bathos.parity.cleanroom_policy import evaluate_cleanroom_hook
    from bathos.parity.store import ParityStore

    cwd = _search_cwd(payload.get("cwd"))
    marker = find_marker(
        payload.get("cwd") if Path(str(payload.get("cwd") or "")).exists() else cwd
    )
    store_path = resolved_latch_store(str(payload.get("session_id") or ""), cwd, marker)
    store = ParityStore(store_path) if store_path is not None else None
    result = evaluate_cleanroom_hook(payload, store=store, surface="claude_code")
    if result.active:
        recorded = store_path
        if recorded is None and result.latch is not None:
            recorded = resolved_latch_store(result.latch.session_id, cwd, marker)
        _maintain_latch_index(payload, recorded)
    if result.hook_output is not None:
        return result.hook_output
    if result.active and not result.allowed:
        return _deny("Clean-room policy denied this tool call")
    return None


def run(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        if cleanroom_in_play(payload):
            return _deny("Clean-room policy hook failed closed: stdin payload is not a JSON object")
        return None
    try:
        active = is_cleanroom_active(payload)
    except Exception as exc:  # noqa: BLE001
        if cleanroom_in_play(payload):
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
        sys.stderr.write(f"bth-cleanroom-hook: invalid JSON: {exc}\n")
        if cleanroom_in_play(raw=raw):
            sys.stdout.write(
                json.dumps(_deny("Clean-room policy hook failed closed: invalid JSON payload"))
                + "\n"
            )
        return
    try:
        out = run(payload)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"bth-cleanroom-hook: internal error: {type(exc).__name__}: {exc}\n")
        if cleanroom_in_play(payload, raw=raw):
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
