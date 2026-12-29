"""Whether a result file is the one that was registered.

``bth parity register`` puts the sha256 of the result into the hash-chained ledger, and its bytes
into the store. ``--verify`` shows that a result follows from the evidence as it is now; only the
sha256 shows that it is the result that was put on record.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from bathos.parity.history import brought_by_import
from bathos.parity.ledger import (
    KIND_REGISTRATION,
    LEDGER_DIRNAME,
    ParityLedgerEntry,
    readable_entries,
)
from bathos.parity.store import ParityStore


def registered_results(
    store: ParityStore,
    record_id: str,
    decl_sha: str,
    *,
    entries: Iterable[ParityLedgerEntry] | None = None,
    brought: Callable[[Path], bool] | None = None,
) -> list[str]:
    """The sha256 of each result of this declaration registered in this store, oldest first.

    An entry that an import brought is the exporter's. It counts once the record is registered
    here too: that adds no second entry for the same bytes, but rewrites ``registrations/``.
    """
    brought = brought or brought_by_import(store.root)
    meta = store.root / "registrations" / f"{record_id}.json"
    here = ""
    if meta.is_file() and not brought(meta):
        try:
            here = str(json.loads(meta.read_bytes()).get("result_sha256") or "").lower()
        except (OSError, ValueError, AttributeError):
            here = ""
    found: list[str] = []
    for entry in readable_entries(store.root) if entries is None else entries:
        if (
            entry.kind != KIND_REGISTRATION
            or entry.record_id != record_id
            or str(entry.declaration_sha256).lower() != decl_sha.lower()
        ):
            continue
        try:
            payload = json.loads(entry.payload)
        except (TypeError, ValueError):
            continue
        sha = str(payload.get("result_sha256") or "").lower() if isinstance(payload, Mapping) else ""
        own = not brought(store.root / LEDGER_DIRNAME / f"entry_{entry.entry_id}.parquet")
        if sha and (own or sha == here):
            found.append(sha)
    return found


def register_command(
    decl_path: Path | str, result_path: Path | str, store: Path | str, catalog: Any = None
) -> str:
    """The command that registers *result_path*."""
    more = f" --catalog-dir {shlex.quote(str(catalog))}" if catalog else ""
    return (
        f"`bth parity register {shlex.quote(str(decl_path))} --result-path "
        f"{shlex.quote(str(result_path))} --parity-store {shlex.quote(str(store))}{more}`"
    )


def not_registered_note(
    store: ParityStore, registered: list[str], file_sha: str, path: Path | str, register: str
) -> str:
    """What to say of the file at *path* with *file_sha*; ``""`` when it is a registered one."""
    if file_sha in registered:
        return ""
    if not registered:
        return (
            f"{path} is not registered in this store, so nothing shows that it is the result that "
            f"was graded. Register it with {register}"
        )
    sha = registered[-1]
    kept = f" The registered bytes are kept at {store.blob_path(sha)}." if store.has(sha) else ""
    return (
        f"{path} (sha256 {file_sha[:12]}) is not the registered result (sha256 {sha[:12]}): it was "
        f"graded again, or edited, since.{kept} If you graded it again, register it with "
        f"{register}. If not, restore the registered result"
    )
