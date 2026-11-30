"""Stdlib-only environment probe for bathos run capture (WP12a, spec 261123 §6.1).

This file is READ as source and executed with ``<script interpreter> -c <source>``, the same
pattern as ``dependency_provenance._PROBE_SOURCE``. It is never run as a script path, because
that would put ``src/bathos`` on ``sys.path`` and let bathos modules shadow the user's.

Contract with the parent (``bathos.env_capture``):

- ``-I`` is NOT used: the child's environment and import path are the script's own.
- ``BTH_PROBE_PATH0`` (when set) replaces the ``''`` entry that ``-c`` puts at ``sys.path[0]``.
- ``BTH_PROBE_OUT`` names the JSON file to write. It is rewritten atomically after every
  step, so a probe killed at the total time bound still leaves the facts gathered so far.
- ``BTH_PROBE_PLUGIN_GROUP`` names the entry-point group of static capture plugins.
- ``BTH_PROBE_PLUGIN_TIMEOUT_S`` bounds each plugin (spec §WP13: 10 s).
- The file ends with ``"done": true`` only when every step ran. The parent treats a state
  without it as an incomplete probe.

Nothing here imports a framework (jax, torch, numpy): versions come from package metadata.
"""

import contextlib
import importlib.metadata
import json
import os
import platform
import signal
import sys
from typing import Any

_out_path = os.environ["BTH_PROBE_OUT"]
_plugin_group = os.environ.get("BTH_PROBE_PLUGIN_GROUP", "bathos.env_capture")
_plugin_timeout_s = float(os.environ.get("BTH_PROBE_PLUGIN_TIMEOUT_S", "10"))
_path0 = os.environ.get("BTH_PROBE_PATH0")
if _path0 is not None and sys.path:
    sys.path[0] = _path0

_state: dict[str, Any] = {"python": {}, "packages": {}, "plugins": {}, "running": None}
_VALID_STATUS = ("captured", "absent", "not_applicable")


class _PluginTimeout(BaseException):
    """Raised by the per-plugin alarm. A BaseException, so a plugin's own ``except`` clauses
    cannot swallow the bound."""


def _write():
    """Best effort: a write failure must not end the probe (the parent sees no ``done``)."""
    try:
        tmp = _out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_state, fh, sort_keys=True, default=str)
        os.replace(tmp, _out_path)
    except Exception:  # noqa: BLE001 - see docstring
        pass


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


def main():
    try:
        _state["python"] = _python_facts()
        _write()
        _state["packages"] = _packages()
        # Set only after the whole scan: a probe killed or failing mid-scan must not look like a
        # finished scan that found no packages.
        _state["packages_done"] = True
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
