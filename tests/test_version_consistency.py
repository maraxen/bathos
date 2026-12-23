"""The version is written down twice; this keeps the two copies equal.

`pyproject.toml`'s `[project] version` is what gets built and published.
`bathos.__version__` is what the running package reports, and what
`tests/test_plugin_export.py` asserts the exported plugin manifest carries.

Nothing connected them. A release that bumped one and forgot the other would ship a
wheel whose metadata disagreed with the version it reports at runtime, and every test
would still pass — `test_plugin_export` compares the manifest against `__version__`,
so it stays self-consistently wrong. Caught while cutting 0.13.0a2, where the
`pyproject.toml` bump landed first and `__init__.py` was still on 0.13.0a1.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import bathos

_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
_UV_LOCK = _PYPROJECT.parent / "uv.lock"


def test_pyproject_version_matches_package_dunder_version() -> None:
    assert _PYPROJECT.is_file(), f"expected pyproject.toml at {_PYPROJECT}"
    declared = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]

    assert declared == bathos.__version__, (
        f"pyproject.toml declares {declared!r} but bathos.__version__ is "
        f"{bathos.__version__!r}. Both must be bumped together — the first is what is "
        f"built and published, the second is what the package reports at runtime and "
        f"what the exported plugin manifest inherits."
    )


def test_uv_lock_bathos_version_matches_pyproject() -> None:
    """The editable `bathos` stanza in uv.lock must carry the pyproject version.

    A bump that edits pyproject.toml without re-locking leaves uv.lock stale, and a
    stale lock resolves an older version for the project itself.
    """
    assert _UV_LOCK.is_file(), f"expected uv.lock at {_UV_LOCK}"
    declared = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
    lock = tomllib.loads(_UV_LOCK.read_text(encoding="utf-8"))
    stanzas = [
        pkg
        for pkg in lock.get("package", [])
        if pkg.get("name") == "bathos" and pkg.get("source", {}).get("editable") == "."
    ]

    assert len(stanzas) == 1, (
        f"expected one editable bathos stanza in uv.lock, found {len(stanzas)}"
    )
    locked = stanzas[0].get("version")
    assert locked == declared, (
        f"uv.lock's bathos stanza is {locked!r} but pyproject.toml declares {declared!r}. "
        "Run `uv lock` (or `uv sync`) so the lock records the current version."
    )
