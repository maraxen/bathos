"""Read from the store what a chained record of 0.24.0 did not keep about its base.

The result is an in-memory copy for a headline or a decision. It must never reach stored or
compared bytes: they would then depend on which machine holds the base.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from bathos.parity.axes import extract_chained_base_axes
from bathos.parity.grader_env import resolve_chained_base_result
from bathos.parity.headline import BASE_HEADLINE_KEYS, base_unknown
from bathos.parity.store import ParityStore, require_parity_store


def _base_result(record: Mapping[str, Any], store_root: Path) -> Mapping[str, Any] | None:
    """The result *record* was chained to, or ``None`` when the store cannot show it."""
    try:
        raw = ParityStore(store_root).get_bytes(str(record.get("record_sha256") or ""))
        declaration = tomllib.loads(raw.decode("utf-8"))
        for ref in declaration.get("reference") or ():
            if ref.get("kind") == "chained_record":
                found = resolve_chained_base_result(ref, store_root)
                return found["result"] if found["status"] == "ok" else None
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return None
    return None


def with_base_gaps(
    record: Mapping[str, Any], store_root: Path | str | None, _seen: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """*record* with its chained base's counts filled in; unchanged when they are already there
    or the store cannot tell."""
    out = dict(record)
    sha = str(record.get("record_sha256") or "")
    if store_root is None or not base_unknown(record) or sha in _seen:
        return out
    base = _base_result(record, Path(store_root))
    if base is None:
        return out
    axes = extract_chained_base_axes(with_base_gaps(base, store_root, _seen | {sha}))
    stored = record.get("chained_base") or (record.get("grade_inputs") or {}).get("chained_base")
    out["chained_base"] = {
        **(stored or {}),
        **{key: axes[key] for key in BASE_HEADLINE_KEYS if key in axes},
    }
    return out


def shown_with_base_gaps(
    record: Mapping[str, Any], parity_store: Path | str | None = None, start_dir: Path | None = None
) -> dict[str, Any]:
    """:func:`with_base_gaps` for text a person reads; unchanged when no store can tell.

    The store is *parity_store*, else the one the record names, else the configured one. A report
    that pinned its headline keeps it, so its badge and its headline never disagree.
    """
    if "headline" in record or not base_unknown(record):
        return dict(record)
    meta = record.get("parity_store")
    named = str(meta.get("path") or "") if isinstance(meta, Mapping) else ""
    if parity_store:
        store_root = Path(parity_store)
    elif named and Path(named).expanduser().is_dir():
        store_root = Path(named).expanduser()
    else:
        try:
            store_root = require_parity_store(explicit=None, start_dir=start_dir)[0].root
        except Exception:
            return dict(record)
    return with_base_gaps(record, store_root)
