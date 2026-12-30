"""Parity-store location resolver and dual-layout content-addressed store (WP01/WP54).

Spec 261123 §3.1, §12.2 WP01, and WP54:
- Resolution order:
  1. explicit `--parity-store` argument
  2. `BTH_PARITY_STORE` (`""` or `"none"` disables)
  3. `[tool.bathos.parity] store` in nearest `pyproject.toml`
  4. `${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml` `[parity] store`
  5. off (no default path in library code)
- Plain content-addressed layout (Rings 0-4): ``<store>/<sha[:2]>/<sha>`` and loose unit dirs
- Packed-unit bundles via ``cisternal_core.pack``: ``members.tar.zst`` + ``members.idx.json`` +
  ``unit.json`` / ``alynxr_unit.json`` (``alynxr.unit_pack/1``, ``xtrax.unit_pack/1``,
  ``cisternal_core.unit_pack/1``) as well as standalone ``.tar`` / ``.tar.zst`` unit bundles,
  with dual-layout Ring 0-4 reading and strict checksum/digest verification.
- Atomic per-writer writes via temp file + ``os.replace``.
- Pre-write file-count and byte-quota check emitting a warning when exceeded.

Supported filesystem semantics:
- Requires a POSIX-compliant local or shared filesystem providing atomic same-filesystem
  ``os.replace`` and ``os.fsync`` durability (and atomic ``os.link`` plus advisory
  ``fcntl.flock`` for ledger writes). Object stores and non-POSIX filesystems lacking
  atomic rename/hard-link semantics are not supported.
"""

from __future__ import annotations

import ast
import contextlib
import contextvars
import errno
import hashlib
import importlib
import io
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import tarfile
import tempfile
import tomllib
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard

from bathos.errors import ParityStoreError
from bathos.parity.code_origin import note_blob_read

logger = logging.getLogger(__name__)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_HEX_PREFIX_RE = re.compile(r"^[0-9a-f]{4,64}\Z")

LAYER_CLI = "cli_arg"
LAYER_ENV = "env:BTH_PARITY_STORE"
LAYER_PYPROJECT = "pyproject:[tool.bathos.parity]"
LAYER_XDG = "xdg:config.toml"
LAYER_OFF = "off"
ALLOW_IN_REPO_ENV = "BTH_ALLOW_IN_REPO_PARITY_STORE"
_ALLOW_IN_REPO_CTX: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "bathos.allow_in_repo_parity_store", default=False
)


@contextlib.contextmanager
def allow_in_repo_parity_store(enabled: bool = True):
    """Temporarily allow resolving an in-repo parity store within the current context."""
    token = _ALLOW_IN_REPO_CTX.set(bool(enabled))
    try:
        yield
    finally:
        _ALLOW_IN_REPO_CTX.reset(token)


def find_in_repo_store_root(store_path: Path) -> tuple[Path, str] | None:
    """Return ``(repo_root, marker)`` if *store_path* lies inside a ``.git`` or ``.myxcel_provenance.json`` root."""
    resolved = store_path.expanduser().resolve()
    for ancestor in (resolved, *resolved.parents):
        if os.path.lexists(ancestor / ".git"):
            return ancestor, ".git"
        if os.path.lexists(ancestor / ".myxcel_provenance.json"):
            return ancestor, ".myxcel_provenance.json"
    return None


def _guard_store_location(
    store_path: Path,
    *,
    source: str,
    allow_in_repo: bool,
) -> None:
    if allow_in_repo:
        return
    hit = find_in_repo_store_root(store_path)
    if hit is None:
        return
    repo_root, marker = hit
    raise ParityStoreError(
        f"Refusing in-repo parity store path {store_path} (resolved via {source}) inside "
        f"{marker} root {repo_root}: parity stores must live outside versioned or synced "
        "checkouts. Move the store outside the checkout, or opt in explicitly with "
        f"allow_in_repo=True, --allow-in-repo-store, or {ALLOW_IN_REPO_ENV}=1."
    )

UNIT_RECORD_FILENAME = "unit.json"
ALYNXR_RECORD_FILENAME = "alynxr_unit.json"
PACK_FILE = "members.tar.zst"
PACK_INDEX = "members.idx.json"
PACK_FORMAT = "tar.zst+frame-index/1"
SUPPORTED_UNIT_PACK_SCHEMAS = frozenset(
    {"alynxr.unit_pack/1", "xtrax.unit_pack/1", "cisternal_core.unit_pack/1"}
)
SUPPORTED_UNIT_PACK_FORMATS = frozenset({"tar.zst+frame-index/1", "alynxr.unit_pack/1"})
CAS_PACKS_DIR = "packs"


def validate_safe_store_segment(value: Any, field_name: str) -> str:
    """Validate that *value* is a single safe path segment (no traversal or separators)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {field_name}: must be a non-empty string")
    seg = value.strip()
    if seg != value:
        raise ValueError(f"Invalid {field_name}: leading or trailing whitespace not allowed ({value!r})")
    if (
        "\x00" in seg
        or "/" in seg
        or "\\" in seg
        or ".." in seg
        or seg.startswith(".")
        or Path(seg).is_absolute()
    ):
        raise ValueError(f"Invalid {field_name}: path traversal or separator not allowed ({value!r})")
    return seg


class ParityStoreConfigError(ValueError):
    """Raised when a configuration file for the parity store is malformed."""


class ParityBundleIntegrityError(ValueError):
    """Raised when a parity-store blob, packed unit, or bundle archive fails verification."""


class ParityStoreUnavailableError(RuntimeError):
    """Raised when a step requires a parity store and resolution ended in off/disabled."""

    def __init__(self, resolution: ParityStoreResolution) -> None:
        self.resolution = resolution
        super().__init__(
            f"Store for parity records is not configured ({resolution.source}). Resolution trace:\n"
            + resolution.format_trace()
        )


@dataclass(frozen=True)
class ResolutionLayer:
    """One step inspected during parity-store resolution."""

    name: str
    status: str  # "selected" | "disabled" | "absent" | "unset" | "empty" | "not_configured"
    detail: str


@dataclass(frozen=True)
class ParityStoreResolution:
    """Result of resolving the parity-store location across the five precedence layers."""

    path: Path | None
    source: str
    trace: tuple[ResolutionLayer, ...]
    max_files: int | None = None
    max_bytes: int | None = None

    def format_trace(self) -> str:
        """Render a human-readable trace naming every layer."""
        lines = [f"- {layer.name}: {layer.status} ({layer.detail})" for layer in self.trace]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        """Serialize resolution outcome to a JSON-compatible dictionary."""
        return {
            "path": str(self.path) if self.path is not None else None,
            "source": self.source,
            "max_files": self.max_files,
            "max_bytes": self.max_bytes,
            "trace": [
                {"name": layer.name, "status": layer.status, "detail": layer.detail}
                for layer in self.trace
            ],
        }


def _resolve_store_path(raw: str, *, base_dir: Path) -> Path:
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve()


def _find_nearest_pyproject(start_dir: Path) -> Path | None:
    cur = start_dir.resolve()
    for parent in (cur, *cur.parents):
        candidate = parent / "pyproject.toml"
        if candidate.is_file():
            return candidate
    return None


def _parse_int_quota(val: Any, *, field_name: str, config_path: Path) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ParityStoreConfigError(
            f"Malformed parity store config in {config_path}: {field_name!r} must be a non-negative integer, got {val!r}"
        )
    return val


def _read_pyproject_parity(pyproject_path: Path) -> tuple[Path | None, int | None, int | None, str, str]:
    try:
        raw_bytes = pyproject_path.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityStoreConfigError(
            f"Malformed pyproject.toml at {pyproject_path}: {exc}"
        ) from exc

    tool = data.get("tool")
    if tool is None:
        return None, None, None, "absent", f"{pyproject_path}: no [tool] table"
    if not isinstance(tool, dict):
        raise ParityStoreConfigError(
            f"Malformed pyproject.toml at {pyproject_path}: [tool] must be a table"
        )
    bathos_tbl = tool.get("bathos")
    if bathos_tbl is None:
        return None, None, None, "absent", f"{pyproject_path}: no [tool.bathos] table"
    if not isinstance(bathos_tbl, dict):
        raise ParityStoreConfigError(
            f"Malformed pyproject.toml at {pyproject_path}: [tool.bathos] must be a table"
        )
    parity_tbl = bathos_tbl.get("parity")
    if parity_tbl is None:
        return None, None, None, "absent", f"{pyproject_path}: no [tool.bathos.parity] table"
    if not isinstance(parity_tbl, dict):
        raise ParityStoreConfigError(
            f"Malformed pyproject.toml at {pyproject_path}: [tool.bathos.parity] must be a table"
        )

    max_files = _parse_int_quota(
        parity_tbl.get("max_files"), field_name="max_files", config_path=pyproject_path
    )
    max_bytes = _parse_int_quota(
        parity_tbl.get("max_bytes"), field_name="max_bytes", config_path=pyproject_path
    )
    store_val = parity_tbl.get("store")
    if store_val is None:
        return None, max_files, max_bytes, "absent", f"{pyproject_path}: [tool.bathos.parity].store not set"
    if not isinstance(store_val, str):
        raise ParityStoreConfigError(
            f"Malformed pyproject.toml at {pyproject_path}: [tool.bathos.parity].store must be a string, got {type(store_val).__name__}"
        )
    stripped = store_val.strip()
    if not stripped or stripped.lower() == "none":
        return None, max_files, max_bytes, "disabled", f"{pyproject_path}: [tool.bathos.parity].store disabled ({stripped!r})"
    resolved = _resolve_store_path(stripped, base_dir=pyproject_path.parent)
    return resolved, max_files, max_bytes, "selected", f"{pyproject_path}: {resolved}"


def _read_xdg_parity(config_path: Path) -> tuple[Path | None, int | None, int | None, str, str]:
    try:
        raw_bytes = config_path.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityStoreConfigError(
            f"Malformed XDG bathos config at {config_path}: {exc}"
        ) from exc

    parity_tbl = data.get("parity")
    if parity_tbl is None:
        return None, None, None, "absent", f"{config_path}: no [parity] table"
    if not isinstance(parity_tbl, dict):
        raise ParityStoreConfigError(
            f"Malformed XDG bathos config at {config_path}: [parity] must be a table"
        )
    max_files = _parse_int_quota(
        parity_tbl.get("max_files"), field_name="max_files", config_path=config_path
    )
    max_bytes = _parse_int_quota(
        parity_tbl.get("max_bytes"), field_name="max_bytes", config_path=config_path
    )
    store_val = parity_tbl.get("store")
    if store_val is None:
        return None, max_files, max_bytes, "absent", f"{config_path}: [parity].store not set"
    if not isinstance(store_val, str):
        raise ParityStoreConfigError(
            f"Malformed XDG bathos config at {config_path}: [parity].store must be a string, got {type(store_val).__name__}"
        )
    stripped = store_val.strip()
    if not stripped or stripped.lower() == "none":
        return None, max_files, max_bytes, "disabled", f"{config_path}: [parity].store disabled ({stripped!r})"
    resolved = _resolve_store_path(stripped, base_dir=config_path.parent)
    return resolved, max_files, max_bytes, "selected", f"{config_path}: {resolved}"


def _resolve_xdg_config_path(environ: Mapping[str, str]) -> tuple[Path, str]:
    xdg_raw = environ.get("XDG_CONFIG_HOME")
    if xdg_raw is None:
        xdg_base = Path.home() / ".config"
        xdg_note = f"default ~/.config ({xdg_base})"
    elif not xdg_raw.strip():
        xdg_base = Path.home() / ".config"
        xdg_note = f"XDG_CONFIG_HOME empty -> {xdg_base}"
    else:
        xdg_candidate = Path(xdg_raw).expanduser()
        if not xdg_candidate.is_absolute():
            xdg_base = Path.home() / ".config"
            xdg_note = f"XDG_CONFIG_HOME relative ({xdg_raw!r}) ignored -> {xdg_base}"
        else:
            xdg_base = xdg_candidate
            xdg_note = f"XDG_CONFIG_HOME={xdg_base}"
    return xdg_base / "bathos" / "config.toml", xdg_note


def resolve_start_dir(path: Path | str | None = None) -> Path:
    """Return the directory used to anchor parity-store config resolution for *path*."""
    if path is None:
        return Path.cwd().resolve()
    p = Path(path).resolve()
    return p if p.is_dir() else p.parent


def _collect_quota_fallbacks(cwd: Path, environ: Mapping[str, str]) -> tuple[int | None, int | None]:
    """Read optional quota overrides from pyproject.toml -> XDG (raising on malformed config)."""
    p_files: int | None = None
    p_bytes: int | None = None
    x_files: int | None = None
    x_bytes: int | None = None
    pyproject_path = _find_nearest_pyproject(cwd)
    if pyproject_path is not None:
        _pp, p_files, p_bytes, _pst, _pd = _read_pyproject_parity(pyproject_path)
    xdg_config, _note = _resolve_xdg_config_path(environ)
    if xdg_config.is_file():
        _xp, x_files, x_bytes, _xst, _xd = _read_xdg_parity(xdg_config)
    return (
        p_files if p_files is not None else x_files,
        p_bytes if p_bytes is not None else x_bytes,
    )


def resolve_parity_store(
    *,
    explicit: str | Path | None = None,
    start_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_in_repo: bool = False,
) -> ParityStoreResolution:
    """Resolve the parity-store location across the 5 documented layers.

    Precedence:
    1. explicit ``--parity-store`` argument
    2. ``BTH_PARITY_STORE`` environment variable (``""`` or ``"none"`` disables)
    3. ``[tool.bathos.parity] store`` in nearest ``pyproject.toml``
    4. ``${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml`` ``[parity] store``
    5. off (no default path in library code)

    Malformed config files always raise :class:`ParityStoreConfigError`.
    Resolved store paths inside a ``.git`` checkout or ``.myxcel_provenance.json``
    root raise :class:`ParityStoreError` unless ``allow_in_repo=True``,
    ``BTH_ALLOW_IN_REPO_PARITY_STORE=1``, or CLI ``--allow-in-repo-store`` is set.
    """
    environ = os.environ if env is None else env
    cwd = (start_dir or Path.cwd()).resolve()
    trace: list[ResolutionLayer] = []
    env_allow = str(environ.get(ALLOW_IN_REPO_ENV, "")).strip().lower() in ("1", "true", "yes")
    effective_allow_in_repo = bool(allow_in_repo) or env_allow or _ALLOW_IN_REPO_CTX.get()

    # Layer 1: Explicit CLI / function argument
    if explicit is not None:
        raw_explicit = str(explicit).strip()
        if not raw_explicit or raw_explicit.lower() == "none":
            trace.append(ResolutionLayer(LAYER_CLI, "disabled", f"explicit={raw_explicit!r}"))
            return ParityStoreResolution(path=None, source=f"{LAYER_CLI}:disabled", trace=tuple(trace))
        resolved_cli = _resolve_store_path(raw_explicit, base_dir=cwd)
        trace.append(ResolutionLayer(LAYER_CLI, "selected", str(resolved_cli)))
        q_files, q_bytes = _collect_quota_fallbacks(cwd, environ)
        _guard_store_location(
            resolved_cli, source=LAYER_CLI, allow_in_repo=effective_allow_in_repo
        )
        return ParityStoreResolution(
            path=resolved_cli,
            source=LAYER_CLI,
            trace=tuple(trace),
            max_files=q_files,
            max_bytes=q_bytes,
        )
    trace.append(ResolutionLayer(LAYER_CLI, "unset", "not passed"))

    # Layer 2: BTH_PARITY_STORE environment variable
    if "BTH_PARITY_STORE" in environ:
        raw_env = environ["BTH_PARITY_STORE"].strip()
        if not raw_env or raw_env.lower() == "none":
            trace.append(ResolutionLayer(LAYER_ENV, "disabled", f"value={raw_env!r}"))
            return ParityStoreResolution(path=None, source=f"{LAYER_ENV}:disabled", trace=tuple(trace))
        resolved_env = _resolve_store_path(raw_env, base_dir=cwd)
        trace.append(ResolutionLayer(LAYER_ENV, "selected", str(resolved_env)))
        q_files, q_bytes = _collect_quota_fallbacks(cwd, environ)
        _guard_store_location(
            resolved_env, source=LAYER_ENV, allow_in_repo=effective_allow_in_repo
        )
        return ParityStoreResolution(
            path=resolved_env,
            source=LAYER_ENV,
            trace=tuple(trace),
            max_files=q_files,
            max_bytes=q_bytes,
        )
    trace.append(ResolutionLayer(LAYER_ENV, "unset", "BTH_PARITY_STORE not set"))

    # Layer 3: Nearest pyproject.toml [tool.bathos.parity]
    p_files: int | None = None
    p_bytes: int | None = None
    pyproject_path = _find_nearest_pyproject(cwd)
    if pyproject_path is not None:
        p_path, p_files, p_bytes, p_status, p_detail = _read_pyproject_parity(pyproject_path)
        if p_status == "selected" and p_path is not None:
            trace.append(ResolutionLayer(LAYER_PYPROJECT, "selected", p_detail))
            xdg_config, _xdg_note = _resolve_xdg_config_path(environ)
            x_files: int | None = None
            x_bytes: int | None = None
            if xdg_config.is_file():
                _xp, x_files, x_bytes, _xst, _xd = _read_xdg_parity(xdg_config)
            _guard_store_location(
                p_path, source=LAYER_PYPROJECT, allow_in_repo=effective_allow_in_repo
            )
            return ParityStoreResolution(
                path=p_path,
                source=LAYER_PYPROJECT,
                trace=tuple(trace),
                max_files=p_files if p_files is not None else x_files,
                max_bytes=p_bytes if p_bytes is not None else x_bytes,
            )
        if p_status == "disabled":
            trace.append(ResolutionLayer(LAYER_PYPROJECT, "disabled", p_detail))
            return ParityStoreResolution(
                path=None,
                source=f"{LAYER_PYPROJECT}:disabled",
                trace=tuple(trace),
                max_files=p_files,
                max_bytes=p_bytes,
            )
        trace.append(ResolutionLayer(LAYER_PYPROJECT, "absent", p_detail))
    else:
        trace.append(ResolutionLayer(LAYER_PYPROJECT, "absent", f"no pyproject.toml found from {cwd}"))

    # Layer 4: ${XDG_CONFIG_HOME:-~/.config}/bathos/config.toml [parity]
    xdg_config, xdg_note = _resolve_xdg_config_path(environ)
    if xdg_config.is_file():
        x_path, x_files, x_bytes, x_status, x_detail = _read_xdg_parity(xdg_config)
        eff_files = x_files if x_files is not None else p_files
        eff_bytes = x_bytes if x_bytes is not None else p_bytes
        if x_status == "selected" and x_path is not None:
            trace.append(ResolutionLayer(LAYER_XDG, "selected", x_detail))
            _guard_store_location(
                x_path, source=LAYER_XDG, allow_in_repo=effective_allow_in_repo
            )
            return ParityStoreResolution(
                path=x_path,
                source=LAYER_XDG,
                trace=tuple(trace),
                max_files=eff_files,
                max_bytes=eff_bytes,
            )
        if x_status == "disabled":
            trace.append(ResolutionLayer(LAYER_XDG, "disabled", x_detail))
            return ParityStoreResolution(
                path=None,
                source=f"{LAYER_XDG}:disabled",
                trace=tuple(trace),
                max_files=eff_files,
                max_bytes=eff_bytes,
            )
        trace.append(ResolutionLayer(LAYER_XDG, "absent", x_detail))
    else:
        trace.append(ResolutionLayer(LAYER_XDG, "absent", f"{xdg_config} does not exist ({xdg_note})"))

    # Layer 5: off
    trace.append(ResolutionLayer(LAYER_OFF, "selected", "no store configured"))
    return ParityStoreResolution(path=None, source=LAYER_OFF, trace=tuple(trace))


def require_parity_store(
    *,
    explicit: str | Path | None = None,
    start_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_in_repo: bool = False,
) -> tuple[ParityStore, ParityStoreResolution]:
    """Resolve and open a :class:`ParityStore`, raising with full trace if off."""
    res = resolve_parity_store(
        explicit=explicit, start_dir=start_dir, env=env, allow_in_repo=allow_in_repo
    )
    if res.path is None:
        raise ParityStoreUnavailableError(res)
    return ParityStore(res.path, max_files=res.max_files, max_bytes=res.max_bytes), res


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Atomically write bytes to *target* via temp file + ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(target: Path, payload: Any) -> None:
    """Deterministically serialize *payload* as JSON and write atomically."""
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    atomic_write_bytes(target, text.encode("utf-8"))


@dataclass(frozen=True)
class ParityUnitBundleInfo:
    """Verified descriptor for a loose or packed Ring 0-4 parity-store unit bundle."""

    relpath: str
    layout: str
    content_digest: str
    record_digest: str | None
    storage_schema: str | None
    n_members: int
    members: tuple[str, ...]
    pack_sha256: str | None = None
    index_sha256: str | None = None


def _require_pack_module() -> Any:
    """Import ``cisternal_core.pack`` unconditionally; raise ``ImportError`` if absent."""
    try:
        return importlib.import_module("cisternal_core.pack")
    except ImportError as exc:
        raise ImportError(
            "bathos.parity.store packed-unit operations require cisternal-core>=0.1.0 "
            "(module 'cisternal_core.pack' is not installed)."
        ) from exc


def _assert_no_symlink_components(root: Path, target: Path, *, label: str) -> None:
    """Refuse any symlink along *target* relative to *root*."""
    root_abs = os.path.abspath(root)
    target_abs = os.path.abspath(target)
    if target_abs == root_abs:
        return
    rel = os.path.relpath(target_abs, root_abs)
    cur = root_abs
    for part in Path(rel).parts:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise ParityBundleIntegrityError(f"Refusing symlink in parity store path {label!r}: {cur}")


def _read_regular_no_follow(root: Path, path: Path, *, label: str) -> bytes:
    """Read a regular non-symlink file inside *root* using ``O_NOFOLLOW``."""
    _assert_no_symlink_components(root, path, label=label)
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Parity store object missing: {label} ({path})") from exc
    except OSError as exc:
        raise ParityBundleIntegrityError(f"Unreadable parity store object {label!r}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ParityBundleIntegrityError(f"Refusing symlink in parity store: {label!r}")
    if not stat.S_ISREG(st.st_mode):
        raise ParityBundleIntegrityError(f"Refusing non-regular file in parity store: {label!r}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ParityBundleIntegrityError(f"Refusing symlink in parity store: {label!r}") from None
        raise ParityBundleIntegrityError(f"Unreadable parity store object {label!r}: {exc}") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise ParityBundleIntegrityError(f"Parity store file replaced while reading: {label!r}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)


def _validate_tar_member_path(raw_name: str, *, pax_path: str | None = None) -> str:
    """Validate that a tar member path is a normalized relative POSIX path without traversal."""
    candidates = [raw_name]
    if pax_path is not None:
        if pax_path != raw_name:
            raise ParityBundleIntegrityError(
                f"PAX path header {pax_path!r} disagrees with tar header name {raw_name!r}"
            )
        candidates.append(pax_path)
    for name in candidates:
        if not isinstance(name, str) or not name:
            raise ParityBundleIntegrityError(f"Empty tar member path: {name!r}")
        if "\x00" in name:
            raise ParityBundleIntegrityError(f"NUL byte in tar member path: {name!r}")
        if "\\" in name:
            raise ParityBundleIntegrityError(f"Backslash forbidden in tar member path: {name!r}")
        if name.startswith("/") or name.endswith("/"):
            raise ParityBundleIntegrityError(f"Absolute or directory tar member path forbidden: {name!r}")
        parts = name.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ParityBundleIntegrityError(f"Path traversal in tar member path: {name!r}")
        if posixpath.normpath(name) != name:
            raise ParityBundleIntegrityError(f"Non-canonical tar member path: {name!r}")
    return raw_name


def _decompress_zstd_bytes(data: bytes, *, label: str) -> bytes:
    """Decompress single- or multi-frame zstd bytes, raising ``ParityBundleIntegrityError`` on error."""
    dctx = zstandard.ZstdDecompressor()
    try:
        with dctx.stream_reader(io.BytesIO(data)) as reader:
            return reader.read()
    except (zstandard.ZstdError, OSError, EOFError) as exc:
        raise ParityBundleIntegrityError(f"Corrupt zstd stream in {label!r}: {exc}") from exc


def _resolve_unit_record_name(unit_dir: Path) -> str | None:
    if os.path.lexists(unit_dir / UNIT_RECORD_FILENAME):
        return UNIT_RECORD_FILENAME
    if os.path.lexists(unit_dir / ALYNXR_RECORD_FILENAME):
        return ALYNXR_RECORD_FILENAME
    return None


def _is_archive_bundle_path(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".tar.zst") or name.endswith(".tar")


def _verify_alynxr_packed_dir(
    store_root: Path,
    unit_dir: Path,
    relpath: str,
    record_name: str,
    record: Mapping[str, Any],
    *,
    expected_content_digest: str | None = None,
    verify_pack: bool = True,
) -> tuple[ParityUnitBundleInfo, str, dict[str, Any]]:
    pack_mod = _require_pack_module()
    if record.get("complete") is not True:
        raise ParityBundleIntegrityError(f"{relpath} ({record_name} completion stamp is not complete)")
    storage = record.get("storage")
    if not isinstance(storage, Mapping) or not storage.get("pack"):
        raise ParityBundleIntegrityError(f"{relpath} (missing packed storage metadata)")
    storage_schema = storage.get("schema")
    storage_format = storage.get("format")
    if storage_schema is not None and storage_schema not in SUPPORTED_UNIT_PACK_SCHEMAS:
        raise ParityBundleIntegrityError(
            f"{relpath} (unsupported unit storage schema {storage_schema!r})"
        )
    if storage_schema is None and storage_format not in SUPPORTED_UNIT_PACK_FORMATS:
        raise ParityBundleIntegrityError(
            f"{relpath} (missing unit storage schema for format {storage_format!r})"
        )
    if storage_format is not None and storage_format not in SUPPORTED_UNIT_PACK_FORMATS:
        raise ParityBundleIntegrityError(
            f"{relpath} (unsupported unit pack format {storage_format!r})"
        )
    pack_name = str(storage.get("pack", PACK_FILE))
    index_name = str(storage.get("index", PACK_INDEX))
    for label, fname in (("pack", pack_name), ("index", index_name)):
        if not fname or "/" in fname or "\\" in fname or "\x00" in fname or fname in (".", ".."):
            raise ParityBundleIntegrityError(f"{relpath} (invalid storage.{label} filename {fname!r})")
    if pack_name in (record_name, index_name) or index_name == record_name:
        raise ParityBundleIntegrityError(f"{relpath} (conflicting storage filenames)")
    pack_sha = storage.get("pack_sha256")
    index_sha = storage.get("index_sha256")
    if not isinstance(pack_sha, str) or not _HEX64_RE.match(pack_sha.lower()):
        raise ParityBundleIntegrityError(f"{relpath} (invalid or missing storage.pack_sha256)")
    if not isinstance(index_sha, str) or not _HEX64_RE.match(index_sha.lower()):
        raise ParityBundleIntegrityError(f"{relpath} (invalid or missing storage.index_sha256)")
    pack_size = storage.get("pack_size")
    if pack_size is not None and (
        isinstance(pack_size, bool) or not isinstance(pack_size, int) or pack_size < 0
    ):
        raise ParityBundleIntegrityError(f"{relpath} (invalid storage.pack_size {pack_size!r})")

    idx_bytes = _read_regular_no_follow(store_root, unit_dir / index_name, label=f"{relpath}/{index_name}")
    if hashlib.sha256(idx_bytes).hexdigest() != index_sha.lower():
        raise ParityBundleIntegrityError(f"{relpath} ({index_name} differs from index_sha256)")
    try:
        idx_doc = json.loads(idx_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityBundleIntegrityError(f"{relpath} (invalid {index_name} JSON: {exc})") from exc
    members = idx_doc.get("members") if isinstance(idx_doc, dict) else None
    if not isinstance(members, dict):
        raise ParityBundleIntegrityError(f"{relpath} ({index_name} missing members mapping)")
    n_members = storage.get("n_members")
    if n_members is not None and (
        isinstance(n_members, bool) or not isinstance(n_members, int) or n_members != len(members)
    ):
        raise ParityBundleIntegrityError(
            f"{relpath} ({index_name} member count {len(members)} != storage.n_members {n_members})"
        )

    excluded = {record_name, pack_name, index_name}
    member_shas: dict[str, str] = {}
    for mrel, meta in members.items():
        if (
            not isinstance(mrel, str)
            or not pack_mod.is_plain_relpath(mrel)
            or mrel in excluded
            or not isinstance(meta, Mapping)
            or not isinstance(meta.get("sha256"), str)
            or not _HEX64_RE.match(meta["sha256"].lower())
        ):
            raise ParityBundleIntegrityError(f"{relpath} (bad member entry {mrel!r} in {index_name})")
        member_shas[mrel] = meta["sha256"].lower()

    inner_record = record.get("record")
    inner_record_sha = record.get("record_sha256")
    if isinstance(inner_record, str) and inner_record and member_shas.get(inner_record) != inner_record_sha:
        raise ParityBundleIntegrityError(
            f"{relpath} ({record_name} record_sha256 mismatch for {inner_record!r})"
        )
    computed_digest = str(pack_mod.digest_of_members(member_shas))
    if expected_content_digest is not None and computed_digest != expected_content_digest.lower():
        raise ParityBundleIntegrityError(
            f"{relpath} (content_digest mismatch: expected {expected_content_digest.lower()}, got {computed_digest})"
        )
    pack_path = unit_dir / pack_name
    _assert_no_symlink_components(store_root, pack_path, label=f"{relpath}/{pack_name}")
    if verify_pack:
        try:
            pack_mod.verify_pack_blob(pack_path, pack_sha.lower(), expected_size=pack_size)
        except pack_mod.UnitPackRefused as exc:
            raise ParityBundleIntegrityError(f"{relpath} ({exc.detail})") from exc
        except OSError as exc:
            raise ParityBundleIntegrityError(f"{relpath} (pack unreadable: {exc})") from exc

    info = ParityUnitBundleInfo(
        relpath=relpath,
        layout="packed_unit",
        content_digest=computed_digest,
        record_digest=str(inner_record_sha) if isinstance(inner_record_sha, str) else None,
        storage_schema=str(storage_schema or storage_format),
        n_members=len(members),
        members=tuple(sorted(member_shas)),
        pack_sha256=pack_sha.lower(),
        index_sha256=index_sha.lower(),
    )
    return info, record_name, dict(members)


def _verify_packed_unit_dir(
    store_root: Path,
    unit_dir: Path,
    relpath: str,
    *,
    expected_content_digest: str | None = None,
    verify_pack: bool = True,
) -> tuple[ParityUnitBundleInfo, str, dict[str, Any]]:
    """Verify a packed ``cisternal_core.pack`` unit directory (``unit.json`` or ``alynxr_unit.json``)."""
    pack_mod = _require_pack_module()
    _assert_no_symlink_components(store_root, unit_dir, label=relpath)
    record_name = _resolve_unit_record_name(unit_dir)
    if record_name is None:
        raise ParityBundleIntegrityError(f"{relpath} (missing unit record)")
    raw_unit = _read_regular_no_follow(store_root, unit_dir / record_name, label=f"{relpath}/{record_name}")
    try:
        record = json.loads(raw_unit.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParityBundleIntegrityError(f"{relpath} (unreadable {record_name}: {exc})") from exc
    if not isinstance(record, dict):
        raise ParityBundleIntegrityError(f"{relpath} ({record_name} is not a JSON object)")

    if record_name == ALYNXR_RECORD_FILENAME or record.get("schema") == "alynxr.fold_unit/1":
        return _verify_alynxr_packed_dir(
            store_root,
            unit_dir,
            relpath,
            record_name,
            record,
            expected_content_digest=expected_content_digest,
            verify_pack=verify_pack,
        )

    storage = record.get("storage")
    if not isinstance(storage, Mapping) or not storage.get("pack"):
        raise ParityBundleIntegrityError(f"{relpath} (unit has no packed storage metadata)")
    pack_name = str(storage.get("pack", PACK_FILE))
    index_name = str(storage.get("index", PACK_INDEX))
    _assert_no_symlink_components(store_root, unit_dir / index_name, label=f"{relpath}/{index_name}")
    _assert_no_symlink_components(store_root, unit_dir / pack_name, label=f"{relpath}/{pack_name}")
    if os.path.islink(unit_dir / index_name) or os.path.islink(unit_dir / pack_name):
        raise ParityBundleIntegrityError(f"{relpath} (symlink in packed unit storage files)")
    try:
        verified = pack_mod.verify_unit_metadata(
            unit_dir,
            record_name=record_name,
            expected_content_digest=expected_content_digest,
            verify_pack=verify_pack,
        )
    except pack_mod.UnitPackRefused as exc:
        raise ParityBundleIntegrityError(f"{relpath} ({exc.detail})") from exc
    except (OSError, ValueError) as exc:
        raise ParityBundleIntegrityError(f"{relpath} ({exc})") from exc

    members_map = dict(verified["members"])
    info = ParityUnitBundleInfo(
        relpath=relpath,
        layout="packed_unit",
        content_digest=str(verified["content_digest"]),
        record_digest=str(verified["record_digest"]),
        storage_schema=str(verified["storage_schema"]),
        n_members=int(verified["n_members"]),
        members=tuple(sorted(members_map)),
        pack_sha256=str(verified["pack_sha256"]).lower(),
        index_sha256=str(verified["index_sha256"]).lower(),
    )
    return info, record_name, members_map


def _verify_loose_unit_dir(
    store_root: Path,
    unit_dir: Path,
    relpath: str,
    *,
    expected_content_digest: str | None = None,
) -> ParityUnitBundleInfo:
    """Verify a loose Ring 0-4 unit directory (with optional ``unit.json``)."""
    pack_mod = _require_pack_module()
    _assert_no_symlink_components(store_root, unit_dir, label=relpath)
    record_name = _resolve_unit_record_name(unit_dir) or UNIT_RECORD_FILENAME
    try:
        member_relpaths = pack_mod.collect_loose_members(unit_dir, record_name=record_name)
    except pack_mod.UnitPackRefused as exc:
        raise ParityBundleIntegrityError(f"{relpath} ({exc.detail})") from exc
    except OSError as exc:
        raise ParityBundleIntegrityError(f"{relpath} ({exc})") from exc

    member_shas: dict[str, str] = {}
    for mrel in member_relpaths:
        raw = _read_regular_no_follow(
            store_root,
            unit_dir.joinpath(*mrel.split("/")),
            label=f"{relpath}/{mrel}",
        )
        member_shas[mrel] = hashlib.sha256(raw).hexdigest()
    computed_digest = str(pack_mod.digest_of_members(member_shas))

    record_digest: str | None = None
    record_path = unit_dir / record_name
    if os.path.lexists(record_path):
        raw_rec = _read_regular_no_follow(store_root, record_path, label=f"{relpath}/{record_name}")
        try:
            rec_obj = json.loads(raw_rec.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParityBundleIntegrityError(f"{relpath} (unreadable {record_name}: {exc})") from exc
        if not isinstance(rec_obj, dict):
            raise ParityBundleIntegrityError(f"{relpath} ({record_name} is not a JSON object)")
        if record_name == UNIT_RECORD_FILENAME:
            problem = pack_mod.record_problem(rec_obj)
            if problem is not None:
                raise ParityBundleIntegrityError(f"{relpath} ({problem})")
            if rec_obj.get("content_digest") != computed_digest:
                raise ParityBundleIntegrityError(
                    f"{relpath} (loose unit content_digest mismatch: "
                    f"recorded {rec_obj.get('content_digest')} != computed {computed_digest})"
                )
            record_digest = str(rec_obj["record_digest"])

    if expected_content_digest is not None and computed_digest != expected_content_digest.lower():
        raise ParityBundleIntegrityError(
            f"{relpath} (content_digest mismatch: expected {expected_content_digest.lower()}, got {computed_digest})"
        )
    return ParityUnitBundleInfo(
        relpath=relpath,
        layout="loose_unit",
        content_digest=computed_digest,
        record_digest=record_digest,
        storage_schema=None,
        n_members=len(member_relpaths),
        members=tuple(sorted(member_relpaths)),
    )


def _read_tar_archive_bundle(
    store_root: Path,
    archive_path: Path,
    relpath: str,
    *,
    expected_content_digest: str | None = None,
    expected_pack_sha256: str | None = None,
) -> tuple[ParityUnitBundleInfo, dict[str, bytes]]:
    """Read and strictly verify a standalone ``.tar`` or ``.tar.zst`` unit bundle."""
    pack_mod = _require_pack_module()
    raw_archive = _read_regular_no_follow(store_root, archive_path, label=relpath)
    actual_archive_sha = hashlib.sha256(raw_archive).hexdigest()
    if expected_pack_sha256 is not None and actual_archive_sha != expected_pack_sha256.lower():
        raise ParityBundleIntegrityError(
            f"{relpath} (pack checksum mismatch: expected {expected_pack_sha256.lower()}, got {actual_archive_sha})"
        )
    is_zst = archive_path.name.lower().endswith(".tar.zst")
    layout = "tar_zst" if is_zst else "tar"
    tar_bytes = _decompress_zstd_bytes(raw_archive, label=relpath) if is_zst else raw_archive

    raw_members: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            for member in tf:
                if not member.isreg() or member.linkname:
                    raise ParityBundleIntegrityError(
                        f"{relpath} (forbidden non-regular tar member {member.name!r})"
                    )
                pax_path = member.pax_headers.get("path") if member.pax_headers else None
                norm_name = _validate_tar_member_path(member.name, pax_path=pax_path)
                if norm_name in raw_members:
                    raise ParityBundleIntegrityError(f"{relpath} (duplicate tar member {norm_name!r})")
                if member.size < 0:
                    raise ParityBundleIntegrityError(f"{relpath} (negative size for {norm_name!r})")
                fh = tf.extractfile(member)
                if fh is None:
                    raise ParityBundleIntegrityError(f"{relpath} (unreadable tar member {norm_name!r})")
                payload = fh.read()
                if len(payload) != member.size:
                    raise ParityBundleIntegrityError(
                        f"{relpath} (size mismatch for {norm_name!r}: {len(payload)} != {member.size})"
                    )
                raw_members[norm_name] = payload
    except ParityBundleIntegrityError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ParityBundleIntegrityError(f"{relpath} (malformed tar archive: {exc})") from exc

    rec_name = (
        UNIT_RECORD_FILENAME
        if UNIT_RECORD_FILENAME in raw_members
        else (ALYNXR_RECORD_FILENAME if ALYNXR_RECORD_FILENAME in raw_members else None)
    )
    if rec_name is not None and PACK_FILE in raw_members and PACK_INDEX in raw_members:
        with tempfile.TemporaryDirectory(prefix="bth_tar_unit_") as tmp_dir_str:
            tmp_root = Path(tmp_dir_str)
            tmp_unit = tmp_root / "unit"
            tmp_unit.mkdir()
            for fname, fbytes in raw_members.items():
                dest = tmp_unit.joinpath(*fname.split("/"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(fbytes)
            packed_info, used_rec_name, _members_map = _verify_packed_unit_dir(
                tmp_root,
                tmp_unit,
                relpath,
                expected_content_digest=expected_content_digest,
                verify_pack=True,
            )
            extracted: dict[str, bytes] = {}
            for mrel in packed_info.members:
                try:
                    extracted[mrel] = pack_mod.read_unit_member(tmp_unit, mrel, record_name=used_rec_name)
                except pack_mod.UnitPackRefused as exc:
                    raise ParityBundleIntegrityError(f"{relpath} ({exc.detail})") from exc
            info = ParityUnitBundleInfo(
                relpath=relpath,
                layout=layout,
                content_digest=packed_info.content_digest,
                record_digest=packed_info.record_digest,
                storage_schema=packed_info.storage_schema,
                n_members=packed_info.n_members,
                members=packed_info.members,
                pack_sha256=actual_archive_sha,
                index_sha256=packed_info.index_sha256,
            )
            return info, extracted

    content_members = {
        k: v
        for k, v in raw_members.items()
        if k not in (UNIT_RECORD_FILENAME, ALYNXR_RECORD_FILENAME)
    }
    member_shas = {k: hashlib.sha256(v).hexdigest() for k, v in content_members.items()}
    computed_digest = str(pack_mod.digest_of_members(member_shas))
    record_digest: str | None = None
    if UNIT_RECORD_FILENAME in raw_members:
        try:
            rec_obj = json.loads(raw_members[UNIT_RECORD_FILENAME].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParityBundleIntegrityError(f"{relpath} (unreadable {UNIT_RECORD_FILENAME}: {exc})") from exc
        if not isinstance(rec_obj, dict):
            raise ParityBundleIntegrityError(f"{relpath} ({UNIT_RECORD_FILENAME} is not a JSON object)")
        problem = pack_mod.record_problem(rec_obj)
        if problem is not None:
            raise ParityBundleIntegrityError(f"{relpath} ({problem})")
        if rec_obj.get("content_digest") != computed_digest:
            raise ParityBundleIntegrityError(
                f"{relpath} (tar archive content_digest mismatch: "
                f"{rec_obj.get('content_digest')} != {computed_digest})"
            )
        record_digest = str(rec_obj["record_digest"])

    if expected_content_digest is not None and computed_digest != expected_content_digest.lower():
        raise ParityBundleIntegrityError(
            f"{relpath} (content_digest mismatch: expected {expected_content_digest.lower()}, got {computed_digest})"
        )
    info = ParityUnitBundleInfo(
        relpath=relpath,
        layout=layout,
        content_digest=computed_digest,
        record_digest=record_digest,
        storage_schema=None,
        n_members=len(content_members),
        members=tuple(sorted(content_members)),
        pack_sha256=actual_archive_sha,
    )
    return info, content_members


class ParityStore:
    """Content-addressed parity store on a plain filesystem layout."""

    def __init__(
        self,
        root: Path | str,
        *,
        max_files: int | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.max_files = max_files
        self.max_bytes = max_bytes

    def blob_path(self, sha256: str) -> Path:
        """Return ``<root>/<sha[:2]>/<sha>`` after validating 64-hex digest format."""
        digest = sha256.lower()
        if not _HEX64_RE.match(digest):
            raise ValueError(f"Invalid sha256 digest: {sha256!r}")
        return self.root / digest[:2] / digest

    def _resolve_rel_target(self, rel_target: Path | str) -> tuple[str, Path]:
        raw_rel = str(rel_target).strip()
        if not raw_rel or raw_rel in (".", "..") or "\x00" in raw_rel or "\\" in raw_rel:
            raise ValueError(f"Invalid unit target: {rel_target!r}")
        if Path(raw_rel).is_absolute():
            raise ValueError(f"Unit target must be relative: {rel_target!r}")
        target = (self.root / raw_rel).resolve()
        if self.root not in target.parents or target == self.root:
            raise ValueError(f"Unit target escapes store root: {rel_target!r}")
        norm_rel = target.relative_to(self.root).as_posix()
        return norm_rel, target

    def _packed_cas_unit_dirs(self) -> list[Path]:
        packs_root = self.root / CAS_PACKS_DIR
        if not packs_root.is_dir():
            return []
        return sorted(
            p
            for p in packs_root.iterdir()
            if p.is_dir() and not p.is_symlink() and _resolve_unit_record_name(p) is not None
        )

    def _find_packed_cas_unit(self, digest: str) -> tuple[Path, str] | None:
        member_rel = f"{digest[:2]}/{digest}"
        for unit_dir in self._packed_cas_unit_dirs():
            rel = unit_dir.relative_to(self.root).as_posix()
            info, rec_name, _members = _verify_packed_unit_dir(
                self.root, unit_dir, rel, verify_pack=False
            )
            if member_rel in info.members:
                return unit_dir, rec_name
        return None

    def has(self, sha256: str) -> bool:
        """Return True iff the content-addressed blob exists (loose or in a packed CAS unit)."""
        digest = sha256.lower()
        if self.blob_path(digest).is_file():
            return True
        if not (self.root / CAS_PACKS_DIR).is_dir():
            return False
        return self._find_packed_cas_unit(digest) is not None

    def get_bytes(self, sha256: str) -> bytes:
        """Read bytes for *sha256* from loose or packed CAS layout and verify digest."""
        digest = sha256.lower()
        path = self.blob_path(digest)
        note_blob_read(digest)
        if path.is_file():
            data = _read_regular_no_follow(self.root, path, label=f"{digest[:2]}/{digest}")
            actual = hashlib.sha256(data).hexdigest()
            if actual != digest:
                raise ParityBundleIntegrityError(
                    f"Parity store blob corruption for {sha256}: expected {digest}, got {actual}"
                )
            return data
        if (self.root / CAS_PACKS_DIR).is_dir():
            found = self._find_packed_cas_unit(digest)
            if found is not None:
                unit_dir, rec_name = found
                rel = unit_dir.relative_to(self.root).as_posix()
                _verify_packed_unit_dir(self.root, unit_dir, rel, verify_pack=True)
                pack_mod = _require_pack_module()
                member_rel = f"{digest[:2]}/{digest}"
                try:
                    data = pack_mod.read_unit_member(unit_dir, member_rel, record_name=rec_name)
                except pack_mod.UnitPackRefused as exc:
                    raise ParityBundleIntegrityError(f"{rel} ({exc.detail})") from exc
                actual = hashlib.sha256(data).hexdigest()
                if actual != digest:
                    raise ParityBundleIntegrityError(
                        f"Parity store packed blob corruption for {sha256}: expected {digest}, got {actual}"
                    )
                return data
        raise FileNotFoundError(f"Parity store blob missing: {sha256} ({path})")

    def put_bytes(self, data: bytes) -> str:
        """Store *data* content-addressed by sha256 with atomic write and quota check."""
        digest = hashlib.sha256(data).hexdigest()
        target = self.blob_path(digest)
        if target.is_file():
            return digest
        self.check_quota(additional_files=1, additional_bytes=len(data))
        atomic_write_bytes(target, data)
        return digest

    def put_small_bytes(self, data: bytes) -> str:
        """Content-addressed write for a small per-run record, with no quota walk.

        ``put_bytes`` calls ``check_quota``, which walks the whole store (``usage_stats``). A run must
        not pay that on every run, so the run's own small records (pin copies, loaded-files records)
        use this. Bulk writers keep ``put_bytes`` and its quota check.
        """
        digest = hashlib.sha256(data).hexdigest()
        target = self.blob_path(digest)
        if not target.is_file():
            atomic_write_bytes(target, data)
        return digest

    def resolve_prefix(self, prefix: str) -> str:
        """Resolve a sha256 hex prefix (>=4 chars) across loose and packed CAS blobs."""
        norm = prefix.lower()
        if not _HEX_PREFIX_RE.match(norm):
            raise ValueError(f"Invalid sha256 prefix: {prefix!r}")
        if len(norm) == 64:
            if self.has(norm):
                return norm
            raise FileNotFoundError(f"No blob matching digest {norm}")
        matches_set: set[str] = set()
        shard = self.root / norm[:2]
        if shard.is_dir():
            for p in shard.iterdir():
                if p.is_file() and _HEX64_RE.match(p.name) and p.name.startswith(norm):
                    matches_set.add(p.name)
        if (self.root / CAS_PACKS_DIR).is_dir():
            want_prefix = f"{norm[:2]}/{norm}"
            for unit_dir in self._packed_cas_unit_dirs():
                rel = unit_dir.relative_to(self.root).as_posix()
                info, _rec_name, _members = _verify_packed_unit_dir(
                    self.root, unit_dir, rel, verify_pack=False
                )
                for mrel in info.members:
                    if mrel.startswith(want_prefix):
                        leaf = mrel.split("/", 1)[1]
                        if _HEX64_RE.match(leaf):
                            matches_set.add(leaf)
        matches = sorted(matches_set)
        if not matches:
            raise FileNotFoundError(f"No blob matching prefix {prefix!r}")
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous sha256 prefix {prefix!r}: matches {len(matches)} blobs ({matches[:3]})"
            )
        return matches[0]

    def write_unit_dir(self, rel_target: Path | str, populate_fn: Callable[[Path], None]) -> Path:
        """Populate a temporary directory and atomically rename it to ``root / rel_target``."""
        _norm_rel, target = self._resolve_rel_target(rel_target)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            populate_fn(tmp_dir)
            if target.exists():
                shutil.rmtree(tmp_dir)
                return target
            try:
                os.replace(tmp_dir, target)
            except OSError:
                if target.exists():
                    shutil.rmtree(tmp_dir)
                    return target
                raise
            return target
        except BaseException:
            with contextlib.suppress(OSError):
                shutil.rmtree(tmp_dir)
            raise

    def write_packed_unit(
        self,
        rel_target: Path | str,
        members: Mapping[str, bytes] | None = None,
        *,
        populate_fn: Callable[[Path], None] | None = None,
        input_digest: str | None = None,
        run_id: str = "",
        input_payload: Mapping[str, Any] | None = None,
        meta: Mapping[str, Any] | None = None,
        env: Mapping[str, Any] | None = None,
        committed_at: str | None = None,
        min_members: int = 1,
        lock: bool = True,
        level: int = 3,
    ) -> Path:
        """Write and pack a unit directory atomically via ``cisternal_core.pack``."""
        if (members is None) == (populate_fn is None):
            raise ValueError("Pass exactly one of 'members' or 'populate_fn'")
        pack_mod = _require_pack_module()
        norm_rel, target = self._resolve_rel_target(rel_target)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            if members is not None:
                if not members:
                    raise ValueError("Packed unit requires at least one member")
                for mrel, payload in members.items():
                    if not isinstance(mrel, str) or not pack_mod.is_plain_relpath(mrel):
                        raise ValueError(f"Invalid packed unit member relpath: {mrel!r}")
                    if mrel in (UNIT_RECORD_FILENAME, ALYNXR_RECORD_FILENAME, PACK_FILE, PACK_INDEX):
                        raise ValueError(f"Member relpath collides with pack metadata: {mrel!r}")
                    if not isinstance(payload, (bytes, bytearray)):
                        raise TypeError(f"Member {mrel!r} payload must be bytes")
                    dest = tmp_dir.joinpath(*mrel.split("/"))
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(bytes(payload))
            elif populate_fn is not None:
                populate_fn(tmp_dir)

            if _resolve_unit_record_name(tmp_dir) is None:
                loose_rels = pack_mod.collect_loose_members(tmp_dir, record_name=UNIT_RECORD_FILENAME)
                if not loose_rels:
                    raise ValueError("Packed unit directory has no members")
                loose_shas = {
                    rel: hashlib.sha256(tmp_dir.joinpath(*rel.split("/")).read_bytes()).hexdigest()
                    for rel in loose_rels
                }
                derived_input = input_digest or str(pack_mod.digest_of_members(loose_shas))
                pack_mod.write_unit_record(
                    tmp_dir,
                    input_digest=derived_input,
                    run_id=run_id,
                    input_payload=dict(input_payload or {}),
                    meta=dict(meta or {}),
                    env=dict(env or {}),
                    committed_at=committed_at,
                )

            pack_mod.pack_unit(
                tmp_dir,
                record_name=UNIT_RECORD_FILENAME,
                min_members=min_members,
                lock=lock,
                level=level,
            )
            new_info, _rec_name, _members_map = _verify_packed_unit_dir(
                target.parent, tmp_dir, norm_rel, verify_pack=True
            )
            pack_size_bytes = (tmp_dir / PACK_FILE).stat().st_size if (tmp_dir / PACK_FILE).is_file() else 0
            self.check_quota(additional_files=3, additional_bytes=pack_size_bytes)

            if target.exists():
                existing_info = self.verify_unit_bundle(norm_rel, verify_pack=True)
                if existing_info.content_digest != new_info.content_digest:
                    raise ParityBundleIntegrityError(
                        f"Existing unit {norm_rel!r} content_digest {existing_info.content_digest} "
                        f"differs from new {new_info.content_digest}"
                    )
                shutil.rmtree(tmp_dir)
                return target

            try:
                os.replace(tmp_dir, target)
            except OSError:
                if target.exists():
                    existing_info = self.verify_unit_bundle(norm_rel, verify_pack=True)
                    if existing_info.content_digest != new_info.content_digest:
                        raise ParityBundleIntegrityError(
                            f"Existing unit {norm_rel!r} content_digest {existing_info.content_digest} "
                            f"differs from new {new_info.content_digest}"
                        ) from None
                    shutil.rmtree(tmp_dir)
                    return target
                raise
            return target
        except BaseException:
            with contextlib.suppress(OSError):
                shutil.rmtree(tmp_dir)
            raise

    def pack_unit_dir(
        self,
        rel_target: Path | str,
        *,
        input_digest: str | None = None,
        run_id: str = "",
        input_payload: Mapping[str, Any] | None = None,
        meta: Mapping[str, Any] | None = None,
        env: Mapping[str, Any] | None = None,
        committed_at: str | None = None,
        min_members: int = 1,
        lock: bool = True,
        level: int = 3,
    ) -> Path:
        """Pack an existing loose unit directory at ``rel_target`` using ``cisternal_core.pack``."""
        pack_mod = _require_pack_module()
        norm_rel, target = self._resolve_rel_target(rel_target)
        _assert_no_symlink_components(self.root, target, label=norm_rel)
        if not target.is_dir():
            raise FileNotFoundError(f"Unit directory not found: {norm_rel} ({target})")
        if self.is_packed_unit(norm_rel):
            self.verify_unit_bundle(norm_rel, verify_pack=True)
            return target
        loose_info = _verify_loose_unit_dir(self.root, target, norm_rel)
        if not loose_info.members:
            raise ValueError(f"Cannot pack empty unit directory {norm_rel!r}")
        if _resolve_unit_record_name(target) is None:
            derived_input = input_digest or loose_info.content_digest
            pack_mod.write_unit_record(
                target,
                input_digest=derived_input,
                run_id=run_id,
                input_payload=dict(input_payload or {}),
                meta=dict(meta or {}),
                env=dict(env or {}),
                committed_at=committed_at,
            )
        try:
            pack_mod.pack_unit(
                target,
                record_name=UNIT_RECORD_FILENAME,
                min_members=min_members,
                lock=lock,
                level=level,
            )
        except pack_mod.UnitPackRefused as exc:
            raise ParityBundleIntegrityError(f"{norm_rel} ({exc.detail})") from exc
        self.verify_unit_bundle(norm_rel, expected_content_digest=loose_info.content_digest, verify_pack=True)
        return target

    def pack_cas_blobs(
        self,
        shas: Sequence[str] | None = None,
        *,
        pack_name: str = "cas_pack_0",
        delete_loose: bool = True,
        lock: bool = True,
        level: int = 3,
    ) -> Path:
        """Pack loose Ring 0-4 CAS blobs into ``packs/<pack_name>`` via ``cisternal_core.pack``."""
        safe_pack = validate_safe_store_segment(pack_name, "pack_name")
        target_shas: list[str] = []
        if shas is None:
            if self.root.is_dir():
                for shard in sorted(self.root.iterdir()):
                    if not shard.is_dir() or shard.is_symlink() or len(shard.name) != 2:
                        continue
                    if not all(c in "0123456789abcdef" for c in shard.name):
                        continue
                    for p in sorted(shard.iterdir()):
                        if _HEX64_RE.match(p.name) and p.name.startswith(shard.name):
                            target_shas.append(p.name)
        else:
            for s in shas:
                norm = s.lower()
                if not _HEX64_RE.match(norm):
                    raise ValueError(f"Invalid sha256 digest: {s!r}")
                target_shas.append(norm)

        if not target_shas:
            raise ValueError("No CAS blobs found to pack")

        members: dict[str, bytes] = {}
        loose_paths: list[Path] = []
        for digest in sorted(set(target_shas)):
            blob_p = self.blob_path(digest)
            data = _read_regular_no_follow(self.root, blob_p, label=f"{digest[:2]}/{digest}")
            actual = hashlib.sha256(data).hexdigest()
            if actual != digest:
                raise ParityBundleIntegrityError(
                    f"Cannot pack corrupt CAS blob {digest}: got {actual}"
                )
            members[f"{digest[:2]}/{digest}"] = data
            loose_paths.append(blob_p)

        unit_rel = f"{CAS_PACKS_DIR}/{safe_pack}"
        unit_dir = self.write_packed_unit(unit_rel, members, lock=lock, level=level)
        if delete_loose:
            info = self.verify_unit_bundle(unit_rel, verify_pack=True)
            for digest in sorted(set(target_shas)):
                mrel = f"{digest[:2]}/{digest}"
                if mrel not in info.members:
                    raise ParityBundleIntegrityError(f"Packed CAS unit missing member {mrel}")
                if hashlib.sha256(self.read_unit_member(unit_rel, mrel)).hexdigest() != digest:
                    raise ParityBundleIntegrityError(f"Packed CAS verification failed for {mrel}")
            for p in loose_paths:
                p.unlink(missing_ok=True)
        return unit_dir

    def is_packed_unit(self, rel_target: Path | str) -> bool:
        """Return True iff *rel_target* is a packed unit directory or ``.tar`` / ``.tar.zst`` bundle."""
        norm_rel, target = self._resolve_rel_target(rel_target)
        _assert_no_symlink_components(self.root, target, label=norm_rel)
        if target.is_file() and _is_archive_bundle_path(target):
            return True
        if not target.is_dir():
            return False
        rec_name = _resolve_unit_record_name(target)
        if rec_name is None:
            return False
        raw_rec = _read_regular_no_follow(self.root, target / rec_name, label=f"{norm_rel}/{rec_name}")
        try:
            rec_obj = json.loads(raw_rec.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ParityBundleIntegrityError(f"{norm_rel} (unreadable {rec_name}: {exc})") from exc
        storage = rec_obj.get("storage") if isinstance(rec_obj, dict) else None
        return isinstance(storage, dict) and bool(storage.get("pack"))

    def verify_unit_bundle(
        self,
        rel_target: Path | str,
        *,
        expected_content_digest: str | None = None,
        expected_pack_sha256: str | None = None,
        verify_pack: bool = True,
    ) -> ParityUnitBundleInfo:
        """Verify a loose or packed unit bundle across all supported Ring 0-4 / pack layouts."""
        norm_rel, target = self._resolve_rel_target(rel_target)
        _assert_no_symlink_components(self.root, target, label=norm_rel)
        if not os.path.lexists(target):
            raise FileNotFoundError(f"Unit bundle not found: {norm_rel} ({target})")
        if os.path.islink(target):
            raise ParityBundleIntegrityError(f"Refusing symlinked unit bundle: {norm_rel!r}")
        if target.is_file():
            if not _is_archive_bundle_path(target):
                raise ParityBundleIntegrityError(
                    f"Unsupported unit bundle file format for {norm_rel!r}; expected .tar or .tar.zst"
                )
            info, _members = _read_tar_archive_bundle(
                self.root,
                target,
                norm_rel,
                expected_content_digest=expected_content_digest,
                expected_pack_sha256=expected_pack_sha256,
            )
            return info
        if not target.is_dir():
            raise ParityBundleIntegrityError(f"Unit bundle is neither directory nor archive: {norm_rel!r}")
        if self.is_packed_unit(norm_rel):
            info, _rec_name, _members_map = _verify_packed_unit_dir(
                self.root,
                target,
                norm_rel,
                expected_content_digest=expected_content_digest,
                verify_pack=verify_pack,
            )
            return info
        return _verify_loose_unit_dir(
            self.root,
            target,
            norm_rel,
            expected_content_digest=expected_content_digest,
        )

    def list_unit_members(self, rel_target: Path | str) -> list[str]:
        """Return sorted member relpaths for a loose or packed unit bundle."""
        info = self.verify_unit_bundle(rel_target, verify_pack=True)
        return list(info.members)

    def unit_content_digest(self, rel_target: Path | str) -> str:
        """Return the verified canonical ``content_digest`` of a loose or packed unit bundle."""
        norm_rel, target = self._resolve_rel_target(rel_target)
        info = self.verify_unit_bundle(norm_rel, verify_pack=True)
        if info.layout == "packed_unit":
            pack_mod = _require_pack_module()
            rec_name = _resolve_unit_record_name(target) or UNIT_RECORD_FILENAME
            if rec_name == ALYNXR_RECORD_FILENAME:
                for mrel in info.members:
                    self.read_unit_member(norm_rel, mrel, verify_pack=False)
                return info.content_digest
            try:
                digest = str(pack_mod.unit_content_digest(target, record_name=rec_name))
            except pack_mod.UnitPackRefused as exc:
                raise ParityBundleIntegrityError(f"{norm_rel} ({exc.detail})") from exc
            if digest != info.content_digest:
                raise ParityBundleIntegrityError(
                    f"{norm_rel} (content_digest mismatch: {digest} != {info.content_digest})"
                )
            return digest
        return info.content_digest

    def read_unit_member(
        self,
        rel_target: Path | str,
        member_relpath: str,
        *,
        expected_content_digest: str | None = None,
        expected_pack_sha256: str | None = None,
        verify_pack: bool = True,
    ) -> bytes:
        """Read and strictly verify one member from a loose or packed unit bundle."""
        pack_mod = _require_pack_module()
        if not isinstance(member_relpath, str) or not pack_mod.is_plain_relpath(member_relpath):
            raise ParityBundleIntegrityError(f"Invalid unit member relpath: {member_relpath!r}")
        norm_rel, target = self._resolve_rel_target(rel_target)
        _assert_no_symlink_components(self.root, target, label=norm_rel)
        if not os.path.lexists(target):
            raise FileNotFoundError(f"Unit bundle not found: {norm_rel} ({target})")
        if target.is_file():
            if not _is_archive_bundle_path(target):
                raise ParityBundleIntegrityError(
                    f"Unsupported unit bundle file format for {norm_rel!r}; expected .tar or .tar.zst"
                )
            _info, members = _read_tar_archive_bundle(
                self.root,
                target,
                norm_rel,
                expected_content_digest=expected_content_digest,
                expected_pack_sha256=expected_pack_sha256,
            )
            if member_relpath not in members:
                raise FileNotFoundError(f"Member {member_relpath!r} not in unit bundle {norm_rel!r}")
            return members[member_relpath]
        if self.is_packed_unit(norm_rel):
            info, rec_name, members_map = _verify_packed_unit_dir(
                self.root,
                target,
                norm_rel,
                expected_content_digest=expected_content_digest,
                verify_pack=verify_pack,
            )
            if member_relpath not in members_map:
                raise FileNotFoundError(f"Member {member_relpath!r} not in unit bundle {norm_rel!r}")
            try:
                data = pack_mod.read_unit_member(target, member_relpath, record_name=rec_name)
            except pack_mod.UnitPackRefused as exc:
                raise ParityBundleIntegrityError(f"{norm_rel} ({exc.detail})") from exc
            want_sha = str(members_map[member_relpath]["sha256"]).lower()
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != want_sha:
                raise ParityBundleIntegrityError(
                    f"{norm_rel}/{member_relpath} sha256 mismatch: expected {want_sha}, got {actual_sha}"
                )
            if expected_pack_sha256 is not None and info.pack_sha256 != expected_pack_sha256.lower():
                raise ParityBundleIntegrityError(
                    f"{norm_rel} pack_sha256 mismatch: expected {expected_pack_sha256.lower()}, got {info.pack_sha256}"
                )
            return data

        info = _verify_loose_unit_dir(
            self.root,
            target,
            norm_rel,
            expected_content_digest=expected_content_digest,
        )
        if member_relpath not in info.members:
            raise FileNotFoundError(f"Member {member_relpath!r} not in unit bundle {norm_rel!r}")
        return _read_regular_no_follow(
            self.root,
            target.joinpath(*member_relpath.split("/")),
            label=f"{norm_rel}/{member_relpath}",
        )

    def usage_stats(self) -> tuple[int, int]:
        """Return ``(file_count, total_bytes)`` currently stored under ``self.root``."""
        if not self.root.exists():
            return 0, 0
        count = 0
        total = 0
        for dirpath, _dirnames, filenames in self.root.walk():
            for name in filenames:
                if name.startswith(".") and name.endswith(".tmp"):
                    continue
                if name.endswith(".tmp.parquet") or name == ".lock":
                    continue
                count += 1
                with contextlib.suppress(OSError):
                    total += (dirpath / name).stat().st_size
        return count, total

    def check_quota(self, *, additional_files: int = 1, additional_bytes: int = 0) -> list[str]:
        """Warn before a write would exceed configured ``max_files`` or ``max_bytes``."""
        if self.max_files is None and self.max_bytes is None:
            return []
        cur_files, cur_bytes = self.usage_stats()
        warnings_emitted: list[str] = []
        if self.max_files is not None and (cur_files + additional_files) > self.max_files:
            msg = (
                f"Parity store {self.root} file count would exceed max_files cap "
                f"({cur_files} + {additional_files} > {self.max_files})"
            )
            warnings_emitted.append(msg)
            logger.warning(msg)
            warnings.warn(msg, ResourceWarning, stacklevel=2)
        if self.max_bytes is not None and (cur_bytes + additional_bytes) > self.max_bytes:
            msg = (
                f"Parity store {self.root} size would exceed max_bytes cap "
                f"({cur_bytes} + {additional_bytes} > {self.max_bytes})"
            )
            warnings_emitted.append(msg)
            logger.warning(msg)
            warnings.warn(msg, ResourceWarning, stacklevel=2)
        return warnings_emitted


_FORBIDDEN_DEFAULT_PATH_PATTERNS = (
    re.compile(r"\.bth[/\\]parity(?:_store)?\b"),
    re.compile(r"\.cache[/\\]bathos[/\\]parity(?:_store)?\b"),
    re.compile(r"default_parity_store", re.IGNORECASE),
    re.compile(r"DEFAULT_PARITY_STORE"),
)


def _extract_path_segments(node: ast.AST) -> list[str]:
    """Flatten ``BinOp(Div)`` and ``path.join(...)`` expressions into string path segments."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [s for s in re.split(r"[/\\]+", node.value) if s]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _extract_path_segments(node.left) + _extract_path_segments(node.right)
    if isinstance(node, ast.Call):
        fn = node.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
        if attr in ("join", "joinpath", "Path"):
            segs: list[str] = []
            if isinstance(fn, ast.Attribute) and attr == "joinpath":
                segs.extend(_extract_path_segments(fn.value))
            for arg in node.args:
                segs.extend(_extract_path_segments(arg))
            return segs
    return []


def _segments_contain_forbidden_parity_path(segs: Sequence[str]) -> bool:
    for idx, seg in enumerate(segs):
        if seg == ".bth" and idx + 1 < len(segs) and segs[idx + 1] in ("parity", "parity_store"):
            return True
        if (
            seg == ".cache"
            and idx + 2 < len(segs)
            and segs[idx + 1] == "bathos"
            and segs[idx + 2] in ("parity", "parity_store")
        ):
            return True
    return False


def lint_no_default_store_path(source_root: Path) -> list[str]:
    """Verify library code holds no hard-coded default parity-store path.

    Scans Python modules under *source_root* and returns human-readable violations.
    """
    violations: list[str] = []
    if not source_root.exists():
        return violations
    for py_file in sorted(source_root.rglob("*.py")):
        try:
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(py_file))
        except (OSError, SyntaxError) as exc:
            violations.append(f"{py_file}: failed to inspect ({exc})")
            continue
        flagged_lines: set[tuple[int, str]] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                pat.search(node.name) for pat in _FORBIDDEN_DEFAULT_PATH_PATTERNS
            ):
                violations.append(
                    f"{py_file}:{node.lineno}: forbidden default parity store function {node.name!r}"
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                for pat in _FORBIDDEN_DEFAULT_PATH_PATTERNS[:2]:
                    if pat.search(node.value):
                        violations.append(
                            f"{py_file}:{node.lineno}: hard-coded parity store path string {node.value!r}"
                        )
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and any(
                        pat.search(target.id) for pat in _FORBIDDEN_DEFAULT_PATH_PATTERNS
                    ):
                        violations.append(
                            f"{py_file}:{node.lineno}: forbidden default parity store constant {target.id!r}"
                        )
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and any(
                    pat.search(node.target.id) for pat in _FORBIDDEN_DEFAULT_PATH_PATTERNS
                ):
                    violations.append(
                        f"{py_file}:{node.lineno}: forbidden default parity store constant {node.target.id!r}"
                    )
            elif isinstance(node, (ast.BinOp, ast.Call)):
                segs = _extract_path_segments(node)
                if _segments_contain_forbidden_parity_path(segs):
                    joined = "/".join(segs)
                    key = (node.lineno, joined)
                    if key not in flagged_lines:
                        flagged_lines.add(key)
                        violations.append(
                            f"{py_file}:{node.lineno}: hard-coded parity store path expression {joined!r}"
                        )
    return violations
