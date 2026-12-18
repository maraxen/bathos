"""Stdlib-only per-session clean-room latch index.

Hooks must rediscover a latched session after ``cwd`` leaves the marked worktree.
The index lives outside the worktree so a later PreToolUse call can recover the
parity-store path without importing bathos.parity.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def latch_index_dir() -> Path:
    """Directory holding ``<session_id>.json`` latch index records."""
    override = os.environ.get("BTH_CLEANROOM_LATCH_INDEX_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state).expanduser() / "bathos" / "cleanroom_latches"
    home = os.environ.get("HOME", "").strip()
    bth_home = Path(home).expanduser() if home else Path.home()
    return bth_home / ".bth" / "cleanroom_latches"


def safe_session_id(session_id: str) -> str | None:
    sid = str(session_id or "").strip()
    if not sid or ".." in sid or _SESSION_ID_RE.match(sid) is None:
        return None
    return sid


def latch_index_path(session_id: str) -> Path | None:
    sid = safe_session_id(session_id)
    if sid is None:
        return None
    return latch_index_dir() / f"{sid}.json"


def write_latch_index(
    session_id: str,
    parity_store: str | os.PathLike[str],
    *,
    worktree: str = "",
) -> None:
    """Record *session_id* -> resolved parity store for later hook rediscovery."""
    path = latch_index_path(session_id)
    if path is None:
        return
    try:
        store = Path(parity_store).expanduser().resolve()
    except OSError:
        store = Path(parity_store).expanduser()
    payload = {
        "session_id": safe_session_id(session_id),
        "parity_store": str(store),
        "worktree": worktree,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def read_latch_index(session_id: str) -> dict[str, Any] | None:
    path = latch_index_path(session_id)
    if path is None:
        return None
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def store_latch_file(store: Path, session_id: str) -> Path | None:
    sid = safe_session_id(session_id)
    if sid is None:
        return None
    return store / "cleanroom" / "latches" / f"{sid}.json"


def indexed_store_for_session(session_id: str) -> Path | None:
    """Return the recorded store if the session latch file is still present."""
    record = read_latch_index(session_id)
    if record is None:
        return None
    raw = record.get("parity_store")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        store = Path(raw).expanduser()
        latch = store_latch_file(store, session_id)
        if latch is not None and latch.is_file():
            return store
    except OSError:
        return None
    return None


def any_live_latch_index() -> bool:
    """True when any indexed session still has a latch file in its recorded store."""
    directory = latch_index_dir()
    try:
        if not directory.is_dir():
            return False
        entries = list(directory.glob("*.json"))
    except OSError:
        return False
    for path in entries:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        sid = str(data.get("session_id") or path.stem)
        if indexed_store_for_session(sid) is not None:
            return True
    return False
