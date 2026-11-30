"""Exit shim: per-process loaded-files records and the seed counter, merged by `bth run` (WP12c; spec 261123 §6.1).

`bth run` writes a ``sitecustomize.py`` (``SHIM_SOURCE``) into a directory it creates for the run,
and puts that directory first on the child's ``PYTHONPATH``. It also exports ``BTH_SHIM_DIR``. At
exit, each process writes ``<pid>.json`` there: the loaded modules with content hashes, and how many
times ``BTH_SEED`` was read. When the child has exited, the parent merges those records, scans every
stored string for secrets, and stores the merge in the parity store under the run id.

Limits, stated in the record: a process started with ``-I`` or ``-S``, or one that leaves through
``os._exit``, writes no record. The merge tolerates that, and the merged record says the coverage is
exit-hook only. Such a run can never be independent evidence (§3.17.5).

The shim is standard library only. It never raises into the user's program. Everything in this
module that runs in the parent is also failure-tolerant: a failure becomes a ``failed:<reason>``
status.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.parity.store import (
    ParityStore,
    atomic_write_json,
    resolve_parity_store,
    validate_safe_store_segment,
)

SHIM_FILENAME = "sitecustomize.py"
SHIM_RECORD_SCHEMA = "bathos.exit_shim/1"
MERGED_SCHEMA = "bathos.loaded_files/1"
STATUS_NO_STORE = "failed:no_parity_store"

#: Standard-library-only source written into each run's shim directory.
SHIM_SOURCE = r'''"""sitecustomize shim written by bathos for `bth run`. Standard library only."""
import atexit as _atexit
import hashlib as _hashlib
import importlib.util as _ilu
import json as _json
import os as _os
import sys as _sys
import time as _time
import traceback as _traceback

_SHIM_DIR = _os.path.dirname(_os.path.abspath(__file__))
_HASH_BUDGET_S = 10.0
_MAX_HASHED_BYTES = 64 * 1024 * 1024
_seed_reads = [0]
_state = {"chain": "absent", "counter": "absent"}


def _chain():
    # Run the next sitecustomize on sys.path (a project's own), as Python would have.
    try:
        for entry in list(_sys.path):
            if not entry:
                continue
            try:
                if _os.path.abspath(entry) == _SHIM_DIR:
                    continue
            except Exception:
                continue
            cand = _os.path.join(entry, "sitecustomize.py")
            if _os.path.isfile(cand):
                spec = _ilu.spec_from_file_location("sitecustomize", cand)
                if spec is None or spec.loader is None:
                    _state["chain"] = "failed:no_loader"
                    return
                mod = _ilu.module_from_spec(spec)
                _state["chain"] = "chained"
                try:
                    spec.loader.exec_module(mod)
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    _traceback.print_exc()
                    _state["chain"] = "failed:" + type(exc).__name__
                return
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        _state["chain"] = "failed:" + type(exc).__name__


def _install_counter():
    # Every read of os.environ (os.getenv, os.environ.get, os.environ[...]) goes through __getitem__.
    try:
        cls = type(_os.environ)
        original = cls.__getitem__

        def __getitem__(self, key, _original=original):
            if key == "BTH_SEED":
                _seed_reads[0] += 1
            return _original(self, key)

        cls.__getitem__ = __getitem__
        _state["counter"] = "captured"
    except BaseException as exc:
        _state["counter"] = "failed:" + type(exc).__name__


def _hash_file(path, deadline):
    if _time.monotonic() > deadline:
        return "failed:deadline"
    try:
        if _os.path.getsize(path) > _MAX_HASHED_BYTES:
            return "failed:file_too_large"
        digest = _hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                if _time.monotonic() > deadline:
                    return "failed:deadline"
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except BaseException as exc:
        return "failed:" + type(exc).__name__


def _write_record():
    try:
        out_dir = _os.environ.get("BTH_SHIM_DIR")
        if not out_dir:
            return
        deadline = _time.monotonic() + _HASH_BUDGET_S
        modules = []
        for name in sorted(list(_sys.modules)):
            try:
                path = getattr(_sys.modules.get(name), "__file__", None)
                if isinstance(path, str) and path:
                    modules.append({"module": name, "path": path, "sha256": _hash_file(path, deadline)})
            except BaseException:
                continue
        pid = _os.getpid()
        record = {
            "schema": "bathos.exit_shim/1",
            "pid": pid,
            "ppid": _os.getppid(),
            "seed_reads": _seed_reads[0],
            "chain": _state["chain"],
            "counter": _state["counter"],
            "modules": modules,
        }
        tmp = _os.path.join(out_dir, "." + str(pid) + ".json.tmp")
        final = _os.path.join(out_dir, str(pid) + ".json")
        with open(tmp, "w", encoding="utf-8") as fh:
            _json.dump(record, fh, sort_keys=True)
        _os.replace(tmp, final)
    except BaseException:
        pass


try:
    _chain()
except BaseException:
    pass
try:
    _install_counter()
except BaseException:
    pass
try:
    _atexit.register(_write_record)
except BaseException:
    pass
'''


class ExitShimError(ValueError):
    """Raised for a malformed merged record. The parent turns it into a status."""


def prepare_shim(results_temp_dir: Path, run_id: str, env: dict[str, str]) -> tuple[Path | None, str]:
    """Create the run's shim directory and extend the child's environment. Never raises.

    Returns ``(directory or None, status)``. On failure the child runs without a shim and the
    status says why.
    """
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        shim_dir = Path(tempfile.mkdtemp(prefix=f"exitshim-{seg}-", dir=str(results_temp_dir)))
        (shim_dir / SHIM_FILENAME).write_text(SHIM_SOURCE, encoding="utf-8")
        prior = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(shim_dir) + (os.pathsep + prior if prior else "")
        env["BTH_SHIM_DIR"] = str(shim_dir)
        return shim_dir, "prepared"
    except Exception as exc:  # noqa: BLE001 - the shim must never fail the run
        return None, f"failed:{type(exc).__name__}"


def _scrub(text: str) -> str | None:
    """A stored string, or None when it matches a secret pattern (the scan is refused if unavailable)."""
    try:
        from bathos.env_capture import _SECRET_VALUE_RE
    except Exception:  # noqa: BLE001
        return None
    return None if _SECRET_VALUE_RE.search(text) else text


def merge_records(shim_dir: Path) -> dict[str, Any]:
    """Merge the per-process records in *shim_dir*. Tolerant of missing or unreadable records."""
    processes: list[dict[str, Any]] = []
    unreadable = 0
    modules: dict[tuple[str, str], dict[str, Any]] = {}
    seed_total = 0
    for path in sorted(shim_dir.glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rec, Mapping) or rec.get("schema") != SHIM_RECORD_SCHEMA:
                raise ExitShimError("unexpected schema")
        except (OSError, ValueError, ExitShimError):
            unreadable += 1
            continue
        seed_reads = rec.get("seed_reads", 0)
        seed_total += seed_reads if isinstance(seed_reads, int) and not isinstance(seed_reads, bool) else 0
        processes.append(
            {
                "pid": rec.get("pid"),
                "ppid": rec.get("ppid"),
                "seed_reads": seed_reads,
                "chain": rec.get("chain"),
                "counter": rec.get("counter"),
                "module_count": len(rec.get("modules") or []),
            }
        )
        for mod in rec.get("modules") or []:
            if not isinstance(mod, Mapping):
                continue
            raw_path = str(mod.get("path", ""))
            module = str(mod.get("module", ""))
            clean = _scrub(raw_path)
            key = (module, clean if clean is not None else f"<refused:{module}>")
            entry = modules.setdefault(
                key,
                {
                    "module": module,
                    "path": clean if clean is not None else "failed:secret_in_path",
                    "sha256": set(),
                },
            )
            entry["sha256"].add(str(mod.get("sha256", "")))
    module_list = []
    for entry in modules.values():
        hashes = sorted(entry["sha256"])
        module_list.append(
            {
                "module": entry["module"],
                "path": entry["path"],
                "sha256": hashes[0] if len(hashes) == 1 else "failed:conflicting_hashes",
            }
        )
    module_list.sort(key=lambda m: (m["module"], m["path"]))
    return {
        "schema": MERGED_SCHEMA,
        "coverage": "exit_hook_only",
        "processes": sorted(processes, key=lambda p: (p["pid"] is None, p["pid"] or 0)),
        "unreadable_records": unreadable,
        "seed_reads": seed_total,
        "modules": module_list,
    }


def store_loaded_files(*, run_id: str, merged: Mapping[str, Any], cwd: Path, environ: Mapping[str, str]) -> str:
    """Store the merged record in the parity store, keyed by run id. Never raises."""
    try:
        seg = validate_safe_store_segment(run_id, "run_id")
        resolution = resolve_parity_store(start_dir=cwd, env=dict(environ))
        if resolution.path is None:
            return STATUS_NO_STORE
        store = ParityStore(resolution.path, max_files=resolution.max_files, max_bytes=resolution.max_bytes)
        blob = json.dumps(
            {"run_id": seg, "record": merged}, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        sha = store.put_bytes(blob)
        atomic_write_json(store.root / "loaded" / f"{seg}.json", {"run_id": seg, "record_sha256": sha})
        return "stored"
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"


def load_loaded_files(store_root: Path | str, run_id: str) -> dict[str, Any]:
    """The stored merged record for *run_id*, verified against its digest."""
    seg = validate_safe_store_segment(run_id, "run_id")
    store = ParityStore(store_root)
    index = json.loads((store.root / "loaded" / f"{seg}.json").read_text(encoding="utf-8"))
    body = json.loads(store.get_bytes(index["record_sha256"]).decode("utf-8"))
    if body.get("run_id") != seg:
        raise ExitShimError(f"stored loaded-files record does not name run {seg!r}")
    return dict(body["record"])


def finish_shim(
    shim_dir: Path | None, *, run_id: str, cwd: Path, environ: Mapping[str, str]
) -> str:
    """Merge and store the run's records, then remove the run's shim directory. Never raises."""
    if shim_dir is None:
        return "failed:shim_not_prepared"
    try:
        merged = merge_records(shim_dir)
        return store_loaded_files(run_id=run_id, merged=merged, cwd=cwd, environ=environ)
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    finally:
        shutil.rmtree(shim_dir, ignore_errors=True)
