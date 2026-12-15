"""Telemetry cutover bridge — legacy bathos JSONL vs cisternal pipeline (M6)."""

from __future__ import annotations

import os
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any


def cisternal_cutover_enabled() -> bool:
    """True when cisternal's layered telemetry setting enables bathos spans."""
    from cisternal.telemetry_setting import TelemetrySettingError, telemetry_setting

    from bathos.telemetry_registration import REGISTRATION

    try:
        return telemetry_setting("bathos", "spans", registration=REGISTRATION).enabled
    except TelemetrySettingError:
        return False


def init_server_telemetry(
    level: str | int | None = None,
    log_dir: str | Path | None = None,
    max_bytes: int = 10_485_760,
    backup_count: int = 5,
) -> None:
    """Initialize telemetry for MCP/CLI startup (delegates to bathos.telemetry)."""
    from bathos.telemetry import init_telemetry

    init_telemetry(
        level=level,
        log_dir=log_dir,
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def init_via_cisternal(
    level: str | int | None = None,
    log_dir: str | Path | None = None,
    max_bytes: int = 10_485_760,
    backup_count: int = 5,
) -> bool:
    """Initialize cisternal pipeline when cutover flag is set.

    ``level`` (else ``BTH_LOG_LEVEL``) is forwarded to ``cisternal.init(level=)``
    (cisternal >= 0.1.1a11), which drops ``emit_event`` records below it. With
    neither set, cisternal's own default applies (``CISTERNAL_LOG_LEVEL``, else
    no filtering). Unlike the legacy path there is no implicit INFO floor.
    """
    if not cisternal_cutover_enabled():
        return False

    if level is None:
        level = os.environ.get("BTH_LOG_LEVEL") or None

    import cisternal
    from cisternal.shadow.resolution import LogDirOffError, resolve_log_dir

    from bathos.telemetry import (
        _DEFAULT_LOG_DIR,
        _get_default_log_dir,
        _is_forbidden_runlog_path,
        _safe_fallback_log_dir,
        task_id_var,
    )

    if log_dir is not None:
        resolved = Path(log_dir).expanduser()
        if _is_forbidden_runlog_path(resolved):
            raise ValueError(
                f"Refusing to initialize cisternal telemetry inside runlog directory '{resolved}' "
                "(.bth/log/ or .bth/log-mirror/), violating Hard Invariant B3-3."
            )
    elif _DEFAULT_LOG_DIR is not None:
        resolved = _get_default_log_dir()
    else:
        try:
            candidate = resolve_log_dir(consumer="bathos").path
        except LogDirOffError:
            resolved = _get_default_log_dir()
        else:
            resolved = _safe_fallback_log_dir() if _is_forbidden_runlog_path(candidate) else candidate
    cisternal.init(
        log_dir=resolved,
        max_bytes=max_bytes,
        backup_count=backup_count,
        heartbeat_interval=30.0,
        level=level,
    )

    import bathos.telemetry as tel

    tel._INITIALIZED = True

    task_id = os.environ.get("BTH_TASK_ID")
    if task_id:
        from cisternal.telemetry.context import task_id_var as cisternal_task_id_var

        task_id_var.set(task_id)
        cisternal_task_id_var.set(task_id)

    return True


def _sync_context_to_cisternal() -> None:
    """Copy bathos contextvars into cisternal before emit (best-effort)."""
    from cisternal.telemetry.context import (
        mcp_request_id_var as c_mcp_request_id_var,
    )
    from cisternal.telemetry.context import (
        run_uuid_var as c_run_uuid_var,
    )
    from cisternal.telemetry.context import (
        task_id_var as c_task_id_var,
    )

    from bathos.telemetry import mcp_request_id_var, run_uuid_var, task_id_var

    for src, dst in (
        (run_uuid_var, c_run_uuid_var),
        (mcp_request_id_var, c_mcp_request_id_var),
        (task_id_var, c_task_id_var),
    ):
        value = src.get()
        if value is not None:
            dst.set(value)


def emit_via_cisternal(event_name: str, **fields: Any) -> bool:
    """Emit through cisternal when cutover flag is set."""
    if not cisternal_cutover_enabled():
        return False

    import cisternal

    if cisternal.get_pipeline() is None:
        init_via_cisternal()

    _sync_context_to_cisternal()
    cisternal.emit_event(event_name, **fields)
    return True


def span_via_cisternal(name: str, **fields: Any) -> AbstractContextManager[None] | None:
    """Return cisternal span context manager when cutover flag is set."""
    if not cisternal_cutover_enabled():
        return None

    import cisternal

    if cisternal.get_pipeline() is None:
        init_via_cisternal()

    return cisternal.span(name, **fields)
