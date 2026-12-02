"""Exit shim: per-process loaded-files records, merged by `bth run` (WP12c; spec 261123 §6.1).

What the child does, and must not be able to notice:

- At start, the shim imports the program's own ``sitecustomize`` through the normal import machinery,
  with its own directory removed from ``sys.path``, exactly where ``site`` would import it. Exits,
  exceptions and printed messages are CPython's, because nothing here catches them.
- At exit, a handler writes one small JSON file, ``<pid>-<token>.json``, with the loaded modules and
  their file paths. It does no hashing and no size probing, and it never raises or prints.
- The shim adds ``atexit`` to the child's loaded modules and imports ``json`` at exit.

What the parent does after the child exits (``finish_shim``): it reads those records, hashes each
listed file once under one total budget (``[provenance] shim_hash_budget_s``, default 10 s; ``0``
reads records and skips hashing; a per-file size cap; ``failed:deadline`` for files not reached),
normalises the paths (home to ``~``, package files relative to their package root), and stores the
merge under the run id.

Limits, recorded in the merged record:

- ``-I`` and ``-S`` never load the shim, and a process that leaves through ``os._exit`` runs no exit
  handler. Such a process writes no record. A run whose records cover only some processes is marked
  ``coverage: "exit_hook_only"``, and a run with no records at all is ``coverage: "none"``. Neither
  can be independent evidence (§3.17.5).
- The loaded-module list is the set when the handler runs. Hashes are of the files as they are
  when the parent reads them, after the child exits.
- The shim does not count ``BTH_SEED`` reads. Counting an explicit lookup without also counting
  bulk reads (``environ.copy()``, ``dict(environ)``) needs a patch on ``os.environ`` that changes
  the program's behaviour, so the counter is dropped and the record says ``seed_reads: "not_counted"``.

The shim is installed only when it can be used: environment capture is on, a parity store resolves,
and the child is Python (``shim_gate``). Otherwise nothing is added to the child's environment.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from bathos.parity.pathdisplay import path_for_record
from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    resolve_parity_store,
    validate_safe_store_segment,
)

SHIM_FILENAME = "sitecustomize.py"
SHIM_RECORD_SCHEMA = "bathos.exit_shim/3"
#: Per-process record schemas the parent still reads. ``/2`` has no ``entry_packages`` field.
SHIM_RECORD_SCHEMAS_READ = ("bathos.exit_shim/2", "bathos.exit_shim/3")
MERGED_SCHEMA = "bathos.loaded_files/4"
#: Previous merged schema where code_keys rows carried ``key`` instead of ``code_digest``.
MERGED_SCHEMA_V3 = "bathos.loaded_files/3"
#: The merged schema before code keys existed. A stored ``/2`` record has no ``code_keys`` key.
MERGED_SCHEMA_V2 = "bathos.loaded_files/2"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
CODE_KEY_PROVIDER = "file_hash"
STATUS_NO_STORE = "failed:no_parity_store"
STATUS_STORED = "stored"
STATUS_RECORD_TOO_LARGE = "failed:record_too_large"
DEFAULT_HASH_BUDGET_S = 10.0
MAX_HASHED_FILE_BYTES = 64 * 1024 * 1024
#: A per-process record larger than this is counted unreadable without being read.
MAX_RECORD_BYTES = 8 * 1024 * 1024
#: A merged record whose encoded blob exceeds this is not stored (status ``failed:record_too_large``).
MAX_MERGED_BYTES = 32 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024

#: Standard-library-only source written into each run's shim directory.
SHIM_SOURCE = r'''"""sitecustomize shim written by bathos for `bth run`. Standard library only.

It imports the program's own sitecustomize through the normal import machinery, with this directory
removed from sys.path, at the point where site would import it. Exits and errors from that import
propagate as site would propagate them. Nothing in this shim catches them.
It adds ``atexit`` to the child's loaded modules and imports ``json`` at exit.
"""
import atexit as _atexit
import os as _os
import sys as _sys

_SHIM_FILE = __file__
_SHIM_DIR = _os.path.dirname(_os.path.abspath(__file__))
_STATE = {"chain": "not_run"}
_TOKEN = _os.urandom(6).hex()


def _is_shim_dir(entry):
    try:
        return bool(entry) and _os.path.abspath(entry) == _SHIM_DIR
    except Exception:
        return False


def _chain():
    removed = []
    try:
        for index in range(len(_sys.path) - 1, -1, -1):
            if _is_shim_dir(_sys.path[index]):
                removed.append((index, _sys.path.pop(index)))
    except Exception:
        pass
    _sys.modules.pop("sitecustomize", None)
    try:
        import sitecustomize  # noqa: F401
    except BaseException as exc:
        absent = isinstance(exc, ImportError) and getattr(exc, "name", None) == "sitecustomize"
        _STATE["chain"] = "absent" if absent else "raised"
        raise
    finally:
        for index, entry in sorted(removed):
            _sys.path.insert(index, entry)
    _STATE["chain"] = "imported"


def _entry_packages():
    """Entry packages the program's compared calls registered, read without importing bathos.

    Empty when bathos.parity.compared_call was never loaded. Never raises.
    """
    try:
        registry = getattr(_sys.modules.get("bathos.parity.compared_call"), "ENTRY_PACKAGES", None)
        if registry is None:
            return []
        return sorted({name for name in list(registry) if isinstance(name, str) and name})
    except Exception:
        return []


def _write_exit_record():
    try:
        out_dir = _os.environ.get("BTH_SHIM_DIR")
        if not out_dir:
            return
        names = list(_sys.modules)
        import json as _json
        modules = []
        no_file = []
        for name in sorted(names):
            try:
                mod = _sys.modules.get(name)
                if mod is None:
                    continue
                path = getattr(mod, "__file__", None)
                if isinstance(path, str) and path and path != _SHIM_FILE:
                    modules.append([name, path])
                elif not isinstance(path, str) or not path:
                    no_file.append(name)
            except Exception:
                continue
        no_file_truncated = len(no_file) > 5000
        no_file = no_file[:5000]
        pid = _os.getpid()
        body = {
            "schema": "bathos.exit_shim/3",
            "pid": pid,
            "token": _TOKEN,
            "ppid": _os.getppid(),
            "chain": _STATE["chain"],
            "modules": modules,
            "no_file": no_file,
            "no_file_truncated": no_file_truncated,
            "entry_packages": _entry_packages(),
        }
        name = str(pid) + "-" + _TOKEN + ".json"
        tmp = _os.path.join(out_dir, "." + name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(_json.dumps(body, sort_keys=True))
        _os.replace(tmp, _os.path.join(out_dir, name))
    except BaseException:
        pass


try:
    _atexit.register(_write_exit_record)
except Exception:
    pass
_chain()
'''


class ExitShimError(ValueError):
    """Raised for a malformed or unreadable stored loaded-files record."""


def shim_gate(*, env_capture_on: bool, argv: list[str], cwd: Path, environ: Mapping[str, str]) -> str | None:
    """Why the shim must not be installed for this run, or None when it may be.

    Checks, in order: environment capture is on (``[provenance] env_capture``); the child is Python
    (the probe's own launcher detection); a parity store resolves. Never raises.
    """
    if not env_capture_on:
        return "env_capture_off"
    try:
        from bathos.env_capture import _launch_command

        if _launch_command(list(argv), cwd) is None:
            return "child_not_python"
    except Exception:  # noqa: BLE001 - an undetectable launcher is treated as not Python
        return "child_not_python"
    try:
        resolution = resolve_parity_store(start_dir=cwd, env=dict(environ))
    except Exception as exc:  # noqa: BLE001
        return f"no_parity_store:{type(exc).__name__}"
    if resolution.path is None:
        return "no_parity_store"
    return None


def prepare_shim(results_temp_dir: Path, run_id: str, env: dict[str, str]) -> tuple[Path | None, str]:
    """Create the run's shim directory and extend the child's environment. Never raises.

    Returns ``(directory or None, status)``. On failure the environment is left unchanged.
    """
    shim_dir: Path | None = None
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        shim_dir = Path(tempfile.mkdtemp(prefix=f"exitshim-{seg}-", dir=str(results_temp_dir)))
        (shim_dir / SHIM_FILENAME).write_text(SHIM_SOURCE, encoding="utf-8")
        prior = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(shim_dir) + (os.pathsep + prior if prior else "")
        env["BTH_SHIM_DIR"] = str(shim_dir)
        return shim_dir, "prepared"
    except Exception as exc:  # noqa: BLE001 - the shim must never fail the run
        discard_shim(shim_dir)
        return None, f"failed:{type(exc).__name__}"


def discard_shim(shim_dir: Path | None) -> None:
    """Remove a run's shim directory. Never raises; a None directory is a no-op."""
    if shim_dir is None:
        return
    with contextlib.suppress(Exception):
        shutil.rmtree(shim_dir, ignore_errors=True)


def _hash_path(raw: str, deadline: float) -> str:
    """Streamed sha256 of one listed file, under the run's total deadline and the per-file cap."""
    if time.monotonic() >= deadline:
        return "failed:deadline"
    try:
        if os.path.getsize(raw) > MAX_HASHED_FILE_BYTES:
            return "failed:file_too_large"
        digest = hashlib.sha256()
        with open(raw, "rb") as fh:
            while True:
                if time.monotonic() >= deadline:
                    return "failed:deadline"
                chunk = fh.read(_HASH_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError as exc:
        return f"failed:{type(exc).__name__}"


class _Records(NamedTuple):
    processes: list[dict[str, Any]]
    rows: list[tuple[str, str]]
    packages: list[str]
    no_file: list[str]
    no_file_truncated: bool
    unreadable: int


def _read_records(shim_dir: Path) -> _Records:
    """Read the per-process records. Oversized files and records with a malformed module row count as
    unreadable; a malformed row also means none of that record's rows are added. A ``/2`` record has
    no ``entry_packages`` or ``no_file``. A malformed ``entry_packages`` or ``no_file`` field is
    ignored, not treated as an unreadable record.
    """
    processes: list[dict[str, Any]] = []
    rows: list[tuple[str, str]] = []
    packages: set[str] = set()
    no_file: set[str] = set()
    no_file_truncated = False
    unreadable = 0
    for path in sorted(shim_dir.glob("*.json")):
        try:
            if path.stat().st_size > MAX_RECORD_BYTES:
                raise ExitShimError("record exceeds MAX_RECORD_BYTES")
            body = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(body, Mapping) or body.get("schema") not in SHIM_RECORD_SCHEMAS_READ:
                raise ExitShimError("unexpected schema")
            modules = body.get("modules")
            if not isinstance(modules, list):
                raise ExitShimError("modules is not a list")
            for item in modules:
                if not (isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) for x in item)):
                    raise ExitShimError("malformed module row")
        except (OSError, ValueError, ExitShimError):
            unreadable += 1
            continue
        processes.append(
            {
                "pid": body.get("pid"),
                "token": body.get("token"),
                "chain": body.get("chain"),
                "module_count": len(modules),
            }
        )
        rows.extend((item[0], item[1]) for item in modules)
        listed = body.get("entry_packages")
        if isinstance(listed, list):
            packages.update(x for x in listed if isinstance(x, str) and x)
        missing = body.get("no_file")
        if isinstance(missing, list):
            no_file.update(x for x in missing if isinstance(x, str) and x)
        if body.get("no_file_truncated") is True:
            no_file_truncated = True
    return _Records(processes, rows, sorted(packages), sorted(no_file), no_file_truncated, unreadable)


#: Coverage of every ``ok`` key: only the processes that wrote a record are covered (see below).
KEY_COVERAGE = "exit_hook_only"


def file_hash_code_keys(
    modules: Iterable[Mapping[str, Any]],
    packages: Iterable[str],
    *,
    complete: bool = True,
    no_file: Iterable[str] = (),
    no_file_truncated: bool = False,
) -> list[dict[str, Any]]:
    """The file-hash code key of each entry package, from merged module rows. Pure; never raises.

    Statuses: ``ok`` (with ``code_digest``), ``failed:no_loaded_files`` (no member rows),
    ``failed:unhashed_file`` (a member hash is not 64 lowercase hex), ``failed:inconsistent_hashes``
    (one module name with two hashes), and ``failed:unreadable_records`` for every package when
    *complete* is False (a per-process record was unreadable, so the module list may be partial).
    Only ``ok`` rows carry a ``code_digest``.

    An ``ok`` row also carries ``coverage: "exit_hook_only"``, ``scope`` (``main_script_only`` for the
    package ``__main__``, else ``package``), and ``members_without_file``: the count of *no_file* names
    (loaded modules with no string ``__file__``) that are the package or start with ``package + "."``,
    excluding any name that has a file row in *modules*. Those names do not fail the key, because
    namespace packages are legitimate. ``members_without_file_truncated`` is true when a process hit the
    shim's name cap, so the count may be low.

    Coverage limits: the key covers the modules loaded in the processes that wrote a record. A process
    that died before ``atexit`` writes none and cannot be detected. Lazy imports mean two runs of the
    same code that take different paths can carry different keys.

    The members of a package are the rows whose module is the package or starts with ``package + "."``
    (so ``aminxtra`` is not a member of ``aminx``). The key is the sha256 of the canonical JSON of the
    sorted ``[module, sha256]`` pairs, so it depends on module names and content hashes only, never on
    paths. Rows are deduplicated on the pair before the inconsistency check. Output is sorted by package.
    """
    packages_sorted = sorted({p for p in packages if isinstance(p, str) and p})
    if not complete:
        return [{"package": p, "status": "failed:unreadable_records"} for p in packages_sorted]
    rows = [m for m in modules if isinstance(m, Mapping)]
    # A name with a file in one process and none in another is not a member without a file.
    with_file = {m["module"] for m in rows if isinstance(m.get("module"), str)}
    missing = {n for n in no_file if isinstance(n, str)} - with_file
    out: list[dict[str, Any]] = []
    for package in packages_sorted:
        prefix = package + "."
        members = [m for m in rows if isinstance(m.get("module"), str) and (m["module"] == package or m["module"].startswith(prefix))]
        if not members:
            out.append({"package": package, "status": "failed:no_loaded_files"})
            continue
        if any(not (isinstance(m.get("sha256"), str) and _HEX64_RE.match(m["sha256"])) for m in members):
            out.append({"package": package, "status": "failed:unhashed_file"})
            continue
        pairs = sorted({(m["module"], m["sha256"]) for m in members})
        hashes_by_module: dict[str, set[str]] = {}
        for name, digest in pairs:
            hashes_by_module.setdefault(name, set()).add(digest)
        if any(len(found) > 1 for found in hashes_by_module.values()):
            out.append({"package": package, "status": "failed:inconsistent_hashes"})
            continue
        # ensure_ascii keeps a lone surrogate in a module name from failing the UTF-8 encode.
        blob = json.dumps([[name, digest] for name, digest in pairs], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        code_digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        out.append(
            {
                "package": package,
                "status": "ok",
                "provider": CODE_KEY_PROVIDER,
                "code_digest": code_digest,
                "files": len(hashes_by_module),
                "coverage": KEY_COVERAGE,
                "scope": "main_script_only" if package == "__main__" else "package",
                "members_without_file": sum(1 for n in missing if n == package or n.startswith(prefix)),
                # Always present, true only when a process hit the shim's name cap, so the count may be low.
                "members_without_file_truncated": bool(no_file_truncated),
            }
        )
    return out


def merge_records(shim_dir: Path, *, hash_budget_s: float = DEFAULT_HASH_BUDGET_S) -> dict[str, Any]:
    """Merge the per-process records in *shim_dir*, hashing each listed file once. Never raises.

    ``hash_budget_s <= 0`` still reads every per-process record and records ``failed:deadline``
    for each listed file without hashing.
    """
    read = _read_records(shim_dir)
    processes, rows, packages, no_file, unreadable = read.processes, read.rows, read.packages, read.no_file, read.unreadable
    budget = float(hash_budget_s)
    hashes: dict[str, str] = {}
    if not (budget > 0.0):
        for _module, raw in rows:
            hashes[raw] = "failed:deadline"
    else:
        deadline = time.monotonic() + budget
        # Files of entry-package modules are hashed first, so a tight budget spends itself on them; the
        # output order below is unchanged (it is sorted after hashing).
        def in_entry_package(module: str) -> bool:
            return any(module == p or module.startswith(p + ".") for p in packages)

        entry_paths = sorted({path for module, path in rows if in_entry_package(module)})
        other_paths = sorted({path for module, path in rows if not in_entry_package(module)} - set(entry_paths))
        for raw in entry_paths + other_paths:
            hashes[raw] = _hash_path(raw, deadline)
    seen: set[tuple[str, str, str]] = set()
    modules: list[dict[str, str]] = []
    for module, raw in rows:
        shown = path_for_record(raw)
        key = (module, shown, hashes[raw])
        if key not in seen:
            seen.add(key)
            modules.append({"module": module, "path": shown, "sha256": hashes[raw]})
    modules.sort(key=lambda m: (m["module"], m["path"], m["sha256"]))
    processes.sort(key=lambda p: (not isinstance(p["pid"], int), p["pid"] if isinstance(p["pid"], int) else 0))
    merged: dict[str, Any] = {
        "schema": MERGED_SCHEMA,
        "coverage": "exit_hook_only" if processes else "none",
        "seed_reads": "not_counted",
        "processes": processes,
        "unreadable_records": unreadable,
        "modules": modules,
    }
    # No shim record at all means no loaded-files list, so no code key is written (no ``code_keys``).
    if processes:
        merged["code_keys"] = file_hash_code_keys(
            modules,
            packages,
            complete=(unreadable == 0),
            no_file=no_file,
            no_file_truncated=read.no_file_truncated,
        )
    return merged


def store_loaded_files(*, run_id: str, merged: Mapping[str, Any], cwd: Path, environ: Mapping[str, str]) -> str:
    """Store the merged record under the run id. Never raises; the index carries the status."""
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        resolution = resolve_parity_store(start_dir=cwd, env=dict(environ))
        if resolution.path is None:
            return STATUS_NO_STORE
        store = ParityStore(resolution.path)
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    try:
        blob = json.dumps(
            {"run_id": seg, "record": dict(merged)}, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        if len(blob) > MAX_MERGED_BYTES:
            status, sha = STATUS_RECORD_TOO_LARGE, None
        else:
            status, sha = STATUS_STORED, store.put_small_bytes(blob)
    except Exception as exc:  # noqa: BLE001
        status, sha = f"failed:{type(exc).__name__}", None
    try:
        atomic_write_json(
            store.root / "loaded" / f"{seg}.json",
            {"schema": MERGED_SCHEMA, "run_id": seg, "status": status, "record_sha256": sha},
        )
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    return status


def finish_shim(
    shim_dir: Path | None,
    *,
    run_id: str,
    cwd: Path,
    environ: Mapping[str, str],
    hash_budget_s: float = DEFAULT_HASH_BUDGET_S,
) -> str:
    """Merge and store the run's records, then remove its shim directory on every path. Never raises."""
    if shim_dir is None:
        return "skipped"
    try:
        merged = merge_records(shim_dir, hash_budget_s=hash_budget_s)
        return store_loaded_files(run_id=run_id, merged=merged, cwd=cwd, environ=environ)
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    finally:
        discard_shim(shim_dir)


def load_loaded_files(store_root: Path | str, run_id: str) -> dict[str, Any]:
    """The stored merged record for *run_id*. Malformed content raises :class:`ExitShimError`."""
    seg = validate_safe_store_segment(run_id, "run_id")
    store = ParityStore(store_root)
    index_path = store.root / "loaded" / f"{seg}.json"
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExitShimError(f"loaded-files index for run {seg!r} is unreadable: {exc}") from exc
    if not isinstance(index, Mapping):
        raise ExitShimError(f"loaded-files index for run {seg!r} is not a mapping")
    if index.get("status") != STATUS_STORED:
        raise ExitShimError(f"loaded-files record for run {seg!r} was not stored: {index.get('status')!r}")
    try:
        body = json.loads(store.get_bytes(str(index["record_sha256"])).decode("utf-8"))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ExitShimError(f"loaded-files record for run {seg!r} does not verify: {exc}") from exc
    if not isinstance(body, Mapping) or body.get("run_id") != seg or not isinstance(body.get("record"), Mapping):
        raise ExitShimError(f"loaded-files record for run {seg!r} does not name this run")
    return dict(body["record"])


def code_key_for(store_root: Path | str, run_id: str, package: str) -> dict[str, Any]:
    """The stored file-hash code key row for *package* in *run_id*'s loaded-files record.

    Absent cases return ``{"status": "absent", "reason": ...}``: no stored index (``no_loaded_files_record``),
    an index whose status is not ``stored`` (the status is the reason), a ``/2`` record
    (``record_predates_code_keys``), a ``/3`` or ``/4`` record with no ``code_keys`` such as coverage ``none``
    (``no_loaded_files_list``), a ``code_keys`` value that is not a list (``malformed_code_keys``), or a
    package the record does not list (``package_not_listed``). Otherwise the stored row is returned, whose
    status is one of ``ok``, ``failed:no_loaded_files``, ``failed:unhashed_file``,
    ``failed:inconsistent_hashes`` or ``failed:unreadable_records``; only ``ok`` carries a ``code_digest``
    (or ``key`` in ``/3`` records).

    What raises: :class:`ExitShimError` for a stored index or record that is unreadable or does not
    verify. A ``ValueError`` (from ``validate_safe_store_segment``) for a run id that is empty, has
    whitespace at either end, or contains a separator, a ``..``, a leading dot or a NUL. An ``OSError``
    from checking the index file, and any error from constructing ``ParityStore`` for a bad root, also
    propagate; they are not reported as absent.
    """
    seg = validate_safe_store_segment(run_id, "run_id")
    index_path = ParityStore(store_root).root / "loaded" / f"{seg}.json"
    if not index_path.exists():
        return {"status": "absent", "reason": "no_loaded_files_record"}
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExitShimError(f"loaded-files index for run {seg!r} is unreadable: {exc}") from exc
    if not isinstance(index, Mapping):
        raise ExitShimError(f"loaded-files index for run {seg!r} is not a mapping")
    if index.get("status") != STATUS_STORED:
        return {"status": "absent", "reason": str(index.get("status"))}
    record = load_loaded_files(store_root, run_id)
    if record.get("schema") == MERGED_SCHEMA_V2:
        return {"status": "absent", "reason": "record_predates_code_keys"}
    if "code_keys" not in record:
        return {"status": "absent", "reason": "no_loaded_files_list"}
    if not isinstance(record["code_keys"], list):
        return {"status": "absent", "reason": "malformed_code_keys"}
    for row in record["code_keys"]:
        if isinstance(row, Mapping) and row.get("package") == package:
            return dict(row)
    return {"status": "absent", "reason": "package_not_listed"}
