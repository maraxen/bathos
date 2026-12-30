"""Where code comes from, and which code ran and which files were read during a counted call.

``source_origin`` says which repository commit or installed package a source file belongs to.
``CodeWatch`` lists the origins of the Python functions that ran inside a call, ``FileWatch`` the
data files it read. All are measured when the call is made and stored with it, so a grade never
looks at the recorded paths again.

Standard library only. Nothing here raises into the caller: what cannot be told is recorded as such.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.metadata
import inspect
import os
import posixpath
import re
import stat
import subprocess
import sys
import sysconfig
import threading
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from types import CodeType, FunctionType, TracebackType
from typing import Any
from urllib.parse import unquote, urlsplit

from bathos.parity.pathdisplay import REDACTED, path_for_record

CODE_RUN_SCHEMA = "bathos.code_run/1"
_PACKAGE_DIRS = ("site-packages", "dist-packages")
_GIT_TIMEOUT_S = 10.0
#: Functions named per origin. More than this is recorded as ``truncated``.
MAX_FUNCTIONS = 40
_MAX_UNWRAP_STEPS = 64


def normalised_repo(url: Any) -> str | None:
    """``host/path`` of a repository URL without credentials, or ``file:/path`` of a local one.

    None for what names no fixed place, such as a relative path.
    """
    if not isinstance(url, str):
        return None
    text = url.strip().removeprefix("git+")
    if text.startswith("/"):
        return _local_repo(text)
    if "://" in text:
        try:
            parts = urlsplit(text)
            host, path = parts.hostname or "", parts.path
        except ValueError:
            return None
        if parts.scheme == "file" and host in ("", "localhost"):
            return _local_repo(unquote(path))
        if parts.scheme not in ("http", "https", "ssh", "git"):
            return None
    else:  # scp style, [user@]host:path; one letter before the colon is a Windows drive
        scp = re.fullmatch(r"(?:[^@/:\s]+@)?([^@/:\s]{2,}):(\S+)", text)
        if not scp:
            return None
        host, path = scp[1], scp[2]
    path = path.strip("/").removesuffix(".git").strip("/")
    return f"{host.lower()}/{path.lower()}" if host and path else None


def _local_repo(path: str) -> str | None:
    path = posixpath.normpath("/" + path.lstrip("/")).removesuffix("/.git").removesuffix(".git")
    return f"file:{path}" if path.strip("/") else None


def repo_sha256(url: Any) -> str | None:
    """The digest a repository URL is stored and compared by, so a record holds no private URL."""
    norm = normalised_repo(url)
    return hashlib.sha256(norm.encode()).hexdigest() if norm else None


def normalised_dist(name: Any) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "").strip()).lower()


def _git(root: str, *args: str) -> str | None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "surrogateescape") if proc.returncode == 0 else None


@functools.lru_cache(maxsize=4096)
def _repo_root(directory: str) -> str | None:
    for candidate in (directory, *(str(p) for p in Path(directory).parents)):
        if os.path.exists(os.path.join(candidate, ".git")):
            return candidate
    return None


def _git_state(root: str) -> tuple[int, ...]:
    """Changes when a commit is made or files are added, so a cached answer is not used after that."""
    git_dir = Path(root, ".git")
    try:
        if git_dir.is_file():
            git_dir = Path(root, git_dir.read_text().partition("gitdir:")[2].strip())
    except (OSError, UnicodeDecodeError):
        return ()
    out = []
    for name in ("HEAD", "logs/HEAD", "index"):
        try:
            out.append((git_dir / name).stat().st_mtime_ns)
        except OSError:
            out.append(0)
    return tuple(out)


@functools.lru_cache(maxsize=256)
def _repository(root: str, _state: tuple[int, ...]) -> tuple[str, str | None, frozenset[str]] | None:
    """``(commit, remote digest, tracked files)`` of the repository at *root*."""
    commit = (_git(root, "rev-parse", "HEAD") or "").strip()
    tracked = _git(root, "ls-files", "-z")
    if not re.fullmatch(r"[0-9a-f]{40,64}", commit) or tracked is None:
        return None
    remote = repo_sha256((_git(root, "config", "--get", "remote.origin.url") or "").strip())
    return commit, remote, frozenset(tracked.split("\0"))


def _changed_files(root: str, paths: Collection[str]) -> set[str]:
    """Those of *paths* whose content is not that of the commit at HEAD."""
    stats = []
    for path in sorted(paths):
        try:
            info = os.stat(os.path.join(root, path))
        except OSError:
            continue
        stats.append((path, info.st_mtime_ns, info.st_size))
    return set(_differing(root, _git_state(root), tuple(stats)))


@functools.lru_cache(maxsize=1024)
def _differing(
    root: str, _state: tuple[int, ...], files: tuple[tuple[str, int, int], ...]
) -> frozenset[str]:
    out = _git(
        root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--relative", "-z", "HEAD"
    )
    return frozenset(path for path, *_ in files) & frozenset((out or "").split("\0"))


@functools.lru_cache(maxsize=1024)
def _packages_holding(site_dir: str, top: str) -> tuple[tuple[dict[str, Any], str], ...]:
    """The installed packages of *site_dir* with files under *top*, each with its file list."""
    found: list[tuple[dict[str, Any], str]] = []
    for dist in importlib.metadata.distributions(path=[site_dir]):
        record = "\n" + (dist.read_text("RECORD") or "")
        if f"\n{top}/" not in record and f"\n{top}," not in record:
            continue
        meta = dist.metadata
        info: dict[str, Any] = {
            "kind": "package",
            "name": str(meta["Name"] or ""),
            "version": str(dist.version),
        }
        direct = dist.read_text("direct_url.json")
        installed_from = re.search(r'"url"\s*:\s*"([^"]+)"', direct or "")
        commit = re.search(r'"commit_id"\s*:\s*"([0-9a-f]{40,64})"', direct or "")
        if commit:
            info["commit"] = commit[1]
        urls = [meta.get("Home-page"), *(meta.get_all("Project-URL") or ())]
        digests = {
            repo_sha256("/".join(str(u).rpartition(",")[2].strip().split("/")[:5])) for u in urls if u
        }
        digests.add(repo_sha256(installed_from[1]) if installed_from else None)
        if known := sorted(d for d in digests if d):
            info["repo_sha256s"] = known
        found.append((info, record))
    return tuple(found)


@functools.lru_cache(maxsize=1)
def _stdlib_dirs() -> tuple[str, ...]:
    # In a virtual environment "platstdlib" is the environment's own folder, so ask for the base's.
    base = {"base": sys.base_prefix, "platbase": sys.base_exec_prefix}
    base["installed_base"], base["installed_platbase"] = base["base"], base["platbase"]
    paths = sysconfig.get_paths(vars=base)
    return tuple({os.path.realpath(paths[k]) for k in ("stdlib", "platstdlib") if paths.get(k)})


def _in_stdlib(real: str) -> bool:
    return any(real.startswith(d + os.sep) for d in _stdlib_dirs()) and not (
        set(_PACKAGE_DIRS) & set(real.split(os.sep))
    )


def source_origin(file: str) -> dict[str, Any]:
    """The repository commit or installed package that *file* belongs to. Never raises.

    ``kind`` is ``repository``, ``package``, ``stdlib`` (import hooks count as it) or, when none of them, ``unknown``.
    An installed package is looked for first: an environment inside a project is not the project.
    """
    try:
        real = os.path.realpath(file)
        parts = real.split(os.sep)
        for index in range(len(parts) - 1, -1, -1):
            if parts[index] in _PACKAGE_DIRS:
                if parts[-1] == "_virtualenv.py" or parts[-1].startswith("__editable__"):
                    return {"kind": "stdlib"}  # import hooks an environment tool put there
                site, rel = os.sep.join(parts[: index + 1]), "/".join(parts[index + 1 :])
                holding = _packages_holding(site, rel.partition("/")[0])
                exact = [info for info, record in holding if f"\n{rel}," in record]
                if len(exact) == 1 or len(holding) == 1:
                    found = exact[0] if len(exact) == 1 else holding[0][0]
                    return {**found, "path": rel}
                return {"kind": "unknown"}
        if _in_stdlib(real):
            return {"kind": "stdlib"}
        root = _repo_root(os.path.dirname(real))
        repo = _repository(root, _git_state(root)) if root else None
        if root is None or repo is None:
            return {"kind": "unknown"}
        commit, remote, tracked = repo
        rel = os.path.relpath(real, root).replace(os.sep, "/")
        if rel not in tracked:
            return {"kind": "unknown"}
        out: dict[str, Any] = {"kind": "repository", "commit": commit}
        if path_for_record(real) != REDACTED:
            out["path"] = rel
        if remote:
            out["remote_sha256"] = remote
        if folder := repo_sha256(root):  # a declaration may name the checkout by its path
            out["checkout_sha256"] = folder
        return out
    except Exception:  # noqa: BLE001 - recording never fails the wrapped call
        return {"kind": "unknown"}


def _unwrapped(obj: Any) -> Any:
    """*obj* without its wrappers. Reads attributes statically: *obj* is not ours to run code of."""
    for _ in range(_MAX_UNWRAP_STEPS):
        if isinstance(obj, functools.partial):
            obj = obj.func
        elif inspect.ismethod(obj):
            obj = obj.__func__
        else:
            inner = inspect.getattr_static(obj, "__wrapped__", None)
            if inner is None:
                break
            obj = inner
    return obj


def _compiled_files(func: Any) -> tuple[str, str] | None:
    """``(source, built file)`` of a compiled function that has a ``__code__``, such as Cython's.

    None for any other function, and "" for what is not known. The ``co_filename`` is the source name
    given when it was built. That is nearly always relative and says nothing about the current
    directory, so the function's module is asked, and the source is looked for from its folder
    upwards. In a repository it counts when git tracks it, in a package when the package ships it.
    """
    code = getattr(func, "__code__", None)
    if type(func) is FunctionType or not isinstance(code, CodeType):
        return None
    names = getattr(func, "__globals__", None)
    file = names.get("__file__") if isinstance(names, dict) else None
    if not isinstance(file, str):
        module = sys.modules.get(str(getattr(func, "__module__", "")))
        file = getattr(module, "__file__", None)
    named = code.co_filename
    if not isinstance(file, str):
        return (named if os.path.isabs(named) else "", "")
    origin = _cached_origin(file)
    if origin["kind"] == "stdlib":
        return "", file
    of = ("package", origin.get("name")) if origin["kind"] == "package" else ("repository", None)
    folder = os.path.dirname(os.path.realpath(file))
    root = _repo_root(folder)
    for place in (folder, *map(str, Path(folder).parents)):
        source = os.path.join(place, named)
        if os.path.isfile(source):
            found = _cached_origin(source)
            if (found["kind"], found.get("name")) == of:
                return source, file
        if os.path.basename(place) in _PACKAGE_DIRS if of[0] == "package" else place == root:
            break
    return "", file


def compiled_file(func: Any) -> str | None:
    """The file that names a compiled function: its source if that is known, else the built file.

    None for a function that is not compiled, "" when nothing tells.
    """
    files = _compiled_files(func)
    return None if files is None else files[0] or files[1]


_THREAD_STARTS = {
    ("threading.py", "Thread.start"),
    ("thread.py", "ThreadPoolExecutor.submit"),
}
_PROCESS_STARTS = {
    ("subprocess.py", "Popen.__init__"),
    ("process.py", "ProcessPoolExecutor.submit"),
    ("process.py", "BaseProcess.start"),
}
_PROCESS_BUILTINS = {"fork", "forkpty", "posix_spawn", "posix_spawnp", "system"}


#: Files hashed per call. More than this is recorded as ``files_truncated``.
MAX_CODE_FILES = 2000


def _without_file(code: CodeType) -> bool:
    """Whether *code* was compiled from text and not from a file, by something other than Python's
    own import system, ``dataclasses``, ``namedtuple`` or ``attrs``."""
    if not code.co_filename.startswith("<") or code.co_filename.startswith(("<frozen ", "<attrs ")):
        return False
    inner = [c for c in code.co_consts if isinstance(c, CodeType)] if code.co_name == "<module>" else []
    return not any(
        c.co_qualname.startswith("__create_fn__")
        or (c.co_name == "<lambda>" and c.co_varnames[:1] == ("_cls",))
        for c in (code, *inner)
    )


class CodeWatch:
    """Record which Python functions run in this thread while the ``with`` block is open.

    Uses ``sys.monitoring``. Each function and each call site is seen once, so the cost does not grow
    with the number of repetitions. A call to a compiled function counts by the function it wraps or
    the module it is from; what compiled code calls by itself is not seen.
    """

    def __init__(self, *, changes: bool = False) -> None:
        self._changes = changes  # also list the files that differ from their commit
        self._tool: int | None = None
        self._problem: str | None = None
        self._codes: dict[int, CodeType] = {}
        self._called: dict[int, Any] = {}

    def __enter__(self) -> CodeWatch:
        mon = sys.monitoring
        thread = threading.get_ident()

        def started(code: CodeType, _offset: int) -> Any:
            if threading.get_ident() != thread:
                return None
            self._codes[id(code)] = code
            return mon.DISABLE

        def called(_code: CodeType, _offset: int, func: Any, _arg0: Any) -> Any:
            if threading.get_ident() != thread:
                return None
            if type(func) is not FunctionType:
                self._called[id(func)] = func
            return mon.DISABLE

        try:
            for tool in (4, 3):
                if mon.get_tool(tool) is None:
                    mon.use_tool_id(tool, "bathos.code_run")
                    self._tool = tool
                    break
            if self._tool is None:
                self._problem = "no free sys.monitoring tool id"
                return self
            events = mon.events
            mon.register_callback(self._tool, events.PY_START, started)
            mon.register_callback(self._tool, events.CALL, called)
            mon.set_events(self._tool, events.PY_START | events.CALL)
            mon.restart_events()
        except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
            self._problem = type(exc).__name__
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        if self._tool is None:
            return
        try:
            mon = sys.monitoring
            mon.set_events(self._tool, 0)
            for event in (mon.events.PY_START, mon.events.CALL):
                mon.register_callback(self._tool, event, None)
            mon.free_tool_id(self._tool)
        except Exception as exc:  # noqa: BLE001
            self._problem = type(exc).__name__

    def result(self, *, deferred: bool = False) -> dict[str, Any]:
        """What ran, by origin. ``partial`` when some of it could not be seen or placed."""
        try:
            return self._result(deferred)
        except Exception as exc:  # noqa: BLE001
            return {
                "schema": CODE_RUN_SCHEMA,
                "status": "not_measured",
                "reason": type(exc).__name__,
            }
        finally:
            self._codes, self._called = {}, {}

    def _result(self, deferred: bool) -> dict[str, Any]:
        if self._problem is not None:
            return {
                "schema": CODE_RUN_SCHEMA,
                "status": "not_measured",
                "reason": self._problem,
            }
        limits: dict[str, None] = {}
        if deferred:
            limits["it returned a generator or coroutine, whose work comes later"] = None
        own_files = {os.path.realpath(__file__), os.path.realpath(_COMPARED_CALL_FILE)}
        module_of = {
            f: name
            for name, mod in list(sys.modules.items())
            if isinstance(f := getattr(mod, "__file__", None), str) and name != "__mp_main__"
        }
        # What an environment put on the import path, such as setuptools' distutils finder, runs at
        # any import inside the call and says nothing about the port.
        finders = [f if isinstance(f, type) else type(f) for f in sys.meta_path]
        import_hooks = {
            (getattr(sys.modules.get(f.__module__), "__file__", None), f.__qualname__) for f in finders
        }
        seen: dict[tuple[str, str], None] = {}  # (file, dotted name)
        no_file: dict[str, None] = {}
        built: dict[str, str] = {}  # the file named for compiled code: its built file, or ""
        for code in self._codes.values():
            base = os.path.basename(code.co_filename)
            if (base, code.co_qualname) in _THREAD_STARTS:
                limits["it used other threads"] = None
            elif (base, code.co_qualname) in _PROCESS_STARTS:
                limits["it started another process"] = None
            if _without_file(code):
                no_file[code.co_qualname] = None
            # A module or class body has no CO_OPTIMIZED flag: importing is not running.
            if (code.co_filename, code.co_qualname.partition(".")[0]) in import_hooks:
                continue
            if code.co_flags & inspect.CO_OPTIMIZED and not code.co_filename.startswith("<"):
                module = module_of.get(code.co_filename, Path(code.co_filename).stem)
                seen[(code.co_filename, f"{module}.{code.co_qualname}")] = None
        for func in self._called.values():
            if getattr(func, "__module__", None) == "posix" and (
                getattr(func, "__name__", "") in _PROCESS_BUILTINS
            ):
                limits["it started another process"] = None
            if getattr(func, "__module__", None) == "_thread" and "start_" in str(
                getattr(func, "__name__", "")
            ):
                limits["it used other threads"] = None
            inner = _unwrapped(func)
            code = getattr(inner, "__code__", None)
            owner = inner
            if (files := _compiled_files(inner)) is not None:
                compiled = files[0] or files[1]
                built[compiled] = files[1] if files[0] else ""
                module = getattr(inner, "__module__", None) or "<unknown>"
                name = f"{module}.{getattr(inner, '__qualname__', type(inner).__name__)}"
                seen[(compiled, name)] = None
                continue
            if isinstance(code, CodeType):
                hook = (code.co_filename, code.co_qualname.partition(".")[0]) in import_hooks
                if not hook and not code.co_filename.startswith("<"):
                    module = module_of.get(code.co_filename, Path(code.co_filename).stem)
                    seen[(code.co_filename, f"{module}.{code.co_qualname}")] = None
                continue
            if not isinstance(inspect.getattr_static(owner, "__module__", None), str):
                bound = getattr(owner, "__self__", None)
                owner = type(owner if bound is None else bound)
            module = getattr(owner, "__module__", None)
            file = getattr(sys.modules.get(str(module)), "__file__", None)
            if isinstance(file, str):
                seen[(file, f"{module}.{getattr(inner, '__name__', type(inner).__name__)}")] = None

        sources: dict[tuple[Any, ...], dict[str, Any]] = {}
        of_repo: dict[tuple[tuple[Any, ...], str], set[str]] = {}
        hashed: set[str] = set()
        truncated = False
        for file, name in seen:
            if os.path.realpath(file) in own_files:
                continue
            origin = _cached_origin(file) if file else {"kind": "unknown"}
            if origin["kind"] == "stdlib":
                continue
            unknown = origin["kind"] == "unknown"
            if unknown:
                limits[f"it ran {name}, from no repository or installed package"] = None
            key = tuple(str(origin.get(k)) for k in ("kind", "name", "version", "commit", "remote_sha256"))
            path = origin.get("path")
            item = sources.setdefault(
                key, {**{k: v for k, v in origin.items() if k != "path"}, "functions": []}
            )
            if file not in hashed and len(hashed) >= MAX_CODE_FILES:
                truncated = True
            elif file not in hashed:
                hashed.add(file)
                try:
                    digest = _file_sha256(file)
                    item.setdefault("files", {})[digest] = path or path_for_record(file)
                    if file in built:
                        other = [_file_sha256(built[file])] if built[file] else []
                        item.setdefault("compiled", {})[digest] = other
                except OSError:
                    if origin["kind"] == "repository":
                        limits[f"the file of {name} could not be read"] = None
                if self._changes and path and origin["kind"] == "repository":
                    root = _repo_root(os.path.dirname(os.path.realpath(file)))
                    of_repo.setdefault((key, str(root)), set()).add(path)
            if unknown:
                continue
            cap = MAX_FUNCTIONS if origin["kind"] == "repository" else 3
            if len(item["functions"]) >= cap:
                item["truncated"] = True
                continue
            item["functions"].append({"name": _shown(name), **({"path": path} if path else {})})
        for (key, root), paths in of_repo.items():
            if changed := _changed_files(root, paths):
                sources[key]["changed"] = sorted({*sources[key].get("changed", ()), *changed})
        listed = list(limits)
        return {
            "schema": CODE_RUN_SCHEMA,
            "status": "partial" if listed else "measured",
            **({"limits": [_shown(line) for line in listed[:5]]} if listed else {}),
            "sources": list(sources.values()),
            **({"no_file": [_shown(n) for n in list(no_file)[:MAX_FUNCTIONS]]} if no_file else {}),
            **({"files_truncated": True} if truncated else {}),
        }


REFERENCE_CODE_SCHEMA = "bathos.reference_code/1"


_CALL_FIELDS = ("side", "entry", "code_run", "outcome", "output_sha256", "output_arrays")


def reference_code(
    upstream_repo: str,
    upstream_commit: str,
    calls: Sequence[Mapping[str, Any]] = (),
    *,
    producer_script: str = "",
) -> dict[str, Any]:
    """What a sealed dump records of the reference's code. Never raises.

    ``loaded`` lists the files that this process has loaded from the upstream commit or repository, or
    from a package that names either, by sha256. Loaded is not run: it is what can be told without a
    recorded call. ``calls`` holds the entry, the measured code and the output digests of each
    recorded call.
    """
    out: dict[str, Any] = {
        "schema": REFERENCE_CODE_SCHEMA,
        "calls": [{k: c[k] for k in _CALL_FIELDS if k in c} for c in calls],
    }
    try:
        repo, commit = repo_sha256(upstream_repo), upstream_commit.strip().lower()
        script = os.path.realpath(producer_script) if producer_script else ""
        sources: dict[str, dict[str, Any]] = {}
        count = 0
        files = {
            f
            for name, mod in list(sys.modules.items())
            if name not in ("__main__", "__mp_main__")
            and isinstance(f := getattr(mod, "__file__", None), str)
        }
        for file in sorted(files):
            if os.path.realpath(file) == script:
                continue
            origin = _cached_origin(file)
            places = {origin.get("remote_sha256"), origin.get("checkout_sha256")}
            places |= set(origin.get("repo_sha256s") or ())
            named = repo is not None and repo in places
            if origin["kind"] not in ("repository", "package") or not (
                named or (origin.get("commit") == commit)
            ):
                continue
            if count >= MAX_CODE_FILES:
                out["truncated"] = True
                break
            try:
                digest = _file_sha256(file)
            except OSError:
                continue
            count += 1
            about = {k: v for k, v in origin.items() if k != "path"}
            item = sources.setdefault(repr(sorted(about.items(), key=str)), {**about, "files": {}})
            item["files"][digest] = origin.get("path") or path_for_record(file)
        out |= {"status": "measured", "loaded": list(sources.values())}
    except Exception as exc:  # noqa: BLE001 - recording never stops the dump from being written
        out |= {"status": "not_measured", "reason": type(exc).__name__, "loaded": []}
    return out


FILES_READ_SCHEMA = "bathos.files_read/1"
#: Data files hashed per call. What goes over either bound is counted and makes the list partial.
MAX_FILES_READ = 256
MAX_BYTES_READ = 1 << 30
_NOT_DATA = ("/proc/", "/sys/")
_OPEN_FILES = ("/dev/fd/", "/proc/self/fd/")
#: The open ``FileWatch`` blocks. Empty nearly always, and then the audit hook does nothing.
_file_watches: list[FileWatch] = []
_hook_installed = False


def _python_reads_code(path: str) -> bool:
    """Whether Python itself opens *path*, to import it, to show its source, or as a site file.

    Told by who opens it, never by the suffix alone: a data file may be called ``.py`` or ``.pth``.
    """
    if not path.endswith((".py", ".pyc", ".pth")):
        return False
    frame: Any = sys._getframe()
    while frame is not None and frame.f_code.co_filename == __file__:
        frame = frame.f_back
    opener = frame.f_code.co_filename if frame is not None else ""
    if path.endswith(".pth"):
        return os.path.basename(opener) == "site.py" or opener == "<frozen site>"
    return opener.startswith("<frozen importlib") or (
        os.path.basename(opener) in ("linecache.py", "tokenize.py")
        and _in_stdlib(os.path.realpath(opener))
    )


def _on_audit(event: str, args: tuple[Any, ...]) -> None:
    if event != "open" or not _file_watches:
        return
    try:
        path, _mode, flags = args
        if isinstance(path, (str, bytes, os.PathLike)):
            real = os.path.abspath(os.fsdecode(path))
            if real.startswith(_OPEN_FILES):
                real = os.path.realpath(real)
            thread = threading.get_ident()
            for watch in _file_watches:
                if watch.thread == thread:
                    watch.opened(real, flags if isinstance(flags, int) else 0)
    except Exception:  # noqa: BLE001 - an exception here would stop the caller's open()
        return


def note_blob_read(sha256: str) -> None:
    """Tell the open watches that a store blob was read, loose or out of a pack file."""
    thread = threading.get_ident()
    for watch in _file_watches:
        if watch.thread == thread:
            watch.blobs[sha256] = None


class FileWatch:
    """Record which data files this thread reads while the ``with`` block is open, by sha256.

    Uses a ``sys.addaudithook`` hook, which cannot be removed: it is installed at the first use and
    does nothing outside a block. Files opened by compiled code itself, by other threads or processes,
    or before the block are not seen.
    """

    def __init__(self) -> None:
        self.thread = 0
        self.blobs: dict[str, None] = {}
        self._read: dict[str, None] = {}
        self._written: set[str] = set()
        self._found: dict[str, str] = {}
        self._left = MAX_BYTES_READ
        self._not_hashed: dict[str, None] = {}
        self._hashing = False
        self._problem: str | None = None

    def opened(self, path: str, flags: int) -> None:
        """Note an open that is about to happen, while the file still has its old content."""
        if self._hashing or path in self._written or path.startswith(_NOT_DATA):
            return
        writes = flags & os.O_ACCMODE != os.O_RDONLY or bool(flags & os.O_TRUNC)
        reads = flags & os.O_ACCMODE != os.O_WRONLY and not flags & os.O_TRUNC
        if (writes or flags & os.O_CREAT) and not os.path.exists(path):
            self._written.add(path)  # made by the call itself
            return
        if reads and not _python_reads_code(path):
            self._read[path] = None
        if writes:
            if path in self._read:
                self._take(path)
            self._written.add(path)

    def _take(self, path: str) -> None:
        """Hash *path* as it is now."""
        self._hashing = True
        try:
            info = os.stat(path)
            if not stat.S_ISREG(info.st_mode) or _in_stdlib(os.path.realpath(path)):
                return
            if len(self._found) >= MAX_FILES_READ or info.st_size > self._left:
                self._not_hashed[path] = None
                return
            digest = _hashed(path, info.st_ino, info.st_size, info.st_mtime_ns)
            self._left -= info.st_size
            self._found.setdefault(digest, path_for_record(path))
        except OSError:
            self._not_hashed[path] = None
        finally:
            self._hashing = False

    def __enter__(self) -> FileWatch:
        global _hook_installed
        self.thread = threading.get_ident()
        try:
            if not _hook_installed:
                sys.addaudithook(_on_audit)
                _hook_installed = True
            _file_watches.append(self)
        except Exception as exc:  # noqa: BLE001 - recording never fails the wrapped call
            self._problem = type(exc).__name__
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        if self in _file_watches:
            _file_watches.remove(self)

    def result(self) -> dict[str, Any]:
        """The files read, each ``{"sha256", "path"}``. ``partial`` when some could not be hashed."""
        if self._problem is not None:
            return {
                "schema": FILES_READ_SCHEMA,
                "status": "not_measured",
                "reason": self._problem,
            }
        for path in self._read:
            if path not in self._written:
                self._take(path)
        found, not_hashed = dict(self._found), len(self._not_hashed)
        for digest in self.blobs:
            found.setdefault(digest, "a parity store")
        return {
            "schema": FILES_READ_SCHEMA,
            "status": "partial" if not_hashed else "measured",
            **({"not_hashed": not_hashed} if not_hashed else {}),
            "files": [{"sha256": digest, "path": path} for digest, path in found.items()],
        }


@functools.lru_cache(maxsize=4096)
def _hashed(path: str, _inode: int, _size: int, _mtime_ns: int) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _file_sha256(path: str) -> str:
    info = os.stat(path)
    return _hashed(path, info.st_ino, info.st_size, info.st_mtime_ns)


_COMPARED_CALL_FILE = str(Path(__file__).with_name("compared_call.py"))


def _cached_origin(file: str) -> Mapping[str, Any]:
    root = _repo_root(os.path.dirname(os.path.realpath(file)))
    return _origin_in_state(file, _git_state(root) if root else ())


@functools.lru_cache(maxsize=65536)
def _origin_in_state(file: str, _state: tuple[int, ...]) -> Mapping[str, Any]:
    return source_origin(file)


def _shown(text: str) -> str:
    """*text*, unless it matches a secret pattern."""
    try:
        from bathos.env_capture import _SECRET_VALUE_RE
    except Exception:  # noqa: BLE001 - fail closed
        return REDACTED
    return REDACTED if _SECRET_VALUE_RE.search(text) else text
