"""The hook module must import only the standard library (it runs before tool calls)."""

from __future__ import annotations

import subprocess
import sys

FORBIDDEN = (
    "bathos.cli_cyclopts",
    "cyclopts",
    "duckdb",
    "pyarrow",
    "cisternal",
    "pydantic",
    "rich",
)


def _assert_stdlib_only(module_name: str) -> None:
    code = (
        "import sys\n"
        f"import {module_name}\n"
        f"bad = [m for m in {FORBIDDEN!r} if m in sys.modules]\n"
        "print('LOADED:' + ','.join(bad))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "LOADED:", proc.stdout


def test_importing_preflight_hook_loads_no_third_party_module():
    _assert_stdlib_only("bathos.hooks.preflight_hook")


def test_importing_session_start_hook_loads_no_third_party_module():
    _assert_stdlib_only("bathos.hooks.session_start_hook")


def test_importing_cleanroom_hook_loads_no_third_party_module():
    _assert_stdlib_only("bathos.hooks.cleanroom_hook")
