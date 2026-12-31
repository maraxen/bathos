"""Grader core checks and the read-only context for context-taking overlay hooks (WP05a, spec 261123 §3.11.2).

This module owns the WP05a check codes G03, G05, G16 and G20. It also defines :class:`GradeContext`,
the read-only view a context-taking hook receives. The ledger is read once per grade, bounded by the
high-water mark recorded in the result, so ``grade --verify`` replays the same inputs after later
appends.

Everything here reads; nothing writes the parity store or the ledger.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from bathos.parity.judgement import judgement_root
from bathos.parity.ledger import (
    KIND_DECLARATION,
    ParityLedgerEntry,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.run_order import (
    BEFORE,
    FLAG_ORDER_UNKNOWN,
    UNKNOWN,
    entry_registered_before,
    run_vs_entry,
)
from bathos.schema import Run

#: Check codes owned by this module (activated in grader.py through ``RING1_PART_A_ACTIVE_G_CODES``).
OWNED_G_CODES: frozenset[str] = frozenset({"G03", "G05", "G16", "G20"})


@dataclass(frozen=True)
class GradeContext:
    """Read-only inputs for a context-taking overlay hook.

    ``ledger_entries`` holds the parity ledger entries at or below ``ledger_high_water_mark``; it is
    empty when the mark is ``None``. ``runs_by_id`` is a read-only view of the runs the grade loaded.
    ``catalog_dir``, ``portable_context``, ``validity_by_id``, ``nc_run_ids_by_use``, and
    ``evaluation_cell_ids`` expose grade context cleanly to hooks (WP21b/WP16);
    ``supplementary_results`` / ``checks_admissibility`` / ``supplementary`` collect hook outputs.
    """

    record_id: str
    store_root: Path
    ledger_high_water_mark: str | None
    ledger_entries: tuple[ParityLedgerEntry, ...]
    runs_by_id: Mapping[str, Run] = field(default_factory=lambda: MappingProxyType({}))
    #: The runs whose earliest start is the record's "results exist" instant (debt 4439).
    results_runs: tuple[Run, ...] = ()
    catalog_dir: Path | None = None
    portable_context: Any = None
    validity_by_id: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    nc_run_ids_by_use: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    #: ``{file stem of a control: its run}`` where that is not the control recorded last.
    nc_run_ids_by_control: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    evaluation_cell_ids: tuple[str, ...] | None = None
    supplementary_results: dict[str, Any] = field(default_factory=dict, compare=False)
    checks_admissibility: list[dict[str, Any]] = field(default_factory=list, compare=False)
    supplementary: list[dict[str, Any]] = field(default_factory=list, compare=False)


#: G05 (owner ruling 2026-12-01): a run is evidence only if its epistemic class is confirmatory AND its
#: stored stage is one of CONFIRMATORY_STAGES. ``legacy`` does not count.
CONFIRMATORY_CLASSES: frozenset[str] = frozenset({"confirmatory"})
#: The stored ``Run.stage_name`` (coerced by the sidecar parser) must be one of these. An unrecognised
#: stage name (``pilot``, a typo) resolves to the confirmatory class but is stored as ``exploration``.
CONFIRMATORY_STAGES: frozenset[str] = frozenset({"validation", "ablation", "production"})

#: Flags a run carries when it is not evidence. Each names the failed check.
FLAG_UNANCHORED = "ordering_unanchored"
FLAG_BEFORE_ANCHOR = "ordering_before_anchor"
FLAG_NON_CONFIRMATORY = "non_confirmatory_run"
FLAG_STAGE_NOT_CONFIRMATORY = "stage_not_confirmatory"
#: Diagnostic only, never a verdict change: the run cites a declaration version other than the one graded.
#: It is evidence for that other version, so it is left out of this version's pooling.
FLAG_OTHER_VERSION = "ordering_other_version"


@dataclass(frozen=True)
class RunOrdering:
    """G03 and G05 for one run. ``flags`` is empty when the run is evidence.

    ``cited_sha`` is the run row's ``declaration_blob_sha256`` (the version the run cites), or ``None``.
    """

    run_id: str
    cited_sha: str | None
    flags: tuple[str, ...] = ()

    @property
    def is_evidence(self) -> bool:
        return not self.flags


def _aware(value: datetime | str) -> datetime:
    """A UTC-aware datetime from a run timestamp (datetime) or a ledger ``appended_at`` (ISO text)."""
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def declaration_entries_by_sha(context: GradeContext) -> dict[str, ParityLedgerEntry]:
    """The record's declaration entries visible at the grade's mark, keyed by declaration sha.

    A sha appears once in practice (``declare`` does not append a version it already holds). If a
    sha were repeated, the first entry is the one that anchors it.
    """
    out: dict[str, ParityLedgerEntry] = {}
    for entry in context.ledger_entries:
        if entry.kind == KIND_DECLARATION and entry.record_id == context.record_id:
            out.setdefault(entry.declaration_sha256, entry)
    return out


def classify_run(
    run: Run,
    entries_by_sha: Mapping[str, ParityLedgerEntry],
    ledger: Mapping[str, ParityLedgerEntry] | None = None,
    store_root: Path | str | None = None,
) -> RunOrdering:
    """G03 (ordering on the ledger) and G05 (confirmatory class) for one run, confirmatory mode only.

    G03: the run cites a declaration version whose ledger entry is visible at the grade's mark, and
    the run started at or after that entry was appended. The ledger position the run read at launch
    (*ledger*, by entry id) decides that; without one the two timestamps do, unless either side saw
    its clock step (:mod:`bathos.parity.run_order`). Otherwise it is not evidence. No committer
    time is compared. G05: the run's epistemic class is confirmatory and its stored
    stage is validation, ablation or production (two distinct flags).

    Tie rule: ``<`` flags only a run strictly earlier than the entry, so a run at the entry's exact
    instant is evidence. :func:`registered_declaration_sha` uses ``>=`` (the opposite tie) on purpose.
    """
    flags: list[str] = []
    cited = run.declaration_blob_sha256 or None
    entry = entries_by_sha.get(cited) if cited else None
    if entry is None:
        flags.append(FLAG_UNANCHORED)
    else:
        order = run_vs_entry(run, entry, ledger, store_root)
        if order.value == BEFORE:
            flags.append(FLAG_BEFORE_ANCHOR)
        elif order.value == UNKNOWN:
            flags.append(FLAG_ORDER_UNKNOWN)
    if run.epistemic_class not in CONFIRMATORY_CLASSES:
        flags.append(FLAG_NON_CONFIRMATORY)
    if run.stage_name not in CONFIRMATORY_STAGES:
        flags.append(FLAG_STAGE_NOT_CONFIRMATORY)
    return RunOrdering(run_id=run.id, cited_sha=cited, flags=tuple(flags))


def first_result_start(runs: Sequence[Run]) -> datetime | None:
    """The earliest start among the runs that a record's cells cite (§3.17.1 clock, evidence runs only).

    The caller passes every run the record's manifests and declared cell runs name, before any
    ``evidence_run_ids`` filter. Pilot runs (§3.17.1: results exist once an evidence OR pilot run has
    started) are not enumerated: the catalogue has no keyed query for the runs that name a record (a
    sha-keyed scan would be a full runs-table scan, index backend only), so the clock reads from evidence
    runs only (the grade records ``registration_basis``).
    """
    starts = [_aware(r.timestamp) for r in runs]
    return min(starts) if starts else None


def registered_declaration_sha(
    context: GradeContext,
    *,
    results_start: datetime | None,
    first_has_prior_runs: bool,
    runs: Sequence[Run] | None = None,
) -> str | None:
    """The registered declaration's sha (§3.17.3): the latest version anchored before results exist.

    ``None`` when the first declaration carries non-empty ``prior_runs`` (results existed at its
    first declaration), or when no version was anchored before the first result.

    Tie rule: a version stamped at exactly ``results_start`` is NOT registered (``>=`` skips it), so a
    result that begins at the instant of an amendment is not credited to it. G03 (:func:`classify_run`)
    uses the opposite tie: a run starting at exactly its entry's instant IS evidence (``<`` flags
    only a strictly earlier run). The two differ on purpose and are conservative in each direction.
    """
    if first_has_prior_runs:
        return None
    chosen: str | None = None
    for entry in context.ledger_entries:
        if entry.kind != KIND_DECLARATION or entry.record_id != context.record_id:
            continue
        if runs is not None:
            ledger = {e.entry_id: e for e in context.ledger_entries}
            if not entry_registered_before(entry, runs, ledger, context.store_root):
                continue
        elif results_start is not None and _aware(entry.appended_at) >= results_start:
            continue
        chosen = entry.declaration_sha256
    return chosen


def prior_records_from_ledger(context: GradeContext, declaration: Mapping[str, Any]) -> int:
    """``prior_records_on_pair`` (§3.17.1) counted from the ledger view bounded at the grade's mark.

    The count is the other records whose declaration entries share this declaration's pair identity.
    An empty implementation repository means no pair, and counts as zero. Reading only the bounded view
    keeps ``--verify`` stable when a later declaration lands on the same pair.
    """
    key = pair_identity_key(declaration)
    if not key[0]:
        return 0
    pair = pair_key_string(key)
    return len(
        {
            e.record_id
            for e in context.ledger_entries
            if e.kind == KIND_DECLARATION and e.pair_key == pair and e.record_id != context.record_id
        }
    )


def unprobed_assumption_ids(declaration: Mapping[str, Any]) -> list[str]:
    """Ids of the load-bearing ``[[assumption]]`` entries whose status is ``unprobed`` (spec §3.16).

    Read in declaration order. A non-table entry is skipped here: G01 refuses it at validation.
    """
    out: list[str] = []
    raw = declaration.get("assumption", [])
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("load_bearing") is True and entry.get("status") == "unprobed":
            out.append(str(entry.get("id", "")))
    return out


def g20_overlays(declaration: Mapping[str, Any]) -> list[str]:
    """The ``rests_on_unprobed:<id>`` overlays that every citing cell carries (G20, spec §3.16).

    The assumption block names no cells, so a load-bearing record-level assumption is cited by every
    planned cell of the record.
    """
    return [f"rests_on_unprobed:{aid}" for aid in unprobed_assumption_ids(declaration)]


#: The verdict-altering flag G16 sets on a cell whose judgement is missing (spec §3.11.2).
FLAG_JUDGEMENT_MISSING = "judgement_missing"


def judgement_bearing_blocks(declaration: Mapping[str, Any]) -> dict[tuple[str, str], str | None]:
    """The judgement-bearing blocks of a declaration, keyed by ``(kind, id)``.

    Kinds are ``use`` (every ``[[use]]``), ``tolerance`` (an ``owner_stated`` ``[[tolerance]]``, §3.9) and
    ``waiver`` (every ``[[waiver]]``, §3.10, keyed by position).
    The value is the block's ``judgement_id``, or ``None`` when it is absent or empty.
    """
    out: dict[tuple[str, str], str | None] = {}
    for kind, name in (("use", "use"), ("tolerance", "tolerance")):
        raw = declaration.get(name, [])
        if not isinstance(raw, list):
            continue
        for block in raw:
            if not isinstance(block, Mapping) or "id" not in block:
                continue
            if kind == "tolerance" and block.get("basis") != "owner_stated":
                continue
            jid = block.get("judgement_id")
            out[(kind, str(block["id"]))] = jid.strip() if isinstance(jid, str) and jid.strip() else None
    # [[waiver]] carries a required judgement_id (schema.py:1110-1111; spec §3.10). A waiver has no id, so
    # it is keyed by its position. No cell takes the flag from a waiver: the grader does not yet match a
    # waiver's ``cell_selector`` to cells (no code defines its semantics), so a waiver with no record is
    # reported in this set and is not applied to a cell verdict.
    waivers = declaration.get("waiver", [])
    if isinstance(waivers, list):
        for idx, block in enumerate(waivers):
            if not isinstance(block, Mapping):
                continue
            jid = block.get("judgement_id")
            out[("waiver", str(idx))] = jid.strip() if isinstance(jid, str) and jid.strip() else None
    return out


def judgement_ids_upto(store_root: Path | str, mark: str | None) -> frozenset[str]:
    """The ids of the judgement records at or below the recorded judgement mark.

    A judgement is one entry in the judgement chain; its ``record_id`` is the judgement id. ``None``
    means the chain was empty at grade time.

    PRESENCE ONLY. G16 (§3.11.2) requires that a judgement record *exists* for each judgement-bearing
    block. This lookup checks nothing else: not the record's step, not its actor, not supersession, not
    chain integrity. ``bathos.parity.judgement.validate_recorded_judgement`` does those checks, but it
    needs a ``step`` (from the block kind) and a ``not_actor`` (the actor whose judgement must differ, which
    G21 derives from the run that wrote our side's test). G16 has no ``not_actor``, so it does not call it.
    """
    if mark is None:
        return frozenset()
    return frozenset(e.record_id for e in read_entries(judgement_root(store_root), up_to=mark))


def missing_judgements(
    declaration: Mapping[str, Any], judgement_ids: frozenset[str]
) -> frozenset[tuple[str, str]]:
    """The judgement-bearing blocks with no judgement record (G16). A missing ``judgement_id`` counts too."""
    return frozenset(
        key
        for key, jid in judgement_bearing_blocks(declaration).items()
        if jid is None or jid not in judgement_ids
    )


def ledger_entries_upto(store_root: Path | str, mark: str | None) -> tuple[ParityLedgerEntry, ...]:
    """Parity ledger entries at or below *mark*, in append order.

    A ``None`` mark means the ledger was empty when the grade ran, so nothing is read. It must not
    fall through to :func:`read_entries`, which reads every entry when no bound is given.
    """
    if mark is None:
        return ()
    return tuple(read_entries(store_root, up_to=mark))


def build_grade_context(
    *,
    record_id: str,
    store_root: Path | str,
    ledger_high_water_mark: str | None,
    runs_by_id: Mapping[str, Run],
    catalog_dir: Path | str | None = None,
    portable_context: Any = None,
    validity_by_id: Mapping[str, Any] | None = None,
    nc_run_ids_by_use: Mapping[str, Sequence[str]] | None = None,
    evaluation_cell_ids: Sequence[str] | None = None,
    nc_run_ids_by_control: Mapping[str, str] | None = None,
) -> GradeContext:
    """Assemble the read-only context for one grade."""
    frozen_nc = (
        MappingProxyType({str(k): tuple(str(r) for r in v) for k, v in nc_run_ids_by_use.items()})
        if nc_run_ids_by_use is not None
        else MappingProxyType({})
    )
    return GradeContext(
        record_id=record_id,
        store_root=Path(store_root),
        ledger_high_water_mark=ledger_high_water_mark,
        ledger_entries=ledger_entries_upto(store_root, ledger_high_water_mark),
        runs_by_id=MappingProxyType(dict(runs_by_id)),
        catalog_dir=Path(catalog_dir) if catalog_dir is not None else None,
        portable_context=portable_context,
        validity_by_id=MappingProxyType(dict(validity_by_id)) if validity_by_id is not None else MappingProxyType({}),
        nc_run_ids_by_use=frozen_nc,
        nc_run_ids_by_control=MappingProxyType(dict(nc_run_ids_by_control or {})),
        evaluation_cell_ids=tuple(str(c) for c in evaluation_cell_ids) if evaluation_cell_ids is not None else None,
    )
