"""
Bathos telemetry substrate — structured JSONL event logging.

Module provides a zero-dependency structured logging system for audit trails
across all bathos surfaces (runner, mcp, sync, catalog, sidecar, prereg, etc.).

**Fork safety note:** This module forbids multiprocessing with the `fork` start
method. Use `forkserver` or `spawn` only.

Key design decisions:
- D1: stdlib logging + QueueHandler → QueueListener → RotatingFileHandler (zero-dep)
- D4: Contextvars snapshotted in producer thread via QueueHandler.prepare() (F2 fix)
- D6: Per-process file naming (events.<hostname>.<pid>.jsonl) for SLURM-array safety
- D7: JSONL format for grep/jq/duckdb friendliness

Public API:
  init_telemetry(level=None, log_dir=None) -> None
  get_logger(name: str) -> logging.Logger
  event(name: str, **fields) -> None
  span(name: str, **fields) -> ContextManager

Contextvars (set by callers):
  run_uuid_var — set by runner.py at bth run start
  run_advisories_var — set by mcp.py's `run` tool to collect runner advisories
  mcp_request_id_var — set by mcp.py per tool invocation
  task_id_var — read from $BTH_TASK_ID at init_telemetry()
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import hashlib
import json
import logging
import os
import queue
import re
import socket
import sys
import time
import traceback
import uuid
from datetime import UTC, datetime
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from pathlib import Path
from typing import Any

# ─────────────────────────────────────────────────────────────────────────────
# Contextvars — set by callers (runner.py, mcp.py, cli.py)
# ─────────────────────────────────────────────────────────────────────────────

run_uuid_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "bathos.run_uuid", default=None
)
# Advisories a run raised (aggregate_uncovered, breakdown_incomplete, ...), collected for an
# in-process caller that cannot see runner stderr (the MCP `run` tool). None = nobody collecting.
run_advisories_var: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar(
    "bathos.run_advisories", default=None
)
mcp_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "bathos.mcp_request_id", default=None
)
task_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "bathos.task_id", default=None
)

# ─────────────────────────────────────────────────────────────────────────────
# Module state
# ─────────────────────────────────────────────────────────────────────────────

_INITIALIZED = False
_queue: queue.Queue | None = None  # unbounded; created at init_telemetry
_listener: QueueListener | None = None
_handlers: dict[str, logging.Handler] = {}  # track handlers to avoid duplication
_lazy_init_warning_shown = False

# Default log directory — can be overridden
_DEFAULT_LOG_DIR: Path | None = None


# ─────────────────────────────────────────────────────────────────────────────
# JsonFormatter — serialize LogRecord to JSON
# ─────────────────────────────────────────────────────────────────────────────


class JsonFormatter(logging.Formatter):
    """Formats LogRecord as JSON line.

    Reads envelope fields + captured contextvars + per-event fields from record.__dict__.
    Omits null contextvar values (no 'null' noise).
    """

    def format(self, record: logging.LogRecord) -> str:
        """Convert LogRecord to JSON line."""
        # Envelope: required on every record
        envelope = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="microseconds"),
            "level": record.levelname.lower(),
            "pid": record.process,
            "tid": record.thread,
            "host": socket.gethostname(),
            "surface": _extract_surface(record.name),
            "event": record.name,
            "msg": record.getMessage(),
        }

        # Contextvar fields (from prepare() snapshots) — omit if None
        for var_name in ("run_uuid", "mcp_request_id", "task_id"):
            val = getattr(record, var_name, None)
            if val is not None:
                envelope[var_name] = val

        # Per-event fields (extra kwargs passed to event/span)
        for key in record.__dict__:
            if key not in (
                "name",
                "msg",
                "args",
                "created",
                "filename",
                "funcName",
                "levelname",
                "levelno",
                "lineno",
                "module",
                "msecs",
                "message",
                "pathname",
                "process",
                "processName",
                "relativeCreated",
                "thread",
                "threadName",
                "exc_info",
                "exc_text",
                "stack_info",
                "getMessage",
                "run_uuid",
                "mcp_request_id",
                "task_id",
            ):
                value = getattr(record, key)
                # Rename campaign_name to name for telemetry schema compatibility
                # (needed because logging.LogRecord reserves 'name' for logger name)
                if key == "campaign_name":
                    envelope["name"] = value
                else:
                    envelope[key] = value

        # Serialize with fallback for non-serializable values
        try:
            return json.dumps(envelope, default=str)
        except (TypeError, ValueError):
            # If str() fallback fails, emit a warning and retry
            try:
                result = json.dumps(envelope, default=repr)
                # Emit warning about serialization fallback to stderr (not via event() to avoid recursion)
                print(
                    f"telemetry: serialise_error for field in event {getattr(record, 'event', '?')}",
                    file=sys.stderr,
                )
                return result
            except Exception as e:
                # Last resort: encode as string representation
                return json.dumps({**envelope, "error": f"JSON encode failed: {e}"}, default=str)


def _extract_surface(logger_name: str) -> str:
    """Extract surface prefix (part before first dot in event name)."""
    # For log records, the logger name is the event name
    if "." in logger_name:
        return logger_name.split(".", 1)[0]
    return "unknown"


# ─────────────────────────────────────────────────────────────────────────────
# Custom QueueHandler with contextvar snapshot
# ─────────────────────────────────────────────────────────────────────────────


class ContextVarCaptureQueueHandler(QueueHandler):
    """QueueHandler that snapshots contextvars before enqueuing.

    This is the F2 fix: capture contextvar values on the PRODUCER thread
    before the record is enqueued, then read from record.__dict__ on the
    LISTENER thread (which has a different context).
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        """Snapshot contextvars onto record before enqueuing."""
        record = super().prepare(record)
        # Capture contextvar values on producer thread
        record.run_uuid = run_uuid_var.get(None)
        record.mcp_request_id = mcp_request_id_var.get(None)
        record.task_id = task_id_var.get(None)
        return record


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────


def init_telemetry(
    level: str | int | None = None,
    log_dir: str | Path | None = None,
    max_bytes: int = 10485760,
    backup_count: int = 5,
) -> None:
    """Initialize telemetry pipeline (idempotent).

    Args:
        level: logging level (e.g., 'DEBUG', 'INFO', logging.DEBUG). Defaults to INFO.
        log_dir: directory for JSONL files. Defaults to ~/.bth/catalog/logs/ (or $BTH_LOG_DIR).
        max_bytes: max bytes per JSONL file before rotation (default 10 MB).
        backup_count: number of backup files to keep (default 5).
    """
    global _INITIALIZED, _listener, _queue, _handlers, _lazy_init_warning_shown

    if _INITIALIZED:
        return

    if log_dir is not None:
        explicit_dir = Path(log_dir).expanduser()
        if _is_forbidden_runlog_path(explicit_dir):
            raise ValueError(
                f"Refusing to initialize telemetry inside runlog directory '{explicit_dir}' "
                "(.bth/log/ or .bth/log-mirror/), violating Hard Invariant B3-3."
            )

    from bathos.telemetry_bridge import init_via_cisternal

    if init_via_cisternal(
        level=level,
        log_dir=log_dir,
        max_bytes=max_bytes,
        backup_count=backup_count,
    ):
        return

    # Initialize queue and handler tracking.
    _queue = queue.Queue(-1)  # unbounded
    _handlers.clear()

    # Resolve log_dir
    if log_dir is None:
        log_dir = _get_default_log_dir()
    log_dir = Path(log_dir).expanduser()

    # Ensure log_dir exists
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Fall back to temp dir if not writable
        import tempfile

        log_dir = Path(tempfile.gettempdir()) / "bathos_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        # Warn once to stderr (not stdout — FastMCP uses stdout)
        if not _lazy_init_warning_shown:
            print(
                f"WARNING: BTH_LOG_DIR not writable, using {log_dir}",
                file=sys.stderr,
            )
            _lazy_init_warning_shown = True

    # Resolve level
    if level is None:
        level_str = os.environ.get("BTH_LOG_LEVEL", "INFO").upper()
        level = getattr(logging, level_str, logging.INFO)
    elif isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)

    # Create QueueHandler + QueueListener
    queue_handler = ContextVarCaptureQueueHandler(_queue)

    # File handler targeting events.<hostname>.<pid>.jsonl
    hostname = socket.gethostname()
    pid = os.getpid()
    log_file = log_dir / f"events.{hostname}.{pid}.jsonl"

    file_handler = RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backup_count)
    file_handler.setFormatter(JsonFormatter())

    # Listener thread (daemon)
    listener = QueueListener(_queue, file_handler, respect_handler_level=False)
    listener.start()

    # Register cleanup
    atexit.register(_shutdown)

    # Store for later shutdown
    _listener = listener
    _handlers["queue"] = queue_handler
    _handlers["file"] = file_handler

    # Attach queue handler to root logger to catch all logs
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(queue_handler)

    # Initialize task_id_var from environment
    task_id = os.environ.get("BTH_TASK_ID")
    if task_id:
        task_id_var.set(task_id)

    _INITIALIZED = True


def get_logger(name: str) -> logging.Logger:
    """Return a logger named 'bathos.<name>' with propagate=False.

    Args:
        name: e.g., 'runner', 'mcp', 'sync'.

    Returns:
        logging.Logger configured to use the telemetry pipeline.
    """
    logger = logging.getLogger(f"bathos.{name}")
    logger.propagate = False
    # Set level to match root logger
    logger.setLevel(logging.DEBUG)

    # If telemetry is initialized, ensure the QueueHandler is on this logger
    if _INITIALIZED and _queue is not None:
        # Check if it already has a QueueHandler
        has_queue_handler = any(
            isinstance(h, ContextVarCaptureQueueHandler) for h in logger.handlers
        )
        if not has_queue_handler:
            queue_handler = ContextVarCaptureQueueHandler(_queue)
            logger.addHandler(queue_handler)

    return logger


def _wait_for_queue_drain(timeout_s: float = 2.0) -> None:
    """Wait for all queued events to be processed (helper for testing)."""
    if _queue is None or not _INITIALIZED:
        return

    start = time.monotonic()
    while not _queue.empty():
        if time.monotonic() - start > timeout_s:
            break
        time.sleep(0.01)


def event(event_name: str, **fields) -> None:
    """Emit a structured event with optional fields.

    If telemetry not yet initialized, lazy-inits with defaults and warns once to stderr.

    Args:
        event_name: event name (e.g., 'run.start', 'catalog.write'). Becomes the LogRecord name.
        **fields: arbitrary key-value pairs to include in the JSONL record.
    """
    from bathos.telemetry_bridge import emit_via_cisternal

    if emit_via_cisternal(event_name, **fields):
        return

    global _lazy_init_warning_shown

    if not _INITIALIZED:
        # Lazy init with defaults
        if not _lazy_init_warning_shown:
            print(
                "WARNING: event() called before init_telemetry(); lazy-initializing with defaults",
                file=sys.stderr,
            )
            _lazy_init_warning_shown = True
        init_telemetry()

    # Use the event_name directly as the logger name (event name)
    # Logger will propagate to root which has the QueueHandler
    logger = logging.getLogger(event_name)
    # Log with extra fields (empty message)
    logger.info("", extra=fields)


@contextlib.contextmanager
def span(name: str, **fields):
    """Context manager for structured timing spans.

    On enter: emits '<name>.start' with span_id and given fields.
    On normal exit: emits '<name>.end' with span_id, duration_ms, ok=true.
    On exception: emits '<name>.end' with ok=false, exc_type, exc_msg, traceback, then re-raises.

    Args:
        name: span name (e.g., 'run.execute', 'catalog.compact').
        **fields: arbitrary context fields to include in start/end records.

    Yields:
        None.

    Raises:
        Re-raises any exception caught during the span.
    """
    from bathos.telemetry_bridge import span_via_cisternal

    cisternal_span = span_via_cisternal(name, **fields)
    if cisternal_span is not None:
        return cisternal_span

    span_id = uuid.uuid4().hex
    t0 = time.monotonic_ns()

    event(f"{name}.start", span_id=span_id, **fields)

    try:
        yield
        duration_ms = (time.monotonic_ns() - t0) / 1e6
        event(f"{name}.end", span_id=span_id, duration_ms=duration_ms, ok=True)
    except Exception as exc:
        duration_ms = (time.monotonic_ns() - t0) / 1e6
        event(
            f"{name}.end",
            span_id=span_id,
            duration_ms=duration_ms,
            ok=False,
            exc_type=type(exc).__name__,
            exc_msg=str(exc),
            traceback=traceback.format_exc()[:8192],
        )
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Shutdown / drain
# ─────────────────────────────────────────────────────────────────────────────


def _shutdown() -> None:
    """Drain queue with timeout and stop listener cleanly.

    Called automatically by atexit. Safe to call multiple times.
    """
    global _INITIALIZED, _listener

    if _listener is None:
        return

    try:
        # Wait for queue to drain before stopping listener
        _wait_for_queue_drain(2.0)
        # Stop the listener (this will process remaining items in queue and stop)
        _listener.stop()
    except Exception as e:
        # If listener died, write emergency record to stderr
        print(f"ERROR: telemetry listener shutdown failed: {e}", file=sys.stderr)
    finally:
        _INITIALIZED = False
        _listener = None


_LOG_FILENAME_RE = re.compile(r"^events\.(.+)\.(\d+)\.jsonl(?:\.\d+)?$")


def _parse_telemetry_filename(filename: str) -> tuple[str, int | None]:
    """Extract (hostname, pid) from telemetry filename like events.<host>.<pid>.jsonl[.N].

    Supports dotted FQDN hostnames (e.g. node01.cluster.mit.edu) and backup suffixes.
    Returns (host, pid) where pid is int or None if not parseable.
    """
    m = _LOG_FILENAME_RE.match(filename)
    if m:
        return m.group(1), int(m.group(2))
    parts = filename.split(".")
    if len(parts) >= 4 and parts[-1] == "jsonl":
        try:
            return ".".join(parts[1:-2]) or socket.gethostname(), int(parts[-2])
        except ValueError:
            pass
    elif len(parts) >= 5 and parts[-2] == "jsonl":
        try:
            return ".".join(parts[1:-3]) or socket.gethostname(), int(parts[-3])
        except ValueError:
            pass
    return socket.gethostname(), None


def _safe_fallback_log_dir() -> Path:
    """Return a diagnostic telemetry directory guaranteed outside run-log dirs."""
    if cat_env := os.environ.get("BTH_CATALOG_DIR"):
        cand = Path(cat_env).expanduser() / "logs"
        if not _is_forbidden_runlog_path(cand):
            return cand

    from bathos.config import default_catalog_dir

    cand = default_catalog_dir() / "logs"
    if not _is_forbidden_runlog_path(cand):
        return cand

    import tempfile

    return Path(tempfile.gettempdir()) / "bathos_logs"


def _get_default_log_dir() -> Path:
    """Resolve default log directory.

    Order: _DEFAULT_LOG_DIR (for tests) → BTH_LOG_DIR env var → BTH_CATALOG_DIR / logs → default_catalog_dir() / logs.
    Never resolves inside a project run log (.bth/log/) or log-mirror (.bth/log-mirror/).
    """
    global _lazy_init_warning_shown

    # Check module variable (for test monkeypatch)
    if _DEFAULT_LOG_DIR is not None:
        if _is_forbidden_runlog_path(_DEFAULT_LOG_DIR):
            raise ValueError(
                f"Refusing to initialize telemetry inside runlog directory '{_DEFAULT_LOG_DIR}' "
                "(.bth/log/ or .bth/log-mirror/), violating Hard Invariant B3-3."
            )
        return _DEFAULT_LOG_DIR

    if env_dir := os.environ.get("BTH_LOG_DIR"):
        env_path = Path(env_dir).expanduser()
        if _is_forbidden_runlog_path(env_path):
            fallback = _safe_fallback_log_dir()
            if not _lazy_init_warning_shown:
                print(
                    f"WARNING: BTH_LOG_DIR ({env_path}) points inside a runlog directory "
                    f"(.bth/log/ or .bth/log-mirror/); isolating telemetry to {fallback}",
                    file=sys.stderr,
                )
                _lazy_init_warning_shown = True
            return fallback
        return env_path

    return _safe_fallback_log_dir()


def _is_forbidden_runlog_path(path: Path | str) -> bool:
    """Return True if path is within a project run log (.bth/log/) or log-mirror."""
    parts = Path(path).expanduser().resolve().parts
    for i in range(len(parts) - 1):
        if parts[i] == ".bth" and parts[i + 1] in ("log", "log-mirror"):
            return True
    return False


def telemetry_rotate(
    catalog_dir: Path | str | None = None,
    max_size_mb: int = 10,
    max_age_days: int = 30,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rotate diagnostic telemetry log files in ~/.bth/catalog/logs/ into compressed .jsonl.zst archives.

    Never touches project run logs (<main_root>/.bth/log/*.jsonl), strictly enforced via Hard Invariant B3-3.
    """
    import duckdb
    import zstandard

    # Resolve catalog_dir and log_dir
    if not catalog_dir:
        if cat_env := os.environ.get("BTH_CATALOG_DIR"):
            catalog_dir = Path(cat_env)
        elif _DEFAULT_LOG_DIR is None and not os.environ.get("BTH_LOG_DIR"):
            from bathos.config import default_catalog_dir

            catalog_dir = default_catalog_dir()

    if catalog_dir:
        c_path = Path(catalog_dir).resolve()
        if c_path.name == "logs":
            log_dir = c_path
            cat_dir = c_path.parent
        else:
            log_dir = c_path / "logs"
            cat_dir = c_path
    else:
        log_dir = _get_default_log_dir().resolve()
        cat_dir = log_dir.parent

    # Hard Invariant B3-3 check on directories
    if _is_forbidden_runlog_path(log_dir) or _is_forbidden_runlog_path(cat_dir):
        raise ValueError(
            f"Refusing to rotate telemetry: target path '{log_dir}' is inside project runlog "
            "directory (.bth/log/ or .bth/log-mirror/), violating Hard Invariant B3-3."
        )

    if not log_dir.is_dir():
        return {
            "ok": True,
            "dry_run": dry_run,
            "rotated_count": 0,
            "compressed_bytes": 0,
            "archives": [],
        }

    now_ts = time.time()
    candidates: list[Path] = []

    # Find candidate files matching events.*.jsonl*
    for p in sorted(log_dir.glob("events.*.jsonl*")):
        if not p.is_file():
            continue
        if "archive" in p.parts:
            continue
        if _is_forbidden_runlog_path(p):
            raise ValueError(
                f"Refusing to rotate telemetry: candidate file '{p}' is inside project runlog, "
                "violating Hard Invariant B3-3."
            )

        # Check if the process that created this file is still running.
        # Only check local process table if log was created on this host.
        host, pid = _parse_telemetry_filename(p.name)
        if pid is not None and host == socket.gethostname():
            try:
                os.kill(pid, 0)
                continue
            except ProcessLookupError:
                pass
            except PermissionError:
                continue

        try:
            st = p.stat()
        except OSError:
            continue

        size_mb = st.st_size / (1024 * 1024)
        age_d = max(0.0, (now_ts - st.st_mtime) / 86400.0)

        if size_mb >= max_size_mb or age_d >= max_age_days:
            candidates.append(p)

    if dry_run or not candidates:
        return {
            "ok": True,
            "dry_run": dry_run,
            "rotated_count": len(candidates),
            "compressed_bytes": sum(c.stat().st_size for c in candidates if c.is_file()),
            "archives": [str(c) for c in candidates],
        }

    cctx = zstandard.ZstdCompressor(level=19)
    archive_year = datetime.now(UTC).strftime("%Y")
    archive_dir = log_dir / "archive" / archive_year
    archive_dir.mkdir(parents=True, exist_ok=True)

    rotated_archives: list[str] = []
    total_compressed = 0

    db_path = cat_dir / "validity_cache.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    with duckdb.connect(str(db_path)) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS telemetry_index (
                archive_path TEXT PRIMARY KEY,
                start_time TEXT,
                end_time TEXT,
                event_count BIGINT,
                sha256 TEXT,
                rotated_at TEXT
            );
        """)

        for file_path in candidates:
            host, pid = _parse_telemetry_filename(file_path.name)
            pid_str = str(pid) if pid is not None else "0"
            ts_str = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            archive_filename = f"events_{host}_{pid_str}_{ts_str}.jsonl.zst"
            target_path = archive_dir / archive_filename

            counter = 1
            while target_path.exists():
                archive_filename = f"events_{host}_{pid_str}_{ts_str}_{counter}.jsonl.zst"
                target_path = archive_dir / archive_filename
                counter += 1

            tmp_path = archive_dir / f".{archive_filename}.tmp"
            event_count = 0
            start_time = None
            end_time = None

            try:
                with (
                    open(file_path, "rb") as fin,
                    open(tmp_path, "wb") as fout,
                    cctx.stream_writer(fout) as compressor,
                ):
                    for line in fin:
                            event_count += 1
                            compressor.write(line)
                            if start_time is None:
                                with contextlib.suppress(Exception):
                                    start_time = json.loads(line.decode("utf-8")).get("ts")
                            with contextlib.suppress(Exception):
                                end_time = json.loads(line.decode("utf-8")).get("ts")

                tmp_path.rename(target_path)

                hasher = hashlib.sha256()
                with open(target_path, "rb") as tf:
                    while chunk := tf.read(65536):
                        hasher.update(chunk)
                archive_sha = hasher.hexdigest()

                con.execute(
                    "INSERT OR REPLACE INTO telemetry_index "
                    "(archive_path, start_time, end_time, event_count, sha256, rotated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [
                        str(target_path),
                        start_time,
                        end_time,
                        event_count,
                        archive_sha,
                        datetime.now(UTC).isoformat(),
                    ],
                )

                total_compressed += target_path.stat().st_size
                rotated_archives.append(str(target_path))
                file_path.unlink()
            except Exception:
                if tmp_path.exists():
                    tmp_path.unlink()
                raise

    return {
        "ok": True,
        "dry_run": False,
        "rotated_count": len(rotated_archives),
        "compressed_bytes": total_compressed,
        "archives": rotated_archives,
    }


rotate_telemetry_logs = telemetry_rotate

