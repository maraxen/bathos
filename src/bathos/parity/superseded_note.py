"""The line that says which superseded runs a result leaves out.

It is derived where it is printed, from the result and from what the store and catalog hold.
Nothing of it is stored, so a result verifies as it did.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

_LISTED = 3
_REASON_CHARS = 120


def superseded_line(
    shown: Mapping[str, Any],
    *,
    parity_store: Path | str | None = None,
    catalog_dir: Path | str | None = None,
    decl_path: Path | str | None = None,
) -> str:
    """One line about the superseded runs of a result or report, or ``""`` when it has none.

    The reason is added when the catalog holds the edge. A failing cell is named only when a
    stored result shows it failing while it counted one of these runs; nothing is said when
    no such result is found.
    """
    ids = set(map(str, shown.get("superseded_run_ids") or ()))
    for cell in shown.get("cells") or ():
        ids.update(map(str, cell.get("superseded_run_ids") or ()))
    if not ids:
        return ""
    listed = ", ".join(sorted(ids)[:_LISTED])
    if len(ids) > _LISTED:
        listed += f" and {len(ids) - _LISTED} more"
    line = f"Superseded runs ({len(ids)}), replaced by later runs: {listed}."
    if reasons := _reasons(ids, catalog_dir):
        line += f" Reason given: {'; '.join(reasons)}."
    record_id = str(shown.get("record_id") or "")
    if failed := _failed_cells(ids, record_id, parity_store, decl_path):
        cells = ", ".join(sorted(failed)[:_LISTED])
        more = f" and {len(failed) - _LISTED} more" if len(failed) > _LISTED else ""
        line += (
            f" An earlier stored result that counted one of them read fail on cell {cells}{more}."
        )
    return line


def superseded_in_stored_results(
    record_id: str, parity_store: Path | str | None, decl_path: Path | str | None
) -> set[str]:
    """Runs that a stored result of this record lists as superseded."""
    ids: set[str] = set()
    for raw in _stored_results(record_id, parity_store, decl_path):
        with suppress(ValueError, TypeError, AttributeError, RecursionError):
            result = json.loads(raw)
            if str(result.get("record_id")) == record_id:
                ids.update(map(str, result.get("superseded_run_ids") or ()))
    return ids


def _reasons(ids: set[str], catalog_dir: Path | str | None) -> list[str]:
    from bathos.parity.grader import _load_run_supersession_edges
    from bathos.parity.supersede import _resolve_catalog_dir

    found: set[str] = set()
    with suppress(Exception):  # the line stands without a reason
        for old, _new, why in _load_run_supersession_edges(_resolve_catalog_dir(catalog_dir)):
            if old in ids and (text := " ".join(str(why).split())):
                if len(text) > _REASON_CHARS:
                    text = text[:_REASON_CHARS] + "..."
                found.add(f'"{text}"')
    return sorted(found)[:_LISTED]


def _failed_cells(
    ids: set[str],
    record_id: str,
    parity_store: Path | str | None,
    decl_path: Path | str | None,
) -> set[str]:
    failed: set[str] = set()
    for raw in _stored_results(record_id, parity_store, decl_path):
        with suppress(ValueError, TypeError, AttributeError, RecursionError):
            result = json.loads(raw)
            if str(result.get("record_id")) != record_id:
                continue
            for cell in result.get("cells") or ():
                counted = set(cell.get("evidence_run_ids") or ())
                counted -= set(cell.get("superseded_run_ids") or ())
                if cell.get("verdict") == "fail" and counted & ids:
                    failed.add(str(cell.get("cell_id"))[:12])
    return failed


def _stored_results(
    record_id: str, parity_store: Path | str | None, decl_path: Path | str | None
) -> list[bytes]:
    """The results the store keeps (registered or imported) and those beside the declaration."""
    from bathos.parity.ledger import KIND_REGISTRATION, read_entries
    from bathos.parity.record_config import discover_record_results
    from bathos.parity.store import require_parity_store, resolve_start_dir

    found: list[bytes] = []
    with suppress(Exception):  # what cannot be read shows nothing
        start = resolve_start_dir(Path(decl_path).parent if decl_path else None)
        store, _ = require_parity_store(explicit=parity_store or None, start_dir=start)
        for entry in read_entries(store.root):
            if entry.kind == KIND_REGISTRATION and entry.record_id == record_id:
                with suppress(Exception):
                    sha = str(json.loads(entry.payload)["result_sha256"]).lower()
                    data = store.get_bytes(sha)
                    if hashlib.sha256(data).hexdigest() == sha:
                        found.append(data)
        for path in sorted((store.root / "results").glob("*.json")):
            with suppress(OSError):
                found.append(path.read_bytes())
    if decl_path:
        # `parity import --out-dir` writes result.json, a name no grade gives.
        beside = {p.resolve() for p in Path(decl_path).parent.glob("*result*.json")}
        with suppress(OSError):
            beside.update(p for _v, p in discover_record_results(Path(decl_path), record_id))
        for path in sorted(beside):
            with suppress(OSError):
                found.append(path.read_bytes())
    return found
