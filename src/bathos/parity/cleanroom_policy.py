"""Clean-room deny policy, `.bathos-cleanroom.toml` marker, session latch, and deny log (WP24).

Implements Parity Evidence Standard (spec 261123) §5.1–§5.3, §5.5, §12.2 WP24, and
spec 261209 CR-3 AC-3.4:
- ``.bathos-cleanroom.toml`` marker schema, loader, and git-boundary discovery.
- Deterministic deny-policy generator compatible with ``cisternal.usage.policy_hook``.
- Session-latched activation in the parity store so mid-session ``cwd`` changes keep the
  policy active, with automatic write/edit/delete protection for the marker and policy file.
- Append-only JSONL deny log in the parity store (stdlib only; zero ``pyarrow`` imports).
- Surface wiring check, session-start probe read, and L2 evidence bundle evaluation.
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from cisternal.usage.policy_hook import (
    VALID_MODES,
    PathUrlPolicy,
    PolicyDecision,
    canonicalize_path,
    evaluate_policy,
    normalize_url,
)

from bathos.errors import (
    CleanroomDenyLogError,
    CleanroomMarkerError,
    CleanroomPolicyError,
)
from bathos.parity.store import ParityStore, require_parity_store, resolve_parity_store

__all__ = [
    "CLEANROOM_MARKER_FILENAME",
    "DEFAULT_PACKAGE_CACHES",
    "L2_EVIDENCE_SCHEMA_VERSION",
    "WIRED_POLICY_SURFACES",
    "CleanroomMarker",
    "CleanroomPolicy",
    "GeneratedPolicy",
    "HookEvaluationResult",
    "ProbeReadResult",
    "SessionLatch",
    "L2_REASON_TEXT",
    "build_l2_evidence_bundle",
    "hook_decision_entries",
    "withhold_l2",
    "deny_log_path",
    "evaluate_cleanroom_hook",
    "find_cleanroom_marker",
    "generate_cleanroom_policy",
    "is_surface_hook_wired",
    "latch_cleanroom_session",
    "load_cleanroom_marker",
    "load_session_latch",
    "policy_covers_verifier_roots",
    "read_deny_log",
    "record_canary_result_in_log",
    "record_egress_probe_in_log",
    "render_policy_toml",
    "run_session_start_probe",
    "write_cleanroom_marker",
]

CLEANROOM_MARKER_FILENAME = ".bathos-cleanroom.toml"
L2_EVIDENCE_SCHEMA_VERSION = "cleanroom_l2_evidence.v1"

# Surfaces where PreToolUse policy hook wiring is supported and verified (epic §5.3 S18).
WIRED_POLICY_SURFACES: frozenset[str] = frozenset({"claude_code", "claude-code", "claude"})

DEFAULT_PACKAGE_CACHES: tuple[str, ...] = (
    ".cache/uv",
    ".cache/pip",
    ".cache/pypoetry",
    ".cache/pdm",
    ".conda/pkgs",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_GH_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HOST_SLUG_RE = re.compile(
    r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$"
)
_SCP_GIT_RE = re.compile(r"^([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):(.+)$")
_DIST_NAME_VERSION_RE = re.compile(r"^(.+?)-(\d.*)$")
_MARKER_ALLOWED_KEYS = frozenset(
    {"record_id", "deny_policy_sha256", "mode", "policy_path", "parity_store", "surface"}
)


L1_PROVES = ("The record declares a specification (provenance.spec_sha256)",)
L1_DOES_NOT_PROVE = (
    "That the specification existed before the code, or what the implementer was given",
    "That the implementer did not read upstream",
    "Reads by executed code, child processes and scripts",
    "network fetches by child processes",
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _normalize_surface(surface: str) -> str:
    return str(surface or "").strip().lower().replace("-", "_")


def is_surface_hook_wired(
    surface: str,
    *,
    wired_surfaces: Collection[str] | None = None,
) -> bool:
    """Return True when *surface* has a wired PreToolUse policy hook (§5.3)."""
    norm = _normalize_surface(surface)
    if not norm:
        return False
    allowed = (
        {_normalize_surface(s) for s in wired_surfaces}
        if wired_surfaces is not None
        else {_normalize_surface(s) for s in WIRED_POLICY_SURFACES}
    )
    return norm in allowed


def _validate_session_id(session_id: str) -> str:
    sid = str(session_id or "").strip()
    if not sid or not _SESSION_ID_RE.match(sid) or ".." in sid:
        raise CleanroomDenyLogError(
            f"Invalid clean-room session_id {session_id!r}: must match {_SESSION_ID_RE.pattern} without '..'"
        )
    return sid


def _validate_sha256(value: Any, *, field_name: str, is_marker: bool = False) -> str:
    if not isinstance(value, str) or not _SHA256_HEX_RE.match(value):
        msg = f"{field_name} must be a 64-character lowercase hex sha256 digest, got {value!r}"
        if is_marker:
            raise CleanroomMarkerError(msg)
        raise CleanroomPolicyError(msg)
    return value


def _validate_mode(value: Any, *, is_marker: bool = False) -> str:
    if not isinstance(value, str) or value not in VALID_MODES:
        msg = f"Invalid clean-room policy mode {value!r}; expected one of {sorted(VALID_MODES)}"
        if is_marker:
            raise CleanroomMarkerError(msg)
        raise CleanroomPolicyError(msg)
    return value


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _canonical_real(path: Path | str) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


# --------------------------------------------------------------------------- marker (.bathos-cleanroom.toml)


@dataclass(frozen=True, slots=True)
class CleanroomMarker:
    """Validated `.bathos-cleanroom.toml` worktree marker."""

    record_id: str
    deny_policy_sha256: str
    mode: str
    marker_path: Path
    worktree_root: Path
    policy_path: Path | None = None
    parity_store: Path | None = None
    surface: str = ""


def find_cleanroom_marker(start: Path | str | None = None) -> Path | None:
    """Walk upward from *start* (default cwd) for `.bathos-cleanroom.toml`, stopping at a `.git` root.

    Stopping at `.git` guarantees an unmarked git worktree is never affected by a marker
    sitting in an ancestor directory such as `/tmp`.
    """
    cur = Path(start).expanduser().resolve() if start is not None else Path.cwd().resolve()
    if cur.is_file():
        cur = cur.parent
    for directory in (cur, *cur.parents):
        candidate = directory / CLEANROOM_MARKER_FILENAME
        if candidate.is_file():
            return candidate
        if os.path.lexists(directory / ".git"):
            return None
    return None


def load_cleanroom_marker(path: Path | str) -> CleanroomMarker:
    """Load and strictly validate a `.bathos-cleanroom.toml` marker file."""
    marker_path = Path(path).expanduser().resolve()
    if not marker_path.is_file():
        raise CleanroomMarkerError(f"Clean-room marker file not found: {marker_path}")
    try:
        raw = tomllib.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CleanroomMarkerError(f"Failed to parse {marker_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise CleanroomMarkerError(f"{marker_path}: marker must parse to a TOML table")

    merged: dict[str, Any] = {}
    nested = raw.get("cleanroom")
    if nested is not None:
        if not isinstance(nested, dict):
            raise CleanroomMarkerError(f"{marker_path}: [cleanroom] must be a table")
        merged.update(nested)
    for k, v in raw.items():
        if k == "cleanroom":
            continue
        merged[k] = v

    unknown = sorted(set(merged) - _MARKER_ALLOWED_KEYS)
    if unknown:
        raise CleanroomMarkerError(f"{marker_path}: unknown marker key(s): {', '.join(unknown)}")

    record_id = merged.get("record_id")
    if not isinstance(record_id, str) or not record_id.strip():
        raise CleanroomMarkerError(f"{marker_path}: 'record_id' must be a non-empty string")
    sha = _validate_sha256(
        merged.get("deny_policy_sha256"),
        field_name="deny_policy_sha256",
        is_marker=True,
    )
    mode = _validate_mode(merged.get("mode"), is_marker=True)

    worktree_root = marker_path.parent
    policy_path: Path | None = None
    raw_policy = merged.get("policy_path", "")
    if raw_policy:
        if not isinstance(raw_policy, str):
            raise CleanroomMarkerError(f"{marker_path}: 'policy_path' must be a string")
        p = Path(raw_policy).expanduser()
        policy_path = (worktree_root / p).resolve() if not p.is_absolute() else p.resolve()

    parity_store: Path | None = None
    raw_store = merged.get("parity_store", "")
    if raw_store:
        if not isinstance(raw_store, str):
            raise CleanroomMarkerError(f"{marker_path}: 'parity_store' must be a string")
        ps = Path(raw_store).expanduser()
        parity_store = (worktree_root / ps).resolve() if not ps.is_absolute() else ps.resolve()

    surface = merged.get("surface", "")
    if surface is not None and not isinstance(surface, str):
        raise CleanroomMarkerError(f"{marker_path}: 'surface' must be a string")

    return CleanroomMarker(
        record_id=record_id.strip(),
        deny_policy_sha256=sha,
        mode=mode,
        marker_path=marker_path,
        worktree_root=worktree_root,
        policy_path=policy_path,
        parity_store=parity_store,
        surface=(surface or "").strip(),
    )


def write_cleanroom_marker(
    worktree: Path | str,
    *,
    record_id: str,
    deny_policy_sha256: str,
    mode: str = "enforce",
    policy_path: Path | str = "",
    parity_store: Path | str = "",
    surface: str = "",
) -> Path:
    """Write a validated `.bathos-cleanroom.toml` marker file at *worktree* root."""
    if not isinstance(record_id, str) or not record_id.strip():
        raise CleanroomMarkerError("record_id must be a non-empty string")
    sha = _validate_sha256(
        deny_policy_sha256,
        field_name="deny_policy_sha256",
        is_marker=True,
    )
    valid_mode = _validate_mode(mode, is_marker=True)
    wt = Path(worktree).expanduser().resolve()
    if not wt.is_dir():
        raise CleanroomMarkerError(f"Worktree directory does not exist: {wt}")

    lines = [
        f"record_id = {json.dumps(record_id.strip())}",
        f"deny_policy_sha256 = {json.dumps(sha)}",
        f"mode = {json.dumps(valid_mode)}",
    ]
    if str(policy_path).strip():
        lines.append(f"policy_path = {json.dumps(_canonical_real(policy_path))}")
    if str(parity_store).strip():
        lines.append(f"parity_store = {json.dumps(_canonical_real(parity_store))}")
    if str(surface).strip():
        lines.append(f"surface = {json.dumps(str(surface).strip())}")

    marker_path = wt / CLEANROOM_MARKER_FILENAME
    _atomic_write_text(marker_path, "\n".join(lines) + "\n")
    return marker_path


# --------------------------------------------------------------------------- policy generator


def _pep503_norm(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name.strip()).lower()


def _pep503_variants(name: str) -> set[str]:
    norm = _pep503_norm(name)
    if not norm:
        return set()
    return {norm, norm.replace("_", "-"), name.strip().lower()}


def _discover_worktree_venvs(worktree: Path) -> tuple[list[Path], list[Path]]:
    """Return (python_executables, site_packages_dirs) discovered inside *worktree*."""
    pythons: list[Path] = []
    site_dirs: list[Path] = []
    seen_py: set[str] = set()
    seen_site: set[str] = set()

    skip_dirs = {
        ".git",
        "__pycache__",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
    for root, dirs, files in os.walk(worktree):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        root_p = Path(root)
        if "pyvenv.cfg" in files:
            _collect_venv_paths(root_p, pythons, site_dirs, seen_py, seen_site)
            dirs[:] = []  # do not recurse inside venv

    for candidate_name in (".venv", "venv", "env", ".env"):
        cand = worktree / candidate_name
        if cand.is_dir():
            _collect_venv_paths(cand, pythons, site_dirs, seen_py, seen_site)

    return pythons, site_dirs


def _collect_venv_paths(
    venv_dir: Path,
    pythons: list[Path],
    site_dirs: list[Path],
    seen_py: set[str],
    seen_site: set[str],
) -> None:
    bin_dir = venv_dir / "bin"
    if bin_dir.is_dir():
        for entry in sorted(bin_dir.iterdir()):
            if re.match(r"^python(\d+(\.\d+)?)?$", entry.name) and os.access(entry, os.X_OK):
                # Keep distinct venv prefixes even when bin/python symlinks to the same base binary!
                abs_py = os.path.abspath(entry)
                if abs_py not in seen_py:
                    seen_py.add(abs_py)
                    pythons.append(entry)
    for lib_name in ("lib", "lib64"):
        lib_dir = venv_dir / lib_name
        if not lib_dir.is_dir():
            continue
        for py_dir in sorted(lib_dir.glob("python*")):
            sp = py_dir / "site-packages"
            if sp.is_dir():
                real_sp = _canonical_real(sp)
                if real_sp not in seen_site:
                    seen_site.add(real_sp)
                    site_dirs.append(sp)


_DIST_PROBE_SOURCE = """
import importlib.machinery, importlib.metadata, json, os, re, sys
from urllib.parse import unquote, urlparse

cwd_real = os.path.realpath(os.getcwd())
sys.path[:] = [p for p in sys.path if p and os.path.realpath(p) != cwd_real]

targets = json.loads(os.environ["BTH_CLEANROOM_PROBE_PKGS"])
norm = lambda s: re.sub(r"[-_.]+", "_", s).lower()
wanted = {norm(t.split(":", 1)[0]) for t in targets}
modules = [t.split(":", 1)[1] if ":" in t else t for t in targets]
paths = set()

for dist in importlib.metadata.distributions(path=sys.path):
    dname = dist.metadata.get("Name") or ""
    if norm(dname) not in wanted:
        continue
    dp = getattr(dist, "_path", None)
    if dp:
        paths.add(os.path.realpath(str(dp)))
        durl = os.path.join(str(dp), "direct_url.json")
        if os.path.isfile(durl):
            try:
                raw = json.loads(open(durl, encoding="utf-8").read())
                url = raw.get("url") or ""
                if url.startswith("file://"):
                    p = unquote(urlparse(url).path)
                    if p:
                        paths.add(os.path.realpath(p))
            except Exception:
                pass
    for f in dist.files or ():
        parts = f.parts
        if not parts:
            continue
        top = parts[0]
        if top != "..":
            paths.add(os.path.realpath(str(dist.locate_file(top))))

for mod in modules:
    parts = mod.split(".")
    search_path = list(sys.path)
    spec = None
    for idx, part in enumerate(parts):
        try:
            spec = importlib.machinery.PathFinder.find_spec(part, path=search_path)
        except Exception:
            spec = None
            break
        if spec is None:
            break
        locs = list(spec.submodule_search_locations or ())
        if idx < len(parts) - 1:
            if not locs:
                spec = None
                break
            search_path = locs
    if spec is not None:
        if spec.origin and spec.origin not in ("built-in", "frozen"):
            paths.add(os.path.realpath(spec.origin))
        for loc in spec.submodule_search_locations or ():
            paths.add(os.path.realpath(str(loc)))

print(json.dumps(sorted(paths)))
"""


def _probe_interpreter_distributions(python_exe: Path, packages: Sequence[str]) -> list[str]:
    if not packages:
        return []
    env = dict(os.environ)
    env["BTH_CLEANROOM_PROBE_PKGS"] = json.dumps(list(packages))
    try:
        proc = subprocess.run(
            [str(python_exe), "-P", "-c", _DIST_PROBE_SOURCE],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=env,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                [str(python_exe), "-c", _DIST_PROBE_SOURCE],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                env=env,
            )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except ValueError:
        return []
    return [str(p) for p in data if isinstance(p, str) and p]


def _dist_prefix_from_stem(stem: str) -> str:
    m = _DIST_NAME_VERSION_RE.match(stem)
    if m:
        return m.group(1)
    if "-" in stem:
        return stem.rsplit("-", 1)[0]
    return stem


def _scan_site_packages_static(site_dir: Path, packages: Sequence[str]) -> list[str]:
    """Static discovery of installed package paths in *site_dir* without running Python."""
    if not site_dir.is_dir() or not packages:
        return []
    wanted_norms: set[str] = set()
    wanted_modules: set[str] = set()
    for pkg in packages:
        if ":" in pkg:
            dist_part, mod_part = pkg.split(":", 1)
        else:
            dist_part, mod_part = pkg, pkg
        wanted_norms |= _pep503_variants(dist_part)
        wanted_modules |= _pep503_variants(mod_part)

    found: set[str] = set()
    for entry in sorted(site_dir.iterdir()):
        name = entry.name
        lower = name.lower()
        if lower.endswith((".dist-info", ".egg-info")):
            stem = lower.rsplit(".", 1)[0]
            dist_prefix = _dist_prefix_from_stem(stem)
            if dist_prefix in wanted_norms or _pep503_norm(dist_prefix) in wanted_norms:
                found.add(_canonical_real(entry))
                durl = entry / "direct_url.json"
                if durl.is_file():
                    try:
                        raw = json.loads(durl.read_text(encoding="utf-8"))
                        url = raw.get("url") or ""
                        if isinstance(url, str) and url.startswith("file://"):
                            p = unquote(urlparse(url).path)
                            if p:
                                found.add(_canonical_real(p))
                    except (OSError, ValueError):
                        pass
                top_txt = entry / "top_level.txt"
                if top_txt.is_file():
                    try:
                        for line in top_txt.read_text(encoding="utf-8").splitlines():
                            mod = line.strip()
                            if mod:
                                for cand in (
                                    site_dir / mod,
                                    site_dir / f"{mod}.py",
                                    *site_dir.glob(f"{mod}.*.so"),
                                    site_dir / f"{mod}.so",
                                ):
                                    if cand.exists():
                                        found.add(_canonical_real(cand))
                    except OSError:
                        pass
                record_file = entry / "RECORD"
                if record_file.is_file():
                    try:
                        reader = csv.reader(io.StringIO(record_file.read_text(encoding="utf-8")))
                        for row in reader:
                            if not row or not row[0]:
                                continue
                            top_part = Path(row[0]).parts[0]
                            if top_part in (".", "..", "__pycache__"):
                                continue
                            cand = site_dir / top_part
                            if cand.exists():
                                found.add(_canonical_real(cand))
                    except (OSError, ValueError, IndexError):
                        pass
        elif lower.endswith(".pth"):
            if any(v in lower for v in wanted_norms | wanted_modules):
                found.add(_canonical_real(entry))
                try:
                    for line in entry.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = line.strip()
                        if s and not s.startswith(("#", "import ")):
                            p = Path(s)
                            if not p.is_absolute():
                                p = site_dir / p
                            found.add(_canonical_real(p))
                except OSError:
                    pass
        else:
            if lower.endswith(".py"):
                stem = lower[:-3]
            elif lower.endswith((".so", ".pyd")):
                stem = lower.split(".", 1)[0]
            else:
                stem = lower
            if stem in wanted_modules or _pep503_norm(stem) in wanted_modules | wanted_norms:
                found.add(_canonical_real(entry))
    return sorted(found)


def _expand_repo_url_forms(raw_url: str) -> list[str]:
    """Expand a repo URL, host-prefixed slug, SCP git remote, or `owner/repo` into mirror/clone forms."""
    text = raw_url.strip()
    if not text:
        return []
    out: list[str] = []

    if _GH_SLUG_RE.match(text):
        owner, repo = text.split("/", 1)
        repo = repo[:-4] if repo.endswith(".git") else repo
        out.extend(
            [
                f"https://github.com/{owner}/{repo}",
                f"https://github.com/{owner}/{repo}.git",
                f"git@github.com:{owner}/{repo}.git",
                f"ssh://git@github.com/{owner}/{repo}",
            ]
        )
        return out

    if _HOST_SLUG_RE.match(text) and "://" not in text and "@" not in text:
        host, rest = text.split("/", 1)
        path = rest[:-4] if rest.endswith(".git") else rest
        out.extend(
            [
                f"https://{host}/{path}",
                f"https://{host}/{path}.git",
                f"git@{host}:{path}.git",
                f"ssh://git@{host}/{path}",
            ]
        )
        return out

    norm = normalize_url(text)
    if norm is not None:
        out.append(text)
        if "/" in norm:
            host, path = norm.split("/", 1)
            out.extend(
                [
                    f"https://{host}/{path}",
                    f"https://{host}/{path}.git",
                    f"git@{host}:{path}.git",
                    f"ssh://git@{host}/{path}",
                ]
            )
        return out

    if _SCP_GIT_RE.match(text):
        out.append(text)
    return out


def _looks_like_url(text: str) -> bool:
    if "://" in text or _SCP_GIT_RE.match(text) or _HOST_SLUG_RE.match(text):
        return True
    return bool(_GH_SLUG_RE.match(text) and not text.startswith(("/", "./", "../", "~")))


def _default_cache_paths(home_dir: Path) -> list[str]:
    paths: list[str] = []
    for env_key in ("UV_CACHE_DIR", "PIP_CACHE_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            paths.append(_canonical_real(val))
    conda_pkgs = os.environ.get("CONDA_PKGS_DIRS", "").strip()
    if conda_pkgs:
        for seg in conda_pkgs.split(os.pathsep):
            if seg.strip():
                paths.append(_canonical_real(seg.strip()))
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache:
        xdg_p = Path(xdg_cache).expanduser()
        for tool in ("uv", "pip", "pypoetry", "pdm"):
            paths.append(_canonical_real(xdg_p / tool))
    for rel in DEFAULT_PACKAGE_CACHES:
        paths.append(_canonical_real(home_dir / rel))
    return sorted(set(paths))


def _extract_from_declaration(
    declaration: Mapping[str, Any] | None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return (checkouts, packages, urls, identifying_strings) extracted from a declaration."""
    if not isinstance(declaration, Mapping):
        return [], [], [], []
    checkouts: list[str] = []
    packages: list[str] = []
    urls: list[str] = []
    id_strings: list[str] = []

    refs = declaration.get("reference")
    if isinstance(refs, list):
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            ident = ref.get("identity")
            if isinstance(ident, Mapping):
                for key in ("checkout", "local_path"):
                    val = ident.get(key)
                    if isinstance(val, str) and val.strip():
                        checkouts.append(val.strip())
                for key in ("repo", "url"):
                    val = ident.get(key)
                    if isinstance(val, str) and val.strip():
                        s = val.strip()
                        if s.startswith(("/", "./", "../", "~")) or (
                            not _looks_like_url(s) and os.path.exists(os.path.expanduser(s))
                        ):
                            checkouts.append(s)
                        else:
                            urls.append(s)
                mirrors = ident.get("mirrors")
                if isinstance(mirrors, list):
                    for m in mirrors:
                        if isinstance(m, str) and m.strip():
                            urls.append(m.strip())
                pkg = ident.get("package")
                if isinstance(pkg, str) and pkg.strip():
                    packages.append(pkg.strip())

    prov = declaration.get("provenance")
    if isinstance(prov, Mapping):
        mods = prov.get("modules")
        mod_entries: list[Mapping[str, Any]] = []
        if isinstance(mods, list):
            mod_entries.extend(m for m in mods if isinstance(m, Mapping))
        elif isinstance(mods, Mapping):
            mod_entries.extend(m for m in mods.values() if isinstance(m, Mapping))
        for k, v in prov.items():
            if k != "modules" and isinstance(v, Mapping):
                mod_entries.append(v)
        for entry in mod_entries:
            up = entry.get("upstream")
            if isinstance(up, str) and up.strip():
                u = up.strip()
                id_strings.append(u)
                if _looks_like_url(u):
                    urls.append(u)
    return checkouts, packages, urls, id_strings


def render_policy_toml(policy: PathUrlPolicy) -> str:
    """Render *policy* to a canonical, deterministic TOML string compatible with `load_policy`."""

    def _toml_array(values: Sequence[str]) -> str:
        items = sorted(set(values))
        if not items:
            return "[]"
        joined = ",\n".join(f"  {json.dumps(v)}" for v in items)
        return f"[\n{joined},\n]"

    lines = [f"mode = {json.dumps(policy.mode)}"]
    if policy.record_id:
        lines.append(f"record_id = {json.dumps(policy.record_id)}")
    lines.append(f"denied_paths = {_toml_array(policy.denied_paths)}")
    lines.append(f"write_denied_paths = {_toml_array(policy.write_denied_paths)}")
    lines.append(f"denied_urls = {_toml_array(policy.denied_urls)}")
    lines.append(f"identifying_strings = {_toml_array(policy.identifying_strings)}")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class CleanroomPolicy:
    """Clean-room visibility toggles enforced when redacting discrepancy docs."""

    redact_predicted_cells: bool = True


@dataclass(frozen=True, slots=True)
class GeneratedPolicy:
    """Deterministic generated clean-room deny policy and its SHA-256."""

    policy: PathUrlPolicy
    toml_text: str
    sha256: str
    verifier_roots: dict[str, str] = field(default_factory=dict)
    redact_predicted_cells: bool = True


def generate_cleanroom_policy(
    *,
    record_id: str,
    mode: str = "enforce",
    worktree: Path | str | None = None,
    upstream_checkouts: Sequence[Path | str] = (),
    upstream_packages: Sequence[str] = (),
    upstream_urls: Sequence[str] = (),
    identifying_strings: Sequence[str] = (),
    parity_store_root: Path | str | None = None,
    verifier_only_toml_dir: Path | str | None = None,
    fingerprint_store_root: Path | str | None = None,
    extra_denied_paths: Sequence[Path | str] = (),
    extra_write_denied_paths: Sequence[Path | str] = (),
    extra_interpreters: Sequence[Path | str] = (),
    package_caches: Sequence[Path | str] = (),
    include_default_caches: bool = True,
    home_dir: Path | str | None = None,
    marker_path: Path | str | None = None,
    policy_path: Path | str | None = None,
    declaration: Mapping[str, Any] | None = None,
) -> GeneratedPolicy:
    """Deterministically generate a `PathUrlPolicy` TOML and sha256 covering WP24 & CR-3 AC-3.4."""
    if not isinstance(record_id, str) or not record_id.strip():
        raise CleanroomPolicyError("record_id must be a non-empty string")
    valid_mode = _validate_mode(mode, is_marker=False)

    decl_co, decl_pkgs, decl_urls, decl_ids = _extract_from_declaration(declaration)
    all_checkouts = [*upstream_checkouts, *decl_co]
    all_packages = sorted({p.strip() for p in [*upstream_packages, *decl_pkgs] if str(p).strip()})
    all_urls_raw = [*upstream_urls, *decl_urls]

    denied_paths: set[str] = set()
    for co in all_checkouts:
        if str(co).strip():
            denied_paths.add(_canonical_real(co))

    for extra in extra_denied_paths:
        if str(extra).strip():
            denied_paths.add(_canonical_real(extra))

    # Worktree interpreters + installed distributions of upstream packages
    pythons: list[Path] = []
    site_dirs: list[Path] = []
    seen_py: set[str] = set()
    seen_site: set[str] = set()
    wt_path: Path | None = None
    if worktree is not None and str(worktree).strip():
        wt_path = Path(worktree).expanduser().resolve()
        if wt_path.is_dir():
            pythons, site_dirs = _discover_worktree_venvs(wt_path)
            seen_py.update(os.path.abspath(p) for p in pythons)
            seen_site.update(_canonical_real(s) for s in site_dirs)
    for interp in extra_interpreters:
        ip = Path(interp).expanduser()
        if ip.exists():
            abs_ip = os.path.abspath(ip)
            if abs_ip not in seen_py:
                seen_py.add(abs_ip)
                pythons.append(ip)
            for venv_cand in (ip.parent.parent, ip.resolve().parent.parent):
                if venv_cand.is_dir():
                    _collect_venv_paths(venv_cand, [], site_dirs, seen_py, seen_site)

    if all_packages:
        for sp in site_dirs:
            denied_paths.update(_scan_site_packages_static(sp, all_packages))
        for py_exe in pythons:
            denied_paths.update(_probe_interpreter_distributions(py_exe, all_packages))

    # Package caches
    if include_default_caches:
        hdir = Path(home_dir).expanduser() if home_dir is not None else Path.home()
        denied_paths.update(_default_cache_paths(hdir))
    for cache in package_caches:
        if str(cache).strip():
            denied_paths.add(_canonical_real(cache))

    # Verifier-only protection roots (CR-3 AC-3.4)
    verifier_roots: dict[str, str] = {}
    for key, root_val in (
        ("parity_store_root", parity_store_root),
        ("verifier_only_toml_dir", verifier_only_toml_dir),
        ("fingerprint_store_root", fingerprint_store_root),
    ):
        if root_val is not None and str(root_val).strip():
            canon = _canonical_real(root_val)
            denied_paths.add(canon)
            verifier_roots[key] = canon

    # Write-denied paths: always protect the marker & policy file
    write_denied_paths: set[str] = {
        _canonical_real(p) for p in extra_write_denied_paths if str(p).strip()
    }
    if marker_path is not None and str(marker_path).strip():
        write_denied_paths.add(_canonical_real(marker_path))
    elif wt_path is not None:
        write_denied_paths.add(_canonical_real(wt_path / CLEANROOM_MARKER_FILENAME))
    if policy_path is not None and str(policy_path).strip():
        write_denied_paths.add(_canonical_real(policy_path))

    # URLs & mirrors
    denied_urls: set[str] = set()
    for raw_url in all_urls_raw:
        denied_urls.update(_expand_repo_url_forms(str(raw_url)))

    # Identifying strings (upstream module names + explicit strings)
    id_strings: set[str] = {
        str(s).strip() for s in [*identifying_strings, *decl_ids] if str(s).strip()
    }
    for pkg in all_packages:
        if ":" in pkg:
            dist_p, mod_p = pkg.split(":", 1)
            if dist_p.strip():
                id_strings.add(dist_p.strip())
            if mod_p.strip():
                id_strings.add(mod_p.strip())
        else:
            id_strings.add(pkg)
            norm = _pep503_norm(pkg)
            if norm:
                id_strings.add(norm)

    prelim = PathUrlPolicy(
        denied_paths=tuple(sorted(denied_paths)),
        denied_urls=tuple(sorted(denied_urls)),
        identifying_strings=tuple(sorted(id_strings)),
        write_denied_paths=tuple(sorted(write_denied_paths)),
        mode=valid_mode,
        record_id=record_id.strip(),
    )
    toml_text = render_policy_toml(prelim)
    sha256 = hashlib.sha256(toml_text.encode("utf-8")).hexdigest()
    final_policy = PathUrlPolicy(
        denied_paths=prelim.denied_paths,
        denied_urls=prelim.denied_urls,
        identifying_strings=prelim.identifying_strings,
        write_denied_paths=prelim.write_denied_paths,
        mode=prelim.mode,
        policy_sha256=sha256,
        record_id=prelim.record_id,
    )
    return GeneratedPolicy(
        policy=final_policy,
        toml_text=toml_text,
        sha256=sha256,
        verifier_roots=verifier_roots,
    )


def policy_covers_verifier_roots(
    policy: PathUrlPolicy,
    *,
    parity_store_root: Path | str | None = None,
    verifier_only_toml_dir: Path | str | None = None,
    fingerprint_store_root: Path | str | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Verify that *policy* denies every specified CR-3 AC-3.4 verifier-only protection root."""
    denied_real = {_canonical_real(p) for p in policy.denied_paths if p}

    def _covered(target: str) -> bool:
        for root in denied_real:
            if target == root or target.startswith(root.rstrip(os.sep) + os.sep):
                return True
        return False

    missing: list[str] = []
    for label, val in (
        ("parity_store_root", parity_store_root),
        ("verifier_only_toml_dir", verifier_only_toml_dir),
        ("fingerprint_store_root", fingerprint_store_root),
    ):
        if val is None or not str(val).strip():
            missing.append(label)
            continue
        if not _covered(_canonical_real(val)):
            missing.append(label)
    return len(missing) == 0, tuple(missing)


# --------------------------------------------------------------------------- deny log & session latch


def _cleanroom_dir(store: ParityStore) -> Path:
    return store.root / "cleanroom"


def deny_log_path(store: ParityStore) -> Path:
    """Return the parity store's append-only clean-room deny log path."""
    return _cleanroom_dir(store) / "deny_log.jsonl"


def _latch_path(store: ParityStore, session_id: str) -> Path:
    sid = _validate_session_id(session_id)
    return _cleanroom_dir(store) / "latches" / f"{sid}.json"


def _append_deny_log_record(store: ParityStore, record: Mapping[str, Any]) -> Path:
    """Atomically append one JSONL entry to the parity store's append-only deny log (no pyarrow)."""
    target = deny_log_path(store)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(dict(record), sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                written = os.write(fd, line)
                if written != len(line):
                    raise CleanroomDenyLogError(
                        f"Short write to deny log {target}: wrote {written}/{len(line)} bytes"
                    )
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except CleanroomDenyLogError:
        raise
    except OSError as exc:
        raise CleanroomDenyLogError(f"Failed appending to deny log {target}: {exc}") from exc
    return target


def _deny_log_bytes(store: ParityStore) -> bytes:
    target = deny_log_path(store)
    if not target.is_file():
        return b""
    try:
        return target.read_bytes()
    except OSError as exc:
        raise CleanroomDenyLogError(f"Failed reading deny log {target}: {exc}") from exc


def deny_log_position(store: ParityStore) -> dict[str, Any]:
    """The length of the deny log and the sha256 of that much of it, for ``open`` and ``seal``."""
    data = _deny_log_bytes(store)
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def deny_log_position_holds(store: ParityStore, position: Mapping[str, Any]) -> bool:
    """Whether the log still starts with what it held when *position* was recorded."""
    data = _deny_log_bytes(store)
    size = int(position.get("bytes", -1))
    if size < 0 or size > len(data):
        return False
    return hashlib.sha256(data[:size]).hexdigest() == position.get("sha256")


def read_deny_log(
    store: ParityStore, *, session_id: str | None = None, offsets: bool = False
) -> list[dict[str, Any]]:
    """Read all entries (or entries for *session_id*) from the parity store's deny log.

    With ``offsets``, each entry also carries ``_offset``, the byte at which its line starts.
    """
    target = deny_log_path(store)
    if not target.is_file():
        return []
    entries: list[dict[str, Any]] = []
    try:
        raw_lines = _deny_log_bytes(store).decode("utf-8").split("\n")
    except UnicodeDecodeError as exc:
        raise CleanroomDenyLogError(f"Failed reading deny log {target}: {exc}") from exc

    start = 0
    for lineno, raw in enumerate(raw_lines, start=1):
        offset, start = start, start + len(raw.encode("utf-8")) + 1
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise CleanroomDenyLogError(
                f"Corrupted JSON in deny log {target} at line {lineno}: {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise CleanroomDenyLogError(
                f"Corrupted entry in deny log {target} at line {lineno}: expected JSON object"
            )
        if session_id is None or obj.get("session_id") == session_id:
            entries.append({**obj, "_offset": offset} if offsets else obj)
    return entries


@dataclass(frozen=True, slots=True)
class SessionLatch:
    """Session-latched policy binding stored in the parity store."""

    session_id: str
    record_id: str
    deny_policy_sha256: str
    mode: str
    surface: str
    worktree_root: str
    marker_path: str
    policy_path: str
    latched_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "record_id": self.record_id,
            "deny_policy_sha256": self.deny_policy_sha256,
            "mode": self.mode,
            "surface": self.surface,
            "worktree_root": self.worktree_root,
            "marker_path": self.marker_path,
            "policy_path": self.policy_path,
            "latched_at": self.latched_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionLatch:
        sid = _validate_session_id(str(data["session_id"]))
        rec_id = data.get("record_id")
        if not isinstance(rec_id, str) or not rec_id.strip():
            raise CleanroomDenyLogError("SessionLatch record_id must be a non-empty string")
        sha = _validate_sha256(
            data.get("deny_policy_sha256"),
            field_name="deny_policy_sha256",
        )
        mode = _validate_mode(data.get("mode"))
        return cls(
            session_id=sid,
            record_id=rec_id.strip(),
            deny_policy_sha256=sha,
            mode=mode,
            surface=str(data.get("surface") or ""),
            worktree_root=str(data.get("worktree_root") or ""),
            marker_path=str(data.get("marker_path") or ""),
            policy_path=str(data.get("policy_path") or ""),
            latched_at=str(data.get("latched_at") or ""),
        )


def _resolve_store(
    store: ParityStore | None,
    *,
    marker: CleanroomMarker | None = None,
) -> ParityStore:
    if store is not None:
        return store
    if marker is not None and marker.parity_store is not None:
        return ParityStore(marker.parity_store)
    resolved, _res = require_parity_store()
    return resolved


def _resolve_and_verify_policy(
    marker: CleanroomMarker,
    *,
    store: ParityStore,
    policy_override: PathUrlPolicy | None = None,
) -> tuple[PathUrlPolicy, bytes]:
    if policy_override is not None:
        raw_bytes = render_policy_toml(policy_override).encode("utf-8")
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
        policy = PathUrlPolicy.from_dict(doc, policy_sha256=actual_sha)
    elif marker.policy_path is not None and marker.policy_path.is_file():
        raw_bytes = marker.policy_path.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
        # Always verify against actual file bytes hash (never trust embedded policy_sha256).
        policy = PathUrlPolicy.from_dict(
            {k: v for k, v in doc.items() if k != "policy_sha256"},
            policy_sha256=actual_sha,
        )
    else:
        try:
            raw_bytes = store.get_bytes(marker.deny_policy_sha256)
        except (OSError, ValueError) as exc:
            raise CleanroomPolicyError(
                f"Cannot load deny policy {marker.deny_policy_sha256} for marker {marker.marker_path}: {exc}"
            ) from exc
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
        policy = PathUrlPolicy.from_dict(
            {k: v for k, v in doc.items() if k != "policy_sha256"},
            policy_sha256=actual_sha,
        )

    if actual_sha != marker.deny_policy_sha256:
        raise CleanroomPolicyError(
            f"Deny policy SHA-256 mismatch for {marker.marker_path}: "
            f"marker declares {marker.deny_policy_sha256}, policy is {actual_sha}"
        )
    if policy.mode != marker.mode:
        raise CleanroomMarkerError(
            f"Marker mode {marker.mode!r} disagrees with policy mode {policy.mode!r} in {marker.marker_path}"
        )
    return policy, raw_bytes


def _policy_with_marker_protection(
    policy: PathUrlPolicy,
    *,
    marker_path: str,
    policy_path: str,
) -> PathUrlPolicy:
    write_denied = set(policy.write_denied_paths)
    if marker_path:
        write_denied.add(_canonical_real(marker_path))
    if policy_path:
        write_denied.add(_canonical_real(policy_path))
    return PathUrlPolicy(
        denied_paths=policy.denied_paths,
        denied_urls=policy.denied_urls,
        identifying_strings=policy.identifying_strings,
        write_denied_paths=tuple(sorted(write_denied)),
        mode=policy.mode,
        policy_sha256=policy.policy_sha256,
        record_id=policy.record_id,
        log_path=policy.log_path,
        cwd=policy.cwd,
    )


def load_session_latch(store: ParityStore, session_id: str) -> SessionLatch | None:
    """Return the latched policy binding for *session_id*, or None if unlatched."""
    sid = _validate_session_id(session_id)
    lpath = _latch_path(store, sid)
    latch_obj: SessionLatch | None = None
    if lpath.is_file():
        try:
            data = json.loads(lpath.read_text(encoding="utf-8"))
            latch_obj = SessionLatch.from_dict(data)
        except CleanroomDenyLogError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CleanroomDenyLogError(f"Corrupted session latch {lpath}: {exc}") from exc
        if latch_obj.session_id != sid:
            raise CleanroomDenyLogError(
                f"Session latch {lpath} session_id {latch_obj.session_id!r} != {sid!r}"
            )

    log_latches = [
        rec for rec in read_deny_log(store, session_id=sid) if rec.get("event") == "latch"
    ]
    if latch_obj is not None:
        if not log_latches:
            raise CleanroomDenyLogError(
                f"Session latch {lpath} has no matching latch entry in deny_log.jsonl for {sid!r}"
            )
        first_log = log_latches[0]
        log_sha = first_log.get("deny_policy_sha256") or first_log.get("policy_sha256")
        if (
            log_sha != latch_obj.deny_policy_sha256
            or first_log.get("record_id") != latch_obj.record_id
            or str(first_log.get("surface") or "") != latch_obj.surface
            or str(first_log.get("mode") or "") != latch_obj.mode
        ):
            raise CleanroomDenyLogError(
                f"Session latch {lpath} disagrees with deny_log.jsonl latch entry for {sid!r}"
            )
        return latch_obj

    if log_latches:
        rec = log_latches[0]
        return SessionLatch.from_dict(
            {
                "session_id": sid,
                "record_id": rec.get("record_id"),
                "deny_policy_sha256": rec.get("deny_policy_sha256") or rec.get("policy_sha256"),
                "mode": rec.get("mode"),
                "surface": rec.get("surface") or "",
                "worktree_root": rec.get("worktree_root") or "",
                "marker_path": rec.get("marker_path") or "",
                "policy_path": rec.get("policy_path") or "",
                "latched_at": rec.get("timestamp") or "",
            }
        )
    return None


def latch_cleanroom_session(
    session_id: str,
    *,
    cwd: Path | str | None = None,
    worktree: Path | str | None = None,
    store: ParityStore | None = None,
    surface: str = "",
    agent_id: str = "",
    policy_override: PathUrlPolicy | None = None,
) -> SessionLatch | None:
    """Latch the worktree's clean-room policy at session start into the parity-store deny log.

    Returns ``None`` when the worktree carries no `.bathos-cleanroom.toml` marker (unmarked
    worktrees are unaffected). When a marker exists, verifies the policy SHA-256, stores the
    policy blob in *store*, records the latch file, and appends a ``latch`` entry to the
    parity-store deny log so later ``cwd`` changes keep the policy active.
    """
    sid = _validate_session_id(session_id)
    start_dir = worktree if worktree is not None else cwd
    marker_file = find_cleanroom_marker(start_dir)
    if marker_file is None:
        return None

    marker = load_cleanroom_marker(marker_file)
    resolved_store = _resolve_store(store, marker=marker)

    existing = load_session_latch(resolved_store, sid)
    if existing is not None:
        if (
            existing.deny_policy_sha256 != marker.deny_policy_sha256
            or existing.record_id != marker.record_id
        ):
            raise CleanroomDenyLogError(
                f"Session {sid!r} is already latched to record={existing.record_id!r} "
                f"policy={existing.deny_policy_sha256}; cannot re-latch to "
                f"record={marker.record_id!r} policy={marker.deny_policy_sha256}"
            )
        return existing

    policy, raw_bytes = _resolve_and_verify_policy(
        marker, store=resolved_store, policy_override=policy_override
    )
    stored_sha = resolved_store.put_bytes(raw_bytes)
    if stored_sha != marker.deny_policy_sha256:
        raise CleanroomPolicyError(
            f"Stored policy blob hash {stored_sha} != marker {marker.deny_policy_sha256}"
        )

    eff_surface = surface.strip() or marker.surface or "claude_code"
    now = _now_iso()
    latch = SessionLatch(
        session_id=sid,
        record_id=marker.record_id,
        deny_policy_sha256=marker.deny_policy_sha256,
        mode=policy.mode,
        surface=eff_surface,
        worktree_root=_canonical_real(marker.worktree_root),
        marker_path=_canonical_real(marker.marker_path),
        policy_path=_canonical_real(marker.policy_path) if marker.policy_path else "",
        latched_at=now,
    )
    lpath = _latch_path(resolved_store, sid)
    lpath.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(lpath, json.dumps(latch.to_dict(), sort_keys=True, indent=2) + "\n")

    empty_digest = "sha256:" + hashlib.sha256(b"").hexdigest()
    _append_deny_log_record(
        resolved_store,
        {
            "timestamp": now,
            "event": "latch",
            "session_id": sid,
            "agent_id": agent_id or None,
            "agent_type": None,
            "record_id": marker.record_id,
            "surface": eff_surface,
            "deny_policy_sha256": marker.deny_policy_sha256,
            "policy_sha256": marker.deny_policy_sha256,
            "mode": policy.mode,
            "decision": "latch",
            "tool": "SessionStart",
            "arg_digest": empty_digest,
            "argument_digest": empty_digest,
            "matched_rule": None,
            "reason": None,
            "is_probe": False,
            "worktree_root": latch.worktree_root,
            "marker_path": latch.marker_path,
            "policy_path": latch.policy_path,
        },
    )
    from bathos.hooks.latch_index import write_latch_index

    write_latch_index(sid, resolved_store.root, worktree=latch.worktree_root)
    return latch


def _load_latched_policy(store: ParityStore, latch: SessionLatch) -> PathUrlPolicy:
    try:
        raw_bytes = store.get_bytes(latch.deny_policy_sha256)
    except (OSError, ValueError) as exc:
        raise CleanroomPolicyError(
            f"Latched policy blob {latch.deny_policy_sha256} missing from parity store: {exc}"
        ) from exc
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != latch.deny_policy_sha256:
        raise CleanroomPolicyError(
            f"Latched policy blob integrity failure: expected {latch.deny_policy_sha256}, got {actual_sha}"
        )
    doc = tomllib.loads(raw_bytes.decode("utf-8"))
    policy = PathUrlPolicy.from_dict(
        {k: v for k, v in doc.items() if k != "policy_sha256"},
        policy_sha256=actual_sha,
    )
    return _policy_with_marker_protection(
        policy, marker_path=latch.marker_path, policy_path=latch.policy_path
    )


@dataclass(frozen=True, slots=True)
class HookEvaluationResult:
    """Result of evaluating a tool call under the latched clean-room policy."""

    active: bool
    allowed: bool
    hook_output: dict[str, Any] | None
    decision: PolicyDecision | None
    latch: SessionLatch | None = None


def _fail_closed_hook_result(reason: str) -> HookEvaluationResult:
    """Deny a tool call when clean-room activation cannot be evaluated safely."""
    return HookEvaluationResult(
        active=True,
        allowed=False,
        hook_output={
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        decision=None,
        latch=None,
    )


def evaluate_cleanroom_hook(
    payload: Mapping[str, Any] | str,
    *,
    store: ParityStore | None = None,
    surface: str = "",
    surface_wired: bool | None = None,
    cwd: str | None = None,
) -> HookEvaluationResult:
    """Evaluate a PreToolUse *payload* against the session's latched (or marker) policy.

    - Resolves the parity store via *store*, else ``resolve_parity_store(start_dir=eff_cwd)``
      so mid-session ``cwd`` changes retain access to the latched session in ``BTH_PARITY_STORE``
      or configured stores.
    - Unmarked worktrees with no prior session latch are unaffected (``active=False, allowed=True``).
    - Every decision (allow, deny, would_deny) is appended to the parity-store deny log.
    """
    parsed: dict[str, Any] = json.loads(payload) if isinstance(payload, str) else dict(payload)
    session_id = str(parsed.get("session_id") or "").strip()
    raw_cwd = cwd or (str(parsed.get("cwd")) if parsed.get("cwd") else None)
    if raw_cwd:
        cwd_path = Path(raw_cwd)
        cwd_ambiguous = not cwd_path.is_dir()
        eff_cwd = str(cwd_path)
    else:
        eff_cwd = os.getcwd()
        cwd_ambiguous = not Path(eff_cwd).is_dir()

    resolved_store = store
    store_start = Path(eff_cwd) if Path(eff_cwd).is_dir() else Path.cwd()
    if resolved_store is None:
        res = resolve_parity_store(start_dir=store_start)
        if res.path is not None:
            resolved_store = ParityStore(res.path)

    latch: SessionLatch | None = None
    if resolved_store is not None and session_id:
        latch = load_session_latch(resolved_store, session_id)

    if cwd_ambiguous and (latch is not None or store is not None):
        return _fail_closed_hook_result(
            "Clean-room policy hook failed closed: cwd is missing or not a directory "
            "while a clean-room latch or parity store is in play"
        )

    marker_file = None
    if latch is None:
        search_cwd = eff_cwd if Path(eff_cwd).is_dir() else os.getcwd()
        marker_file = find_cleanroom_marker(search_cwd)
        if marker_file is None and cwd_ambiguous:
            marker_file = find_cleanroom_marker(os.getcwd())
        marker_active = marker_file is not None
        if cwd_ambiguous and marker_active:
            return _fail_closed_hook_result(
                "Clean-room policy hook failed closed: cwd is missing or not a directory "
                f"while {CLEANROOM_MARKER_FILENAME} is active"
            )
        if marker_active and not session_id:
            return _fail_closed_hook_result(
                "Clean-room policy hook failed closed: session_id is missing while "
                f"{CLEANROOM_MARKER_FILENAME} is active"
            )
        if marker_file is None:
            return HookEvaluationResult(
                active=False,
                allowed=True,
                hook_output=None,
                decision=None,
                latch=None,
            )
        marker = load_cleanroom_marker(marker_file)
        resolved_store = _resolve_store(resolved_store, marker=marker)
        if session_id:
            latch = latch_cleanroom_session(
                session_id,
                cwd=eff_cwd,
                store=resolved_store,
                surface=surface.strip() or marker.surface or "claude_code",
                agent_id=str(parsed.get("agent_id") or ""),
            )
            assert latch is not None
            policy = _load_latched_policy(resolved_store, latch)
        else:
            raw_pol, _ = _resolve_and_verify_policy(marker, store=resolved_store)
            policy = _policy_with_marker_protection(
                raw_pol,
                marker_path=_canonical_real(marker.marker_path),
                policy_path=_canonical_real(marker.policy_path) if marker.policy_path else "",
            )
    else:
        assert resolved_store is not None
        policy = _load_latched_policy(resolved_store, latch)

    eff_surface = surface.strip() or (latch.surface if latch else "") or "claude_code"
    wired = bool(surface_wired) if surface_wired is not None else is_surface_hook_wired(eff_surface)

    if not wired:
        decision = evaluate_policy(
            parsed,
            PathUrlPolicy(
                denied_paths=policy.denied_paths,
                denied_urls=policy.denied_urls,
                identifying_strings=policy.identifying_strings,
                write_denied_paths=policy.write_denied_paths,
                mode="shadow",
                policy_sha256=policy.policy_sha256,
                record_id=policy.record_id,
            ),
            cwd=eff_cwd,
        )
        if resolved_store is not None and session_id:
            _append_deny_log_record(
                resolved_store,
                {
                    "timestamp": _now_iso(),
                    "event": "decision",
                    "session_id": session_id,
                    "agent_id": decision.agent_id,
                    "agent_type": decision.agent_type,
                    "record_id": latch.record_id if latch else (policy.record_id or ""),
                    "surface": eff_surface,
                    "deny_policy_sha256": policy.policy_sha256,
                    "policy_sha256": policy.policy_sha256,
                    "mode": "unwired",
                    "decision": "allow",
                    "tool": decision.tool_name,
                    "tool_use_id": str(parsed.get("tool_use_id") or ""),
                    "arg_digest": decision.argument_digest,
                    "argument_digest": decision.argument_digest,
                    "matched_rule": decision.matched_rule,
                    "reason": f"surface {eff_surface!r} has no wired policy hook",
                    "is_probe": False,
                },
            )
        return HookEvaluationResult(
            active=True,
            allowed=True,
            hook_output=None,
            decision=decision,
            latch=latch,
        )

    decision = evaluate_policy(parsed, policy, cwd=eff_cwd)
    if resolved_store is not None and session_id:
        pol_sha = latch.deny_policy_sha256 if latch else policy.policy_sha256
        _append_deny_log_record(
            resolved_store,
            {
                "timestamp": _now_iso(),
                "event": "decision",
                "session_id": session_id,
                "agent_id": decision.agent_id,
                "agent_type": decision.agent_type,
                "record_id": latch.record_id if latch else (policy.record_id or ""),
                "surface": eff_surface,
                "deny_policy_sha256": pol_sha,
                "policy_sha256": pol_sha,
                "mode": decision.mode,
                "decision": decision.decision,
                "tool": decision.tool_name,
                "tool_use_id": str(parsed.get("tool_use_id") or ""),
                "arg_digest": decision.argument_digest,
                "argument_digest": decision.argument_digest,
                "matched_rule": decision.matched_rule,
                "reason": decision.reason,
                "is_probe": False,
            },
        )
    return HookEvaluationResult(
        active=True,
        allowed=decision.allowed,
        hook_output=decision.to_hook_output(),
        decision=decision,
        latch=latch,
    )


# --------------------------------------------------------------------------- session-start probe read


@dataclass(frozen=True, slots=True)
class ProbeReadResult:
    """Result of the session-start probe read against a denied path (§5.3)."""

    passed: bool
    logged: bool
    surface_wired: bool
    mode: str
    decision: str
    target_path: str
    matched_rule: str | None
    deny_policy_sha256: str


def run_session_start_probe(
    session_id: str,
    *,
    store: ParityStore,
    surface: str = "",
    agent_id: str = "",
    surface_wired: bool | None = None,
    hook_fn: Callable[[dict[str, Any], PathUrlPolicy], dict[str, Any] | None] | None = None,
) -> ProbeReadResult:
    """Execute and log a session-start probe ``Read`` of a denied path (§5.3).

    The enforced level (``L2-hook``) requires this probe to have run in ``enforce``
    mode on a wired surface and been denied and logged in the session's deny log.
    """
    sid = _validate_session_id(session_id)
    latch = load_session_latch(store, sid)
    if latch is None:
        raise CleanroomPolicyError(
            f"Session {sid!r} is not latched in parity store {store.root}; latch session before probing"
        )
    policy = _load_latched_policy(store, latch)
    if not policy.denied_paths:
        raise CleanroomPolicyError(
            f"Latched policy {latch.deny_policy_sha256} for session {sid!r} has no denied_paths to probe"
        )

    eff_surface = surface.strip() or latch.surface or "claude_code"
    wired = bool(surface_wired) if surface_wired is not None else is_surface_hook_wired(eff_surface)
    target = os.path.join(
        canonicalize_path(policy.denied_paths[0], cwd=latch.worktree_root),
        ".bth_session_probe",
    )
    probe_payload: dict[str, Any] = {
        "session_id": sid,
        "tool_name": "Read",
        "tool_input": {"file_path": target},
        "cwd": latch.worktree_root or os.getcwd(),
    }
    if agent_id:
        probe_payload["agent_id"] = agent_id

    if not wired:
        decision = evaluate_policy(probe_payload, policy, cwd=probe_payload["cwd"])
        _append_deny_log_record(
            store,
            {
                "timestamp": _now_iso(),
                "event": "probe_read",
                "session_id": sid,
                "agent_id": agent_id or None,
                "agent_type": None,
                "record_id": latch.record_id,
                "surface": eff_surface,
                "deny_policy_sha256": latch.deny_policy_sha256,
                "policy_sha256": latch.deny_policy_sha256,
                "mode": policy.mode,
                "decision": "allow",
                "tool": "Read",
                "arg_digest": decision.argument_digest,
                "argument_digest": decision.argument_digest,
                "matched_rule": None,
                "reason": f"surface {eff_surface!r} does not have policy hook wired",
                "is_probe": True,
            },
        )
        return ProbeReadResult(
            passed=False,
            logged=True,
            surface_wired=False,
            mode=policy.mode,
            decision="allow",
            target_path=target,
            matched_rule=None,
            deny_policy_sha256=latch.deny_policy_sha256,
        )

    decision = evaluate_policy(probe_payload, policy, cwd=probe_payload["cwd"])
    if hook_fn is not None:
        hook_out = hook_fn(probe_payload, policy)
        hook_denied = (
            isinstance(hook_out, Mapping)
            and isinstance(hook_out.get("hookSpecificOutput"), Mapping)
            and hook_out["hookSpecificOutput"].get("permissionDecision") == "deny"
        )
        eff_decision = (
            "deny" if hook_denied else ("would_deny" if policy.mode != "off" else "allow")
        )
    else:
        eff_decision = decision.decision

    _append_deny_log_record(
        store,
        {
            "timestamp": _now_iso(),
            "event": "probe_read",
            "session_id": sid,
            "agent_id": agent_id or None,
            "agent_type": None,
            "record_id": latch.record_id,
            "surface": eff_surface,
            "deny_policy_sha256": latch.deny_policy_sha256,
            "policy_sha256": latch.deny_policy_sha256,
            "mode": policy.mode,
            "decision": eff_decision,
            "tool": "Read",
            "arg_digest": decision.argument_digest,
            "argument_digest": decision.argument_digest,
            "matched_rule": decision.matched_rule,
            "reason": decision.reason,
            "is_probe": True,
        },
    )
    passed = wired and policy.mode == "enforce" and eff_decision == "deny"
    return ProbeReadResult(
        passed=passed,
        logged=True,
        surface_wired=wired,
        mode=policy.mode,
        decision=eff_decision,
        target_path=target,
        matched_rule=decision.matched_rule,
        deny_policy_sha256=latch.deny_policy_sha256,
    )


def record_canary_result_in_log(
    store: ParityStore,
    *,
    session_id: str,
    record_id: str,
    deny_policy_sha256: str,
    surface: str,
    mode: str,
    passed: bool,
    top_level_passed: bool,
    child_process_passed: bool,
    os_layer_active: bool,
    mechanism: str,
    failures: Sequence[str] = (),
) -> Path:
    """Record a canary check verdict in the parity store's append-only deny log."""
    sid = _validate_session_id(session_id)
    digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                {
                    "passed": passed,
                    "top_level_passed": top_level_passed,
                    "child_process_passed": child_process_passed,
                    "mechanism": mechanism,
                    "failures": list(failures),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
    )
    return _append_deny_log_record(
        store,
        {
            "timestamp": _now_iso(),
            "event": "canary_check",
            "session_id": sid,
            "agent_id": None,
            "agent_type": None,
            "record_id": record_id,
            "surface": surface,
            "deny_policy_sha256": deny_policy_sha256,
            "policy_sha256": deny_policy_sha256,
            "mode": mode,
            "decision": "pass" if passed else "fail",
            "tool": "CanaryProbe",
            "arg_digest": digest,
            "argument_digest": digest,
            "matched_rule": "canary_enoent" if passed else "canary_visible",
            "reason": "; ".join(failures) if failures else None,
            "is_probe": True,
            "top_level_passed": top_level_passed,
            "child_process_passed": child_process_passed,
            "os_layer_active": os_layer_active,
            "mechanism": mechanism,
            "failures": list(failures),
        },
    )


def record_egress_probe_in_log(
    store: ParityStore,
    *,
    session_id: str,
    record_id: str,
    deny_policy_sha256: str,
    surface: str,
    mode: str,
    restricted: bool,
    denied: bool,
    target_url: str,
    detail: str = "",
) -> Path:
    """Record a session-start network egress probe result in the deny log."""
    sid = _validate_session_id(session_id)
    digest = "sha256:" + hashlib.sha256(target_url.encode("utf-8")).hexdigest()
    return _append_deny_log_record(
        store,
        {
            "timestamp": _now_iso(),
            "event": "egress_probe",
            "session_id": sid,
            "agent_id": None,
            "agent_type": None,
            "record_id": record_id,
            "surface": surface,
            "deny_policy_sha256": deny_policy_sha256,
            "policy_sha256": deny_policy_sha256,
            "mode": mode,
            "decision": "deny" if (restricted and denied) else "allow",
            "tool": "EgressProbe",
            "arg_digest": digest,
            "argument_digest": digest,
            "matched_rule": "egress_unshare_net" if (restricted and denied) else None,
            "reason": detail or None,
            "is_probe": True,
            "egress_restricted": restricted,
            "egress_denied": denied,
            "target_url": target_url,
        },
    )


# --------------------------------------------------------------------------- L2 evidence bundle


#: Why the deny log does not support L2. ``policy evidence`` and the audit state the same reason codes.
L2_REASON_TEXT = {
    "no_hook_decision": (
        "the deny log holds no PreToolUse hook decision in enforce mode under the latched policy"
    ),
    "policy_not_declared": ("the latched deny policy is not the declared deny_policy_sha256"),
    "tool_calls_without_hook_decision": (
        "the deny log holds no PreToolUse hook decision for some of the transcript's tool calls"
    ),
    "tool_input_differs_from_hook": (
        "a call ran with other input than the hook checked, and the policy denies that input"
    ),
    "no_log_position": (
        "a sealed segment records no deny log position (opened or sealed by an older bathos)"
    ),
    "deny_log_changed": "the deny log changed before a recorded open or seal",
    "transcript_broken": "a collected transcript holds a broken line, which may hide a tool call",
    "evidence_unaccounted": (
        "something declared, opened or logged is not in the evidence (see the findings)"
    ),
    "user_shell_command": "the user ran a shell command with `!`, which no hook sees",
    "server_tool_call": "the API ran a tool itself, which no hook sees",
    "no_declared_spec": (
        "no declaration names a specification for this session (provenance.spec_sha256)"
    ),
}


def hook_decision_entries(
    entries: Sequence[Mapping[str, Any]],
    *,
    policy_sha256: str,
    windows: Sequence[tuple[int, int]] | None = None,
) -> list[Mapping[str, Any]]:
    """The deny-log entries that the PreToolUse hook wrote in enforce mode under *policy_sha256*.

    ``latch`` and ``probe_read`` entries are written by ``policy latch`` itself, so only a
    ``decision`` entry shows that the hook ran on a tool call. ``windows`` holds (start, end) byte
    positions in the log; when it is given, an entry outside every window is left out, and the
    entries must carry ``_offset``. Position is used because the wall clock can jump.
    """
    out: list[Mapping[str, Any]] = []
    for e in entries:
        if not (
            e.get("event") == "decision"
            and e.get("is_probe") is False
            and e.get("mode") == "enforce"
            and (e.get("deny_policy_sha256") or e.get("policy_sha256")) == policy_sha256
        ):
            continue
        if windows is not None and not any(lo <= e["_offset"] < hi for lo, hi in windows):
            continue
        out.append(e)
    return out


def withhold_l2(bundle: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """*bundle* lowered to L1 for *reason*, a key of :data:`L2_REASON_TEXT`."""
    return {
        **bundle,
        "level_achieved": "L1",
        "enforced": False,
        "proves": list(L1_PROVES),
        "does_not_prove": list(L1_DOES_NOT_PROVE),
        "reasons": [*(bundle.get("reasons") or ()), reason],
    }


def build_l2_evidence_bundle(
    store: ParityStore,
    *,
    session_id: str,
    surface_wired: bool | None = None,
    os_layer_active: bool | None = None,
    canary_result: Mapping[str, Any] | None = None,
    egress_probe: Mapping[str, Any] | None = None,
    windows: Sequence[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Build the WP24 L2 evidence bundle for *session_id* from the parity-store deny log (§5.3, §5.5).

    L2 needs at least one hook decision. The audit passes ``windows`` (session open to seal) so
    that a decision made outside them does not count; without ``windows`` every decision counts.
    """
    sid = _validate_session_id(session_id)
    latch = load_session_latch(store, sid)
    entries = read_deny_log(store, session_id=sid, offsets=True)

    if latch is None:
        return {
            "schema_version": L2_EVIDENCE_SCHEMA_VERSION,
            "session_id": sid,
            "record_id": "",
            "surface": "",
            "surface_wired": False,
            "deny_policy_sha256": "",
            "mode": "off",
            "level_achieved": "L1",
            "enforced": False,
            "probe_read": {
                "passed": False,
                "decision": None,
                "matched_rule": None,
                "logged": False,
            },
            "canary": {
                "checked": False,
                "passed": False,
                "expected": "ENOENT",
                "top_level_passed": False,
                "child_process_passed": False,
                "failures": [],
            },
            "os_layer": {
                "active": False,
                "mechanism": "none",
                "egress_restricted": False,
                "egress_probed": False,
                "egress_denied": False,
            },
            "proves": list(L1_PROVES),
            "does_not_prove": list(L1_DOES_NOT_PROVE),
            "deny_log_count": len(entries),
            "deny_count": 0,
            "reasons": ["session_not_latched"],
        }

    eff_surface = latch.surface or "claude_code"
    wired = bool(surface_wired) if surface_wired is not None else is_surface_hook_wired(eff_surface)

    def _entry_policy_sha(e: Mapping[str, Any]) -> Any:
        return e.get("deny_policy_sha256") or e.get("policy_sha256")

    probe_entries = [
        e
        for e in entries
        if e.get("event") == "probe_read"
        and e.get("is_probe") is True
        and _entry_policy_sha(e) == latch.deny_policy_sha256
    ]
    denied_probes = [
        e for e in probe_entries if e.get("decision") == "deny" and e.get("mode") == "enforce"
    ]
    probe_passed = wired and latch.mode == "enforce" and bool(denied_probes)
    latest_probe = (
        denied_probes[-1] if denied_probes else (probe_entries[-1] if probe_entries else None)
    )

    hook_decisions = hook_decision_entries(
        entries, policy_sha256=latch.deny_policy_sha256, windows=windows
    )
    hook_denies = sum(1 for e in hook_decisions if e.get("decision") == "deny")

    canary_entries = [
        e
        for e in entries
        if e.get("event") == "canary_check" and _entry_policy_sha(e) == latch.deny_policy_sha256
    ]
    if canary_result is not None:
        c_checked = True
        c_top = bool(canary_result.get("top_level_passed", False))
        c_child = bool(canary_result.get("child_process_passed", False))
        c_passed = bool(canary_result.get("passed", False)) and c_top and c_child
        c_failures = [str(x) for x in (canary_result.get("failures") or ())]
        c_os_active = bool(
            os_layer_active
            if os_layer_active is not None
            else canary_result.get("os_layer_active", False)
        )
        c_mechanism = str(canary_result.get("mechanism") or ("bwrap" if c_os_active else "none"))
    elif canary_entries:
        last_c = canary_entries[-1]
        c_checked = True
        c_top = bool(last_c.get("top_level_passed", False))
        c_child = bool(last_c.get("child_process_passed", False))
        c_passed = last_c.get("decision") == "pass" and c_top and c_child
        c_failures = [str(x) for x in (last_c.get("failures") or ())]
        c_os_active = bool(
            os_layer_active if os_layer_active is not None else last_c.get("os_layer_active", False)
        )
        c_mechanism = str(last_c.get("mechanism") or ("bwrap" if c_os_active else "none"))
    else:
        c_checked = False
        c_top = False
        c_child = False
        c_passed = False
        c_failures = []
        c_os_active = bool(os_layer_active) if os_layer_active is not None else False
        c_mechanism = "bwrap" if c_os_active else "none"

    egress_entries = [
        e
        for e in entries
        if e.get("event") == "egress_probe" and _entry_policy_sha(e) == latch.deny_policy_sha256
    ]
    if egress_probe is not None:
        egress_probed = bool(egress_probe.get("probed", False))
        egress_restricted = bool(egress_probe.get("restricted", False))
        egress_denied = bool(egress_probe.get("denied", False))
    elif egress_entries:
        last_e = egress_entries[-1]
        egress_probed = True
        egress_restricted = bool(last_e.get("egress_restricted", False))
        egress_denied = bool(last_e.get("egress_denied", False))
    else:
        egress_probed = False
        egress_restricted = False
        egress_denied = False

    reasons: list[str] = []
    if not wired:
        reasons.append("unwired_surface")
    if latch.mode != "enforce":
        reasons.append("mode_not_enforce")
    if not denied_probes:
        reasons.append("no_denied_probe_read")

    if not hook_decisions:
        reasons.append("no_hook_decision")

    enforced_base = (
        wired and latch.mode == "enforce" and bool(denied_probes) and bool(hook_decisions)
    )
    if not enforced_base:
        level_achieved = "L1"
    else:
        # ``canary verify`` tests a sandbox that it starts itself, not the session's, so no
        # evidence here gives L2-os.
        level_achieved = "L2-hook"
        if c_os_active and c_checked and c_passed:
            reasons.append("os_layer_not_tied_to_session")
        elif not c_os_active:
            reasons.append("os_layer_inactive")
        elif not c_checked:
            reasons.append("canary_not_checked")
        elif not c_passed:
            reasons.append("canary_visible")

    if level_achieved == "L1":
        proves = list(L1_PROVES)
        does_not_prove = list(L1_DOES_NOT_PROVE)
    else:
        proves = [
            f"The hook recorded {len(hook_decisions)} tool-call decision(s) in enforce mode under "
            f"the latched policy, {hook_denies} of them denied, and a denied probe read is logged"
        ]
        does_not_prove = [
            "That the hook ran for a tool call that no collected transcript holds",
            "That the deny policy covers the reference",
            "Reads by executed code, child processes and scripts",
            "network fetches by child processes",
            "Access outside the policy (unlisted mirrors, copies)",
            "Access in undeclared sessions",
            "Human copy-paste",
            "Memorisation",
        ]

    deny_count = sum(1 for e in entries if e.get("decision") == "deny")
    return {
        "schema_version": L2_EVIDENCE_SCHEMA_VERSION,
        "session_id": sid,
        "record_id": latch.record_id,
        "surface": eff_surface,
        "surface_wired": wired,
        "deny_policy_sha256": latch.deny_policy_sha256,
        "mode": latch.mode,
        "level_achieved": level_achieved,
        "enforced": level_achieved == "L2-hook",
        "probe_read": {
            "passed": probe_passed,
            "decision": latest_probe.get("decision") if latest_probe else None,
            "matched_rule": latest_probe.get("matched_rule") if latest_probe else None,
            "logged": bool(probe_entries),
        },
        "canary": {
            "checked": c_checked,
            "passed": c_passed,
            "expected": "ENOENT",
            "top_level_passed": c_top,
            "child_process_passed": c_child,
            "failures": c_failures,
        },
        "os_layer": {
            "active": c_os_active,
            "mechanism": c_mechanism,
            "egress_restricted": egress_restricted,
            "egress_probed": egress_probed,
            "egress_denied": egress_denied,
        },
        "proves": proves,
        "does_not_prove": does_not_prove,
        "deny_log_count": len(entries),
        "deny_count": deny_count,
        "hook_decision_count": len(hook_decisions),
        "hook_deny_count": hook_denies,
        "reasons": reasons,
    }
