"""Durable trust ledger (S3; build seam S3, spec §3.1/§5.1, backlog item 3491).

task_id: 260713_figure-eda-build-dag. This is the promotion state-of-record: the
build seam `bathos.readback.get_trust_state` (S1, item 3482) and
`bathos.readback.list_candidates` were intentional null-stubs pending this module.

Schema (spec §3.1)
-------------------
An append-only ``trust_ledger_record``::

    {run_id, output_path, content_hash, from_state, to_state, attestation_ref,
     amended_at, reason}

Only ``candidate -> promoted`` transitions are ever recorded — this ledger is NOT
the general-purpose ``bathos.compact._AMENDMENTS_TABLE_SCHEMA`` table (that schema
tracks sidecar amendments to a run, an unrelated dead-end for this seam's purposes,
per the dispatch brief). ``trust_state(content_hash)`` is the fold of the ledger,
latest-wins by ``amended_at`` — see :func:`fold_trust_state`.

Durability
----------
Built on the exact same proven substrate as anchors (``bathos.anchor``, gate 2b-A
DE-RISK spike, #3485, merged): a cool-tier immutable Parquet fragment per append
(:func:`write_ledger_fragment`), read back and folded by
:func:`read_ledger_fragments`, and re-ingested into the warm ``trust_ledger`` DuckDB
table on every :func:`bathos.compact.compact` call (:func:`_ingest_ledger_fragments`,
wired into ``compact.py`` the same way ``_ingest_anchor_fragments`` is). Unlike
anchors (which upsert on ``(path, sha256)``), the ledger is genuinely append-only:
every :func:`append_ledger_record` call writes a brand-new fragment with a fresh id,
and re-ingestion is idempotent on that id (skip-if-present), never an update.

The ratchet invariant
---------------------
:func:`graduate_product` is the ONLY function in bathos that appends a
``candidate -> promoted`` record. It independently calls the merged
``bathos.readback.query_attestation`` (S4, backlog #3492) and refuses — raising
:class:`GraduationRefused` — unless a PASS attestation exists for the content_hash
at the requested ``min_strength``. This is spec §5.1 step 4's promise made
mechanical: "nothing reaches ``promoted`` without an evaluator PASS attestation."
The check is independent of whatever ``attestation_ref`` the caller passes in (that
value is recorded for audit purposes only) — a caller cannot bypass the gate by
supplying a plausible-looking but unverified ``attestation_ref``.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from bathos.ledger import AppendOnlyLedger, now_iso

_LEDGER_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS trust_ledger (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    output_path TEXT,
    content_hash TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    attestation_ref TEXT,
    amended_at TEXT NOT NULL,
    reason TEXT
)
"""

_LEDGER_FRAGMENTS_DIRNAME = "ledger"

_LEDGER_COLUMNS = (
    "id",
    "run_id",
    "output_path",
    "content_hash",
    "from_state",
    "to_state",
    "attestation_ref",
    "amended_at",
    "reason",
)

_LEDGER_FRAGMENT_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("run_id", pa.string()),
        pa.field("output_path", pa.string()),
        pa.field("content_hash", pa.string()),
        pa.field("from_state", pa.string()),
        pa.field("to_state", pa.string()),
        pa.field("attestation_ref", pa.string()),
        pa.field("amended_at", pa.string()),
        pa.field("reason", pa.string()),
    ]
)


class GraduationRefused(RuntimeError):
    """Raised by :func:`graduate_product` when the ratchet invariant is not met:
    no PASS attestation exists for the content_hash (at the requested
    ``min_strength``). No ledger record is appended when this is raised."""


def _now_iso() -> str:
    return now_iso()


@dataclass(frozen=True)
class TrustLedgerRecord:
    """One append-only ledger entry: a ``from_state -> to_state`` transition for a
    product identified by ``content_hash`` (spec §3.1)."""

    content_hash: str
    from_state: str
    to_state: str
    run_id: str | None = None
    output_path: str | None = None
    attestation_ref: str | None = None
    reason: str | None = None
    amended_at: str = field(default_factory=_now_iso)
    id: str = field(default_factory=lambda: str(uuid.uuid4()))


def _ledger_fragments_dir(catalog_dir: Path | str) -> Path:
    return _LEDGER.fragments_dir(catalog_dir)


def _connect(catalog_dir: Path | str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(Path(catalog_dir) / "bathos.db"))
    con.execute(_LEDGER_TABLE_SCHEMA)
    return con


def _record_from_values(values: Mapping[str, Any]) -> TrustLedgerRecord:
    return TrustLedgerRecord(
        id=values["id"],
        run_id=values["run_id"],
        output_path=values["output_path"],
        content_hash=values["content_hash"],
        from_state=values["from_state"],
        to_state=values["to_state"],
        attestation_ref=values["attestation_ref"],
        amended_at=values["amended_at"],
        reason=values["reason"],
    )


_LEDGER: AppendOnlyLedger[TrustLedgerRecord] = AppendOnlyLedger(
    table_name="trust_ledger",
    fragments_dirname=_LEDGER_FRAGMENTS_DIRNAME,
    fragment_prefix="ledger",
    pk_col="id",
    order_col="amended_at",
    columns=_LEDGER_COLUMNS,
    fragment_schema=_LEDGER_FRAGMENT_SCHEMA,
    runlog_kind="trust_ledger.recorded",
    telemetry_prefix="trust_ledger",
    connect_fn=_connect,
    record_from_values=_record_from_values,
    append_event_fields=lambda r: {
        "content_hash": r.content_hash,
        "from_state": r.from_state,
        "to_state": r.to_state,
        "attestation_ref": r.attestation_ref,
    },
)


def write_ledger_fragment(record: TrustLedgerRecord, catalog_dir: Path | str) -> None:
    """Write an immutable cool-tier Parquet fragment for one ledger record.

    Mirrors ``bathos.anchor.write_anchor_fragment`` exactly: one fragment per
    record, atomic tmp-write + POSIX rename. Unlike anchor fragments (keyed by a
    fresh id because the *warm* row upserts on (path, sha256)), ledger fragments
    are keyed by the record's own id and are NEVER superseded on read-back — the
    ledger is append-only by design; :func:`fold_trust_state` (not this write path)
    is what resolves "latest" for a given content_hash.
    """
    _LEDGER.write_fragment(record, catalog_dir)


def read_ledger_fragments(catalog_dir: Path | str) -> list[TrustLedgerRecord]:
    """Read every cool-tier ledger fragment, unfolded (full history, no latest-wins
    collapse — this is the append-only read path used by compact-time re-ingestion
    and by tests asserting append-only-ness). See :func:`fold_trust_state` for the
    latest-wins query path."""
    return _LEDGER.read_fragments(catalog_dir)


def _insert_warm_row(record: TrustLedgerRecord, catalog_dir: Path | str) -> None:
    _LEDGER.insert_warm_row(record, catalog_dir)


def append_ledger_record(
    record: TrustLedgerRecord, catalog_dir: Path | str, *, cwd: Path | None = None
) -> TrustLedgerRecord:
    """Durably append one ledger record: cool-tier fragment (durable, survives
    ``compact(force_rebuild=True)``) + warm-tier row (disposable, re-derived from
    cool fragments on every compact via :func:`_ingest_ledger_fragments`).

    This is the single write path both :func:`graduate_product` and tests use —
    there is no separate "plain, non-durable" variant for the ledger (unlike
    ``bathos.anchor``'s ``CatalogAnchorStore``/``DurableAnchorStore`` split):
    promotion state-of-record must always be durable, by definition of what it is.

    AC-25: behind the runlog flag, emits `trust_ledger.recorded` instead of the
    fragment + warm-row writes; flag off performs only those legacy writes,
    unchanged. `cwd` resolves the runlog project/root when the flag is on
    (defaults to `Path.cwd()` via `resolve_log_root`).
    """
    return _LEDGER.append_record(record, catalog_dir, cwd=cwd)


def latest_ledger_record(catalog_dir: Path | str, content_hash: str) -> TrustLedgerRecord | None:
    """Return the latest-by-``amended_at`` ledger record for ``content_hash``, or
    ``None`` if no record exists. This is the full-record counterpart to
    :func:`fold_trust_state`, which returns only the folded ``to_state`` string."""
    return _LEDGER.latest_record_log_aware(catalog_dir, [("content_hash", content_hash)])


def fold_trust_state(catalog_dir: Path | str, content_hash: str) -> str | None:
    """Fold the ledger for ``content_hash``, latest-wins by ``amended_at``.

    Returns the latest ``to_state`` (currently always ``"promoted"`` — the ledger
    only ever records promotions, spec §3.1), or ``None`` if no ledger record
    exists for this content_hash at all (the caller, ``bathos.readback.get_trust_state``,
    is responsible for distinguishing "no ledger record" from "unknown product" vs.
    "candidate product" — this function only answers the ledger's own question).
    """
    latest = latest_ledger_record(catalog_dir, content_hash)
    return latest.to_state if latest is not None else None


@dataclass(frozen=True, slots=True)
class _ValidityCheckResult:
    """Internal result of read-only validity and acknowledgment checks."""

    refusal_kind: str | None = None  # "hidden" | "suspect" | "unverifiable" | None
    reason: str = ""
    refusal_run_id: str | None = None
    refusal_reason: str | None = None
    ack_suspect_runs: tuple[str, ...] = ()
    ack_unverifiable_runs: tuple[str, ...] = ()
    existing: TrustLedgerRecord | None = None


def _check_validity_eligibility(
    catalog_dir: Path | str,
    content_hash: str,
    *,
    run_id: str | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
) -> _ValidityCheckResult:
    """Inspect validity of producing runs for *content_hash* without writing to disk."""
    producing_run_ids: set[str] = set()
    if run_id:
        producing_run_ids.add(run_id)
    existing = latest_ledger_record(catalog_dir, content_hash)
    if existing is not None and existing.run_id:
        producing_run_ids.add(existing.run_id)
    from bathos.readback import _find_all_runs_with_output_sha256

    for pid in _find_all_runs_with_output_sha256(catalog_dir, content_hash):
        producing_run_ids.add(pid)

    ack_suspect_runs: list[str] = []
    ack_unverifiable_runs: list[str] = []

    if producing_run_ids:
        from bathos.validity import resolve_validity

        ordered_ids = sorted(producing_run_ids)
        v_map = resolve_validity(ordered_ids, catalog_dir)
        if all(v_map.get(rid) and v_map[rid].is_hidden for rid in ordered_ids):
            return _ValidityCheckResult(
                refusal_kind="hidden",
                reason=(
                    f"graduate_product refused: all producing runs ({ordered_ids}) are hidden. "
                    "Cannot graduate a product with void/affected/superseded/archived provenance."
                ),
                existing=existing,
            )
        for rid in sorted(v_map):
            v = v_map[rid]
            if v.is_hidden:
                continue
            if v.state == "suspect":
                if not ack_suspect.strip():
                    return _ValidityCheckResult(
                        refusal_kind="suspect",
                        reason=(
                            f"graduate_product refused: producing run {rid} is suspect: {v.reason or ''}. "
                            "Pass --ack-suspect '<reason>' to acknowledge."
                        ),
                        refusal_run_id=rid,
                        refusal_reason=v.reason,
                        existing=existing,
                    )
                ack_suspect_runs.append(rid)
            elif v.state == "unverifiable":
                if not ack_unverifiable.strip():
                    return _ValidityCheckResult(
                        refusal_kind="unverifiable",
                        reason=(
                            f"graduate_product refused: producing run {rid} is unverifiable: {v.reason or ''}. "
                            "Pass --ack-unverifiable '<reason>' to acknowledge."
                        ),
                        refusal_run_id=rid,
                        refusal_reason=v.reason,
                        existing=existing,
                    )
                ack_unverifiable_runs.append(rid)

    return _ValidityCheckResult(
        ack_suspect_runs=tuple(ack_suspect_runs),
        ack_unverifiable_runs=tuple(ack_unverifiable_runs),
        existing=existing,
    )


def check_graduation_eligibility(
    catalog_dir: Path | str,
    content_hash: str,
    *,
    min_strength: str | None = None,
    run_id: str | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
) -> tuple[bool, str, dict[str, Any] | None]:
    """Check whether ``content_hash`` is eligible for graduation without side effects.

    Pure read-only counterpart to :func:`graduate_product`: evaluates producing-run
    validity (hidden / unacknowledged suspect or unverifiable runs) and verifies a
    qualifying PASS attestation via ``bathos.readback.query_attestation``. Performs
    zero DuckDB, Parquet, or acknowledgment writes.

    Returns:
        ``(eligible, reason, attestation_dict_or_none)``. When eligible is ``True``,
        ``reason == "ok"`` and the third element is the matching attestation dict.
    """
    validity = _check_validity_eligibility(
        catalog_dir,
        content_hash,
        run_id=run_id,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
    )
    if validity.refusal_kind is not None:
        return False, validity.reason, None

    from bathos.readback import query_attestation

    attestation = query_attestation(catalog_dir, content_hash, min_strength=min_strength)
    if attestation is None:
        return (
            False,
            f"no PASS attestation found for content_hash={content_hash!r} (min_strength={min_strength!r})",
            None,
        )
    return True, "ok", attestation


def graduate_product(
    catalog_dir: Path | str,
    content_hash: str,
    attestation_ref: str,
    *,
    min_strength: str | None = None,
    run_id: str | None = None,
    output_path: str | None = None,
    reason: str | None = None,
    ack_suspect: str = "",
    ack_unverifiable: str = "",
) -> TrustLedgerRecord:
    """Graduate a product from ``candidate`` to ``promoted``. The ONLY function in
    bathos that appends a promotion record — enforces the ratchet invariant.

    Independently calls ``bathos.readback.query_attestation(catalog_dir,
    content_hash, min_strength)`` (S4, backlog #3492) and refuses to append
    anything unless it returns a PASS-verdict attestation. This check does not
    trust the caller-supplied ``attestation_ref`` — it re-derives PASS-ness from
    the attestation store every time, so a caller cannot promote by supplying a
    plausible but unverified reference.

    Args:
        catalog_dir: Path to the bathos catalog root.
        content_hash: Content hash of the product to graduate.
        attestation_ref: Caller-supplied reference recorded on the ledger entry
            for audit purposes (e.g. the attestation's own sha256 from a prior
            ``query_attestation`` call). NOT itself trusted as proof — see above.
        min_strength: Minimum attestation strength required, ``"oracle_match"`` or
            ``"repro_floor"``; ``None`` = either strength qualifies (passed through
            to ``query_attestation``).
        run_id: Optional run_id to record on the ledger entry.
        output_path: Optional output_path to record on the ledger entry.
        reason: Optional free-form reason/justification to record.
        ack_suspect: Non-empty rationale if producing run is suspect.
        ack_unverifiable: Non-empty rationale if producing run is unverifiable.

    Returns:
        The appended :class:`TrustLedgerRecord` (``from_state="candidate"``,
        ``to_state="promoted"``).

    Raises:
        GraduationRefused: If no PASS attestation (at the requested min_strength)
            exists for ``content_hash``, or if all producing runs are hidden.
    """
    validity = _check_validity_eligibility(
        catalog_dir,
        content_hash,
        run_id=run_id,
        ack_suspect=ack_suspect,
        ack_unverifiable=ack_unverifiable,
    )
    if validity.refusal_kind == "hidden":
        raise GraduationRefused(validity.reason)
    if validity.refusal_kind == "suspect":
        from bathos.errors import ResultSuspectUnacknowledgedError

        raise ResultSuspectUnacknowledgedError(
            validity.reason,
            run_id=validity.refusal_run_id,
            reason=validity.refusal_reason,
        )
    if validity.refusal_kind == "unverifiable":
        from bathos.errors import ResultUnverifiableUnacknowledgedError

        raise ResultUnverifiableUnacknowledgedError(
            validity.reason,
            run_id=validity.refusal_run_id,
            reason=validity.refusal_reason,
        )

    if validity.ack_suspect_runs or validity.ack_unverifiable_runs:
        from bathos.index import record_acknowledgment

        for rid in validity.ack_suspect_runs:
            record_acknowledgment(
                catalog_dir,
                kind="validity.acknowledged",
                entity_type="product",
                entity_id=content_hash,
                run_ids=[rid],
                surface="graduate_product",
                reason=ack_suspect.strip(),
            )
        for rid in validity.ack_unverifiable_runs:
            record_acknowledgment(
                catalog_dir,
                kind="validity.acknowledged",
                entity_type="product",
                entity_id=content_hash,
                run_ids=[rid],
                surface="graduate_product",
                reason=ack_unverifiable.strip(),
            )

    if validity.existing is not None and validity.existing.to_state == "promoted":
        return validity.existing

    from bathos.readback import query_attestation

    attestation = query_attestation(catalog_dir, content_hash, min_strength=min_strength)
    if attestation is None:
        raise GraduationRefused(
            f"graduate_product refused: no PASS attestation found for "
            f"content_hash={content_hash!r} (min_strength={min_strength!r}) — the "
            "ratchet invariant requires an evaluator PASS attestation before a "
            "candidate -> promoted graduation. Nothing was appended to the ledger."
        )

    record = TrustLedgerRecord(
        content_hash=content_hash,
        from_state="candidate",
        to_state="promoted",
        run_id=run_id,
        output_path=output_path,
        attestation_ref=attestation_ref,
        reason=reason,
    )
    return append_ledger_record(record, catalog_dir)
