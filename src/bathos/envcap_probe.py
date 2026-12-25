"""Stdlib-only environment probe for bathos run capture (WP12a, spec 261123 §6.1).

This file is READ as source and executed with ``<script interpreter> -c <source>``. It is never
run as a script path, because that would put ``src/bathos`` on ``sys.path`` and let bathos
modules shadow the user's.

Contract with the parent (``bathos.env_capture`` and ``bathos.dependency_provenance``):

- ``-I`` is NOT used: the child's environment and import path are the script's own.
- ``BTH_PROBE_PATH0`` (when set) replaces the ``''`` entry that ``-c`` puts at ``sys.path[0]``,
  unless ``-P``/``-I`` (``sys.flags.safe_path``) means nothing was prepended.
- ``BTH_PROBE_OUT`` names the JSON file to write. It is rewritten atomically after every
  step, so a probe killed at the total time bound still leaves the facts gathered so far.
- ``BTH_PROBE_PLUGIN_GROUP`` names the entry-point group of static capture plugins.
- ``BTH_PROBE_PLUGIN_TIMEOUT_S`` bounds each plugin (spec §WP13: 10 s).
- ``BTH_PROBE_PACKAGES`` (optional JSON list of ``dist`` or ``dist:module`` entries) enables
  per-package dependency provenance inspection (#2946 / #3701).
- ``BTH_PROBE_MODE``: ``"all"`` (default) runs the full env probe + tracked packages + plugins;
  ``"packages_only"`` runs only tracked package inspection for standalone ``capture_dependency_provenance``.
- The file ends with ``"done": true`` only when every step ran. The parent treats a state
  without it as an incomplete probe.

Nothing here imports a framework (jax, torch, numpy): versions come from package metadata.
"""

import contextlib
import hashlib
import importlib.machinery
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import signal
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

_out_path = os.environ["BTH_PROBE_OUT"]
_plugin_group = os.environ.get("BTH_PROBE_PLUGIN_GROUP", "bathos.env_capture")
_plugin_timeout_s = float(os.environ.get("BTH_PROBE_PLUGIN_TIMEOUT_S", "10"))
_probe_mode = os.environ.get("BTH_PROBE_MODE", "all")
_raw_packages = os.environ.get("BTH_PROBE_PACKAGES", "")
_path0 = os.environ.get("BTH_PROBE_PATH0")
if _path0 and not getattr(sys.flags, "safe_path", False) and sys.path and sys.path[0] == "":
    sys.path[0] = _path0

_state: dict[str, Any] = {"python": {}, "packages": {}, "plugins": {}, "running": None}
_VALID_STATUS = ("captured", "absent", "not_applicable")


class _PluginTimeout(BaseException):
    """Raised by the per-plugin alarm. A BaseException, so a plugin's own ``except`` clauses
    cannot swallow the bound."""


def _write_json(payload: dict[str, Any]) -> None:
    tmp = _out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True, default=str)
    os.replace(tmp, _out_path)


def _write():
    """Best effort: a write failure must not end the probe (the parent sees no ``done``)."""
    with contextlib.suppress(Exception):
        _write_json(_state)


def _normalise(name):
    return name.lower().replace("_", "-").replace(".", "-")


def _python_facts():
    flags = {}
    for name in (
        "optimize",
        "dont_write_bytecode",
        "no_user_site",
        "no_site",
        "ignore_environment",
        "isolated",
        "safe_path",
        "utf8_mode",
        "hash_randomization",
        "dev_mode",
    ):
        if hasattr(sys.flags, name):
            flags[name] = int(getattr(sys.flags, name))
    venv = sys.prefix if sys.prefix != sys.base_prefix else None
    return {
        "executable": sys.executable,
        "version": ".".join(str(p) for p in sys.version_info[:3]),
        "implementation": platform.python_implementation(),
        "flags": flags,
        "prefix": sys.prefix,
        "base_prefix": sys.base_prefix,
        "venv": venv,
        "import_path": [str(p) for p in sys.path],
    }


def _packages():
    """Installed distributions. One broken dist-info is skipped and counted, never fatal."""
    found = {}
    skipped = 0
    for dist in importlib.metadata.distributions():
        try:
            name = dist.metadata["Name"]
            version = dist.version
        except Exception:  # noqa: BLE001 - a malformed dist-info must not end the scan
            skipped += 1
            continue
        if name:
            found.setdefault(_normalise(name), version)
    _state["packages_skipped"] = skipped
    return dict(sorted(found.items()))


def _checked_plugin_result(value):
    """Shape check of one plugin result: dict[str, {"status": str, "value": JSON}].

    Non-string keys, non-dict entries, unknown status words and non-JSON values are rejected
    for THIS plugin only. The secret scan happens in the parent, which owns the patterns.
    """
    bad = {"status": "failed:plugin_bad_shape"}
    if not isinstance(value, dict):
        return {"status": "failed:plugin_bad_return"}
    fields = {}
    for key, entry in value.items():
        if not isinstance(key, str) or not isinstance(entry, dict) or "value" not in entry:
            return bad
        status = entry.get("status")
        if not isinstance(status, str) or not (
            status in _VALID_STATUS or status.startswith("failed:")
        ):
            return bad
        try:
            json.dumps(entry["value"])
        except (TypeError, ValueError):
            return bad
        fields[key] = {"status": status, "value": entry["value"]}
    return {"status": "captured", "fields": fields}


def _on_alarm(_signum: int, _frame: Any) -> None:
    raise _PluginTimeout()


def _disarm() -> None:
    """Cancel the per-plugin timer. Never raises: it runs in ``finally`` blocks."""
    with contextlib.suppress(Exception):
        signal.setitimer(signal.ITIMER_REAL, 0)


def _run_plugins():
    from importlib.metadata import entry_points

    try:
        eps = sorted(entry_points(group=_plugin_group), key=lambda e: e.name)
    except Exception as exc:  # noqa: BLE001 - discovery failure is recorded, never raised
        _state["plugins"]["<discovery>"] = {"status": f"failed:{type(exc).__name__}"}
        return
    alarm_ok = True
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
    except (ValueError, OSError, AttributeError):  # not the main thread / no SIGALRM
        alarm_ok = False
    for ep in eps:
        _state["running"] = ep.name
        _write()
        if alarm_ok:
            # Re-install our handler before each plugin: a previous plugin may have replaced it.
            with contextlib.suppress(Exception):
                signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, _plugin_timeout_s)
        try:
            result = _checked_plugin_result(ep.load()())
        except _PluginTimeout:
            result = {"status": "failed:timeout"}
        except SystemExit as exc:
            # A plugin that calls sys.exit must not end the probe and silently drop later plugins.
            result = {"status": f"failed:plugin_exited:{exc.code!r}"}
        except BaseException as exc:  # noqa: BLE001 - a plugin may raise anything
            result = {"status": f"failed:plugin_raised:{type(exc).__name__}"}
        finally:
            if alarm_ok:
                _disarm()
        _state["plugins"][ep.name] = result
        _state["running"] = None
        _write()


def _top_level_modules(dist):
    try:
        text = dist.read_text("top_level.txt")
    except Exception:  # noqa: BLE001
        text = None
    if text:
        return [line.strip() for line in text.splitlines() if line.strip()]
    names = []
    for f in dist.files or []:
        parts = f.parts
        if (
            not parts
            or parts[0].endswith((".dist-info", ".data"))
            or parts[0] in ("..", "__pycache__")
        ):
            continue
        name = parts[0][:-3] if len(parts) == 1 and parts[0].endswith(".py") else parts[0]
        if len(parts) == 1 and not parts[0].endswith(".py"):
            continue
        if name.isidentifier() and name not in names:
            names.append(name)
    return names


def _probe_tracked_package(entry):
    dist_name, _, module = entry.partition(":")
    out: dict[str, Any] = {"dist": dist_name}
    try:
        dist = importlib.metadata.distribution(dist_name)
    except importlib.metadata.PackageNotFoundError:
        dist = None
    norm = dist_name.replace("-", "_").replace(".", "_").lower()
    if not module:
        candidates = _top_level_modules(dist) if dist is not None else []
        public = [c for c in candidates if not c.startswith("_")]  # pyyaml: yaml, not _yaml
        module = norm if norm in candidates or not candidates else (public or candidates)[0]
    out["module"] = module
    try:
        spec = importlib.util.find_spec(module)
    except Exception as e:  # noqa: BLE001
        spec = None
        out["find_spec_error"] = f"{type(e).__name__}: {e}"
    locations = []
    if spec is not None:
        if spec.origin and spec.origin not in ("namespace", "built-in", "frozen"):
            locations = [spec.origin]
        elif spec.submodule_search_locations:
            locations = list(spec.submodule_search_locations)  # every namespace portion
    origin = locations[0] if locations else None
    out["module_path"] = str(Path(origin).resolve()) if origin else None
    if dist is None:
        out["installed"] = False
        return out
    out["installed"] = True
    out["version"] = dist.version
    try:
        out["direct_url"] = json.loads(dist.read_text("direct_url.json") or "null")
    except Exception:  # noqa: BLE001
        out["direct_url"] = None
    try:
        wheel = dist.read_text("WHEEL") or ""
    except Exception:  # noqa: BLE001
        wheel = ""
    out["wheel_tags"] = [
        ln.split(":", 1)[1].strip() for ln in wheel.splitlines() if ln.startswith("Tag:")
    ]
    try:
        out["record"] = dist.read_text("RECORD")
    except Exception:  # noqa: BLE001
        out["record"] = None
    # None (unknown) when the dist lists no files at all (egg-info, distro packages):
    # absence from an empty RECORD is not evidence of shadowing.
    in_record = None
    files = dist.files or []
    if locations and files:
        installed = set()
        for f in files:
            try:
                installed.add(Path(str(dist.locate_file(f))).resolve())
            except Exception:  # noqa: BLE001
                continue
        in_record = False
        for loc in locations:
            target = Path(loc).resolve()
            if target in installed or any(target in p.parents for p in installed):
                in_record = True
                break
    out["module_in_record"] = in_record
    return out


def _safe_probe_tracked_package(entry):
    try:
        return _probe_tracked_package(entry)
    except Exception as e:  # noqa: BLE001
        return {"dist": entry.partition(":")[0], "probe_error": f"{type(e).__name__}: {e}"}


def _tracked_packages(entries):
    return [_safe_probe_tracked_package(e) for e in entries]


def _has_git_ancestor(directory: Path) -> bool:
    return any((candidate / ".git").exists() for candidate in (directory, *directory.parents))


def _run_git(cwd: Path, args: list[str], timeout_s: float = 2.0) -> tuple[int, str] | None:
    if not cwd.exists() or not _has_git_ancestor(cwd):
        return None
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        proc = subprocess.Popen(
            ["git", "-c", "core.useReplaceRefs=false", *args],
            cwd=str(cwd),
            env=scrubbed,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        out, _err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(OSError):
            proc.communicate()
        return None
    except OSError:
        return None
    return proc.returncode, out.decode("utf-8", errors="replace")


def _resolve_git_commit(cwd: Path) -> str | None:
    res = _run_git(cwd, ["rev-parse", "HEAD"])
    if res is None or res[0] != 0:
        return None
    sha = res[1].strip().lower()
    return sha or None


def _resolve_git_toplevel(cwd: Path) -> str | None:
    res = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if res is None or res[0] != 0:
        return None
    raw = res[1].strip()
    if not raw:
        return None
    try:
        return str(Path(raw).resolve())
    except OSError:
        return raw


def _resolve_git_dirty(cwd: Path) -> bool | None:
    res = _run_git(cwd, ["status", "--porcelain"])
    if res is None or res[0] != 0:
        return None
    return bool(res[1].strip())


_MAX_PACKAGE_FILES = 4000
_MAX_UNTRACKED_NAMED = 20


def _git_files(root: str, rel: str, others: bool) -> list[str]:
    """Tracked, or untracked including ignored, paths under *rel*. Raises when git cannot say."""
    mode = "--others" if others else "--cached"
    res = _run_git(Path(root), ["ls-files", "-z", mode, "--", rel], timeout_s=10.0)
    if res is None or res[0] != 0:
        raise RuntimeError("git could not list the package files")
    return [name for name in res[1].split("\0") if name]


# A compiled library, which ``ctypes`` can open without it ever appearing in ``sys.modules``.
_NATIVE_LIBRARY = re.compile(r"\.(so(\.\d+)*|pyd|dylib|dll)$", re.IGNORECASE)


def _importable(rel: str) -> bool:
    """Whether Python could import the file at *rel*; caches under ``__pycache__`` do not count."""
    if "__pycache__" in rel.split("/"):
        return False
    return rel.endswith((".py", ".pyc", *importlib.machinery.EXTENSION_SUFFIXES))


def _module_name(top: str, parts: tuple[str, ...]) -> str:
    names = [top, *parts[:-1]]
    stem = parts[-1].split(".")[0]
    if stem != "__init__":
        names.append(stem)
    return ".".join(names)


def _scan_location(top: str, path: Path, root: str, out: dict[str, Any]) -> None:
    """Add the tracked modules under *path* and name the importable files git does not track."""
    rel = path.relative_to(root).as_posix()
    base = path if path.is_dir() else path.parent
    tracked = _git_files(root, rel, others=False)
    untracked = _git_files(root, rel, others=True)
    if len(tracked) + len(untracked) > _MAX_PACKAGE_FILES:
        raise RuntimeError("the package holds too many files to check")
    for name in untracked:
        # A directory entry is a nested repository, whose files this repository does not track.
        if _NATIVE_LIBRARY.search(name):
            out["native"].append(name)
        if name.endswith("/") or _importable(name) or _NATIVE_LIBRARY.search(name):
            out["untracked"].append(name)
    for name in tracked:
        file = Path(root) / name
        if file.is_dir():
            # A submodule or a linked directory: its content is not part of this commit.
            out["untracked"].append(name)
            continue
        if not _importable(name) or not file.is_file():
            continue
        if not file.resolve().is_relative_to(root):
            if _NATIVE_LIBRARY.search(name):
                out["native"].append(name)
            out["untracked"].append(name)
            continue
        parts = (file.name,) if base == file.parent else file.relative_to(base).parts
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        out["modules"][_module_name(top, parts) if path.is_dir() else top] = digest


def _checkout_import(dist: Any, name: str, root: str | None) -> dict[str, Any]:
    """What ``import`` of this distribution would load, checked against its checkout.

    An installed editable package is not proof that the script imports it, and a path inside the
    checkout is not proof that the file is part of the commit: it can sit in a nested worktree, in
    an ignored build folder or be an ignored compiled extension. ``ok`` is true only when every
    top-level module resolves to the checkout's own tracked files. ``modules`` holds their sha256,
    so a later comparison with what the run loaded also sees path changes the script made itself.
    """
    out: dict[str, Any] = {"ok": False, "reason": None, "tops": [], "modules": {}, "untracked": [], "native": []}
    if root is None:
        out["reason"] = "the package is not in a git checkout"
        return out
    top_root = str(Path(root).resolve())
    candidates = [*_top_level_modules(dist), _normalise(name).replace("-", "_")]
    try:
        for module in dict.fromkeys(candidates):
            if not module.isidentifier() or module.startswith("_"):
                continue
            spec = importlib.util.find_spec(module)
            if spec is None:
                continue
            out["tops"].append(module)
            locations = list(spec.submodule_search_locations or []) or [spec.origin]
            origin = spec.origin
            for location in locations:
                path = Path(location).resolve()
                folder = path if path.is_dir() else path.parent
                if (
                    not path.is_relative_to(top_root)
                    or "site-packages" in path.parts[len(Path(top_root).parts) :]
                    or _resolve_git_toplevel(folder) != top_root
                ):
                    out["reason"] = (
                        f"module {module} is not imported from this checkout's own files"
                    )
                    return out
                _scan_location(module, path, top_root, out)
            if origin and origin != "namespace" and os.path.isfile(origin):
                shown = Path(origin).resolve()
                rel = shown.relative_to(top_root).as_posix()
                if not _git_files(top_root, rel, others=False):
                    out["reason"] = (
                        f"module {module} is imported from {rel}, which git does not track"
                    )
                    return out
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is not confirmed
        out["reason"] = f"the check failed: {type(exc).__name__}: {exc}"[:200]
        return out
    if not out["tops"]:
        out["reason"] = "no module of the package was found by name"
        return out
    out["untracked"] = sorted(out["untracked"])[:_MAX_UNTRACKED_NAMED]
    out["native"] = sorted(out["native"])[:_MAX_UNTRACKED_NAMED]
    out["ok"] = True
    return out


def _editable_packages() -> list[dict[str, Any]]:
    """Inspect editable distributions (PEP 610 direct_url.json) and their git root/commit/dirty state."""
    found: list[dict[str, Any]] = []
    for dist in importlib.metadata.distributions():
        try:
            name = dist.metadata["Name"]
            version = dist.version
            raw_direct = dist.read_text("direct_url.json")
        except Exception:  # noqa: BLE001
            continue
        if not name or not raw_direct:
            continue
        try:
            direct_url = json.loads(raw_direct)
        except (ValueError, TypeError):
            continue
        if not (
            isinstance(direct_url, dict)
            and isinstance(direct_url.get("dir_info"), dict)
            and direct_url["dir_info"].get("editable") is True
            and isinstance(direct_url.get("url"), str)
            and direct_url["url"].startswith("file://")
        ):
            continue
        parsed_url = urllib.parse.urlparse(direct_url["url"])
        raw_path = Path(urllib.parse.unquote(parsed_url.path))
        try:
            editable_path = raw_path.resolve()
        except OSError:
            editable_path = raw_path
        git_root = _resolve_git_toplevel(editable_path)
        if git_root is not None:
            git_dir = Path(git_root)
            commit = _resolve_git_commit(git_dir)
            dirty = _resolve_git_dirty(git_dir)
        else:
            commit = None
            dirty = None
        found.append(
            {
                "package": _normalise(name),
                "version": version,
                "path": str(editable_path),
                "git_root": git_root,
                "commit": commit,
                "dirty": dirty,
                "checkout_import": _checkout_import(dist, name, git_root),
            }
        )
    found.sort(key=lambda item: (str(item["package"]), str(item["path"])))
    return found


def _bathos_dist_facts() -> dict[str, Any]:
    """Inspect bathos presence and provenance in child interpreter without importing bathos."""
    try:
        spec = importlib.util.find_spec("bathos")
    except Exception:  # noqa: BLE001
        spec = None
    locations: list[str] = []
    if spec is not None:
        if spec.origin and spec.origin not in ("namespace", "built-in", "frozen"):
            locations = [spec.origin]
        elif spec.submodule_search_locations:
            locations = list(spec.submodule_search_locations)
    origin = locations[0] if locations else None
    module_path = str(Path(origin).resolve()) if origin else None

    try:
        dist = importlib.metadata.distribution("bathos")
    except importlib.metadata.PackageNotFoundError:
        dist = None
    except Exception:  # noqa: BLE001
        dist = None

    dist_installed = dist is not None
    installed = bool(dist_installed or spec is not None)
    version: str | None = None
    direct_url: Any = None
    module_in_record: bool | None = None

    if dist is not None:
        with contextlib.suppress(Exception):
            version = dist.version
        try:
            direct_url = json.loads(dist.read_text("direct_url.json") or "null")
        except Exception:  # noqa: BLE001
            direct_url = None
        files = dist.files or []
        if locations and files:
            installed_files = set()
            for f in files:
                try:
                    installed_files.add(Path(str(dist.locate_file(f))).resolve())
                except Exception:  # noqa: BLE001
                    continue
            module_in_record = False
            for loc in locations:
                target = Path(loc).resolve()
                if target in installed_files or any(target in p.parents for p in installed_files):
                    module_in_record = True
                    break
    elif locations:
        module_in_record = False

    editable_git_commit: str | None = None
    if module_path:
        mod_parent = Path(module_path).parent
        if _has_git_ancestor(mod_parent):
            editable_git_commit = _resolve_git_commit(mod_parent)
    if (
        editable_git_commit is None
        and isinstance(direct_url, dict)
        and isinstance(direct_url.get("dir_info"), dict)
        and direct_url["dir_info"].get("editable")
        and isinstance(direct_url.get("url"), str)
        and direct_url["url"].startswith("file://")
    ):
        parsed_url = urllib.parse.urlparse(direct_url["url"])
        direct_path = Path(urllib.parse.unquote(parsed_url.path))
        if _has_git_ancestor(direct_path):
            editable_git_commit = _resolve_git_commit(direct_path)

    return {
        "status": "captured",
        "installed": installed,
        "dist_installed": dist_installed,
        "version": version,
        "direct_url": direct_url,
        "module_path": module_path,
        "module_in_record": module_in_record,
        "editable_git_commit": editable_git_commit,
    }


def _safe_bathos_dist_facts() -> dict[str, Any]:
    try:
        return _bathos_dist_facts()
    except Exception as exc:  # noqa: BLE001
        return {"status": f"failed:{type(exc).__name__}"}


def main():
    if _probe_mode == "packages_only":
        entries = json.loads(_raw_packages) if _raw_packages else []
        _write_json({"python": sys.executable, "packages": _tracked_packages(entries)})
        return
    try:
        _state["python"] = _python_facts()
        _write()
        _state["bathos"] = _safe_bathos_dist_facts()
        _write()
        _state["packages"] = _packages()
        # Set only after the whole scan: a probe killed or failing mid-scan must not look like a
        # finished scan that found no packages.
        _state["packages_done"] = True
        _write()
        _state["editable_packages"] = _editable_packages()
        _state["editable_packages_done"] = True
        _write()
        if _raw_packages:
            entries = json.loads(_raw_packages)
            if entries:
                _state["dependency_provenance"] = _tracked_packages(entries)
                _state["dependency_provenance_done"] = True
                _write()
        _run_plugins()
        _state["done"] = True
    except _PluginTimeout:
        # The alarm fired outside a plugin call (or inside a plugin's finally). The plugin that
        # was running is the one that ran past the bound; later plugins are not run.
        running = _state.get("running")
        if running:
            _state["plugins"][running] = {"status": "failed:timeout"}
            _state["running"] = None
        _state["error"] = "_PluginTimeout"
    except BaseException as exc:  # noqa: BLE001 - record, do not lose what was gathered
        _state["error"] = f"{type(exc).__name__}"
    finally:
        _disarm()
    _write()


main()
