"""Invariant findings ledger backed by WP02 hash-chained ledger (bathos.parity.ledger)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import cisternal

import bathos
from bathos.parity.ledger import (
    KIND_INVARIANT_FINDING,
    ChainVerdict,
    ParityLedgerEntry,
    ParityLedgerTamperedError,
    append_entry,
    ledger_lock,
    read_entries,
    verify_chain,
)
from bathos.parity.schema import canonical_json


class FindingsLedger:
    """Hash-chained invariant findings ledger built on ``bathos.parity.ledger`` (WP02).

    Every ``record()`` call appends a tamper-evident entry to ``<store_root>/ledger/``
    via :func:`bathos.parity.ledger.append_entry`. When a JSONL projection path is also
    configured (e.g. ``FindingsLedger(Path("findings.jsonl"))``), each entry is mirrored
    with its ``entry_id``, ``entry_hash``, and ``prev_hash`` to that JSONL file.
    """

    def __init__(
        self,
        path: Path,
        *,
        store_root: Path | None = None,
        jsonl_path: Path | None = None,
    ) -> None:
        resolved = Path(path)
        if jsonl_path is not None:
            self.path: Path | None = Path(jsonl_path)
            self.store_root: Path = Path(store_root) if store_root is not None else resolved
        elif resolved.suffix == ".jsonl":
            self.path = resolved
            self.store_root = (
                Path(store_root)
                if store_root is not None
                else resolved.parent / f".{resolved.name}.wp02"
            )
        else:
            self.path = None
            self.store_root = Path(store_root) if store_root is not None else resolved

    def ensure_exists(self) -> None:
        """Ensure the WP02 ledger directory (and optional JSONL file) exist without truncating."""
        (self.store_root / "ledger").mkdir(parents=True, exist_ok=True)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=True)

    def record(self, finding: Mapping[str, Any], *, run_id: str) -> ParityLedgerEntry:
        """Append one finding onto the WP02 hash-chained ledger (and optional JSONL view)."""
        enriched: dict[str, Any] = {**finding, "run_id": run_id}
        finding_sha = hashlib.sha256(canonical_json(enriched).encode("utf-8")).hexdigest()
        record_id = str(
            finding.get("record_id")
            or finding.get("seam_id")
            or finding.get("seam")
            or run_id
        )
        pair_key = str(finding.get("invariant") or "")

        with ledger_lock(self.store_root):
            entry = append_entry(
                self.store_root,
                kind=KIND_INVARIANT_FINDING,
                record_id=record_id,
                declaration_sha256=finding_sha,
                pair_key=pair_key,
                payload=enriched,
            )

        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            projected = {
                **enriched,
                "entry_id": entry.entry_id,
                "entry_hash": entry.entry_hash,
                "prev_hash": entry.prev_hash,
            }
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(projected) + "\n")
                f.flush()
        return entry

    def entries(self) -> list[ParityLedgerEntry]:
        """Return all invariant-finding entries from the WP02 hash-chained ledger."""
        return [e for e in read_entries(self.store_root) if e.kind == KIND_INVARIANT_FINDING]

    def verify(self) -> ChainVerdict:
        """Verify the WP02 hash chain integrity."""
        return verify_chain(self.store_root)

    def reset(self) -> None:
        """Truncate the optional JSONL projection file.

        The underlying WP02 hash-chained ledger is append-only and immutable; if no JSONL
        projection file is configured, resetting raises :class:`ParityLedgerTamperedError`.
        """
        if self.path is None:
            raise ParityLedgerTamperedError(
                f"refusing to reset WP02 findings ledger at {self.store_root}: entries are append-only"
            )
        self.path.write_text("", encoding="utf-8")


@cisternal.tool(registry="bathos.invariants", name="emit_findings")
def emit_findings(
    findings_list: Sequence[Mapping[str, Any]],
    out_path: Path,
    auditor_version: str | None = None,
    *,
    store_root: Path | None = None,
) -> list[ParityLedgerEntry]:
    """Append invariant findings to the WP02 hash-chained ledger (and JSONL view)."""
    with cisternal.span("bathos.invariants.emit_findings", out_path=str(out_path)):
        ver = auditor_version or f"bathos-{bathos.__version__}"
        now = datetime.now(UTC).isoformat()
        run_id = uuid4().hex[:12]
        entries: list[ParityLedgerEntry] = []

        try:
            ledger = FindingsLedger(out_path, store_root=store_root)
            ledger.ensure_exists()
            for f in findings_list:
                record = {
                    "auditor_version": ver,
                    "timestamp": now,
                    "seam_id": f.get("seam"),
                    "invariant": f.get("invariant"),
                    "category": f.get("category"),
                    "status": f.get("status", "FAIL"),
                    "details": f.get("details", {}),
                }
                entries.append(ledger.record(record, run_id=run_id))
        except OSError as e:
            raise RuntimeError(f"Failed to write findings to {out_path}: {e}") from e

        cisternal.emit_event(
            "bathos.invariants.findings_emitted",
            count=len(findings_list),
            auditor_version=ver,
            run_id=run_id,
        )
        return entries
