"""Stdlib-only environment probe for bathos run capture (WP12a, spec 261123 §6.1).

This file is READ as source and executed with ``<script interpreter> -c <source>``, the same
pattern as ``dependency_provenance._PROBE_SOURCE``. It is never run as a script path, because
that would put ``src/bathos`` on ``sys.path`` and let bathos modules shadow the user's.

Contract with the parent (``bathos.env_capture``):

- ``-I`` is NOT used: the child's environment and import path are the script's own.
- ``BTH_PROBE_PATH0`` (when set) replaces the ``''`` entry that ``-c`` puts at ``sys.path[0]``.
- ``BTH_PROBE_OUT`` names the JSON file to write. It is rewritten atomically after every
  step, so a probe killed at the time bound still leaves the facts gathered so far.
- ``BTH_PROBE_PLUGIN_GROUP`` names the entry-point group of static capture plugins.

Nothing here imports a framework (jax, torch, numpy): versions come from package metadata.
"""

import importlib.metadata
import json
import os
import platform
import sys

_out_path = os.environ["BTH_PROBE_OUT"]
_plugin_group = os.environ.get("BTH_PROBE_PLUGIN_GROUP", "bathos.env_capture")
_path0 = os.environ.get("BTH_PROBE_PATH0")
if _path0 is not None and sys.path:
    sys.path[0] = _path0

_state = {"python": {}, "packages": {}, "plugins": {}, "running": None}


def _write():
    tmp = _out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(_state, fh, sort_keys=True, default=str)
    os.replace(tmp, _out_path)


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


def _run_plugins():
    from importlib.metadata import entry_points

    try:
        eps = sorted(entry_points(group=_plugin_group), key=lambda e: e.name)
    except Exception as exc:  # noqa: BLE001 - discovery failure is recorded, never raised
        _state["plugins"]["<discovery>"] = {"status": f"failed:{type(exc).__name__}"}
        return
    for ep in eps:
        _state["running"] = ep.name
        _write()
        try:
            value = ep.load()()
            if not isinstance(value, dict):
                _state["plugins"][ep.name] = {"status": "failed:plugin_bad_return"}
            else:
                _state["plugins"][ep.name] = {"status": "captured", "fields": value}
        except Exception as exc:  # noqa: BLE001 - a plugin may raise anything
            _state["plugins"][ep.name] = {"status": f"failed:plugin_raised:{type(exc).__name__}"}
        _state["running"] = None
        _write()


def main():
    _state["python"] = _python_facts()
    _write()
    _state["packages"] = _packages()
    # Set only after the whole scan: a probe killed or failing mid-scan must not look like a
    # finished scan that found no packages.
    _state["packages_done"] = True
    _write()
    _run_plugins()
    _state["done"] = True
    _write()


main()
