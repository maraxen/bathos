"""FastMCP server for bathos experiment tracking.

Mirrors the CLI surface for agent use: query, compact/archive, check/sync/init/run,
campaigns, claims, postmortem, outputs, repair, verify, and lint.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import errno
import functools
import importlib
import io
import json
import logging
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
import warnings
from collections.abc import AsyncIterator, Mapping
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal

import cisternal
import cyclopts
from cisternal.registration.wired import wire
from fastmcp import FastMCP
from fastmcp.server.middleware.middleware import Middleware, MiddlewareContext

from bathos.anchor import find_anchors, get_anchor, register_anchor

# Import core modules
from bathos.archive import archive as archive_runs
from bathos.authoring.models import (
    AddendumPayload,
    ClaimPayload,
    EscalationPacketPayload,
    ParityDeclarationPayload,
    VerdictPayload,
)
from bathos.blast_radius import _UNBOUNDED_SCAN_LIMIT
from bathos.campaigns import (
    CAMPAIGN_MODES,
    BreakdownRefused,
    CampaignError,
    add_run_to_campaign,
    conclude_campaign,
    create_campaign,
    get_campaign,
    list_campaigns,
    review_campaign,
)
from bathos.capability import check_capability_requirements, probe_capabilities
from bathos.catalog import init_catalog
from bathos.checker import check_runs
from bathos.cli_common import (
    normalise_output_paths,
    normalise_tags,
    require_project_slug,
)
from bathos.compact import compact as compact_catalog
from bathos.config import default_catalog_dir, find_project_config, load_project_config
from bathos.errors import (
    RESOLUTION_HINTS,
    AmbiguousWorkspaceRootError,
    BathosError,
    BathosErrorCode,
    FindingReopenReasonRequiredError,
    MissingConfigError,
)
from bathos.export import ExportError
from bathos.figure_registry import FigureEntrySchemaError, register_figure_entry
from bathos.index import connect_read
from bathos.init import init_project
from bathos.mcp_auth import McpAuthError, check_token, mark_stdio_transport, token_required
from bathos.prereg import GateError
from bathos.progress import progress_path_for, read_progress
from bathos.query import (
    COOL_UNINDEXED_SOURCE,
    CatalogError,
    find_runs,
    get_run,
    list_runs,
    run_source,
    run_sql,
)
from bathos.readback import (
    figure_lookup as readback_figure_lookup,
)
from bathos.readback import (
    get_trust_state as readback_get_trust_state,
)
from bathos.readback import (
    list_candidates as readback_list_candidates,
)
from bathos.readback import (
    query_attestation as readback_query_attestation,
)
from bathos.readback import (
    read_campaign_report as readback_read_campaign_report,
)
from bathos.readback import (
    read_figure_manifest as readback_read_figure_manifest,
)
from bathos.readback import (
    resolve_pin as readback_resolve_pin,
)
from bathos.runner import run_script
from bathos.sidecar import SidecarError
from bathos.sync import sync_catalog

# Telemetry imports
from bathos.telemetry import event, mcp_request_id_var, run_advisories_var, run_uuid_var
from bathos.telemetry_bridge import init_server_telemetry

logger = logging.getLogger(__name__)

app = FastMCP("bathos")
mcp = app  # Alias for import compatibility

_ROOT_SENTINELS = frozenset({"", ".", "./", ".\\"})
_WORKSPACE_ARG_NAMES = ("project_root", "workspace_root", "worktree_root")
_FALLBACK_WS_ROOT: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "bathos.mcp_workspace_root", default=None
)
_FALLBACK_WS_SOURCE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "bathos.mcp_workspace_source", default=None
)
_FALLBACK_WS_ROOTS: contextvars.ContextVar[tuple[Path, ...]] = contextvars.ContextVar(
    "bathos.mcp_workspace_roots", default=()
)
_MCP_SERVER_PROCESS = False


def _is_mcp_call() -> bool:
    """Return True when executing inside an active MCP tool invocation."""
    return mcp_request_id_var.get(None) is not None


def _normalize_root_arg(
    value: str | os.PathLike[str] | None, *, require_absolute: bool = False
) -> Path | None:
    """Normalize an explicit project_root / workspace_root argument.

    Treats None, empty/whitespace strings, and dot sentinels (".", "./", ".\\\\",
    ``Path("")``) as unset (None). Never matches logical names like ``"workspace"``.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, os.PathLike)):
        raise TypeError(
            f"Workspace root must be str, os.PathLike, or None, got {type(value).__name__}"
        )
    raw = os.fspath(value)
    if isinstance(raw, bytes):
        raise TypeError("Workspace root path must be str, not bytes")
    if "\x00" in raw:
        raise ValueError("Workspace path contains NUL byte")
    cleaned = raw.strip()
    if cleaned in _ROOT_SENTINELS or os.path.normpath(cleaned) == ".":
        return None
    cand = Path(cleaned).expanduser()
    if require_absolute and not cand.is_absolute():
        return None
    return cand


def _coalesce_root(
    project_root: str | os.PathLike[str] | None = None,
    workspace_root: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Return the first non-sentinel root among ``project_root`` and ``workspace_root``."""
    return _normalize_root_arg(project_root) or _normalize_root_arg(workspace_root)


def _parse_file_root_uri(uri: Any) -> Path | None:
    """Parse a local ``file://`` root URI into a normalized absolute Path, or None."""
    if uri is None or isinstance(uri, (bytes, bytearray, memoryview)):
        return None
    try:
        raw_full = str(uri)
    except Exception:
        return None
    if "\x00" in raw_full:
        return None
    raw = raw_full.strip()
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc.lower() not in ("", "localhost"):
        return None
    if parsed.params or parsed.query or parsed.fragment or not parsed.path:
        return None
    try:
        pathname = urllib.request.url2pathname(parsed.path)
    except ValueError:
        return None
    if not pathname or "\x00" in pathname or pathname.startswith("//"):
        return None
    cand = Path(pathname)
    if not cand.is_absolute():
        return None
    return Path(os.path.normpath(os.fspath(cand)))


class _FallbackWorkspaceContextMiddleware(Middleware):
    """Request-scoped MCP roots & explicit-arg middleware when cisternal<0.1.15 is installed."""

    def __init__(self, arg_names: tuple[str, ...] = _WORKSPACE_ARG_NAMES) -> None:
        self._arg_names = tuple(arg_names)

    def _extract_explicit_arg(self, context: MiddlewareContext) -> Path | None:
        args = getattr(context.message, "arguments", None)
        if not isinstance(args, Mapping):
            return None
        for key in self._arg_names:
            if key in args:
                cand = _normalize_root_arg(args.get(key), require_absolute=True)
                if cand is not None:
                    return cand
        return None

    async def _resolve_mcp_roots(
        self, context: MiddlewareContext
    ) -> tuple[Path | None, str, tuple[Path, ...]]:
        fctx = getattr(context, "fastmcp_context", None)
        if fctx is None:
            return None, "roots_unavailable", ()
        try:
            session = fctx.session
        except RuntimeError:
            session = None
        if session is None:
            return None, "roots_unavailable", ()

        try:
            mcp_version = importlib.import_module("mcp_types.version")
            modern_versions = getattr(mcp_version, "MODERN_PROTOCOL_VERSIONS", ())
        except ImportError:
            modern_versions = ()
        if modern_versions and getattr(session, "protocol_version", None) in modern_versions:
            return None, "roots_unavailable", ()

        try:
            mt = importlib.import_module("mcp.types")
            if hasattr(session, "check_client_capability") and not session.check_client_capability(
                mt.ClientCapabilities(roots=mt.RootsCapability())
            ):
                return None, "roots_unavailable", ()
        except ImportError:
            pass

        try:
            exc_mod = importlib.import_module("mcp.shared.exceptions")
            dep_warn = getattr(exc_mod, "MCPDeprecationWarning", DeprecationWarning)
            mcp_error = getattr(exc_mod, "MCPError", Exception)
            no_backchannel = getattr(exc_mod, "NoBackChannelError", RuntimeError)
        except ImportError:
            dep_warn = DeprecationWarning
            mcp_error = Exception
            no_backchannel = RuntimeError

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", dep_warn)
                list_roots_fn = getattr(session, "list_roots")
                coro = list_roots_fn()
            try:
                roots_result = await asyncio.wait_for(coro, timeout=0.5)
            except BaseException:
                close = getattr(coro, "close", None)
                if callable(close):
                    close()
                raise
        except (no_backchannel, RuntimeError):
            return None, "roots_unavailable", ()
        except (TimeoutError, mcp_error, Exception):
            return None, "roots_error", ()

        raw_roots = getattr(roots_result, "roots", None) or ()
        canon_roots: list[Path] = []
        seen: set[Path] = set()
        rejected_file_uri = False
        for root in raw_roots:
            uri = getattr(root, "uri", None)
            parsed = _parse_file_root_uri(uri)
            if parsed is None:
                if (
                    uri is not None
                    and not isinstance(uri, (bytes, bytearray, memoryview))
                    and str(uri).strip().lower().startswith("file:")
                ):
                    rejected_file_uri = True
                continue
            try:
                canon = parsed.resolve()
            except (OSError, RuntimeError, ValueError):
                canon = parsed
            if canon not in seen:
                seen.add(canon)
                canon_roots.append(canon)

        if len(raw_roots) >= 2 and rejected_file_uri and len(canon_roots) >= 1:
            return None, "ambiguous_mcp_roots", tuple(canon_roots)
        if len(canon_roots) == 0:
            return None, "no_mcp_roots", ()
        if len(canon_roots) == 1:
            root_path = canon_roots[0]
            if not root_path.is_dir():
                return None, "roots_unavailable", ()
            return root_path, "mcp_root", (root_path,)
        return None, "ambiguous_mcp_roots", tuple(canon_roots)

    @contextlib.asynccontextmanager
    async def _workspace_scope(self, context: MiddlewareContext) -> AsyncIterator[None]:
        explicit = self._extract_explicit_arg(context)
        if explicit is None and _FALLBACK_WS_SOURCE.get() is not None:
            yield
            return
        if explicit is not None:
            resolved_root: Path | None = explicit
            resolved_source = "explicit_arg"
            resolved_roots: tuple[Path, ...] = ()
        else:
            resolved_root, resolved_source, resolved_roots = await self._resolve_mcp_roots(context)
        if (
            resolved_root is None
            and _FALLBACK_WS_ROOT.get() is not None
            and _FALLBACK_WS_SOURCE.get() is None
        ):
            yield
            return

        tok_root = _FALLBACK_WS_ROOT.set(resolved_root)
        tok_src = _FALLBACK_WS_SOURCE.set(resolved_source)
        tok_roots = _FALLBACK_WS_ROOTS.set(resolved_roots)
        # Keep mocked cisternal.workspace ContextVars in sync when dynamically injected in tests.
        cw_tokens: list[tuple[Any, Any]] = []
        try:
            cw = importlib.import_module("cisternal.workspace")
        except ImportError:
            cw = None
        if cw is not None:
            for attr, val in (
                ("workspace_root_var", resolved_root),
                ("workspace_root_source_var", resolved_source),
                ("workspace_roots_var", resolved_roots),
            ):
                var = getattr(cw, attr, None)
                if var is not None:
                    cw_tokens.append((var, var.set(val)))
        try:
            yield
        finally:
            for var, tok in reversed(cw_tokens):
                with contextlib.suppress(ValueError):
                    var.reset(tok)
            with contextlib.suppress(ValueError):
                _FALLBACK_WS_ROOTS.reset(tok_roots)
            with contextlib.suppress(ValueError):
                _FALLBACK_WS_SOURCE.reset(tok_src)
            with contextlib.suppress(ValueError):
                _FALLBACK_WS_ROOT.reset(tok_root)

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        async with self._workspace_scope(context):
            return await call_next(context)


def _install_workspace_middleware(server: FastMCP) -> None:
    """Install cisternal WorkspaceContextMiddleware when available, else local fallback."""
    try:
        mod = importlib.import_module("cisternal.adapters.workspace_middleware")
        mw_cls = getattr(mod, "WorkspaceContextMiddleware", None)
    except ImportError:
        mw_cls = None
    if mw_cls is not None:
        server.add_middleware(mw_cls(arg_names=_WORKSPACE_ARG_NAMES))
    else:
        server.add_middleware(_FallbackWorkspaceContextMiddleware(arg_names=_WORKSPACE_ARG_NAMES))


_install_workspace_middleware(app)


def _workspace_context_source() -> str | None:
    """Return the active request-scoped workspace source from cisternal.workspace or local fallback."""
    try:
        cw = importlib.import_module("cisternal.workspace")
        src_var = getattr(cw, "workspace_root_source_var", None)
        if src_var is not None:
            val = src_var.get()
            if val is not None:
                return val
    except ImportError:
        pass
    return _FALLBACK_WS_SOURCE.get()


def _resolve_project_root(
    project_root: str | os.PathLike[str] | None = None,
    *,
    fallback_cwd: bool = True,
    require_exists: bool = False,
) -> Path | None:
    """Resolve workspace root fail-closed across explicit arg, cisternal.workspace, BTH_WORKSPACE_ROOT, and CLI cwd.

    Never falls back to server ``Path.cwd()`` inside MCP middleware when roots are missing,
    unavailable, errored, or ambiguous. Treats ``""``, ``"."``, ``"./"``, and ``".\\\\"`` as unset.
    """
    exp = _normalize_root_arg(project_root)
    effective_fallback = fallback_cwd and not _MCP_SERVER_PROCESS

    cw = None
    with contextlib.suppress(ImportError):
        cw = importlib.import_module("cisternal.workspace")

    if cw is not None and hasattr(cw, "resolve_workspace_root"):
        try:
            resolved = cw.resolve_workspace_root(
                exp,
                env_vars=("BTH_WORKSPACE_ROOT",),
                fallback_cwd=effective_fallback,
                require_exists=require_exists,
            )
            if resolved is not None:
                return resolved
            # If cisternal.workspace returned None because source was None & fallback_cwd=False, stay None;
            # if cisternal.workspace has no binding (source is None) and fallback middleware set one, check below.
            src_var = getattr(cw, "workspace_root_source_var", None)
            if src_var is not None and src_var.get() is not None:
                return None
        except FileNotFoundError:
            if require_exists or exp is not None:
                raise
            return None
        except Exception as exc:
            if type(exc).__name__ == "AmbiguousWorkspaceRootError":
                raise AmbiguousWorkspaceRootError(str(exc)) from exc
            raise

    source = _FALLBACK_WS_SOURCE.get()
    req_root = _FALLBACK_WS_ROOT.get()
    candidate: Path | None = None
    if exp is not None:
        candidate = exp
    elif source in ("explicit_arg", "mcp_root") and req_root is not None:
        candidate = req_root
    elif source == "ambiguous_mcp_roots":
        roots_desc = ", ".join(str(r) for r in _FALLBACK_WS_ROOTS.get()) or "<mixed/non-local>"
        raise AmbiguousWorkspaceRootError(
            f"Ambiguous MCP workspace roots ({roots_desc}); pass an explicit project_root argument."
        )
    elif (env_root := _normalize_root_arg(os.environ.get("BTH_WORKSPACE_ROOT"))) is not None:
        candidate = env_root
    elif source is None and req_root is not None:
        candidate = req_root
    elif effective_fallback and source is None:
        try:
            candidate = Path.cwd()
        except FileNotFoundError:
            return None
    else:
        return None

    if require_exists and not candidate.exists():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fspath(candidate))
    return candidate


def _require_project_root(
    project_root: str | os.PathLike[str] | None = None,
    *,
    require_exists: bool = False,
    require_config: bool = False,
) -> Path:
    """Resolve workspace root or raise ``MissingConfigError`` / ``AmbiguousWorkspaceRootError``."""
    root = _resolve_project_root(project_root, require_exists=require_exists)
    if root is None:
        raise MissingConfigError(
            "Could not resolve project_root (MCP workspace root is unavailable; pass "
            "project_root explicitly or set BTH_WORKSPACE_ROOT)."
        )
    if require_config:
        if not root.exists():
            raise MissingConfigError(
                f"Project root does not exist: {root} (pass a valid project_root or run `bth init`)."
            )
        if find_project_config(root) is None:
            raise MissingConfigError(
                f"Could not find .bth.toml in project hierarchy from {root} "
                "(pass project_root explicitly, set BTH_WORKSPACE_ROOT, or run `bth init`)."
            )
    return root


def _resolve_live_workspace_root(
    workspace_root: str | os.PathLike[str] | None = None,
    *,
    require_repo_or_config: bool = False,
) -> Path:
    """Resolve the live filesystem workspace root (worktree-aware), failing closed when unavailable."""
    from bathos.workspace import resolve_workspace

    exp = _normalize_root_arg(workspace_root)
    if exp is not None:
        if not exp.exists():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(exp))
        return exp.expanduser().resolve()

    root = _resolve_project_root(None)
    if root is None:
        raise MissingConfigError(
            "Could not resolve workspace root (MCP workspace root is unavailable; pass "
            "project_root/workspace_root explicitly or set BTH_WORKSPACE_ROOT)."
        )
    ws_ctx = resolve_workspace(root)
    if require_repo_or_config and ws_ctx.source == "cwd":
        raise MissingConfigError(
            f"No .bth.toml or git repository found at {root}; pass project_root explicitly, "
            "set BTH_WORKSPACE_ROOT, or run `bth init`."
        )
    return ws_ctx.fs_root


def _resolve_required_project_slug(ws_root: Path | None) -> str:
    """Resolve required project slug from BTH_PROJECT_SLUG or .bth.toml under ``ws_root``.

    Raises ``MissingConfigError`` inside MCP calls instead of exiting the server process.
    """
    slug_env = os.environ.get("BTH_PROJECT_SLUG")
    if slug_env:
        return slug_env
    if _is_mcp_call():
        if ws_root is None:
            raise MissingConfigError(
                "No .bth.toml or project_root resolved (pass project_root explicitly, "
                "pass project_slug, or set BTH_WORKSPACE_ROOT)."
            )
        cfg_path = find_project_config(ws_root)
        if cfg_path is None:
            raise MissingConfigError(
                f"No .bth.toml found from {ws_root}. Pass project_root explicitly, "
                "set BTH_WORKSPACE_ROOT, or run `bth init` first."
            )
        return load_project_config(cfg_path).slug
    return require_project_slug(start_dir=ws_root)


# ============================================================================
# Telemetry instrumentation
# ============================================================================


def _shape_error(tool_name: str, code: BathosErrorCode, exc: BaseException) -> dict:
    """Shape an exception into a structured MCP error envelope.

    Emits mcp.tool_error telemetry event and returns a dict with mandatory keys.
    The four mandatory keys (ok, error_code, error, resolution_hint) always come first
    so tool-specific data keys cannot clobber them.
    """
    event(
        "mcp.tool_error", tool_name=tool_name, error_code=code.value, error_class=type(exc).__name__
    )
    envelope = {
        "ok": False,
        "error_code": code.value,
        "error": str(exc),
        "resolution_hint": RESOLUTION_HINTS.get(code, ""),
    }
    for attr in (
        "run_id",
        "state",
        "defect_id",
        "reason",
        "replacement_id",
        "estimand_markers",
        "conflicting_runs",
    ):
        val = getattr(exc, attr, None)
        if val is not None:
            envelope[attr] = val
    return envelope


def _review_workspace(project_root: str | os.PathLike[str] | None = None) -> Path | None:
    """The live workspace root for postmortem amendments in a campaign review, or None."""
    try:
        root = _resolve_project_root(project_root)
        if root is None:
            return None
        from bathos.workspace import resolve_workspace

        return resolve_workspace(root).fs_root
    except AmbiguousWorkspaceRootError:
        raise
    except Exception:  # noqa: BLE001 -- a review without amendments beats no review
        return None


def _breakdown_refusal_result(exc: BreakdownRefused) -> dict:
    """Error envelope for a tool that catches `BreakdownRefused` itself: the specific code
    (breakdown_missing / sidecar_unverifiable / fork_record_missing), never the generic one."""
    return {
        "ok": False,
        "error": str(exc),
        "error_code": exc.code.value,
        "resolution_hint": RESOLUTION_HINTS.get(exc.code, ""),
    }


def traced_tool(fn):
    """Wrap a FastMCP tool function to catch and shape all exceptions into structured envelopes.

    Each tool invocation:
    - Emits mcp.call_start when entered
    - On success: returns a dict with mandatory keys (ok=True, error_code=None, error=None,
      resolution_hint=None) plus tool-specific data
    - On exception: catches and shapes to a structured error envelope (ok=False, error_code,
      error, resolution_hint), emits mcp.tool_error telemetry, and returns the dict
    - Emits mcp.call_end with duration and result size
    - Never re-raises exceptions to the FastMCP transport layer

    The mcp_request_id_var contextvar is set to a fresh UUID for this call.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        request_id = uuid.uuid4().hex
        token = mcp_request_id_var.set(request_id)
        tool_name = fn.__name__

        # Emit call_start with arg keys only (never values, to avoid leaking payloads)
        event("mcp.call_start", tool=tool_name, request_id=request_id, arg_keys=list(kwargs.keys()))

        t0 = time.monotonic_ns()
        try:
            result = await fn(*args, **kwargs)

            # Gate failure detection: runner returns dataclasses.asdict(GateErrorPayload)
            # which has keys: error_code, phase, taxonomy_label, errors, agent_mode,
            # resolution_hint, gate_schema_version. Detect by "phase" key (unique to gate payloads).
            if isinstance(result, dict) and "phase" in result and "error_code" in result:
                gate_code_str = result.get("error_code", "internal")
                try:
                    bathos_code = BathosErrorCode(gate_code_str)
                except ValueError:
                    bathos_code = BathosErrorCode.INTERNAL
                hint = result.get("resolution_hint") or RESOLUTION_HINTS.get(bathos_code, "")
                err_msgs = result.get("errors") or []
                return {
                    "ok": False,
                    "error_code": bathos_code.value,
                    "error": err_msgs[0] if err_msgs else gate_code_str,
                    "resolution_hint": hint,
                }

            # Success path: fill in the four mandatory keys as defaults, but let the
            # wrapped function's own values win where it explicitly set them — a tool
            # that returns its own {"ok": False, "error": "..."} (rather than raising)
            # must not have that silently clobbered into a fake success.
            if isinstance(result, dict):
                merged = {
                    "ok": True,
                    "error_code": None,
                    "error": None,
                    "resolution_hint": None,
                    **result,
                }
                if "ok" not in result and result.get("error") is not None:
                    merged["ok"] = False
                if merged.get("error_code") and not merged.get("resolution_hint"):
                    with contextlib.suppress(ValueError, KeyError):
                        merged["resolution_hint"] = RESOLUTION_HINTS.get(
                            BathosErrorCode(merged["error_code"]), ""
                        )
                return merged
            return {"ok": True, "error_code": None, "error": None, "resolution_hint": None}

        except McpAuthError as e:
            return _shape_error(tool_name, BathosErrorCode.AUTH_ERROR, e)
        except BathosError as e:
            from bathos.errors import EXCEPTION_TO_CODE

            code = getattr(e, "code", None) or getattr(e, "error_code", None)
            if not isinstance(code, BathosErrorCode):
                for cls in type(e).__mro__:
                    if cls.__name__ in EXCEPTION_TO_CODE:
                        code = EXCEPTION_TO_CODE[cls.__name__]
                        break
                else:
                    code = BathosErrorCode.INTERNAL
            return _shape_error(tool_name, code, e)
        except GateError as e:
            return _shape_error(tool_name, BathosErrorCode.INTERNAL, e)
        except CatalogError as e:
            return _shape_error(tool_name, BathosErrorCode.CATALOG_ERROR, e)
        except BreakdownRefused as e:
            return _shape_error(tool_name, e.code, e)
        except CampaignError as e:
            return _shape_error(tool_name, BathosErrorCode.CAMPAIGN_ERROR, e)
        except SidecarError as e:
            return _shape_error(tool_name, BathosErrorCode.SIDECAR_ERROR, e)
        except ExportError as e:
            return _shape_error(tool_name, BathosErrorCode.EXPORT_ERROR, e)
        except FileNotFoundError as e:
            missing_path = getattr(e, "filename", None)
            envelope = _shape_error(tool_name, BathosErrorCode.INVALID_PARAM, e)
            if missing_path:
                if str(missing_path) not in envelope["error"]:
                    envelope["error"] = f"{envelope['error']}: {missing_path}"
                envelope["missing_path"] = str(missing_path)
                envelope["resolution_hint"] = (
                    f"Path does not exist: {missing_path}. Verify catalog_dir, "
                    "project_root, or cwd and retry."
                )
            else:
                envelope["error"] = (
                    f"{envelope['error']} (path not specified; if the server cwd was "
                    "deleted or unavailable, pass catalog_dir or project_root explicitly)"
                )
                envelope["resolution_hint"] = (
                    "Verify the target path exists, or pass catalog_dir / project_root "
                    "explicitly if the working directory is missing."
                )
            return envelope
        except SystemExit as e:
            return _shape_error(tool_name, BathosErrorCode.INTERNAL, e)
        except ValueError as e:
            if type(e).__name__ == "AmbiguousWorkspaceRootError":
                return _shape_error(tool_name, BathosErrorCode.AMBIGUOUS_WORKSPACE_ROOT, e)
            return _shape_error(tool_name, BathosErrorCode.INTERNAL, e)
        except BaseException as e:
            return _shape_error(tool_name, BathosErrorCode.INTERNAL, e)
        finally:
            duration_ms = (time.monotonic_ns() - t0) / 1e6
            event("mcp.call_end", tool=tool_name, request_id=request_id, duration_ms=duration_ms)
            mcp_request_id_var.reset(token)

    return wrapper


def require_write_token(fn):
    """Require a valid shared-secret MCP token on a write-verb tool (debt #619).

    Skipped when `bth-mcp` serves over stdio unless `BTH_MCP_REQUIRE_TOKEN=1`
    (debt #2841; see `bathos.mcp_auth.token_required`).

    Applied to every mutating MCP tool (anchor_insert, attestation_register,
    figure_entry_register, run, init, compact, archive, sync, repair, the
    scaffold/register/conclude family, etc. — see mcp_auth module docstring
    for why this is a token check rather than full RBAC). Read-only tools
    (figure_lookup, anchor_get, anchor_find, query_attestation, list_runs,
    ...) are NOT wrapped with this decorator and remain token-free.

    Must sit closer to the wrapped function than @traced_tool so that a
    missing/invalid token raises McpAuthError *inside* traced_tool's
    try/except, producing a normal structured error envelope
    (error_code="auth_error") instead of an unhandled exception.

    The decorated function must declare its own `token: str = ""` parameter
    so FastMCP's schema introspection (which follows `__wrapped__` through
    functools.wraps, same as traced_tool relies on today) exposes it to
    callers.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if token_required() and not check_token(kwargs.get("token", "")):
            raise McpAuthError(
                "Missing or invalid MCP write token. Outside the stdio server (or with "
                "BTH_MCP_REQUIRE_TOKEN=1), write-verb MCP tools require token= to match "
                "the local ~/.bth/mcp_token file (debt #619, #2841). If you do not have "
                "access to ~/.bth/mcp_token, use the equivalent `bth` CLI command instead "
                "(CLI commands do not require the MCP token)."
            )
        return await fn(*args, **kwargs)

    return wrapper


def require_write_token_when_applying(fn):
    """Like :func:`require_write_token`, but only when the call has ``apply=True`` (spec 261026 P3).

    A dry-run of ``bth lock untrack`` / ``relocate`` only reports, so it needs no token; the same call with
    ``apply=True`` stages or writes, so it does. Same stdio exemption and error as ``require_write_token``.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if kwargs.get("apply") and token_required() and not check_token(kwargs.get("token", "")):
            raise McpAuthError(
                "Missing or invalid MCP write token for apply=True. Outside the stdio server (or with "
                "BTH_MCP_REQUIRE_TOKEN=1), applying needs token= to match the local ~/.bth/mcp_token file "
                "(debt #619, #2841). A dry-run (apply=False) needs no token."
            )
        return await fn(*args, **kwargs)

    return wrapper


def _get_catalog_dir(
    catalog_dir: str | None = None,
    project_root: str | Path | None = None,
) -> Path:
    """Resolve catalog directory from parameter, project_root, environment, or .bth.toml."""
    if catalog_dir:
        return Path(catalog_dir)
    exp = _normalize_root_arg(project_root)
    if exp is not None:
        if not exp.exists():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(exp))
        config_path = find_project_config(exp)
        if config_path:
            cfg = load_project_config(config_path)
            if cfg.catalog_dir != default_catalog_dir() or not os.environ.get("BTH_CATALOG_DIR"):
                return cfg.catalog_dir

    # Trigger AmbiguousWorkspaceRootError or resolve MCP/env/CLI root fail-closed.
    resolved_root = _resolve_project_root(None) if exp is None else exp
    if (
        exp is None
        and resolved_root is not None
        and _workspace_context_source()
        in (
            "explicit_arg",
            "mcp_root",
        )
    ):
        config_path = find_project_config(resolved_root)
        if config_path:
            cfg = load_project_config(config_path)
            if cfg.catalog_dir != default_catalog_dir() or not os.environ.get("BTH_CATALOG_DIR"):
                return cfg.catalog_dir

    override = os.environ.get("BTH_CATALOG_DIR")
    if override:
        return Path(override)
    if resolved_root is not None and resolved_root.exists():
        config_path = find_project_config(resolved_root)
        if config_path:
            return load_project_config(config_path).catalog_dir
    return default_catalog_dir()


def _get_project_slug(
    project_slug: str = "",
    project_root: str | Path | None = None,
) -> str:
    """Resolve project slug from parameter, environment, or project_root/.bth.toml."""
    if project_slug:
        return project_slug
    override = os.environ.get("BTH_PROJECT_SLUG")
    if override:
        return override
    # Try to load from .bth.toml
    try:
        root = _resolve_project_root(project_root)
        if root is not None and root.exists():
            config_path = find_project_config(root)
            if config_path:
                config = load_project_config(config_path)
                return config.slug
    except AmbiguousWorkspaceRootError:
        raise
    except Exception as exc:
        logger.debug("Could not resolve project slug from .bth.toml: %s", exc)
    return "default"


# ============================================================================
# Core tool implementations (testable functions)
# ============================================================================


def _get_hidden_count(cat_dir: Path) -> tuple[int | None, str | None]:
    """``(count, None)``, or ``(None, why)`` when validity could not be computed."""
    try:
        from bathos.index import connect_read, validity_unavailable_reason

        con = connect_read(cat_dir, read_only=True)
        try:
            reason = validity_unavailable_reason(con)
            if reason:
                return None, reason
            tables = {
                r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()
            }
            if "validity_cache" not in tables:
                return 0, None
            row = con.execute(
                "SELECT count(*) FROM validity_cache WHERE validity_state IN ('void', 'affected', 'superseded', 'archived')"
            ).fetchone()
            return int(row[0]) if row else 0, None
        finally:
            con.close()
    except Exception as exc:
        logger.warning("Could not count hidden runs in %s: %s", cat_dir, exc)
        return None, f"validity could not be computed: {exc}"


def _listing_validity(runs: list, cat_dir: Path, include_superseded: bool) -> dict:
    """Validity of the listed runs; empty only when the caller asked for everything anyway."""
    from bathos.validity import resolve_validity

    try:
        return resolve_validity([r.id for r in runs], cat_dir)
    except Exception as exc:
        if not include_superseded:
            raise
        logger.warning("validity could not be computed: %s", exc)
        return {}


def _hidden_fields(cat_dir: Path, include_superseded: bool) -> dict:
    """`hidden_count` and, when there is something to say, `notice`."""
    hidden_count, unavailable = _get_hidden_count(cat_dir)
    res: dict = {"hidden_count": hidden_count}
    if unavailable:
        res["notice"] = f"{unavailable}; nothing was checked for superseded, void or archived runs"
    elif hidden_count and not include_superseded:
        res["notice"] = (
            f"{hidden_count} superseded/void/affected/archived results hidden — --include-superseded to show"
        )
    ignored = _ignored_registry_notices(cat_dir)
    if ignored:
        res["notice"] = " ".join(filter(None, [res.get("notice"), *ignored]))
    return res


def _ignored_registry_notices(cat_dir: Path) -> list[str]:
    try:
        from bathos.index import connect_read
        from bathos.validity import ignored_registry_notices

        con = connect_read(cat_dir, wire_validity=False)
        try:
            return ignored_registry_notices(con)
        finally:
            con.close()
    except Exception as exc:
        logger.warning("Could not compare defect registries in %s: %s", cat_dir, exc)
        return []


@cisternal.tool(registry="bathos-cli", name="list_runs", cli_name="ls")
def list_runs_tool(
    catalog_dir: str = "",
    limit: int = 20,
    project: str = "",
    since: str = "",
    status: str = "",
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """List recent runs from catalog.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        limit: Max runs to return (default 20). CLI aliases: --limit/-n.
        project: Filter by project slug. CLI aliases: --project/-p.
        since: Relative time filter, e.g. '7d' or '24h'
        status: Filter by run status
        include_superseded: If True, include void, affected, superseded, and archived runs
        project_root: Optional project root directory for .bth.toml catalog resolution

    Returns:
        Dict with runs array, count, the effective limit, and truncated (True when
        more matching runs exist than were returned)
    """
    from bathos.cli_common import parse_since
    from bathos.validity import compute_distance_from_present

    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    if project or since or status:
        runs = find_runs(
            cat_dir,
            since=parse_since(since or None),
            project=project or None,
            status=status or None,
            include_superseded=include_superseded,
        )
    else:
        # Fetch one extra row so truncation is detectable without a COUNT query.
        runs = list_runs(cat_dir, limit=limit + 1, include_superseded=include_superseded)
    truncated = len(runs) > limit
    runs = runs[:limit]

    v_map = _listing_validity(runs, cat_dir, include_superseded)
    hidden = _hidden_fields(cat_dir, include_superseded)
    unchecked = "unknown" if hidden["hidden_count"] is None else "current"
    runs_json = [
        {
            "id": r.id,
            "project_slug": r.project_slug,
            "command": r.command,
            "status": r.status,
            "outcome": r.outcome,
            "exit_code": r.exit_code,
            "duration_s": r.duration_s,
            "timestamp": r.timestamp.isoformat() if r.timestamp else None,
            "evidence_tier": v_map[r.id].evidence_tier if r.id in v_map else "undeclared",
            "version_source": v_map[r.id].version_source
            if r.id in v_map
            else (r.toolchain_version_source or "unknown"),
            "validity_state": v_map[r.id].state if r.id in v_map else unchecked,
            "estimand_marker": v_map[r.id].estimand_marker if r.id in v_map else None,
            "distance": compute_distance_from_present(r, v_map[r.id]) if r.id in v_map else None,
        }
        for r in runs
    ]
    res = {
        "runs": runs_json,
        "count": len(runs_json),
        "limit": limit,
        "truncated": truncated,
        **hidden,
    }
    return res


# Same wire()-closure/PEP-563 workaround as run_cli_tool's `args` above: a
# source-level Annotated[...] here would be stored as a string (this module
# has `from __future__ import annotations`) and fail with NameError once
# cyclopts resolves it against wired.py's globals, which don't import
# cyclopts/Annotated. Mutating __annotations__ after the def stores the
# already-evaluated object instead, restoring the old Typer `ls` command's
# -n/-p short-flag aliases.
list_runs_tool.__annotations__["limit"] = Annotated[int, cyclopts.Parameter(name=["--limit", "-n"])]
list_runs_tool.__annotations__["project"] = Annotated[
    str, cyclopts.Parameter(name=["--project", "-p"])
]


@cisternal.tool(registry="bathos-cli", name="find_runs", cli_name="find")
def find_runs_tool(
    catalog_dir: str = "",
    project: str = "",
    tags: list[str] | None = None,
    since: str = "",
    status: str = "",
    slurm_job: str = "",
    output_file: str = "",
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """Find runs matching filters.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        project: Project-slug filter (exact match against project_slug)
        tags: Optional tag filter — matches runs with any of these tags
        since: Relative time filter, e.g. '7d' or '24h'
        status: Filter by run status
        slurm_job: Filter by SLURM job ID
        output_file: Filter to runs with a matching output file path (glob pattern)
        include_superseded: If True, include void, affected, superseded, and archived runs
        project_root: Optional project root directory for .bth.toml catalog resolution

    Returns:
        Dict with matching runs
    """
    from bathos.cli_common import parse_since
    from bathos.query import _filter_runs_by_output_file
    from bathos.validity import compute_distance_from_present

    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    runs = find_runs(
        cat_dir,
        since=parse_since(since or None),
        project=project or None,
        status=status or None,
        tags=tags or None,
        slurm_job_id=slurm_job or None,
        include_superseded=include_superseded,
    )
    if output_file:
        runs = _filter_runs_by_output_file(runs, pattern=output_file)
    v_map = _listing_validity(runs, cat_dir, include_superseded)
    hidden = _hidden_fields(cat_dir, include_superseded)
    unchecked = "unknown" if hidden["hidden_count"] is None else "current"
    runs_json = [
        {
            "id": r.id,
            "project_slug": r.project_slug,
            "command": r.command,
            "status": r.status,
            "outcome": r.outcome,
            "exit_code": r.exit_code,
            "duration_s": r.duration_s,
            "timestamp": r.timestamp.isoformat() if r.timestamp else None,
            "tags": r.tags,
            "evidence_tier": v_map[r.id].evidence_tier if r.id in v_map else "undeclared",
            "version_source": v_map[r.id].version_source
            if r.id in v_map
            else (r.toolchain_version_source or "unknown"),
            "validity_state": v_map[r.id].state if r.id in v_map else unchecked,
            "estimand_marker": v_map[r.id].estimand_marker if r.id in v_map else None,
            "distance": compute_distance_from_present(r, v_map[r.id]) if r.id in v_map else None,
        }
        for r in runs
    ]
    return {"runs": runs_json, "count": len(runs_json), **hidden}


def _has_successor(run_id: str, cat_dir: Path) -> bool:
    """Whether a `supersede add` edge replaces the run (banners cover decision docs only)."""
    from bathos.supersession import get_superseded_by

    return bool(get_superseded_by("run", run_id, cat_dir))


@cisternal.tool(registry="bathos-cli", name="get_run", cli_name="show")
def get_run_tool(
    run_id: str = "",
    catalog_dir: str = "",
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """Get details for a specific run.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        run_id: Run ID to fetch
        include_superseded: If True, allow fetching hidden/void runs
        project_root: Optional project root directory for .bth.toml catalog resolution

    Returns:
        Dict with run details
    """
    if not run_id:
        return {"error": "run_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    # Display path only: other get_run callers must not see uncompacted runs.
    from bathos.errors import ResultHiddenError

    try:
        run = get_run(
            run_id,
            cat_dir,
            allow_cool_fallback=True,
            include_superseded=include_superseded,
        )
    except ResultHiddenError as e:
        return {
            "error": str(e),
            "error_code": "result_hidden",
            "state": getattr(e, "state", "hidden"),
            "validity_state": getattr(e, "state", "hidden"),
            "defect_id": getattr(e, "defect_id", None),
            "reason": getattr(e, "reason", None),
            "replacement_id": getattr(e, "replacement_id", None),
        }
    if run is None:
        return {"error": f"Run {run_id} not found"}
    run_dict = {
        "id": run.id,
        "project_slug": run.project_slug,
        "command": run.command,
        "argv": run.argv,
        "git_hash": run.git_hash,
        "git_branch": run.git_branch,
        "git_dirty": run.git_dirty,
        "status": run.status,
        "exit_code": run.exit_code,
        "duration_s": run.duration_s,
        "timestamp": run.timestamp.isoformat() if run.timestamp else None,
        "output_paths": run.output_paths,
        "tags": run.tags,
        "hostname": run.hostname,
        # Verification fields (rule: verify a run by its record, not its exit
        # code). Empty strings are emitted as-is so an unset value is explicit.
        "outcome": run.outcome,
        "postmortem_verdict_override": run.postmortem_verdict_override,
        "sidecar_mode": run.sidecar_mode,
        "sidecar_path": run.sidecar_path,
        "sidecar_sha256": run.sidecar_sha256,
    }
    from bathos.query import latest_import_receipt, resolve_local_sidecar_path

    resolved_sc = resolve_local_sidecar_path(run, cat_dir)
    run_dict["resolved_sidecar_path"] = str(resolved_sc) if resolved_sc else None
    imported_host = getattr(run, "imported_from_host", None)
    if imported_host:
        run_dict["imported_from_host"] = imported_host
        run_dict["imported_at"] = getattr(run, "imported_at", None)
        run_dict["import_method"] = getattr(run, "import_method", None)
        run_dict["bundle_sha256"] = getattr(run, "bundle_sha256", None)
        receipt = latest_import_receipt(run.id, cat_dir)
        if receipt and receipt.get("local_worktree_root"):
            run_dict["local_worktree_root"] = receipt["local_worktree_root"]
    from bathos.validity import resolve_validity

    v_map = resolve_validity([run.id], cat_dir)
    v = v_map.get(run.id)
    if v:
        run_dict["validity_state"] = v.state
        run_dict["version_source"] = v.version_source
        run_dict["evidence_tier"] = v.evidence_tier
        run_dict["estimand_marker"] = v.estimand_marker
        if (
            v.state in ("suspect", "unverifiable")
            or include_superseded
            or v.estimand_marker is not None
        ):
            run_dict["validity"] = v.state
            banner_parts = [f"[{v.state.upper()}]"]
            if v.reason:
                banner_parts.append(v.reason)
            run_dict["validity_banner"] = " ".join(banner_parts)
    if run_source(run) == COOL_UNINDEXED_SOURCE:
        notice = (
            "not yet compacted: fields computed at compact time "
            "(output_metadata, postmortem overrides) are absent"
        )
        run_dict["notice"] = notice
    if run.status == "running":
        # Advisory progress (#105): present only while running and only when a usable file exists.
        progress = read_progress(progress_path_for(run.id))
        if progress is not None:
            run_dict["progress"] = progress
    from bathos.premises import effective_premises, summarize_run_premises

    exp_root = _normalize_root_arg(project_root)
    ws_root = exp_root.expanduser().resolve() if exp_root is not None else _review_workspace()
    eff_premises = effective_premises(run.id, catalog_dir=cat_dir, workspace_root=ws_root)
    run_dict["effective_premises"] = [p.to_dict() for p in eff_premises]
    run_dict["scope_premise_summary"] = summarize_run_premises(eff_premises)
    supersession_banners: list[dict] = []
    superseded_claims: list[str] = []
    if ws_root is not None:
        with contextlib.suppress(Exception):
            from bathos.verdicts import _collect_claims_from_banners, resolve_supersession_banners

            supersession_banners = resolve_supersession_banners(
                ws_root,
                run_ids=[run.id],
                campaign_ids=[run.campaign_id] if run.campaign_id else (),
                postmortem_path=run.postmortem_path or "",
            )
            superseded_claims = _collect_claims_from_banners(supersession_banners)
    run_dict["supersession_banners"] = supersession_banners
    run_dict["superseded_claims"] = superseded_claims
    run_dict["is_superseded"] = bool(supersession_banners) or _has_successor(run.id, cat_dir)
    if getattr(run, "epistemic_class", None) == "calibrating":
        try:
            from bathos.calibration_probe import summarize_calibration_probe

            run_dict["calibration_probe"] = summarize_calibration_probe(
                run, cat_dir, workspace_root=ws_root
            ).to_dict()
        except Exception as exc:
            logger.debug("Could not summarize calibration probe for run %s: %s", run.id, exc)
    # #4272: a run the gate did not check says so here, from the stored record (no new field).
    gate_rec = None
    try:
        import json as _json

        _meta = (
            run.metadata if isinstance(run.metadata, dict) else _json.loads(run.metadata or "{}")
        )
        gate_rec = _meta.get("pushed_gate") if isinstance(_meta, dict) else None
    except (TypeError, ValueError, AttributeError):
        gate_rec = None
    if isinstance(gate_rec, dict):
        from bathos.pushed_gate import gate_state_line

        note = gate_state_line(gate_rec)
        if note:
            run_dict["pushed_gate"] = note
    return run_dict


@cisternal.tool(registry="bathos-cli", name="calibration_summary", cli_name="calibration-summary")
def calibration_summary_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    include_superseded: bool = False,
) -> dict:
    """Summarize dynamic range, polarity, SNR curve, and expiry for a calibration probe run (idea-004)."""
    if not run_id:
        return {"error": "run_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    from bathos.calibration_probe import summarize_calibration_probe
    from bathos.errors import ResultHiddenError

    try:
        run = get_run(
            run_id,
            cat_dir,
            include_superseded=include_superseded,
            allow_cool_fallback=True,
        )
    except ResultHiddenError as e:
        from bathos.errors import EXCEPTION_TO_CODE

        err_code = EXCEPTION_TO_CODE.get(type(e).__name__, BathosErrorCode.RESULT_HIDDEN)
        return {
            "error": str(e),
            "error_code": err_code.value,
            "resolution_hint": RESOLUTION_HINTS.get(err_code, ""),
        }
    except Exception as e:
        return {"error": f"Failed to look up run {run_id!r}: {e}"}
    if run is None:
        return {
            "error": f"Run not found: {run_id}",
            "error_code": BathosErrorCode.RUN_NOT_FOUND.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.RUN_NOT_FOUND],
        }
    exp_root = _normalize_root_arg(project_root)
    ws_root = exp_root if exp_root is not None else _review_workspace()
    summary = summarize_calibration_probe(run, cat_dir, workspace_root=ws_root)
    return summary.to_dict()


@cisternal.tool(registry="bathos-cli", name="run_premises", cli_name="run-premises")
def run_premises_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    include_superseded: bool = False,
) -> dict:
    """Inspect effective scope premises (including inherited upstream exclusions) for a run."""
    if not run_id:
        return {"error": "run_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    from bathos.errors import ResultHiddenError
    from bathos.premises import effective_premises, summarize_run_premises

    try:
        run = get_run(
            run_id,
            cat_dir,
            allow_cool_fallback=True,
            include_superseded=include_superseded,
        )
    except ResultHiddenError as e:
        return {
            "error": str(e),
            "error_code": "result_hidden",
            "state": getattr(e, "state", "hidden"),
            "validity_state": getattr(e, "state", "hidden"),
            "defect_id": getattr(e, "defect_id", None),
            "reason": getattr(e, "reason", None),
            "replacement_id": getattr(e, "replacement_id", None),
        }
    if run is None:
        return {"error": f"Run {run_id} not found"}
    exp_root = _normalize_root_arg(project_root)
    ws_root = exp_root if exp_root is not None else _review_workspace()
    premises = effective_premises(run.id, catalog_dir=cat_dir, workspace_root=ws_root)
    return {
        "ok": True,
        "run_id": run.id,
        "premises": [p.to_dict() for p in premises],
        "summary": summarize_run_premises(premises),
    }


@cisternal.tool(registry="bathos-cli", name="run_sql", cli_name="sql")
def run_sql_tool(
    sql: str = "",
    catalog_dir: str = "",
    include_superseded: bool = False,
    allow_hidden: bool = False,
    project_root: str = "",
) -> dict:
    """Execute SQL query against catalog.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        sql: SQL query string
        include_superseded: If True, suppress warning notice on unmuted runs table
        allow_hidden: Alias for include_superseded
        project_root: Optional project root directory for .bth.toml catalog resolution

    Returns:
        Dict with rows array
    """
    if not sql:
        return {"error": "sql parameter is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=project_root or None)
    try:
        rows = run_sql(
            sql,
            cat_dir,
            include_superseded=include_superseded,
            allow_hidden=allow_hidden,
        )
    except RuntimeError as e:
        return {"error": str(e)}
    rows_json = [list(row) for row in rows]
    hidden_count, unavailable = _get_hidden_count(cat_dir)
    res: dict = {
        "rows": rows_json,
        "count": len(rows_json),
        "hidden_count": hidden_count,
        "notice": None,
    }
    from bathos.query import _RAW_RUNS_RE

    if unavailable:
        res["notice"] = f"{unavailable}; nothing was checked for superseded, void or archived runs"
    elif _RAW_RUNS_RE.search(sql) and hidden_count and not (include_superseded or allow_hidden):
        res["notice"] = (
            f"Query targets unmuted history via table 'runs' ({hidden_count} void/affected/superseded/archived runs present). "
            "Query 'runs_current' for current results, or pass --include-superseded (alias: --allow-hidden) to suppress this notice."
        )
    return res


@cisternal.tool(
    registry="bathos-cli",
    name="defect_declare",
    cli_group="instrument",
    cli_name="declare-defect",
)
def defect_declare_tool(
    package: str,
    defect_id: str,
    introduced: str = "",
    fixed: str = "",
    commit_introduced: str = "",
    commit_fixed: str = "",
    kind: str = "defect",
    severity: str = "void",
    hide_inferred: bool = False,
    revision: int = 1,
    predicate: str = "",
    summary: str = "",
    evidence: str = "",
    user_scope: bool = False,
    catalog_dir: str = "",
    project_root: str | None = None,
) -> dict:
    """Declare an instrument defect or estimand change in instrument registry.

    Args:
        package: Package name (e.g. aminx, asr)
        defect_id: Defect identifier (e.g. AMINX-2026-001)
        introduced: PyPI version introduced
        fixed: PyPI version fixed
        commit_introduced: Git commit introduced
        commit_fixed: Git commit fixed
        kind: defect | estimand_change
        severity: void | suspect
        hide_inferred: OD-1 opt-in to void inferred matches
        revision: Integer revision
        predicate: SQL condition string, e.g. sample_s > 1
        summary: Human description
        evidence: Evidence reference
        user_scope: Store in user registry instead of project
        catalog_dir: Optional catalog directory
        project_root: Project root directory (empty = resolve from MCP root/env/cwd)
    """
    from datetime import UTC, datetime

    _ = catalog_dir
    import tomlkit

    if user_scope:
        xdg_config = os.environ.get("XDG_CONFIG_HOME")
        inst_dir = (
            Path(xdg_config) / "bathos" / "instruments"
            if xdg_config
            else Path.home() / ".config" / "bathos" / "instruments"
        )
    else:
        ws = _resolve_live_workspace_root(project_root, require_repo_or_config=True)
        inst_dir = ws / ".bth" / "instruments"

    inst_dir.mkdir(parents=True, exist_ok=True)
    target_file = inst_dir / f"{package}.toml"

    entry_data = {
        "id": defect_id,
        "revision": revision,
        "kind": kind,
        "severity": severity,
        "hide_inferred": hide_inferred,
        "summary": summary,
        "evidence": evidence,
        "declared_at": datetime.now(UTC).isoformat(),
        "declared_by": os.environ.get("USER", "unknown"),
    }
    ranges = []
    if introduced or fixed:
        evs = []
        if introduced:
            evs.append({"introduced": introduced})
        if fixed:
            evs.append({"fixed": fixed})
        ranges.append({"type": "ECOSYSTEM", "events": evs})
    if commit_introduced or commit_fixed:
        evs = []
        if commit_introduced:
            evs.append({"introduced": commit_introduced})
        if commit_fixed:
            evs.append({"fixed": commit_fixed})
        ranges.append({"type": "GIT", "events": evs})
    if ranges:
        entry_data["ranges"] = ranges
    if predicate:
        entry_data["predicate"] = {"condition": predicate}

    if target_file.is_file():
        doc = tomlkit.loads(target_file.read_text(encoding="utf-8"))
        entries = doc.get("entries", [])
        replaced = False
        for i, existing in enumerate(entries):
            if existing.get("id") == defect_id:
                entries[i] = entry_data
                replaced = True
                break
        if not replaced:
            entries.append(entry_data)
        doc["entries"] = entries
    else:
        doc = tomlkit.document()
        doc["schema_version"] = "1.0.0"
        doc["package"] = package
        doc["ecosystem"] = (
            "GIT" if (commit_introduced or commit_fixed) and not (introduced or fixed) else "PyPI"
        )
        doc["entries"] = [entry_data]

    target_file.write_text(tomlkit.dumps(doc), encoding="utf-8")
    return {
        "status": "declared",
        "file": str(target_file),
        "package": package,
        "defect_id": defect_id,
        "revision": revision,
    }


@cisternal.tool(registry="bathos", name="defect_declare")
@traced_tool
@require_write_token
async def mcp_defect_declare_tool(
    package: str,
    defect_id: str,
    introduced: str = "",
    fixed: str = "",
    commit_introduced: str = "",
    commit_fixed: str = "",
    kind: str = "defect",
    severity: str = "void",
    hide_inferred: bool = False,
    revision: int = 1,
    predicate: str = "",
    summary: str = "",
    evidence: str = "",
    user_scope: bool = False,
    catalog_dir: str = "",
    project_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    return defect_declare_tool(
        package=package,
        defect_id=defect_id,
        introduced=introduced,
        fixed=fixed,
        commit_introduced=commit_introduced,
        commit_fixed=commit_fixed,
        kind=kind,
        severity=severity,
        hide_inferred=hide_inferred,
        revision=revision,
        predicate=predicate,
        summary=summary,
        evidence=evidence,
        user_scope=user_scope,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli",
    name="defect_list",
    cli_group="instrument",
    cli_name="list-defects",
)
def defect_list_tool(
    package: str = "",
    catalog_dir: str = "",
    project_root: str | None = None,
) -> dict:
    """List declared instrument defects across registries."""
    _ = catalog_dir
    from bathos.version_resolver import load_instrument_registries

    ws = _resolve_live_workspace_root(project_root, require_repo_or_config=True)
    registries = load_instrument_registries(ws)
    defects = []
    for pkg_name, reg in registries.items():
        if package and pkg_name != package:
            continue
        for e in reg.entries:
            defects.append(
                {
                    "package": pkg_name,
                    "defect_id": e.id,
                    "revision": e.revision,
                    "kind": e.kind,
                    "severity": e.severity,
                    "hide_inferred": e.hide_inferred,
                    "description": e.description,
                    "ranges": [
                        {"type": r.type, "introduced": r.introduced, "fixed": r.fixed}
                        for r in e.ranges
                    ],
                    "predicate": e.predicate.condition if e.predicate else None,
                }
            )
    return {"defects": defects, "count": len(defects)}


@cisternal.tool(registry="bathos", name="defect_list")
@traced_tool
async def mcp_defect_list_tool(
    package: str = "",
    catalog_dir: str = "",
    project_root: str | None = None,
) -> dict:
    return defect_list_tool(package=package, catalog_dir=catalog_dir, project_root=project_root)


# ── Findings & Supersession (spec 261106 Phase 2) ───────────────────────────


@cisternal.tool(
    registry="bathos-cli", name="finding_create", cli_group="findings", cli_name="create"
)
def finding_create_tool(
    question_slug: str,
    question: str,
    answer: str,
    supporting_runs: list[str] | None = None,
    status: str = "tentative",
    supersedes: str = "",
    reopen_reason: str = "",
    allow_mixed_estimand: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    from bathos.findings import create_finding

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    finding = create_finding(
        question_slug=question_slug,
        question=question,
        answer=answer,
        supporting_runs=supporting_runs,
        status=status,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        allow_mixed_estimand=allow_mixed_estimand,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    return {
        "ok": True,
        "finding": finding.to_dict(),
        "message": f"Created finding {finding.id} ({finding.active_status or finding.status})",
    }


@cisternal.tool(registry="bathos", name="finding_create")
@traced_tool
@require_write_token
async def mcp_finding_create_tool(
    question_slug: str,
    question: str,
    answer: str,
    supporting_runs: list[str] | None = None,
    status: str = "tentative",
    supersedes: str = "",
    reopen_reason: str = "",
    allow_mixed_estimand: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    return finding_create_tool(
        question_slug=question_slug,
        question=question,
        answer=answer,
        supporting_runs=supporting_runs,
        status=status,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        allow_mixed_estimand=allow_mixed_estimand,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="finding_update", cli_group="findings", cli_name="update"
)
def finding_update_tool(
    slug_or_id: str,
    status: str = "",
    answer: str = "",
    supporting_runs: list[str] | None = None,
    allow_mixed_estimand: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    from bathos.findings import update_finding

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    finding = update_finding(
        slug_or_id=slug_or_id,
        status=status or None,
        answer=answer or None,
        supporting_runs=supporting_runs,
        allow_mixed_estimand=allow_mixed_estimand,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    return {
        "ok": True,
        "finding": finding.to_dict(),
        "message": f"Updated finding {finding.id} ({finding.active_status or finding.status})",
    }


@cisternal.tool(registry="bathos", name="finding_update")
@traced_tool
@require_write_token
async def mcp_finding_update_tool(
    slug_or_id: str,
    status: str = "",
    answer: str = "",
    supporting_runs: list[str] | None = None,
    allow_mixed_estimand: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    return finding_update_tool(
        slug_or_id=slug_or_id,
        status=status,
        answer=answer,
        supporting_runs=supporting_runs,
        allow_mixed_estimand=allow_mixed_estimand,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="finding_get", cli_group="findings", cli_name="get")
def finding_get_tool(
    slug_or_id: str,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    from bathos.findings import get_finding

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    finding = get_finding(
        slug_or_id,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    d = finding.to_dict()
    banners = list(d.get("supersession_banners") or [])
    claims = list(d.get("superseded_claims") or [])
    banner_prefix = "\n".join(b["banner_text"] for b in banners if b.get("banner_text"))
    base_msg = f"{d['question_slug']}: {d['status']} -> {d['answer']}"
    msg = f"{banner_prefix}\n{base_msg}" if banner_prefix else base_msg
    return {
        "ok": True,
        "finding": d,
        "supersession_banners": banners,
        "superseded_claims": claims,
        "is_superseded": bool(banners),
        "message": msg,
    }


@cisternal.tool(registry="bathos", name="finding_get")
@traced_tool
async def mcp_finding_get_tool(
    slug_or_id: str,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    return finding_get_tool(
        slug_or_id=slug_or_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="finding_list", cli_group="findings", cli_name="list")
def finding_list_tool(
    status: str = "",
    include_superseded: bool = False,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    from bathos.findings import list_findings

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    findings = list_findings(
        status=status,
        include_superseded=include_superseded,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    rows = [f.to_dict() for f in findings]
    all_banners: list[dict] = []
    seen_banners: set[tuple[str, str, tuple[str, ...]]] = set()
    all_claims: list[str] = []
    for row in rows:
        for b in row.get("supersession_banners") or []:
            key = (
                str(b.get("parent_id", "")),
                str(b.get("addendum_id", "")),
                tuple(b.get("supersedes_claim", []) or ()),
            )
            if key not in seen_banners:
                seen_banners.add(key)
                all_banners.append(b)
        for c in row.get("superseded_claims") or []:
            if c not in all_claims:
                all_claims.append(c)

    msg = f"Found {len(rows)} findings"
    if all_banners:
        banner_lines = "\n".join(b["banner_text"] for b in all_banners if b.get("banner_text"))
        if banner_lines:
            msg = f"{msg}\n{banner_lines}"

    return {
        "ok": True,
        "findings": rows,
        "count": len(rows),
        "supersession_banners": all_banners,
        "superseded_claims": all_claims,
        "is_superseded": bool(all_banners),
        "message": msg,
    }


@cisternal.tool(registry="bathos", name="finding_list")
@traced_tool
async def mcp_finding_list_tool(
    status: str = "",
    include_superseded: bool = False,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    return finding_list_tool(
        status=status,
        include_superseded=include_superseded,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="supersede_edge_add", cli_group="supersede", cli_name="add"
)
def supersede_edge_add_tool(
    entity_type: str,
    entity_id: str,
    superseded_by_type: str,
    superseded_by_id: str,
    reason: str,
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    from bathos.supersession import add_supersession_edge

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    edge = add_supersession_edge(
        entity_type=entity_type,
        entity_id=entity_id,
        superseded_by_type=superseded_by_type,
        superseded_by_id=superseded_by_id,
        reason=reason,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    return {
        "ok": True,
        "edge": edge.to_dict(),
        "message": f"Recorded supersession edge {edge.id}",
    }


@cisternal.tool(registry="bathos", name="supersede_edge_add")
@traced_tool
@require_write_token
async def mcp_supersede_edge_add_tool(
    entity_type: str,
    entity_id: str,
    superseded_by_type: str,
    superseded_by_id: str,
    reason: str,
    catalog_dir: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    return supersede_edge_add_tool(
        entity_type=entity_type,
        entity_id=entity_id,
        superseded_by_type=superseded_by_type,
        superseded_by_id=superseded_by_id,
        reason=reason,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="session_start", cli_name="session-start")
def session_start_tool(
    byte_cap: int = 2048,
    catalog_dir: str = "",
    project_root: str = "",
    include_branches: bool = True,
    include_avenues: bool = True,
) -> dict:
    from bathos.session_start import generate_session_start_cache

    ws = _require_project_root(project_root)
    res = generate_session_start_cache(
        catalog_dir=_get_catalog_dir(catalog_dir or None, project_root=ws),
        workspace_root=ws,
        byte_cap=byte_cap,
        include_branches=include_branches,
        include_avenues=include_avenues,
    )
    return {"ok": True, **res}


@cisternal.tool(registry="bathos", name="session_start")
@traced_tool
async def mcp_session_start_tool(
    byte_cap: int = 2048,
    catalog_dir: str = "",
    project_root: str = "",
    include_branches: bool = True,
    include_avenues: bool = True,
) -> dict:
    return session_start_tool(
        byte_cap=byte_cap,
        catalog_dir=catalog_dir,
        project_root=project_root,
        include_branches=include_branches,
        include_avenues=include_avenues,
    )


# ── Closure Register (#3350) ──────────────────────────────────────────────────


def _parse_avenue_scope_param(scope: str | dict[str, Any] | None) -> dict[str, Any] | None:
    if scope is None or scope == "":
        return None
    if isinstance(scope, dict):
        return scope
    from bathos.errors import AvenueValidationError

    try:
        parsed = json.loads(scope)
    except json.JSONDecodeError as exc:
        raise AvenueValidationError(f"Invalid JSON for --scope: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AvenueValidationError("--scope JSON must decode to an object/table")
    return parsed


@cisternal.tool(registry="bathos-cli", name="avenue_record", cli_group="avenue", cli_name="record")
def avenue_record_tool(
    id: str,
    title: str,
    status: str,
    scope: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str = "",
    evidence_strength: str = "none",
    reopen_condition: str = "",
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    supersedes: str = "",
    reopen_reason: str = "",
    declared_by: str = "",
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Record a new research avenue in .bth/closures.toml."""
    from bathos.closures import record_avenue

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    rec = record_avenue(
        id=id,
        title=title,
        status=status,
        scope=_parse_avenue_scope_param(scope),
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_notes=scope_notes,
        limiting_mechanism=limiting_mechanism,
        evidence_strength=evidence_strength,
        reopen_condition=reopen_condition,
        run_ids=run_ids,
        finding_ids=finding_ids,
        verdict_ids=verdict_ids,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        declared_by=declared_by or None,
        check_links=check_links,
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    return {
        "ok": True,
        "avenue": rec.to_dict(),
        "message": f"Recorded avenue '{rec.id}' ({rec.status})",
    }


@cisternal.tool(registry="bathos", name="avenue_record")
@traced_tool
@require_write_token
async def mcp_avenue_record_tool(
    id: str,
    title: str,
    status: str,
    scope: dict[str, Any] | str | None = None,
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str = "",
    evidence_strength: str = "none",
    reopen_condition: str = "",
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    supersedes: str = "",
    reopen_reason: str = "",
    declared_by: str = "",
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record a new research avenue in .bth/closures.toml."""
    scope_str = json.dumps(scope) if isinstance(scope, dict) else (scope or "")
    return avenue_record_tool(
        id=id,
        title=title,
        status=status,
        scope=scope_str,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_notes=scope_notes,
        limiting_mechanism=limiting_mechanism,
        evidence_strength=evidence_strength,
        reopen_condition=reopen_condition,
        run_ids=run_ids,
        finding_ids=finding_ids,
        verdict_ids=verdict_ids,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        declared_by=declared_by,
        check_links=check_links,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="avenue_update", cli_group="avenue", cli_name="update")
def avenue_update_tool(
    id: str,
    title: str = "",
    status: str = "",
    scope: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str | None = None,
    evidence_strength: str = "",
    reopen_condition: str | None = None,
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    add_run_ids: list[str] | None = None,
    add_finding_ids: list[str] | None = None,
    add_verdict_ids: list[str] | None = None,
    supersedes: str | None = None,
    reopen_reason: str = "",
    declared_by: str = "",
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Update an existing research avenue in .bth/closures.toml."""
    from bathos.closures import update_avenue

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    rec = update_avenue(
        id,
        title=title or None,
        status=status or None,
        scope=_parse_avenue_scope_param(scope),
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_notes=scope_notes,
        limiting_mechanism=limiting_mechanism,
        evidence_strength=evidence_strength or None,
        reopen_condition=reopen_condition,
        run_ids=run_ids,
        finding_ids=finding_ids,
        verdict_ids=verdict_ids,
        add_run_ids=add_run_ids,
        add_finding_ids=add_finding_ids,
        add_verdict_ids=add_verdict_ids,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        declared_by=declared_by or None,
        check_links=check_links,
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    return {
        "ok": True,
        "avenue": rec.to_dict(),
        "message": f"Updated avenue '{rec.id}' ({rec.status})",
    }


@cisternal.tool(registry="bathos", name="avenue_update")
@traced_tool
@require_write_token
async def mcp_avenue_update_tool(
    id: str,
    title: str = "",
    status: str = "",
    scope: dict[str, Any] | str | None = None,
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_notes: str = "",
    limiting_mechanism: str | None = None,
    evidence_strength: str = "",
    reopen_condition: str | None = None,
    run_ids: list[str] | None = None,
    finding_ids: list[str] | None = None,
    verdict_ids: list[str] | None = None,
    add_run_ids: list[str] | None = None,
    add_finding_ids: list[str] | None = None,
    add_verdict_ids: list[str] | None = None,
    supersedes: str | None = None,
    reopen_reason: str = "",
    declared_by: str = "",
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Update an existing research avenue in .bth/closures.toml."""
    scope_str = json.dumps(scope) if isinstance(scope, dict) else (scope or "")
    return avenue_update_tool(
        id=id,
        title=title,
        status=status,
        scope=scope_str,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_notes=scope_notes,
        limiting_mechanism=limiting_mechanism,
        evidence_strength=evidence_strength,
        reopen_condition=reopen_condition,
        run_ids=run_ids,
        finding_ids=finding_ids,
        verdict_ids=verdict_ids,
        add_run_ids=add_run_ids,
        add_finding_ids=add_finding_ids,
        add_verdict_ids=add_verdict_ids,
        supersedes=supersedes,
        reopen_reason=reopen_reason,
        declared_by=declared_by,
        check_links=check_links,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="avenue_reopen", cli_group="avenue", cli_name="reopen")
def avenue_reopen_tool(
    id: str,
    reason: str = "",
    status: str = "UNTESTED",
    scope_note: str = "",
    new_run_ids: list[str] | None = None,
    declared_by: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Explicitly reopen a closed or void avenue with a required falsification reason."""
    from bathos.closures import reopen_avenue

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    rec = reopen_avenue(
        id,
        reason=reason,
        status=status,
        scope_note=scope_note,
        new_run_ids=new_run_ids,
        declared_by=declared_by or None,
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    return {
        "ok": True,
        "avenue": rec.to_dict(),
        "message": f"Reopened avenue '{rec.id}' -> {rec.status}",
    }


@cisternal.tool(registry="bathos", name="avenue_reopen")
@traced_tool
@require_write_token
async def mcp_avenue_reopen_tool(
    id: str,
    reason: str = "",
    status: str = "UNTESTED",
    scope_note: str = "",
    new_run_ids: list[str] | None = None,
    declared_by: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Explicitly reopen a closed or void avenue with a required falsification reason."""
    return avenue_reopen_tool(
        id=id,
        reason=reason,
        status=status,
        scope_note=scope_note,
        new_run_ids=new_run_ids,
        declared_by=declared_by,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="avenue_show", cli_group="avenue", cli_name="show")
def avenue_show_tool(
    id: str,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Show a single avenue record with history and read-time effective_validity."""
    from bathos.closures import get_avenue

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    rec = get_avenue(
        id,
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    d = rec.to_dict()
    return {
        "ok": True,
        "avenue": d,
        "message": f"{d['id']}: {d['status']} [validity={d['effective_validity']}] — {d['title']}",
    }


@cisternal.tool(registry="bathos", name="avenue_show")
@traced_tool
async def mcp_avenue_show_tool(
    id: str,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Show a single avenue record with history and read-time effective_validity."""
    return avenue_show_tool(id=id, project_root=project_root, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos-cli", name="avenue_list", cli_group="avenue", cli_name="list")
def avenue_list_tool(
    status: str = "",
    strength: str = "",
    needs_recheck_only: bool = False,
    weak_only: bool = False,
    include_untested: bool = True,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """List registered avenues with dynamic validity status and counts by status."""
    from bathos.closures import list_avenues

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    all_records = list_avenues(
        check_validity=True,
        include_untested=True,
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    counts_by_status: dict[str, int] = {}
    weak_closure_count = 0
    for av in all_records:
        counts_by_status[av.status] = counts_by_status.get(av.status, 0) + 1
        if av.weak_closure:
            weak_closure_count += 1

    filtered = [
        av
        for av in all_records
        if (include_untested or av.status != "UNTESTED")
        and (not status or av.status == status)
        and (not strength or av.evidence_strength == strength)
        and (not needs_recheck_only or av.effective_validity == "needs_recheck")
        and (not weak_only or av.weak_closure)
    ]
    rows = [av.to_dict() for av in filtered]
    return {
        "ok": True,
        "avenues": rows,
        "count": len(rows),
        "weak_closure_count": weak_closure_count,
        "counts_by_status": counts_by_status,
        "message": f"Found {len(rows)} avenue(s)",
    }


@cisternal.tool(registry="bathos", name="avenue_list")
@traced_tool
async def mcp_avenue_list_tool(
    status: str = "",
    strength: str = "",
    needs_recheck_only: bool = False,
    weak_only: bool = False,
    include_untested: bool = True,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """List registered avenues with dynamic validity status and counts by status."""
    return avenue_list_tool(
        status=status,
        strength=strength,
        needs_recheck_only=needs_recheck_only,
        weak_only=weak_only,
        include_untested=include_untested,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(
    registry="bathos-cli", name="avenue_validate", cli_group="avenue", cli_name="validate"
)
def avenue_validate_tool(
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Validate .bth/closures.toml schema, supersedes acyclicity, and optional links."""
    from bathos.closures import validate_closures

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    report = validate_closures(
        workspace_root=ws,
        check_links=check_links,
        catalog_dir=cat_dir,
    )
    out = report.to_dict()
    if not report.ok:
        out["error_code"] = BathosErrorCode.AVENUE_VALIDATION_ERROR.value
    else:
        out["message"] = (
            f"Closures valid ({report.count} avenue(s), {len(report.warnings)} warning(s))"
        )
    return out


@cisternal.tool(registry="bathos", name="avenue_validate")
@traced_tool
async def mcp_avenue_validate_tool(
    check_links: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Validate .bth/closures.toml schema, supersedes acyclicity, and optional links."""
    return avenue_validate_tool(
        check_links=check_links,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(
    registry="bathos-cli", name="direction_check", cli_group="direction", cli_name="check"
)
def direction_check_tool(
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    strict: bool = False,
) -> dict:
    """Check headroom-gate-before-screen and project direction health read-only."""
    from bathos.direction import _resolve_project_slug, _resolve_root, check_headroom_before_screen
    from bathos.errors import EXCEPTION_TO_CODE, BathosError

    resolved_root = _require_project_root(project_root)
    ws_root = _resolve_root(resolved_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=resolved_root)
    slug = (
        project_slug
        or _resolve_project_slug(ws_root)
        or _get_project_slug(project_root=resolved_root)
    )
    try:
        res = check_headroom_before_screen(
            project_slug=slug,
            target_metric=target_metric,
            metric_role=metric_role,
            end_metric=end_metric,
            headroom_run_id=headroom_run_id,
            headroom_waiver=headroom_waiver,
            headroom_waiver_owner=headroom_waiver_owner,
            catalog_dir=cat_dir,
            workspace_root=ws_root,
            strict=True if strict else None,
        )
        return {"ok": True, "project_slug": slug, **res}
    except BathosError as exc:
        code = getattr(exc, "code", None) or EXCEPTION_TO_CODE.get(
            type(exc).__name__, BathosErrorCode.INTERNAL
        )
        return {
            "ok": False,
            "error": str(exc) or type(exc).__name__,
            "error_code": code.value if isinstance(code, Enum) else str(code),
            "resolution_hint": RESOLUTION_HINTS.get(code, "")
            if isinstance(code, BathosErrorCode)
            else "",
        }


@cisternal.tool(registry="bathos", name="direction_check")
@traced_tool
async def mcp_direction_check_tool(
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    strict: bool = False,
) -> dict:
    """Check headroom-gate-before-screen and project direction health read-only."""
    return direction_check_tool(
        project_root=project_root,
        catalog_dir=catalog_dir,
        project_slug=project_slug,
        target_metric=target_metric,
        metric_role=metric_role,
        end_metric=end_metric,
        headroom_run_id=headroom_run_id,
        headroom_waiver=headroom_waiver,
        headroom_waiver_owner=headroom_waiver_owner,
        strict=strict,
    )


@cisternal.tool(
    registry="bathos-cli", name="direction_unrun_arms", cli_group="direction", cli_name="unrun-arms"
)
def direction_unrun_arms_tool(
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    avenue_id: str = "",
    campaign_id: str = "",
) -> dict:
    """Scan built-but-unrun arms and stale open sibling campaigns read-only."""
    from bathos.direction import scan_unrun_arms_and_stale_campaigns

    ws_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws_root)
    res = scan_unrun_arms_and_stale_campaigns(
        project_root=ws_root,
        catalog_dir=cat_dir,
        project_slug=project_slug or None,
        avenue_id=avenue_id or None,
        campaign_id=campaign_id or None,
    )
    return {"ok": True, **res}


@cisternal.tool(registry="bathos", name="direction_unrun_arms")
@traced_tool
async def mcp_direction_unrun_arms_tool(
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    avenue_id: str = "",
    campaign_id: str = "",
) -> dict:
    """Scan built-but-unrun arms and stale open sibling campaigns read-only."""
    return direction_unrun_arms_tool(
        project_root=project_root,
        catalog_dir=catalog_dir,
        project_slug=project_slug,
        avenue_id=avenue_id,
        campaign_id=campaign_id,
    )


@cisternal.tool(
    registry="bathos-cli", name="direction_rollup", cli_group="direction", cli_name="rollup"
)
def direction_rollup_tool(
    avenue_id: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Roll up campaigns, runs, unrun arms, stale siblings, and circling per avenue read-only."""
    from bathos.direction import build_avenue_rollup, list_avenue_rollups

    ws_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws_root)
    if avenue_id.strip():
        rollup = build_avenue_rollup(avenue_id.strip(), project_root=ws_root, catalog_dir=cat_dir)
        return {"ok": True, "avenue": rollup}
    rollups = list_avenue_rollups(project_root=ws_root, catalog_dir=cat_dir)
    return {"ok": True, "avenues": rollups, "count": len(rollups)}


@cisternal.tool(registry="bathos", name="direction_rollup")
@traced_tool
async def mcp_direction_rollup_tool(
    avenue_id: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Roll up campaigns, runs, unrun arms, stale siblings, and circling per avenue read-only."""
    return direction_rollup_tool(
        avenue_id=avenue_id,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(
    registry="bathos-cli", name="direction_bind", cli_group="direction", cli_name="bind"
)
def direction_bind_tool(
    campaign_id: str,
    avenue_id: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    is_headroom_campaign: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Bind or update direction metadata for an existing campaign after headroom/circling checks."""
    from bathos.campaigns import connect_catalog_db, get_campaign
    from bathos.direction import (
        AVENUE_ID_RE,
        DirectionCampaignRecord,
        _resolve_project_slug,
        _resolve_root,
        check_avenue_circling_before_create,
        check_headroom_before_screen,
        load_direction_record,
        save_direction_record,
    )
    from bathos.errors import EXCEPTION_TO_CODE, BathosError

    if not campaign_id.strip():
        return {
            "ok": False,
            "error": "campaign_id parameter is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    resolved_root = _require_project_root(project_root)
    ws_root = _resolve_root(resolved_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=resolved_root)
    db = connect_catalog_db(cat_dir, read_only=True)
    try:
        camp = get_campaign(db, campaign_id.strip(), catalog_dir=cat_dir)
        if camp is None:
            return {
                "ok": False,
                "error": f"Campaign '{campaign_id}' not found",
                "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
            }
        existing = load_direction_record(camp.id, cat_dir) or DirectionCampaignRecord(
            campaign_id=camp.id,
            project_slug=camp.project_slug or _resolve_project_slug(ws_root),
            created_at=camp.started_at,
        )
        eff_avenue = avenue_id.strip() or existing.avenue_id
        if eff_avenue and not AVENUE_ID_RE.fullmatch(eff_avenue):
            return {
                "ok": False,
                "error": f"avenue_id {eff_avenue!r} must match {AVENUE_ID_RE.pattern}",
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        eff_target = target_metric.strip() or existing.target_metric
        eff_role = metric_role.strip() or existing.metric_role
        if eff_role not in ("", "intermediate", "end"):
            return {
                "ok": False,
                "error": f"metric_role must be '', 'intermediate', or 'end', got {eff_role!r}",
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        eff_end = end_metric.strip() or existing.end_metric
        eff_hr = headroom_run_id.strip() or existing.headroom_run_id
        eff_waiver = headroom_waiver.strip() or existing.headroom_waiver
        eff_owner = headroom_waiver_owner.strip() or existing.headroom_waiver_owner
        eff_scope = dict(existing.scope)
        if scope_n.strip():
            eff_scope["n"] = int(scope_n.strip()) if scope_n.strip().isdigit() else scope_n.strip()
        if scope_model.strip():
            eff_scope["model"] = scope_model.strip()
        if scope_regime.strip():
            eff_scope["regime"] = scope_regime.strip()
        eff_change = scope_change.strip() or existing.scope_change

        try:
            hr_res = check_headroom_before_screen(
                project_slug=existing.project_slug or camp.project_slug or "",
                target_metric=eff_target,
                metric_role=eff_role,
                end_metric=eff_end,
                headroom_run_id=eff_hr,
                headroom_waiver=eff_waiver,
                headroom_waiver_owner=eff_owner,
                catalog_dir=cat_dir,
                workspace_root=ws_root,
                db=db,
                exclude_campaign_id=camp.id,
            )
            check_avenue_circling_before_create(
                avenue_id=eff_avenue,
                mode=camp.mode,
                target_metric=eff_target,
                scope_n=eff_scope.get("n"),
                scope_model=str(eff_scope.get("model", "") or ""),
                scope_regime=str(eff_scope.get("regime", "") or ""),
                scope_change=eff_change,
                project_root=ws_root,
                catalog_dir=cat_dir,
                db=db,
            )
        except BathosError as exc:
            code = getattr(exc, "code", None) or EXCEPTION_TO_CODE.get(
                type(exc).__name__, BathosErrorCode.INTERNAL
            )
            return {
                "ok": False,
                "error": str(exc) or type(exc).__name__,
                "error_code": code.value if isinstance(code, Enum) else str(code),
                "resolution_hint": RESOLUTION_HINTS.get(code, "")
                if isinstance(code, BathosErrorCode)
                else "",
            }

        rec = DirectionCampaignRecord(
            campaign_id=camp.id,
            project_slug=existing.project_slug or camp.project_slug or "",
            avenue_id=eff_avenue,
            target_metric=eff_target,
            metric_role=eff_role,
            end_metric=eff_end,
            headroom_run_id=eff_hr,
            headroom_waiver=eff_waiver,
            headroom_waiver_owner=eff_owner,
            scope=eff_scope,
            scope_change=eff_change,
            is_headroom_campaign=is_headroom_campaign or existing.is_headroom_campaign,
            created_at=existing.created_at or camp.started_at,
        )
        saved_path = save_direction_record(rec, cat_dir)
        return {
            "ok": True,
            "record": rec.to_dict(),
            "path": str(saved_path),
            "warnings": hr_res.get("warnings", []),
        }
    finally:
        if db is not None:
            db.close()


@cisternal.tool(registry="bathos", name="direction_bind")
@traced_tool
@require_write_token
async def mcp_direction_bind_tool(
    campaign_id: str,
    avenue_id: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    is_headroom_campaign: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Bind or update direction metadata for an existing campaign after headroom/circling checks."""
    return direction_bind_tool(
        campaign_id=campaign_id,
        avenue_id=avenue_id,
        target_metric=target_metric,
        metric_role=metric_role,
        end_metric=end_metric,
        headroom_run_id=headroom_run_id,
        headroom_waiver=headroom_waiver,
        headroom_waiver_owner=headroom_waiver_owner,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_change=scope_change,
        is_headroom_campaign=is_headroom_campaign,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="archive_sweep", cli_name="archive-sweep")
def archive_sweep_tool(
    dry_run: bool = True,
    age_days: int = 90,
    proposal_path: str = "",
    apply: bool = False,
    doc_store: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Scan workspace for stale/void items, emit sweep proposal, or apply approved proposal."""
    from bathos.archive_sweep import archive_sweep

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return archive_sweep(
        dry_run=dry_run,
        age_days=age_days,
        proposal_path=proposal_path,
        apply=apply,
        doc_store=doc_store,
        project_root=str(ws),
        catalog_dir=str(cat_dir),
    )


archive_sweep_tool.__annotations__["proposal_path"] = Annotated[
    str, cyclopts.Parameter(name=["--proposal-path", "--proposal"])
]


@cisternal.tool(registry="bathos", name="archive_sweep")
@traced_tool
@require_write_token_when_applying
async def mcp_archive_sweep_tool(
    dry_run: bool = True,
    age_days: int = 90,
    proposal_path: str = "",
    apply: bool = False,
    doc_store: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token_when_applying
) -> dict:
    """Scan workspace for stale/void items, emit sweep proposal, or apply approved proposal."""
    return archive_sweep_tool(
        dry_run=dry_run,
        age_days=age_days,
        proposal_path=proposal_path,
        apply=apply,
        doc_store=doc_store,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(
    registry="bathos-cli", name="telemetry_rotate", cli_group="telemetry", cli_name="rotate"
)
def telemetry_rotate_tool(
    max_size_mb: int = 10,
    max_age_days: int = 30,
    dry_run: bool = False,
    catalog_dir: str = "",
) -> dict:
    """Rotate diagnostic telemetry log files in ~/.bth/catalog/logs/ into compressed .jsonl.zst archives."""
    from bathos.telemetry import telemetry_rotate

    return telemetry_rotate(
        catalog_dir=catalog_dir or None,
        max_size_mb=max_size_mb,
        max_age_days=max_age_days,
        dry_run=dry_run,
    )


@cisternal.tool(registry="bathos", name="telemetry_rotate")
@traced_tool
@require_write_token
async def mcp_telemetry_rotate_tool(
    max_size_mb: int = 10,
    max_age_days: int = 30,
    dry_run: bool = False,
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Rotate diagnostic telemetry log files in ~/.bth/catalog/logs/ into compressed .jsonl.zst archives."""
    return telemetry_rotate_tool(
        max_size_mb=max_size_mb,
        max_age_days=max_age_days,
        dry_run=dry_run,
        catalog_dir=catalog_dir,
    )


# ============================================================================
# Read-back / query API (S1) — bathos.readback adapter
#
# resolve_pin / read_campaign_report / read_figure_manifest are REAL (wrap existing
# catalog + disk readers). figure_lookup is now REAL too, backed by the S2 sidecar
# anchor store (bathos.anchor, item 3483). query_attestation is now REAL too, backed by
# the S4 attestation sidecar store (bathos.attestation, item 3492) — see below.
# get_trust_state / list_candidates are now REAL too, backed by the durable trust
# ledger (bathos.trust_ledger, S3, item 3491) — see bathos.readback module docstring.
# ============================================================================


@cisternal.tool(
    registry="bathos-cli", name="resolve_pin", cli_group="query", cli_name="resolve-pin"
)
def resolve_pin_tool(
    run_id: str = "",
    output_path: str = "",
    catalog_dir: str = "",
) -> dict:
    """Resolve a run_id + output_path pin to content_hash/trust_state/freshness.

    Args:
        run_id: Run ID that produced (or is expected to produce) the output.
        output_path: Path to the output file, as recorded in the run.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with content_hash, trust_state, fresh (plus run_id/output_path echoed back).
    """
    if not run_id:
        return {"error": "run_id is required"}
    if not output_path:
        return {"error": "output_path is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        pin = readback_resolve_pin(cat_dir, run_id, output_path)
    except CatalogError as e:
        return {"error": str(e)}
    return dataclasses.asdict(pin)


@cisternal.tool(
    registry="bathos-cli", name="get_trust_state", cli_group="query", cli_name="trust-state"
)
def get_trust_state_tool(
    content_hash: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up the trust_state (unknown/candidate/promoted) of a product by content_hash.

    REAL as of seam S3 (bathos.trust_ledger, backlog item 3491) — see
    bathos.readback.get_trust_state's docstring for the 3-state model.

    Args:
        content_hash: Content hash of the product to look up.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with content_hash and trust_state.
    """
    if not content_hash:
        return {"error": "content_hash is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    return {
        "content_hash": content_hash,
        "trust_state": str(readback_get_trust_state(cat_dir, content_hash)),
    }


@cisternal.tool(
    registry="bathos-cli", name="query_attestation", cli_group="query", cli_name="attestation"
)
def query_attestation_tool(
    content_hash: str = "",
    min_strength: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up a verdict-checked attestation for a product by content_hash.

    REAL as of seam S4 (bathos.attestation, backlog item 3492): backed by the
    attestation sidecar kind (oracle_match / repro_floor). Returns attestation=None
    unless a matching-strength PASS attestation has been registered (WARN/FAIL
    attestations are present in the catalog but never satisfy this query) — see
    bathos.readback.query_attestation docstring.

    Args:
        content_hash: Content hash of the attested product.
        min_strength: Minimum required certification strength ('oracle_match' or
            'repro_floor'); empty = no minimum.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with content_hash and attestation (None if no qualifying PASS exists).
    """
    if not content_hash:
        return {"error": "content_hash is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    attestation = readback_query_attestation(cat_dir, content_hash, min_strength or None)
    return {"content_hash": content_hash, "attestation": attestation}


def read_campaign_report_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read the campaign_report.json sidecar for a campaign.

    Real: wraps CampaignReport.read_report (previously Python-only, no tool surface).

    Args:
        campaign_id: Full campaign ID (must match the sidecar directory name exactly).
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with the campaign report fields, or an error if not yet emitted.
    """
    if not campaign_id:
        return {"error": "campaign_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        report = readback_read_campaign_report(cat_dir, campaign_id)
    except FileNotFoundError as e:
        return {"error": str(e)}
    return report.model_dump()


def read_figure_manifest_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read the figure_manifest.json sidecar for a campaign.

    Real: wraps FigureManifest.read_manifest (previously Python-only, no tool surface).

    Args:
        campaign_id: Full campaign ID (must match the sidecar directory name exactly).
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with the figure manifest fields, or an error if not yet emitted.
    """
    if not campaign_id:
        return {"error": "campaign_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        manifest = readback_read_figure_manifest(cat_dir, campaign_id)
    except FileNotFoundError as e:
        return {"error": str(e)}
    return manifest.model_dump()


@cisternal.tool(registry="bathos-cli", name="figure_lookup", cli_group="query", cli_name="figures")
def figure_lookup_tool(
    asset_sha256: str = "",
    input_hash: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up figure registry entries by asset_sha256 or input_hash.

    REAL as of seam S2 (bathos.anchor, item 3483): backed by the generic sidecar
    anchor store, filtered to kind="figure". Returns [] until a producer anchors a
    matching figure — see bathos.readback.figure_lookup docstring.

    Args:
        asset_sha256: Anchor key of the rendered figure asset.
        input_hash: Content hash of the underlying data product.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with figures array (empty if nothing anchored/matching yet).
    """
    cat_dir = _get_catalog_dir(catalog_dir or None)
    figures = readback_figure_lookup(
        cat_dir,
        asset_sha256=asset_sha256 or None,
        input_hash=input_hash or None,
    )
    return {"figures": figures, "count": len(figures)}


@cisternal.tool(
    registry="bathos-cli", name="list_candidates", cli_group="query", cli_name="candidates"
)
def list_candidates_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """List candidate-tier (not-yet-promoted) products for a campaign.

    REAL as of seam S3 (bathos.trust_ledger, backlog item 3491) — see
    bathos.readback.list_candidates's docstring for the anchors+runs join.

    Args:
        campaign_id: Campaign ID to list candidates for.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with candidates array (empty until S3 ships).
    """
    if not campaign_id:
        return {"error": "campaign_id is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    candidates = readback_list_candidates(cat_dir, campaign_id)
    return {"campaign_id": campaign_id, "candidates": candidates, "count": len(candidates)}


# ============================================================================
# Blast-radius assessment (backlog #4551) — bathos.blast_radius adapter
#
# Answers "a bug was found/fixed here -- which past runs does it implicate?" via
# commit / commit-range / file anchors. Phase 1: run-level flagging only, manual
# invocation, no gating. See .praxia/docs/specs/260826_blast-radius-assessment-skill.md.
# ============================================================================


@cisternal.tool(
    registry="bathos-cli", name="blast_radius_assess", cli_group="blast-radius", cli_name="assess"
)
def blast_radius_assess_tool(
    catalog_dir: str = "",
    project_root: str = "",
    commit: str = "",
    commit_range: str = "",
    files: str = "",
    dependency: bool = False,
    project: str = "",
    flag: bool = True,
    sidecar: str = "",
    input_artifact: str = "",
    instrument: str = "",
    reference: str = "",
    registry: str = "",
    tolerance_basis: str = "",
    package: str = "",
    import_closure: str = "",
    parity_store: str = "",
    where: str | None = None,
    save_unknown: bool = False,
) -> dict:
    """Assess which runs a bug/fix implicates (backlog #4551/#4552, #2686, #2683, #3833; real).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) at the MCP
    wrapper layer — see mcp_blast_radius_assess_tool. Gated because flag=True by
    default performs a durable ledger write (security-audit finding, PR #54).

    Args:
        catalog_dir: Catalog directory (empty = use default).
        project_root: Git repo to diff/query ancestry against (empty = cwd).
        commit: Single fix commit SHA anchor.
        commit_range: "<base>..<tip>" range anchor.
        files: Comma-separated file/symbol path anchor (no ancestry check).
        dependency: If True, dependency-lock-drift anchor (AC-3) instead of a
            commit/file anchor.
        project: Optional project_slug filter (empty = whole catalog).
        flag: If True (default), also durably record affected/unverifiable runs
            in the blast_radius_ledger (AC-6), and propagate to campaign/claim
            records (AC-7/AC-8). `unknown` runs are NOT recorded by this.
        save_unknown: If True, also record `unknown` runs (commit/commit_range
            anchors). Each then reads as `unverifiable`: gates require
            `--ack-unverifiable` and passing parity cells turn inconclusive.
        sidecar: Non-code anchor (#2686): sidecar path, `<path>#<clause>`, or
            sidecar sha256 (prefix or full).
        input_artifact: Non-code anchor (#2686): input artifact path, digest, or
            `<path>@<digest>`.
        instrument: Non-code anchor (#2686, #3833): package (`aminx`), pinned
            version (`aminx@0.12.1` or `aminx==0.12.1`), PEP 440 specifier
            (`aminx<0.5.6`, `aminx>=0.2.0,<0.5.6`, `aminx==0.5.*`), or defect ID
            (`AMINX-2026-001` / `aminx:AMINX-2026-001`).
        reference: §7.5 non-code anchor: parity declaration `[[reference]]` id.
        registry: §7.5 non-code anchor: parity declaration `[registry].registry_id`.
        tolerance_basis: §7.5 non-code anchor: parity declaration `[[tolerance]].basis`.
        package: `#2683` anchor: `<name>@<version|specifier|commit>` evaluated
            against `env_blob_sha256` (fallback `dependency_provenance`).
        import_closure: `#2683` anchor: module name evaluated against exit-shim
            loaded-files lists (runs without a list classify as `unverifiable`).
        parity_store: Optional parity store directory override.
        where: Optional DuckDB SQL predicate filtering runs matched by
            `instrument` (e.g. `"parity_regime.multichain = true"`).

    Returns:
        Dict with anchor_kind/anchor_value/changed_files/affected/unverifiable/
        unverifiable_run_ids/unverifiable_count/unknown/unknown_run_ids/
        unknown_count/unknown_changed_files/unrecorded_run_ids/unaffected_run_ids/warnings,
        not_assessed_run_ids (hidden runs: superseded, void or archived),
        plus unknown_notice/unknown_saved when any run is unknown,
        plus flagged_count/campaign_flagged_count/claim_flagged_count if flag=True.
        Or {"error": ...} if the anchor arguments are malformed.
    """
    import dataclasses

    from bathos.blast_radius import (
        assess_blast_radius,
        flag_blast_radius,
        propagate_to_campaigns,
        propagate_to_claims,
    )

    n = sum(
        bool(x)
        for x in (
            commit,
            commit_range,
            files,
            sidecar,
            input_artifact,
            instrument,
            reference,
            registry,
            tolerance_basis,
            package,
            import_closure,
        )
    ) + int(dependency)
    if n != 1:
        return {
            "error": (
                "exactly one of commit, commit_range, files, dependency=True, "
                "sidecar, input_artifact, instrument, reference, registry, "
                "tolerance_basis, package, or import_closure is required"
            )
        }

    if save_unknown and not flag:
        return {"error": "save_unknown writes to the ledger, so it cannot be used with flag=False"}

    proj_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=proj_root)
    file_list = [f.strip() for f in files.split(",") if f.strip()] or None

    try:
        report = assess_blast_radius(
            cat_dir,
            proj_root,
            commit=commit or None,
            commit_range=commit_range or None,
            files=file_list,
            dependency=dependency,
            sidecar=sidecar or None,
            input_artifact=input_artifact or None,
            instrument=instrument or None,
            reference=reference or None,
            registry=registry or None,
            tolerance_basis=tolerance_basis or None,
            package=package or None,
            import_closure=import_closure or None,
            parity_store=parity_store or None,
            where=where,
            project=project or None,
        )
    except ValueError as e:
        return {"error": str(e)}

    result = dataclasses.asdict(report)
    result["unverifiable_run_ids"] = report.unverifiable_run_ids
    result["unverifiable_count"] = report.unverifiable_count
    result["unknown_run_ids"] = report.unknown_run_ids
    result["unknown_count"] = report.unknown_count
    unknown_written = 0
    if flag:
        from bathos.runlog.emit import unit_of_work

        # One unit of work across flag + both propagations: the mode is read once.
        with unit_of_work(Path(cat_dir)):
            records = flag_blast_radius(report, cat_dir, save_unknown=save_unknown)
            unknown_written = sum(r.to_state == "unknown" for r in records)
            result["flagged_count"] = len(records)
            campaign_records = propagate_to_campaigns(report, cat_dir, save_unknown=save_unknown)
            result["campaign_flagged_count"] = len(campaign_records)
            claim_records = propagate_to_claims(
                report, cat_dir, workspace_root=proj_root, save_unknown=save_unknown
            )
            result["claim_flagged_count"] = len(claim_records)
    if report.unknown:
        # First in the payload, so it is read before any bucket.
        saveable = len(set(report.unknown_run_ids) - set(report.unrecorded_run_ids))
        result = {
            "unknown_notice": _unknown_notice(
                report, saved=save_unknown, flag=flag, written=unknown_written
            ),
            # True when the runs are on record, not merely when saving was asked for.
            "unknown_saved": save_unknown and saveable > 0,
            **result,
        }
    return result


def _unknown_notice(report, *, saved: bool, flag: bool, written: int) -> str:
    """What an assessment with `unknown` runs did about them, and what to do next."""
    import shlex

    n = report.unknown_count
    files = ", ".join(report.unknown_changed_files[:5])
    if len(report.unknown_changed_files) > 5:
        files += f" and {len(report.unknown_changed_files) - 5} more"
    effect = (
        "each reads as unverifiable, gates require --ack-unverifiable, and passing parity "
        "cells turn inconclusive"
    )
    if not saved:
        rerun = "rerun with --save-unknown (MCP: save_unknown=true)"
        if not flag:
            rerun += " and without --no-flag (MCP: flag=true)"
        return (
            f"{n} UNKNOWN run(s) NOT SAVED. They may have run {files} without the fix. They are "
            "not cleared, but nothing was recorded for them: verdicts, gates and parity cells "
            "do not change. NEXT: check whether the runs in unknown_run_ids use those files. To "
            f"make them count, {rerun}: then {effect}."
        )
    skipped = len(set(report.unknown_run_ids) & set(report.unrecorded_run_ids))
    already = n - skipped - written
    notice = (
        f"{written} UNKNOWN run(s) SAVED. The {n} UNKNOWN run(s) may have run {files} without "
        "the fix."
    )
    if already:
        notice += (
            f" {already} more were already on record for this anchor; nothing new was written."
        )
    if written or already:
        notice += (
            f" On the saved runs, unless already affected, {effect}. NEXT: check whether the "
            "runs in unknown_run_ids use those files, and clear each one that does not: "
            f"bth blast-radius clear run <run_id> --anchor-kind {report.anchor_kind} "
            f"--anchor-value {shlex.quote(report.anchor_value)} --reason <why>."
        )
    if skipped:
        notice += f" {skipped} of them belong to another project and were not saved."
    return notice


def _also_cleared(record, marked: dict, after) -> list[dict]:
    """The marks *record* removed without naming them, each with how to assess it again."""
    import shlex

    from bathos.blast_radius import open_marks

    if record.anchor_kind == "dependency_range":
        return []
    # Only an exact anchor counts as named; what the caller meant is not guessed.
    named = (record.anchor_kind, record.anchor_value)
    left = open_marks(after)
    out = []
    for anchor, mark in marked.items():
        kind, value = anchor
        if anchor == named or anchor in left:
            continue
        if kind == "dependency":
            flag = "--dependency"
        elif kind == "instrument" and value and value.endswith("]") and " [where: " in value:
            spec, _, where = value[:-1].partition(" [where: ")
            flag = f"--instrument {shlex.quote(spec)} --where {shlex.quote(where)}"
        elif kind in (
            "commit", "commit_range", "file", "sidecar", "input_artifact", "instrument",
            "reference", "registry", "tolerance_basis", "package", "import_closure",
        ):  # fmt: skip
            option = "files" if kind == "file" else kind.replace("_", "-")
            flag = f"--{option} {shlex.quote(value or '')}"
        else:
            flag = f"with the same {kind} anchor"
        if mark.to_state == "unknown":
            flag += " --save-unknown"
        out.append(
            {
                "anchor_kind": kind,
                "anchor_value": value,
                "state": mark.to_state,
                "assess_again": f"bth blast-radius assess {flag}",
            }
        )
    return out


def _resolve_blast_entity(cat_dir: Path, entity_type: str, entity_id: str) -> str:
    """The full run id for a unique prefix. `ValueError` if it matches no run or several.

    A run no longer in the catalog is still found by its full id while it carries a mark.
    Other entity types are returned as given.
    """
    from bathos.blast_radius import entity_history, open_marks
    from bathos.query import AmbiguousRunId, lookup_run

    if entity_type != "run":
        return entity_id
    try:
        run = lookup_run(entity_id, cat_dir)
    except AmbiguousRunId as exc:
        raise ValueError(str(exc)) from exc
    if run is not None:
        return run.id
    if open_marks(entity_history(cat_dir, entity_type, entity_id)):
        return entity_id
    raise ValueError(f"no run matches id {entity_id!r}")


@cisternal.tool(
    registry="bathos-cli", name="blast_radius_clear", cli_group="blast-radius", cli_name="clear"
)
def blast_radius_clear_tool(
    entity_type: str = "",
    entity_id: str = "",
    reason: str = "",
    catalog_dir: str = "",
    anchor_kind: str = "",
    anchor_value: str = "",
) -> dict:
    """Manually clear a blast-radius flag (backlog #4551, AC-9; real).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) at the MCP
    wrapper layer — see mcp_blast_radius_clear_tool.

    Args:
        catalog_dir: Catalog directory (empty = use default).
        entity_type: 'run', 'campaign', or 'claim'.
        entity_id: Entity ID to clear.
        reason: Required non-empty justification.
        anchor_kind: Optional anchor kind recorded on the clear entry (use
            `'dependency_range'` with `anchor_value='<entry_id>@r<rev>'` for
            per-revision instrument defect exemptions).
        anchor_value: Optional anchor value recorded on the clear entry.

    Returns:
        Dict with the appended ledger record, or {"error": ...} if reason is empty.
        Has `still_unknown` or `still_unverifiable` if a saved match for another anchor
        remains, and `also_cleared` (anchor, state, command to assess it again) listing
        every mark removed that `anchor_kind` and `anchor_value` did not name.
    """
    import dataclasses

    from bathos.blast_radius import (
        clear_blast_radius_flag,
        entity_history,
        latest_ledger_record,
        open_marks,
    )

    if not entity_type or not entity_id:
        return {"error": "entity_type and entity_id are required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        entity_id = _resolve_blast_entity(cat_dir, entity_type, entity_id)
    except ValueError as e:
        return {"error": str(e)}
    marked = open_marks(entity_history(cat_dir, entity_type, entity_id))
    try:
        record = clear_blast_radius_flag(
            cat_dir,
            entity_type,
            entity_id,
            reason=reason,
            anchor_kind=anchor_kind or None,
            anchor_value=anchor_value or None,
        )
    except ValueError as e:
        return {"error": str(e)}
    result = dataclasses.asdict(record)
    also = _also_cleared(record, marked, entity_history(cat_dir, entity_type, entity_id))
    if also:
        result["also_cleared"] = also
    latest = latest_ledger_record(cat_dir, entity_type, entity_id)
    if latest is not None and latest.to_state in ("unknown", "unverifiable"):
        result[f"still_{latest.to_state}"] = (
            f"{entity_type} {entity_id} is still {latest.to_state} for {latest.anchor_kind} "
            f"{latest.anchor_value}. If that does not apply either, clear it again."
        )
    return result


@cisternal.tool(
    registry="bathos-cli",
    name="get_blast_radius_status",
    cli_group="query",
    cli_name="blast-status",
)
def get_blast_radius_status_tool(
    entity_type: str = "",
    entity_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up blast-radius status for an entity (backlog #4551; real).

    Args:
        catalog_dir: Catalog directory (empty = use default).
        entity_type: 'run', 'campaign', or 'claim'.
        entity_id: Entity ID to look up.

    Returns:
        Dict with entity_type, entity_id, and status
        (clean/affected/unverifiable/unknown/cleared). `clean` means nothing was
        recorded. `unknown` with an `error` key means the ledger could not be read.
    """
    import duckdb

    from bathos.blast_radius import fold_blast_radius_state

    if not entity_type or not entity_id:
        return {"error": "entity_type and entity_id are required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        entity_id = _resolve_blast_entity(cat_dir, entity_type, entity_id)
        status = fold_blast_radius_state(cat_dir, entity_type, entity_id)
    except ValueError as exc:
        return {"entity_type": entity_type, "entity_id": entity_id, "error": str(exc)}
    except (duckdb.Error, OSError) as exc:
        return {
            "entity_type": entity_type,
            "entity_id": entity_id,
            "status": "unknown",
            "error": f"blast-radius ledger query failed: {exc}",
        }
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "status": status,
    }


# ============================================================================
# Anchor-insert WRITE API (S2) — bathos.anchor adapter (backlog item 3483)
#
# Generic sidecar anchor by (path, sha256), mirroring the claim_register pattern
# (bathos.claim.register_claim) but not tied to the claim schema. Composes with the
# S1 read-back seam: figure_lookup now resolves kind="figure" anchors registered here.
# Makes NO durability or cross-boundary-callability guarantee — see bathos.anchor
# module docstring.
# ============================================================================


@cisternal.tool(registry="bathos-cli", name="anchor_insert", cli_group="anchor", cli_name="insert")
def anchor_insert_tool(
    path: str = "",
    sha256: str = "",
    kind: str = "",
    label: str = "",
    content_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Anchor a sidecar by (path, sha256) into the catalog (S2 write seam; real).

    Args:
        path: Path to the sidecar file (not resolved/verified against disk).
        sha256: SHA256 of the sidecar file's contents.
        kind: Free-form anchor kind, e.g. "figure", "attestation".
        label: Optional human-readable label.
        content_hash: Optional hash of the underlying data product.
        campaign_id: Optional campaign this anchor belongs to.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with ok + the inserted anchor record, or ok=False + error.
    """
    if not path:
        return {"ok": False, "error": "path is required"}
    if not sha256:
        return {"ok": False, "error": "sha256 is required"}
    if not kind:
        return {"ok": False, "error": "kind is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    record = register_anchor(
        cat_dir,
        path,
        sha256,
        kind,
        label=label or None,
        content_hash=content_hash or None,
        campaign_id=campaign_id or None,
    )
    return {"ok": True, "anchor": dataclasses.asdict(record)}


@cisternal.tool(registry="bathos-cli", name="anchor_get", cli_group="anchor", cli_name="get")
def anchor_get_tool(
    path: str = "",
    sha256: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read back an anchored sidecar by (path, sha256) (S2; real; round-trips insert).

    Args:
        path: Path used at anchor time.
        sha256: SHA256 used at anchor time.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with ok + anchor (None if not found), or ok=False + error.
    """
    if not path:
        return {"ok": False, "error": "path is required"}
    if not sha256:
        return {"ok": False, "error": "sha256 is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    record = get_anchor(cat_dir, path, sha256)
    return {"ok": True, "anchor": dataclasses.asdict(record) if record else None}


@cisternal.tool(registry="bathos-cli", name="anchor_find", cli_group="anchor", cli_name="find")
def anchor_find_tool(
    kind: str = "",
    sha256: str = "",
    content_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Find anchored sidecars matching filters (S2; real).

    Args:
        kind: Filter by anchor kind (e.g. "figure"); empty = no filter.
        sha256: Filter by the anchor's own sha256; empty = no filter.
        content_hash: Filter by the underlying data product's hash; empty = no filter.
        campaign_id: Filter by campaign; empty = no filter.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with anchors array + count.
    """
    cat_dir = _get_catalog_dir(catalog_dir or None)
    records = find_anchors(
        cat_dir,
        kind=kind or None,
        sha256=sha256 or None,
        content_hash=content_hash or None,
        campaign_id=campaign_id or None,
    )
    anchors = [dataclasses.asdict(r) for r in records]
    return {"anchors": anchors, "count": len(anchors)}


# ============================================================================
# Figure registry WRITE API (S7) — bathos.figure_registry adapter (backlog item 3490)
#
# Typed, pointer-only figure_entry, built on the S2 anchor-insert seam. Registers
# under kind="figure_entry" (distinct from S2's bare kind="figure"); figure_lookup
# (above) composes both. Rejects any inline verdict/strength/content_hash/outcome/gate
# field — see bathos.figure_registry module docstring.
# ============================================================================


@cisternal.tool(
    registry="bathos-cli",
    name="figure_entry_register",
    cli_group="anchor",
    cli_name="figure-register",
)
def figure_entry_register_tool(
    asset_sha256: str = "",
    sidecar_ref: str = "",
    figure_kind: str = "",
    render_state: str = "ready",
    fig_trust_state: str = "draft",
    attestation_ref: str = "",
    input_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Register a typed figure_entry, anchored by asset_sha256 (S7 write seam; real).

    Args:
        asset_sha256: Anchor key — SHA256 of the rendered figure asset.
        sidecar_ref: Pointer to the `.figure.toml` sidecar describing this figure.
        figure_kind: Free-form figure kind (e.g. 'chord_diagram').
        render_state: 'ready' or 'deferred'.
        fig_trust_state: 'draft' or 'final'.
        attestation_ref: Optional POINTER (sha256) to a bathos-side attestation.
        input_hash: Optional hash of the underlying data product (query key only —
            never a field of the returned entry).
        campaign_id: Optional campaign this figure belongs to.
        catalog_dir: Catalog directory (empty = use default)

    Returns:
        Dict with ok + the registered figure_entry, or ok=False + error (e.g. a
        rejected forbidden inline field).
    """
    if not asset_sha256:
        return {"ok": False, "error": "asset_sha256 is required"}
    if not sidecar_ref:
        return {"ok": False, "error": "sidecar_ref is required"}
    if not figure_kind:
        return {"ok": False, "error": "figure_kind is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        entry = register_figure_entry(
            cat_dir,
            asset_sha256=asset_sha256,
            sidecar_ref=sidecar_ref,
            figure_kind=figure_kind,
            render_state=render_state,
            fig_trust_state=fig_trust_state,
            attestation_ref=attestation_ref or None,
            input_hash=input_hash or None,
            campaign_id=campaign_id or None,
        )
    except (FigureEntrySchemaError, TypeError, ValueError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "figure_entry": dataclasses.asdict(entry)}


# ============================================================================
# Attestation sidecar (S4) — bathos.attestation adapter (backlog item 3492)
#
# A SEPARATE, analogous anchored sidecar kind (oracle_match / repro_floor), NOT an
# extension of the claim system's literature_parity attestation path (bathos.claim) —
# see gate #3488 sign-off
# (`.praxia/docs/decisions/260714_spike-claim-schema-extensibility.md`, maraxiom repo)
# and the bathos.attestation module docstring. Reuses the scaffold/register/validate
# pattern + SHA256-anchor-at-registration shape, and the S2 anchor-insert seam
# (register_anchor via DurableAnchorStore for durability), but shares no code, table,
# or column with bathos.claim. These are plain, synchronously-callable functions (the
# @cisternal.tool-decorated async wrappers below just forward to them), mirroring the S2
# anchor tool convention (anchor_insert_tool / anchor_get_tool / anchor_find_tool)
# rather than the claim tools' async-only style, per the dispatch brief ("Wire
# register + query on MCP + CLI following the anchor/query patterns").
# ============================================================================


@cisternal.tool(
    registry="bathos-cli", name="attestation_scaffold", cli_group="attestation", cli_name="scaffold"
)
def attestation_scaffold_tool(
    kind: str = "",
    workspace_root: str = "",
    label: str = "",
) -> dict:
    """Scaffold a new attestation.bth.toml template (S4; real).

    Args:
        kind: "oracle_match" or "repro_floor".
        workspace_root: Project workspace root (empty = resolve live fs_root).
        label: Optional filename label.

    Returns:
        Dict with ok + path, or ok=False + error.
    """
    from bathos.attestation import scaffold_attestation

    ws = _resolve_live_workspace_root(workspace_root)

    try:
        path = scaffold_attestation(kind, ws, label=label or None)
        return {"ok": True, "path": str(path), "kind": kind}
    except ValueError as e:
        return {"ok": False, "error": str(e), "error_code": "invalid_kind"}


@cisternal.tool(
    registry="bathos-cli", name="attestation_validate", cli_group="attestation", cli_name="validate"
)
def attestation_validate_tool(
    path: str = "",
) -> dict:
    """Validate an attestation TOML file's kind-specific required fields (S4; real).

    Args:
        path: Path to the attestation TOML file.

    Returns:
        Dict with ok + kind/verdict/warnings, or ok=False + errors.
    """
    from bathos.attestation import parse_attestation, validate_attestation

    attestation_path = Path(path)
    if not attestation_path.exists():
        return {"ok": False, "error": f"File not found: {path}"}

    try:
        attestation = parse_attestation(attestation_path)
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e) or type(e).__name__, "error_code": "file_not_found"}
    except ValueError as e:
        return {"ok": False, "error": str(e) or type(e).__name__, "error_code": "parse_error"}

    result = validate_attestation(attestation)
    if result.ok:
        return {
            "ok": True,
            "path": path,
            "kind": attestation.kind,
            "verdict": attestation.verdict,
            "warnings": result.warnings,
        }
    return {
        "ok": False,
        "errors": [e.message for e in result.errors],
        "warnings": result.warnings,
        "error_code": "validation_failed",
    }


@cisternal.tool(
    registry="bathos-cli", name="attestation_register", cli_group="attestation", cli_name="register"
)
def attestation_register_tool(
    path: str = "",
    catalog_dir: str = "",
    campaign_id: str = "",
) -> dict:
    """Register an attestation file: anchor it by its own SHA256 (S4; real; durable by
    default via DurableAnchorStore).

    Args:
        path: Path to the attestation TOML file to register.
        catalog_dir: Catalog directory (empty = use default).
        campaign_id: Optional campaign this attestation belongs to.

    Returns:
        Dict with ok + the inserted anchor record, or ok=False + error.
    """
    from bathos.attestation import register_attestation

    if not path:
        return {"ok": False, "error": "path is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        record = register_attestation(Path(path), cat_dir, campaign_id=campaign_id or None)
        return {"ok": True, "anchor": dataclasses.asdict(record)}
    except (FileNotFoundError, ValueError) as e:
        return {"ok": False, "error": str(e), "error_code": "register_failed"}


def graduate_product_tool(
    content_hash: str = "",
    attestation_ref: str = "",
    catalog_dir: str = "",
    min_strength: str = "",
    run_id: str = "",
    output_path: str = "",
    reason: str = "",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
) -> dict:
    """Graduate a product from candidate to promoted in the trust ledger (S3; real).

    Args:
        content_hash: Content hash of the product to graduate.
        attestation_ref: Caller-supplied reference recorded on the ledger entry for
            audit purposes (e.g. the attestation's own sha256) — NOT itself trusted
            as proof; graduate_product independently re-queries query_attestation.
        catalog_dir: Catalog directory (empty = use default).
        min_strength: Minimum attestation strength required ("oracle_match" or
            "repro_floor"); empty = either strength qualifies.
        run_id: Optional run_id to record on the ledger entry.
        output_path: Optional output_path to record on the ledger entry.
        reason: Optional free-form reason/justification to record.
        ack_suspect: Non-empty rationale if producing run is suspect.
        ack_unverifiable: Non-empty rationale if producing run is unverifiable.

    Returns:
        Dict with ok + the appended (or, if already promoted, existing) ledger
        record, or ok=False + error_code="graduation_refused" if no PASS
        attestation exists for content_hash at the requested min_strength.
    """
    from bathos.errors import BathosError
    from bathos.trust_ledger import GraduationRefused, graduate_product

    if not content_hash or not attestation_ref:
        return {"ok": False, "error": "content_hash and attestation_ref are required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        record = graduate_product(
            cat_dir,
            content_hash,
            attestation_ref,
            min_strength=min_strength or None,
            run_id=run_id or None,
            output_path=output_path or None,
            reason=reason or None,
            ack_suspect=ack_suspect,
            ack_unverifiable=ack_unverifiable,
        )
        return {"ok": True, "record": dataclasses.asdict(record)}
    except GraduationRefused as e:
        return {"ok": False, "error": str(e), "error_code": "graduation_refused"}
    except BathosError as e:
        raw_code = getattr(e, "code", None)
        return {
            "ok": False,
            "error": str(e),
            "error_code": (
                str(raw_code.value)
                if isinstance(raw_code, Enum)
                else (raw_code if isinstance(raw_code, str) and raw_code else "graduation_refused")
            ),
        }


def _stored_evalues(cat_dir: Path) -> dict[tuple[str, str], float | None]:
    """The stored sequential e-values, or nothing when there is no database to read yet."""
    from bathos.index import connect_read

    try:
        db = connect_read(cat_dir, read_only=True)
        try:
            rows = db.execute("SELECT campaign_id, run_id, evalue FROM campaign_runs").fetchall()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - a report line must never stop compaction
        return {}
    return {(str(c), str(r)): v for c, r, v in rows}


@cisternal.tool(registry="bathos-cli", name="compact", cli_name="compact")
def compact_tool(
    catalog_dir: str = "",
    force_rebuild: bool = False,
    strict: bool = False,
    rebuild_index: bool = False,
    allow_data_loss: bool = False,
) -> dict:
    """Compact cool-tier Parquet to warm-tier DuckDB.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        force_rebuild: Rebuild bathos.db from cool fragments if corrupt (legacy mode only)
        strict: Exit non-zero if any cool-tier fragment is corrupt/unreadable
            (default: skip corrupt fragments and report them, so maintenance
            always completes)
        rebuild_index: In log mode, rebuild index.db from discovered logs with count verification
        allow_data_loss: Allow index.db rebuild even if run/event counts decrease

    Returns:
        Dict with result summary
    """
    cat_dir = _get_catalog_dir(catalog_dir or None)
    before = _stored_evalues(cat_dir)
    result = compact_catalog(
        cat_dir,
        force_rebuild=force_rebuild,
        rebuild_index=rebuild_index,
        allow_data_loss=allow_data_loss,
    )
    result_dict = {
        "ingested": result.ingested,
        "skipped": result.skipped,
        "duration_s": result.duration_s,
        "corrupt_fragments": [str(cf.path) for cf in result.corrupt_fragments],
    }
    if result.log_mode:
        result_dict["log_mode"] = True
        result_dict["ingest_ran"] = result.ingest_ran
        result_dict["quarantined"] = result.quarantined
        if not result.ingest_ran:
            result_dict["note"] = (
                "log mode: ingest skipped (SLURM_JOB_ID set or BTH_NO_INGEST=1); "
                "index.db was not refreshed"
            )
        else:
            result_dict["note"] = (
                "log mode: folded new log events into index.db "
                "(ingested = new events, skipped = already-known events)"
            )
    after = _stored_evalues(cat_dir)
    rewritten = sum(
        1 for key, old in before.items() if old is not None and key in after and after[key] != old
    )
    if rewritten:
        line = (
            f"compact: rewrote {rewritten} stored e-value(s) under the current rules; "
            "see `bth campaign review`"
        )
        print(line, file=sys.stderr)
        result_dict["evalues_rewritten"] = line
    if result.corrupt_fragments and strict:
        # Singular "error" key -- see cli_render.render_or_exit -- matches the shipped
        # Typer `compact --strict` command's `if strict: raise typer.Exit(1)` behavior.
        result_dict["error"] = (
            f"{len(result.corrupt_fragments)} corrupt/unreadable fragment(s) found "
            "(--strict). Run 'bth repair --tier cool' to quarantine them."
        )
    return result_dict


@cisternal.tool(registry="bathos-cli", name="archive", cli_name="archive")
def archive_tool(
    catalog_dir: str = "",
    project: str = "",
    archive_dir: str = "",
    dry_run: bool = False,
) -> dict:
    """Archive warm-tier DuckDB to cold-tier Parquet.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        project: Project slug to archive (empty = all projects, matching the shipped
            Typer `archive --project` flag's own optional default)
        archive_dir: Archive root directory (empty = ~/.bth/archive)
        dry_run: Show what would be archived without writing

    Returns:
        Dict with result summary
    """
    cat_dir = _get_catalog_dir(catalog_dir or None)
    if not cat_dir.exists():
        return {"error": "Catalog not found"}
    archive_root = Path(archive_dir) if archive_dir else None
    result = archive_runs(
        cat_dir, archive_root=archive_root, project_slug=project or None, dry_run=dry_run
    )
    result_dict = {
        "runs_archived": result.runs_archived,
        "partitions_created": result.partitions_created,
        "archive_size_bytes": result.archive_size_bytes,
        "duration_s": result.duration_s,
    }
    return result_dict


@cisternal.tool(registry="bathos-cli", name="archive_artifact", cli_name="archive-artifact")
def archive_artifact_tool(
    script_path: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    verdict: str = "",
    reason: str = "",
    superseded_by: str = "",
    dry_run: bool = False,
) -> dict:
    """Archive a script + its sidecar + its tracked outputs (stub-in-place, git-native).

    Never invoked automatically -- lint_tool's check_archival_candidates only proposes
    candidates; this is the explicit action a caller takes.

    Args:
        script_path: Path to the script to archive
        project_root: Project root directory (empty = current directory)
        catalog_dir: Catalog directory (empty = use default)
        project_slug: Project slug (default: 'default')
        verdict: One-sentence verdict on this bundle
        reason: Why this is being archived
        superseded_by: Run id / claim id / archive item id that supersedes this
        dry_run: Show what would be archived without writing

    Returns:
        Dict with the archived item's fields, or {"error": ..., "error_code": ...} on failure
    """
    from bathos.artifact_archive import (
        ArchiveError,
        ArtifactNotFoundError,
        DirtyTreeError,
        archive_experiment_bundle,
    )

    if not script_path:
        return {
            "error": "script_path parameter is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    if not verdict or not reason:
        return {
            "error": "verdict and reason parameters are required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    proj_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=proj_root)
    # Hard-fail on a missing slug, like `run` -- see require_project_slug's
    # call in run_tool above for the same rationale (soft_project_slug's own
    # docstring documents `archive-artifact` as slug-required, unlike `lint`).
    slug = project_slug or _resolve_required_project_slug(proj_root)

    try:
        item = archive_experiment_bundle(
            project_root=proj_root,
            script_path=Path(script_path),
            catalog_dir=cat_dir,
            project_slug=slug,
            verdict=verdict,
            reason=reason,
            superseded_by=superseded_by,
            dry_run=dry_run,
        )
    except DirtyTreeError as e:
        code = BathosErrorCode.ARCHIVE_DIRTY_TREE
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }
    except ArtifactNotFoundError as e:
        code = BathosErrorCode.ARCHIVE_ITEM_NOT_FOUND
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }
    except ArchiveError as e:
        code = BathosErrorCode.ARCHIVE_ERROR
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }

    return {"ok": True, "item": dataclasses.asdict(item)}


@cisternal.tool(registry="bathos-cli", name="restore", cli_name="restore")
def restore_tool(
    item_id: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    dry_run: bool = False,
    stub_path: str = "",
) -> dict:
    """Restore a previously archived script+output bundle.

    Args:
        item_id: Archived item id
        project_root: Project root directory (empty = current directory)
        catalog_dir: Catalog directory (empty = use default)
        dry_run: Show what would be restored without writing
        stub_path: Path to one of the stub files bth archive-artifact wrote, used to
            recover via its own embedded pre_archive_sha when there's no local
            ~/.bth/catalog record for item_id (e.g. a fresh clone). Without a ledger,
            restores only this one file.

    Returns:
        Dict with restored paths, or {"error": ..., "error_code": ...} on failure
    """
    from bathos.artifact_archive import (
        ArchiveError,
        ArtifactNotFoundError,
        RestoreConflictError,
        restore_archived_item,
    )

    if not item_id:
        return {
            "error": "item_id parameter is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    proj_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=proj_root)

    try:
        result = restore_archived_item(
            project_root=proj_root,
            item_id=item_id,
            catalog_dir=cat_dir,
            dry_run=dry_run,
            stub_path=Path(stub_path) if stub_path else None,
        )
    except ArtifactNotFoundError as e:
        code = BathosErrorCode.ARCHIVE_ITEM_NOT_FOUND
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }
    except RestoreConflictError as e:
        code = BathosErrorCode.RESTORE_CONFLICT
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }
    except ArchiveError as e:
        code = BathosErrorCode.ARCHIVE_ERROR
        return {
            "error": str(e),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS[code],
        }

    return {"ok": True, "result": dataclasses.asdict(result)}


@cisternal.tool(registry="bathos-cli", name="reap", cli_group="catalog", cli_name="reap")
def reap_tool(
    catalog_dir: str = "",
    older_than_h: float = 24,
    dry_run: bool = True,
    apply: bool = False,
    revert: bool = False,
    revert_ids: str = "",
    include_remote: bool = False,
) -> dict:
    """Reap orphaned runs by marking them abandoned.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        older_than_h: Minimum age in hours to reap (default 24, floor enforced at 24)
        dry_run: Show what would be reaped without writing (default True)
        apply: Actually write reaped runs (default False)
        revert: Restore prior_status instead of marking abandoned
        revert_ids: Comma-separated run IDs to revert (only with --revert)
        include_remote: Also reap stale non-SLURM runs from remote hosts (default False)

    Returns:
        Dict with reap results
    """
    from bathos.reap import reap_runs, ReapError  # noqa: I001

    cat_dir = _get_catalog_dir(catalog_dir or None)

    try:
        revert_ids_list = [x.strip() for x in revert_ids.split(",")] if revert_ids else []
        candidates, skipped = reap_runs(
            cat_dir,
            older_than_h=older_than_h,
            dry_run=dry_run,
            apply=apply,
            revert=revert,
            revert_ids=revert_ids_list if revert else None,
            include_remote=include_remote,
        )
    except ReapError as e:
        return {
            "error": str(e),
            "error_code": BathosErrorCode.INVALID_PARAM.value,
        }

    # No warm-tier reconcile here: reap_runs does it itself (legacy only).
    skipped_list = [{"run_id": r.id, "reason": reason} for r, reason in skipped]

    return {
        "candidates": len(candidates),
        "reaped": len(candidates) if apply else 0,
        "skipped": len(skipped),
        "skipped_details": skipped_list,
        "candidate_ids": [c.id for c in candidates],
    }


@cisternal.tool(
    registry="bathos-cli",
    name="backfill_declarations",
    cli_group="catalog",
    cli_name="backfill-declarations",
)
def backfill_declarations_tool(
    catalog_dir: str = "",
    run_ids: str = "",
    project: str = "",
    apply: bool = False,
    show: str = "backfillable",
) -> dict:
    """Backfill claim_discriminates/claim_isolates from a run's own pre-registered sidecar.

    For runs recorded before #3717 with NULL claim fields. A field is filled only from
    sidecar bytes (recorded path, a registered local root, or git history) whose sha256
    equals the run's recorded sidecar_sha256, and only where the run's value is NULL.
    Writes a run.declaration_backfilled event; log mode only. Dry run unless apply.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        run_ids: Comma-separated run IDs or unique prefixes (empty = all candidates)
        project: Restrict to one project slug
        apply: Emit the events (default False: report only)
        show: Which candidates to list in detail: backfillable, all, or none

    Returns:
        Dict with per-status counts and the listed candidates
    """
    from bathos.backfill import BackfillError, backfill_declarations

    cat_dir = _get_catalog_dir(catalog_dir or None)
    ids = [x.strip() for x in run_ids.split(",") if x.strip()] or None
    try:
        candidates = backfill_declarations(
            cat_dir, run_ids=ids, project=project or None, apply=apply
        )
    except BackfillError as e:
        return {
            "error": str(e),
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    counts: dict[str, int] = {}
    for c in candidates:
        counts[c.status] = counts.get(c.status, 0) + 1
    if show == "all":
        listed = candidates
    elif show == "none":
        listed = []
    else:
        listed = [c for c in candidates if c.status == "backfillable"]
    return {
        "applied": apply,
        "backfilled": counts.get("backfillable", 0) if apply else 0,
        "counts": counts,
        "candidates": [dataclasses.asdict(c) for c in listed],
    }


def _eval_stoichiometry_sidecar(
    sidecar,
    path: Path,
    *,
    require_stoich: bool,
) -> tuple[dict, bool]:
    from bathos.stoichiometry import validate_reagents_block, validate_stoichiometry_block

    if require_stoich and sidecar.stoichiometry is None:
        return (
            {
                "path": str(path),
                "ok": False,
                "status": "error",
                "errors": [
                    "[stoichiometry] table required when --check-stoichiometry is requested"
                ],
                "warnings": [],
            },
            False,
        )

    stoich_errors, stoich_warnings = validate_stoichiometry_block(sidecar)
    reagent_errors, reagent_warnings = validate_reagents_block(sidecar)
    error_msgs = [f"{err.field}: {err.message}" for err in (*stoich_errors, *reagent_errors)]
    warning_msgs = [*stoich_warnings, *reagent_warnings]
    passed = len(error_msgs) == 0
    return (
        {
            "path": str(path),
            "ok": passed,
            "status": "ok" if passed else "error",
            "errors": error_msgs,
            "warnings": warning_msgs,
        },
        passed,
    )


def _classify_discovered_toml(
    discovered_path: Path,
    *,
    check_stoich: bool = False,
    check_premises: bool = False,
    workspace_root: Path | None = None,
    catalog_dir: Path | None = None,
) -> tuple[dict, bool, bool, list[dict]]:
    """Classify and validate a discovered `.bth.toml` / `.bth.lock.toml` file.

    Returns ``(entry_dict, was_checked, passed, premise_findings)``.
    """
    import tomllib

    from bathos.artifact_archive import parse_stub
    from bathos.sidecar import (
        FORBIDDEN_SIDECAR_ONLY_TABLES,
        SidecarError,
        is_parity_or_discrepancy_toml,
        parse_sidecar,
    )
    from bathos.stoichiometry import (
        NON_SIDECAR_ARTIFACT_TABLES,
        PROJECT_CONFIG_TABLES,
        SIDECAR_KIND_TABLES,
        SUBMIT_CONFIG_SIDECAR_TABLES,
    )
    from bathos.validate import _evaluate_static_premises

    def _fail(message: str) -> tuple[dict, bool, bool, list[dict]]:
        return (
            {
                "path": str(discovered_path),
                "ok": False,
                "status": "error",
                "errors": [message],
                "warnings": [],
            },
            False,
            False,
            [],
        )

    def _skipped() -> tuple[dict, bool, bool, list[dict]]:
        return (
            {
                "path": str(discovered_path),
                "ok": True,
                "status": "skipped",
                "errors": [],
                "warnings": [],
            },
            False,
            True,
            [],
        )

    try:
        raw_text = discovered_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        try:
            parse_sidecar(discovered_path)
        except (SidecarError, OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as parse_exc:
            return _fail(str(parse_exc))
        return _fail(str(exc))

    if discovered_path.name == ".bth.toml" and "project" in data:
        if "stoichiometry" in data or "reagents" in data:
            return _fail(
                f"{discovered_path}: [stoichiometry] and [reagents] are forbidden in project .bth.toml; "
                "declare them in per-script <stem>.bth.toml [experiment] sidecars"
            )
        if "premises" in data:
            return _fail(
                f"{discovered_path}: [premises]/[[premises]] are forbidden in project .bth.toml; "
                "declare them in per-script <stem>.bth.toml sidecars"
            )
        bad_tables = sorted(k for k in FORBIDDEN_SIDECAR_ONLY_TABLES if k in data)
        if bad_tables:
            return _fail(
                f"{discovered_path}: {', '.join(bad_tables)} are forbidden in project .bth.toml; "
                "declare them in per-script <stem>.bth.toml sidecars"
            )
        if "direction" in data:
            from bathos.config import parse_direction_config
            from bathos.errors import DirectionConfigError

            try:
                parse_direction_config(data["direction"])
            except DirectionConfigError as exc:
                return _fail(f"{discovered_path}: {exc}")
        if "ratchet" in data:
            from bathos.config import parse_ratchet_config
            from bathos.errors import RatchetConfigError

            try:
                parse_ratchet_config(data["ratchet"])
            except RatchetConfigError as exc:
                return _fail(f"{discovered_path}: {exc}")

    is_named_non_sidecar = (
        is_parity_or_discrepancy_toml(discovered_path)
        or discovered_path.name in {"claim.bth.toml", "parity.bth.toml"}
        or discovered_path.name.endswith((".attestation.bth.toml", ".bth.lock.toml"))
    )

    if any(key in data for key in SIDECAR_KIND_TABLES) and not is_named_non_sidecar:
        try:
            sidecar = parse_sidecar(discovered_path)
        except SidecarError as exc:
            return _fail(str(exc))

        prem_findings: list[dict] = []
        prem_errors: list[str] = []
        if check_premises:
            p_errs, p_finds, _ = _evaluate_static_premises(
                sidecar,
                sidecar_path=discovered_path,
                workspace_root=workspace_root,
                catalog_dir=catalog_dir,
            )
            prem_errors = [f"{e.field}: {e.message}" for e in p_errs]
            for f in p_finds:
                prem_findings.append(
                    {
                        "source": "sidecar",
                        "path": str(discovered_path),
                        "kind": f["kind"],
                        "premise_id": f["premise_id"],
                        "effective_status": f.get("effective_status", ""),
                        "message": f["message"],
                    }
                )

        if check_stoich and (sidecar.stoichiometry is not None or sidecar.reagents):
            entry, passed = _eval_stoichiometry_sidecar(
                sidecar, discovered_path, require_stoich=False
            )
            if prem_errors:
                entry["errors"].extend(prem_errors)
                entry["ok"] = False
                entry["status"] = "error"
                passed = False
            return entry, True, passed, prem_findings

        if check_premises:
            if prem_errors:
                return _fail("; ".join(prem_errors))
            return (
                {
                    "path": str(discovered_path),
                    "ok": True,
                    "status": "ok" if (sidecar.premises or sidecar.excluded_levels) else "skipped",
                    "errors": [],
                    "warnings": [f["message"] for f in prem_findings],
                },
                bool(sidecar.premises or sidecar.excluded_levels),
                True,
                prem_findings,
            )

        return _skipped()

    if "stoichiometry" in data or "reagents" in data:
        return _fail(
            f"{discovered_path}: [stoichiometry] and [reagents] are restricted to [experiment] "
            "sidecars and forbidden in config, artifact, stub, or submit-config TOML files"
        )
    if "premises" in data:
        return _fail(
            f"{discovered_path}: [premises]/[[premises]] are restricted to script sidecars and "
            "forbidden in config, artifact, stub, or submit-config TOML files"
        )
    bad_non_sidecar = sorted(
        k
        for k in FORBIDDEN_SIDECAR_ONLY_TABLES
        if k in data
        and not (
            k == "assumptions"
            and (
                "claim" in data
                or discovered_path.name == "claim.bth.toml"
                or discovered_path.name.endswith(".claim.toml")
            )
        )
    )
    if bad_non_sidecar:
        return _fail(
            f"{discovered_path}: {', '.join(bad_non_sidecar)} are restricted to script sidecars "
            "and forbidden in config, artifact, stub, or submit-config TOML files"
        )
    if "direction" in data:
        is_cfg = discovered_path.name == ".bth.toml" and bool(set(data) & PROJECT_CONFIG_TABLES)
        if is_cfg:
            from bathos.config import parse_direction_config
            from bathos.errors import DirectionConfigError

            try:
                parse_direction_config(data["direction"])
            except DirectionConfigError as exc:
                return _fail(f"{discovered_path}: {exc}")
        else:
            return _fail(
                f"{discovered_path}: [direction] is restricted to experiment/benchmark/validation "
                "sidecars and forbidden in artifact, stub, or submit-config TOML files"
            )
    if "ratchet" in data:
        is_cfg = discovered_path.name == ".bth.toml" and bool(set(data) & PROJECT_CONFIG_TABLES)
        if is_cfg:
            from bathos.config import parse_ratchet_config
            from bathos.errors import RatchetConfigError

            try:
                parse_ratchet_config(data["ratchet"])
            except RatchetConfigError as exc:
                return _fail(f"{discovered_path}: {exc}")
        else:
            return _fail(
                f"{discovered_path}: [ratchet] is restricted to experiment/benchmark/validation "
                "sidecars (or project .bth.toml) and forbidden in artifact, stub, or submit-config TOML files"
            )

    top_keys = set(data)
    is_project_cfg = discovered_path.name == ".bth.toml" and bool(top_keys & PROJECT_CONFIG_TABLES)
    is_artifact = is_named_non_sidecar or bool(top_keys & NON_SIDECAR_ARTIFACT_TABLES)
    is_archive_stub = (
        discovered_path.name != ".bth.toml" and not data and parse_stub(discovered_path) is not None
    )
    is_submit_config = (
        discovered_path.name != ".bth.toml"
        and bool(data)
        and top_keys <= SUBMIT_CONFIG_SIDECAR_TABLES
    )
    if is_project_cfg or is_artifact or is_archive_stub or is_submit_config:
        return _skipped()

    try:
        parse_sidecar(discovered_path)
    except SidecarError as exc:
        return _fail(str(exc))
    return _fail(f"{discovered_path}: missing recognized sidecar kind table")


def _classify_and_validate_discovered_sidecar(discovered_path: Path) -> tuple[dict, bool, bool]:
    entry, was_checked, passed, _prem = _classify_discovered_toml(
        discovered_path, check_stoich=True
    )
    return entry, was_checked, passed


@cisternal.tool(registry="bathos-cli", name="check", cli_name="check")
def check_tool(
    catalog_dir: str = "",
    project_root: str = "",
    status_filter: str = "",
    check_outputs: bool = False,
    check_stoichiometry: bool = False,
    sidecar_path: str = "",
    rebaseline: bool = False,
    check_docs: bool = False,
    doc_store: str = "",
    check_premises: bool = False,
    strict_premises: bool = False,
    check_branches: bool = True,
    strict_branches: bool = False,
    all_branch_history: bool = False,
    include_hidden_runs: bool = False,
    check_measures: bool = False,
    strict_measures: bool = False,
) -> dict:
    """Check run freshness vs git HEAD.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        project_root: Project root directory (empty = current directory)
        status_filter: Filter by status (e.g., "stale")
        check_outputs: Also verify output files exist, are readable, and match their
            recorded SHA256 (output SHA drift)
        check_stoichiometry: Validate [stoichiometry] stage graphs and [reagents] bounds
            on experiment sidecars
        sidecar_path: Specific sidecar TOML file path to validate strictly (bypasses discovery)
        rebaseline: Recompute the output-metadata drift baseline (run.outputs_hashed,
            delivery step 2b / AC-25) for every run in `results`, instead of relying
            on the baseline compact.py refreshes automatically. Behind the runlog
            flag: on, emits the event only; off, writes the warm `runs.output_metadata`
            column directly (this command's own "legacy" path -- there is no prior
            `--rebaseline` to preserve).
        check_docs: Also check decision docs for citations to postmortem-overridden runs/campaigns
            (runs automatically when doc_store has docs; pass True to enforce explicitly)
        doc_store: Optional explicit decision doc store path for override detection
        check_premises: Validate `[premises]`/`[[premises]]` across sidecars and inspect
            catalog runs via `effective_premises`
        strict_premises: Treat any scope premise finding as a blocking check error (exit 1)
        check_branches: Scan off-HEAD branches and catalog ancestry for unmerged records (default True)
        strict_branches: Exit 1 / fail if branch_warning_count > 0 (default False)
        all_branch_history: Also scan bounded git log on unmerged branches for deleted records
        include_hidden_runs: Include hidden (void/superseded/archived/affected) runs in ancestry check

    Returns:
        Dict with check results
    """
    from bathos.checker import check_output_files, check_output_sha_drift, rebaseline_run_outputs
    from bathos.doc_store import find_overridden_decision_docs
    from bathos.linter import iter_project_sidecars
    from bathos.premises import (
        OWNER_AUTHORIZED_STATUSES,
        check_run_premise_sensitivity,
        effective_premises,
    )
    from bathos.query import get_run
    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.validate import _evaluate_static_premises
    from bathos.walk import iter_project_files

    proj_root = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=proj_root)
    # check_runs() defaults to limit=50 over an unordered scan, which would silently drop
    # an arbitrary subset of runs on a larger catalog (debt #1476) -- scan them all.
    results = check_runs(
        cat_dir, proj_root, status_filter=status_filter, limit=_UNBOUNDED_SCAN_LIMIT
    )
    stale_count = sum(1 for r in results if r.status == "STALE")
    results_json = [
        {
            "run_id": r.run_id,
            "status": r.status,
            "run_git_hash": r.run_git_hash,
            "current_hash": r.current_hash,
        }
        for r in results
    ]

    drift_count = 0
    output_status: list[dict] = []
    if check_outputs:
        for r in results:
            run = get_run(r.run_id, cat_dir)
            if run is None:
                continue
            for out_result in check_output_files(run):
                output_status.append(
                    {"run_id": r.run_id, "path": out_result.path, "status": out_result.status}
                )
            for drift in check_output_sha_drift(run, worktree_root=proj_root, catalog_dir=cat_dir):
                if drift.status == "UNRECORDED":
                    continue
                if drift.status != "OK":
                    drift_count += 1
                output_status.append(
                    {
                        "run_id": r.run_id,
                        "path": drift.path,
                        "sha_drift_status": drift.status,
                    }
                )

    rebaselined_count = 0
    if rebaseline:
        for r in results:
            run = get_run(r.run_id, cat_dir)
            if run is None or not run.output_paths:
                continue
            rebaseline_run_outputs(cat_dir, run, cwd=proj_root)
            rebaselined_count += 1

    stoichiometry_results: list[dict] = []
    stoichiometry_failure_count = 0
    stoichiometry_checked_count = 0
    stoich_zero_error = ""
    premise_findings: list[dict] = []
    premise_structural_errors: list[str] = []
    effective_check_premises = check_premises or strict_premises

    if sidecar_path:
        target_path = Path(sidecar_path)
        if not target_path.is_absolute():
            target_path = proj_root / target_path
        if not target_path.exists():
            stoichiometry_results.append(
                {
                    "path": str(target_path),
                    "ok": False,
                    "status": "error",
                    "errors": [f"File not found: {target_path}"],
                    "warnings": [],
                }
            )
            stoichiometry_failure_count = 1
        else:
            try:
                sidecar = parse_sidecar(target_path)
            except SidecarError as exc:
                stoichiometry_results.append(
                    {
                        "path": str(target_path),
                        "ok": False,
                        "status": "error",
                        "errors": [str(exc)],
                        "warnings": [],
                    }
                )
                stoichiometry_failure_count = 1
                premise_structural_errors.append(str(exc))
            else:
                entry, passed = _eval_stoichiometry_sidecar(
                    sidecar, target_path, require_stoich=check_stoichiometry
                )
                stoichiometry_results.append(entry)
                stoichiometry_checked_count = 1
                if not passed:
                    stoichiometry_failure_count = 1

                p_errs, p_finds, _ = _evaluate_static_premises(
                    sidecar,
                    sidecar_path=target_path,
                    workspace_root=proj_root,
                    catalog_dir=cat_dir,
                )
                for err in p_errs:
                    premise_structural_errors.append(f"{target_path}: {err.field}: {err.message}")
                for f in p_finds:
                    premise_findings.append(
                        {
                            "source": "sidecar",
                            "path": str(target_path),
                            "kind": f["kind"],
                            "premise_id": f["premise_id"],
                            "effective_status": f.get("effective_status", ""),
                            "message": f["message"],
                        }
                    )
    elif check_stoichiometry or effective_check_premises:
        discovered_files: list[Path] = []
        seen_discovered: set[Path] = set()
        for p in iter_project_sidecars(proj_root):
            rp = p.resolve()
            if rp not in seen_discovered:
                seen_discovered.add(rp)
                discovered_files.append(p)
        if effective_check_premises:
            for suffix in (".bth.toml", ".bth.lock.toml"):
                for p in iter_project_files(proj_root, suffix, event_name="lint.boundary_pruned"):
                    rp = p.resolve()
                    if rp not in seen_discovered:
                        seen_discovered.add(rp)
                        discovered_files.append(p)

        for discovered_path in discovered_files:
            entry, was_checked, passed, p_finds = _classify_discovered_toml(
                discovered_path,
                check_stoich=check_stoichiometry,
                check_premises=effective_check_premises,
                workspace_root=proj_root,
                catalog_dir=cat_dir,
            )
            if check_stoichiometry:
                stoichiometry_results.append(entry)
                if was_checked:
                    stoichiometry_checked_count += 1
                if not passed:
                    stoichiometry_failure_count += 1
            elif not passed:
                premise_structural_errors.extend(entry.get("errors", []))
            premise_findings.extend(p_finds)

        if (
            check_stoichiometry
            and stoichiometry_checked_count == 0
            and stoichiometry_failure_count == 0
        ):
            stoichiometry_failure_count = 1
            stoich_zero_error = (
                f"No sidecar files declaring [stoichiometry] or [reagents] found under {proj_root}"
            )

    if effective_check_premises:
        for r in results:
            eff_list = effective_premises(r.run_id, catalog_dir=cat_dir, workspace_root=proj_root)
            sens_failures = check_run_premise_sensitivity(
                r.run_id, catalog_dir=cat_dir, workspace_root=proj_root
            )
            sens_fail_by_pid = {f.premise_id: f.reason for f in sens_failures}
            seen_keys: set[tuple[str, str]] = set()
            for p in eff_list:
                is_error_code = p.error_code in {
                    "unresolvable_ancestor_sidecar",
                    "sidecar_sha_mismatch",
                    "premise_assumes_cycle",
                    "lineage_cycle_detected",
                    "premise_lineage_conflict",
                }
                is_non_owner = p.effective_status not in OWNER_AUTHORIZED_STATUSES
                has_sens_fail = p.id in sens_fail_by_pid
                if is_error_code or is_non_owner or has_sens_fail:
                    kind = (
                        p.error_code
                        if is_error_code
                        else (
                            "scope_premise_conditional_ruling"
                            if p.effective_status == "conditional_owner_ruling"
                            else (
                                "scope_premise_sensitivity_unrun"
                                if has_sens_fail
                                else "scope_premise_non_owner"
                            )
                        )
                    )
                    seen_keys.add((p.id, kind))
                    premise_findings.append(
                        {
                            "source": "run",
                            "run_id": r.run_id,
                            "kind": kind,
                            "premise_id": p.id,
                            "effective_status": p.effective_status,
                            "sensitivity_check": p.sensitivity_check,
                            "inherited": p.inherited,
                            "origin_run_id": p.origin_run_id,
                            "message": (
                                sens_fail_by_pid.get(p.id)
                                or "; ".join(p.warnings)
                                or f"run {r.run_id[:8]} premise {p.id!r} ({p.effective_status})"
                            ),
                        }
                    )
            for f in sens_failures:
                if (f.premise_id, "scope_premise_sensitivity_unrun") not in seen_keys and (
                    f.premise_id.startswith("excluded_levels.")
                    or not any(p.id == f.premise_id for p in eff_list)
                ):
                    premise_findings.append(
                        {
                            "source": "run",
                            "run_id": r.run_id,
                            "kind": "excluded_levels_without_premise"
                            if f.premise_id.startswith("excluded_levels.")
                            else "scope_premise_sensitivity_unrun",
                            "premise_id": f.premise_id,
                            "effective_status": "unverified",
                            "message": f.reason,
                        }
                    )

    flagged_docs_raw = find_overridden_decision_docs(
        proj_root,
        cat_dir,
        doc_store=doc_store,
    )
    flagged_docs = [d.to_dict() for d in flagged_docs_raw]

    if check_branches:
        from bathos.branch_records import scan_branch_records

        branch_report = scan_branch_records(
            proj_root,
            cat_dir,
            include_history=all_branch_history,
            exclude_hidden=not include_hidden_runs,
            doc_store=doc_store,
        )
        branch_records_dict = branch_report.to_dict()
        branch_warnings = branch_report.branch_warnings
    else:
        branch_records_dict = {
            "git_available": False,
            "head_sha": "",
            "head_branch": "",
            "is_shallow": False,
            "off_head_files": [],
            "closure_divergences": [],
            "non_ancestor_runs": [],
            "non_ancestor_campaigns": [],
            "off_head_citations": [],
            "unresolvable_commits": [],
            "notices": ["branch_check_disabled"],
        }
        branch_warnings = []

    measure_findings: list[dict] = []
    measure_errors: list[str] = []
    effective_check_measures = check_measures or strict_measures
    if effective_check_measures:
        from bathos.linter import IssueSeverity, check_measure_provenance

        m_issues = check_measure_provenance(proj_root, strict_measures=strict_measures)
        for iss in m_issues:
            entry = {
                "severity": iss.severity.value,
                "path": str(iss.path),
                "issue": iss.issue,
                "detail": iss.detail,
            }
            measure_findings.append(entry)
            if iss.severity == IssueSeverity.ERROR:
                measure_errors.append(f"{iss.path}: {iss.detail}")

    result_dict: dict = {
        "results": results_json,
        "count": len(results_json),
        "stale_count": stale_count,
        "drift_count": drift_count,
        "output_status": output_status,
        "rebaselined_count": rebaselined_count,
        "stoichiometry_results": stoichiometry_results,
        "stoichiometry_failure_count": stoichiometry_failure_count,
        "flagged_docs": flagged_docs,
        "flagged_doc_count": len(flagged_docs),
        "premise_findings": premise_findings,
        "premise_warning_count": len(premise_findings),
        "branch_records": branch_records_dict,
        "branch_warnings": branch_warnings,
        "branch_warning_count": len(branch_warnings),
        "measure_findings": measure_findings,
        "measure_warning_count": len(measure_findings),
    }
    error_parts: list[str] = []
    if stale_count > 0 or drift_count > 0:
        # Singular "error" key -- see cli_render.render_or_exit -- matches the shipped
        # Typer `check` command's `if stale_count or drift_count: raise typer.Exit(1)`.
        error_parts.append(
            f"{stale_count} stale run(s), {drift_count} output SHA drift(s) detected"
        )
    if stoich_zero_error:
        error_parts.append(stoich_zero_error)
    elif stoichiometry_failure_count > 0:
        error_parts.append(f"{stoichiometry_failure_count} stoichiometry check failure(s) detected")
    if premise_structural_errors:
        error_parts.append("; ".join(premise_structural_errors))
    elif strict_premises and premise_findings:
        error_parts.append(
            f"{len(premise_findings)} scope premise warning(s) detected (--strict-premises)"
        )
    if flagged_docs and (check_docs or len(flagged_docs) > 0):
        error_parts.append(
            f"{len(flagged_docs)} decision doc(s) cite postmortem-overridden run/verdict(s)"
        )
    if strict_branches and branch_warnings:
        error_parts.append(
            f"{len(branch_warnings)} branch-aware record warning(s) detected (--strict-branches)"
        )
    if measure_errors:
        error_parts.append("; ".join(measure_errors))
    elif strict_measures and measure_findings:
        error_parts.append(
            f"{len(measure_findings)} measure provenance finding(s) detected (--strict-measures)"
        )
    if error_parts:
        result_dict["error"] = "; ".join(error_parts)
    return result_dict


def capability_probe_tool(
    catalog_dir: str = "",
    require_parity_ring: int | None = None,
    require_capabilities: str = "",
    require_commit: str = "",
) -> dict:
    """Machine-checkable liveness of Run.seed + the stats battery (B2-06, AC-20) and parity capability stamp (#6928).

    When any ``require_*`` argument is supplied, short-circuits via ``runtime_info.get_bathos_identity()``
    without importing ``bathos.index`` or opening ``bathos.db``.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        require_parity_ring: Minimum required parity ring level (e.g. 1)
        require_capabilities: Comma-separated required capability names
        require_commit: Required bathos git commit SHA

    Returns:
        Dict with capability/identity fields and optional ``ok``/``error_code`` on requirement failure.
    """
    if require_parity_ring is not None or require_capabilities.strip() or require_commit.strip():
        return check_capability_requirements(
            require_parity_ring=require_parity_ring,
            require_capabilities=require_capabilities,
            require_commit=require_commit,
        )
    cat_dir = _get_catalog_dir(catalog_dir or None)
    report = probe_capabilities(cat_dir)
    return {
        "seed_live": report.seed_live,
        "missing_seed_columns": list(report.missing_seed_columns),
        "stats_battery_live": report.stats_battery_live,
        "stats_unavailable_reason": report.stats_unavailable_reason,
        "bathos_version": report.bathos_version,
        "bathos_commit": report.bathos_commit,
        "commit_dirty": report.commit_dirty,
        "commit_source": report.commit_source,
        "parity_ring": report.parity_ring,
        "capabilities": list(report.capabilities),
        "warnings": list(report.warnings),
    }


def _bundle_tool_error(exc: Exception) -> dict:
    from bathos.errors import EXCEPTION_TO_CODE
    from bathos.output_tiers.reference import OutputTierError
    from bathos.query import AmbiguousRunId

    if isinstance(exc, OutputTierError):
        return _output_tier_error_result(exc)
    if isinstance(exc, AmbiguousRunId):
        code = BathosErrorCode.RUN_PREFIX_AMBIGUOUS
    else:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
    return {
        "ok": False,
        "error": str(exc),
        "error_code": code.value,
        "resolution_hint": RESOLUTION_HINTS.get(code, ""),
    }


@cisternal.tool(registry="bathos-cli", name="bundle_export", cli_group="bundle", cli_name="export")
def bundle_export_tool(
    run_id: str = "",
    output_path: str = "",
    project: str = "",
    include_outputs: bool = False,
    include_git: bool = False,
    with_campaign: bool = False,
    allow_missing_sidecar: bool = False,
    max_output_bytes: int = 512 * 1024 * 1024,
    catalog_dir: str = "",
    allow_missing_outputs: bool = False,
) -> dict:
    """Export a single run and its causal closure into a verifiable ``bathos.bundle.v1`` archive."""
    from bathos.output_tiers.reference import OutputTierError
    from bathos.query import AmbiguousRunId
    from bathos.run_bundle import export_run_bundle

    if not run_id:
        return {"error": "run_id parameter is required"}
    if not output_path:
        return {"error": "output_path (-o/--out/--output-path) is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        return export_run_bundle(
            run_id,
            output_path,
            project=project or None,
            include_outputs=include_outputs,
            include_git=include_git,
            with_campaign=with_campaign,
            allow_missing_sidecar=allow_missing_sidecar,
            max_output_bytes=max_output_bytes,
            catalog_dir=cat_dir,
            allow_missing_outputs=allow_missing_outputs,
        )
    except (BathosError, OutputTierError, AmbiguousRunId, ValueError, OSError) as exc:
        return _bundle_tool_error(exc)


bundle_export_tool.__annotations__["output_path"] = Annotated[
    str, cyclopts.Parameter(name=["--out", "-o", "--output-path"])
]


@cisternal.tool(registry="bathos-cli", name="bundle_import", cli_group="bundle", cli_name="import")
def bundle_import_tool(
    bundle_path: str = "",
    worktree_root: str = "",
    extract_outputs: str = "",
    overwrite_outputs: bool = False,
    allow_missing_sidecar: bool = False,
    max_output_bytes: int = 512 * 1024 * 1024,
    dry_run: bool = False,
    catalog_dir: str = "",
) -> dict:
    """Verify and import a ``bathos.bundle.v1`` archive into the local catalog."""
    from bathos.output_tiers.reference import OutputTierError
    from bathos.run_bundle import import_run_bundle

    if not bundle_path:
        return {"error": "bundle_path parameter is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None)
    try:
        return import_run_bundle(
            bundle_path,
            worktree_root=worktree_root or None,
            extract_outputs=extract_outputs or None,
            overwrite_outputs=overwrite_outputs,
            allow_missing_sidecar=allow_missing_sidecar,
            max_output_bytes=max_output_bytes,
            dry_run=dry_run,
            catalog_dir=cat_dir,
        )
    except (BathosError, OutputTierError, ValueError, OSError) as exc:
        return _bundle_tool_error(exc)


@cisternal.tool(registry="bathos-cli", name="sync", cli_name="sync")
def sync_tool(
    remote_name: str = "",
    pull: bool = False,
    catalog_dir: str = "",
    run_ids: list[str] | None = None,
    project: str = "",
    since: str = "",
    include_outputs: bool = False,
    with_campaign: bool = False,
    allow_missing_sidecar: bool = False,
    dry_run: bool = False,
    project_root: str | None = None,
    machine: str = "",
    status: bool = False,
    allow_missing_outputs: bool = False,
) -> dict:
    """Sync catalog to/from remote.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        remote_name: Remote name from .bth.toml (auto-selected if only one configured)
        pull: Pull from remote (default: push to remote)
        run_ids: Specific run ID(s) or prefixes to selectively pull
        project: Project slug filter for selective pull
        since: Time cutoff (e.g. '24h', '7d', or ISO-8601) for selective pull
        include_outputs: Include output blobs when pulling run bundles
        with_campaign: Include campaign events when pulling run bundles
        allow_missing_sidecar: Allow pulling runs whose raw sidecar bytes are absent
        dry_run: Resolve matching selective-pull runs with zero local writes
        project_root: Project root directory (empty = resolve from MCP root/env/cwd)
        machine: Pull every project's run log from this machine (a myxcel profile name);
            needs no project or configured remote
        allow_missing_outputs: With include_outputs, pull runs whose outputs cannot all be
            included, naming the ones left out (the remote needs a bathos that knows the flag)
        status: Show what has been received from each synced machine, without the network

    Returns:
        Dict with sync result.
    """
    from bathos.output_tiers.reference import OutputTierError
    from bathos.query import AmbiguousRunId
    from bathos.sync import selective_pull_runs

    if machine or status:
        per_project = remote_name or project or since or include_outputs or with_campaign
        if per_project or allow_missing_sidecar or allow_missing_outputs or dry_run:
            return {"error": "--machine and --status combine only with --run and --catalog-dir"}
        if status and run_ids:
            return {"error": "--status does not look up runs: use `bth sync --machine` with --run"}
        from bathos.machine_sync import machine_status, sync_machine

        machine_catalog = _get_catalog_dir(catalog_dir or None)
        try:
            if status:
                return machine_status(machine_catalog, machine=machine)
            return sync_machine(machine, machine_catalog, run_ids=run_ids or ())
        except (BathosError, AmbiguousRunId) as exc:
            return _bundle_tool_error(exc)

    try:
        root = _require_project_root(project_root, require_config=True)
    except MissingConfigError as exc:
        return {
            "ok": False,
            "error_code": BathosErrorCode.MISSING_CONFIG.value,
            "error": str(exc),
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.MISSING_CONFIG],
        }
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=root)
    # Load ProjectConfig from .bth.toml in project root
    config_path = find_project_config(root)
    if not config_path:
        return {
            "ok": False,
            "error_code": BathosErrorCode.MISSING_CONFIG.value,
            "error": f"Could not find .bth.toml in project hierarchy from {root}",
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.MISSING_CONFIG],
        }
    config = load_project_config(config_path)

    if not remote_name:
        remotes = list(config.remotes.keys())
        if len(remotes) == 0:
            return {"error": "No remotes configured. Use 'bth remote add' to add one."}
        elif len(remotes) == 1:
            remote_name = remotes[0]
        else:
            names = ", ".join(f"'{r}'" for r in sorted(remotes))
            return {"error": f"Multiple remotes configured ({names}). Specify one explicitly."}

    selective = bool(
        run_ids
        or project
        or since
        or include_outputs
        or with_campaign
        or allow_missing_sidecar
        or allow_missing_outputs
        or dry_run
    )
    if selective:
        if not pull:
            return {
                "error": "Selective pull options (--run, --project, --since, --with-outputs, --with-campaign, --dry-run) require --pull"
            }
        try:
            return selective_pull_runs(
                remote_name,
                config,
                cat_dir,
                run_ids=run_ids,
                project=project,
                since=since,
                include_outputs=include_outputs,
                with_campaign=with_campaign,
                allow_missing_sidecar=allow_missing_sidecar,
                allow_missing_outputs=allow_missing_outputs,
                dry_run=dry_run,
                project_root=config_path.parent,
            )
        except (BathosError, OutputTierError, AmbiguousRunId) as exc:
            return _bundle_tool_error(exc)
        except (ValueError, RuntimeError) as exc:
            return {"error": str(exc)}

    result = sync_catalog(remote_name, config, cat_dir, pull=pull)
    result_dict: dict[str, Any] = {
        "transferred": result.transferred,
        "duration_s": result.duration_s,
        "remote": result.remote,
        "filtered": result.filtered,
    }

    # Cluster log pull (spec "Cluster", delivery step 4 wave d): only on
    # --pull, and only once the local flag is on -- with the flag off, sync
    # behaves exactly as today (spec "Cluster" + "Mode").
    if pull:
        from bathos.runlog.mode import is_log_mode

        if is_log_mode(cat_dir):
            from bathos.runlog.ingest import run_ingest
            from bathos.runlog.project_id import read_project_id
            from bathos.runlog.resolve import resolve_log_root
            from bathos.sync import pull_cluster_log

            resolution = resolve_log_root(config_path.parent)
            if not resolution.unaffiliated:
                project_id = read_project_id(resolution.main_root / ".bth.toml")
                try:
                    pull_result = pull_cluster_log(
                        remote_name, config, resolution.main_root, project_id
                    )
                except Exception as e:
                    result_dict["cluster_log_pulled"] = False
                    result_dict["cluster_log_pull_error"] = str(e)
                else:
                    result_dict["cluster_log_pulled"] = pull_result.any_pulled
                    if pull_result.failures:
                        result_dict["cluster_log_pull_failures"] = pull_result.failures
            report = run_ingest(cat_dir)
            result_dict["ingest_report"] = {
                "new_events": report.new_events,
                "skipped_existing": report.skipped_existing,
                "quarantined": report.quarantined,
                "entities_refolded": report.entities_refolded,
            }

    return result_dict


sync_tool.__annotations__["run_ids"] = Annotated[
    list[str] | None, cyclopts.Parameter(name=["--run", "--run-id"])
]
sync_tool.__annotations__["include_outputs"] = Annotated[
    bool, cyclopts.Parameter(name=["--with-outputs", "--include-outputs"])
]


@cisternal.tool(registry="bathos-cli", name="init", cli_name="init")
def init_tool(
    project_root: str = "",
    catalog_dir: str = "",
    slug: str = "",
    remote: str = "",
    slurm_partition: str = "",
    assign_id: bool = False,
) -> dict:
    """Initialize project with bathos, or retrofit a project id (D7).

    Args:
        project_root: Project root directory (empty = current directory)
        catalog_dir: Catalog directory (empty = use default)
        slug: Project slug (ignored when assign_id is set)
        remote: Remote in host:path format
        slurm_partition: Default SLURM partition
        assign_id: Retrofit a `[project] id` onto an EXISTING project's
            `.bth.toml` (spec 260925 D7) instead of running full init.
            Idempotent: a project that already has an id keeps it.

    Returns:
        Dict with init result
    """
    root = _require_project_root(project_root)

    if assign_id:
        from bathos.init import assign_id_to_existing_project

        project_id, minted, registered = assign_id_to_existing_project(root)
        return {
            "project_root": str(root),
            "project_id": project_id,
            "minted": minted,
            "registered": registered,
        }

    if not slug:
        return {"error": "slug parameter is required"}
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=root if root.exists() else None)
    report = init_project(
        root,
        slug=slug,
        catalog_dir=cat_dir,
        remote=remote or None,
        slurm_partition=slurm_partition or None,
    )
    init_catalog(cat_dir)
    return {
        "initialized": True,
        "catalog_dir": str(cat_dir),
        "project_root": str(root),
        "slug": slug,
        # Debt #1952: on an already-initialized project, .bth.toml is merged rather than
        # overwritten -- this reports exactly what changed vs. what survived untouched.
        "bth_toml_created": report.created,
        "bth_toml_added": report.added,
        "bth_toml_preserved": report.preserved,
        "bth_toml_skipped_requests": report.skipped_requests,
    }


@cisternal.tool(registry="bathos-cli", name="log_restore", cli_group="log", cli_name="restore")
def log_restore_tool(project_root: str = "") -> dict:
    """Restore a project's run log from its mirror (spec 260925 D7, AC-14, AC-27).

    Copies back into `<main root>/.bth/log/` every event present in
    `~/.bth/log-mirror/` for this project that the project log lacks, except
    one that belongs to another currently live root sharing the same project
    id (a genuine fork never receives the other copy's own events).

    Args:
        project_root: A path inside the project to restore (empty = resolve
            from cwd via the same worktree-aware ladder `bth run` uses)

    Returns:
        Dict with restored/already_present/skipped_other_live_root counts
    """
    from bathos.runlog.project_id import read_project_id
    from bathos.runlog.resolve import resolve_log_root
    from bathos.runlog.restore import restore_from_mirror

    root = _require_project_root(project_root)
    resolution = resolve_log_root(root)
    if resolution.unaffiliated:
        return {
            "error": "no git repository and no .bth.toml found under this root; nothing to restore"
        }

    project_id = read_project_id(resolution.main_root / ".bth.toml")
    slug = None
    if project_id is None:
        cfg_path = find_project_config(resolution.main_root)
        if cfg_path is not None:
            try:
                slug = load_project_config(cfg_path).slug
            except Exception:
                slug = None

    report = restore_from_mirror(resolution.main_root, project_id=project_id, slug=slug)
    return {
        "main_root": str(resolution.main_root),
        "project_id": project_id,
        "restored": report.restored,
        "already_present": report.already_present,
        "skipped_other_live_root": report.skipped_other_live_root,
        "segments_written": [str(p) for p in report.segments_written],
    }


def _bare_script_argv(
    script_path: str, args: list[str], cwd: Path | None
) -> tuple[list[str], str | None]:
    """argv for a bare ``.py`` script, plus an optional warning (debt #2236).

    ``sys.executable`` is bathos's OWN tool-isolated interpreter, so a project script that
    imports project-local packages dies with ModuleNotFoundError. When the workspace (cwd)
    has an existing ``.venv`` and ``uv`` is on PATH, run through ``uv run --no-sync python``
    (``--no-sync``: a bare ``uv run`` silently re-syncs and reverts hand-installed wheels).
    A ``pyproject.toml`` alone is not enough: ``uv run`` would then create a fresh, empty
    ``.venv`` in the project as a side effect. Otherwise keep the old behaviour but say so.
    """
    import shutil

    in_project = cwd is not None and (cwd / ".venv").is_dir()
    if in_project and shutil.which("uv"):
        return ["uv", "run", "--no-sync", "python", script_path] + args, None
    if in_project:
        reason = "`uv` was not found on PATH, so the project venv could not be used"
    else:
        reason = (
            "no .venv found in the working directory (create one with `uv sync`; "
            "a pyproject.toml alone is not used, to avoid creating a venv implicitly)"
        )
    return [sys.executable, script_path] + args, (
        f"script ran under bathos's own interpreter ({sys.executable}), not a project "
        f"venv: {reason}. Project-local imports may fail; pass an explicit command "
        "(e.g. script_path='uv', args=['run', 'python', 'script.py']) to choose one."
    )


def run_tool(
    script_path: str = "",
    args: list[str] | None = None,
    project_slug: str = "",
    catalog_dir: str = "",
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    agent_mode: str = "",
    derived_from: str = "",
    campaign_id: str = "",
    no_sidecar: bool = False,
    sidecar: str = "",
    allow_stale: bool = False,
    component_id: str = "",
    component_sidecar_sha256: str = "",
    seed: int | None = None,
    from_observation: str = "",
    allow_unbound_outputs: bool = False,
    on_remote: str = "",
    remote_worktree: str = "",
    push_bundle: bool = False,
    remote_bth: str = "",
    coverage_validation: bool = False,
    deciding_check_for: str = "",
    inputs: list[str] | None = None,
    project_root: str | None = None,
    require_clean: bool = False,
    allow_dirty_reason: str = "",
    pristine: bool = False,
    pristine_root: str = "",
    pristine_share: list[str] | None = None,
    heldout_fast_path: bool = False,
    allow_unpushed_reason: str = "",
) -> dict:
    """Run a script and record provenance.

    Args:
        script_path: Path to script
        args: Command-line arguments
        project_slug: Project slug (default: 'default')
        catalog_dir: Catalog directory (empty = use default)
        output_paths: Registered output files
        tags: Search tags
        agent_mode: Agent mode ('collaborative', 'autonomous', or '')
        derived_from: Parent run ID (for parametric sweeps)
        campaign_id: Campaign ID to associate run with
        no_sidecar: Skip sidecar requirement (for exploratory runs)
        sidecar: Explicit path to sidecar .bth.toml (overrides adjacent discovery)
        allow_stale: Run anyway despite the sidecar's [status] stale=true flag
        component_id: xtrax composition-node/StageBundle-slot ID this run binds to (B2-08 bridge)
        component_sidecar_sha256: SHA256 of the component-level sidecar for
            component_id (B2-08 bridge)
        seed: RNG seed this run was launched with, recorded as Run.seed so seed-floor gates can
            see it. bathos does not seed anything itself: the value is exported to the script as
            $BTH_SEED and the script must honour it. A `--seed` placed AFTER the script path
            belongs to the script and is not read here.
        from_observation: Exploratory observation ID linked to this run
        allow_unbound_outputs: Allow remote runs without declared outputs (Option E override)
        on_remote: Remote name from .bth.toml [remotes.<name>] to execute on via SSH (Option D)
        remote_worktree: Remote checkout/worktree directory override (default: remote_root)
        push_bundle: Push local HEAD commit via git bundle to remote worktree before running
        remote_bth: Explicit remote `bth` executable/command override

    Returns:
        Dict with run result or structured gate error
    """
    if not script_path:
        return {"error": "script_path parameter is required"}
    if no_sidecar and sidecar:
        return {"error": "Cannot specify both sidecar and no_sidecar"}
    if args is None:
        args = []
    output_paths = normalise_output_paths(output_paths)
    tags = normalise_tags(tags)

    ws_root = _require_project_root(project_root, require_exists=True)

    if on_remote:
        if pristine:
            return {
                "ok": False,
                "error": "--bth-pristine cannot be combined with --bth-on-remote; push a clean commit and run remotely instead.",
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        if heldout_fast_path:
            return {
                "ok": False,
                "error": "--heldout-fast-path cannot be combined with --bth-on-remote.",
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        from bathos.errors import (
            PushedGateConfigError,
            RemoteLaunchError,
            RemoteOutputsUndeclaredError,
            UnpushedRunCodeError,
        )
        from bathos.remote_run import launch_remote_run

        cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws_root)
        slug = project_slug or _resolve_required_project_slug(ws_root)
        try:
            remote_res = launch_remote_run(
                script_path=script_path,
                args=args,
                remote_name=on_remote,
                project_slug=slug,
                catalog_dir=cat_dir,
                output_paths=output_paths,
                tags=tags,
                cwd=ws_root,
                agent_mode=agent_mode or None,
                no_sidecar=no_sidecar,
                sidecar_path=sidecar or None,
                allow_stale=allow_stale,
                derived_from=derived_from or None,
                campaign_id=campaign_id or None,
                component_id=component_id or None,
                component_sidecar_sha256=component_sidecar_sha256 or None,
                seed=seed,
                from_observation=from_observation or None,
                allow_unbound_outputs=allow_unbound_outputs,
                remote_worktree=remote_worktree or None,
                push_bundle=push_bundle,
                remote_bth=remote_bth or None,
                deciding_check_for=deciding_check_for,
                allow_unpushed_reason=allow_unpushed_reason,
            )
        except UnpushedRunCodeError as exc:
            # The pushed-branch gate refused before any stub or SSH call (#4272, FR-11).
            from bathos.pushed_gate import refusal_payload, short_refusal, surface_var

            payload = exc.payload or {}
            if "pushed_gate" in payload:  # word the hint for this caller
                payload = refusal_payload(
                    payload["pushed_gate"], surface=surface_var.get() or "mcp"
                )
            return {
                "ok": False,
                "error": str(exc),
                "error_code": BathosErrorCode.UNPUSHED_RUN_CODE.value,
                **short_refusal(payload),
            }
        except PushedGateConfigError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": exc.hint,
            }
        except RemoteOutputsUndeclaredError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "error_code": BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED],
            }
        except RemoteLaunchError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "error_code": BathosErrorCode.REMOTE_LAUNCH_FAILED.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.REMOTE_LAUNCH_FAILED],
            }
        response: dict[str, Any] = {
            "script_path": script_path,
            "run_id": remote_res["run_id"],
            "exit_code": remote_res["exit_code"],
            "success": remote_res["exit_code"] == 0,
            "remote": remote_res["remote"],
            "host": remote_res["host"],
            "remote_worktree": remote_res["remote_worktree"],
            "remote_log_mode": remote_res["remote_log_mode"],
            "import_method": remote_res["import_method"],
            "import_status": remote_res.get("import_status"),
            "bundle_sha256": remote_res.get("bundle_sha256"),
            "warnings": list(remote_res.get("advisories") or []),
        }
        if remote_res.get("outcome"):
            response["outcome"] = remote_res["outcome"]
        return response

    # Construct argv. Two shapes reach this function under the one `script_path`
    # + `*args` signature, and they need DIFFERENT treatment (debt: `bth run`
    # blocks all tracked runs in projects whose scripts need their own venv,
    # e.g. protamer/proxide -- see using-bathos skill's documented
    # `bth run -- uv run python scripts/train.py ...` usage):
    #
    # 1. A bare `.py` script (`bth run scripts/train.py ...`, no interpreter of
    #    its own named): prepend THIS process's interpreter, not a bare
    #    "python" -- machines without an unprefixed `python` on PATH
    #    (python3-only systems) made Popen raise FileNotFoundError, which
    #    run_script swallowed into a bare exit_code=1. sys.executable is also
    #    the interpreter guaranteed to satisfy BTH_RESULTS_PATH plumbing.
    # 2. An already-a-command first token (`bth run -- uv run python
    #    scripts/train.py ...` -- script_path="uv", args=("run", "python",
    #    ...)): exec it AS GIVEN. Prepending sys.executable here silently
    #    replaced the user's whole command with `<bathos's own interpreter>
    #    uv run python ...`, which tries to open a file literally named "uv"
    #    and ignores everything the user meant to run -- and, worse, runs
    #    ANY bare `.py` target under bathos's own tool-isolated interpreter
    #    even when the user named a different one (`bth run -- python3 -c
    #    "..."` : script_path="python3" [not sys.executable], "-c" and its
    #    payload silently discarded as a script-name-that-doesn't-exist
    #    lookup). A project script that imports project-local packages
    #    (e.g. proxide) is never installed into bathos's own tool venv, so
    #    case 1's prepend fails every such script with a ModuleNotFoundError
    #    that has nothing to do with the script itself.
    interpreter_warning: str | None = None
    if script_path.endswith(".py"):
        argv, interpreter_warning = _bare_script_argv(script_path, args, ws_root)
    else:
        argv = [script_path] + args

    # Resolve parameters. Unlike _get_project_slug's other call sites, `run`
    # must hard-fail with no configured slug rather than silently defaulting
    # to "default" -- matching the pre-cutover Typer `run` command's
    # _require_project_slug() and cli_common.soft_project_slug()'s own
    # docstring, which documents `run` as a slug-required command.
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws_root)
    slug = project_slug or _resolve_required_project_slug(ws_root)

    # Clear any stale value before calling run_script: two early-return paths in
    # run_script (invalid sidecar, gate-check failure) bail before a Run is ever
    # constructed/persisted, and thus never touch run_uuid_var themselves — without
    # this reset a failed call in the same context could report a prior call's ID.
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        DirtyWorkingTreeError,
        PristineUnsupportedError,
        RemoteLaunchError,
        RemoteOutputsUndeclaredError,
    )
    from bathos.runner import run_outcome_var

    run_uuid_var.set(None)
    outcome_token = run_outcome_var.set(None)

    # run_script runs in-process, so its stderr advisories never reach an MCP caller: collect
    # them through run_advisories_var and return them as `warnings` (spec 261026 D2).
    advisories: list[dict] = []
    advisories_token = run_advisories_var.set(advisories)

    # Call run_script with new parameters
    norm_inputs = normalise_output_paths(inputs) if inputs is not None else []
    extra_run_kwargs: dict[str, Any] = {}
    if norm_inputs:
        extra_run_kwargs["inputs"] = norm_inputs
    if require_clean:
        extra_run_kwargs["require_clean"] = True
    if allow_dirty_reason:
        extra_run_kwargs["allow_dirty_reason"] = allow_dirty_reason
    if pristine:
        extra_run_kwargs["pristine"] = True
    if pristine_root:
        extra_run_kwargs["pristine_root"] = pristine_root
    if pristine_share:
        extra_run_kwargs["pristine_share"] = list(pristine_share)
    if heldout_fast_path:
        extra_run_kwargs["heldout_fast_path"] = True
    if allow_unpushed_reason:
        extra_run_kwargs["allow_unpushed_reason"] = allow_unpushed_reason
    try:
        exit_code = run_script(
            argv=argv,
            project_slug=slug,
            catalog_dir=cat_dir,
            output_paths=output_paths,
            tags=tags,
            cwd=ws_root,
            agent_mode=agent_mode or None,
            no_sidecar=no_sidecar,
            sidecar_path=sidecar or None,
            allow_stale=allow_stale,
            derived_from=derived_from or None,
            campaign_id=campaign_id or None,
            component_id=component_id or None,
            component_sidecar_sha256=component_sidecar_sha256 or None,
            seed=seed,
            from_observation=from_observation or None,
            allow_unbound_outputs=allow_unbound_outputs,
            coverage_validation=coverage_validation,
            deciding_check_for=deciding_check_for or None,
            **extra_run_kwargs,
        )
        outcome_pair = run_outcome_var.get(None)
    except (PristineUnsupportedError, DirtyWorkingTreeError) as exc:
        err_code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.DIRTY_WORKING_TREE)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": err_code.value,
            "resolution_hint": RESOLUTION_HINTS[err_code],
        }
    except RemoteOutputsUndeclaredError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "error_code": BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.REMOTE_OUTPUTS_UNDECLARED],
        }
    except RemoteLaunchError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "error_code": BathosErrorCode.REMOTE_LAUNCH_FAILED.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.REMOTE_LAUNCH_FAILED],
        }
    finally:
        run_advisories_var.reset(advisories_token)
        run_outcome_var.reset(outcome_token)

    # run_script doesn't return the Run it creates (its return type is a plain
    # exit_code int, relied on elsewhere — cli.py's typer.Exit(exit_code) and 29
    # assertions in tests/test_runner.py), but it does stash the run's id in this
    # contextvar as a side effect (runner.py) — the same mechanism harness_run.py
    # already reads post-call to recover the id without changing run_script's shape.
    run_id = run_uuid_var.get(None) or ""

    response = {
        "script_path": script_path,
        "run_id": run_id,
        "exit_code": exit_code,
        "success": exit_code == 0,
        "warnings": advisories,
    }
    if outcome_pair is not None:
        outcome_val, outcome_reason = outcome_pair
        if outcome_val:
            response["outcome"] = outcome_val
        if outcome_reason:
            response["outcome_error_reason"] = outcome_reason

    # #3097 Propagate pre-execution or post-execution epistemic blocks/errors cleanly
    if exit_code != 0:
        refusal_codes = {
            BathosErrorCode.EPISTEMIC_OUTCOME_INVALID.value,
            BathosErrorCode.ESCALATION_PACKET_NOT_FOUND.value,
            BathosErrorCode.ESCALATION_PACKET_INVALID.value,
            BathosErrorCode.ESCALATION_PACKET_CONFLICT.value,
            BathosErrorCode.EPISTEMIC_UNDECIDABLE_BLOCKED.value,
            BathosErrorCode.EPISTEMIC_SCOPE_BLOCKED.value,
            BathosErrorCode.CAPABILITY_SKEW.value,
            BathosErrorCode.DIRTY_WORKING_TREE.value,
            BathosErrorCode.UNPUSHED_RUN_CODE.value,
        }
        cfg_adv = next(
            (a for a in advisories if a.get("code") == "pushed_gate_config_invalid"), None
        )
        ep_adv = next((a for a in advisories if a.get("code") in refusal_codes), None)
        if cfg_adv is not None:
            # #4272: a malformed [run.pushed] table is invalid_param, not a gate refusal code.
            response["ok"] = False
            response["error_code"] = BathosErrorCode.INVALID_PARAM.value
            response["error"] = cfg_adv.get("error", "")
            response["resolution_hint"] = cfg_adv.get("resolution_hint", "")
        elif ep_adv is not None:
            response["ok"] = False
            response["error_code"] = ep_adv["code"]
            response["error"] = ep_adv.get("message", "Gate refused run")
            response["resolution_hint"] = ep_adv.get("resolution_hint", "")
            if "cleanliness" in ep_adv:
                response["cleanliness"] = ep_adv["cleanliness"]
            if "refusal" in ep_adv:
                # #4272: one short object; the hint is not repeated under `warnings`.
                response.update(ep_adv["refusal"])
                response["warnings"] = [a for a in advisories if a is not ep_adv]
        elif outcome_pair is not None and outcome_pair[1]:
            with contextlib.suppress(Exception):
                parsed_reason = json.loads(outcome_pair[1])
                if (
                    isinstance(parsed_reason, dict)
                    and parsed_reason.get("error_code") in refusal_codes
                ):
                    ec = parsed_reason["error_code"]
                    response["ok"] = False
                    response["error_code"] = ec
                    response["error"] = parsed_reason.get("error", outcome_pair[1])
                    with contextlib.suppress(ValueError):
                        response["resolution_hint"] = RESOLUTION_HINTS.get(BathosErrorCode(ec), "")

    # Nothing ran when the pushed gate refused, so say nothing about the interpreter (#4272).
    refused_unrun = response.get("error_code") == BathosErrorCode.UNPUSHED_RUN_CODE.value
    if interpreter_warning and not refused_unrun:
        response["warning"] = interpreter_warning
    if run_id and os.environ.get("SLURM_JOB_ID", "").strip():
        response["ingest_skipped"] = True
        response["ingest_skip_reason"] = "SLURM_JOB_ID"
        response["ingest_notice"] = (
            f"Run {run_id[:8]} recorded to segment/cool tier only (not ingested under SLURM); "
            "run `bth compact` off-cluster to index this run."
        )
    return response


def _run_tool_with_separator_flag(fn, raw_argv, /, **kwargs):
    """Call `fn(**kwargs)` with the `bth run` separator flag set (#4299).

    cyclopts strips the first bare `--` before `run_cli_tool` sees its arguments, so the
    CLI wrapper reads it from the process argv and hands it to the passthrough check.
    """
    from bathos.passthrough_hints import explicit_separator_var

    token = explicit_separator_var.set("--" in raw_argv)
    try:
        return fn(**kwargs)
    finally:
        explicit_separator_var.reset(token)


@cisternal.tool(registry="bathos-cli", name="run", cli_name="run")
def run_cli_tool(
    script_path: str = "",
    *args: str,
    project_slug: str = "",
    catalog_dir: str = "",
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    agent_mode: str = "",
    derived_from: str = "",
    campaign_id: str = "",
    no_sidecar: bool = False,
    sidecar: str = "",
    allow_stale: bool = False,
    component_id: str = "",
    component_sidecar_sha256: str = "",
    bth_seed: int | None = None,
    from_observation: str = "",
    bth_allow_unbound_outputs: bool = False,
    bth_on_remote: str = "",
    bth_remote_worktree: str = "",
    bth_push_bundle: bool = False,
    bth_remote_bth: str = "",
    coverage_validation: bool = False,
    deciding_check_for: str = "",
    inputs: list[str] | None = None,
    bth_project_root: str = "",
    bth_require_clean: bool = False,
    bth_allow_dirty_reason: str = "",
    bth_pristine: bool = False,
    bth_pristine_root: str = "",
    bth_pristine_share: list[str] | None = None,
    heldout_fast_path: bool = False,
    bth_allow_unpushed_reason: str = "",
) -> dict:
    """CLI-facing wrapper over run_tool: propagates the run script's own exit
    code as the `bth run` process's exit code (matching the shipped Typer
    `run` command's `raise typer.Exit(exit_code)` behavior).

    The CLI flag is `--bth-seed`, not `--seed`: cyclopts consumes a known option anywhere on the
    line, so a `--seed` flag would silently steal a script's own `bth run train.py --seed 3`,
    leaving Run.seed recorded as 3 while the script ran with its default (a false provenance
    claim). The MCP `run` tool passes script args as a separate list, so it keeps `seed`.

    A separate function from run_tool (rather than folding this into run_tool
    itself) because cli_render.render_or_exit's generic dict-error convention
    only supports a binary exit 0/1 via a singular "error" key -- it cannot
    pass through an arbitrary exit code, and get_run_tool (the `show`
    command) also has a top-level "exit_code" field with unrelated meaning (a
    run's OWN recorded exit_code, not the `bth show` process's), so a generic
    "exit_code"-in-any-result convention in render_or_exit would silently
    break `bth show` on any failed run.
    """
    from bathos.pushed_gate import surface_var

    surface_token = surface_var.set("cli")
    try:
        result = _run_tool_with_separator_flag(
            run_tool,
            sys.argv[1:],
            script_path=script_path,
            args=list(args),
            project_slug=project_slug,
            catalog_dir=catalog_dir,
            output_paths=output_paths,
            tags=tags,
            agent_mode=agent_mode,
            derived_from=derived_from,
            campaign_id=campaign_id,
            no_sidecar=no_sidecar,
            sidecar=sidecar,
            allow_stale=allow_stale,
            component_id=component_id,
            component_sidecar_sha256=component_sidecar_sha256,
            seed=bth_seed,
            from_observation=from_observation,
            allow_unbound_outputs=bth_allow_unbound_outputs,
            on_remote=bth_on_remote,
            remote_worktree=bth_remote_worktree,
            push_bundle=bth_push_bundle,
            remote_bth=bth_remote_bth,
            coverage_validation=coverage_validation,
            deciding_check_for=deciding_check_for,
            inputs=inputs,
            project_root=bth_project_root or None,
            require_clean=bth_require_clean,
            allow_dirty_reason=bth_allow_dirty_reason,
            pristine=bth_pristine,
            pristine_root=bth_pristine_root,
            pristine_share=bth_pristine_share,
            heldout_fast_path=heldout_fast_path,
            allow_unpushed_reason=bth_allow_unpushed_reason,
        )
    finally:
        surface_var.reset(surface_token)
    print(json.dumps(result, indent=2, default=str))
    raise SystemExit(1 if result.get("error") else result.get("exit_code", 0))


# cisternal.wire()'s CLI closure (wired.py's _make_cli_cmd) copies
# __annotations__ verbatim from this function and rebuilds a Signature via
# plain inspect.signature() (no eval_str) against that closure's OWN globals
# -- which don't include this module's `cyclopts`/`Annotated` names. Because
# this module has `from __future__ import annotations`, a source-level
# `*args: Annotated[str, cyclopts.Parameter(allow_leading_hyphen=True)]`
# would be stored as a *string* and later fail with `NameError: name
# 'Annotated' is not defined` when cyclopts resolves it via
# get_type_hints(cli_cmd) (verified empirically -- this is the same
# limitation documented for `--campaign` -> `--campaign-id`). Mutating
# __annotations__ here, after the def, stores the real (already-evaluated)
# Annotated object instead of a string, so no name resolution is needed
# downstream. Without allow_leading_hyphen, cyclopts' positional/variadic
# parser rejects any leading-hyphen token (e.g. `--lr`) as an unrecognized
# option before it ever reaches this function -- the exact `bth run
# --script-path x --lr 0.01` regression this restores passthrough for.
run_cli_tool.__annotations__["args"] = Annotated[str, cyclopts.Parameter(allow_leading_hyphen=True)]


@cisternal.tool(
    registry="bathos-cli", name="campaign_create", cli_group="campaign", cli_name="create"
)
def campaign_create_tool(
    name: str = "",
    mode: str = "exploration",
    project_slug: str = "",
    catalog_dir: str = "",
    question: str = "",
    hypothesis: str = "",
    parent_campaign_id: str = "",
    avenue_id: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Create a new experiment campaign.

    Args:
        name: Campaign name
        mode: Campaign mode ('exploration', 'confirmation', or 'sequential')
        project_slug: Project slug (default: from config or 'default')
        catalog_dir: Catalog directory (empty = use default)
        question: Research question (optional)
        hypothesis: Research hypothesis (optional)
        parent_campaign_id: Parent campaign ID, for lineage (optional)
        avenue_id: Optional research avenue ID linking to .bth/closures.toml
        target_metric: Primary target metric name
        metric_role: Role of target_metric ('', 'intermediate', or 'end')
        end_metric: Downstream end metric name (required when metric_role='intermediate')
        headroom_run_id: Completed oracle-vs-baseline headroom run ID on end_metric
        headroom_waiver: Explicit non-placeholder waiver rationale when headroom_run_id is omitted
        headroom_waiver_owner: Non-placeholder human/PI owner name for waived headroom
        scope_n: Optional structured sample/system size bound
        scope_model: Optional structured model family bound
        scope_regime: Optional structured regime descriptor
        scope_change: Non-placeholder description of scope delta when re-entering an avenue
        workspace_root: Project workspace root directory (optional)

    Returns:
        Dict with campaign details or error
    """
    if not name:
        return {"error": "name parameter is required"}
    if mode not in CAMPAIGN_MODES:
        return {"error": f"mode must be one of {list(CAMPAIGN_MODES)}, got {mode!r}"}

    eff_root = _coalesce_root(project_root, workspace_root)
    resolved_root = _require_project_root(eff_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=resolved_root)
    slug = project_slug or _get_project_slug(project_root=resolved_root)
    env_ws = _normalize_root_arg(os.environ.get("BTH_WORKSPACE_ROOT"))
    ws_arg = (
        str(resolved_root)
        if (
            eff_root is not None
            or _workspace_context_source() in ("explicit_arg", "mcp_root")
            or env_ws is not None
        )
        else None
    )

    from bathos.campaigns import connect_catalog_db, list_campaigns
    from bathos.catalog import init_catalog
    from bathos.compact import compact
    from bathos.errors import EXCEPTION_TO_CODE, BathosError
    from bathos.runlog.emit import unit_of_work

    parsed_scope_n: int | str | None = (
        int(scope_n.strip()) if scope_n.strip().isdigit() else (scope_n.strip() or None)
    )

    # One unit of work: connecting and creating see the same mode (#2843).
    with unit_of_work(cat_dir):
        db = connect_catalog_db(cat_dir, read_only=False)
        if db is None:
            init_catalog(cat_dir)
            compact(cat_dir)
            db = connect_catalog_db(cat_dir, read_only=False)
        if db is None:
            return {"error": f"Catalog database not found at {cat_dir / 'bathos.db'}"}
        try:
            existing = [
                c
                for c in list_campaigns(db, project_slug=slug, status="open", catalog_dir=cat_dir)
                if c.name == name
            ]
            campaign = create_campaign(
                db,
                name=name,
                project_slug=slug,
                mode=mode,
                question=question or None,
                hypothesis=hypothesis or None,
                parent_campaign_id=parent_campaign_id or None,
                catalog_dir=cat_dir,
                avenue_id=avenue_id,
                target_metric=target_metric,
                metric_role=metric_role,
                end_metric=end_metric,
                headroom_run_id=headroom_run_id,
                headroom_waiver=headroom_waiver,
                headroom_waiver_owner=headroom_waiver_owner,
                scope_n=parsed_scope_n,
                scope_model=scope_model,
                scope_regime=scope_regime,
                scope_change=scope_change,
                workspace_root=ws_arg,
            )
            result = {
                "campaign_id": campaign.id,
                "name": campaign.name,
                "mode": campaign.mode,
                "status": campaign.status,
                "started_at": campaign.started_at,
            }
            if existing:
                ids = ", ".join(c.id[:8] for c in existing)
                result["warning"] = (
                    f"{len(existing)} open campaign(s) named {name!r} already exist: {ids}"
                )
            return result
        except CampaignError as e:
            return {"error": str(e) or type(e).__name__}
        except BathosError as e:
            mapped_code = getattr(e, "code", None) or EXCEPTION_TO_CODE.get(
                type(e).__name__, BathosErrorCode.INTERNAL
            )
            code_val = mapped_code.value if isinstance(mapped_code, Enum) else str(mapped_code)
            hint = (
                RESOLUTION_HINTS.get(mapped_code, "")
                if isinstance(mapped_code, BathosErrorCode)
                else ""
            )
            return {
                "error": str(e) or type(e).__name__,
                "error_code": code_val,
                "resolution_hint": hint,
            }
        finally:
            db.close()


@cisternal.tool(registry="bathos-cli", name="campaign_list", cli_group="campaign", cli_name="ls")
def campaign_list_tool(
    catalog_dir: str = "",
    project_slug: str = "",
    status: str = "",
    project_root: str | None = None,
) -> dict:
    """List campaigns with optional filters.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        project_slug: Filter by project slug
        status: Filter by status ('open', 'concluded')
        project_root: Optional project root directory for .bth.toml resolution

    Returns:
        Dict with campaigns array
    """
    resolved_root = _resolve_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=resolved_root)
    slug = project_slug or _get_project_slug(project_root=resolved_root)

    from bathos.campaigns import connect_catalog_db

    db = connect_catalog_db(cat_dir, read_only=True)
    try:
        campaigns = list_campaigns(
            db, project_slug=slug, status=status or None, catalog_dir=cat_dir
        )
        campaigns_json = [
            {
                "id": c.id,
                "name": c.name,
                "mode": c.mode,
                "status": c.status,
                "started_at": c.started_at,
                "concluded_at": c.concluded_at,
                "outcome_label": c.outcome_label,
            }
            for c in campaigns
        ]
        return {"campaigns": campaigns_json, "count": len(campaigns_json)}
    finally:
        if db is not None:
            db.close()


@cisternal.tool(
    registry="bathos-cli", name="campaign_review", cli_group="campaign", cli_name="review"
)
def campaign_review_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Review campaign statistics and anomalies.

    Args:
        campaign_id: Campaign ID to review
        catalog_dir: Catalog directory (empty = use default)
        workspace_root: Optional workspace root for verdict/amendment/banner/direction resolution
        project_root: Optional project root directory (alias/fallback for workspace_root)

    Returns:
        Dict with campaign review (residual rate, outcome distribution, anomalies)
    """
    if not campaign_id:
        return {"error": "campaign_id parameter is required"}

    eff_root = _coalesce_root(project_root, workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=eff_root)
    ws_root = eff_root.expanduser().resolve() if eff_root is not None else _review_workspace()

    from bathos.campaigns import connect_catalog_db

    db = connect_catalog_db(cat_dir, read_only=True)
    try:
        review = review_campaign(db, campaign_id, catalog_dir=cat_dir, workspace_root=ws_root)
        return review
    finally:
        if db is not None:
            db.close()


@cisternal.tool(
    registry="bathos-cli",
    name="campaign_approval_status",
    cli_group="campaign",
    cli_name="approval-status",
)
def campaign_approval_status_tool(
    project_root: str = "",
    batch: str = "",
    campaign_id: str = "",
    json_output: bool = False,
) -> dict:
    """Inspect T2-32 campaign approval status read-only (#3633).

    Args:
        project_root: Repository root (empty = auto-resolve workspace)
        batch: Optional batch name filter
        campaign_id: Optional campaign ID filter
        json_output: Emit pure JSON without human summary message

    Returns:
        Dict with approval status items, counts, owner, tags, and scope premises
    """
    from bathos.approval import inspect_approval_status
    from bathos.errors import EXCEPTION_TO_CODE, CampaignApprovalError

    try:
        resolved_root = _require_project_root(project_root)
        out = inspect_approval_status(
            repo_root=resolved_root,
            batch=batch,
            campaign_id=campaign_id,
        )
    except CampaignApprovalError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CAMPAIGN_APPROVAL_ERROR)
        return {
            "ok": False,
            "error_code": code.value,
            "error": str(exc),
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }

    if not json_output:
        items = out.get("items", [])
        if not items:
            out["message"] = (
                f"No approval requests, gates, or approval-bound campaigns found in {out['repo_root']}."
            )
        else:
            lines = [
                f"Campaign Approval Status ({out['repo_root']}) | OWNER: {out.get('owner') or 'none'}"
            ]
            for it in items:
                cid = it.get("campaign_id") or "<invalid>"
                st = it.get("status", "unknown")
                b = it.get("batch", "")
                exp = it.get("expires_at")
                exp_str = f" expires={exp}" if exp else ""
                tag_str = f" tags={','.join(it.get('tags', []))}" if it.get("tags") else ""
                prem_cnt = len(it.get("scope_premises", []))
                unrun_cnt = it.get("unrun_sensitivity_count", 0)
                prem_str = f" premises={prem_cnt}(unrun_sens={unrun_cnt})" if prem_cnt else ""
                reason_str = f" :: {'; '.join(it['reasons'])}" if it.get("reasons") else ""
                lines.append(
                    f"  - [{st}] {cid} (batch={b}{exp_str}{tag_str}{prem_str}){reason_str}"
                )
            out["message"] = "\n".join(lines)
    return out


campaign_approval_status_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


def _parse_optional_json_dict(raw: Any, field_name: str) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError as exc:
            from bathos.errors import EpistemicOutcomeInvalidError

            raise EpistemicOutcomeInvalidError(f"Invalid JSON for {field_name}: {exc}") from exc
        if not isinstance(parsed, dict):
            from bathos.errors import EpistemicOutcomeInvalidError

            raise EpistemicOutcomeInvalidError(f"{field_name} JSON must decode to an object")
        return parsed
    from bathos.errors import EpistemicOutcomeInvalidError

    raise EpistemicOutcomeInvalidError(f"{field_name} must be a dict or JSON object string")


@cisternal.tool(
    registry="bathos-cli", name="campaign_conclude", cli_group="campaign", cli_name="conclude"
)
def campaign_conclude_tool(
    campaign_id: str = "",
    outcome_label: str = "",
    conclusion: str = "",
    catalog_dir: str = "",
    negative_check: str = "",
    workspace_root: str = "",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    ack_unresolved_arms: str = "",
    ack_margin_burn: str = "",
    strict_direction: bool = False,
    deciding_check: str = "",
    deciding_check_cost: str | dict[str, Any] | None = None,
    escalation_packet_id: str = "",
    stop_basis: str | dict[str, Any] | None = None,
    project_root: str | None = None,
) -> dict:
    """Conclude a campaign with an outcome label.

    Args:
        campaign_id: Campaign ID to conclude
        outcome_label: Outcome label (e.g., 'success', 'inconclusive', 'failed')
        conclusion: Summary conclusion text
        catalog_dir: Catalog directory (empty = use default)
        negative_check: Falsification backing / hedge for a negative outcome label (BP-3);
            required when outcome_label is a negative claim and a claim is registered.
        workspace_root: Project workspace root that registered claim paths resolve
            against (empty = auto-resolve from the server's cwd)
        ack_suspect: Non-empty rationale if any member run is suspect
        ack_unverifiable: Non-empty rationale if any member run is unverifiable
        allow_mixed_estimand: Non-empty rationale if member runs span mixed estimand epochs

    Returns:
        Dict with conclusion confirmation
    """
    if not campaign_id:
        return {"error": "campaign_id parameter is required"}
    if not outcome_label:
        return {"error": "outcome_label parameter is required"}

    eff_root = _coalesce_root(project_root, workspace_root)
    resolved_root = _require_project_root(eff_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=resolved_root)
    env_ws = _normalize_root_arg(os.environ.get("BTH_WORKSPACE_ROOT"))
    resolved_ws = (
        resolved_root
        if (
            eff_root is not None
            or _workspace_context_source() in ("explicit_arg", "mcp_root")
            or env_ws is not None
        )
        else None
    )

    from bathos.campaigns import (
        CampaignError,
        connect_catalog_db,
        get_campaign,
        prepare_catalog_for_conclude,
    )
    from bathos.errors import BathosError
    from bathos.runlog.emit import unit_of_work

    # One unit of work: prepare, connect and conclude see the same mode (#2843).
    with unit_of_work(cat_dir):
        prepare_catalog_for_conclude(cat_dir)
        db = connect_catalog_db(cat_dir, read_only=False)
        if db is None:
            return {"error": f"Catalog database not found at {cat_dir / 'bathos.db'}"}
        try:
            parsed_cost: Any = deciding_check_cost
            if isinstance(deciding_check_cost, str) and deciding_check_cost.strip().startswith("{"):
                parsed_cost = _parse_optional_json_dict(deciding_check_cost, "deciding_check_cost")
            parsed_stop_basis = _parse_optional_json_dict(stop_basis, "stop_basis")
            gate_stdout = io.StringIO()
            try:
                with contextlib.redirect_stdout(gate_stdout):
                    conclude_campaign(
                        db,
                        campaign_id,
                        outcome_label,
                        conclusion or "",
                        workspace_root=resolved_ws,
                        negative_check=negative_check or None,
                        catalog_dir=cat_dir,
                        ack_suspect=ack_suspect,
                        ack_unverifiable=ack_unverifiable,
                        allow_mixed_estimand=allow_mixed_estimand,
                        ack_unresolved_arms=ack_unresolved_arms,
                        ack_margin_burn=ack_margin_burn,
                        strict_direction=True if strict_direction else None,
                        deciding_check=deciding_check,
                        deciding_check_cost=parsed_cost,
                        escalation_packet_id=escalation_packet_id,
                        stop_basis=parsed_stop_basis,
                    )
            finally:
                gate_text = gate_stdout.getvalue()
                if gate_text:
                    sys.stderr.write(gate_text)

            # conclude_campaign() may downgrade outcome_label (e.g. to 'confounded') and
            # may close `db` when post-conclude hooks run; close `db` cleanly and read
            # back the persisted campaign so CLI/MCP report the effective verdict (#3974).
            db.close()
            effective_outcome = outcome_label
            read_db = connect_catalog_db(cat_dir, read_only=True)
            if read_db is not None:
                try:
                    persisted = get_campaign(read_db, campaign_id, catalog_dir=cat_dir)
                finally:
                    read_db.close()
                if (
                    persisted is not None
                    and persisted.status == "concluded"
                    and persisted.outcome_label
                ):
                    effective_outcome = persisted.outcome_label
            res: dict[str, Any] = {
                "status": "concluded",
                "campaign_id": campaign_id,
                "outcome_label": effective_outcome,
            }
            if effective_outcome != outcome_label:
                res["requested_outcome_label"] = outcome_label
            return res
        except BreakdownRefused as e:
            return _breakdown_refusal_result(e)
        except BathosError as e:
            raw_code = getattr(e, "code", None)
            err_code = (
                str(raw_code.value)
                if isinstance(raw_code, Enum)
                else (raw_code if isinstance(raw_code, str) and raw_code else "conclude_failed")
            )
            out: dict[str, Any] = {"error": str(e), "error_code": err_code}
            if isinstance(raw_code, BathosErrorCode):
                out["resolution_hint"] = RESOLUTION_HINTS.get(raw_code, "")
            return out
        except CampaignError as e:
            return {"error": str(e) or type(e).__name__}
        finally:
            db.close()


@cisternal.tool(
    registry="bathos-cli",
    name="claim_attest_parity",
    cli_group="campaign",
    cli_name="attest-parity",
)
def campaign_attest_parity_tool(
    campaign_id: str = "",
    parity_run_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    parity_record: str = "",
    parity_store: str = "",
) -> dict:
    """Bind a passing literature-parity run or parity record to a campaign's registered claim (F4 / WP51).

    Wraps attest_parity(): validates the run or ``parity_record="<id>@<sha12>"``,
    updates the claim file atomically, and re-anchors the campaign claim_sha256 in the
    warm catalog. Shared by the MCP `claim_attest_parity` tool and the `bathos-cli`
    registry's CLI form (backlog #4702 Milestone 1).

    Args:
        campaign_id: Campaign ID (or prefix)
        parity_run_id: Parity run ID to bind to the campaign claim
        catalog_dir: Catalog directory (empty = use default)
        workspace_root: Workspace root (empty = auto-resolve)
        parity_record: Parity record reference ``<record_id>@<sha12>`` (WP51)
        parity_store: Optional explicit parity store path (WP51)

    Returns:
        Dict with campaign_id and bound parity_run_id/parity_record/message, or {"error": ...} on failure.
    """
    if not campaign_id:
        return {"error": "campaign_id parameter is required"}
    if not parity_run_id and not parity_record:
        return {"error": "parity_run_id or parity_record parameter is required"}
    if parity_run_id and parity_record:
        return {"error": "Specify either parity_run_id or parity_record, not both"}

    cat_dir = _get_catalog_dir(
        catalog_dir or None, project_root=_normalize_root_arg(workspace_root)
    )
    ws = _resolve_live_workspace_root(workspace_root)

    from bathos.campaigns import CampaignError, _resolve_campaign_id, connect_catalog_db
    from bathos.claim import attest_parity, parse_claim, resolve_claim_path
    from bathos.errors import BathosError
    from bathos.parity.cleanroom_claim import validate_attest_parity_claim
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError
    from bathos.runlog.emit import unit_of_work

    # After cut-over this is the index, not the frozen `bathos.db`; attest_parity
    # flag-gates its write via emit_or_legacy (debt #2843).
    with unit_of_work(cat_dir):
        db = connect_catalog_db(cat_dir, read_only=False)
        if db is None:
            return {"error": f"Catalog database not found at {cat_dir / 'bathos.db'}"}
        try:
            try:
                resolved_cid = _resolve_campaign_id(db, campaign_id, catalog_dir=cat_dir)
                row = db.execute(
                    "SELECT claim_path FROM campaigns WHERE id = ?", [resolved_cid]
                ).fetchone()
                if row and row[0]:
                    abs_claim_path = resolve_claim_path(str(row[0]), ws)
                    if abs_claim_path.is_file():
                        target_err = validate_attest_parity_claim(parse_claim(abs_claim_path))
                        if target_err is not None:
                            return {"error": target_err}
            except (CampaignError, ValueError):
                pass
            disclosures = attest_parity(
                campaign_id,
                parity_run_id,
                db,
                ws,
                parity_record=parity_record,
                parity_store=parity_store or None,
                catalog_dir=cat_dir,
            )
            if parity_record:
                return {
                    "campaign_id": campaign_id,
                    "parity_record": parity_record,
                    "message": "\n".join(
                        [
                            f"Attested parity record {parity_record} on campaign {campaign_id}",
                            *disclosures,
                        ]
                    ),
                    **({"disclosures": disclosures} if disclosures else {}),
                }
            return {
                "campaign_id": campaign_id,
                "parity_run_id": parity_run_id,
                "message": f"Attested parity run {parity_run_id} on campaign {campaign_id}",
            }
        except (
            ValueError,
            RuntimeError,
            FileNotFoundError,
            CampaignError,
            BathosError,
            ParityStoreConfigError,
            ParityStoreUnavailableError,
            ParityLedgerError,
        ) as e:
            return {"error": str(e) or type(e).__name__}
        finally:
            db.close()


# ============================================================================
# MCP server tool registrations
# ============================================================================


@cisternal.tool(registry="bathos", name="list_runs")
@traced_tool
async def mcp_list_runs_tool(
    catalog_dir: str = "",
    limit: int = 10,
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """List recent runs from catalog."""
    return list_runs_tool(
        catalog_dir=catalog_dir,
        limit=limit,
        include_superseded=include_superseded,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="find_runs")
@traced_tool
async def mcp_find_runs_tool(
    catalog_dir: str = "",
    pattern: str = "",
    tags: list[str] | None = None,
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """Find runs by pattern (project) and/or tags."""
    return find_runs_tool(
        catalog_dir=catalog_dir,
        project=pattern,
        tags=tags,
        include_superseded=include_superseded,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="get_run")
@traced_tool
async def mcp_get_run_tool(
    catalog_dir: str = "",
    run_id: str = "",
    include_superseded: bool = False,
    project_root: str = "",
) -> dict:
    """Get details for a specific run."""
    return get_run_tool(
        catalog_dir=catalog_dir,
        run_id=run_id,
        include_superseded=include_superseded,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="run_premises")
@traced_tool
async def mcp_run_premises_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    include_superseded: bool = False,
) -> dict:
    """Inspect effective scope premises (including inherited upstream exclusions) for a run."""
    return run_premises_tool(
        run_id=run_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
        include_superseded=include_superseded,
    )


@cisternal.tool(registry="bathos", name="calibration_summary")
@traced_tool
async def mcp_calibration_summary_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    include_superseded: bool = False,
) -> dict:
    """Summarize dynamic range, polarity, SNR curve, and expiry for a calibration probe run (idea-004)."""
    return calibration_summary_tool(
        run_id=run_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
        include_superseded=include_superseded,
    )


@cisternal.tool(registry="bathos-cli", name="cite_run", cli_name="cite")
def cite_run_tool(
    run_id: str,
    catalog_dir: str = "",
    format: str = "markdown",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Return a structured citation for a run linking output to hypothesis and manifest.

    Args:
        run_id: The run ID to cite.
        catalog_dir: Path to catalog directory (uses default if empty).
        format: Output format ('markdown' or 'json').
        ack_suspect: Non-empty rationale if run is suspect.
        ack_unverifiable: Non-empty rationale if run is unverifiable.
        workspace_root: Optional workspace root for verdict/addendum banner resolution.
        project_root: Optional project root directory (alias/fallback for workspace_root).

    Returns:
        Formatted citation string.
    """
    from bathos.cite import _ancestor_citation_entry, format_citation
    from bathos.errors import (
        HIDDEN_STATE_TO_EXCEPTION,
        ResultHiddenError,
        ResultSuspectUnacknowledgedError,
        ResultUnverifiableUnacknowledgedError,
    )
    from bathos.index import record_acknowledgment
    from bathos.query import get_run as _get_run
    from bathos.query import lineage_graph
    from bathos.validity import resolve_validity

    eff_root = _coalesce_root(project_root, workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir, project_root=eff_root)
    run = _get_run(run_id, cat_dir, include_superseded=True)
    if run is None:
        raise CatalogError(f"Run not found: {run_id}")

    v_map = resolve_validity([run.id], cat_dir)
    v = v_map.get(run.id)
    banner = None
    if v:
        if v.is_hidden:
            exc_cls = HIDDEN_STATE_TO_EXCEPTION.get(v.state, ResultHiddenError)
            raise exc_cls(
                f"Cannot cite run {run.id}: run is hidden ({v.state}): {v.reason or ''}",
                run_id=run.id,
                state=v.state,
                defect_id=v.defect_id,
                reason=v.reason,
                replacement_id=v.replacement_id,
            )
        if v.state == "suspect":
            if not ack_suspect.strip():
                raise ResultSuspectUnacknowledgedError(
                    f"Cannot cite run {run.id}: run is suspect: {v.reason or ''}. Pass --ack-suspect '<reason>' to acknowledge.",
                    run_id=run.id,
                    reason=v.reason,
                )
            record_acknowledgment(
                cat_dir,
                kind="validity.acknowledged",
                entity_type="run",
                entity_id=run.id,
                run_ids=[run.id],
                surface="cite_run",
                reason=ack_suspect.strip(),
            )
            banner = f"[SUSPECT — ACKNOWLEDGED: {ack_suspect.strip()}]"
        elif v.state == "unverifiable":
            if not ack_unverifiable.strip():
                raise ResultUnverifiableUnacknowledgedError(
                    f"Cannot cite run {run.id}: run is unverifiable: {v.reason or ''}. Pass --ack-unverifiable '<reason>' to acknowledge.",
                    run_id=run.id,
                    reason=v.reason,
                )
            record_acknowledgment(
                cat_dir,
                kind="validity.acknowledged",
                entity_type="run",
                entity_id=run.id,
                run_ids=[run.id],
                surface="cite_run",
                reason=ack_unverifiable.strip(),
            )
            banner = f"[UNVERIFIABLE — ACKNOWLEDGED: {ack_unverifiable.strip()}]"

    ws_root = eff_root.expanduser().resolve() if eff_root is not None else _review_workspace()
    supersession_banners: list[dict] = []
    superseded_claims: list[str] = []
    if ws_root is not None:
        with contextlib.suppress(Exception):
            from bathos.verdicts import _collect_claims_from_banners, resolve_supersession_banners

            supersession_banners = resolve_supersession_banners(
                ws_root,
                run_ids=[run.id],
                campaign_ids=[run.campaign_id] if run.campaign_id else (),
                postmortem_path=run.postmortem_path or "",
            )
            superseded_claims = _collect_claims_from_banners(supersession_banners)

    lg = lineage_graph(run.id, cat_dir)
    ancestor_runs = [r for r in lg.runs if r.id != run.id]
    raw_citation = format_citation(
        run,
        fmt=format,
        supersession_banners=supersession_banners,
        ancestors=ancestor_runs,
        cycles=lg.cycles,
    )
    citation = f"{banner}\n{raw_citation}" if banner and format == "markdown" else raw_citation
    out: dict = {
        "citation": citation,
        "ancestors": [_ancestor_citation_entry(a) for a in ancestor_runs],
        "supersession_banners": supersession_banners,
        "superseded_claims": superseded_claims,
        "is_superseded": bool(supersession_banners),
    }
    if lg.cycle_detected:
        out["cycle_detected"] = True
        out["cycles"] = lg.cycles
    if supersession_banners:
        out["supersession_banner"] = "; ".join(
            str(b.get("banner_text", "")) for b in supersession_banners if b.get("banner_text")
        )
    return out


@cisternal.tool(registry="bathos", name="cite_run")
@traced_tool
async def mcp_cite_run_tool(
    run_id: str,
    catalog_dir: str = "",
    format: str = "markdown",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Return a structured citation for a run linking output to hypothesis and manifest.

    Args:
        run_id: The run ID to cite.
        catalog_dir: Path to catalog directory (uses default if empty).
        format: Output format ('markdown' or 'json').
        ack_suspect: Non-empty rationale if run is suspect.
        ack_unverifiable: Non-empty rationale if run is unverifiable.
        workspace_root: Optional workspace root for verdict/addendum banner resolution.
        project_root: Optional project root directory (alias/fallback for workspace_root).

    Returns:
        Formatted citation string.
    """
    return cite_run_tool(
        run_id=run_id,
        catalog_dir=catalog_dir,
        format=format,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="verify_citations", cli_name="verify-citations")
def verify_citations_tool(
    doc_path: str,
    sources_dir: str,
    strict_coords: bool = True,
) -> dict:
    """Verify markdown blockquotes and coordinate tags against numbered sources and manifest."""
    from dataclasses import asdict

    from bathos.cite import verify_citations

    result = verify_citations(
        doc_path=doc_path,
        sources_dir=sources_dir,
        strict_coords=strict_coords,
    )
    payload = asdict(result)
    payload["errors"] = list(result.errors)
    payload["warnings"] = list(result.warnings)
    if not result.ok:
        payload["error"] = "; ".join(result.errors) or "Citation verification failed"
    return payload


@cisternal.tool(registry="bathos", name="verify_citations")
@traced_tool
async def mcp_verify_citations_tool(
    doc_path: str,
    sources_dir: str,
    strict_coords: bool = True,
) -> dict:
    """Verify markdown blockquotes and coordinate tags against numbered sources and manifest."""
    from bathos.errors import RESOLUTION_HINTS, BathosErrorCode

    result = verify_citations_tool(
        doc_path=doc_path,
        sources_dir=sources_dir,
        strict_coords=strict_coords,
    )
    if not result.get("ok", True):
        result["error_code"] = BathosErrorCode.CITATION_INVALID.value
        result["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode.CITATION_INVALID]
    return result


@cisternal.tool(registry="bathos-cli", name="lineage_prov", cli_name="lineage")
def lineage_prov_tool(
    run_id: str,
    catalog_dir: str = "",
    depth: int = 50,
    graph: bool = False,
) -> dict:
    """Return W3C PROV-JSON lineage for a run.

    Args:
        run_id: The run ID to trace ancestry for.
        catalog_dir: Path to catalog directory (uses default if empty).
        depth: Maximum number of ancestor hops to traverse. The starting run is
            depth 0; the default of 50 matches the historical cycle guard.
        graph: If True, traverse the full multi-parent ancestor DAG (``run_edges``
            and ``parent_run_id``) with explicit cycle detection and reporting.

    Returns:
        W3C PROV-JSON formatted lineage (dict).
    """
    from bathos.provenance import format_prov_json
    from bathos.query import CatalogError, lineage_graph
    from bathos.query import lineage as get_lineage
    from bathos.validity import resolve_validity

    cat_dir = _get_catalog_dir(catalog_dir)
    if graph:
        lg = lineage_graph(run_id, cat_dir, depth=depth)
        ancestors = lg.runs
        if not ancestors:
            raise CatalogError(f"Run not found or no lineage: {run_id}")
        validity_map = resolve_validity([r.id for r in ancestors], cat_dir)
        prov_output = format_prov_json(
            ancestors,
            run_parent_edges=lg.parent_edges,
            validity_map=validity_map,
        )
    else:
        lg = None
        ancestors = get_lineage(run_id, cat_dir, depth=depth)
        if not ancestors:
            raise CatalogError(f"Run not found or no lineage: {run_id}")
        validity_map = resolve_validity([r.id for r in ancestors], cat_dir)
        prov_output = format_prov_json(ancestors, validity_map=validity_map)

    banners = {}
    estimand_warnings = []
    markers_by_pkg: dict[str, set[str]] = {}
    for r in ancestors:
        v = validity_map.get(r.id)
        if v:
            if v.is_hidden or v.state in ("suspect", "unverifiable"):
                banners[r.id] = f"[{v.state.upper()}] {v.reason or ''}"
            if v.estimand_marker:
                pkg = v.estimand_marker.split(":")[0]
                markers_by_pkg.setdefault(pkg, set()).add(v.estimand_marker)

    for pkg, markers in markers_by_pkg.items():
        if len(markers) > 1:
            estimand_warnings.append(
                f"Lineage spans multiple estimand epochs for {pkg}: {sorted(markers)}"
            )

    result: dict = {"prov": prov_output}
    if lg is not None:
        result["graph"] = {
            "root_run_id": lg.root_run_id,
            "nodes": [r.id for r in ancestors],
            "edges": [{"child": c, "parent": p} for c, p in lg.edges],
            "parent_edges": lg.parent_edges,
            "cycles": lg.cycles,
            "cycle_detected": lg.cycle_detected,
            "truncated": lg.truncated,
        }
        result["cycle_detected"] = lg.cycle_detected
        result["cycles"] = lg.cycles
        if lg.cycle_detected:
            result["cycle_warnings"] = [
                f"Cycle detected in run lineage DAG: {' -> '.join(c)}" for c in lg.cycles
            ]
    if banners:
        result["validity_banners"] = banners
    if estimand_warnings:
        result["estimand_warnings"] = estimand_warnings
    return result


@cisternal.tool(registry="bathos", name="lineage_prov")
@traced_tool
async def mcp_lineage_prov_tool(
    run_id: str,
    catalog_dir: str = "",
    depth: int = 50,
    graph: bool = False,
) -> dict:
    """Return W3C PROV-JSON lineage for a run.

    Args:
        run_id: The run ID to trace ancestry for.
        catalog_dir: Path to catalog directory (uses default if empty).
        depth: Maximum number of ancestor hops to traverse. The starting run is
            depth 0; the default of 50 matches the historical cycle guard.
        graph: If True, traverse the full multi-parent ancestor DAG (``run_edges``
            and ``parent_run_id``) with explicit cycle detection and reporting.

    Returns:
        W3C PROV-JSON formatted lineage (dict).
    """
    return lineage_prov_tool(run_id=run_id, catalog_dir=catalog_dir, depth=depth, graph=graph)


@cisternal.tool(registry="bathos", name="run_sql")
@traced_tool
async def mcp_run_sql_tool(
    catalog_dir: str = "",
    sql: str = "",
    include_superseded: bool = False,
    allow_hidden: bool = False,
    project_root: str = "",
) -> dict:
    """Execute SQL query against catalog."""
    return run_sql_tool(
        catalog_dir=catalog_dir,
        sql=sql,
        include_superseded=include_superseded,
        allow_hidden=allow_hidden,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="resolve_pin")
@traced_tool
async def mcp_resolve_pin_tool(
    run_id: str = "",
    output_path: str = "",
    catalog_dir: str = "",
) -> dict:
    """Resolve a run_id + output_path pin to content_hash/trust_state/freshness (S1)."""
    return resolve_pin_tool(run_id=run_id, output_path=output_path, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="get_trust_state")
@traced_tool
async def mcp_get_trust_state_tool(
    content_hash: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up trust_state for a content_hash (S1; null-stub pending trust ledger S3)."""
    return get_trust_state_tool(content_hash=content_hash, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="query_attestation")
@traced_tool
async def mcp_query_attestation_tool(
    content_hash: str = "",
    min_strength: str = "",
    catalog_dir: str = "",
) -> dict:
    """Query attestation for a content_hash (S1; real, backed by the S4 attestation store)."""
    return query_attestation_tool(
        content_hash=content_hash, min_strength=min_strength, catalog_dir=catalog_dir
    )


@cisternal.tool(registry="bathos", name="read_campaign_report")
@traced_tool
async def mcp_read_campaign_report_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read the campaign_report.json sidecar for a campaign (S1; real)."""
    return read_campaign_report_tool(campaign_id=campaign_id, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="read_figure_manifest")
@traced_tool
async def mcp_read_figure_manifest_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read the figure_manifest.json sidecar for a campaign (S1; real)."""
    return read_figure_manifest_tool(campaign_id=campaign_id, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="figure_lookup")
@traced_tool
async def mcp_figure_lookup_tool(
    asset_sha256: str = "",
    input_hash: str = "",
    catalog_dir: str = "",
) -> dict:
    """Look up figure registry entries (S1; real, backed by the S2 anchor store)."""
    return figure_lookup_tool(
        asset_sha256=asset_sha256, input_hash=input_hash, catalog_dir=catalog_dir
    )


@cisternal.tool(registry="bathos", name="list_candidates")
@traced_tool
async def mcp_list_candidates_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """List candidate-tier products for a campaign (S1; null-stub pending trust ledger S3)."""
    return list_candidates_tool(campaign_id=campaign_id, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="anchor_insert")
@traced_tool
@require_write_token
async def mcp_anchor_insert_tool(
    path: str = "",
    sha256: str = "",
    kind: str = "",
    label: str = "",
    content_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Anchor a sidecar by (path, sha256) into the catalog (S2 write seam; real).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return anchor_insert_tool(
        path=path,
        sha256=sha256,
        kind=kind,
        label=label,
        content_hash=content_hash,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos", name="anchor_get")
@traced_tool
async def mcp_anchor_get_tool(
    path: str = "",
    sha256: str = "",
    catalog_dir: str = "",
) -> dict:
    """Read back an anchored sidecar by (path, sha256) (S2; real)."""
    return anchor_get_tool(path=path, sha256=sha256, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="anchor_find")
@traced_tool
async def mcp_anchor_find_tool(
    kind: str = "",
    sha256: str = "",
    content_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Find anchored sidecars matching filters (S2; real)."""
    return anchor_find_tool(
        kind=kind,
        sha256=sha256,
        content_hash=content_hash,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos", name="figure_entry_register")
@traced_tool
@require_write_token
async def mcp_figure_entry_register_tool(
    asset_sha256: str = "",
    sidecar_ref: str = "",
    figure_kind: str = "",
    render_state: str = "ready",
    fig_trust_state: str = "draft",
    attestation_ref: str = "",
    input_hash: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Register a typed figure_entry, anchored by asset_sha256 (S7 write seam; real).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return figure_entry_register_tool(
        asset_sha256=asset_sha256,
        sidecar_ref=sidecar_ref,
        figure_kind=figure_kind,
        render_state=render_state,
        fig_trust_state=fig_trust_state,
        attestation_ref=attestation_ref,
        input_hash=input_hash,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos", name="attestation_scaffold")
@traced_tool
@require_write_token
async def mcp_attestation_scaffold_tool(
    kind: str = "",
    workspace_root: str = "",
    label: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Scaffold a new attestation.bth.toml template (S4; real; separate kind from
    `bath.claim` — see gate #3488).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return attestation_scaffold_tool(kind=kind, workspace_root=workspace_root, label=label)


@cisternal.tool(registry="bathos", name="attestation_validate")
@traced_tool
async def mcp_attestation_validate_tool(
    path: str = "",
) -> dict:
    """Validate an attestation TOML file's kind-specific required fields (S4; real)."""
    return attestation_validate_tool(path=path)


@cisternal.tool(registry="bathos", name="attestation_register")
@traced_tool
@require_write_token
async def mcp_attestation_register_tool(
    path: str = "",
    catalog_dir: str = "",
    campaign_id: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Register an attestation file: anchor it by its own SHA256 (S4; real; durable by
    default via DurableAnchorStore).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return attestation_register_tool(path=path, catalog_dir=catalog_dir, campaign_id=campaign_id)


@cisternal.tool(registry="bathos", name="graduate_product")
@traced_tool
@require_write_token
async def mcp_graduate_product_tool(
    content_hash: str = "",
    attestation_ref: str = "",
    catalog_dir: str = "",
    min_strength: str = "",
    run_id: str = "",
    output_path: str = "",
    reason: str = "",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Graduate a product from candidate to promoted in the trust ledger (S3; real).

    Refuses (error_code="graduation_refused") unless a PASS attestation already
    exists for content_hash at the requested min_strength — the ratchet invariant
    (bathos.trust_ledger.graduate_product's own docstring).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return graduate_product_tool(
        content_hash=content_hash,
        attestation_ref=attestation_ref,
        catalog_dir=catalog_dir,
        min_strength=min_strength,
        run_id=run_id,
        output_path=output_path,
        reason=reason,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
    )


@cisternal.tool(registry="bathos", name="blast_radius_assess")
@traced_tool
@require_write_token
async def mcp_blast_radius_assess_tool(
    catalog_dir: str = "",
    project_root: str = "",
    commit: str = "",
    commit_range: str = "",
    files: str = "",
    dependency: bool = False,
    project: str = "",
    flag: bool = True,
    sidecar: str = "",
    input_artifact: str = "",
    instrument: str = "",
    reference: str = "",
    registry: str = "",
    tolerance_basis: str = "",
    package: str = "",
    import_closure: str = "",
    parity_store: str = "",
    where: str | None = None,
    save_unknown: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Assess which runs a bug/fix implicates, then flag + propagate to
    campaign/claim records (backlog #4551/#4552, #2686, #2683, #3833).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) — gated because
    flag=True by default performs a durable ledger write (security-audit finding,
    PR #54: this was previously the only mutating tool in this file without the gate).

    `unknown` runs are reported (`unknown_notice`) and not recorded unless save_unknown=True;
    recorded, they read as unverifiable, gates need an acknowledgement and passing parity
    cells turn inconclusive."""
    return blast_radius_assess_tool(
        catalog_dir=catalog_dir,
        project_root=project_root,
        commit=commit,
        commit_range=commit_range,
        files=files,
        dependency=dependency,
        project=project,
        flag=flag,
        sidecar=sidecar,
        input_artifact=input_artifact,
        instrument=instrument,
        reference=reference,
        registry=registry,
        tolerance_basis=tolerance_basis,
        package=package,
        import_closure=import_closure,
        parity_store=parity_store,
        where=where,
        save_unknown=save_unknown,
    )


@cisternal.tool(registry="bathos", name="blast_radius_clear")
@traced_tool
@require_write_token
async def mcp_blast_radius_clear_tool(
    catalog_dir: str = "",
    entity_type: str = "",
    entity_id: str = "",
    reason: str = "",
    anchor_kind: str = "",
    anchor_value: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Manually clear a blast-radius flag (backlog #4551, AC-9).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return blast_radius_clear_tool(
        catalog_dir=catalog_dir,
        entity_type=entity_type,
        entity_id=entity_id,
        reason=reason,
        anchor_kind=anchor_kind,
        anchor_value=anchor_value,
    )


@cisternal.tool(registry="bathos", name="get_blast_radius_status")
@traced_tool
async def mcp_get_blast_radius_status_tool(
    catalog_dir: str = "",
    entity_type: str = "",
    entity_id: str = "",
) -> dict:
    """Look up blast-radius status for an entity (backlog #4551)."""
    return get_blast_radius_status_tool(
        catalog_dir=catalog_dir, entity_type=entity_type, entity_id=entity_id
    )


# ============================================================================
# `bth lock` group (spec 261026 P3): administer sidecar locks stored as commit refs.
#
# CLI tools default --project-root to the git toplevel of cwd; the MCP mirrors REQUIRE project_root (an MCP server's
# cwd is not the caller's). Everything is dry-run unless apply=True. The write verbs are token-gated at the MCP layer.
# ============================================================================


def _lock_error(exc) -> dict:
    return {
        "ok": False,
        "error": str(exc),
        "error_code": exc.code.value,
        "resolution_hint": RESOLUTION_HINTS.get(exc.code, ""),
    }


def _lock_call(project_root: str, fn, *args, **kwargs) -> dict:
    """Run a `bathos.lock_admin` command and shape a LockAdminError into the error envelope."""
    from bathos.lock_admin import LockAdminError, repo_toplevel

    try:
        root = repo_toplevel(_require_project_root(project_root))
        return fn(root, *args, **kwargs)
    except LockAdminError as e:
        return _lock_error(e)
    except (
        OSError,
        subprocess.SubprocessError,
    ) as e:  # a git call that timed out or could not start
        return _lock_error(LockAdminError(BathosErrorCode.INTERNAL, f"{type(e).__name__}: {e}"))


@cisternal.tool(
    registry="bathos-cli", name="lock_materialize", cli_group="lock", cli_name="materialize"
)
def lock_materialize_tool(run_id: str = "", project_root: str = "", apply: bool = False) -> dict:
    """Write a run's lock ref (refs/bathos/locks/<run_id>) to its G19 path so it can be committed.

    Dry-run unless --apply. Byte-identical to the ref's blob; never overwrites different content.

    Args:
        run_id: Run whose lock to materialize (required).
        project_root: Repo to act in (empty = git toplevel of the current directory).
        apply: Write the file (default: only report).
    """
    from bathos.lock_admin import lock_materialize

    if not run_id:
        return {
            "ok": False,
            "error": "run_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    return _lock_call(project_root, lock_materialize, run_id, apply=apply)


@cisternal.tool(registry="bathos-cli", name="lock_relocate", cli_group="lock", cli_name="relocate")
def lock_relocate_tool(project_root: str = "", catalog_dir: str = "", apply: bool = False) -> dict:
    """Classify in-tree lock files and make sure each has its lock ref. Never deletes.

    Tracked locks are 'keep (committed evidence)'; untracked locks matching a catalog run's manifest_sha256 are
    'safe to delete'. Dry-run unless --apply.

    Args:
        project_root: Repo to act in (empty = git toplevel of the current directory).
        catalog_dir: Catalog directory used to match untracked locks (empty = use default).
        apply: Create the missing refs (default: only report).
    """
    from bathos.lock_admin import lock_relocate

    return _lock_call(
        project_root,
        lock_relocate,
        _get_catalog_dir(catalog_dir or None, project_root=project_root or None),
        apply=apply,
    )


@cisternal.tool(registry="bathos-cli", name="lock_untrack", cli_group="lock", cli_name="untrack")
def lock_untrack_tool(project_root: str = "", apply: bool = False) -> dict:
    """Untrack (git rm --cached) a tracked .bth/refs/manifest.jsonl / .manifest.lock, then re-run the ignores.

    The on-disk file is never touched and lock files are never untracked. Prints the G31 and merge caveats.
    Dry-run unless --apply; refuses a dirty index.

    Args:
        project_root: Repo to act in (empty = git toplevel of the current directory).
        apply: Stage the deletion (default: only report).
    """
    from bathos.lock_admin import lock_untrack

    return _lock_call(project_root, lock_untrack, apply=apply)


@cisternal.tool(registry="bathos-cli", name="lock_push", cli_group="lock", cli_name="push")
def lock_push_tool(project_root: str = "", remote: str = "origin", apply: bool = False) -> dict:
    """Push refs/bathos/locks/* to a remote (explicit refspec). Dry-run unless --apply.

    Each lock carrier's parent is the run's git_hash, so this also sends every commit reachable from those
    hashes (their whole history), not just the lock blobs.

    Args:
        project_root: Repo to act in (empty = git toplevel of the current directory).
        remote: Git remote name.
        apply: Actually push (default: git push --dry-run).
    """
    from bathos.lock_admin import lock_push

    return _lock_call(project_root, lock_push, remote=remote, apply=apply)


@cisternal.tool(registry="bathos-cli", name="lock_fetch", cli_group="lock", cli_name="fetch")
def lock_fetch_tool(project_root: str = "", remote: str = "origin", apply: bool = False) -> dict:
    """Fetch refs/bathos/locks/* from a remote (explicit refspec). Dry-run lists them; --apply fetches.

    Args:
        project_root: Repo to act in (empty = git toplevel of the current directory).
        remote: Git remote name.
        apply: Actually fetch (default: only list the remote's lock refs).
    """
    from bathos.lock_admin import lock_fetch

    return _lock_call(project_root, lock_fetch, remote=remote, apply=apply)


def _lock_project_root_required(project_root: str) -> dict | None:
    """MCP: `project_root` has no cwd default. Returns an INVALID_PARAM envelope when it is empty."""
    if _normalize_root_arg(project_root) is not None:
        return None
    return {
        "ok": False,
        "error": "project_root is required over MCP (the server's cwd is not the caller's)",
        "error_code": BathosErrorCode.INVALID_PARAM.value,
        "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
    }


@cisternal.tool(registry="bathos", name="lock_materialize")
@traced_tool
@require_write_token
async def mcp_lock_materialize_tool(
    project_root: str = "",
    run_id: str = "",
    apply: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Write a run's lock ref to its G19 path so it can be committed (dry-run unless apply=True).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return _lock_project_root_required(project_root) or lock_materialize_tool(
        run_id=run_id, project_root=project_root, apply=apply
    )


@cisternal.tool(registry="bathos", name="lock_relocate")
@traced_tool
@require_write_token_when_applying
async def mcp_lock_relocate_tool(
    project_root: str = "",
    catalog_dir: str = "",
    apply: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token_when_applying, not the tool body
) -> dict:
    """Classify in-tree locks and ensure each has its lock ref; never deletes (dry-run unless apply=True).

    token= (~/.bth/mcp_token) is required only with apply=True, except over stdio (debt #619, #2841)."""
    return _lock_project_root_required(project_root) or lock_relocate_tool(
        project_root=project_root, catalog_dir=catalog_dir, apply=apply
    )


@cisternal.tool(registry="bathos", name="lock_untrack")
@traced_tool
@require_write_token_when_applying
async def mcp_lock_untrack_tool(
    project_root: str = "",
    apply: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token_when_applying, not the tool body
) -> dict:
    """Untrack a tracked manifest.jsonl / .manifest.lock (git rm --cached); dry-run unless apply=True.

    token= (~/.bth/mcp_token) is required only with apply=True, except over stdio (debt #619, #2841)."""
    return _lock_project_root_required(project_root) or lock_untrack_tool(
        project_root=project_root, apply=apply
    )


@cisternal.tool(registry="bathos", name="lock_push")
@traced_tool
@require_write_token
async def mcp_lock_push_tool(
    project_root: str = "",
    remote: str = "origin",
    apply: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Push refs/bathos/locks/* to a remote (dry-run unless apply=True); also sends the history reachable from them.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return _lock_project_root_required(project_root) or lock_push_tool(
        project_root=project_root, remote=remote, apply=apply
    )


@cisternal.tool(registry="bathos", name="lock_fetch")
@traced_tool
@require_write_token
async def mcp_lock_fetch_tool(
    project_root: str = "",
    remote: str = "origin",
    apply: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Fetch refs/bathos/locks/* from a remote (dry-run lists them unless apply=True).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return _lock_project_root_required(project_root) or lock_fetch_tool(
        project_root=project_root, remote=remote, apply=apply
    )


@cisternal.tool(registry="bathos", name="compact")
@traced_tool
@require_write_token
async def mcp_compact_tool(
    catalog_dir: str = "",
    rebuild_index: bool = False,
    allow_data_loss: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Compact cool-tier Parquet to warm-tier DuckDB (or ingest/rebuild index.db in log mode).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return compact_tool(
        catalog_dir=catalog_dir,
        rebuild_index=rebuild_index,
        allow_data_loss=allow_data_loss,
    )


@cisternal.tool(registry="bathos", name="archive")
@traced_tool
@require_write_token
async def mcp_archive_tool(
    catalog_dir: str = "",
    project: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Archive warm-tier DuckDB to cold-tier Parquet.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    # `keep_cool` used to be declared here and forwarded to archive_tool(), which
    # has no such parameter — so every authenticated call raised TypeError, which
    # @traced_tool shaped into an ok=False envelope rather than letting it crash.
    # The tool was 100% broken and reported it as an ordinary error. Nothing
    # downstream can honour the flag either: bathos.archive.archive() only exports
    # warm→cold and never removes cool-tier fragments, so there is no deletion for
    # a "keep" switch to suppress. Reinstating it means implementing that first.
    return archive_tool(catalog_dir=catalog_dir, project=project)


@cisternal.tool(registry="bathos", name="archive_artifact")
@traced_tool
@require_write_token
async def mcp_archive_artifact_tool(
    script_path: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    verdict: str = "",
    reason: str = "",
    superseded_by: str = "",
    dry_run: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Archive a script + its sidecar + its tracked outputs (stub-in-place, git-native).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return archive_artifact_tool(
        script_path=script_path,
        project_root=project_root,
        catalog_dir=catalog_dir,
        project_slug=project_slug,
        verdict=verdict,
        reason=reason,
        superseded_by=superseded_by,
        dry_run=dry_run,
    )


@cisternal.tool(registry="bathos", name="restore")
@traced_tool
@require_write_token
async def mcp_restore_tool(
    item_id: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    dry_run: bool = False,
    stub_path: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Restore a previously archived script+output bundle.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return restore_tool(
        item_id=item_id,
        project_root=project_root,
        catalog_dir=catalog_dir,
        dry_run=dry_run,
        stub_path=stub_path,
    )


@cisternal.tool(registry="bathos", name="reap")
@traced_tool
@require_write_token
async def mcp_reap_tool(
    catalog_dir: str = "",
    older_than_h: float = 24,
    dry_run: bool = True,
    apply: bool = False,
    revert: bool = False,
    revert_ids: str = "",
    include_remote: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Reap orphaned runs by marking them abandoned.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return reap_tool(
        catalog_dir=catalog_dir,
        older_than_h=older_than_h,
        dry_run=dry_run,
        apply=apply,
        revert=revert,
        revert_ids=revert_ids,
        include_remote=include_remote,
    )


@cisternal.tool(registry="bathos", name="backfill_declarations")
@traced_tool
@require_write_token
async def mcp_backfill_declarations_tool(
    catalog_dir: str = "",
    run_ids: str = "",
    project: str = "",
    apply: bool = False,
    show: str = "backfillable",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Backfill a run's claim_discriminates/claim_isolates from its own sha-verified sidecar.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return backfill_declarations_tool(
        catalog_dir=catalog_dir,
        run_ids=run_ids,
        project=project,
        apply=apply,
        show=show,
    )


@cisternal.tool(registry="bathos", name="check")
@traced_tool
async def mcp_check_tool(
    catalog_dir: str = "",
    project_root: str = "",
    status_filter: str = "",
    check_outputs: bool = False,
    check_stoichiometry: bool = False,
    sidecar_path: str = "",
    rebaseline: bool = False,
    check_docs: bool = False,
    doc_store: str = "",
    check_premises: bool = False,
    strict_premises: bool = False,
    check_branches: bool = True,
    strict_branches: bool = False,
    all_branch_history: bool = False,
    include_hidden_runs: bool = False,
    check_measures: bool = False,
    strict_measures: bool = False,
) -> dict:
    """Check run freshness vs git HEAD."""
    return check_tool(
        catalog_dir=catalog_dir,
        project_root=project_root,
        status_filter=status_filter,
        check_outputs=check_outputs,
        check_stoichiometry=check_stoichiometry,
        sidecar_path=sidecar_path,
        rebaseline=rebaseline,
        check_docs=check_docs,
        doc_store=doc_store,
        check_premises=check_premises,
        strict_premises=strict_premises,
        check_branches=check_branches,
        strict_branches=strict_branches,
        all_branch_history=all_branch_history,
        include_hidden_runs=include_hidden_runs,
        check_measures=check_measures,
        strict_measures=strict_measures,
    )


@cisternal.tool(registry="bathos", name="capability_probe")
@traced_tool
async def mcp_capability_probe_tool(
    catalog_dir: str = "",
    require_parity_ring: int | None = None,
    require_capabilities: str = "",
    require_commit: str = "",
) -> dict:
    """Machine-checkable liveness of Run.seed + the stats battery and parity capability stamp (#6928)."""
    return capability_probe_tool(
        catalog_dir=catalog_dir,
        require_parity_ring=require_parity_ring,
        require_capabilities=require_capabilities,
        require_commit=require_commit,
    )


@cisternal.tool(registry="bathos", name="bundle_export")
@traced_tool
async def mcp_bundle_export_tool(
    run_id: str = "",
    output_path: str = "",
    project: str = "",
    include_outputs: bool = False,
    include_git: bool = False,
    with_campaign: bool = False,
    allow_missing_sidecar: bool = False,
    max_output_bytes: int = 512 * 1024 * 1024,
    catalog_dir: str = "",
    allow_missing_outputs: bool = False,
) -> dict:
    """Export a single run and its causal closure into a verifiable ``bathos.bundle.v1`` archive."""
    return bundle_export_tool(
        run_id=run_id,
        output_path=output_path,
        project=project,
        include_outputs=include_outputs,
        include_git=include_git,
        with_campaign=with_campaign,
        allow_missing_sidecar=allow_missing_sidecar,
        max_output_bytes=max_output_bytes,
        catalog_dir=catalog_dir,
        allow_missing_outputs=allow_missing_outputs,
    )


@cisternal.tool(registry="bathos", name="bundle_import")
@traced_tool
@require_write_token
async def mcp_bundle_import_tool(
    bundle_path: str = "",
    worktree_root: str = "",
    extract_outputs: str = "",
    overwrite_outputs: bool = False,
    allow_missing_sidecar: bool = False,
    max_output_bytes: int = 512 * 1024 * 1024,
    dry_run: bool = False,
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Verify and import a ``bathos.bundle.v1`` archive into the local catalog.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return bundle_import_tool(
        bundle_path=bundle_path,
        worktree_root=worktree_root,
        extract_outputs=extract_outputs,
        overwrite_outputs=overwrite_outputs,
        allow_missing_sidecar=allow_missing_sidecar,
        max_output_bytes=max_output_bytes,
        dry_run=dry_run,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos", name="sync")
@traced_tool
@require_write_token
async def mcp_sync_tool(
    catalog_dir: str = "",
    remote_name: str = "",
    pull: bool = False,
    run_ids: list[str] | None = None,
    project: str = "",
    since: str = "",
    include_outputs: bool = False,
    with_campaign: bool = False,
    allow_missing_sidecar: bool = False,
    dry_run: bool = False,
    project_root: str | None = None,
    machine: str = "",
    status: bool = False,
    allow_missing_outputs: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Sync catalog to/from remote.

    machine= pulls every project's run log from that machine; status=True reports, offline, what
    has arrived from each. validation_ok is false when something is missing.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return sync_tool(
        catalog_dir=catalog_dir,
        remote_name=remote_name,
        pull=pull,
        run_ids=run_ids,
        project=project,
        since=since,
        include_outputs=include_outputs,
        with_campaign=with_campaign,
        allow_missing_sidecar=allow_missing_sidecar,
        dry_run=dry_run,
        project_root=project_root,
        machine=machine,
        status=status,
        allow_missing_outputs=allow_missing_outputs,
    )


@cisternal.tool(registry="bathos", name="init")
@traced_tool
@require_write_token
async def mcp_init_tool(
    project_root: str = "",
    catalog_dir: str = "",
    slug: str = "",
    remote: str = "",
    slurm_partition: str = "",
    assign_id: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Initialize project with bathos, or retrofit a project id (D7).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return init_tool(
        project_root=project_root,
        catalog_dir=catalog_dir,
        slug=slug,
        remote=remote,
        slurm_partition=slurm_partition,
        assign_id=assign_id,
    )


@cisternal.tool(registry="bathos", name="log_restore")
@traced_tool
@require_write_token
async def mcp_log_restore_tool(
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Restore a project's run log from its mirror (spec 260925 D7, AC-14, AC-27).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return log_restore_tool(project_root=project_root)


@cisternal.tool(registry="bathos", name="run")
@traced_tool
@require_write_token
async def mcp_run_tool(
    script_path: str = "",
    args: list[str] | None = None,
    project_slug: str = "",
    catalog_dir: str = "",
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    agent_mode: str = "",
    derived_from: str = "",
    campaign_id: str = "",
    no_sidecar: bool = False,
    sidecar: str = "",
    from_observation: str = "",
    allow_unbound_outputs: bool = False,
    on_remote: str = "",
    remote_worktree: str = "",
    push_bundle: bool = False,
    remote_bth: str = "",
    coverage_validation: bool = False,
    deciding_check_for: str = "",
    inputs: list[str] | None = None,
    project_root: str | None = None,
    require_clean: bool = False,
    allow_dirty_reason: str = "",
    pristine: bool = False,
    pristine_root: str = "",
    pristine_share: list[str] | None = None,
    heldout_fast_path: bool = False,
    allow_unpushed_reason: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Run a script and record provenance.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return run_tool(
        script_path=script_path,
        args=args,
        project_slug=project_slug,
        catalog_dir=catalog_dir,
        output_paths=output_paths,
        tags=tags,
        agent_mode=agent_mode,
        derived_from=derived_from,
        campaign_id=campaign_id,
        no_sidecar=no_sidecar,
        sidecar=sidecar,
        from_observation=from_observation,
        allow_unbound_outputs=allow_unbound_outputs,
        on_remote=on_remote,
        remote_worktree=remote_worktree,
        push_bundle=push_bundle,
        remote_bth=remote_bth,
        coverage_validation=coverage_validation,
        deciding_check_for=deciding_check_for,
        inputs=inputs,
        project_root=project_root,
        require_clean=require_clean,
        allow_dirty_reason=allow_dirty_reason,
        pristine=pristine,
        pristine_root=pristine_root,
        pristine_share=pristine_share,
        heldout_fast_path=heldout_fast_path,
        allow_unpushed_reason=allow_unpushed_reason,
    )


@cisternal.tool(registry="bathos", name="campaign_create")
@traced_tool
@require_write_token
async def mcp_campaign_create_tool(
    name: str = "",
    mode: str = "exploration",
    project_slug: str = "",
    catalog_dir: str = "",
    question: str = "",
    hypothesis: str = "",
    parent_campaign_id: str = "",
    avenue_id: str = "",
    target_metric: str = "",
    metric_role: str = "",
    end_metric: str = "",
    headroom_run_id: str = "",
    headroom_waiver: str = "",
    headroom_waiver_owner: str = "",
    scope_n: str = "",
    scope_model: str = "",
    scope_regime: str = "",
    scope_change: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Create a new experiment campaign.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return campaign_create_tool(
        name=name,
        mode=mode,
        project_slug=project_slug,
        catalog_dir=catalog_dir,
        question=question,
        hypothesis=hypothesis,
        parent_campaign_id=parent_campaign_id,
        avenue_id=avenue_id,
        target_metric=target_metric,
        metric_role=metric_role,
        end_metric=end_metric,
        headroom_run_id=headroom_run_id,
        headroom_waiver=headroom_waiver,
        headroom_waiver_owner=headroom_waiver_owner,
        scope_n=scope_n,
        scope_model=scope_model,
        scope_regime=scope_regime,
        scope_change=scope_change,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="campaign_list")
@traced_tool
async def mcp_campaign_list_tool(
    catalog_dir: str = "",
    project_slug: str = "",
    status: str = "",
    project_root: str | None = None,
) -> dict:
    """List campaigns with optional filters."""
    return campaign_list_tool(
        catalog_dir=catalog_dir,
        project_slug=project_slug,
        status=status,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="campaign_review")
@traced_tool
async def mcp_campaign_review_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Review campaign statistics and anomalies."""
    return campaign_review_tool(
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="campaign_approval_status")
@traced_tool
async def mcp_campaign_approval_status_tool(
    project_root: str = "",
    batch: str = "",
    campaign_id: str = "",
    json_output: bool = False,
) -> dict:
    """Inspect T2-32 campaign approval status read-only (zero mutations)."""
    return campaign_approval_status_tool(
        project_root=project_root,
        batch=batch,
        campaign_id=campaign_id,
        json_output=json_output,
    )


@cisternal.tool(registry="bathos", name="campaign_conclude")
@traced_tool
@require_write_token
async def mcp_campaign_conclude_tool(
    campaign_id: str = "",
    outcome_label: str = "",
    conclusion: str = "",
    catalog_dir: str = "",
    negative_check: str = "",
    workspace_root: str = "",
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    ack_unresolved_arms: str = "",
    ack_margin_burn: str = "",
    strict_direction: bool = False,
    deciding_check: str = "",
    deciding_check_cost: str | dict[str, Any] | None = None,
    escalation_packet_id: str = "",
    stop_basis: str | dict[str, Any] | None = None,
    project_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Conclude a campaign with an outcome label.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return campaign_conclude_tool(
        campaign_id=campaign_id,
        outcome_label=outcome_label,
        conclusion=conclusion,
        catalog_dir=catalog_dir,
        negative_check=negative_check,
        workspace_root=workspace_root,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
        allow_mixed_estimand=allow_mixed_estimand,
        ack_unresolved_arms=ack_unresolved_arms,
        ack_margin_burn=ack_margin_burn,
        strict_direction=strict_direction,
        deciding_check=deciding_check,
        deciding_check_cost=deciding_check_cost,
        escalation_packet_id=escalation_packet_id,
        stop_basis=stop_basis,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="postmortem_scaffold", cli_group="postmortem", cli_name="scaffold"
)
def postmortem_scaffold_tool(
    run_id: str = "",
    campaign_id: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
) -> dict:
    """Scaffold a new postmortem TOML template for a run ID or a campaign ID.

    Pass exactly one of run_id / campaign_id. Returns the path where the template was written.
    """
    from bathos.postmortem import (
        find_run_for_scaffold,
        scaffold_campaign_postmortem_template,
        scaffold_postmortem_template,
    )

    if bool(run_id) == bool(campaign_id):
        return {"error": "Pass exactly one of run_id or campaign_id"}

    ws = _resolve_live_workspace_root(workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir, project_root=ws)

    if campaign_id:
        from bathos.campaigns import connect_catalog_db, get_campaign, union_campaign_member_ids
        from bathos.obligations import list_obligations

        db = connect_catalog_db(cat_dir, read_only=True)
        try:
            campaign = get_campaign(db, campaign_id, catalog_dir=cat_dir)
            if campaign is None:
                return {"error": f"Campaign '{campaign_id}' not found"}
            member_ids = union_campaign_member_ids(db, campaign.id, cat_dir)
        finally:
            if db is not None:
                db.close()

        scoped = {campaign.id, *member_ids}
        open_ids = [o.obligation_id for o in list_obligations(ws) if o.entity_id in scoped]
        pm_path = scaffold_campaign_postmortem_template(campaign.id, ws, open_ids)
        return {"path": str(pm_path), "campaign_id": campaign.id, "open_obligations": open_ids}

    # Obligations are keyed by the FULL run id: resolve a prefix first (an ambiguous one is an
    # error naming the candidates), then look up the command under the full id.
    full_id = run_id
    try:
        from bathos.query import AmbiguousRunId, lookup_run

        resolved = lookup_run(run_id, cat_dir)
        if resolved is not None:
            full_id = resolved.id
    except AmbiguousRunId as e:
        return {"error": str(e)}
    except Exception as exc:  # noqa: BLE001 -- an unreadable lookup keeps the id as given
        logger.debug("Could not resolve run prefix %r; keeping as given: %s", run_id, exc)
    run_row = find_run_for_scaffold(full_id, cat_dir)
    if not run_row:
        return {"error": f"Run '{run_id}' not found"}
    command, _project_slug = run_row

    from bathos.obligations import list_obligations

    open_ids = [o.obligation_id for o in list_obligations(ws) if o.entity_id == full_id]
    postmortem_path = scaffold_postmortem_template(
        command, full_id, ws, open_obligation_ids=open_ids
    )
    return {"path": str(postmortem_path), "run_id": full_id, "open_obligations": open_ids}


@cisternal.tool(
    registry="bathos-cli", name="postmortem_validate", cli_group="postmortem", cli_name="validate"
)
def postmortem_validate_tool(
    path: str,
    workspace_root: str | None = None,
    strict_files: bool = False,
    catalog_dir: str = "",
) -> dict:
    """Validate a postmortem TOML file.

    Returns {'validation_ok': True} on success or {'validation_ok': False, 'errors': [...]} on failure.
    """
    from bathos.postmortem import (
        parse_postmortem,
        postmortem_applied_event_data,
        validate_postmortem,
    )

    pm_path = Path(path)
    if not pm_path.exists():
        return {"validation_ok": False, "errors": [f"File not found: {path}"]}

    pm = parse_postmortem(pm_path)

    ws = _resolve_live_workspace_root(workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    result = validate_postmortem(
        pm,
        workspace_root=ws,
        strict_files=strict_files,
        run_lookup=_postmortem_run_lookup(cat_dir),
    )
    warnings = list(result.warnings)
    if result.ok:
        if pm.run_id:
            # run.postmortem_applied (delivery step 2b / AC-25): behind the flag
            # only -- flag off leaves this validate command exactly as before
            # (the legacy fold still comes from compact.py re-reading the file).
            from bathos.runlog.emit import current_mode, emit_event, unit_of_work

            with unit_of_work(cat_dir):
                if current_mode():
                    # amendment_removed (spec 261026 D5, log mode only): an amendment an earlier
                    # validation recorded that this file has dropped.
                    from bathos.postmortem import removed_amendments

                    dropped = removed_amendments(_previous_amendments(cat_dir, pm.run_id), pm)
                    warnings += [f"amendment_removed: {item}" for item in dropped]
                    event_data = postmortem_applied_event_data(pm, pm_path)
                    # AC-17 finding: the legacy fold (compact.py's cwd walk)
                    # always stores `postmortem_path` workspace-RELATIVE
                    # (`rel_path = pm_file.relative_to(workspace_root)`,
                    # compact.py) so the fold must match that shape rather
                    # than whatever the caller happened to pass as `path` --
                    # otherwise `runs.postmortem_path` silently changes
                    # representation (absolute vs relative) across cut-over.
                    with contextlib.suppress(ValueError):
                        event_data["path"] = str(pm_path.resolve().relative_to(ws.resolve()))
                    emit_event(
                        kind="run.postmortem_applied",
                        entity=[pm.run_id],
                        data=event_data,
                        cwd=ws,
                    )
        # Only a valid postmortem discharges, and the one place that does is here, so this one
        # point covers both the CLI (`bth postmortem validate`) and MCP callers.
        from bathos.obligations import discharge_validated

        outcome = discharge_validated(ws, pm, pm_path, cat_dir)

        from bathos.doc_store import find_overridden_decision_docs
        from bathos.postmortem import is_override_postmortem

        flagged_docs: list[dict] = []
        if is_override_postmortem(pm):
            target_id = pm.run_id or pm.campaign_id
            for doc_hit in find_overridden_decision_docs(ws, cat_dir):
                if target_id and (
                    doc_hit.target_id == target_id
                    or doc_hit.target_id.startswith(target_id)
                    or target_id.startswith(doc_hit.target_id)
                    or doc_hit.cited_id == target_id
                ):
                    flagged_docs.append(doc_hit.to_dict())
                    warnings.append(
                        f"stale_decision_doc: {doc_hit.doc_path}: {doc_hit.stale_reason}"
                    )

        res_dict: dict = {
            "validation_ok": True,
            "run_id": pm.run_id,
            "campaign_id": pm.campaign_id,
            "hypothesis_status": pm.hypothesis_status,
            "warnings": warnings,
            "discharged": outcome["discharged"],
            "not_discharged": outcome["not_discharged"],
        }
        if flagged_docs:
            res_dict["flagged_docs"] = flagged_docs
        return res_dict
    return {
        "validation_ok": False,
        "errors": [e.message for e in result.errors],
        "warnings": warnings,
    }


def _postmortem_run_lookup(cat_dir: Path):
    """`run_lookup` for postmortem validation: unique-prefix `query.lookup_run`, with ONE shared
    ingest state and one cool-tier scan across the validation (spec 261026 D5)."""
    from bathos.catalog import read_runs
    from bathos.query import lookup_run

    state: dict = {}
    pool: list = []

    def lookup(run_id: str):
        if not pool:
            try:
                pool.append(read_runs(cat_dir))
            except Exception:  # noqa: BLE001 -- an unreadable cool tier is a miss, not a crash
                pool.append([])
        return lookup_run(run_id, cat_dir, cool_runs=pool[0], ingest_state=state)

    return lookup


def _previous_amendments(cat_dir: Path, run_id: str) -> list[dict]:
    """Amendments recorded by the latest `run.postmortem_applied` event for `run_id` ([] if none
    or unreadable): the baseline `amendment_removed` is measured against."""
    from bathos.runlog.index import connect_read
    from bathos.runlog.ingest import _fetch_events_by_entity_key

    try:
        db = connect_read(cat_dir)
    except Exception:  # noqa: BLE001 -- no readable index: nothing to compare against
        return []
    try:
        events = [
            e
            for e in _fetch_events_by_entity_key(db, [run_id])
            if e.get("kind") == "run.postmortem_applied"
        ]
    except Exception:  # noqa: BLE001
        return []
    finally:
        db.close()
    if not events:
        return []
    latest = max(events, key=lambda e: (e.get("ts", ""), e.get("eid", "")))
    recorded = (latest.get("data") or {}).get("amendments")
    return [a for a in recorded if isinstance(a, dict)] if isinstance(recorded, list) else []


@cisternal.tool(
    registry="bathos-cli", name="postmortem_get", cli_group="postmortem", cli_name="show"
)
def postmortem_get_tool(
    run_id: str = "",
    campaign_id: str = "",
    workspace_root: str | None = None,
    strict_files: bool = False,
) -> dict:
    """Retrieve and validate postmortem data for a run ID or a campaign ID.

    Pass exactly one of run_id / campaign_id. Returns the parsed postmortem fields or an
    error dict if not found or if validation fails (e.g. a refutation-mapping violation:
    hypothesis_status='refuted' with verdict_override='pass').
    """
    from bathos.postmortem import find_postmortem, validate_postmortem

    if bool(run_id) == bool(campaign_id):
        return {"error": "Pass exactly one of run_id or campaign_id"}

    ws = _resolve_live_workspace_root(workspace_root)

    found = find_postmortem(ws, run_id=run_id, campaign_id=campaign_id)
    if found is None:
        scope = f"run_id '{run_id}'" if run_id else f"campaign_id '{campaign_id}'"
        return {"error": f"No postmortem found for {scope}"}

    pm_file, pm = found

    # Drift detection needs the Run row, so it only applies to a run-scoped postmortem
    # -- a campaign has no single git hash or dirty flag to compare against.
    run_obj = None
    if run_id:
        # `query.lookup_run`: unique-prefix resolution across the active backend and the cool
        # fragments, so a prefix run id (as scaffolds and the docs use) is drift-checked too.
        from bathos.query import AmbiguousRunId, lookup_run

        try:
            run_obj = lookup_run(run_id, _get_catalog_dir(None, project_root=ws))
        except AmbiguousRunId as e:
            return {"error": str(e)}
        except Exception:  # noqa: BLE001 -- an unreadable catalog skips the drift check
            run_obj = None

    validation = validate_postmortem(
        pm,
        workspace_root=ws,
        run=run_obj,
        strict_files=strict_files,
        run_lookup=_postmortem_run_lookup(_get_catalog_dir(None, project_root=ws)),
    )
    # Amendments render from the file whether or not validation passes (drift included), under a
    # banner saying they never change the recorded outcome (spec 261026 D5).
    from bathos.postmortem import AMENDMENTS_BANNER, amendments_as_dicts

    supersession_banners: list[dict] = []
    superseded_claims: list[str] = []
    with contextlib.suppress(Exception):
        from bathos.verdicts import _collect_claims_from_banners, resolve_supersession_banners

        supersession_banners = resolve_supersession_banners(
            ws,
            postmortem_path=str(pm_file),
            run_ids=[pm.run_id] if pm.run_id else (),
            campaign_ids=[pm.campaign_id] if pm.campaign_id else (),
        )
        superseded_claims = _collect_claims_from_banners(supersession_banners)

    amendment_fields = {
        "format": pm.format,
        "amendments": amendments_as_dicts(pm),
        "amendments_banner": AMENDMENTS_BANNER if pm.amendments else None,
        "warnings": list(validation.warnings),
        "failure_class": pm.failure_class,
        "establishing_control": pm.establishing_control,
        "supersession_banners": supersession_banners,
        "superseded_claims": superseded_claims,
        "is_superseded": bool(supersession_banners),
    }
    if not validation.ok:
        return {
            "error": "Validation failed: " + "; ".join(e.message for e in validation.errors),
            "hypothesis_status": pm.hypothesis_status,
            "verdict_override": pm.verdict_override,
            **amendment_fields,
        }

    # Never emits run events (run.postmortem_applied comes from postmortem validate/register,
    # spec BC-2); it may fold pending log events into the derived index while resolving ids.
    return {
        "run_id": pm.run_id,
        "campaign_id": pm.campaign_id,
        "status": pm.status,
        "hypothesis_status": pm.hypothesis_status,
        "verdict_override": pm.verdict_override,
        "summary": pm.summary,
        "root_cause": pm.root_cause,
        "unexpected_observations": pm.unexpected_observations,
        "next_steps": pm.next_steps,
        "author": pm.author,
        "asset_links": pm.asset_links,
        "anomalies": pm.anomalies,
        "refutation_criteria_met": pm.refutation_criteria_met,
        "discharges": pm.discharges,
        "violated_cards": pm.violated_cards,
        "path": str(pm_file),
        **amendment_fields,
    }


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def postmortem_scaffold(
    run_id: str = "",
    campaign_id: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Scaffold a new postmortem TOML template for a run ID or a campaign ID.

    Pass exactly one of run_id / campaign_id. Returns the path where the template was written.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    """
    return postmortem_scaffold_tool(
        run_id=run_id,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def postmortem_validate(
    path: str,
    workspace_root: str | None = None,
    strict_files: bool = False,
    catalog_dir: str = "",
) -> dict:
    """Validate a postmortem TOML file.

    Returns {'validation_ok': True} on success or {'validation_ok': False, 'errors': [...]} on failure.
    """
    return postmortem_validate_tool(
        path, workspace_root=workspace_root, strict_files=strict_files, catalog_dir=catalog_dir
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def postmortem_get(
    run_id: str = "",
    campaign_id: str = "",
    workspace_root: str | None = None,
) -> dict:
    """Retrieve postmortem data for a run ID or a campaign ID.

    Pass exactly one of run_id / campaign_id. Returns the parsed postmortem fields or an
    error dict if not found.
    """
    return postmortem_get_tool(
        run_id=run_id, campaign_id=campaign_id, workspace_root=workspace_root
    )


@cisternal.tool(
    registry="bathos-cli", name="claim_scaffold", cli_group="claim", cli_name="scaffold"
)
def claim_scaffold_tool(
    campaign_id: str,
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
) -> dict:
    """Scaffold a new claim TOML template for the given campaign ID.

    Returns the path where the template was written.
    """
    from bathos.campaigns import ensure_base_tables
    from bathos.claim import scaffold_claim

    ws = _resolve_live_workspace_root(workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir, project_root=ws)
    db_path = cat_dir / "bathos.db"

    if not db_path.exists():
        return {"error": _missing_catalog_message(db_path, cat_dir, project_root=ws)}

    ensure_base_tables(cat_dir)
    db = connect_read(cat_dir)
    try:
        claim_path = scaffold_claim(campaign_id, db, ws)
        return {
            "ok": True,
            "path": str(claim_path),
            "campaign_id": campaign_id,
            "message": f"Claim template created at {claim_path}",
        }
    except Exception as e:
        return {"ok": False, "error": str(e) or type(e).__name__, "error_code": "scaffold_failed"}
    finally:
        db.close()


@cisternal.tool(
    registry="bathos-cli", name="claim_validate", cli_group="claim", cli_name="validate"
)
def claim_validate_tool(
    path: str,
    catalog_dir: str | None = None,
    campaign_id: str | None = None,
    workspace_root: str | None = None,
    project_root: str | None = None,
) -> dict:
    """Validate a claim TOML file.

    Returns {'ok': True} on success or {'ok': False, 'errors': [...]} on failure.
    """
    from bathos.claim import parse_claim, validate_claim

    claim_path = Path(path)
    if not claim_path.exists():
        return {"ok": False, "error": f"File not found: {path}"}

    try:
        claim = parse_claim(claim_path)
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e) or type(e).__name__, "error_code": "file_not_found"}
    except ValueError as e:
        return {"ok": False, "error": str(e) or type(e).__name__, "error_code": "parse_error"}

    ws_root = _resolve_live_workspace_root(_coalesce_root(project_root, workspace_root))

    # Optionally query catalog for regime coverage (Phase 2), regime compatibility (#3831),
    # and log-mode epistemic checks (#3097).
    db = None
    cat_dir: Path | None = None
    if catalog_dir or campaign_id:
        try:
            from bathos.index import catalog_readable

            cat_dir = (
                Path(catalog_dir).expanduser().resolve()
                if catalog_dir
                else _get_catalog_dir(None, project_root=ws_root)
            )
            from bathos.campaigns import ensure_base_tables

            ensure_base_tables(cat_dir)
            if catalog_readable(cat_dir):
                db = connect_read(cat_dir, read_only=True)
        except Exception as exc:
            logger.debug("Could not open catalog DB for validate_claim: %s", exc)

    result = validate_claim(
        claim,
        db=db,
        workspace_root=ws_root,
        catalog_dir=cat_dir,
        campaign_id=campaign_id or None,
    )

    if db:
        db.close()

    if result.ok:
        return {
            "ok": True,
            "path": path,
            "headline": claim.headline,
            "hypotheses_count": len(claim.hypotheses),
            "warnings": result.warnings,
            "infos": result.infos,
        }
    errors = [e.message for e in result.errors]
    return {
        "ok": False,
        "errors": errors,
        "error": "; ".join(errors) if errors else "Claim validation failed",
        "warnings": result.warnings,
        "infos": result.infos,
        "error_code": "validation_failed",
    }


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def claim_scaffold(
    campaign_id: str,
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Scaffold a new claim TOML template for the given campaign ID.

    Returns the path where the template was written.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    """
    return claim_scaffold_tool(
        campaign_id=campaign_id, catalog_dir=catalog_dir, workspace_root=workspace_root
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def claim_validate(
    path: str,
    catalog_dir: str | None = None,
    campaign_id: str | None = None,
    workspace_root: str | None = None,
    project_root: str | None = None,
) -> dict:
    """Validate a claim TOML file.

    Returns {'ok': True} on success or {'ok': False, 'errors': [...]} on failure.
    """
    result = claim_validate_tool(
        path,
        catalog_dir=catalog_dir,
        campaign_id=campaign_id,
        workspace_root=workspace_root,
        project_root=project_root,
    )
    # Only strip the CLI-injected "error" when validation errors are already in "errors"
    # (mirrors mcp_lint_tool/mcp_verify_tool); preserve file-not-found / parse errors.
    if result.get("error_code") == "validation_failed":
        result.pop("error", None)
    return result


def _missing_catalog_message(
    db_path: Path, cat_dir: Path, project_root: str | Path | None = None
) -> str:
    """Explain a missing catalog database; name the .bth.toml declaration when it caused it.

    A declared `[project] catalog_dir` that does not exist is never replaced by the global
    catalog. The message says so, so the user creates the catalog or removes the key.
    """
    message = f"Catalog database not found at {db_path}"
    try:
        root = _resolve_project_root(project_root)
        cfg = find_project_config(root) if root is not None else None
    except (FileNotFoundError, AmbiguousWorkspaceRootError):
        return message
    if cfg is None:
        return message
    try:
        from bathos.runlog.migrate import explicit_catalog_dir

        declared = explicit_catalog_dir(cfg.parent)
    except Exception:
        return message
    if declared is None or Path(declared) != Path(cat_dir):
        return message
    return (
        f"{message}: the catalog_dir declared in {cfg} ({declared}) does not exist; "
        "bth takes no fallback to the global catalog. Create that catalog "
        "(bth init in this project) or remove catalog_dir from .bth.toml."
    )


def _claim_register_sync(
    path: str,
    campaign_id: str,
    cat_dir: Path,
    workspace_root: Path,
    *,
    force: bool = False,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    allow_ignored_reason: str = "",
) -> dict:
    """Register a claim; always close the DuckDB write connection."""
    from bathos.campaigns import connect_catalog_db
    from bathos.claim import register_claim
    from bathos.errors import BathosError
    from bathos.runlog.emit import unit_of_work

    # After cut-over this is the index, not the frozen `bathos.db`; register_claim
    # flag-gates its writes via emit_or_legacy (debt #2843).
    with unit_of_work(cat_dir):
        db = connect_catalog_db(Path(cat_dir), read_only=False)
        if db is None:
            db_path = Path(cat_dir) / "bathos.db"
            return {
                "ok": False,
                "error": _missing_catalog_message(db_path, cat_dir, project_root=workspace_root),
            }
        try:
            register_claim(
                Path(path),
                campaign_id,
                db,
                workspace_root,
                force=force,
                catalog_dir=cat_dir,
                ack_suspect=ack_suspect,
                ack_unverifiable=ack_unverifiable,
                allow_mixed_estimand=allow_mixed_estimand,
                allow_ignored_reason=allow_ignored_reason,
            )
            return {
                "ok": True,
                "path": path,
                "campaign_id": campaign_id,
                "force": force,
                "message": f"Registered claim for campaign {campaign_id}",
            }
        except BreakdownRefused as e:
            return _breakdown_refusal_result(e)
        except CampaignError as e:
            return {
                "ok": False,
                "error": str(e) or type(e).__name__,
                "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
            }
        except BathosError as e:
            from bathos.errors import EXCEPTION_TO_CODE, RESOLUTION_HINTS

            raw_code = getattr(e, "code", None)
            mapped = (
                str(raw_code.value)
                if isinstance(raw_code, Enum)
                else (raw_code if isinstance(raw_code, str) and raw_code else None)
            )
            if not mapped:
                fallback = EXCEPTION_TO_CODE.get(type(e).__name__)
                mapped = fallback.value if isinstance(fallback, Enum) else "register_failed"
            hint = ""
            if isinstance(raw_code, BathosErrorCode):
                hint = RESOLUTION_HINTS.get(raw_code, "")
            else:
                try:
                    hint = RESOLUTION_HINTS.get(BathosErrorCode(mapped), "")
                except ValueError:
                    hint = ""
            err_payload = {
                "ok": False,
                "error": str(e) or type(e).__name__,
                "error_code": mapped,
            }
            if hint:
                err_payload["resolution_hint"] = hint
            return err_payload
        except (RuntimeError, FileNotFoundError) as e:
            return {
                "ok": False,
                "error": str(e) or type(e).__name__,
                "error_code": "register_failed",
            }
        except Exception as e:  # noqa: BLE001 — surface Arrow/catalog/validation failures cleanly
            import pyarrow as pa

            err_code = (
                BathosErrorCode.CATALOG_ERROR.value
                if isinstance(e, pa.ArrowException)
                else "register_failed"
            )
            return {
                "ok": False,
                "error": f"{type(e).__name__}: {e}",
                "error_code": err_code,
            }
        finally:
            db.close()


@cisternal.tool(
    registry="bathos-cli", name="claim_register", cli_group="claim", cli_name="register"
)
def claim_register_tool(
    path: str,
    campaign_id: str,
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    force: bool = False,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    allow_ignored_reason: str = "",
) -> dict:
    """Register a claim TOML file with a campaign (path + SHA256 anchor).

    NOT auto-classified as a direct decoration by the codegen audit's
    ast.walk-based delegate scan -- `claim_register`'s async body resolves
    catalog_dir/workspace_root (env-var fallback, live workspace
    resolution) before its trailing `return _claim_register_sync(...)`,
    which the walk finds regardless of what precedes it. Decorating
    `_claim_register_sync` directly would have silently dropped that
    resolution for the CLI (it takes already-resolved Path args with no
    defaults). This wrapper restores it; `_claim_register_sync` itself
    stays the shared low-level implementation both callers delegate to.
    """
    ws = _resolve_live_workspace_root(workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir, project_root=ws)

    return _claim_register_sync(
        path,
        campaign_id,
        cat_dir,
        ws,
        force=force,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
        allow_mixed_estimand=allow_mixed_estimand,
        allow_ignored_reason=allow_ignored_reason,
    )


@cisternal.tool(registry="bathos-cli", name="gate_stamp", cli_group="gate", cli_name="stamp")
def gate_stamp_tool(
    gate_name: str,
    result: str,
    workspace_root: str | None = None,
) -> dict:
    """Record a self-attested pass/fail for a BP-2 synthetic-recovery gate at current git HEAD.

    bathos does not run the test itself — run your project's own invariant test first, then
    stamp the result here.
    """
    from bathos.gate import stamp_gate
    from bathos.git import capture_git_state

    if result not in ("pass", "fail"):
        return {"ok": False, "error": f"result must be 'pass' or 'fail', got {result!r}"}

    ws = _resolve_live_workspace_root(workspace_root)

    git_state = capture_git_state(ws)
    if git_state.hash == "unknown":
        return {"ok": False, "error": "could not resolve git HEAD sha — is this a git repository?"}

    entry = stamp_gate(ws, gate_name, result, git_state.hash)
    return {
        "ok": True,
        "gate_name": entry.gate_name,
        "result": entry.result,
        "sha": entry.sha,
        "dirty_worktree": git_state.dirty,
    }


@cisternal.tool(registry="bathos-cli", name="gate_status", cli_group="gate", cli_name="status")
def gate_status_tool(
    gate_name: str,
    guards: list[str],
    workspace_root: str | None = None,
) -> dict:
    """Report GREEN/STALE/RED/UNKNOWN for a named BP-2 synthetic-recovery gate."""
    from bathos.gate import gate_state

    ws = _resolve_live_workspace_root(workspace_root)

    state = gate_state(ws, gate_name, guards)
    return {"ok": True, "gate_name": gate_name, "state": state}


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def claim_register(
    path: str,
    campaign_id: str,
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    force: bool = False,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
    allow_mixed_estimand: str = "",
    allow_ignored_reason: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Register a claim TOML file with a campaign (path + SHA256 anchor).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return claim_register_tool(
        path,
        campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        force=force,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
        allow_mixed_estimand=allow_mixed_estimand,
        allow_ignored_reason=allow_ignored_reason,
    )


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def gate_stamp(
    gate_name: str,
    result: str,
    workspace_root: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Record a self-attested pass/fail for a BP-2 synthetic-recovery gate at current git HEAD.

    bathos does not run the test itself — run your project's own invariant test first, then
    stamp the result here.
    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return gate_stamp_tool(gate_name, result, workspace_root=workspace_root)


@cisternal.tool(registry="bathos")
@traced_tool
async def gate_status(
    gate_name: str,
    guards: list[str],
    workspace_root: str | None = None,
) -> dict:
    """Report GREEN/STALE/RED/UNKNOWN for a named BP-2 synthetic-recovery gate."""
    return gate_status_tool(gate_name, guards, workspace_root=workspace_root)


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def claim_attest_parity(
    campaign_id: str,
    parity_run_id: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    parity_record: str = "",
    parity_store: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Bind a passing literature-parity run or parity record to a campaign's registered claim (F4 / WP51).

    Wraps attest_parity(): validates the run or ``parity_record="<id>@<sha12>"``,
    updates the claim file atomically, and re-anchors the campaign claim_sha256 in
    the warm catalog.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    """
    return campaign_attest_parity_tool(
        campaign_id=campaign_id,
        parity_run_id=parity_run_id,
        catalog_dir=catalog_dir or "",
        workspace_root=workspace_root or "",
        parity_record=parity_record,
        parity_store=parity_store or "",
    )


# ── structured document authoring (bathos.authoring) ─────────────────────────


@cisternal.tool(registry="bathos")
@traced_tool
async def doc_schema(kind: str = "claim") -> dict:
    """Field schema for an authored document kind, with a worked example.

    Read-only discovery: call this after a `document_invalid` refusal to see the exact
    field names, types and required-ness, rather than guessing at TOML structure.
    Progressive disclosure -- the schema is fetched on demand instead of being carried
    in every tool definition.
    """
    schemas = {
        "claim": ClaimPayload,
        "verdict": VerdictPayload,
        "addendum": AddendumPayload,
        "escalation": EscalationPacketPayload,
    }
    model = schemas.get(kind)
    if model is None:
        return {
            "ok": False,
            "error": f"unknown document kind {kind!r}; known kinds: {sorted(schemas)}",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    example = None
    if kind == "claim":
        from bathos.authoring.scaffolds import scaffold_claim_payload

        example = scaffold_claim_payload().model_dump(exclude_none=True)
    elif kind == "verdict":
        from bathos.authoring.scaffolds import scaffold_verdict_payload

        example = scaffold_verdict_payload().model_dump(exclude_none=True)
    elif kind == "addendum":
        from bathos.authoring.scaffolds import scaffold_addendum_payload

        example = scaffold_addendum_payload().model_dump(exclude_none=True)
    elif kind == "escalation":
        from bathos.authoring.scaffolds import scaffold_escalation_packet_payload

        example = scaffold_escalation_packet_payload().model_dump(exclude_none=True)

    return {
        "ok": True,
        "kind": kind,
        "schema": model.model_json_schema(),
        "example": example,
        "notes": (
            "Sub-blocks are flattened with prefixed keys (reference_parity_paper rather "
            "than a nested reference_parity object); the renderer restores the real TOML "
            "nesting. parity_run_id is not author-supplied -- bind it later with "
            "claim_attest_parity."
        ),
    }


def claim_author_tool(
    claim: ClaimPayload | dict,
    path: str = "",
    campaign_id: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    force: bool = False,
    actor: str = "mcp",
    reason: str = "",
) -> dict:
    """Author a claim from a structured payload -- no hand-written TOML.

    Shared core for both callers: the MCP tool (`claim_author`, below) takes
    a typed `ClaimPayload` for schema discoverability, for callers that
    validate it at the FastMCP protocol boundary -- but a direct in-process
    caller can and does pass a raw dict (see test_authoring_parity.py's
    `_author_via_mcp`, which bypasses that boundary entirely), so this
    accepts either and passes it straight through unchanged; `author_claim`
    itself does the ClaimPayload.model_validate() coercion (do NOT call
    .model_dump() here first -- that breaks the raw-dict path, since a plain
    dict has no .model_dump()). The CLI (`claim_author_cli_tool`) reads a raw
    JSON blob via --from-json/stdin (matching the shipped Typer command's
    UX, cli.py's claim_author_cmd) and passes the parsed dict through the
    same way.

    The payload is rendered to canonical TOML, re-parsed with the same reader the read
    path uses, and validated BEFORE anything is written. A document that would fail
    validation is not written at all, so the target file is either absent or valid --
    there is no write-then-flag state.

    Supply either `path` (relative to the workspace root) or `campaign_id`, in which case
    the claim lands at `.bth/claims/<campaign name>.claim.toml`. Passing `campaign_id`
    also lets validation run its catalog-aware checks (baseline parity, gate state).

    On refusal, `error_code` is `document_invalid` (fix the fields) or `document_conflict`
    (a document already exists -- pass force=true to overwrite). Call `doc_schema` for the
    field list.
    """
    from bathos.authoring.write import author_claim
    from bathos.claim import resolve_claim_path

    if not path and not campaign_id:
        return {
            "ok": False,
            "error": "supply either path= or campaign_id=",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    ws = _resolve_live_workspace_root(workspace_root)

    db = None
    try:
        if campaign_id:
            cat_dir = _get_catalog_dir(catalog_dir, project_root=ws)
            db_path = cat_dir / "bathos.db"
            if not db_path.exists():
                return {
                    "ok": False,
                    "error": f"Catalog database not found at {db_path}",
                    "error_code": BathosErrorCode.CATALOG_ERROR.value,
                    "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
                }

            from bathos.campaigns import CampaignError, _resolve_campaign_id, ensure_base_tables

            ensure_base_tables(cat_dir)
            db = connect_read(cat_dir)
            try:
                full_id = _resolve_campaign_id(db, campaign_id)
            except CampaignError as e:
                return {
                    "ok": False,
                    "error": str(e),
                    "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
                    "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
                }
            if not path:
                rows = db.execute("SELECT name FROM campaigns WHERE id = ?", [full_id]).fetchall()
                if not rows:
                    return {
                        "ok": False,
                        "error": f"Campaign {campaign_id} not found",
                        "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
                        "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
                    }
                path = str(Path(".bth") / "claims" / f"{rows[0][0]}.claim.toml")

        target = resolve_claim_path(path, ws)
        result = author_claim(
            claim,
            target,
            force=force,
            actor=actor,
            reason=reason,
            catalog_db=db,
            workspace_root=ws,
            campaign_id=campaign_id or None,
        )
    finally:
        if db is not None:
            db.close()

    envelope = result.as_envelope()
    if result.ok and campaign_id:
        envelope["campaign_id"] = campaign_id
        envelope["message"] = (
            f"Wrote claim to {result.path}. Register it with claim_register to anchor "
            "its sha256 against the campaign."
        )
    return envelope


@cisternal.tool(registry="bathos-cli", name="claim_author", cli_group="claim", cli_name="author")
def claim_author_cli_tool(
    path: str = "",
    campaign_id: str = "",
    from_json: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    force: bool = False,
    reason: str = "",
) -> dict:
    """CLI entry point for `claim author`.

    Reads a JSON claim payload from a file (--from-json PATH) or stdin
    (--from-json -), matching the shipped Typer command's UX exactly
    (cli.py's claim_author_cmd), then delegates to claim_author_tool -- the
    same shared implementation the MCP tool wraps after a ClaimPayload
    model_dump().
    """
    import json
    import sys

    if not from_json:
        return {"ok": False, "error": "--from-json is required (a file path, or '-' for stdin)"}

    try:
        raw = sys.stdin.read() if from_json == "-" else Path(from_json).read_text()
    except OSError as e:
        return {"ok": False, "error": str(e), "error_code": "file_not_found"}

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        return {"ok": False, "error": f"payload is not valid JSON: {e}"}

    return claim_author_tool(
        claim=payload,
        path=path,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        force=force,
        actor="cli",
        reason=reason,
    )


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def claim_author(
    claim: ClaimPayload,
    path: str = "",
    campaign_id: str = "",
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    force: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Author a claim from a structured payload -- no hand-written TOML.

    The payload is rendered to canonical TOML, re-parsed with the same reader the read
    path uses, and validated BEFORE anything is written. A document that would fail
    validation is not written at all, so the target file is either absent or valid --
    there is no write-then-flag state.

    Supply either `path` (relative to the workspace root) or `campaign_id`, in which case
    the claim lands at `.bth/claims/<campaign name>.claim.toml`. Passing `campaign_id`
    also lets validation run its catalog-aware checks (baseline parity, gate state).

    On refusal, `error_code` is `document_invalid` (fix the fields) or `document_conflict`
    (a document already exists -- pass force=true to overwrite). Call `doc_schema` for the
    field list.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    """
    return claim_author_tool(
        claim=claim,
        path=path,
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        force=force,
        actor="mcp",
    )


@cisternal.tool(registry="bathos-cli", name="new_experiment", cli_name="new-experiment")
def new_experiment_tool(
    name: str,
    workspace_root: str | None = None,
    force: bool = False,
    mode: str = "explore",
    workload: str | None = None,
    question_slug: str = "",
    reopen_reason: str = "",
    from_observation: str = "",
    holdout_kind: str = "",
    holdout_unit: str = "",
    split_manifest: str = "",
    catalog_dir: str | None = None,
) -> dict:
    """Scaffold an experiment script and its pre-registration sidecar.

    `mode="explore"` (default) writes an exploratory sidecar: a `question`, an
    `[observe]` block naming the outputs you will look at, and no uncommented
    `[outcomes]`. It validates clean as written. `mode="confirm"` writes a
    confirmatory sidecar with `${THRESHOLD}` / `${SOURCE}` placeholders; those
    show up in `sidecar_validation.needs_filling`, not as errors. Any other
    mode is rejected. `workload="jax"` appends the launch-gate tables: a live
    `[requires]` (a probe record under outputs/profiling/<name>/ at HEAD) and a
    commented `[budget]` to fill from the `xtrax profile` report. Any other
    workload is rejected. `from_observation` promotes an observation (or creates
    a rank-0 exploratory kill test when `holdout_kind="new_seeds"`), pre-filling
    `[provenance]` and `[holdout]`.

    The scaffold's optional blocks ship commented out on purpose: an
    uncommented `[[review.literature]]` with empty fields is a validation
    ERROR on a file the author has not touched yet.

    Returns the two paths written plus the sidecar's validation state, so
    the caller can see immediately which placeholders still need filling.
    """
    from bathos.appraisal import AppraisalError
    from bathos.new_experiment import scaffold_experiment
    from bathos.observations import ObservationError

    ws = _resolve_live_workspace_root(workspace_root)

    resolved_cat = (
        _get_catalog_dir(catalog_dir, project_root=ws)
        if (catalog_dir or from_observation)
        else None
    )

    try:
        scaffolded = scaffold_experiment(
            name,
            ws,
            force=force,
            mode=mode,
            workload=workload,
            question_slug=question_slug,
            reopen_reason=reopen_reason,
            from_observation=from_observation,
            holdout_kind=holdout_kind,
            holdout_unit=holdout_unit,
            split_manifest=split_manifest,
            catalog_dir=resolved_cat,
        )
    except FindingReopenReasonRequiredError as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.FINDING_REOPEN_REASON_REQUIRED],
            "question_slug": e.question_slug,
            "settled_finding_id": e.settled_finding_id,
            "settled_answer": e.settled_answer,
        }
    except FileExistsError as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.DOCUMENT_CONFLICT.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.DOCUMENT_CONFLICT],
        }
    except (ObservationError, AppraisalError) as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": e.code.value,
            "resolution_hint": RESOLUTION_HINTS.get(e.code, ""),
        }
    except (OSError, ValueError) as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.EXPORT_ERROR.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.EXPORT_ERROR],
        }

    # scaffold_experiment already validated the written sidecar: unfilled ${...} placeholders
    # come back as needs_filling; anything else would have raised and removed the files.
    validation = {
        "checked": True,
        "ok": not scaffolded.needs_filling,
        "errors": [],
        "needs_filling": scaffolded.needs_filling,
    }

    out = {
        "ok": True,
        "error_code": None,
        "error": None,
        "resolution_hint": None,
        "name": name,
        "mode": scaffolded.mode,
        "epistemic_class": scaffolded.epistemic_class,
        "script": str(scaffolded.script),
        "sidecar": str(scaffolded.sidecar),
        "name_warning": scaffolded.name_warning or None,
        "sidecar_validation": validation,
        "message": (
            f"Scaffolded {scaffolded.script} and {scaffolded.sidecar} ({scaffolded.mode} mode). "
            + (
                f"Fill the {len(scaffolded.needs_filling)} placeholder(s) in the sidecar, "
                "then validate_sidecar before running."
                if scaffolded.needs_filling
                else "Sidecar validates as written."
            )
        ),
    }
    if scaffolded.derived_from_observation:
        out["derived_from_observation"] = scaffolded.derived_from_observation
        out["holdout_kind"] = scaffolded.holdout_kind
    return out


@cisternal.tool(registry="bathos")
@traced_tool
@require_write_token
async def new_experiment(
    name: str,
    workspace_root: str | None = None,
    force: bool = False,
    mode: str = "explore",
    workload: str | None = None,
    question_slug: str = "",
    reopen_reason: str = "",
    from_observation: str = "",
    holdout_kind: str = "",
    holdout_unit: str = "",
    split_manifest: str = "",
    catalog_dir: str | None = None,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Scaffold an experiment script and its pre-registration sidecar.

    `mode` is "explore" (default: exploratory sidecar with [observe], validates as written)
    or "confirm" (confirmatory sidecar with ${THRESHOLD}/${SOURCE} placeholders listed in
    sidecar_validation.needs_filling). Any other value is rejected. `workload` is None
    (default) or "jax" (adds the launch-gate [requires] table and a commented [budget]).
    `from_observation` scaffolds a promotion (or rank-0 exploratory kill test when
    `holdout_kind="new_seeds"`) with `[provenance]` and `[holdout]`.

    Closes a real parity gap: `bth new-experiment` existed only on the CLI, so an agent
    driving bathos through MCP had to hand-author `<stem>.bth.toml` from memory -- the
    exact situation the structured authoring layer exists to remove.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    """
    return new_experiment_tool(
        name=name,
        workspace_root=workspace_root,
        force=force,
        mode=mode,
        workload=workload,
        question_slug=question_slug,
        reopen_reason=reopen_reason,
        from_observation=from_observation,
        holdout_kind=holdout_kind,
        holdout_unit=holdout_unit,
        split_manifest=split_manifest,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="validate_sidecar", cli_name="validate-sidecar")
def validate_sidecar_tool(
    path: str,
    campaign_id: str | None = None,
    result: str | None = None,
    gate_ready: bool = False,
) -> dict:
    """Validate a sidecar TOML file for structural integrity.

    Args:
        path: Path to .bth.toml sidecar file
        campaign_id: Optional campaign ID (or prefix). If given, cross-checks
            claim_discriminates/claim_isolates against the campaign's registered claim (#3719).
        result: Optional path to an emitted result JSON file (or inline JSON object string)
            to validate against `[result_schema]` and `[outcomes]` conditions (#3327).
        gate_ready: Enforce gate-readiness checks such as STAT-005 (uncovered worst-case
            aggregates on confirmatory sidecars fail closed instead of warning).

    Returns:
        {'validation_ok': True} on success or {'validation_ok': False, 'errors': [...],
        'error': '; '.join(errors)} on failure. The extra 'error' key (absent on success)
        is CLI-convention normalization -- render_or_exit/cyclopts_result_action key off
        "error", not this tool's own "validation_ok" field.
    """
    from bathos.campaigns import CampaignError
    from bathos.claim import load_registered_claim
    from bathos.sidecar import SidecarError, parse_sidecar
    from bathos.validate import validate_result_against_sidecar
    from bathos.validate import validate_sidecar as validate_sidecar_impl

    def _fail(errors: list[str], warnings: list[str] | None = None) -> dict:
        out = {"validation_ok": False, "errors": errors, "error": "; ".join(errors)}
        if warnings:
            out["warnings"] = warnings
        return out

    sidecar_path = Path(path)
    if not sidecar_path.exists():
        return _fail([f"File not found: {path}"])

    try:
        sidecar = parse_sidecar(sidecar_path)
    except SidecarError as e:
        return _fail([str(e)])

    parsed_result: object | None = None
    if result is not None:
        raw_r = result.strip()
        if raw_r.startswith("{") or raw_r.startswith("["):
            try:
                parsed_result = json.loads(raw_r)
            except json.JSONDecodeError as e:
                return _fail([f"result: Invalid JSON string: {e}"])
        else:
            r_path = Path(result)
            if not r_path.is_file():
                return _fail([f"result: Result JSON file not found: {result}"])
            try:
                parsed_result = json.loads(r_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                return _fail([f"result: Invalid JSON in {result}: {e}"])

    claim = None
    if campaign_id:
        db = connect_read(_get_catalog_dir(None), missing="empty")
        try:
            claim = load_registered_claim(db, campaign_id)
        except (CampaignError, FileNotFoundError, ValueError) as e:
            return _fail([str(e)])
        finally:
            db.close()

    # Same prior-run answer `bth run` gets (prereg.gate_check): looked up only for a stage that
    # needs it, so legacy exploration/calibration sidecars validate as they do at run time.
    from bathos.prereg import _stem_has_prior_runs
    from bathos.sidecar import parse_premise_source, parse_source
    from bathos.validate import summarize_static_premises

    cat_dir = _get_catalog_dir(None)
    needs_catalog = bool(
        sidecar.derived_from_observation
        or (sidecar.ratchet is not None and bool(sidecar.ratchet.baseline_ref))
        or any(
            (src := parse_source(s.source)) is not None and src.kind == "run"
            for s in sidecar.outcomes.values()
            if s.source
        )
        or any(
            p.decided_by == "inherited"
            and (psrc := parse_premise_source(p.source)) is not None
            and psrc[0] == "run"
            for p in sidecar.premises
        )
    )
    stem_has_runs = sidecar.stage_name_raw in ("exploration", "calibration") and (
        _stem_has_prior_runs(sidecar_path, cat_dir)
    )
    effective_cat_dir = cat_dir if needs_catalog else None
    validation = validate_sidecar_impl(
        sidecar,
        sidecar_path=sidecar_path,
        claim=claim,
        stem_has_prior_runs=stem_has_runs,
        result=parsed_result,
        catalog_dir=effective_cat_dir,
        enforce_stat005=gate_ready,
    )

    scope_premises_summary = (
        summarize_static_premises(
            sidecar,
            sidecar_path=sidecar_path,
            catalog_dir=effective_cat_dir,
        )
        if sidecar.premises
        else None
    )

    if validation.errors:
        error_msgs = [f"{e.field}: {e.message}" for e in validation.errors]
        fail_res = _fail(error_msgs, validation.warnings)
        if scope_premises_summary is not None:
            fail_res["scope_premises"] = scope_premises_summary
        return fail_res

    ok_result: dict = {"validation_ok": True, "path": path}
    if parsed_result is not None:
        _res_errs, matched = validate_result_against_sidecar(
            sidecar, parsed_result, sidecar_path=None
        )
        if matched is not None:
            ok_result["matched_outcome"] = matched
    if validation.warnings:
        ok_result["warnings"] = validation.warnings
    if scope_premises_summary is not None:
        ok_result["scope_premises"] = scope_premises_summary
    return ok_result


@cisternal.tool(registry="bathos")
@traced_tool
async def validate_sidecar(
    path: str,
    campaign_id: str | None = None,
    result: str | None = None,
    gate_ready: bool = False,
) -> dict:
    """Validate a sidecar TOML file for structural integrity.

    Args:
        path: Path to .bth.toml sidecar file
        campaign_id: Optional campaign ID (or prefix). If given, cross-checks
            claim_discriminates/claim_isolates against the campaign's registered claim (#3719).
        result: Optional path to an emitted result JSON file (or inline JSON object string)
            to validate against `[result_schema]` and `[outcomes]` conditions (#3327).
        gate_ready: Enforce gate-readiness checks such as STAT-005 (uncovered worst-case
            aggregates on confirmatory sidecars fail closed instead of warning).

    Returns:
        {'validation_ok': True} on success or {'validation_ok': False, 'errors': [...]} on failure.
    """
    out = validate_sidecar_tool(
        path=path, campaign_id=campaign_id, result=result, gate_ready=gate_ready
    )
    # validate_sidecar_tool injects an "error" key for CLI rendering purposes
    # (render_or_exit's uniform contract) -- strip it here so this MCP tool's
    # envelope is byte-identical to its pre-extraction shape: traced_tool
    # would otherwise read the presence of "error" and flip its default
    # ok=True to ok=False, a real behavior change this refactor must not
    # introduce as a side effect.
    out.pop("error", None)
    return out


@cisternal.tool(registry="bathos-cli", name="list_outputs", cli_group="outputs", cli_name="list")
def list_outputs_tool(
    run_id: str,
    workspace_root: str | None = None,
    live: bool = False,
    catalog_dir: str | None = None,
    project_root: str | None = None,
) -> dict:
    """List output files for a given run ID.

    Returns parsed output metadata from the run, optionally re-stated if live=True.
    """
    from bathos.query import get_run

    eff_root = _coalesce_root(project_root, workspace_root)
    cat = (
        Path(catalog_dir).expanduser().resolve()
        if catalog_dir
        else _get_catalog_dir(None, project_root=eff_root)
    )

    run = get_run(run_id, cat)
    if not run:
        return {"error": f"Run not found: {run_id}"}

    # Parse output_metadata
    try:
        if run.output_metadata and run.output_metadata != "[]":
            files = json.loads(run.output_metadata)
        else:
            files = []
    except (json.JSONDecodeError, TypeError):
        files = []

    # If live, re-stat files
    if live:
        for f in files:
            path_obj = Path(f.get("path", ""))
            try:
                if path_obj.exists():
                    stat = path_obj.stat()
                    f["status"] = "present"
                    f["size_bytes"] = stat.st_size
                    f["mtime_unix"] = stat.st_mtime
                else:
                    f["status"] = "missing"
                    f["size_bytes"] = 0
            except (PermissionError, OSError):
                f["status"] = "unreadable"
                f["size_bytes"] = 0

    from bathos.output_tiers.reference import without_listings

    return {"run_id": run_id, "files": without_listings(files), "live": live}


@cisternal.tool(
    registry="bathos-cli", name="outputs_summary", cli_group="outputs", cli_name="summary"
)
def outputs_summary_tool(
    workspace_root: str | None = None,
    project: str | None = None,
    since: str | None = None,
    catalog_dir: str | None = None,
    project_root: str | None = None,
) -> dict:
    """Aggregate output file statistics across runs.

    Returns summary rows grouped by project.
    """
    eff_root = _coalesce_root(project_root, workspace_root)
    cat = (
        Path(catalog_dir).expanduser().resolve()
        if catalog_dir
        else _get_catalog_dir(None, project_root=eff_root)
    )

    from bathos.index import catalog_readable

    if not catalog_readable(cat):
        return {
            "rows": [],
            "since": since,
            "note": "Catalog not yet compacted. Run 'bth compact' first.",
        }

    # Query warm tier
    con = connect_read(cat)
    con.execute("SET TimeZone='UTC'")

    query = "SELECT project_slug, id, output_metadata FROM runs WHERE output_metadata IS NOT NULL AND output_metadata != '[]'"
    params = []

    if project:
        query += " AND project_slug = ?"
        params.append(project)

    if since:
        import re

        match = re.match(r"(\d+)([dhm])", since)
        if match:
            num, unit = match.groups()
            num = int(num)
            if unit == "d":
                hours = num * 24
            elif unit == "h":
                hours = num
            elif unit == "m":
                hours = num / 60
            else:
                hours = num * 24
            # Text in the log index, a timestamp in the warm tier.
            query += " AND TRY_CAST(timestamp AS TIMESTAMPTZ) > now() - interval '"
            query += str(int(hours)) + " hour'"

    rows_data = con.execute(query, params).fetchall()
    con.close()

    # Aggregate by project
    aggregated = {}
    for project_slug, run_id, output_metadata_json in rows_data:
        try:
            files = json.loads(output_metadata_json) if output_metadata_json else []
            if project_slug not in aggregated:
                aggregated[project_slug] = {
                    "project": project_slug,
                    "run_count": 0,
                    "file_count": 0,
                    "total_bytes": 0,
                    "missing_count": 0,
                }
            agg = aggregated[project_slug]
            agg["run_count"] += 1
            agg["file_count"] += len(files)
            agg["total_bytes"] += sum(f.get("size_bytes", 0) for f in files)
            agg["missing_count"] += sum(1 for f in files if f.get("status") == "missing")
        except (json.JSONDecodeError, TypeError):
            pass

    return {"rows": list(aggregated.values()), "since": since}


@cisternal.tool(registry="bathos", name="list_outputs")
@traced_tool
async def mcp_list_outputs_tool(
    run_id: str,
    catalog_dir: str | None = None,
    workspace_root: str | None = None,
    live: bool = False,
    project_root: str | None = None,
) -> dict:
    """List output files registered for a run."""
    return list_outputs_tool(
        run_id=run_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        live=live,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="outputs_summary")
@traced_tool
async def mcp_outputs_summary_tool(
    workspace_root: str | None = None,
    project: str | None = None,
    since: str | None = None,
    catalog_dir: str | None = None,
    project_root: str | None = None,
) -> dict:
    """Aggregate output file statistics across runs."""
    return outputs_summary_tool(
        workspace_root=workspace_root,
        project=project,
        since=since,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


def _output_tier_error_result(exc: Exception) -> dict:
    """Shape an output-tiering refusal as the tool error dict: the `error` text leads with the code (the CLI
    prints only that text), `error_code` carries it for MCP callers."""
    from bathos.cluster import MyxcelCapabilityGapError
    from bathos.output_tiers.config import OutputTiersConfigError
    from bathos.output_tiers.reference import OutputTierError
    from bathos.runlog.emit import RunNotLaunchedError

    if isinstance(exc, OutputTierError):
        try:
            code = BathosErrorCode(exc.error_code)
        except ValueError:
            code = BathosErrorCode.INVALID_PARAM
        message = f"{exc.error_code}: {exc.detail}"
    elif isinstance(exc, OutputTiersConfigError | MyxcelCapabilityGapError):
        try:
            code = BathosErrorCode(exc.error_code)
        except ValueError:
            code = BathosErrorCode.INVALID_PARAM
        message = f"{exc.error_code}: {exc}"
    elif isinstance(exc, RunNotLaunchedError):
        code = BathosErrorCode.CATALOG_ERROR
        message = f"catalog_error: {exc}"
    else:  # callers only pass the two types above; never mislabel anything else as a refusal
        code = BathosErrorCode.INTERNAL
        message = f"internal: {exc}"
    return {"error": message, "error_code": code.value, "resolution_hint": RESOLUTION_HINTS[code]}


@cisternal.tool(registry="bathos", name="outputs_hash")
@traced_tool
async def mcp_outputs_hash_tool(
    run_id: str,
    worktree_root: str = "",
    catalog_dir: str | None = None,
) -> dict:
    """Re-hash a run's live output files against its reference hashes (read-only)."""
    return outputs_hash_tool(
        run_id=run_id, worktree_root=worktree_root, catalog_dir=catalog_dir or ""
    )


@cisternal.tool(registry="bathos", name="outputs_adopt")
@traced_tool
async def mcp_outputs_adopt_tool(
    run_id: str,
    root: list[str] | None = None,
    reason: str = "",
    retract: str = "",
    worktree_root: str = "",
    allow_external_root: bool = False,
    relpath_base: str = "",
    dry_run: bool = False,
    catalog_dir: str | None = None,
) -> dict:
    """Adopt output files of a finished pre-standard run into its reference hashes, or retract an adopt."""
    return outputs_adopt_tool(
        run_id=run_id,
        root=root,
        reason=reason,
        retract=retract,
        worktree_root=worktree_root,
        allow_external_root=allow_external_root,
        relpath_base=relpath_base,
        dry_run=dry_run,
        catalog_dir=catalog_dir or "",
    )


@cisternal.tool(registry="bathos-cli", name="outputs_hash", cli_group="outputs", cli_name="hash")
def outputs_hash_tool(
    run_id: str = "",
    worktree_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Re-hash a run's live output files against its reference hashes (read-only).

    Reports match / drift / missing per path. `run_id` may be a unique prefix. `worktree_root` is required
    only for an imported run, whose recorded root is not trustworthy.
    """
    from bathos.output_tiers.adopt import hash_outputs
    from bathos.output_tiers.reference import OutputTierError
    from bathos.runlog.emit import RunNotLaunchedError

    if not run_id:
        return {"error": "run_id parameter is required"}
    try:
        return hash_outputs(
            _get_catalog_dir(catalog_dir or None),
            run_id,
            worktree_root=worktree_root or None,
        )
    except (OutputTierError, RunNotLaunchedError) as e:
        return _output_tier_error_result(e)


@cisternal.tool(registry="bathos-cli", name="outputs_adopt", cli_group="outputs", cli_name="adopt")
def outputs_adopt_tool(
    run_id: str = "",
    root: list[str] | None = None,
    reason: str = "",
    retract: str = "",
    worktree_root: str = "",
    allow_external_root: bool = False,
    relpath_base: str = "",
    dry_run: bool = False,
    catalog_dir: str = "",
) -> dict:
    """Adopt output files of a finished pre-standard run into its reference hashes.

    Hashes each `root` now and records the paths that have no run_end entry as an `adopted` event. A relative
    root resolves against the run's worktree root. Closed to a run that declared `[outputs] roots`
    (adopt_closed), and never re-references a path whose bytes differ from the run's own record
    (run_end_conflict). `retract` takes the eid of an earlier adopt event and withdraws it instead.
    `dry_run` lists the files and byte total and writes nothing.
    """
    from bathos.output_tiers.adopt import adopt_outputs, retract_adopt
    from bathos.output_tiers.reference import OutputTierError
    from bathos.runlog.emit import RunNotLaunchedError

    if not run_id:
        return {"error": "run_id parameter is required"}
    try:
        cat_dir = _get_catalog_dir(catalog_dir or None)
        if retract:
            if root:
                raise OutputTierError("invalid_param", "--retract takes no --root")
            return retract_adopt(cat_dir, run_id, retract, reason, dry_run=dry_run)
        return adopt_outputs(
            cat_dir,
            run_id,
            list(root or []),
            reason,
            worktree_root=worktree_root or None,
            allow_external_root=allow_external_root,
            relpath_base=relpath_base or None,
            dry_run=dry_run,
        )
    except (OutputTierError, RunNotLaunchedError) as e:
        return _output_tier_error_result(e)


@cisternal.tool(registry="bathos", name="cold_outputs")
@traced_tool
async def mcp_cold_outputs_tool(
    run_id: str = "",
    all_uncopied: bool = False,
    profile: str = "",
    mirror: str = "",
    dry_run: bool = False,
    supersede: bool = False,
    reason: str = "",
    break_lock: bool = False,
    clean_partials: bool = False,
    worktree_root: str = "",
    catalog_dir: str | None = None,
) -> dict:
    """Write a run's reference-hashed outputs to the cold profile (and a mirror) through myxcel."""
    return cold_outputs_tool(
        run_id=run_id,
        all_uncopied=all_uncopied,
        profile=profile,
        mirror=mirror,
        dry_run=dry_run,
        supersede=supersede,
        reason=reason,
        break_lock=break_lock,
        clean_partials=clean_partials,
        worktree_root=worktree_root,
        catalog_dir=catalog_dir or "",
    )


@cisternal.tool(registry="bathos", name="warm_outputs")
@traced_tool
async def mcp_warm_outputs_tool(
    run_id: str,
    to: str,
    worktree_root: str = "",
    catalog_dir: str | None = None,
) -> dict:
    """Restore a run's reference-hashed outputs from a verified cold/mirror copy into a new local directory."""
    return warm_outputs_tool(
        run_id=run_id, to=to, worktree_root=worktree_root, catalog_dir=catalog_dir or ""
    )


@cisternal.tool(registry="bathos", name="outputs_where")
@traced_tool
async def mcp_outputs_where_tool(
    run_id: str,
    catalog_dir: str | None = None,
) -> dict:
    """List the recorded copies (warm, cold, mirror) of a run's outputs and the config layer that chose each."""
    return outputs_where_tool(run_id=run_id, catalog_dir=catalog_dir or "")


@cisternal.tool(registry="bathos-cli", name="cold_outputs", cli_name="cold")
def cold_outputs_tool(
    run_id: str = "",
    all_uncopied: bool = False,
    profile: str = "",
    mirror: str = "",
    dry_run: bool = False,
    supersede: bool = False,
    reason: str = "",
    break_lock: bool = False,
    clean_partials: bool = False,
    worktree_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Write a run's reference-hashed outputs to the cold profile, then the mirror, through myxcel.

    Builds the archive and manifest from the run's reference hashes (a drifted live file refuses with
    outputs_drifted before anything is uploaded), takes the remote lock first, resumes an interrupted write,
    never overwrites a final name. `run_id` may be a unique prefix; `all_uncopied` covers the current project's
    completed runs with no verified copy on the profile and continues past a failing run. `profile` / `mirror`
    name myxcel profiles (see `bth outputs where` for the layer that chose them). `dry_run` lists files, bytes
    and destinations and writes nothing. `break_lock` removes a dead writer's lock and then resumes.
    `supersede` + `reason` renames an existing pair aside and writes a fresh one. `worktree_root` is required
    only for an imported run. Under SLURM each run prints one JSON progress line on stdout.
    """
    from bathos.cluster import MyxcelCapabilityGapError
    from bathos.output_tiers.cold import cold_outputs
    from bathos.output_tiers.config import OutputTiersConfigError
    from bathos.output_tiers.reference import OutputTierError
    from bathos.runlog.emit import RunNotLaunchedError

    if not run_id and not all_uncopied:
        return {"error": "run_id parameter is required (or all_uncopied)"}
    try:
        result = cold_outputs(
            _get_catalog_dir(catalog_dir or None),
            run_id,
            all_uncopied=all_uncopied,
            profile=profile or None,
            mirror=mirror or None,
            dry_run=dry_run,
            supersede=supersede,
            reason=reason,
            break_lock=break_lock,
            clean_partials=clean_partials,
            worktree_root=worktree_root or None,
        )
    except (
        OutputTierError,
        OutputTiersConfigError,
        MyxcelCapabilityGapError,
        RunNotLaunchedError,
    ) as e:
        return _output_tier_error_result(e)
    if result.get("error_code") and "resolution_hint" not in result:
        with contextlib.suppress(ValueError):
            result["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode(result["error_code"])]
    return result


@cisternal.tool(registry="bathos-cli", name="warm_outputs", cli_name="warm")
def warm_outputs_tool(
    run_id: str = "",
    to: str = "",
    worktree_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Restore a run's reference-hashed outputs from a verified cold (or mirror) copy into a NEW local directory.

    `to` must not exist. The archive and manifest are fetched through `myxcel cold get`, both sha256s are
    checked before the tar is opened, the member set must equal the manifest exactly (no `..`, absolute, link or
    device members), the files are extracted into a sibling `<to>.bth-warm-<id>.partial/`, every file is hashed
    against the manifest and the run's reference hashes, and the directory is renamed into place with
    `renameat2(RENAME_NOREPLACE)`, so it never replaces anything. Records the copy as tier=warm. `run_id` may be
    a unique prefix. `worktree_root` is required only for an imported run.
    """
    from bathos.cluster import MyxcelCapabilityGapError
    from bathos.output_tiers.config import OutputTiersConfigError
    from bathos.output_tiers.reference import OutputTierError
    from bathos.output_tiers.warm import warm_outputs
    from bathos.runlog.emit import RunNotLaunchedError

    if not run_id:
        return {"error": "run_id parameter is required"}
    if not to:
        return {"error": "to parameter is required"}
    try:
        return warm_outputs(
            _get_catalog_dir(catalog_dir or None),
            run_id,
            to,
            worktree_root=worktree_root or None,
        )
    except (
        OutputTierError,
        OutputTiersConfigError,
        MyxcelCapabilityGapError,
        RunNotLaunchedError,
    ) as e:
        return _output_tier_error_result(e)


@cisternal.tool(registry="bathos-cli", name="outputs_where", cli_group="outputs", cli_name="where")
def outputs_where_tool(
    run_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """List the recorded copies of a run's outputs (warm, cold, mirror) and the config layer that chose each.

    Reads `output_copies` from the folded index; a catalog whose index predates the table shows no copies
    until the next ingest. `run_id` may be a unique prefix.
    """
    from bathos.output_tiers.cold import where_outputs
    from bathos.output_tiers.reference import OutputTierError
    from bathos.runlog.emit import RunNotLaunchedError

    if not run_id:
        return {"error": "run_id parameter is required"}
    try:
        return where_outputs(_get_catalog_dir(catalog_dir or None), run_id)
    except (OutputTierError, RunNotLaunchedError) as e:
        return _output_tier_error_result(e)


def _campaign_add_swapped_probe(
    db, cat_dir: Path, log_mode: bool, candidate_campaign: str, candidate_run: str
) -> tuple[bool, bool]:
    """Return (candidate_campaign_is_campaign, candidate_run_is_run) for swapped positional args."""
    from bathos.campaigns import _resolve_campaign_id
    from bathos.index import connect_read

    check_db = db
    close_check = False
    if check_db is None and log_mode:
        check_db = connect_read(cat_dir, read_only=True, wire_validity=False)
        close_check = True
    try:
        camp_ok = False
        run_ok = False
        try:
            _resolve_campaign_id(
                check_db, candidate_campaign, catalog_dir=None if log_mode else cat_dir
            )
            camp_ok = True
        except CampaignError:
            camp_ok = False
        if check_db is not None:
            try:
                rows = check_db.execute(
                    "SELECT 1 FROM runs WHERE id = ? LIMIT 1", [candidate_run]
                ).fetchall()
                run_ok = bool(rows)
            except Exception:
                run_ok = False
        return camp_ok, run_ok
    finally:
        if close_check and check_db is not None:
            check_db.close()


@cisternal.tool(registry="bathos-cli", name="campaign_add", cli_group="campaign", cli_name="add")
def campaign_add_tool(
    run_id: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
) -> dict:
    """Add a run to a campaign."""
    if not run_id:
        return {"error": "run_id parameter is required"}
    if not campaign_id:
        return {"error": "campaign_id parameter is required"}

    cat_dir = _get_catalog_dir(catalog_dir or None)
    # Read before the catalog is opened for writing (#4272).
    from bathos.campaigns import (
        campaign_add_warnings,
        connect_catalog_db,
        prepare_catalog_for_conclude,
    )
    from bathos.runlog.emit import unit_of_work

    warnings = campaign_add_warnings(run_id, cat_dir) or campaign_add_warnings(campaign_id, cat_dir)

    # One unit of work, so the mode is read once for the whole add (#2843).
    with unit_of_work(cat_dir) as log_mode:
        # After cut-over add_run_to_campaign folds pending events, reads the
        # index and writes events only, so the frozen `bathos.db` is never
        # opened or locked (debts #2841, #2843).
        db = None
        if not log_mode:
            prepare_catalog_for_conclude(cat_dir)
            db = connect_catalog_db(cat_dir, read_only=False)
            if db is None:
                return {
                    "ok": False,
                    "error": f"Catalog database not found at {cat_dir / 'bathos.db'}; "
                    "run `bth compact` first",
                }
        try:
            add_run_to_campaign(db, campaign_id, run_id, catalog_dir=cat_dir)
            return {
                "ok": True,
                "run_id": run_id,
                "campaign_id": campaign_id,
                "message": f"Added run {run_id} to campaign {campaign_id}",
                "warnings": warnings,
            }
        except BreakdownRefused as e:
            return _breakdown_refusal_result(e)
        except CampaignError as e:
            err_msg = str(e)
            if "Campaign not found" in err_msg and run_id != campaign_id:
                camp_swapped, run_swapped = _campaign_add_swapped_probe(
                    db, cat_dir, log_mode, run_id, campaign_id
                )
                if camp_swapped and run_swapped:
                    try:
                        add_run_to_campaign(db, run_id, campaign_id, catalog_dir=cat_dir)
                        return {
                            "ok": True,
                            "run_id": campaign_id,
                            "campaign_id": run_id,
                            "message": f"Added run {campaign_id} to campaign {run_id}",
                            "warnings": warnings,
                        }
                    except BreakdownRefused as e2:
                        return _breakdown_refusal_result(e2)
                    except CampaignError as e2:
                        return {"ok": False, "error": str(e2)}
                if camp_swapped and not run_swapped:
                    return {
                        "ok": False,
                        "error": (
                            f"{err_msg}. Note: {run_id!r} matches an existing campaign while "
                            f"{campaign_id!r} was not found as a run; expected argument order is "
                            "`bth campaign add <run_id> --campaign-id <campaign_id>`."
                        ),
                    }
            return {"ok": False, "error": err_msg}
        finally:
            if db is not None:
                db.close()


@cisternal.tool(registry="bathos-cli", name="campaign_show", cli_group="campaign", cli_name="show")
def campaign_show_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Show campaign details."""
    if not campaign_id:
        return {"error": "campaign_id parameter is required"}

    eff_root = _coalesce_root(project_root, workspace_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=eff_root)
    ws_root = eff_root.expanduser().resolve() if eff_root is not None else _review_workspace()
    from bathos.campaigns import connect_catalog_db, union_campaign_member_ids

    db = connect_catalog_db(cat_dir, read_only=True)
    try:
        campaign = get_campaign(db, campaign_id, catalog_dir=cat_dir)
        if campaign is None:
            return {"ok": False, "error": f"Campaign not found: {campaign_id}"}
        supersession_banners: list[dict] = []
        superseded_claims: list[str] = []
        verdict_summary: dict = {
            "verdict_count": 0,
            "superseded_count": 0,
            "superseded_claims": [],
            "closure_strengths": [],
            "failure_classes": [],
            "verdicts": [],
        }
        if ws_root is not None:
            with contextlib.suppress(Exception):
                from bathos.verdicts import (
                    _collect_claims_from_banners,
                    _id_or_path_matches,
                    discover_verdicts,
                    resolve_supersession_banners,
                )

                member_ids = union_campaign_member_ids(db, campaign.id, cat_dir)
                supersession_banners = resolve_supersession_banners(
                    ws_root,
                    campaign_ids=[campaign.id],
                    run_ids=member_ids,
                )
                superseded_claims = _collect_claims_from_banners(supersession_banners)
                all_verdicts = discover_verdicts(
                    ws_root, include_findings=True, include_docs=True, attach_banners=True
                )
                linked = [
                    v
                    for v in all_verdicts
                    if any(_id_or_path_matches(campaign.id, cid) for cid in v.campaign_ids)
                    or any(_id_or_path_matches(rid, vr) for rid in member_ids for vr in v.run_ids)
                ]
                verdict_summary = {
                    "verdict_count": len(linked),
                    "superseded_count": sum(1 for v in linked if v.is_superseded),
                    "superseded_claims": list(superseded_claims),
                    "closure_strengths": sorted(
                        {v.closure_strength for v in linked if v.closure_strength}
                    ),
                    "failure_classes": sorted({v.failure_class for v in linked if v.failure_class}),
                    "verdicts": [v.to_dict() for v in linked],
                }
        return {
            "ok": True,
            "campaign_id": campaign.id,
            "name": campaign.name,
            "mode": campaign.mode,
            "status": campaign.status,
            "question": campaign.question,
            "hypothesis": campaign.hypothesis,
            "started_at": campaign.started_at,
            "concluded_at": campaign.concluded_at,
            "outcome_label": campaign.outcome_label,
            "conclusion": campaign.conclusion,
            "supersession_banners": supersession_banners,
            "superseded_claims": superseded_claims,
            "is_superseded": bool(supersession_banners),
            "verdict_summary": verdict_summary,
        }
    finally:
        if db is not None:
            db.close()


@dataclasses.dataclass
class _AuthoringVerifyResult:
    """Adapts an authoring-ledger VerifyResult to the tier-result shape `bth verify` returns."""

    ok: bool
    warnings: list[str]
    errors: list[str]
    tier: str = "authoring"


@cisternal.tool(registry="bathos-cli", name="verify", cli_name="verify")
def verify_tool(
    tier: str = "all",
    catalog_dir: str = "",
    archive_dir: str = "",
    authoring: bool = False,
    run_id: str = "",
    profile: str = "",
    strict: bool = False,
    project_root: str | None = None,
) -> dict:
    """Verify catalog integrity across cool, warm, archive, and runlog tiers.

    `tier="outputs"` is opt-in and is never part of `all`, because it needs the network: it re-reads each live
    cold/mirror copy of a run's outputs on its host through `myxcel cold verify-file` and records the measured
    state (`verified` / `failed` / `unverifiable`) so `bth outputs where` shows it. `run_id` (a unique prefix)
    limits it to one run, `profile` to one myxcel profile; `strict` makes an `unverifiable` copy a failure too.
    """
    from bathos.verify import (
        VerifyResult,
        verify_all,
        verify_archive,
        verify_cool,
        verify_runlog,
        verify_warm,
    )

    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=_normalize_root_arg(project_root))
    archive_root = (
        Path(archive_dir).expanduser() if archive_dir else Path.home() / ".bth" / "archive"
    )

    outputs_report: dict | None = None
    if tier == "outputs":
        from bathos.cluster import MyxcelCapabilityGapError
        from bathos.output_tiers.config import OutputTiersConfigError
        from bathos.output_tiers.reference import OutputTierError
        from bathos.output_tiers.verify import verify_outputs
        from bathos.runlog.emit import RunNotLaunchedError

        try:
            outputs_report = verify_outputs(cat_dir, run_id, profile=profile or None, strict=strict)
        except (
            OutputTierError,
            OutputTiersConfigError,
            MyxcelCapabilityGapError,
            RunNotLaunchedError,
        ) as e:
            return _output_tier_error_result(e)
        failing = [
            f"{c['tier']}:{c['profile']} {c['path']} {c['state']} ({c['detail']})"
            for run in outputs_report["runs"]
            for c in run["copies"]
            if c["state"] == "failed" or (strict and c["state"] == "unverifiable")
        ]
        disagreeing = [
            f"{run['run_id']}: {run['agree_detail']}"
            for run in outputs_report["runs"]
            if not run["agree"]
        ]
        warnings = [
            f"{c['tier']}:{c['profile']} {c['path']} unverifiable ({c['detail']})"
            for run in outputs_report["runs"]
            for c in run["copies"]
            if c["state"] == "unverifiable" and not strict
        ]
        results: list = [
            VerifyResult(
                tier="outputs",
                ok=outputs_report["ok"],
                warnings=warnings,
                errors=[*failing, *disagreeing],
            )
        ]
    elif tier == "cool":
        results = [verify_cool(cat_dir)]
    elif tier == "warm":
        results = [verify_warm(cat_dir)]
    elif tier == "archive":
        results = [verify_archive(archive_root)]
    elif tier == "runlog":
        results = [verify_runlog(cat_dir)]
    elif tier == "all":
        results = verify_all(cat_dir, archive_root)
    else:
        return {"ok": False, "error": f"Unknown tier: {tier!r}"}

    if authoring:
        from bathos.authoring.ledger import verify_authoring_ledger

        ledger = verify_authoring_ledger(_resolve_live_workspace_root(project_root))
        ledger_warnings = list(ledger.warnings)
        if ledger.entries_checked:
            ledger_warnings.insert(0, f"{ledger.entries_checked} ledger entries checked")
        results = [
            *results,
            _AuthoringVerifyResult(
                ok=ledger.ok, warnings=ledger_warnings, errors=list(ledger.errors)
            ),
        ]

    payload = {
        "ok": all(r.ok for r in results),
        "results": [
            {"tier": r.tier, "ok": r.ok, "warnings": r.warnings, "errors": r.errors}
            for r in results
        ],
    }
    all_errors = [e for r in results for e in r.errors]
    if all_errors:
        # Singular "error" key -- see cli_render.render_or_exit -- matches the shipped
        # Typer `verify` command's `if any_errors: raise typer.Exit(1)`.
        payload["error"] = "; ".join(all_errors)
    if outputs_report is not None:
        # The per-run, per-copy JSON: the CLI prints it on stdout even on failure (cli_render), MCP callers get it
        # as a field, and `error_code` is what a caller branches on (not the exit status).
        payload["outputs_report"] = outputs_report
        code = outputs_report.get("error_code")
        if code:
            payload["error_code"] = code
            payload["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode(code)]
            payload["error"] = f"{outputs_report['error']}: {payload.get('error', '')}"
    return payload


@cisternal.tool(registry="bathos-cli", name="lint", cli_name="lint")
def lint_tool(
    project_root: str = "",
    concentration_threshold: int = 20,
    strict: bool = False,
    strict_measures: bool = False,
) -> dict:
    """Lint scripts/ and claim files for naming and structural issues."""
    from bathos.cli_common import soft_project_slug
    from bathos.linter import (
        IssueSeverity,
        check_adversarial_checks,
        check_archival_candidates,
        check_baseline_ref_exists,
        check_bypass_trend,
        check_canonical_stage_names,
        check_claim_opaque_labels,
        check_ephemeral_output_paths,
        check_popper_adversarial,
        check_residual_rates,
        check_run_concentration,
        check_stale_scripts_without_reason,
        check_threshold_basis,
        check_todo_strings_in_scaffold,
        check_undeclared_resume_dirs,
        check_unfired_branches,
        lint_project,
    )

    root = _require_project_root(project_root)
    issues = lint_project(root.resolve(), strict=strict, strict_measures=strict_measures)
    issues.extend(check_claim_opaque_labels(root.resolve()))
    issues.extend(check_adversarial_checks(root.resolve()))
    issues.extend(check_popper_adversarial(root.resolve()))
    issues.extend(check_threshold_basis(root.resolve()))
    issues.extend(check_todo_strings_in_scaffold(root.resolve()))
    issues.extend(check_stale_scripts_without_reason(root.resolve()))
    # check_archival_candidates works with no warm catalog at all (every stale sidecar is
    # a candidate) as well as with one present -- unlike the checks below, it must not be
    # gated behind db_path.exists(). project_slug scopes the archived_items lookup so a
    # same-relative-path archived record in a DIFFERENT project (catalog_dir is commonly
    # shared) doesn't silently suppress this warning here.
    catalog_dir = _get_catalog_dir(None, project_root=root)
    slug = soft_project_slug(root)
    issues.extend(check_archival_candidates(root.resolve(), catalog_dir, project_slug=slug))

    from bathos.doc_store import find_overridden_decision_docs
    from bathos.linter import LintIssue

    for doc_hit in find_overridden_decision_docs(root.resolve(), catalog_dir):
        issues.append(
            LintIssue(
                path=Path(doc_hit.doc_path),
                directory="docs",
                issue="overridden_citation",
                severity=IssueSeverity.ERROR,
                detail=doc_hit.stale_reason,
            )
        )

    # Reads run.started events, which only a log-mode index has: gated by catalog_readable inside, not by bathos.db.
    issues.extend(check_undeclared_resume_dirs(catalog_dir, project_slug=slug or ""))
    db_path = catalog_dir / "bathos.db"
    if db_path.exists():
        issues.extend(check_residual_rates(catalog_dir))
        issues.extend(check_bypass_trend(catalog_dir))
        issues.extend(check_unfired_branches(catalog_dir))
        issues.extend(check_run_concentration(catalog_dir, threshold=concentration_threshold))
        issues.extend(check_ephemeral_output_paths(catalog_dir))
        issues.extend(check_canonical_stage_names(catalog_dir))
        issues.extend(check_baseline_ref_exists(root.resolve(), db_path))

    errors = [i for i in issues if i.severity == IssueSeverity.ERROR]
    warnings = [i for i in issues if i.severity == IssueSeverity.WARNING]
    result = {
        "ok": len(errors) == 0,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "issues": [
            {
                "severity": i.severity.value,
                "path": str(i.path),
                "issue": i.issue,
                "detail": i.detail,
            }
            for i in issues
        ],
    }
    if errors:
        # Singular "error" key (not the plural "errors" some other tools use) is what
        # cli_render.render_or_exit checks to decide CLI exit(1) -- matches the shipped
        # Typer `lint` command's `if errors: raise typer.Exit(1)` behavior.
        result["error"] = f"{len(errors)} error(s), {len(warnings)} warning(s)."
    elif not issues:
        result["message"] = "No issues found."
    return result


@cisternal.tool(registry="bathos", name="campaign_add")
@traced_tool
@require_write_token
async def mcp_campaign_add_tool(
    run_id: str = "",
    campaign_id: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Add a run to a campaign.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841).
    CLI alternative (no MCP token required): ``bth campaign add <run_id> --campaign-id <campaign_id>``."""
    return campaign_add_tool(run_id=run_id, campaign_id=campaign_id, catalog_dir=catalog_dir)


@cisternal.tool(registry="bathos", name="campaign_show")
@traced_tool
async def mcp_campaign_show_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str | None = None,
) -> dict:
    """Show campaign details."""
    return campaign_show_tool(
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="verify")
@traced_tool
async def mcp_verify_tool(
    tier: str = "all",
    catalog_dir: str = "",
    archive_dir: str = "",
    run_id: str = "",
    profile: str = "",
    strict: bool = False,
    project_root: str | None = None,
) -> dict:
    """Verify catalog integrity. `tier="outputs"` re-reads cold/mirror output copies on their hosts (opt-in)."""
    result = verify_tool(
        tier=tier,
        catalog_dir=catalog_dir,
        archive_dir=archive_dir,
        run_id=run_id,
        profile=profile,
        strict=strict,
        project_root=project_root,
    )
    # verify_tool injects an "error" key for CLI rendering purposes
    # (render_or_exit's uniform contract) -- strip it here like
    # validate_sidecar's wrapper does, since "ok"/"results" already carry
    # this tool's real failure detail.
    result.pop("error", None)
    return result


@cisternal.tool(registry="bathos", name="lint")
@traced_tool
async def mcp_lint_tool(
    project_root: str = "",
    strict: bool = False,
    strict_measures: bool = False,
) -> dict:
    """Lint project scripts and claim files."""
    result = lint_tool(project_root=project_root, strict=strict, strict_measures=strict_measures)
    # lint_tool injects an "error" key for CLI rendering purposes
    # (render_or_exit's uniform contract) -- strip it here like
    # validate_sidecar's wrapper does, since "ok"/"issues" already carry
    # this tool's real failure detail.
    result.pop("error", None)
    return result


@cisternal.tool(registry="bathos", name="repair_scan")
@traced_tool
async def mcp_repair_scan_tool(
    catalog_dir: str | None = None,
    tier: str = "all",
) -> dict:
    """Scan the catalog for repairable issues without making any changes.

    Returns a list of findings with action type, path, and detail.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        tier: Scan scope: 'cool', 'warm', 'archive', or 'all'

    Returns:
        JSON dict with findings (list of action dicts) and count
    """
    from bathos.repair import scan

    cat_dir = _get_catalog_dir(catalog_dir)
    actions, warnings = scan(catalog_dir=cat_dir, tier=tier)
    findings = [vars(a) for a in actions]
    return {
        "findings": findings,
        "count": len(findings),
        "warnings": warnings,
    }


@cisternal.tool(registry="bathos-cli", name="repair", cli_name="repair")
def repair_tool(
    catalog_dir: str | None = None,
    tier: str = "all",
    dry_run: bool = True,
    apply: bool = False,
    acknowledge_warm_loss: bool = False,
) -> dict:
    """Run catalog repair. dry_run=True (default) is safe; pass apply=True or dry_run=False to apply.

    Pass acknowledge_warm_loss=True only when warm-tier data loss is acceptable.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        tier: Repair scope: 'cool', 'warm', 'archive', or 'all'
        dry_run: If True (default), plan actions without executing
        apply: If True, execute repair actions (overrides dry_run)
        acknowledge_warm_loss: If True, proceed with warm DB rebuild even if data loss

    Returns:
        JSON dict with manifest (actions and metadata) or error
    """
    from bathos.repair import repair as _repair

    cat_dir = _get_catalog_dir(catalog_dir)
    effective_dry_run = False if apply else dry_run
    try:
        manifest = _repair(
            catalog_dir=cat_dir,
            tier=tier,
            dry_run=effective_dry_run,
            acknowledge_warm_loss=acknowledge_warm_loss,
        )
        manifest_dict = {
            "run_ts": manifest.run_ts,
            "catalog_dir": manifest.catalog_dir,
            "dry_run": manifest.dry_run,
            "tier": manifest.tier,
            "actions": [vars(a) for a in manifest.actions],
            "warnings": manifest.warnings,
            "action_count": len(manifest.actions),
        }
        return manifest_dict
    except SystemExit as e:
        # repair() raises SystemExit(1) when warm rebuild needed but not acknowledged
        return {
            "error": "Warm database rebuild required but not acknowledged",
            "exit_code": e.code,
            "actions": [],
            "warnings": [],
        }


@cisternal.tool(registry="bathos", name="repair")
@traced_tool
@require_write_token
async def mcp_repair_tool(
    catalog_dir: str | None = None,
    tier: str = "all",
    dry_run: bool = True,
    apply: bool = False,
    acknowledge_warm_loss: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Run catalog repair. dry_run=True (default) is safe; pass apply=True or dry_run=False to apply.

    Pass acknowledge_warm_loss=True only when warm-tier data loss is acceptable.

    Args:
        catalog_dir: Catalog directory (empty = use default)
        tier: Repair scope: 'cool', 'warm', 'archive', or 'all'
        dry_run: If True (default), plan actions without executing
        apply: If True, execute repair actions (overrides dry_run)
        acknowledge_warm_loss: If True, proceed with warm DB rebuild even if data loss

    Returns:
        JSON dict with manifest (actions and metadata) or error

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) — including
    for dry_run=True scans, since the same tool can also apply real changes.
    """
    return repair_tool(
        catalog_dir=catalog_dir,
        tier=tier,
        dry_run=dry_run,
        apply=apply,
        acknowledge_warm_loss=acknowledge_warm_loss,
    )


@cisternal.tool(registry="bathos-cli", name="doctor", cli_name="doctor")
def doctor_tool(
    fix_ignores: bool = False,
    dry_run: bool = False,
    ignore_outputs: bool = False,
    project_root: str = "",
    clock: bool = False,
) -> dict:
    """Inspect `.bth/` ignore hygiene and optionally repair `.git/info/exclude`.

    ``--clock`` also samples the wall clock for 10 s and reports a step. Opt-in, because of the wait.
    """
    import duckdb

    from bathos.doctor import run_doctor
    from bathos.runlog.migrate import missing_supersessions

    root = _resolve_project_root(project_root or None)
    result = run_doctor(
        fix_ignores=fix_ignores,
        dry_run=dry_run,
        ignore_outputs=ignore_outputs,
        project_root=root,
    )
    if clock:
        from bathos.run_clock import check_clock

        result["clock"] = check_clock()
        if not result["clock"]["steady"]:
            result["ok"] = result["validation_ok"] = False
    try:
        missing = missing_supersessions(_get_catalog_dir(None))
    except (duckdb.Error, OSError) as exc:
        result["supersession_warning"] = (
            f"could not check for supersessions lost at cut-over: {exc}"
        )
        return result
    if missing:
        result["missing_supersessions"] = missing
        result["supersession_warning"] = (
            f"{missing} supersession(s) declared before `bth migrate --to-log` are not in the run "
            "log, so the runs they replace are listed again. Restore them with: "
            "bth migrate --import-legacy (--dry-run previews it)."
        )
    return result


@cisternal.tool(registry="bathos", name="doctor")
@traced_tool
@require_write_token
async def mcp_doctor_tool(
    fix_ignores: bool = False,
    dry_run: bool = False,
    ignore_outputs: bool = False,
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Inspect `.bth/` ignore hygiene and optionally repair `.git/info/exclude`.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return doctor_tool(
        fix_ignores=fix_ignores,
        dry_run=dry_run,
        ignore_outputs=ignore_outputs,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="migrate_to_log")
@traced_tool
@require_write_token
async def mcp_migrate_to_log_tool(
    catalog_dir: str = "",
    force: bool = False,
    accept_residual: str = "",
    import_legacy: bool = False,
    dry_run: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """`bth migrate --to-log` (Migration steps 0-4): the project-local run
    log cut-over. `import_legacy=True` instead runs the post-cut-over
    `--import-legacy` re-import (AC-23; refused before cut-over). `dry_run=
    True` previews steps 1-3's residual report with no data FILES written
    anywhere (status `dry_run`; see `MigrateToLogResult.dry_run`'s
    docstring — the empty `writers.lock` mutex file may still be created) —
    rejected together with `accept_residual`.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) — this
    can mutate the real catalog (pulls remotes, reaps, and can rename
    bathos.db to bathos.db.frozen) unless dry_run=True, in which case it
    writes no data files (only the empty writers.lock mutex, if absent) but
    still requires the token, like every other write-verb tool that also has
    a dry-run mode (e.g. repair_tool).

    Args:
        catalog_dir: Catalog directory (empty = use default)
        force: Proceed past a squeue/submit-record conflict instead of refusing
        accept_residual: sha256 of a previously-reviewed residual report; proceeds to
            the switch only if a fresh run reproduces that exact hash
        import_legacy: Run `--import-legacy` instead of `--to-log`
        dry_run: Preview the residual report with no data files written anywhere
            (the empty writers.lock mutex may still be created); incompatible
            with accept_residual (there is nothing to accept a residual report for)

    Returns:
        Dict form of `MigrateToLogResult` (status, attempt, report_path,
        report_sha256, residual_lines, unclassified, missing_project_ids,
        foreign_catalogs, conflicting_jobs, locked_source, would_pull,
        detail). `status="foreign_catalogs"` (checked before
        `missing_project_ids`'s dry-run branch, so a dry run reports it
        too) means at least one registered root still sets `[project]
        catalog_dir` to somewhere other than `catalog_dir` -- consolidate
        each with `consolidate_catalog` (below) before retrying.
    """
    import dataclasses

    from bathos.runlog.migrate import import_legacy_post_cutover, migrate_to_log

    cat_dir = _get_catalog_dir(catalog_dir or None)
    if import_legacy:
        # #6527: dry_run used to be dropped here too, so a preview imported for real.
        result = import_legacy_post_cutover(cat_dir, dry_run=dry_run)
    else:
        result = migrate_to_log(
            cat_dir,
            force=force,
            accept_residual=accept_residual or None,
            dry_run=dry_run,
        )
    return dataclasses.asdict(result)


def consolidate_catalog_tool(
    root: str,
    catalog_dir: str = "",
    dry_run: bool = False,
    source_catalog: str = "",
) -> dict:
    """`bth migrate --consolidate-catalog <root>`: additively copies a
    registered root's foreign `[project] catalog_dir` (`runs/`,
    `campaigns/`, `submits/`, `reaped/`, `sidecars/`, `anchors/`, `ledger/`,
    `blast_radius/`, `archived_items/` only) into the catalog being
    migrated. Never modifies `root`'s catalog. `dry_run=True` computes the
    identical plan and counts without writing anything.

    The result's `status` is `"ok"` only when the run is fully clean;
    `"needs_review"` means the additive copy still ran (when `dry_run` is
    False) but `conflicts` or `unplaceable` is non-empty and needs a human
    look before `bth migrate --to-log` is retried. Procedure: consolidate ->
    remove `catalog_dir` from that root's `.bth.toml` and commit -> call this
    tool again with `source_catalog` set (the key is now gone, so there is
    nothing left in `.bth.toml` to resolve) and confirm it copies 0 files
    with `status == "ok"` -> only then retry `--to-log`.

    Args:
        root: Path to the registered root whose `.bth.toml` sets an explicit
            `[project] catalog_dir`.
        catalog_dir: The destination catalog directory (empty = use default)
        dry_run: If True, compute the plan without writing
        source_catalog: Explicit source catalog path to use when `root`'s
            `.bth.toml` no longer has an explicit `[project] catalog_dir`
            (the second pass of the procedure above).

    Returns:
        Dict form of `ConsolidateResult` (status, applied, copied,
        already_present, already_present_differs, already_present_differs_count,
        conflicts, conflict_paths, unplaceable, skipped_unknown, per_subtree,
        detail), or `{"error": ...}` if `root` has no explicit `catalog_dir`
        to consolidate and no `source_catalog` override was given.
    """
    import dataclasses

    from bathos.runlog.migrate import consolidate_project_catalog, explicit_catalog_dir

    root_path = _normalize_root_arg(root)
    if root_path is None:
        raise MissingConfigError(
            "root must be an explicit non-empty project path ('.' and '' are rejected)."
        )
    root_path = root_path.expanduser().resolve()
    source = explicit_catalog_dir(root_path)
    if source is None:
        if source_catalog:
            source = Path(source_catalog).expanduser()
        else:
            return {
                "error": (
                    f"{root_path}'s .bth.toml has no explicit [project] catalog_dir; "
                    "nothing to consolidate (pass source_catalog to re-run consolidation "
                    "a second time after the key has already been removed)"
                )
            }
    cat_dir = _get_catalog_dir(catalog_dir or None)
    result = consolidate_project_catalog(source, cat_dir, apply=not dry_run)
    return dataclasses.asdict(result)


@cisternal.tool(registry="bathos", name="consolidate_catalog")
@traced_tool
@require_write_token
async def mcp_consolidate_catalog_tool(
    root: str,
    catalog_dir: str = "",
    dry_run: bool = False,
    source_catalog: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """MCP wrapper for `consolidate_catalog_tool` — see its docstring.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841) — this
    can write into the real catalog (the destination) unless dry_run=True,
    like every other write-verb tool that also has a dry-run mode.

    Args:
        root: Path to the registered root whose `.bth.toml` sets an explicit
            `[project] catalog_dir`.
        catalog_dir: The destination catalog directory (empty = use default)
        dry_run: If True, compute the plan without writing
        source_catalog: Explicit source catalog path to use when `root`'s
            `.bth.toml` no longer has an explicit `[project] catalog_dir`
            (the second pass of the consolidate-then-remove-key procedure).

    Returns:
        Dict form of `ConsolidateResult`, or `{"error": ...}`.
    """
    return consolidate_catalog_tool(
        root=root, catalog_dir=catalog_dir, dry_run=dry_run, source_catalog=source_catalog
    )


# ============================================================================
# Wire the "bathos" registry snapshot onto the FastMCP server.
#
# Must run after every @cisternal.tool registration above (C6 snapshot
# semantics: cisternal.wire() only sees tools registered before this call).
# `expected=` lists every tool name so a missing/misspelled registration
# raises CisternalWireError at import time instead of silently dropping a
# tool. Telemetry and error-shaping remain owned by @traced_tool — no
# CisternalMiddleware is installed on `app`, so wire()'s own zero-telemetry
# passthrough invariant is a no-op here, not a behavior change from the
# previous @app.tool(...) registrations.
# ============================================================================


# ── rule-card corpus (mirrors `bth ref`) ─────────────────────────────────────


@cisternal.tool(registry="bathos-cli", name="reference_list", cli_group="ref", cli_name="list")
def reference_list_tool() -> dict:
    """List every rule card in the shipped corpus.

    Returns {'ok': True, 'cards': [{id, title, severity, domain, source_check,
    has_applies_when}], 'errors': [...]}.
    """
    from bathos.corpus import load_corpus

    load = load_corpus()
    return {
        "ok": True,
        "cards": [
            {
                "id": c.id,
                "title": c.title,
                "severity": c.severity,
                "domain": c.domain,
                "source_check": c.source_check,
                "has_applies_when": bool(c.applies_when),
            }
            for c in load.cards
        ],
        "errors": [{"path": str(p), "error": e} for p, e in load.errors],
    }


@cisternal.tool(registry="bathos-cli", name="reference_get", cli_group="ref", cli_name="show")
def reference_get_tool(card_id: str) -> dict:
    """Fetch one rule card by id, including its markdown body."""
    from bathos.corpus import CorpusError, get_card

    try:
        card = get_card(card_id)
    except CorpusError as e:
        return {"ok": False, "error": str(e), "error_code": "not_found"}

    return {
        "ok": True,
        "card": {
            "id": card.id,
            "title": card.title,
            "severity": card.severity,
            "domain": card.domain,
            "source_check": card.source_check,
            "applies_when": card.applies_when,
            "tags": list(card.tags),
            "see_also": list(card.see_also),
            "body": card.body,
        },
    }


@cisternal.tool(registry="bathos-cli", name="reference_search", cli_group="ref", cli_name="search")
def reference_search_tool(query: str) -> dict:
    """Substring search over card id, title, tags and body."""
    from bathos.corpus import search_cards

    hits = search_cards(query)
    return {
        "ok": True,
        "query": query,
        "count": len(hits),
        "cards": [
            {"id": c.id, "title": c.title, "severity": c.severity, "domain": c.domain} for c in hits
        ],
    }


@cisternal.tool(
    registry="bathos-cli", name="reference_applicable", cli_group="ref", cli_name="applicable"
)
def reference_applicable_tool(script: str, catalog_dir: str | None = None) -> dict:
    """Evaluate every card's applies_when against a script's sidecar.

    `unevaluable` is always returned alongside `fired`: a card that could NOT be checked must
    never be indistinguishable from one that was checked and did not match.
    """
    from bathos.corpus import applicable_cards, build_context

    ctx = build_context(Path(script), Path(catalog_dir) if catalog_dir else _get_catalog_dir())
    fired, unevaluable = applicable_cards(ctx)
    return {
        "ok": True,
        "script": script,
        "context": ctx,
        "fired": [
            {"id": c.id, "title": c.title, "severity": c.severity, "source_check": c.source_check}
            for c in fired
        ],
        "unevaluable": [{"id": c.id, "error": e} for c, e in unevaluable],
    }


@cisternal.tool(registry="bathos")
@traced_tool
async def reference_list() -> dict:
    """List every rule card in the shipped corpus.

    Returns {'ok': True, 'cards': [{id, title, severity, domain, source_check,
    has_applies_when}], 'errors': [...]}.
    """
    return reference_list_tool()


@cisternal.tool(registry="bathos")
@traced_tool
async def reference_get(card_id: str) -> dict:
    """Fetch one rule card by id, including its markdown body."""
    return reference_get_tool(card_id)


@cisternal.tool(registry="bathos")
@traced_tool
async def reference_search(query: str) -> dict:
    """Substring search over card id, title, tags and body."""
    return reference_search_tool(query)


@cisternal.tool(registry="bathos")
@traced_tool
async def reference_applicable(script: str, catalog_dir: str | None = None) -> dict:
    """Evaluate every card's applies_when against a script's sidecar.

    `unevaluable` is always returned alongside `fired`: a card that could NOT be checked must
    never be indistinguishable from one that was checked and did not match.
    """
    return reference_applicable_tool(script, catalog_dir=catalog_dir)


# ---------------------------------------------------------------------------
# Step-Back Reviews & Escalation Subsystem (spec 261027 Section 7.1)
# ---------------------------------------------------------------------------


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_status(
    campaign_id: str,
    verbose: bool = False,
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Query current step-back review and escalation status for a campaign."""
    from bathos.stepback.engine import get_stepback_status

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return get_stepback_status(
        campaign_id=campaign_id,
        catalog_dir=cat_dir,
        verbose=verbose,
        workspace_root=ws,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_trigger(
    campaign_id: str,
    window: int = 5,
    dry_run: bool = False,
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Evaluate event triggers for a campaign and report active triggers (no dispatch ticket)."""
    from bathos.stepback.engine import run_stepback_triggers

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return run_stepback_triggers(
        campaign_id=campaign_id,
        catalog_dir=cat_dir,
        window=window,
        dry_run=dry_run,
        workspace_root=ws,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_run(
    campaign_id: str,
    window: int = 5,
    dry_run: bool = False,
    mode: str = "auto",
    reviewer_id: str | None = None,
    json_format: bool = False,
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Evaluate triggers and dispatch a reviewer, minting a server-side dispatch ticket.

    The returned ``dispatch_ticket_id`` / ``dispatched_at`` are server-minted; pass
    ``dispatch_ticket_id`` to ``stepback_record`` so the review's dispatch time and reviewer
    attribution are bound to this ticket rather than to caller-supplied claims.
    """
    from bathos.stepback.engine import dispatch_stepback_run

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return dispatch_stepback_run(
        campaign_id,
        mode=mode,
        reviewer_id=reviewer_id,
        window=window,
        dry_run=dry_run,
        workspace_root=ws,
        catalog_dir=cat_dir,
        json_format=json_format,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_record(
    campaign_id: str,
    path_kind: str = "rubric",
    rubric_id: str | None = None,
    scores: dict[str, int] | None = None,
    mode: str | None = None,
    narrative: dict[str, str] | None = None,
    evidence: list[str] | None = None,
    reviewer_id: str | None = None,
    reviewer_kind: str = "agent",
    recommendation: str | None = None,
    dissents: list[dict[str, Any]] | None = None,
    input_snapshot_sha256: str | None = None,
    dispatched_at: str | None = None,
    rationales: dict[str, str] | None = None,
    dispatch_ticket_id: str | None = None,
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Execute and record a full step-back review.

    Path A (rubric/hybrid) requires a non-empty per-dimension ``rationales`` entry and at
    least two campaign-resolvable citations whenever the campaign has member runs.
    """
    from bathos.stepback.engine import record_stepback_review

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    # `strict_evidence` is an internal-only fixture override and is deliberately not a tool arg.
    return record_stepback_review(
        campaign_id=campaign_id,
        path_kind=path_kind,
        rubric_id=rubric_id,
        scores=scores,
        mode=mode,
        narrative=narrative,
        evidence=evidence,
        reviewer_id=reviewer_id,
        reviewer_kind=reviewer_kind,
        recommendation=recommendation,
        dissents=dissents,
        input_snapshot_sha256=input_snapshot_sha256,
        catalog_dir=cat_dir,
        dispatched_at=dispatched_at,
        rationales=rationales,
        dispatch_ticket_id=dispatch_ticket_id,
        workspace_root=ws,
        force_agent=True,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_review(
    campaign_id: str,
    path_kind: str = "rubric",
    rubric_id: str | None = None,
    scores: dict[str, int] | None = None,
    mode: str | None = None,
    narrative: dict[str, str] | None = None,
    evidence: list[str] | None = None,
    reviewer_id: str | None = None,
    reviewer_kind: str = "agent",
    recommendation: str | None = None,
    dissents: list[dict[str, Any]] | None = None,
    input_snapshot_sha256: str | None = None,
    dispatched_at: str | None = None,
    rationales: dict[str, str] | None = None,
    dispatch_ticket_id: str | None = None,
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Execute and record a full step-back review (alias for stepback_record)."""
    return await stepback_record(
        campaign_id=campaign_id,
        path_kind=path_kind,
        rubric_id=rubric_id,
        scores=scores,
        mode=mode,
        narrative=narrative,
        evidence=evidence,
        reviewer_id=reviewer_id,
        reviewer_kind=reviewer_kind,
        recommendation=recommendation,
        dissents=dissents,
        input_snapshot_sha256=input_snapshot_sha256,
        dispatched_at=dispatched_at,
        rationales=rationales,
        dispatch_ticket_id=dispatch_ticket_id,
        workspace_root=workspace_root,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_escalate(
    campaign_id: str,
    target_level: int,
    reason: str,
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Escalate a campaign to a target level."""
    from bathos.stepback.engine import escalate_stepback

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return escalate_stepback(
        campaign_id=campaign_id,
        target_level=target_level,
        reason=reason,
        catalog_dir=cat_dir,
        workspace_root=ws,
        opened_by_kind="agent",
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_show(
    campaign_id: str | None = None,
    review_id: str | None = None,
    json_format: bool = False,
    format: str = "json",
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Show details of a step-back review or campaign reviews."""
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    if format == "brief":
        if not campaign_id:
            from bathos.errors import StepBackInvalidSchemaError

            raise StepBackInvalidSchemaError("campaign_id is required when format='brief'")
        from bathos.stepback.brief import render_advisor_brief

        brief_md = render_advisor_brief(
            campaign_id=campaign_id, catalog_dir=cat_dir, workspace_root=ws
        )
        res: dict[str, Any] = {
            "ok": True,
            "campaign_id": campaign_id,
            "brief_markdown": brief_md,
            "format": "brief",
        }
        if json_format:
            res["json"] = json.dumps(res, indent=2, default=str)
        return res

    from bathos.stepback.engine import show_stepback

    res = show_stepback(
        campaign_id=campaign_id,
        review_id=review_id,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )
    if json_format:
        res["json"] = json.dumps(res, indent=2, default=str)
    return res


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_list(
    campaign_id: str | None = None,
    status: str | None = None,
    catalog_dir: str | None = None,
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """List step-back reviews and escalations across the catalog with optional filters."""
    from bathos.stepback.engine import list_stepback

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return list_stepback(
        campaign_id=campaign_id or None,
        status=status or None,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_resolve(
    campaign_id: str | None = None,
    escalation_id: str | None = None,
    deescalate_to: int = 0,
    note: str = "",
    pivot: bool = False,
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Resolve or de-escalate an active campaign escalation.

    INVIOLABLE HUMAN CHAIR INVARIANCE:
    In FastMCP, callers are autonomous agents. Any attempt to resolve Level 3
    is strictly and unconditionally refused; this tool exposes no chair token or
    human-chair override, and ``strict_agent_refusal`` is always True.

    ``pivot=True`` anchors the campaign's pivot (``pivot_anchor_run_id``) at its latest
    member run when the hold is resolved.
    """
    from bathos.stepback.engine import resolve_stepback

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    return resolve_stepback(
        campaign_id=campaign_id,
        escalation_id=escalation_id,
        deescalate_to=deescalate_to,
        note=note,
        pivot=pivot,
        catalog_dir=cat_dir,
        workspace_root=ws,
        strict_agent_refusal=True,
    )


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_brief(
    campaign_id: str,
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Render an advisor-ready 8-section Markdown brief and project status entry."""
    from bathos.stepback.brief import format_project_status_entry, render_advisor_brief

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_arg = _get_catalog_dir(catalog_dir or None, project_root=ws)
    brief_md = render_advisor_brief(campaign_id=campaign_id, catalog_dir=cat_arg, workspace_root=ws)
    status_entry = format_project_status_entry(
        campaign_id=campaign_id,
        catalog_dir=cat_arg,
        include_nominal=True,
        workspace_root=ws,
    )
    advisor_status_entry = format_project_status_entry(
        campaign_id=campaign_id,
        catalog_dir=cat_arg,
        include_nominal=False,
        workspace_root=ws,
    )
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "brief_markdown": brief_md,
        "project_status_entry": status_entry,
        "advisor_status_entry": advisor_status_entry,
    }


@cisternal.tool(registry="bathos")
@traced_tool
async def stepback_snooze(
    campaign_id: str,
    trigger_name: str = "",
    trigger: str | None = None,
    runs_window: int = 5,
    runs: int | None = None,
    epoch_hours: float = 24.0,
    rationale: str = "",
    reviewer_id: str | None = None,
    workspace_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Snooze/acknowledge a step-back event trigger for a bounded run and epoch window."""
    from bathos.errors import StepBackInvalidSchemaError
    from bathos.stepback.engine import snooze_stepback_trigger

    eff_trigger = trigger or trigger_name
    if not eff_trigger:
        raise StepBackInvalidSchemaError("Either trigger_name or trigger must be provided")

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    eff_runs = runs if runs is not None else runs_window

    return snooze_stepback_trigger(
        campaign_id=campaign_id,
        trigger_name=eff_trigger,
        runs_window=eff_runs,
        epoch_hours=epoch_hours,
        rationale=rationale,
        reviewer_id=reviewer_id,
        catalog_dir=cat_dir,
        workspace_root=ws,
    )


# ---------------------------------------------------------------------------
# Project Charter MCP Tools (spec 261104, slice 1)
# ---------------------------------------------------------------------------


@cisternal.tool(registry="bathos")
@traced_tool
async def charter_status(
    project_root: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Query current confirmation status for the project charter."""
    from bathos.charter import status

    root = _resolve_live_workspace_root(project_root)
    cat_p = Path(catalog_dir) if catalog_dir else None
    res = status(root, catalog_dir=cat_p)
    return {"ok": True, **res}


@cisternal.tool(registry="bathos")
@traced_tool
async def charter_draft(
    project_root: str | None = None,
) -> dict:
    """Generate a proposal draft at .bth/charter.draft.toml."""
    from bathos.charter import draft

    root = _resolve_live_workspace_root(project_root)
    draft_path = draft(root)
    return {
        "ok": True,
        "draft_path": str(draft_path),
        "note": "A draft has no standing until it is copied to .bth/charter.toml and confirmed.",
    }


@cisternal.tool(registry="bathos")
@traced_tool
async def charter_pivot(
    reason: str,
    dispositions: dict[str, str],
    retired_reasons: dict[str, str] | None = None,
    cheapest_next_test: str = "none_pending",
    project_root: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Execute purpose ledger pivot, reaffirming or retiring all live purposes."""
    from bathos.charter import pivot
    from bathos.errors import CharterInvalidError

    typed_dispositions: dict[str, Literal["reaffirm", "retire"]] = {}
    for pid, disp in dispositions.items():
        if disp == "reaffirm":
            typed_dispositions[pid] = "reaffirm"
        elif disp == "retire":
            typed_dispositions[pid] = "retire"
        else:
            raise CharterInvalidError(
                f"Disposition for purpose '{pid}' must be 'reaffirm' or 'retire', got '{disp}'"
            )

    root = _resolve_live_workspace_root(project_root)
    cat_p = Path(catalog_dir) if catalog_dir else None
    res = pivot(
        root,
        reason=reason,
        dispositions=typed_dispositions,
        retired_reasons=retired_reasons,
        cheapest_next_test=cheapest_next_test,
        catalog_dir=cat_p,
    )
    return {
        "ok": True,
        "message": "Pivot recorded",
        **res,
    }


@cisternal.tool(registry="bathos")
@traced_tool
async def charter_confirm(
    project_root: str | None = None,
    amend_mandate: bool = False,
    chair_token: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Confirm the project charter in .bth/charter.toml.

    HUMAN CHAIR INVARIANCE:
    In FastMCP, callers are autonomous agents. Any attempt to confirm a charter
    via MCP is strictly and unconditionally refused.
    """
    _ = (project_root, amend_mandate, chair_token, catalog_dir)
    from bathos.errors import CharterAgentConfirmRefusedError

    raise CharterAgentConfirmRefusedError(
        "Charter confirmation is strictly human-only; autonomous agents calling via MCP are unconditionally refused."
    )


# ---------------------------------------------------------------------------
# Bearings MCP Tools (spec 261104, slice 2)
# ---------------------------------------------------------------------------


@cisternal.tool(registry="bathos")
@traced_tool
async def bearings_packet(
    out: str,
    since: str,
    until: str,
    ref: str = "HEAD",
    project: str | None = None,
    charter_files: list[str] | None = None,
    backlog_titles: str | None = None,
    reachable_only: bool = False,
    max_bytes: int = 600000,
    project_root: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Build the deterministic blind packet for a bearings reader into an empty directory.

    A packet over max_bytes is cut by moving since later until it fits (0 turns the budget off).
    """
    from bathos.bearings.packet import build_packet_within_budget

    root = _resolve_live_workspace_root(project_root)
    res = build_packet_within_budget(
        root,
        out=Path(out),
        since=since,
        until=until,
        max_bytes=max_bytes,
        ref=ref,
        project=project,
        charter_file=charter_files,
        backlog_titles=backlog_titles,
        reachable_only=reachable_only,
        catalog_dir=Path(catalog_dir) if catalog_dir else None,
    )
    return {"ok": True, **res}


@cisternal.tool(registry="bathos")
@traced_tool
async def bearings_record(
    reading_file: str,
    packet_dir: str,
    project_root: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Record a blind reader's cited reading; every purpose needs 2 resolvable citations."""
    from bathos.bearings.reading import record_reading

    root = _resolve_live_workspace_root(project_root)
    res = record_reading(
        root,
        reading_file=Path(reading_file),
        packet_dir=Path(packet_dir),
        catalog_dir=Path(catalog_dir) if catalog_dir else None,
    )
    return {"ok": True, **res}


@cisternal.tool(registry="bathos")
@traced_tool
async def bearings_compare(
    reading_id: str,
    mapping_file: str,
    project_root: str | None = None,
    catalog_dir: str | None = None,
) -> dict:
    """Compare a recorded reading with the confirmed charter using a different agent's mapping."""
    from bathos.bearings.reading import compare_reading

    root = _resolve_live_workspace_root(project_root)
    res = compare_reading(
        root,
        reading_id=reading_id,
        mapping_file=Path(mapping_file),
        catalog_dir=Path(catalog_dir) if catalog_dir else None,
    )
    return {"ok": True, **res}


# ---------------------------------------------------------------------------
# Exploratory Observations & Appraisals (spec 261015, S3)
# ---------------------------------------------------------------------------


@cisternal.tool(registry="bathos-cli", name="observe", cli_name="observe")
def observe_tool(
    run_id: str = "",
    text: str = "",
    figure: str = "",
    tags: list[str] | None = None,
    ref: str = "",
    locator: str = "",
    claim: str = "",
    quote: str = "",
    value_provenance: str = "",
    disposition: str = "",
    bears_on: str = "",
    uses_as: str = "",
    appraisal: list[str] | None = None,
    supersedes: str = "",
    origin: str = "",
    agent_session: str = "",
    status_of: str = "",
    status: str = "",
    reason: str = "",
    show: str = "",
    list_all: bool = False,
    unappraised_only: bool = False,
    json_output: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Record a run-backed or run-less observation, update status, or inspect observations."""
    from bathos.observations import (
        ObservationNotFoundError,
        create_observation,
        get_observation,
        get_observation_status_history,
        list_observations,
        update_observation_status,
    )

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)

    if show:
        obs = get_observation(show, catalog_dir=cat_dir)
        if obs is None:
            raise ObservationNotFoundError(f"Observation not found: {show!r}")
        history = [h.to_dict() for h in get_observation_status_history(obs.id, catalog_dir=cat_dir)]
        out: dict[str, Any] = {
            "ok": True,
            "observation": obs.to_dict(),
            "status_history": history,
        }
        if not json_output:
            out["message"] = (
                f"{obs.id} [{obs.status}] "
                + (f"run={obs.run_id[:8]}" if obs.run_id else f"ref={obs.ref} ({obs.locator})")
                + f": {obs.text}"
            )
        return out

    if list_all:
        rows = [
            o.to_dict()
            for o in list_observations(
                run_id=run_id or None,
                ref=ref or None,
                status=status or None,
                unappraised_only=unappraised_only,
                catalog_dir=cat_dir,
            )
        ]
        out = {"ok": True, "observations": rows, "count": len(rows)}
        if not json_output:
            out["message"] = (
                "\n".join(
                    f"{r['id']} [{r['status']}] "
                    + (f"run={r['run_id'][:8]}" if r["run_id"] else f"ref={r['ref']}")
                    + (" (unappraised)" if r["unappraised"] else "")
                    + f": {r['text']}"
                    for r in rows
                )
                if rows
                else "No observations found."
            )
        return out

    if status_of:
        if not status:
            return {"error": "--status is required with --status-of"}
        st_rec = update_observation_status(
            status_of,
            status,
            reason=reason,
            agent_session=agent_session,
            project_root=ws,
            catalog_dir=cat_dir,
        )
        out = {"ok": True, "status_record": st_rec.to_dict()}
        if not json_output:
            out["message"] = f"Updated observation {st_rec.obs_id} status to {st_rec.status}"
        return out

    obs = create_observation(
        run_id=run_id,
        text=text,
        figure=figure,
        tags=tags,
        ref=ref,
        locator=locator,
        claim=claim,
        quote=quote,
        value_provenance=value_provenance,
        disposition=disposition,
        bears_on=bears_on,
        uses_as=uses_as,
        appraisal_ids=appraisal,
        supersedes=supersedes,
        origin=origin,
        agent_session=agent_session,
        project_root=ws,
        catalog_dir=cat_dir,
    )
    out = {"ok": True, "observation": obs.to_dict()}
    if not json_output:
        target = f"run={obs.run_id[:8]}" if obs.run_id else f"ref={obs.ref} ({obs.locator})"
        unappr_note = ", unappraised=true" if obs.unappraised else ""
        out["message"] = (
            f"Recorded observation {obs.id} ({target}, status={obs.status}{unappr_note})"
        )
    return out


observe_tool.__annotations__["list_all"] = Annotated[bool, cyclopts.Parameter(name="--list")]
observe_tool.__annotations__["json_output"] = Annotated[bool, cyclopts.Parameter(name="--json")]


@cisternal.tool(registry="bathos", name="observe")
@traced_tool
@require_write_token
async def mcp_observe_tool(
    run_id: str = "",
    text: str = "",
    figure: str = "",
    tags: list[str] | None = None,
    ref: str = "",
    locator: str = "",
    claim: str = "",
    quote: str = "",
    value_provenance: str = "",
    disposition: str = "",
    bears_on: str = "",
    uses_as: str = "",
    appraisal: list[str] | None = None,
    supersedes: str = "",
    origin: str = "",
    agent_session: str = "",
    status_of: str = "",
    status: str = "",
    reason: str = "",
    show: str = "",
    list_all: bool = False,
    unappraised_only: bool = False,
    json_output: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record a run-backed or run-less observation, update status, or inspect observations."""
    is_write = not (show or list_all or status_of)
    eff_origin = origin or ("agent" if is_write else "")
    return observe_tool(
        run_id=run_id,
        text=text,
        figure=figure,
        tags=tags,
        ref=ref,
        locator=locator,
        claim=claim,
        quote=quote,
        value_provenance=value_provenance,
        disposition=disposition,
        bears_on=bears_on,
        uses_as=uses_as,
        appraisal=appraisal,
        supersedes=supersedes,
        origin=eff_origin,
        agent_session=agent_session,
        status_of=status_of,
        status=status,
        reason=reason,
        show=show,
        list_all=list_all,
        unappraised_only=unappraised_only,
        json_output=json_output,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos-cli", name="appraise", cli_name="appraise")
def appraise_tool(
    ref: str = "",
    locator: str = "",
    file: str = "",
    payload: str = "",
    appraiser_session: str = "",
    appraiser_agent_id: str = "",
    appraiser_kind: str = "",
    show: str = "",
    list_all: bool = False,
    use_tier: bool = False,
    value_provenance: str = "",
    citing_session: str = "",
    other_labels: bool = False,
    json_output: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Record a structured citation/claim appraisal, inspect appraisals, or compute use_tier."""
    from bathos.appraisal import (
        AppraisalNotFoundError,
        compute_use_tier,
        create_appraisal,
        get_appraisal,
        list_appraisals,
        summarize_other_labels,
    )

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    eff_file: str | None = None
    if file:
        fp = Path(file)
        eff_file = str(fp if fp.is_absolute() else (ws / fp).resolve())

    if show:
        rec = get_appraisal(show, catalog_dir=cat_dir)
        if rec is None:
            raise AppraisalNotFoundError(f"Appraisal not found: {show!r}")
        out: dict[str, Any] = {"ok": True, "appraisal": rec.to_dict()}
        if not json_output:
            out["message"] = (
                f"{rec.id} ref={rec.ref} depth={rec.read_depth} "
                f"for={len(rec.for_entries)} against={len(rec.against_entries)}"
            )
        return out

    if other_labels:
        summary = summarize_other_labels(catalog_dir=cat_dir)
        out = {"ok": True, "other_labels": summary, "count": len(summary)}
        if not json_output:
            out["message"] = (
                "\n".join(
                    f"{row['side']}: {row['other_label']} ({row['count']})" for row in summary
                )
                if summary
                else "No 'other' appraisal labels recorded."
            )
        return out

    if use_tier:
        if not ref:
            return {"error": "--ref is required with --use-tier"}
        all_apprs = list_appraisals(catalog_dir=cat_dir)
        matching = [a for a in all_apprs if a.ref == ref and (not locator or a.locator == locator)]
        lookup = {a.id: a for a in all_apprs}
        eff_citing = citing_session or (
            os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("BTH_AGENT_SESSION") or None
        )
        tier_res = compute_use_tier(
            matching,
            value_provenance=value_provenance,
            citing_session=eff_citing,
            lookup_appraisals=lookup,
        )
        out = {"ok": True, "ref": ref, **tier_res.to_dict()}
        if not json_output:
            out["message"] = (
                f"use_tier={tier_res.use_tier or 'unappraised'} "
                f"(appraisals={tier_res.appraisal_count}, independence={tier_res.independence_verified})"
            )
        return out

    if list_all:
        rows = [
            a.to_dict()
            for a in list_appraisals(
                ref=ref or None,
                locator=locator or None,
                catalog_dir=cat_dir,
            )
        ]
        out = {"ok": True, "appraisals": rows, "count": len(rows)}
        if not json_output:
            out["message"] = (
                "\n".join(
                    f"{r['id']} ref={r['ref']} depth={r['read_depth']} appraiser={r['appraiser']}"
                    for r in rows
                )
                if rows
                else "No appraisals found."
            )
        return out

    rec = create_appraisal(
        ref=ref,
        locator=locator,
        file=eff_file,
        payload=payload or None,
        appraiser_session=appraiser_session,
        appraiser_agent_id=appraiser_agent_id,
        appraiser_kind=appraiser_kind,
        project_root=ws,
        catalog_dir=cat_dir,
    )
    out = {"ok": True, "appraisal": rec.to_dict()}
    if not json_output:
        out["message"] = (
            f"Recorded appraisal {rec.id} (ref={rec.ref}, read_depth={rec.read_depth}, "
            f"sha256={rec.payload_sha256[:12]})"
        )
    return out


appraise_tool.__annotations__["list_all"] = Annotated[bool, cyclopts.Parameter(name="--list")]
appraise_tool.__annotations__["json_output"] = Annotated[bool, cyclopts.Parameter(name="--json")]


@cisternal.tool(registry="bathos", name="appraise")
@traced_tool
@require_write_token
async def mcp_appraise_tool(
    ref: str = "",
    locator: str = "",
    file: str = "",
    payload: dict[str, Any] | str | None = None,
    appraiser_session: str = "",
    appraiser_agent_id: str = "",
    appraiser_kind: str = "",
    show: str = "",
    list_all: bool = False,
    use_tier: bool = False,
    value_provenance: str = "",
    citing_session: str = "",
    other_labels: bool = False,
    json_output: bool = False,
    project_root: str = "",
    catalog_dir: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record a structured citation/claim appraisal, inspect appraisals, or compute use_tier."""
    payload_str = json.dumps(payload) if isinstance(payload, dict) else (payload or "")
    return appraise_tool(
        ref=ref,
        locator=locator,
        file=file,
        payload=payload_str,
        appraiser_session=appraiser_session,
        appraiser_agent_id=appraiser_agent_id,
        appraiser_kind=appraiser_kind,
        show=show,
        list_all=list_all,
        use_tier=use_tier,
        value_provenance=value_provenance,
        citing_session=citing_session,
        other_labels=other_labels,
        json_output=json_output,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


def parity_register_tool(
    declaration_path: str = "",
    result_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    campaign_id: str = "",
    grade_run_id: str = "",
    project_root: str = "",
    record: str = "",
) -> dict:
    """Validate, verify (``grade --verify``), and durably anchor a parity record (WP04)."""
    from bathos.parity.portable import not_checked_lines
    from bathos.parity.record_config import resolve_record_options
    from bathos.parity.register import register_parity_record

    ws = _require_project_root(project_root)
    resolved = resolve_record_options(
        record or None,
        parity_store=parity_store or None,
        catalog_dir=catalog_dir or None,
        decl_path=declaration_path or None,
        project_root=project_root or None,
        start_dir=ws,
    )
    eff_decl = resolved.declaration or ""
    if not eff_decl:
        raise ValueError(
            "declaration_path or record (with [parity.records.<id>].declaration) is required"
        )
    eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
    cat_dir = _get_catalog_dir(resolved.catalog, project_root=eff_ws)
    dpath = Path(eff_decl)
    if not dpath.is_absolute():
        dpath = (eff_ws / dpath).resolve()
    rpath = (
        Path(result_path)
        if not result_path or Path(result_path).is_absolute()
        else (eff_ws / result_path).resolve()
    )
    eff_store = resolved.store or ""
    pstore = (
        Path(eff_store)
        if not eff_store or Path(eff_store).is_absolute()
        else (eff_ws / eff_store).resolve()
    )
    res = register_parity_record(
        dpath,
        result_path=rpath if result_path else None,
        parity_store=pstore if eff_store else None,
        catalog_dir=cat_dir,
        campaign_id=campaign_id or None,
        grade_run_id=grade_run_id or None,
    )
    return {
        "ok": True,
        "record_id": res.record_id,
        "declaration_sha256": res.declaration_sha256,
        "result_sha256": res.result_sha256,
        "decl_path": str(res.decl_path),
        "result_path": str(res.result_path),
        "grade_run_id": res.grade_run_id,
        "anchor": dataclasses.asdict(res.anchor),
        "ledger_entry_id": res.registered_ledger_entry_id
        or (res.ledger_entry.entry_id if res.ledger_entry is not None else None),
        "result_file_ledger_entry_id": None,
        "registration_note": (
            "Result JSON retains ledger_entry_id=null to preserve result_sha256 and "
            "`bth parity grade --verify` replay invariants; query via `parity_where_registered`."
        ),
        "headline": res.headline,
        **({"not_established": res.not_established} if res.not_established else {}),
        "graded_by": res.graded_by,
        "claim_note": res.claim_note,
        "environment_differences": list(res.environment_differences),
        **({"inputs_note": res.inputs_note} if res.inputs_note else {}),
        **(
            {"not_checked": unchecked}
            if (
                unchecked := not_checked_lines(
                    res.result_path,
                    parity_store=pstore if eff_store else None,
                    start_dir=res.decl_path,
                )
            )
            else {}
        ),
        **({"resolved": resolved.to_dict()} if record.strip() or resolved.from_config else {}),
    }


def parity_where_registered_tool(
    target_path: str = "",
    record: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Look up registration state (ledger, anchor, store metadata) for a parity result or declaration (#4157)."""
    from bathos.parity.record_config import resolve_record_options
    from bathos.parity.register import where_registered

    ws = _require_project_root(project_root)
    is_json_target = bool(target_path and target_path.strip().lower().endswith(".json"))
    resolved = resolve_record_options(
        record or None,
        parity_store=parity_store or None,
        catalog_dir=catalog_dir or None,
        decl_path=(target_path if target_path and not is_json_target else None),
        project_root=project_root or None,
        start_dir=ws,
    )
    eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
    cat_dir = _get_catalog_dir(resolved.catalog, project_root=eff_ws)
    eff_target: Path | None = None
    if target_path.strip():
        tp = Path(target_path.strip())
        eff_target = tp if tp.is_absolute() else (eff_ws / tp).resolve()
    elif resolved.declaration:
        dp = Path(resolved.declaration)
        eff_target = dp if dp.is_absolute() else (eff_ws / dp).resolve()
    if eff_target is None and not record.strip():
        raise ValueError(
            "target_path or record (with [parity.records.<id>].declaration) is required"
        )
    eff_store = resolved.store or ""
    pstore = (
        Path(eff_store)
        if not eff_store or Path(eff_store).is_absolute()
        else (eff_ws / eff_store).resolve()
    )
    info = where_registered(
        eff_target,
        record_id=record.strip() or None,
        parity_store=pstore if eff_store else None,
        catalog_dir=cat_dir,
        start_dir=eff_ws,
    )
    if record.strip() or resolved.from_config:
        info["resolved"] = resolved.to_dict()
    return info


@cisternal.tool(registry="bathos", name="parity_where_registered")
@traced_tool
async def mcp_parity_where_registered_tool(
    target_path: str = "",
    record: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Look up registration state (ledger, anchor, store metadata) for a parity result or declaration (#4157)."""
    return parity_where_registered_tool(
        target_path=target_path,
        record=record,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="parity_register")
@traced_tool
@require_write_token
async def mcp_parity_register_tool(
    declaration_path: str = "",
    result_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    campaign_id: str = "",
    grade_run_id: str = "",
    project_root: str = "",
    record: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Validate, verify (``grade --verify``), and durably anchor a parity record (WP04).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return parity_register_tool(
        declaration_path=declaration_path,
        result_path=result_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        campaign_id=campaign_id,
        grade_run_id=grade_run_id,
        project_root=project_root,
        record=record,
    )


def parity_amend_tool(
    declaration_path: str = "",
    judgement_id: str = "",
    reason: str = "",
    derived_from_observation: str = "",
    phase: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    judgement_store: str = "",
    output_path: str = "",
    project_root: str = "",
    record: str = "",
) -> dict:
    """Amend a parity declaration with ``[amendment]`` and append a superseding ledger entry (WP04)."""
    from bathos.errors import AuditUsageError
    from bathos.parity.amend import amend_parity_record
    from bathos.parity.record_config import resolve_record_options

    if catalog_dir and not catalog_dir.strip():
        raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
    if parity_store and not parity_store.strip():
        raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
    ws = _require_project_root(project_root)
    resolved = resolve_record_options(
        record or None,
        parity_store=parity_store or None,
        catalog_dir=catalog_dir or None,
        decl_path=declaration_path or None,
        project_root=project_root or None,
        start_dir=ws,
    )
    eff_decl = resolved.declaration or ""
    if not eff_decl:
        raise ValueError(
            "declaration_path or record (with [parity.records.<id>].declaration) is required"
        )
    eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
    cat_dir = _get_catalog_dir(resolved.catalog, project_root=eff_ws)
    dpath = Path(eff_decl)
    if not dpath.is_absolute():
        dpath = (eff_ws / dpath).resolve()
    eff_store = resolved.store or ""
    pstore = (
        Path(eff_store)
        if not eff_store or Path(eff_store).is_absolute()
        else (eff_ws / eff_store).resolve()
    )
    opath = (
        Path(output_path)
        if not output_path or Path(output_path).is_absolute()
        else (eff_ws / output_path).resolve()
    )
    jstore = (
        Path(judgement_store)
        if not judgement_store or Path(judgement_store).is_absolute()
        else (eff_ws / judgement_store).resolve()
    )
    res = amend_parity_record(
        dpath,
        judgement_id=judgement_id or None,
        reason=reason or None,
        derived_from_observation=derived_from_observation or None,
        phase=phase or None,
        parity_store=pstore if eff_store else None,
        catalog_dir=cat_dir if (resolved.catalog or cat_dir.is_dir()) else None,
        output_path=opath if output_path else None,
        judgement_store=jstore if judgement_store else None,
    )
    return {
        "ok": True,
        "record_id": res.record_id,
        "declaration_sha256": res.declaration_sha256,
        "previous_declaration_sha256": res.previous_declaration_sha256,
        "supersedes": res.supersedes,
        "head_commit": res.head_commit,
        "decl_path": str(res.decl_path),
        "blob_path": str(res.blob_path),
        "ledger_entry_id": res.ledger_entry.entry_id,
        "ledger_supersedes": res.ledger_entry.supersedes,
        "results_seen": res.results_seen,
        "judgement_id": res.judgement_id,
        "reason": res.reason,
        "derived_from_observation": res.derived_from_observation,
        "phase": res.phase,
        "prior_evidence_run_count": len(res.prior_evidence_run_ids),
        "prior_evidence_run_ids": list(res.prior_evidence_run_ids),
        "prior_evidence_effect": (
            "not_run / ordering_other_version" if res.prior_evidence_run_ids else None
        ),
        "warning": res.evidence_warning,
        **({"resolved": resolved.to_dict()} if record.strip() or resolved.from_config else {}),
    }


@cisternal.tool(registry="bathos", name="parity_amend")
@traced_tool
@require_write_token
async def mcp_parity_amend_tool(
    declaration_path: str = "",
    judgement_id: str = "",
    reason: str = "",
    derived_from_observation: str = "",
    phase: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    judgement_store: str = "",
    output_path: str = "",
    project_root: str = "",
    record: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Amend a parity declaration with ``[amendment]`` and append a superseding ledger entry (WP04).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return parity_amend_tool(
        declaration_path=declaration_path,
        judgement_id=judgement_id,
        reason=reason,
        derived_from_observation=derived_from_observation,
        phase=phase,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        judgement_store=judgement_store,
        output_path=output_path,
        project_root=project_root,
        record=record,
    )


def parity_checklist_import_tool(
    checklist_path: str = "",
    out_path: str = "",
    paper_source: str = "paper",
    comparator_source: str = "",
    project_root: str = "",
) -> dict:
    """Import a §3.14.2 literature checklist JSON/TOML into a ``*.discrepancies.bth.toml`` skeleton (WP44)."""
    from bathos.parity.discrepancy import import_literature_checklist

    if not checklist_path:
        raise ValueError("checklist_path is required")
    ws = _require_project_root(project_root)
    cpath = Path(checklist_path)
    if not cpath.is_absolute():
        cpath = (ws / cpath).resolve()
    resolved_out: Path | None = None
    if out_path:
        op = Path(out_path)
        resolved_out = op if op.is_absolute() else (ws / op).resolve()
    res = import_literature_checklist(
        cpath,
        out_path=resolved_out,
        paper_source=paper_source or "paper",
        comparator_source=comparator_source or None,
    )
    return {
        "ok": True,
        "matched_count": res.matched_count,
        "discrepancies_count": len(res.discrepancies),
        "discrepancies": list(res.discrepancies),
        "ours_defects": list(res.ours_defects),
        "out_path": str(res.out_path) if res.out_path is not None else None,
        "toml_text": res.toml_text,
    }


@cisternal.tool(registry="bathos", name="parity_checklist_import")
@traced_tool
@require_write_token
async def mcp_parity_checklist_import_tool(
    checklist_path: str = "",
    out_path: str = "",
    paper_source: str = "paper",
    comparator_source: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Import a §3.14.2 literature checklist JSON/TOML into a ``*.discrepancies.bth.toml`` skeleton (WP44).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return parity_checklist_import_tool(
        checklist_path=checklist_path,
        out_path=out_path,
        paper_source=paper_source,
        comparator_source=comparator_source,
        project_root=project_root,
    )


def parity_discrepancies_register_tool(
    discrepancies_path: str = "",
    record_id: str = "",
    decl_path: str = "",
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Register ``*.discrepancies.bth.toml`` entries in the parity ledger and stamp ``created``."""
    from bathos.errors import EXCEPTION_TO_CODE
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.discrepancy import DiscrepancyError, register_discrepancies
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    if not discrepancies_path:
        code = BathosErrorCode.INVALID_PARAM
        return {
            "ok": False,
            "error": "discrepancies_path is required",
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    if not record_id or not record_id.strip():
        code = BathosErrorCode.INVALID_PARAM
        return {
            "ok": False,
            "error": "record_id is required",
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    ws = _require_project_root(project_root)
    dpath = Path(discrepancies_path)
    if not dpath.is_absolute():
        dpath = (ws / dpath).resolve()
    resolved_decl: Path | None = None
    if decl_path:
        dp = Path(decl_path)
        resolved_decl = dp if dp.is_absolute() else (ws / dp).resolve()
    resolved_pstore = (
        (ws / parity_store).resolve()
        if parity_store and not Path(parity_store).is_absolute()
        else (parity_store or None)
    )
    try:
        res = register_discrepancies(
            dpath,
            record_id=record_id.strip(),
            parity_store=resolved_pstore,
            decl_path=resolved_decl,
        )
    except (
        DiscrepancyError,
        ParityDeclareError,
        ParityLedgerError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        default_code = (
            BathosErrorCode.INVALID_PARAM
            if isinstance(exc, ValueError)
            else BathosErrorCode.CATALOG_ERROR
        )
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, default_code)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    return {
        "ok": True,
        "discrepancies_path": str(res.discrepancies_path),
        "discrepancies_sha256": res.discrepancies_sha256,
        "entries_registered": res.entries_registered,
        "created_by_id": dict(res.created_by_id),
    }


@cisternal.tool(registry="bathos", name="parity_discrepancies_register")
@traced_tool
@require_write_token
async def mcp_parity_discrepancies_register_tool(
    discrepancies_path: str = "",
    record_id: str = "",
    decl_path: str = "",
    parity_store: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Register ``*.discrepancies.bth.toml`` entries in the parity ledger and stamp ``created``.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return parity_discrepancies_register_tool(
        discrepancies_path=discrepancies_path,
        record_id=record_id,
        decl_path=decl_path,
        parity_store=parity_store,
        project_root=project_root,
    )


def parity_metrics_list_tool(
    record_id: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """List metric-choice ledger entries (WP15)."""
    from bathos.parity.metric_ledger import query_metrics_list

    start_dir = _require_project_root(project_root).resolve()
    rows = query_metrics_list(
        parity_store or None,
        record_id=record_id or None,
        kind=by_kind or None,
        overturned=overturned,
        include_seeds=include_seeds,
        start_dir=start_dir,
    )
    return {"ok": True, "count": len(rows), "entries": rows}


@cisternal.tool(registry="bathos", name="parity_metrics_list")
@traced_tool
async def mcp_parity_metrics_list_tool(
    record_id: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """List metric-choice ledger entries (WP15)."""
    return parity_metrics_list_tool(
        record_id=record_id,
        by_kind=by_kind,
        overturned=overturned,
        include_seeds=include_seeds,
        parity_store=parity_store,
        project_root=project_root,
    )


def parity_metrics_by_output_tool(
    output_type: str = "",
    purpose: str = "",
    same_purpose: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric-choice ledger entries by output type and optional purpose (WP15)."""
    from bathos.parity.metric_ledger import query_metrics_by_output

    start_dir = _require_project_root(project_root).resolve()
    rows = query_metrics_by_output(
        parity_store or None,
        output_type=output_type,
        purpose=purpose or None,
        same_purpose=same_purpose or None,
        kind=by_kind or None,
        overturned=overturned,
        include_seeds=include_seeds,
        start_dir=start_dir,
    )
    return {"ok": True, "count": len(rows), "entries": rows}


@cisternal.tool(registry="bathos", name="parity_metrics_by_output")
@traced_tool
async def mcp_parity_metrics_by_output_tool(
    output_type: str = "",
    purpose: str = "",
    same_purpose: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric-choice ledger entries by output type and optional purpose (WP15)."""
    return parity_metrics_by_output_tool(
        output_type=output_type,
        purpose=purpose,
        same_purpose=same_purpose,
        by_kind=by_kind,
        overturned=overturned,
        include_seeds=include_seeds,
        parity_store=parity_store,
        project_root=project_root,
    )


def parity_metrics_by_tool_tool(
    tool: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = False,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric-choice ledger entries by tool / implementation (WP15)."""
    from bathos.parity.metric_ledger import query_metrics_by_tool

    start_dir = _require_project_root(project_root).resolve()
    rows = query_metrics_by_tool(
        parity_store or None,
        tool=tool,
        kind=by_kind or None,
        overturned=overturned,
        include_seeds=include_seeds,
        start_dir=start_dir,
    )
    return {"ok": True, "count": len(rows), "entries": rows}


@cisternal.tool(registry="bathos", name="parity_metrics_by_tool")
@traced_tool
async def mcp_parity_metrics_by_tool_tool(
    tool: str = "",
    by_kind: str = "",
    overturned: bool = False,
    include_seeds: bool = False,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric-choice ledger entries by tool / implementation (WP15)."""
    return parity_metrics_by_tool_tool(
        tool=tool,
        by_kind=by_kind,
        overturned=overturned,
        include_seeds=include_seeds,
        parity_store=parity_store,
        project_root=project_root,
    )


def parity_metric_precedent_tool(
    output_type: str = "",
    purpose: str = "",
    same_purpose: str = "",
    by_kind: str = "",
    metric_id: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric precedents including seed entries and derived record entries (WP15)."""
    from bathos.parity.metric_ledger import query_metric_precedents

    start_dir = _require_project_root(project_root).resolve()
    rows = query_metric_precedents(
        parity_store or None,
        output_type=output_type or None,
        purpose=purpose or None,
        same_purpose=same_purpose or None,
        kind=by_kind or None,
        metric_id=metric_id or None,
        overturned=overturned,
        include_seeds=include_seeds,
        start_dir=start_dir,
    )
    return {"ok": True, "count": len(rows), "entries": rows}


@cisternal.tool(registry="bathos", name="parity_metric_precedent")
@traced_tool
async def mcp_parity_metric_precedent_tool(
    output_type: str = "",
    purpose: str = "",
    same_purpose: str = "",
    by_kind: str = "",
    metric_id: str = "",
    overturned: bool = False,
    include_seeds: bool = True,
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Query metric precedents including seed entries and derived record entries (WP15)."""
    return parity_metric_precedent_tool(
        output_type=output_type,
        purpose=purpose,
        same_purpose=same_purpose,
        by_kind=by_kind,
        metric_id=metric_id,
        overturned=overturned,
        include_seeds=include_seeds,
        parity_store=parity_store,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="parity_metrics_verify")
@traced_tool
async def mcp_parity_metrics_verify_tool(
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Verify metric-choice ledger hash chain and detect orphan entries (WP15)."""
    from bathos.parity.metric_ledger import verify_metric_ledger

    start_dir = _require_project_root(project_root).resolve()
    return verify_metric_ledger(parity_store or None, start_dir=start_dir)


@cisternal.tool(registry="bathos", name="parity_metrics_graduation_report")
@traced_tool
async def mcp_parity_metrics_graduation_report_tool(
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Evaluate OD16 precedent graduation criteria (proposes only, never writes cards)."""
    from bathos.parity.metric_ledger import build_od16_graduation_report

    start_dir = _require_project_root(project_root).resolve()
    return build_od16_graduation_report(parity_store or None, start_dir=start_dir)


@cisternal.tool(registry="bathos-cli", name="parity_audit", cli_group="parity", cli_name="audit")
def parity_audit_tool(
    target: str = "",
    record: str = "",
    parity_store: str = "",
    project_root: str = "",
    result_paths: list[str] | None = None,
    cell: str = "",
    decl_path: str = "",
    report_path: str = "",
    catalog_dir: str = "",
    force_regression_reason: str | None = None,
    json_output: bool = False,
) -> dict:
    """Audit parity store integrity (no target) or a single parity record (WP02 / WP29a)."""
    from bathos.errors import EXCEPTION_TO_CODE, AuditUsageError, ParityRecordConfigError
    from bathos.parity.audit import audit_parity_store
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.record_audit import (
        ParityRecordAuditError,
        audit_parity_record,
    )
    from bathos.parity.record_config import looks_like_path_target, resolve_record_options
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    if catalog_dir and not catalog_dir.strip():
        code = EXCEPTION_TO_CODE.get("AuditUsageError", BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": "Catalog directory path must not be empty (--catalog-dir)",
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }
    eff_rec = record.strip() or (
        target.strip() if target.strip() and not looks_like_path_target(target) else ""
    )
    ws = _require_project_root(project_root).resolve()
    try:
        resolved = resolve_record_options(
            eff_rec or None,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            decl_path=decl_path or None,
            project_root=project_root or None,
            start_dir=ws,
        )
    except ParityRecordConfigError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }

    start_dir = (
        _require_project_root(resolved.project_root).resolve()
        if (not project_root and resolved.project_root)
        else ws
    )
    cat_dir = _get_catalog_dir(resolved.catalog, project_root=start_dir)
    if catalog_dir.strip() and not Path(cat_dir).resolve().is_dir():
        code = EXCEPTION_TO_CODE.get("AuditUsageError", BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": f"Catalog directory not found: {Path(cat_dir).resolve()}",
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }
    eff_target = target.strip() or record.strip()
    eff_store = resolved.store or None
    eff_decl = resolved.declaration or None

    if eff_target:
        try:
            verdict = audit_parity_record(
                eff_target,
                result_paths=result_paths,
                cell=cell or None,
                decl_path=eff_decl,
                report_path=report_path or None,
                parity_store=eff_store,
                catalog_dir=cat_dir,
                start_dir=start_dir,
                track_run=True,
                force_regression_reason=force_regression_reason,
                _require_catalog_exists=bool(catalog_dir.strip()),
            )
        except AuditUsageError as exc:
            code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
            return {
                "ok": False,
                "error": str(exc),
                "error_code": code.value,
                "resolution_hint": RESOLUTION_HINTS.get(code, ""),
                "exit_code": 2,
            }
        except (
            ParityRecordAuditError,
            ParityLedgerError,
            ParityStoreConfigError,
            ParityStoreUnavailableError,
            OSError,
            ValueError,
        ) as exc:
            code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CATALOG_ERROR)
            return {
                "ok": False,
                "error": str(exc),
                "error_code": code.value,
                "resolution_hint": RESOLUTION_HINTS.get(code, ""),
                "exit_code": 1,
            }

        if not verdict["ok"]:
            code = BathosErrorCode.CATALOG_ERROR
            summary = (
                "; ".join(f["message"] for f in verdict["breaks"]) or "Parity record audit failed"
            )
            verdict["error_code"] = code.value
            verdict["error"] = summary
            verdict["resolution_hint"] = RESOLUTION_HINTS.get(code, "")
            verdict["exit_code"] = 1
            if json_output:
                verdict["print_json_on_error"] = True
            return verdict

        if record.strip() or resolved.from_config:
            verdict["resolved"] = resolved.to_dict()
        if not json_output:
            dg_note = (
                f", downgrades={len(verdict['downgrades'])}" if verdict.get("downgrades") else ""
            )
            sup_note = (
                f", superseded_runs={len(verdict['superseded_runs'])}"
                if verdict.get("superseded_runs")
                else ""
            )
            res_prefix = (
                f"{resolved.format_summary()}\n" if (record.strip() or resolved.from_config) else ""
            )
            verdict["message"] = (
                f"{res_prefix}OK: parity record {verdict['record_id']} clean "
                f"(breaks=0{dg_note}{sup_note}, audit_sha256={str(verdict.get('audit_sha256', ''))[:12]})"
            )
            for line in verdict.get("not_checked") or ():
                verdict["message"] += f"\nunrepeatable: {line}"
        return verdict

    try:
        verdict = audit_parity_store(
            parity_store=eff_store,
            start_dir=start_dir,
            result_paths=result_paths,
        )
    except AuditUsageError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }
    except (
        ParityLedgerError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CATALOG_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }

    if not verdict["ok"]:
        code = BathosErrorCode.CATALOG_ERROR
        summary = (
            "; ".join(f["message"] for f in verdict["findings"]) or "Parity store audit failed"
        )
        verdict["error_code"] = code.value
        verdict["error"] = summary
        verdict["resolution_hint"] = RESOLUTION_HINTS.get(code, "")
        return verdict

    if not json_output:
        verdict["message"] = (
            f"OK: parity store {verdict['store_root']} clean "
            f"(ledger={verdict['ledger_tail']['entries_checked']}, "
            f"judgements={verdict['judgement_tail']['entries_checked']}, "
            f"blobs={verdict['blobs_checked']}, "
            f"anchors={verdict['external_anchors_checked']})"
        )
    return verdict


parity_audit_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


@cisternal.tool(registry="bathos", name="parity_audit")
@traced_tool
async def mcp_parity_audit_tool(
    target: str = "",
    record: str = "",
    parity_store: str = "",
    project_root: str = "",
    result_paths: list[str] | None = None,
    cell: str = "",
    decl_path: str = "",
    report_path: str = "",
    catalog_dir: str = "",
    force_regression_reason: str | None = None,
    json_output: bool = False,
) -> dict:
    """Audit parity store integrity (no target) or a single parity record (WP02 / WP29a)."""
    return parity_audit_tool(
        target=target,
        record=record,
        parity_store=parity_store,
        project_root=project_root,
        result_paths=result_paths,
        cell=cell,
        decl_path=decl_path,
        report_path=report_path,
        catalog_dir=catalog_dir,
        force_regression_reason=force_regression_reason,
        json_output=json_output,
    )


@cisternal.tool(
    registry="bathos-cli",
    name="parity_ledger_backfill",
    cli_group="parity ledger",
    cli_name="backfill",
)
def parity_ledger_backfill_tool(
    parity_store: str = "",
    project_root: str = "",
    json_output: bool = False,
) -> dict:
    """One-shot backfill of pre-ledger declaration blobs into an empty parity ledger."""
    from bathos.errors import EXCEPTION_TO_CODE
    from bathos.parity.audit import backfill_parity_ledger
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    start_dir = _require_project_root(project_root).resolve()
    try:
        res = backfill_parity_ledger(
            parity_store=parity_store or None,
            start_dir=start_dir,
        )
    except (
        ParityLedgerError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CATALOG_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }

    out = res.to_dict()
    if not json_output:
        out["message"] = (
            f"Backfilled {res.entries_appended} declaration entry(ies) "
            f"across {res.records_backfilled} record(s) in {res.store_root}"
        )
    return out


parity_ledger_backfill_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


def parity_report_diff_tool(
    report_a: str = "",
    report_b: str = "",
    project_root: str = "",
    record: str = "",
    decl_path: str = "",
) -> dict:
    """Compare two ``parity_report.v1`` JSON reports and return structured cell/metric/kind/overlay diffs (WP30b)."""
    from bathos.errors import EXCEPTION_TO_CODE, ParityRecordConfigError
    from bathos.parity.record_config import discover_record_reports, resolve_record_options
    from bathos.parity.report_diff import ParityReportDiffError, diff_parity_report_files

    ws = _require_project_root(project_root)
    try:
        resolved = resolve_record_options(
            record or None,
            decl_path=decl_path or None,
            project_root=project_root or None,
            start_dir=ws,
        )
        eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
        eff_a = report_a.strip()
        eff_b = report_b.strip()
        if (not eff_a or not eff_b) and resolved.declaration:
            found_reps = [
                p
                for _, p in discover_record_reports(Path(resolved.declaration), resolved.record_id)
            ]
            if not eff_a and not eff_b:
                if len(found_reps) < 2:
                    raise ParityReportDiffError(
                        f"Need at least two reports for record {resolved.record_id!r} to diff (found {len(found_reps)})"
                    )
                eff_a = str(found_reps[-2])
                eff_b = str(found_reps[-1])
            elif eff_a and not eff_b:
                if not found_reps:
                    raise ParityReportDiffError(
                        f"No report found for record {resolved.record_id!r} to diff against {eff_a}"
                    )
                eff_b = str(found_reps[-1])
        if not eff_a or not eff_b:
            raise ParityReportDiffError(
                "report_a and report_b (or record with two reports) are required"
            )
        pa = Path(eff_a)
        pb = Path(eff_b)
        ra = pa if pa.is_absolute() else (eff_ws / pa).resolve()
        rb = pb if pb.is_absolute() else (eff_ws / pb).resolve()
        diff = diff_parity_report_files(ra, rb)
    except (ParityRecordConfigError, ParityReportDiffError, OSError, ValueError) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.PARITY_REPORT_DIFF_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    return {
        "ok": True,
        **diff,
        **({"resolved": resolved.to_dict()} if record.strip() or resolved.from_config else {}),
    }


def parity_report_show_tool(
    report_path: str = "",
    record: str = "",
    decl_path: str = "",
    layer: str = "L1",
    section: str = "",
    cell_id: str = "",
    only_problems: bool = False,
    with_links: bool = True,
    include_t3: bool = False,
    portable_manifest: str = "",
    parity_store: str = "",
    verify: bool = False,
    result_path: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Progressive L0-L3 read of a ``parity_report.v1`` JSON report."""
    from bathos.errors import EXCEPTION_TO_CODE, ParityRecordConfigError
    from bathos.parity.badge import ReportLintError
    from bathos.parity.report import ParityReportVerifyError, show_parity_report

    ws = _require_project_root(project_root)
    try:
        payload = show_parity_report(
            report_path,
            record=record,
            decl_path=decl_path,
            layer=layer,
            section=section,
            cell_id=cell_id,
            only_problems=only_problems,
            with_links=with_links,
            include_t3=include_t3,
            portable_manifest=portable_manifest,
            parity_store=parity_store,
            verify=verify,
            result_path=result_path,
            catalog_dir=catalog_dir,
            project_root=str(ws),
        )
    except (
        ParityRecordConfigError,
        ParityReportVerifyError,
        ReportLintError,
        FileNotFoundError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.DOCUMENT_INVALID)
        if isinstance(exc, (KeyError, TypeError)):
            code = BathosErrorCode.INVALID_PARAM
        return {
            "ok": False,
            "error": str(exc) or type(exc).__name__,
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, "")
            or "Pass a readable parity_report.v1 JSON path inside project_root.",
        }
    flat = {k: v for k, v in payload.items() if k != "markdown"}
    return {"ok": True, **flat}


@cisternal.tool(
    registry="bathos-cli",
    name="parity_report_show",
    cli_name="parity-report-show",
)
def parity_report_show_cli_tool(
    report_path: str = "",
    record: str = "",
    decl_path: str = "",
    layer: str = "L1",
    section: str = "",
    cell_id: str = "",
    only_problems: bool = False,
    with_links: bool = True,
    include_t3: bool = False,
    portable_manifest: str = "",
    parity_store: str = "",
    verify: bool = False,
    result_path: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    json_output: bool = False,
) -> dict:
    """Progressive L0-L3 read of a ``parity_report.v1`` JSON report."""
    from bathos.parity.report import show_parity_report

    out = parity_report_show_tool(
        report_path=report_path,
        record=record,
        decl_path=decl_path,
        layer=layer,
        section=section,
        cell_id=cell_id,
        only_problems=only_problems,
        with_links=with_links,
        include_t3=include_t3,
        portable_manifest=portable_manifest,
        parity_store=parity_store,
        verify=verify,
        result_path=result_path,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )
    if json_output:
        return out
    if out.get("ok"):
        md = show_parity_report(
            report_path,
            record=record,
            decl_path=decl_path,
            layer=layer,
            section=section,
            cell_id=cell_id,
            only_problems=only_problems,
            with_links=with_links,
            include_t3=include_t3,
            portable_manifest=portable_manifest,
            parity_store=parity_store,
            verify=verify,
            result_path=result_path,
            catalog_dir=catalog_dir,
            project_root=project_root or str(_require_project_root(project_root)),
        ).get("markdown")
        return {**out, "message": md}
    return out


parity_report_show_cli_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


@cisternal.tool(registry="bathos", name="parity_report_show")
@traced_tool
async def mcp_parity_report_show_tool(
    report_path: str = "",
    record: str = "",
    decl_path: str = "",
    layer: str = "L1",
    section: str = "",
    cell_id: str = "",
    only_problems: bool = False,
    with_links: bool = True,
    include_t3: bool = False,
    portable_manifest: str = "",
    parity_store: str = "",
    verify: bool = False,
    result_path: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Progressive L0-L3 read of a ``parity_report.v1`` JSON report."""
    return parity_report_show_tool(
        report_path=report_path,
        record=record,
        decl_path=decl_path,
        layer=layer,
        section=section,
        cell_id=cell_id,
        only_problems=only_problems,
        with_links=with_links,
        include_t3=include_t3,
        portable_manifest=portable_manifest,
        parity_store=parity_store,
        verify=verify,
        result_path=result_path,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="parity_report_diff")
@traced_tool
async def mcp_parity_report_diff_tool(
    report_a: str = "",
    report_b: str = "",
    project_root: str = "",
    record: str = "",
    decl_path: str = "",
) -> dict:
    """Compare two ``parity_report.v1`` JSON reports and return structured cell/metric/kind/overlay diffs (WP30b)."""
    return parity_report_diff_tool(
        report_a=report_a,
        report_b=report_b,
        project_root=project_root,
        record=record,
        decl_path=decl_path,
    )


def parity_stale_tool(
    record: str = "",
    against: str = "",
    reference_heads: list[str] | None = None,
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    project_root: str = "",
) -> dict:
    """Assess unified per-cell pin staleness for a parity record (WP45)."""
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        AuditUsageError,
        ParityRecordConfigError,
        ParityStaleError,
    )
    from bathos.parity.pins import assess_record_staleness
    from bathos.parity.record_config import looks_like_path_target, resolve_record_options
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    try:
        if not record:
            raise ValueError("record is required")
        if catalog_dir and not catalog_dir.strip():
            raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
        if parity_store and not parity_store.strip():
            raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
        if decl_path and not decl_path.strip():
            raise AuditUsageError("Declaration path must not be empty (--decl-path)")
        if result_path and not result_path.strip():
            raise AuditUsageError("Result path must not be empty (--result-path)")
        ws = _require_project_root(project_root)
        cfg_record = None if looks_like_path_target(record) else record
        resolved = resolve_record_options(
            cfg_record,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            decl_path=decl_path or None,
            project_root=project_root or None,
            start_dir=ws,
        )
        eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
        cat_dir = _get_catalog_dir(resolved.catalog, project_root=eff_ws)
        eff_decl = resolved.declaration or ""
        eff_store = resolved.store or ""
        res = assess_record_staleness(
            record,
            decl_path=(
                (eff_ws / eff_decl).resolve()
                if eff_decl and not Path(eff_decl).is_absolute()
                else (eff_decl or None)
            ),
            result_path=(
                (eff_ws / result_path).resolve()
                if result_path and not Path(result_path).is_absolute()
                else (result_path or None)
            ),
            parity_store=(
                (eff_ws / eff_store).resolve()
                if eff_store and not Path(eff_store).is_absolute()
                else (eff_store or None)
            ),
            catalog_dir=cat_dir if catalog_dir or cat_dir.is_dir() else None,
            against_rev=against or None,
            reference_heads=reference_heads,
        )
    except AuditUsageError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }
    except (
        ParityRecordConfigError,
        ParityStaleError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.CATALOG_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    return {
        "ok": True,
        **res,
        **({"resolved": resolved.to_dict()} if resolved.from_config else {}),
    }


@cisternal.tool(registry="bathos", name="parity_stale")
@traced_tool
async def mcp_parity_stale_tool(
    record: str = "",
    against: str = "",
    reference_heads: list[str] | None = None,
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    project_root: str = "",
) -> dict:
    """Assess unified per-cell pin staleness for a parity record (WP45)."""
    return parity_stale_tool(
        record=record,
        against=against,
        reference_heads=reference_heads,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        decl_path=decl_path,
        result_path=result_path,
        project_root=project_root,
    )


def parity_readiness_tool(
    record: str = "",
    bar: str = "",
    write_table: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    report_path: str = "",
    mode_state_dir: str = "",
    ci_status: str = "",
    gate_nc_status: str = "",
    against: str = "",
    reference_heads: list[str] | None = None,
    project_root: str = "",
) -> dict:
    """Evaluate C1-C11 case-study readiness at preprint or submission bar (WP50)."""
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        ParityReadinessError,
        ParityRecordConfigError,
        ParityStaleError,
    )
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.readiness import VALID_BARS, evaluate_readiness
    from bathos.parity.record_audit import AuditUsageError
    from bathos.parity.record_config import looks_like_path_target, resolve_record_options
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    try:
        if not record.strip():
            raise ValueError("record is required")
        if bar not in VALID_BARS:
            raise ValueError(
                f"bar is required and must be one of {sorted(VALID_BARS)}, got {bar!r}"
            )
        if catalog_dir and not catalog_dir.strip():
            raise AuditUsageError("Catalog directory path must not be empty (--catalog-dir)")
        if parity_store and not parity_store.strip():
            raise AuditUsageError("Parity store directory path must not be empty (--parity-store)")
        if decl_path and not decl_path.strip():
            raise AuditUsageError("Declaration path must not be empty (--decl-path)")
        if result_path and not result_path.strip():
            raise AuditUsageError("Result path must not be empty (--result-path)")
        if report_path and not report_path.strip():
            raise AuditUsageError("Report path must not be empty (--report-path)")
        ws = _require_project_root(project_root)
        cfg_record = None if looks_like_path_target(record) else record
        resolved = resolve_record_options(
            cfg_record,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            decl_path=decl_path or None,
            project_root=project_root or None,
            start_dir=ws,
        )
        eff_ws = Path(resolved.project_root).resolve() if resolved.project_root else ws
        cat_dir = _get_catalog_dir(resolved.catalog, project_root=eff_ws)
        eff_store = resolved.store or ""
        eff_decl = resolved.declaration or ""
        bar_lit: Literal["preprint", "submission"] = (
            "preprint" if bar == "preprint" else "submission"
        )
        res = evaluate_readiness(
            record,
            bar=bar_lit,
            write_table=(
                (eff_ws / write_table).resolve()
                if write_table and not Path(write_table).is_absolute()
                else (write_table or None)
            ),
            parity_store=(
                (eff_ws / eff_store).resolve()
                if eff_store and not Path(eff_store).is_absolute()
                else (eff_store or None)
            ),
            catalog_dir=cat_dir if catalog_dir or cat_dir.is_dir() else None,
            decl_path=(
                (eff_ws / eff_decl).resolve()
                if eff_decl and not Path(eff_decl).is_absolute()
                else (eff_decl or None)
            ),
            result_path=(
                (eff_ws / result_path).resolve()
                if result_path and not Path(result_path).is_absolute()
                else (result_path or None)
            ),
            report_path=(
                (eff_ws / report_path).resolve()
                if report_path and not Path(report_path).is_absolute()
                else (report_path or None)
            ),
            mode_state_dir=(
                (eff_ws / mode_state_dir).resolve()
                if mode_state_dir and not Path(mode_state_dir).is_absolute()
                else (mode_state_dir or None)
            ),
            ci_status=ci_status or None,
            gate_nc_status=gate_nc_status or None,
            against_rev=against or None,
            reference_heads=reference_heads,
            start_dir=eff_ws,
        )
    except AuditUsageError as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            "exit_code": 2,
        }
    except (
        ParityRecordConfigError,
        ParityReadinessError,
        ParityStaleError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        GateLadderConfigError,
        OSError,
        ValueError,
    ) as exc:
        default_code = (
            BathosErrorCode.INVALID_PARAM
            if isinstance(exc, ValueError)
            else BathosErrorCode.CATALOG_ERROR
        )
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, default_code)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }

    if not res["ready"]:
        code = BathosErrorCode.PARITY_READINESS_ERROR
        return {
            "ok": False,
            "error": (
                f"Parity record {res['record_id']!r} not ready at {res['bar']} bar: "
                f"unmet {', '.join(res['unmet_criteria'])}"
            ),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
            **res,
        }
    return {"ok": True, **res}


@cisternal.tool(registry="bathos", name="parity_readiness")
@traced_tool
async def mcp_parity_readiness_tool(
    record: str = "",
    bar: str = "",
    write_table: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    decl_path: str = "",
    result_path: str = "",
    report_path: str = "",
    mode_state_dir: str = "",
    ci_status: str = "",
    gate_nc_status: str = "",
    against: str = "",
    reference_heads: list[str] | None = None,
    project_root: str = "",
) -> dict:
    """Evaluate C1-C11 case-study readiness at preprint or submission bar (WP50)."""
    return parity_readiness_tool(
        record=record,
        bar=bar,
        write_table=write_table,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        decl_path=decl_path,
        result_path=result_path,
        report_path=report_path,
        mode_state_dir=mode_state_dir,
        ci_status=ci_status,
        gate_nc_status=gate_nc_status,
        against=against,
        reference_heads=reference_heads,
        project_root=project_root,
    )


def parity_history_tool(
    tool: str = "",
    reference: str = "",
    record_id: str = "",
    rev_a: str = "",
    rev_b: str = "",
    parity_store: str = "",
    store_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Query parity record history or diff two revisions (WP47)."""
    from bathos.errors import EXCEPTION_TO_CODE
    from bathos.parity.history import ParityHistoryError, diff_parity_history, query_parity_history
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.report_diff import ParityReportDiffError
    from bathos.parity.schema import SchemaVersionError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    eff_store = parity_store.strip() or store_root.strip() or None
    start_dir: Path | None = None
    explicit_root = _coalesce_root(project_root)
    if explicit_root is not None:
        if not explicit_root.is_dir():
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(explicit_root))
        start_dir = explicit_root.resolve()
    else:
        env_store = os.environ.get("BTH_PARITY_STORE", "").strip()
        store_hint = eff_store or (env_store if env_store.lower() != "none" else "")
        if store_hint:
            store_path = Path(store_hint).expanduser()
            start_dir = store_path.resolve() if store_path.is_dir() else store_path.resolve().parent
        else:
            ambient_root = _resolve_project_root(None, fallback_cwd=False)
            if ambient_root is None:
                return _shape_error(
                    "parity_history",
                    BathosErrorCode.INVALID_PARAM,
                    ValueError(
                        "Specify project_root, BTH_WORKSPACE_ROOT, parity_store / store_root, or BTH_PARITY_STORE; "
                        "parity_history does not infer a parity store from process cwd."
                    ),
                )
            if not ambient_root.is_dir():
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(ambient_root))
            start_dir = ambient_root.resolve()

    try:
        resolved_rec = None
        if record_id.strip():
            from bathos.parity.record_config import resolve_record_options

            resolved_rec = resolve_record_options(
                record_id.strip(),
                parity_store=eff_store,
                catalog_dir=catalog_dir or None,
                project_root=project_root or None,
                start_dir=start_dir,
            )
            eff_store = resolved_rec.store
            eff_cat = resolved_rec.catalog
        else:
            eff_cat = catalog_dir or None
        if bool(rev_a.strip()) ^ bool(rev_b.strip()):
            raise ValueError("Provide both rev_a and rev_b to diff history revisions")
        if rev_a.strip() and rev_b.strip():
            res = diff_parity_history(
                rev_a.strip(),
                rev_b.strip(),
                tool=tool,
                reference=reference,
                parity_store=eff_store,
                catalog_dir=eff_cat,
                start_dir=start_dir,
            )
        else:
            res = query_parity_history(
                tool=tool,
                reference=reference,
                record_id=record_id,
                parity_store=eff_store,
                catalog_dir=eff_cat,
                start_dir=start_dir,
            )
    except (
        ParityHistoryError,
        ParityLedgerError,
        ParityReportDiffError,
        SchemaVersionError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        default_code = (
            BathosErrorCode.INVALID_PARAM
            if isinstance(exc, ValueError) and not isinstance(exc, ParityHistoryError)
            else BathosErrorCode.PARITY_HISTORY_ERROR
        )
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, default_code)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    return {"ok": True, **res}


@cisternal.tool(registry="bathos", name="parity_history")
@traced_tool
async def mcp_parity_history_tool(
    tool: str = "",
    reference: str = "",
    record_id: str = "",
    rev_a: str = "",
    rev_b: str = "",
    parity_store: str = "",
    store_root: str = "",
    project_root: str = "",
    catalog_dir: str = "",
) -> dict:
    """Query parity record history or diff two revisions (WP47)."""
    return parity_history_tool(
        tool=tool,
        reference=reference,
        record_id=record_id,
        rev_a=rev_a,
        rev_b=rev_b,
        parity_store=parity_store,
        store_root=store_root,
        project_root=project_root,
        catalog_dir=catalog_dir,
    )


@cisternal.tool(registry="bathos", name="parity_ledger_backfill")
@traced_tool
@require_write_token
async def mcp_parity_ledger_backfill_tool(
    parity_store: str = "",
    project_root: str = "",
    json_output: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """One-shot backfill of pre-ledger declaration blobs into an empty parity ledger.

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return parity_ledger_backfill_tool(
        parity_store=parity_store,
        project_root=project_root,
        json_output=json_output,
    )


def parity_regrade_tool(
    record: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    previous_report: str = "",
    accept_changes: bool = False,
    reason: str = "",
    as_of: str = "",
    no_track: bool = False,
    project_root: str = "",
) -> dict:
    """Grade to a new versioned result, build report, diff against previous report, and audit (#4120)."""
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        ParityRecordConfigError,
        ParityRegradeError,
        ParityStoreError,
    )
    from bathos.parity.badge import BadgeValidationError, ReportLintError
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.evidence import CellEvidenceError
    from bathos.parity.gate_ladder import GateLadderConfigError
    from bathos.parity.grader import ParityGradeError, ParityVerifyError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.record_audit import AuditUsageError, ParityRecordAuditError
    from bathos.parity.regrade import regrade_parity_record
    from bathos.parity.report import ParityReportVerifyError
    from bathos.parity.report_diff import ParityReportDiffError
    from bathos.parity.schema import ParityValidationError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError

    ws = _resolve_project_root(project_root)
    try:
        res = regrade_parity_record(
            record=record,
            decl_path=decl_path or None,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            mode_state_dir=mode_state_dir or None,
            previous_report=previous_report or None,
            accept_changes=accept_changes,
            reason=reason,
            as_of=as_of or None,
            track_run=not no_track,
            project_root=str(ws) if ws is not None else (project_root or None),
        )
    except (
        ParityRegradeError,
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityGradeError,
        ParityVerifyError,
        ParityValidationError,
        ParityReportVerifyError,
        ParityReportDiffError,
        ParityRecordAuditError,
        AuditUsageError,
        CellEvidenceError,
        GateLadderConfigError,
        BadgeValidationError,
        ReportLintError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        FileNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.PARITY_REGRADE_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    out = res.to_dict()
    out["message"] = res.format_summary()
    return out


@cisternal.tool(registry="bathos", name="parity_regrade")
@traced_tool
async def mcp_parity_regrade_tool(
    record: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    mode_state_dir: str = "",
    previous_report: str = "",
    accept_changes: bool = False,
    reason: str = "",
    as_of: str = "",
    no_track: bool = False,
    project_root: str = "",
) -> dict:
    """Grade to a new versioned result, build report, diff against previous report, and audit (#4120)."""
    return parity_regrade_tool(
        record=record,
        decl_path=decl_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        mode_state_dir=mode_state_dir,
        previous_report=previous_report,
        accept_changes=accept_changes,
        reason=reason,
        as_of=as_of,
        no_track=no_track,
        project_root=project_root,
    )


def parity_supersede_tool(
    record: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    apply: bool = False,
    from_runs: list[str] | None = None,
    to_run: str = "",
    reason: str = "",
) -> dict:
    """List evidence runs, propose run->run supersession edges, and optionally record edges (#4124)."""
    from bathos.campaign_edges import CycleRejectedError
    from bathos.errors import (
        EXCEPTION_TO_CODE,
        ParityRecordConfigError,
        ParityStoreError,
        ParitySupersedeError,
        SupersededTargetNotFoundError,
    )
    from bathos.parity.declare import ParityDeclareError
    from bathos.parity.ledger import ParityLedgerError
    from bathos.parity.store import ParityStoreConfigError, ParityStoreUnavailableError
    from bathos.parity.supersede import supersede_parity_runs

    ws = _resolve_project_root(project_root)
    try:
        rep = supersede_parity_runs(
            record=record,
            decl_path=decl_path or None,
            parity_store=parity_store or None,
            catalog_dir=catalog_dir or None,
            project_root=str(ws) if ws is not None else (project_root or None),
            apply=apply,
            from_runs=tuple(from_runs or ()),
            to_run=to_run,
            reason=reason,
        )
    except (
        ParitySupersedeError,
        ParityRecordConfigError,
        ParityDeclareError,
        ParityLedgerError,
        ParityStoreError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        CycleRejectedError,
        SupersededTargetNotFoundError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.PARITY_SUPERSEDE_ERROR)
        return {
            "ok": False,
            "error": str(exc),
            "error_code": code.value,
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    return rep.to_dict()


@cisternal.tool(registry="bathos", name="parity_supersede")
@traced_tool
async def mcp_parity_supersede_tool(
    record: str = "",
    decl_path: str = "",
    parity_store: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    apply: bool = False,
    from_runs: list[str] | None = None,
    to_run: str = "",
    reason: str = "",
) -> dict:
    """List evidence runs, propose run->run supersession edges, and optionally record edges (#4124)."""
    return parity_supersede_tool(
        record=record,
        decl_path=decl_path,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        project_root=project_root,
        apply=apply,
        from_runs=from_runs,
        to_run=to_run,
        reason=reason,
    )


def add_campaign_edge_tool(
    child_campaign_id: str = "",
    parent_campaign_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Record a parent-child derivation edge in `campaign_edges` (#2079)."""
    if not child_campaign_id:
        return {
            "ok": False,
            "error": "child_campaign_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    if not parent_campaign_id:
        return {
            "ok": False,
            "error": "parent_campaign_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    import duckdb

    from bathos.campaign_edges import CampaignEdgeError, CycleRejectedError, add_campaign_edge
    from bathos.campaigns import connect_catalog_db
    from bathos.runlog.emit import unit_of_work

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    with unit_of_work(cat_dir) as log_mode:
        db = None
        if not log_mode:
            db = connect_catalog_db(cat_dir, read_only=False)
            if db is None:
                return {
                    "ok": False,
                    "error": f"Catalog database not found at {cat_dir / 'bathos.db'}; run `bth compact` first",
                    "error_code": BathosErrorCode.CATALOG_ERROR.value,
                    "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
                }
        try:
            add_campaign_edge(
                db,
                child_campaign_id,
                parent_campaign_id,
                catalog_dir=cat_dir,
                cwd=ws,
            )
            return {
                "ok": True,
                "child_campaign_id": child_campaign_id,
                "parent_campaign_id": parent_campaign_id,
                "message": f"Recorded campaign edge {child_campaign_id} -> {parent_campaign_id}",
            }
        except (CycleRejectedError, CampaignEdgeError, CampaignError) as e:
            return {
                "ok": False,
                "error": str(e),
                "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
            }
        except duckdb.CatalogException as e:
            return {
                "ok": False,
                "error": f"Catalog edge table error: {e}",
                "error_code": BathosErrorCode.CATALOG_ERROR.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
            }
        except ValueError as e:
            return {
                "ok": False,
                "error": str(e),
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        finally:
            if db is not None:
                db.close()


def get_campaign_parents_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Return sorted parent campaign IDs for `campaign_id` (#2079)."""
    if not campaign_id:
        return {
            "ok": False,
            "error": "campaign_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    import duckdb

    from bathos.campaign_edges import CampaignEdgeError, get_campaign_parents
    from bathos.campaigns import connect_catalog_db

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    db = connect_catalog_db(cat_dir, read_only=True)
    if db is None:
        return {
            "ok": False,
            "error": f"Catalog database not found at {cat_dir / 'bathos.db'}; run `bth compact` first",
            "error_code": BathosErrorCode.CATALOG_ERROR.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
        }
    try:
        parents = get_campaign_parents(db, campaign_id, catalog_dir=cat_dir)
        return {
            "ok": True,
            "campaign_id": campaign_id,
            "parents": parents,
            "count": len(parents),
        }
    except duckdb.CatalogException:
        return {
            "ok": True,
            "campaign_id": campaign_id,
            "parents": [],
            "count": 0,
        }
    except (CampaignEdgeError, CampaignError) as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
        }
    except ValueError as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    finally:
        db.close()


def add_run_edge_tool(
    child_run_id: str = "",
    parent_run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Record a parent-child derivation edge in `run_edges` (#2079)."""
    if not child_run_id:
        return {
            "ok": False,
            "error": "child_run_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    if not parent_run_id:
        return {
            "ok": False,
            "error": "parent_run_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    import duckdb

    from bathos.campaign_edges import CampaignEdgeError, CycleRejectedError, add_run_edge
    from bathos.campaigns import connect_catalog_db
    from bathos.runlog.emit import unit_of_work

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    with unit_of_work(cat_dir) as log_mode:
        db = None
        if not log_mode:
            db = connect_catalog_db(cat_dir, read_only=False)
            if db is None:
                return {
                    "ok": False,
                    "error": f"Catalog database not found at {cat_dir / 'bathos.db'}; run `bth compact` first",
                    "error_code": BathosErrorCode.CATALOG_ERROR.value,
                    "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
                }
        try:
            add_run_edge(
                db,
                child_run_id,
                parent_run_id,
                catalog_dir=cat_dir,
                cwd=ws,
            )
            return {
                "ok": True,
                "child_run_id": child_run_id,
                "parent_run_id": parent_run_id,
                "message": f"Recorded run edge {child_run_id} -> {parent_run_id}",
            }
        except (CycleRejectedError, CampaignEdgeError, CampaignError) as e:
            return {
                "ok": False,
                "error": str(e),
                "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
            }
        except duckdb.CatalogException as e:
            return {
                "ok": False,
                "error": f"Catalog edge table error: {e}",
                "error_code": BathosErrorCode.CATALOG_ERROR.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
            }
        except ValueError as e:
            return {
                "ok": False,
                "error": str(e),
                "error_code": BathosErrorCode.INVALID_PARAM.value,
                "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
            }
        finally:
            if db is not None:
                db.close()


def get_run_parents_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Return sorted parent run IDs for `run_id` (#2079)."""
    if not run_id:
        return {
            "ok": False,
            "error": "run_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    import duckdb

    from bathos.campaign_edges import CampaignEdgeError, get_run_parents
    from bathos.campaigns import connect_catalog_db

    ws = _require_project_root(project_root)
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    db = connect_catalog_db(cat_dir, read_only=True)
    if db is None:
        return {
            "ok": False,
            "error": f"Catalog database not found at {cat_dir / 'bathos.db'}; run `bth compact` first",
            "error_code": BathosErrorCode.CATALOG_ERROR.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CATALOG_ERROR],
        }
    try:
        parents = get_run_parents(db, run_id, catalog_dir=cat_dir)
        return {
            "ok": True,
            "run_id": run_id,
            "parents": parents,
            "count": len(parents),
        }
    except duckdb.CatalogException:
        return {
            "ok": True,
            "run_id": run_id,
            "parents": [],
            "count": 0,
        }
    except (CampaignEdgeError, CampaignError) as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.CAMPAIGN_ERROR.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.CAMPAIGN_ERROR],
        }
    except ValueError as e:
        return {
            "ok": False,
            "error": str(e),
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    finally:
        db.close()


@cisternal.tool(registry="bathos", name="add_campaign_edge")
@traced_tool
@require_write_token
async def mcp_add_campaign_edge_tool(
    child_campaign_id: str = "",
    parent_campaign_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record a parent-child derivation edge in `campaign_edges` (#2079).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return add_campaign_edge_tool(
        child_campaign_id=child_campaign_id,
        parent_campaign_id=parent_campaign_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="get_campaign_parents")
@traced_tool
async def mcp_get_campaign_parents_tool(
    campaign_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Return sorted parent campaign IDs for `campaign_id` (#2079)."""
    return get_campaign_parents_tool(
        campaign_id=campaign_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="add_run_edge")
@traced_tool
@require_write_token
async def mcp_add_run_edge_tool(
    child_run_id: str = "",
    parent_run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record a parent-child derivation edge in `run_edges` (#2079).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return add_run_edge_tool(
        child_run_id=child_run_id,
        parent_run_id=parent_run_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="get_run_parents")
@traced_tool
async def mcp_get_run_parents_tool(
    run_id: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Return sorted parent run IDs for `run_id` (#2079)."""
    return get_run_parents_tool(
        run_id=run_id,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


# ---------------------------------------------------------------------------
# Closing verification & 1-unit closing dry-run (#6871)
# ---------------------------------------------------------------------------


def _closing_error_code(exc: BaseException) -> BathosErrorCode:
    from bathos.errors import EXCEPTION_TO_CODE

    for cls in type(exc).__mro__:
        if cls.__name__ in EXCEPTION_TO_CODE:
            return EXCEPTION_TO_CODE[cls.__name__]
    return BathosErrorCode.CLOSING_VERIFICATION_FAILED


@cisternal.tool(
    registry="bathos-cli", name="closing_verify", cli_group="closing", cli_name="verify"
)
def closing_verify_tool(
    spec_path: str = "",
    run_ids: list[str] | None = None,
    project_slug: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    worktree_root: str = "",
    ttl_hours: float | None = None,
    require_clean_git: bool = False,
    json_output: bool = False,
) -> dict:
    """Verify catalog runs against a closing TOML [[run]] specification (#6871)."""
    if not spec_path:
        return {
            "ok": False,
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "error": "spec_path parameter is required",
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    from bathos.closing import verify_closing
    from bathos.errors import ClosingError

    ws = _require_project_root(_coalesce_root(project_root, worktree_root))
    wt = _normalize_root_arg(worktree_root) or ws
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    try:
        report = verify_closing(
            spec_path,
            catalog_dir=cat_dir,
            project_root=ws,
            project_slug=project_slug or None,
            run_ids=run_ids,
            ttl_hours=ttl_hours,
            worktree_root=wt,
            require_clean_git=require_clean_git,
            raise_on_error=False,
        )
    except ClosingError as exc:
        code = _closing_error_code(exc)
        return {
            "ok": False,
            "error_code": code.value,
            "error": str(exc),
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }

    out = report.to_dict()
    if not report.ok:
        err_code = report.error_code or BathosErrorCode.CLOSING_VERIFICATION_FAILED.value
        hint = ""
        with contextlib.suppress(ValueError):
            hint = RESOLUTION_HINTS.get(BathosErrorCode(err_code), "")
        out["error_code"] = err_code
        out["error"] = "; ".join(report.errors) or "Closing verification failed"
        out["resolution_hint"] = hint
        return out

    if not json_output:
        out["message"] = (
            f"Closing verification PASSED (groups={len(report.groups)}, "
            f"matched_runs={report.total_matched_runs}, "
            f"skipped_empty_optional={report.skipped_empty_optional_groups})"
        )
    return out


closing_verify_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


@cisternal.tool(registry="bathos", name="closing_verify")
@traced_tool
async def mcp_closing_verify_tool(
    spec_path: str = "",
    run_ids: list[str] | None = None,
    project_slug: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    worktree_root: str = "",
    ttl_hours: float | None = None,
    require_clean_git: bool = False,
    json_output: bool = False,
) -> dict:
    """Verify catalog runs against a closing TOML [[run]] specification (#6871)."""
    return closing_verify_tool(
        spec_path=spec_path,
        run_ids=run_ids,
        project_slug=project_slug,
        project_root=project_root,
        catalog_dir=catalog_dir,
        worktree_root=worktree_root,
        ttl_hours=ttl_hours,
        require_clean_git=require_clean_git,
        json_output=json_output,
    )


@cisternal.tool(
    registry="bathos-cli", name="closing_dry_run", cli_group="closing", cli_name="dry-run"
)
def closing_dry_run_tool(
    spec_path: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    run_id: str = "",
    group_index: int | None = None,
    sidecar: str = "",
    campaign_id: str = "",
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    no_sidecar: bool = False,
    allow_stale: bool = False,
    project_slug: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    worktree_root: str = "",
    ttl_hours: float | None = None,
    require_clean_git: bool = False,
    json_output: bool = False,
) -> dict:
    """Run a fast 1-unit closing dry-run (optional smoke script + closing verification) (#6871)."""
    if not spec_path:
        return {
            "ok": False,
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "error": "spec_path parameter is required",
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }

    from bathos.closing import run_closing_dry_run
    from bathos.errors import ClosingError

    ws = _require_project_root(_coalesce_root(project_root, worktree_root))
    wt = _normalize_root_arg(worktree_root) or ws
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    # #4272: collect runner advisories, or a gate refusal prints JSON into the protocol stream.
    advisories: list[dict] = []
    advisories_token = run_advisories_var.set(advisories)
    try:
        res = run_closing_dry_run(
            spec_path,
            script_path=script_path or None,
            args=args or (),
            run_id=run_id or None,
            group_index=group_index,
            catalog_dir=cat_dir,
            project_root=ws,
            project_slug=project_slug or None,
            sidecar_path=sidecar or None,
            campaign_id=campaign_id or None,
            output_paths=normalise_output_paths(output_paths),
            tags=normalise_tags(tags),
            no_sidecar=no_sidecar,
            allow_stale=allow_stale,
            ttl_hours=ttl_hours,
            worktree_root=wt,
            require_clean_git=require_clean_git,
            raise_on_error=False,
        )
    except ClosingError as exc:
        code = _closing_error_code(exc)
        return {
            "ok": False,
            "error_code": code.value,
            "error": str(exc),
            "resolution_hint": RESOLUTION_HINTS.get(code, ""),
        }
    finally:
        run_advisories_var.reset(advisories_token)

    out = res.to_dict()
    if not res.ok:
        err_code = res.error_code or BathosErrorCode.CLOSING_DRY_RUN_FAILED.value
        hint = ""
        with contextlib.suppress(ValueError):
            hint = RESOLUTION_HINTS.get(BathosErrorCode(err_code), "")
        out["error_code"] = err_code
        out["error"] = "; ".join(res.errors) or "1-unit closing dry-run failed"
        out["resolution_hint"] = hint
        refused = next(
            (a["refusal"] for a in advisories if a.get("code") == "unpushed_run_code"), None
        )
        if refused is not None:
            out.update(refused)
            # This tool takes no one-off reason, so do not name one.
            out["resolution_hint"] = "\n".join(
                ln for ln in refused["resolution_hint"].splitlines() if "One-off" not in ln
            )
        return out

    if not json_output:
        rid_note = f" run_id={res.run_id}" if res.run_id else ""
        out["message"] = (
            f"1-unit closing dry-run PASSED (group={res.group_index}, "
            f"executed={res.executed}{rid_note})"
        )
    return out


closing_dry_run_tool.__annotations__["json_output"] = Annotated[
    bool, cyclopts.Parameter(name="--json")
]


@cisternal.tool(registry="bathos", name="closing_dry_run")
@traced_tool
@require_write_token
async def mcp_closing_dry_run_tool(
    spec_path: str = "",
    script_path: str = "",
    args: list[str] | None = None,
    run_id: str = "",
    group_index: int | None = None,
    sidecar: str = "",
    campaign_id: str = "",
    output_paths: list[str] | None = None,
    tags: list[str] | None = None,
    no_sidecar: bool = False,
    allow_stale: bool = False,
    project_slug: str = "",
    project_root: str = "",
    catalog_dir: str = "",
    worktree_root: str = "",
    ttl_hours: float | None = None,
    require_clean_git: bool = False,
    json_output: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Run a fast 1-unit closing dry-run (optional smoke script + closing verification) (#6871).

    Requires token= (~/.bth/mcp_token) except over stdio (debt #619, #2841)."""
    return closing_dry_run_tool(
        spec_path=spec_path,
        script_path=script_path,
        args=args,
        run_id=run_id,
        group_index=group_index,
        sidecar=sidecar,
        campaign_id=campaign_id,
        output_paths=output_paths,
        tags=tags,
        no_sidecar=no_sidecar,
        allow_stale=allow_stale,
        project_slug=project_slug,
        project_root=project_root,
        catalog_dir=catalog_dir,
        worktree_root=worktree_root,
        ttl_hours=ttl_hours,
        require_clean_git=require_clean_git,
        json_output=json_output,
    )


if __name__ == "__main__":
    from bathos.remote_exec import refuse_on_login_node

    refuse_on_login_node(["mcp"])
    init_server_telemetry()
    app.run()


def parity_dialogue_plan_tool(
    declaration_path: str = "",
    record_id: str = "",
    tier: str = "auto",
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Read-only declare-time dialogue plan: elicitation tier, facets, exceptions."""
    from bathos.parity.dialogue import plan_parity_dialogue

    _ = project_root
    plan = plan_parity_dialogue(
        declaration_path or None,
        record_id=record_id,
        tier=tier,
        parity_store=parity_store or None,
    )
    return plan.as_envelope()


def parity_author_declaration_tool(
    payload: ParityDeclarationPayload | dict,
    target: str,
    *,
    force: bool = False,
    draft: bool = False,
    workspace_root: str = "",
    actor: str = "mcp",
    reason: str = "",
) -> dict:
    """Author a parity declaration through the render/re-parse/validate write gate."""
    from bathos.authoring.write import author_parity_declaration

    ws = _resolve_live_workspace_root(workspace_root or None)
    path = Path(target)
    if not path.is_absolute():
        path = (ws / path).resolve()
    result = author_parity_declaration(
        payload,
        path,
        force=force,
        actor=actor,
        reason=reason,
        workspace_root=ws,
        draft=draft,
    )
    return result.as_envelope()


@cisternal.tool(registry="bathos", name="parity_dialogue_plan")
@traced_tool
async def mcp_parity_dialogue_plan_tool(
    declaration_path: str = "",
    record_id: str = "",
    tier: str = "auto",
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """Read-only plan for `bth parity dialogue`: tier F0/F1/F2, facets, exceptions."""
    return parity_dialogue_plan_tool(
        declaration_path=declaration_path,
        record_id=record_id,
        tier=tier,
        parity_store=parity_store,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos", name="parity_author_declaration")
@traced_tool
@require_write_token
async def mcp_parity_author_declaration_tool(
    payload: dict,
    target: str,
    force: bool = False,
    draft: bool = False,
    workspace_root: str = "",
    reason: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Author a parity declaration from a structured payload. Requires token= except over stdio."""
    return parity_author_declaration_tool(
        payload=payload,
        target=target,
        force=force,
        draft=draft,
        workspace_root=workspace_root,
        actor="mcp",
        reason=reason,
    )


@cisternal.tool(
    registry="bathos-cli",
    name="parity_dialogue_plan",
    cli_group="parity",
    cli_name="dialogue-plan",
)
def parity_dialogue_plan_cli_tool(
    declaration_path: str = "",
    record_id: str = "",
    tier: str = "auto",
    parity_store: str = "",
    project_root: str = "",
) -> dict:
    """CLI mirror of the read-only parity dialogue plan."""
    return parity_dialogue_plan_tool(
        declaration_path=declaration_path,
        record_id=record_id,
        tier=tier,
        parity_store=parity_store,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli",
    name="parity_author_declaration",
    cli_group="parity",
    cli_name="author-declaration",
)
def parity_author_declaration_cli_tool(
    target: str,
    from_json: str = "",
    force: bool = False,
    draft: bool = False,
    workspace_root: str = "",
    reason: str = "",
) -> dict:
    """CLI mirror of parity_author_declaration; reads a JSON payload from --from-json."""
    if not from_json:
        return {"ok": False, "error": "--from-json is required (a file path, or '-' for stdin)"}
    try:
        raw = sys.stdin.read() if from_json == "-" else Path(from_json).read_text()
        payload = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}
    return parity_author_declaration_tool(
        payload=payload,
        target=target,
        force=force,
        draft=draft,
        workspace_root=workspace_root,
        actor="cli",
        reason=reason,
    )


@cisternal.tool(registry="bathos", name="judgement_record")
@traced_tool
@require_write_token
async def mcp_judgement_record_tool(
    judgement: dict,
    transcript_path: str = "",
    parity_store: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Record one judgement (spec 261123 §10.2) in the parity store's judgement chain."""
    from bathos.parity.judgement_mcp import record_judgement

    return record_judgement(judgement, transcript_path=transcript_path, parity_store=parity_store)


@cisternal.tool(registry="bathos", name="cleanroom_session_open")
@traced_tool
@require_write_token
async def mcp_cleanroom_session_open_tool(
    record: str,
    role: str,
    surface: str = "claude_code",
    session_id: str = "",
    dispatch_id: str = "",
    agent_id: str = "",
    model: str = "",
    segment: int = 0,
    worktree: str = "",
    prompt_file: str = "",
    prompt_author: str = "",
    prompt_author_session: str = "",
    prompt_author_dispatch: str = "",
    deny_policy_sha256: str = "",
    spec_sha256: str = "",
    upstream: list[str] | None = None,
    opened_by_person: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Open a clean-room session on a parity record (spec 261209, CR-1); returns its session_key."""
    from bathos.parity.cleanroom_mcp import cleanroom_session_open

    return cleanroom_session_open(
        record=record,
        role=role,
        surface=surface,
        session_id=session_id,
        dispatch_id=dispatch_id,
        agent_id=agent_id,
        model=model,
        segment=segment,
        worktree=worktree,
        prompt_file=prompt_file,
        prompt_author=prompt_author,
        prompt_author_session=prompt_author_session,
        prompt_author_dispatch=prompt_author_dispatch,
        deny_policy_sha256=deny_policy_sha256,
        spec_sha256=spec_sha256,
        upstream=tuple(upstream or ()),
        opened_by_person=opened_by_person,
        caller_session_id=caller_session_id,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="cleanroom_session_seal")
@traced_tool
@require_write_token
async def mcp_cleanroom_session_seal_tool(
    key: str,
    record: str,
    role: str,
    segment: int,
    transcript: str,
    dispatch_records: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Seal a clean-room session segment (spec 261209, CR-1); a repeat seal that adds nothing writes nothing."""
    from bathos.parity.cleanroom_mcp import cleanroom_session_seal

    return cleanroom_session_seal(
        key=key,
        record=record,
        role=role,
        segment=segment,
        transcript=transcript,
        dispatch_records=dispatch_records,
        caller_session_id=caller_session_id,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="cleanroom_policy_generate")
@traced_tool
@require_write_token
async def mcp_cleanroom_policy_generate_tool(
    record: str,
    mode: str = "enforce",
    worktree: str = "",
    output: str = "",
    write_marker: bool = False,
    upstream_checkout: list[str] | None = None,
    upstream_package: list[str] | None = None,
    upstream_url: list[str] | None = None,
    identifying_string: list[str] | None = None,
    parity_store: str = "",
    verifier_toml_dir: str = "",
    fingerprint_store: str = "",
    package_cache: list[str] | None = None,
    include_default_caches: bool = True,
    surface: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Generate a deterministic clean-room deny policy TOML and optional worktree marker (WP24)."""
    from bathos.parity.cleanroom_mcp import cleanroom_policy_generate

    return cleanroom_policy_generate(
        record=record,
        mode=mode,
        worktree=worktree,
        output=output,
        write_marker=write_marker,
        upstream_checkout=tuple(upstream_checkout or ()),
        upstream_package=tuple(upstream_package or ()),
        upstream_url=tuple(upstream_url or ()),
        identifying_string=tuple(identifying_string or ()),
        parity_store=parity_store,
        verifier_toml_dir=verifier_toml_dir,
        fingerprint_store=fingerprint_store,
        package_cache=tuple(package_cache or ()),
        include_default_caches=include_default_caches,
        surface=surface,
    )


@cisternal.tool(registry="bathos", name="cleanroom_policy_latch")
@traced_tool
@require_write_token
async def mcp_cleanroom_policy_latch_tool(
    session_id: str,
    worktree: str = "",
    parity_store: str = "",
    surface: str = "",
    run_probe: bool = True,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Latch `.bathos-cleanroom.toml` policy for a session and run the session-start probe read (WP24)."""
    from bathos.parity.cleanroom_mcp import cleanroom_policy_latch

    return cleanroom_policy_latch(
        session_id=session_id,
        worktree=worktree,
        parity_store=parity_store,
        surface=surface,
        run_probe=run_probe,
    )


@cisternal.tool(registry="bathos", name="cleanroom_canary_plant")
@traced_tool
@require_write_token
async def mcp_cleanroom_canary_plant_tool(
    session_id: str = "",
    policy_path: str = "",
    roots: list[str] | None = None,
    output: str = "",
    create_missing_dirs: bool = False,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Plant canary files under denied directory roots before session start (WP24, probe S19)."""
    from bathos.parity.cleanroom_mcp import cleanroom_canary_plant

    return cleanroom_canary_plant(
        session_id=session_id,
        policy_path=policy_path,
        roots=tuple(roots or ()),
        output=output,
        create_missing_dirs=create_missing_dirs,
    )


@cisternal.tool(registry="bathos", name="cleanroom_canary_verify")
@traced_tool
@require_write_token
async def mcp_cleanroom_canary_verify_tool(
    manifest_path: str,
    expect: str = "ENOENT",
    use_bwrap: bool = False,
    policy_path: str = "",
    roots: list[str] | None = None,
    restrict_egress: bool = False,
    session_id: str = "",
    parity_store: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Verify canary invisibility from top-level shell and child process; rejects EACCES (WP24)."""
    from bathos.parity.cleanroom_mcp import cleanroom_canary_verify

    return cleanroom_canary_verify(
        manifest_path=manifest_path,
        expect=expect,
        use_bwrap=use_bwrap,
        policy_path=policy_path,
        roots=tuple(roots or ()),
        restrict_egress=restrict_egress,
        session_id=session_id,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="cleanroom_policy_evidence")
@traced_tool
async def mcp_cleanroom_policy_evidence_tool(
    session_id: str,
    parity_store: str = "",
) -> dict:
    """Build the WP24 L2 evidence bundle for a clean-room session from the parity store."""
    from bathos.parity.cleanroom_mcp import cleanroom_policy_evidence

    return cleanroom_policy_evidence(
        session_id=session_id,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="cleanroom_audit")
@traced_tool
@require_write_token
async def mcp_cleanroom_audit_tool(
    record_id: str,
    parity_store: str = "",
    project_root: str = "",
    worktree: str = "",
    impl_paths: list[str] | None = None,
    policy_path: str = "",
    upstream_checkout: str = "",
    upstream_files: list[str] | None = None,
    upstream_identifiers: list[str] | None = None,
    spec_path: str = "",
    discrepancies_path: str = "",
    dispatch_records: list[str] | None = None,
    transcript_paths: list[str] | None = None,
    transcript_archive_dir: str = "",
    base_commit: str = "",
    persist: bool = True,
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Audit a clean-room parity record across git, dispatch, and transcript collectors (WP25)."""
    from bathos.parity.cleanroom_mcp import cleanroom_audit

    return cleanroom_audit(
        record_id=record_id,
        parity_store=parity_store,
        project_root=project_root,
        worktree=worktree,
        impl_paths=tuple(impl_paths or ()),
        policy_path=policy_path,
        upstream_checkout=upstream_checkout,
        upstream_files=tuple(upstream_files or ()),
        upstream_identifiers=tuple(upstream_identifiers or ()),
        spec_path=spec_path,
        discrepancies_path=discrepancies_path,
        dispatch_records=tuple(dispatch_records or ()),
        transcript_paths=tuple(transcript_paths or ()),
        transcript_archive_dir=transcript_archive_dir,
        base_commit=base_commit,
        persist=persist,
    )


@cisternal.tool(registry="bathos", name="cleanroom_spec_scan")
@traced_tool
async def mcp_cleanroom_spec_scan_tool(
    spec_path: str = "",
    spec_text: str = "",
    discrepancies_path: str = "",
    upstream_root: str = "",
    upstream_files: list[str] | None = None,
    upstream_identifiers: list[str] | None = None,
) -> dict:
    """Scan a functional spec & redacted discrepancy view for upstream leaks before spec_sha256 is fixed (WP25)."""
    from bathos.parity.cleanroom_mcp import cleanroom_spec_scan

    return cleanroom_spec_scan(
        spec_path=spec_path,
        spec_text=spec_text,
        discrepancies_path=discrepancies_path,
        upstream_root=upstream_root,
        upstream_files=tuple(upstream_files or ()),
        upstream_identifiers=tuple(upstream_identifiers or ()),
    )


@cisternal.tool(registry="bathos", name="registry_show")
@traced_tool
async def mcp_registry_show_tool(
    registry_id: str,
    parity_store: str = "",
) -> dict:
    """Inspect a stored knob/axis registry snapshot and its drift records (spec §4)."""
    from bathos.registry.mcp import registry_show_envelope

    return registry_show_envelope(registry_id, parity_store=parity_store)


@cisternal.tool(registry="bathos", name="registry_drift")
@traced_tool
@require_write_token
async def mcp_registry_drift_tool(
    registry_id: str,
    checkout: str = "",
    checkout_env: str = "",
    upstream_checkout: str = "",
    check_upstream_head: bool = False,
    config_path: str = "",
    surface_path: str = "",
    extractor: str = "python_ast",
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Verify knob registry drift against a pinned checkout and record a tracked drift run (spec §4.4)."""
    from bathos.registry.mcp import registry_drift_envelope

    return registry_drift_envelope(
        registry_id,
        checkout=checkout,
        checkout_env=checkout_env,
        upstream_checkout=upstream_checkout,
        check_upstream_head=check_upstream_head,
        config_path=config_path,
        surface_path=surface_path,
        extractor=extractor,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        project_slug=project_slug,
    )


@cisternal.tool(registry="bathos", name="registry_lint")
@traced_tool
async def mcp_registry_lint_tool(
    alias_map_path: str = "",
    registry_id: str = "",
    surface_path: str = "",
    not_plumbed_path: str = "",
    deferred_ids_path: str = "",
    proving_outcomes_path: str = "",
    family: str = "",
    extension_prefix: str = "",
    allow_empty_notes: bool = False,
    allow_missing_tests: bool = False,
    parity_store: str = "",
) -> dict:
    """Lint an alias map for bijection, evidence notes, inert safeguard, and refusal waivers (spec §4.3)."""
    from bathos.registry.mcp import registry_lint_envelope

    return registry_lint_envelope(
        alias_map_path,
        registry_id=registry_id,
        surface_path=surface_path,
        not_plumbed_path=not_plumbed_path,
        deferred_ids_path=deferred_ids_path,
        proving_outcomes_path=proving_outcomes_path,
        family=family,
        extension_prefix=extension_prefix,
        allow_empty_notes=allow_empty_notes,
        allow_missing_tests=allow_missing_tests,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="registry_prove")
@traced_tool
@require_write_token
async def mcp_registry_prove_tool(
    alias_map_path: str = "",
    registry_id: str = "",
    repo_root: str = "",
    outcomes_path: str = "",
    not_plumbed_path: str = "",
    family: str = "",
    fail_on_not_covered: bool = False,
    parity_store: str = "",
    catalog_dir: str = "",
    project_slug: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Execute proving tests for inert/refused knobs and record a tracked proving run (spec §4.3, WP10b)."""
    from bathos.registry.mcp import registry_prove_envelope

    return registry_prove_envelope(
        alias_map_path,
        registry_id=registry_id,
        repo_root=repo_root,
        outcomes_path=outcomes_path,
        not_plumbed_path=not_plumbed_path,
        family=family,
        fail_on_not_covered=fail_on_not_covered,
        parity_store=parity_store,
        catalog_dir=catalog_dir,
        project_slug=project_slug,
    )


@cisternal.tool(registry="bathos", name="registry_review")
@traced_tool
@require_write_token
async def mcp_registry_review_tool(
    registry_id: str,
    reviews: list[dict] | None = None,
    reviews_path: str = "",
    reviewer: dict | None = None,
    proposer: dict | None = None,
    baseline_registry_id: str = "",
    only_changed: bool = False,
    not_plumbed_path: str = "",
    allowlist_scoped_targets: list[str] | None = None,
    deferred_ids_path: str = "",
    proving_outcomes_path: str = "",
    expected_targets: list[str] | None = None,
    extension_prefix: str = "",
    allow_empty_notes: bool = False,
    allow_missing_tests: bool = False,
    parity_store: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token
) -> dict:
    """Lint an alias map and record independent peer-review judgements (spec §4.3, WP11)."""
    from bathos.registry.mcp import registry_review_envelope

    return registry_review_envelope(
        registry_id,
        reviews=reviews,
        reviews_path=reviews_path,
        reviewer=reviewer,
        proposer=proposer,
        baseline_registry_id=baseline_registry_id,
        only_changed=only_changed,
        not_plumbed_path=not_plumbed_path,
        allowlist_scoped_targets=allowlist_scoped_targets,
        deferred_ids_path=deferred_ids_path,
        proving_outcomes_path=proving_outcomes_path,
        expected_targets=expected_targets,
        extension_prefix=extension_prefix,
        allow_empty_notes=allow_empty_notes,
        allow_missing_tests=allow_missing_tests,
        parity_store=parity_store,
    )


@cisternal.tool(registry="bathos", name="registry_review_check")
@traced_tool
async def mcp_registry_review_check_tool(
    registry_id: str,
    baseline_registry_id: str = "",
    alias_map_path: str = "",
    proposer: dict | None = None,
    require_proposer: bool = False,
    not_plumbed_path: str = "",
    allowlist_scoped_targets: list[str] | None = None,
    deferred_ids_path: str = "",
    proving_outcomes_path: str = "",
    expected_targets: list[str] | None = None,
    extension_prefix: str = "",
    allow_empty_notes: bool = False,
    allow_missing_tests: bool = False,
    strict: bool | None = None,
    shadow_log_dir: str = "",
    emit_shadow: bool = False,
    parity_store: str = "",
) -> dict:
    """Run read-only PF5 alias_review CI check for unreviewed, stale, rejected, commented, or self-reviewed rows."""
    from bathos.registry.mcp import registry_review_check_envelope

    return registry_review_check_envelope(
        registry_id,
        baseline_registry_id=baseline_registry_id,
        alias_map_path=alias_map_path,
        proposer=proposer,
        require_proposer=require_proposer,
        not_plumbed_path=not_plumbed_path,
        allowlist_scoped_targets=allowlist_scoped_targets,
        deferred_ids_path=deferred_ids_path,
        proving_outcomes_path=proving_outcomes_path,
        expected_targets=expected_targets,
        extension_prefix=extension_prefix,
        allow_empty_notes=allow_empty_notes,
        allow_missing_tests=allow_missing_tests,
        strict=strict,
        shadow_log_dir=shadow_log_dir,
        emit_shadow=emit_shadow,
        parity_store=parity_store,
    )


# ── Structured Verdicts, Addenda & Doc Inspection (#3352, #3354) ──────────────


@cisternal.tool(registry="bathos-cli", name="verdict_get", cli_group="verdict", cli_name="show")
def verdict_get_tool(
    verdict_id_or_path: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """Inspect a verdict record with read-time addendum supersession banners."""
    from bathos.errors import VerdictError
    from bathos.verdicts import get_verdict

    if not verdict_id_or_path.strip():
        return {
            "ok": False,
            "error": "verdict_id_or_path is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    try:
        v = get_verdict(verdict_id_or_path, workspace_root=ws)
    except VerdictError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "error_code": exc.error_code.value,
            "resolution_hint": RESOLUTION_HINTS[exc.error_code],
        }
    d = v.to_dict()
    banners = list(d.get("supersession_banners") or [])
    claims = list(d.get("superseded_claims") or [])
    banner_prefix = "\n".join(b["banner_text"] for b in banners if b.get("banner_text"))
    base_msg = (
        f"{d['id']}: outcome={d['outcome'] or '—'} closure_strength={d['closure_strength'] or '—'}"
    )
    msg = f"{banner_prefix}\n{base_msg}" if banner_prefix else base_msg
    return {
        "ok": True,
        "verdict": d,
        "supersession_banners": banners,
        "superseded_claims": claims,
        "is_superseded": bool(banners),
        "message": msg,
    }


@cisternal.tool(registry="bathos", name="verdict_get")
@traced_tool
async def mcp_verdict_get_tool(
    verdict_id_or_path: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """Inspect a verdict record with read-time addendum supersession banners."""
    return verdict_get_tool(
        verdict_id_or_path=verdict_id_or_path,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="verdict_list", cli_group="verdict", cli_name="ls")
def verdict_list_tool(
    workspace_root: str = "",
    closure_strength: str = "",
    failure_class: str = "",
    superseded_only: bool = False,
    project_root: str = "",
) -> dict:
    """List discovered verdicts with active addendum supersession banners."""
    from bathos.verdicts import list_verdicts

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    verdicts = list_verdicts(
        workspace_root=ws,
        closure_strength=closure_strength,
        failure_class=failure_class,
        superseded_only=superseded_only,
    )
    rows = [v.to_dict() for v in verdicts]
    all_banners: list[dict] = []
    seen_banners: set[tuple[str, str, tuple[str, ...]]] = set()
    all_claims: list[str] = []
    for row in rows:
        for b in row.get("supersession_banners") or []:
            key = (
                str(b.get("parent_id", "")),
                str(b.get("addendum_id", "")),
                tuple(b.get("supersedes_claim", []) or ()),
            )
            if key not in seen_banners:
                seen_banners.add(key)
                all_banners.append(b)
        for c in row.get("superseded_claims") or []:
            if c not in all_claims:
                all_claims.append(c)

    msg = f"Found {len(rows)} verdict(s)"
    if all_banners:
        banner_lines = "\n".join(b["banner_text"] for b in all_banners if b.get("banner_text"))
        if banner_lines:
            msg = f"{msg}\n{banner_lines}"

    return {
        "ok": True,
        "verdicts": rows,
        "count": len(rows),
        "supersession_banners": all_banners,
        "superseded_claims": all_claims,
        "is_superseded": bool(all_banners),
        "message": msg,
    }


@cisternal.tool(registry="bathos", name="verdict_list")
@traced_tool
async def mcp_verdict_list_tool(
    workspace_root: str = "",
    closure_strength: str = "",
    failure_class: str = "",
    superseded_only: bool = False,
    project_root: str = "",
) -> dict:
    """List discovered verdicts with active addendum supersession banners."""
    return verdict_list_tool(
        workspace_root=workspace_root,
        closure_strength=closure_strength,
        failure_class=failure_class,
        superseded_only=superseded_only,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="verdict_validate", cli_group="verdict", cli_name="validate"
)
def verdict_validate_tool(
    path: str = "",
    workspace_root: str = "",
    legacy: bool = False,
    project_root: str = "",
) -> dict:
    """Validate a verdict or addendum file against structured scope/closure/taxonomy rules."""
    from bathos.errors import VerdictError
    from bathos.verdicts import validate_verdict_file

    if not path.strip():
        return {
            "ok": False,
            "error": "path is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    try:
        out = validate_verdict_file(
            path,
            workspace_root=ws,
            legacy=legacy,
        )
    except VerdictError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "errors": exc.errors or [str(exc)],
            "error_code": exc.error_code.value,
            "resolution_hint": RESOLUTION_HINTS[exc.error_code],
        }
    if not out.get("ok"):
        code_val = out.get("error_code") or BathosErrorCode.VERDICT_INVALID.value
        with contextlib.suppress(ValueError):
            out["resolution_hint"] = RESOLUTION_HINTS[BathosErrorCode(code_val)]
    else:
        out["message"] = f"Validated {out.get('kind', 'verdict')} '{out.get('id', path)}'"
    return out


@cisternal.tool(registry="bathos", name="verdict_validate")
@traced_tool
async def mcp_verdict_validate_tool(
    path: str = "",
    workspace_root: str = "",
    legacy: bool = False,
    project_root: str = "",
) -> dict:
    """Validate a verdict or addendum file against structured scope/closure/taxonomy rules."""
    return verdict_validate_tool(
        path=path,
        workspace_root=workspace_root,
        legacy=legacy,
        project_root=project_root,
    )


@cisternal.tool(registry="bathos-cli", name="doc_inspect", cli_group="doc", cli_name="inspect")
def doc_inspect_tool(
    path_or_slug: str = "",
    workspace_root: str = "",
    doc_store: str = "",
    project_root: str = "",
) -> dict:
    """Inspect a decision/verdict markdown doc with citations and addendum supersession banners."""
    from bathos.doc_store import inspect_doc
    from bathos.errors import VerdictError

    if not path_or_slug.strip():
        return {
            "ok": False,
            "error": "path_or_slug is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    try:
        return inspect_doc(
            path_or_slug,
            workspace_root=ws,
            doc_store=doc_store,
        )
    except VerdictError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "error_code": exc.error_code.value,
            "resolution_hint": RESOLUTION_HINTS[exc.error_code],
        }


@cisternal.tool(registry="bathos", name="doc_inspect")
@traced_tool
async def mcp_doc_inspect_tool(
    path_or_slug: str = "",
    workspace_root: str = "",
    doc_store: str = "",
    project_root: str = "",
) -> dict:
    """Inspect a decision/verdict markdown doc with citations and addendum supersession banners."""
    return doc_inspect_tool(
        path_or_slug=path_or_slug,
        workspace_root=workspace_root,
        doc_store=doc_store,
        project_root=project_root,
    )


# ── Epistemic Outcomes & Escalation Packet Tools (#3097) ─────────────────────


def _epistemic_error_dict(exc: Exception) -> dict[str, Any]:
    from bathos.errors import EXCEPTION_TO_CODE

    code = getattr(exc, "code", None)
    if not isinstance(code, BathosErrorCode):
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.EPISTEMIC_OUTCOME_INVALID)
    out: dict[str, Any] = {
        "ok": False,
        "error": str(exc),
        "error_code": code.value,
        "resolution_hint": RESOLUTION_HINTS.get(code, ""),
    }
    errs = getattr(exc, "errors", None)
    if errs:
        out["errors"] = list(errs)
    pid = getattr(exc, "packet_id", None)
    if pid:
        out["packet_id"] = pid
    rid = getattr(exc, "run_id", None)
    if rid:
        out["run_id"] = rid
    return out


def _parse_json_list_or_value(raw: Any, field_name: str) -> list[Any]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError as exc:
            from bathos.errors import EscalationPacketInvalidError

            raise EscalationPacketInvalidError(f"Invalid JSON for {field_name}: {exc}") from exc
        if not isinstance(parsed, list):
            from bathos.errors import EscalationPacketInvalidError

            raise EscalationPacketInvalidError(f"{field_name} JSON must decode to a list")
        return parsed
    from bathos.errors import EscalationPacketInvalidError

    raise EscalationPacketInvalidError(f"{field_name} must be a list or JSON array string")


@cisternal.tool(
    registry="bathos-cli", name="escalation_create", cli_group="escalate", cli_name="create"
)
def escalation_create_tool(
    packet_id: str = "",
    decision_question: str = "",
    what_was_tried: list[str] | None = None,
    evidence_paths: list[str] | None = None,
    options: str | list[dict[str, Any]] | None = None,
    cost_per_option: str | dict[str, Any] | None = None,
    recommendation: str = "",
    recommendation_basis: str = "",
    blocked_scope_description: str = "",
    blocked_scope_independent_work_note: str = "",
    blocked_scope_campaigns: list[str] | None = None,
    blocked_scope_stems: list[str] | None = None,
    blocked_scope_claims: list[str] | None = None,
    blocked_scope_hypotheses: list[str] | None = None,
    blocked_scope_run_ids: list[str] | None = None,
    blocked_scope_paths: list[str] | None = None,
    campaign_id: str = "",
    run_ids: list[str] | None = None,
    stepback_escalation_id: str = "",
    created_by: str = "",
    packet: str | dict[str, Any] | None = None,
    workspace_root: str = "",
    force: bool = False,
    project_root: str = "",
) -> dict:
    """Create and validate a structured `.bth/escalations/<id>.toml` escalation packet."""
    from bathos.epistemic import create_escalation_packet, create_escalation_packet_from_payload
    from bathos.errors import EpistemicError

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    try:
        if packet is not None and packet != "":
            pkt_dict = (
                packet
                if isinstance(packet, (dict, EscalationPacketPayload))
                else _parse_optional_json_dict(packet, "packet")
            )
            created = create_escalation_packet_from_payload(
                pkt_dict,
                workspace_root=ws,
                force=force,
            )
        else:
            parsed_options = _parse_json_list_or_value(options, "options")
            parsed_costs = _parse_optional_json_dict(cost_per_option, "cost_per_option") or {}
            created = create_escalation_packet(
                packet_id=packet_id,
                decision_question=decision_question,
                what_was_tried=list(what_was_tried or []),
                evidence_paths=list(evidence_paths or []),
                options=parsed_options,
                cost_per_option=parsed_costs,
                recommendation=recommendation,
                recommendation_basis=recommendation_basis,
                blocked_scope={
                    "description": blocked_scope_description,
                    "independent_work_note": blocked_scope_independent_work_note,
                    "campaigns": list(blocked_scope_campaigns or []),
                    "stems": list(blocked_scope_stems or []),
                    "claims": list(blocked_scope_claims or []),
                    "hypotheses": list(blocked_scope_hypotheses or []),
                    "run_ids": list(blocked_scope_run_ids or []),
                    "paths": list(blocked_scope_paths or []),
                },
                campaign_id=campaign_id,
                run_ids=list(run_ids or []),
                stepback_escalation_id=stepback_escalation_id,
                created_by=created_by,
                workspace_root=ws,
                force=force,
            )
        return {
            "ok": True,
            "packet": created,
            "id": created["id"],
            "path": created.get("_path", ""),
        }
    except EpistemicError as exc:
        return _epistemic_error_dict(exc)


@cisternal.tool(registry="bathos", name="escalation_create")
@traced_tool
@require_write_token
async def mcp_escalation_create_tool(
    packet_id: str = "",
    decision_question: str = "",
    what_was_tried: list[str] | None = None,
    evidence_paths: list[str] | None = None,
    options: str | list[dict[str, Any]] | None = None,
    cost_per_option: str | dict[str, Any] | None = None,
    recommendation: str = "",
    recommendation_basis: str = "",
    blocked_scope_description: str = "",
    blocked_scope_independent_work_note: str = "",
    blocked_scope_campaigns: list[str] | None = None,
    blocked_scope_stems: list[str] | None = None,
    blocked_scope_claims: list[str] | None = None,
    blocked_scope_hypotheses: list[str] | None = None,
    blocked_scope_run_ids: list[str] | None = None,
    blocked_scope_paths: list[str] | None = None,
    campaign_id: str = "",
    run_ids: list[str] | None = None,
    stepback_escalation_id: str = "",
    created_by: str = "",
    packet: str | dict[str, Any] | None = None,
    workspace_root: str = "",
    force: bool = False,
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Create and validate a structured `.bth/escalations/<id>.toml` escalation packet."""
    return escalation_create_tool(
        packet_id=packet_id,
        decision_question=decision_question,
        what_was_tried=what_was_tried,
        evidence_paths=evidence_paths,
        options=options,
        cost_per_option=cost_per_option,
        recommendation=recommendation,
        recommendation_basis=recommendation_basis,
        blocked_scope_description=blocked_scope_description,
        blocked_scope_independent_work_note=blocked_scope_independent_work_note,
        blocked_scope_campaigns=blocked_scope_campaigns,
        blocked_scope_stems=blocked_scope_stems,
        blocked_scope_claims=blocked_scope_claims,
        blocked_scope_hypotheses=blocked_scope_hypotheses,
        blocked_scope_run_ids=blocked_scope_run_ids,
        blocked_scope_paths=blocked_scope_paths,
        campaign_id=campaign_id,
        run_ids=run_ids,
        stepback_escalation_id=stepback_escalation_id,
        created_by=created_by,
        packet=packet,
        workspace_root=workspace_root,
        force=force,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="escalation_show", cli_group="escalate", cli_name="show"
)
def escalation_show_tool(
    packet_id: str = "",
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Show a structured escalation packet and its effective blocked_scope."""
    from bathos.epistemic import effective_blocked_scope, load_escalation_packet
    from bathos.errors import EpistemicError

    if not packet_id.strip():
        return {
            "ok": False,
            "error": "packet_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    try:
        pkt = load_escalation_packet(packet_id, workspace_root=ws, validate=True)
        eff = effective_blocked_scope(pkt, catalog_dir=cat_dir, workspace_root=ws)
        return {"ok": True, "packet": pkt, "effective_blocked_scope": eff}
    except EpistemicError as exc:
        return _epistemic_error_dict(exc)


@cisternal.tool(registry="bathos", name="escalation_show")
@traced_tool
async def mcp_escalation_show_tool(
    packet_id: str = "",
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """Show a structured escalation packet and its effective blocked_scope."""
    return escalation_show_tool(
        packet_id=packet_id,
        workspace_root=workspace_root,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="escalation_list", cli_group="escalate", cli_name="list"
)
def escalation_list_tool(
    status: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """List escalation packets under .bth/escalations/."""
    from bathos.epistemic import list_escalation_packets

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    packets = list_escalation_packets(workspace_root=ws, status=status or None)
    return {"ok": True, "count": len(packets), "packets": packets}


@cisternal.tool(registry="bathos", name="escalation_list")
@traced_tool
async def mcp_escalation_list_tool(
    status: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """List escalation packets under .bth/escalations/."""
    return escalation_list_tool(
        status=status, workspace_root=workspace_root, project_root=project_root
    )


@cisternal.tool(
    registry="bathos-cli", name="escalation_validate", cli_group="escalate", cli_name="validate"
)
def escalation_validate_tool(
    path_or_id: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """Validate an escalation packet file or packet ID."""
    from bathos.epistemic import validate_escalation_packet_file
    from bathos.errors import EpistemicError

    if not path_or_id.strip():
        return {
            "ok": False,
            "error": "path_or_id is required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    try:
        return validate_escalation_packet_file(path_or_id, workspace_root=ws)
    except EpistemicError as exc:
        return _epistemic_error_dict(exc)


@cisternal.tool(registry="bathos", name="escalation_validate")
@traced_tool
async def mcp_escalation_validate_tool(
    path_or_id: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """Validate an escalation packet file or packet ID."""
    return escalation_validate_tool(
        path_or_id=path_or_id, workspace_root=workspace_root, project_root=project_root
    )


@cisternal.tool(registry="bathos", name="escalation_resolve")
@traced_tool
async def mcp_escalation_resolve_tool(
    packet_id: str = "",
    chosen_option: str = "",
    resolution_note: str = "",
    workspace_root: str = "",
    resolved_by: str = "",
    resolved_kind: str = "chair",
    chair_token: str | None = None,
    project_root: str = "",
) -> dict:
    """Resolve an open escalation packet.

    INVIOLABLE HUMAN CHAIR INVARIANCE:
    In FastMCP, callers are autonomous agents. Any attempt to resolve an
    escalation packet over MCP is strictly and unconditionally refused.
    """
    from bathos.epistemic import resolve_escalation_packet

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    return resolve_escalation_packet(
        packet_id=packet_id,
        chosen_option=chosen_option,
        resolution_note=resolution_note,
        workspace_root=ws,
        resolved_by=resolved_by,
        resolved_kind=resolved_kind,
        chair_token=chair_token,
        strict_agent_refusal=True,
    )


@cisternal.tool(
    registry="bathos-cli", name="outcome_record", cli_group="outcome", cli_name="record"
)
def outcome_record_tool(
    run_id: str = "",
    outcome_label: str = "",
    deciding_check: str = "",
    deciding_check_cost: str | dict[str, Any] | None = None,
    rivals: list[str] | None = None,
    blocked_scope: str | dict[str, Any] | None = None,
    escalation_packet_id: str = "",
    stop_basis: str | dict[str, Any] | None = None,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
) -> dict:
    """Record a validated epistemic disposition on an existing clean completed run."""
    from bathos.epistemic import record_run_epistemic_outcome
    from bathos.errors import EpistemicError

    if not run_id.strip() or not outcome_label.strip():
        return {
            "ok": False,
            "error": "run_id and outcome_label are required",
            "error_code": BathosErrorCode.INVALID_PARAM.value,
            "resolution_hint": RESOLUTION_HINTS[BathosErrorCode.INVALID_PARAM],
        }
    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    try:
        parsed_cost: Any = deciding_check_cost
        if isinstance(deciding_check_cost, str) and deciding_check_cost.strip().startswith("{"):
            parsed_cost = _parse_optional_json_dict(deciding_check_cost, "deciding_check_cost")
        parsed_scope = _parse_optional_json_dict(blocked_scope, "blocked_scope")
        parsed_stop = _parse_optional_json_dict(stop_basis, "stop_basis")
        return record_run_epistemic_outcome(
            run_id,
            outcome_label=outcome_label,
            deciding_check=deciding_check,
            deciding_check_cost=parsed_cost,
            rivals=list(rivals or []) if rivals is not None else None,
            blocked_scope=parsed_scope,
            escalation_packet_id=escalation_packet_id,
            stop_basis=parsed_stop,
            catalog_dir=cat_dir,
            workspace_root=ws,
        )
    except EpistemicError as exc:
        return _epistemic_error_dict(exc)


@cisternal.tool(registry="bathos", name="outcome_record")
@traced_tool
@require_write_token
async def mcp_outcome_record_tool(
    run_id: str = "",
    outcome_label: str = "",
    deciding_check: str = "",
    deciding_check_cost: str | dict[str, Any] | None = None,
    rivals: list[str] | None = None,
    blocked_scope: str | dict[str, Any] | None = None,
    escalation_packet_id: str = "",
    stop_basis: str | dict[str, Any] | None = None,
    catalog_dir: str = "",
    workspace_root: str = "",
    project_root: str = "",
    token: str = "",  # noqa: ARG001 — consumed by @require_write_token, not the tool body
) -> dict:
    """Record a validated epistemic disposition on an existing clean completed run."""
    return outcome_record_tool(
        run_id=run_id,
        outcome_label=outcome_label,
        deciding_check=deciding_check,
        deciding_check_cost=deciding_check_cost,
        rivals=rivals,
        blocked_scope=blocked_scope,
        escalation_packet_id=escalation_packet_id,
        stop_basis=stop_basis,
        catalog_dir=catalog_dir,
        workspace_root=workspace_root,
        project_root=project_root,
    )


@cisternal.tool(
    registry="bathos-cli", name="outcome_blockers", cli_group="outcome", cli_name="blockers"
)
def outcome_blockers_tool(
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """List active epistemic blockers (open escalation packets, unresolved undecidable runs, stopped lines)."""
    from bathos.epistemic import discover_active_epistemic_blockers

    ws = _require_project_root(_coalesce_root(project_root, workspace_root))
    cat_dir = _get_catalog_dir(catalog_dir or None, project_root=ws)
    blk = discover_active_epistemic_blockers(
        workspace_root=ws,
        catalog_dir=cat_dir,
    )
    return {
        "ok": True,
        "open_escalation_packets": [
            {
                "id": p["id"],
                "decision_question": p.get("decision_question", ""),
                "effective_blocked_scope": p["effective_blocked_scope"],
            }
            for p in blk["open_escalation_packets"]
        ],
        "unlinked_escalated_runs": [
            {
                "run_id": e["run"]["id"],
                "packet_id": e.get("packet_id", ""),
                "effective_blocked_scope": e["effective_blocked_scope"],
            }
            for e in blk["unlinked_escalated_runs"]
        ],
        "unresolved_undecidable_runs": [
            {
                "run_id": u["run"]["id"],
                "epistemic_outcome": (u["run"].get("metadata") or {}).get("epistemic_outcome", {}),
                "blocked_scope": u["blocked_scope"],
            }
            for u in blk["unresolved_undecidable_runs"]
        ],
        "active_stopped_runs": [
            {
                "run_id": s["run"]["id"],
                "epistemic_outcome": (s["run"].get("metadata") or {}).get("epistemic_outcome", {}),
                "blocked_scope": s["blocked_scope"],
            }
            for s in blk["active_stopped_runs"]
        ],
    }


@cisternal.tool(registry="bathos", name="outcome_blockers")
@traced_tool
async def mcp_outcome_blockers_tool(
    workspace_root: str = "",
    catalog_dir: str = "",
    project_root: str = "",
) -> dict:
    """List active epistemic blockers (open escalation packets, unresolved undecidable runs, stopped lines)."""
    return outcome_blockers_tool(
        workspace_root=workspace_root,
        catalog_dir=catalog_dir,
        project_root=project_root,
    )


_WIRED = wire(
    app,
    registry="bathos",
    expected=[
        "list_runs",
        "judgement_record",
        "cleanroom_session_open",
        "cleanroom_session_seal",
        "cleanroom_policy_generate",
        "cleanroom_policy_latch",
        "cleanroom_canary_plant",
        "cleanroom_canary_verify",
        "cleanroom_policy_evidence",
        "cleanroom_audit",
        "cleanroom_spec_scan",
        "registry_show",
        "registry_drift",
        "registry_lint",
        "registry_prove",
        "registry_review",
        "registry_review_check",
        "find_runs",
        "get_run",
        "run_premises",
        "calibration_summary",
        "cite_run",
        "verify_citations",
        "lineage_prov",
        "run_sql",
        "resolve_pin",
        "get_trust_state",
        "query_attestation",
        "read_campaign_report",
        "read_figure_manifest",
        "figure_lookup",
        "list_candidates",
        "anchor_insert",
        "anchor_get",
        "anchor_find",
        "figure_entry_register",
        "attestation_scaffold",
        "attestation_validate",
        "attestation_register",
        "graduate_product",
        "compact",
        "archive",
        "check",
        "capability_probe",
        "sync",
        "bundle_export",
        "bundle_import",
        "init",
        "log_restore",
        "run",
        "campaign_create",
        "campaign_list",
        "campaign_review",
        "campaign_approval_status",
        "campaign_conclude",
        "postmortem_scaffold",
        "postmortem_validate",
        "postmortem_get",
        "claim_scaffold",
        "claim_validate",
        "claim_register",
        "gate_stamp",
        "gate_status",
        "claim_attest_parity",
        "validate_sidecar",
        "list_outputs",
        "outputs_summary",
        "outputs_hash",
        "outputs_adopt",
        "outputs_where",
        "cold_outputs",
        "warm_outputs",
        "campaign_add",
        "campaign_show",
        "add_campaign_edge",
        "get_campaign_parents",
        "add_run_edge",
        "get_run_parents",
        "verify",
        "lint",
        "doctor",
        "repair_scan",
        "repair",
        "reference_list",
        "reference_get",
        "reference_search",
        "reference_applicable",
        "archive_artifact",
        "restore",
        "reap",
        "backfill_declarations",
        "blast_radius_assess",
        "blast_radius_clear",
        "get_blast_radius_status",
        "lock_materialize",
        "lock_relocate",
        "lock_untrack",
        "lock_push",
        "lock_fetch",
        "doc_schema",
        "claim_author",
        "new_experiment",
        "migrate_to_log",
        "consolidate_catalog",
        "stepback_status",
        "stepback_trigger",
        "stepback_run",
        "stepback_record",
        "stepback_review",
        "stepback_escalate",
        "stepback_show",
        "stepback_list",
        "stepback_resolve",
        "stepback_brief",
        "stepback_snooze",
        "defect_declare",
        "defect_list",
        "finding_create",
        "finding_update",
        "finding_get",
        "finding_list",
        "supersede_edge_add",
        "session_start",
        "archive_sweep",
        "telemetry_rotate",
        "charter_status",
        "charter_draft",
        "charter_pivot",
        "charter_confirm",
        "bearings_packet",
        "bearings_record",
        "bearings_compare",
        "observe",
        "appraise",
        "parity_register",
        "parity_dialogue_plan",
        "parity_author_declaration",
        "parity_where_registered",
        "parity_amend",
        "parity_checklist_import",
        "parity_discrepancies_register",
        "parity_metrics_list",
        "parity_metrics_by_output",
        "parity_metrics_by_tool",
        "parity_metric_precedent",
        "parity_metrics_verify",
        "parity_metrics_graduation_report",
        "parity_audit",
        "parity_ledger_backfill",
        "parity_stale",
        "parity_readiness",
        "parity_report_diff",
        "parity_report_show",
        "parity_history",
        "parity_regrade",
        "parity_supersede",
        "closing_verify",
        "closing_dry_run",
        # closure register (#3350)
        "avenue_record",
        "avenue_update",
        "avenue_reopen",
        "avenue_show",
        "avenue_list",
        "avenue_validate",
        # structured verdicts, addenda, & doc inspect (#3352, #3354)
        "verdict_get",
        "verdict_list",
        "verdict_validate",
        "doc_inspect",
        # direction checks (#3353)
        "direction_check",
        "direction_unrun_arms",
        "direction_rollup",
        "direction_bind",
        # epistemic outcomes & escalation packets (#3097)
        "escalation_create",
        "escalation_show",
        "escalation_list",
        "escalation_validate",
        "escalation_resolve",
        "outcome_record",
        "outcome_blockers",
    ],
)


def mcp_server():
    """Entry point for MCP server (stdio transport).

    Called by the bth-mcp entry point (`bathos.entry:mcp_main`).
    """
    global _MCP_SERVER_PROCESS
    prev = _MCP_SERVER_PROCESS
    _MCP_SERVER_PROCESS = True
    try:
        init_server_telemetry()
        # The caller owns this process, so write tools need no token (debt #2841).
        # Pin the transport: a bare run() follows FASTMCP_TRANSPORT, which could
        # serve HTTP while the process is marked as stdio.
        mark_stdio_transport()
        app.run(transport="stdio")
    finally:
        _MCP_SERVER_PROCESS = prev
