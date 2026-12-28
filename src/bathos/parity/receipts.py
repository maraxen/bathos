"""Run receipts that ``bth parity ingest`` keeps in the parity store.

A run made by ``parity-run`` is not in any bathos catalog. Its receipt is the only record of it, so
each ingest writes its own file and never rewrites another:
``standalone_runs/<record_id>/<run_id>.json``. Stores written before 0.24.1 hold one
``standalone_runs/<record_id>.json``; it is still read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.store import validate_safe_store_segment

RECEIPTS_DIR = "standalone_runs"


def receipt_paths(store_root: Path, record_id: str) -> list[Path]:
    """The receipt files of one record, the single pre-0.24.1 file first."""
    rid = validate_safe_store_segment(record_id, "record_id")
    root = store_root / RECEIPTS_DIR
    legacy = root / f"{rid}.json"
    paths = [legacy] if legacy.is_file() else []
    return paths + sorted(p for p in (root / rid).glob("*.json") if p.is_file())


def receipt_run_ids(receipt: Mapping[str, Any]) -> list[str]:
    return [
        str(r["id"])
        for r in receipt.get("runs") or ()
        if isinstance(r, Mapping) and r.get("id")
    ]


def read_receipts(store_root: Path, record_id: str) -> list[dict[str, Any]]:
    """Every readable receipt of *record_id*. An unreadable one leaves its runs unknown."""
    out: list[dict[str, Any]] = []
    try:
        paths = receipt_paths(store_root, record_id)
    except (OSError, ValueError):
        return out
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def receipts_by_run(receipts: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """``run_id -> the receipt that brought it``; each run keeps its own anchor."""
    out: dict[str, Mapping[str, Any]] = {}
    for receipt in receipts:
        for run_id in receipt_run_ids(receipt):
            out.setdefault(run_id, receipt)
    return out


def receipt_files_by_run(store_root: Path, record_id: str) -> dict[str, Path]:
    """``run_id -> the file`` of the receipt :func:`receipts_by_run` gives for it."""
    out: dict[str, Path] = {}
    for path in receipt_paths(store_root, record_id):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for run_id in receipt_run_ids(data) if isinstance(data, dict) else ():
            out.setdefault(run_id, path)
    return out


def establish_block(receipts: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The "can and cannot establish" block of the receipts behind a result: the union of their lines."""
    merged: dict[str, Any] = {}
    seen = False
    for receipt in receipts:
        block = receipt.get("what_this_run_can_and_cannot_establish")
        if not isinstance(block, Mapping):
            continue
        if not seen:
            merged, seen = dict(block), True
            continue
        for key, value in block.items():
            have = merged.get(key)
            if isinstance(have, list) and isinstance(value, list):
                merged[key] = have + [line for line in value if line not in have]
            else:
                merged.setdefault(key, value)
    return merged if seen else None


def record_id_of_receipt_path(rel_posix: str) -> tuple[str, str] | None:
    """``(record_id, run_id or "")`` for a store-relative receipt path, else ``None``."""
    match = re.fullmatch(rf"{RECEIPTS_DIR}/([^/]+?)(?:/([^/]+))?\.json", rel_posix)
    return (match[1], match[2] or "") if match else None
