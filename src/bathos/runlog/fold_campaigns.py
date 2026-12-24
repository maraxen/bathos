"""The campaign fold (spec "Fold rules" / "Campaign-derived values", AC-17's
BC-6/BC-7/BC-9, AC-22, AC-26's postmortem/campaign interaction).

Folds one campaign entity's events, plus its members' full run histories,
into a `(campaigns row, [campaign_runs rows])` pair shaped like the legacy
warm tables `link_cool_runs_to_campaigns` (`campaigns.py:414-521`) produces on
a full rebuild -- the canonical reference state "Fold rules" names for AC-17.

Scope (delivery step 3, wave b): the inputs this module is handed are already
gathered by the caller (`bathos.runlog.ingest._compute_campaign_fold`) --
this module is a pure function of those events, no database or filesystem
access, mirroring `fold_runs.fold_run`'s own purity so it can be called
identically by ingest and (later) the read path.

Spec-ambiguity call, noted rather than resolved by redesign: the spec lists
`stopping_threshold` as clock-skew-sensitive ("every field set by ...
`campaign.threshold_set`"), which would suggest folding it as an ordinary
general field. But the very same "Fold rules" section also states the
`stopping_threshold` DERIVED COLUMN gets "no event: derived by the campaign
fold" (Authoritative-writes table), and "the threshold lock is computed as
today" (`campaigns.py:414-521`), which always re-derives it from the current
membership's sidecars in start-time order, never by reading back a
previously-stored value. Re-deriving fresh from the member walk on every fold
call -- rather than seeding it from the latest `campaign.threshold_set`
event -- is also the only reading consistent with the architecture's central
invariant (AC-1/AC-20): the fold is a pure, arrival-order-independent
function of the *complete* event multiset, never "apply new events on top of
a stored value". `campaign.threshold_set` events are therefore folded for
provenance/audit only (they exist so AC-25's "every write site has an event"
holds) and play no role in this module's own `stopping_threshold` output.
"""

from __future__ import annotations

import json
import math
from typing import Any

from bathos.runlog.fold_merge import dedup_import_snapshots, import_precedence_key, is_empty
from bathos.runlog.fold_runs import fold_run
from bathos.schema import run_failed_reason
from bathos.sidecar import EPISTEMIC_OUTCOME_LABELS

_INTERNAL_METADATA_KEYS = frozenset(
    {
        "requires_waiver",
        "derived_from_observation",
        "holdout",
        "holdout_verified",
        "sanity_check",
        "outcome_values",
        "run_label",
        "metadata",
    }
)


def _parse_metadata_dict(raw_meta: object) -> dict[str, Any]:
    if isinstance(raw_meta, dict):
        return raw_meta
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _extract_numeric_outcome_values(result: object) -> dict[str, int | float]:
    """Mirror `runner.extract_numeric_outcome_values` without importing `runner`."""
    if not isinstance(result, dict):
        return {}
    extracted: dict[str, int | float] = {}

    def _walk(obj: dict[str, Any], prefix: str = "") -> None:
        for key, val in obj.items():
            if not prefix and key in _INTERNAL_METADATA_KEYS:
                continue
            dotted = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(val, dict):
                _walk(val, dotted)
            elif isinstance(val, bool):
                continue
            elif isinstance(val, int) or (isinstance(val, float) and math.isfinite(val)):
                extracted[dotted] = val

    _walk(result)
    return extracted


def _extract_run_result_values(run_events: list[dict]) -> dict[str, int | float] | None:
    """Extract numeric result_values from a run's `run.finished` / `run.imported` metadata."""
    if not run_events:
        return None
    events = dedup_import_snapshots(run_events)
    finished = sorted(
        (ev for ev in events if ev.get("kind") == "run.finished"),
        key=lambda ev: (1 if ev.get("origin", "live") == "live" else 0, ev.get("ts", ""), ev.get("eid", "")),
        reverse=True,
    )
    imported = sorted(
        (ev for ev in events if ev.get("kind") == "run.imported"),
        key=import_precedence_key,
    )
    for ev in (*finished, *imported):
        raw_meta = (ev.get("data") or {}).get("metadata")
        parsed = _parse_metadata_dict(raw_meta)
        if not parsed:
            continue
        extracted = _extract_numeric_outcome_values(parsed)
        if not extracted and isinstance(parsed.get("outcome_values"), dict):
            nested_vals = parsed["outcome_values"].get("values")
            if isinstance(nested_vals, dict):
                extracted = _extract_numeric_outcome_values(nested_vals)
        if extracted:
            return extracted
    return None

NEUTRAL_OUTCOMES = frozenset({"error", "unknown", None, ""}) | EPISTEMIC_OUTCOME_LABELS

# Direct campaign-entity kinds folded as ordinary general fields (spec
# "Clock-skew-sensitive results": "every field set by campaign.updated,
# campaign.threshold_set, campaign.claim_bound, campaign.claim_bypassed").
# `campaign.threshold_set` is deliberately EXCLUDED -- see module docstring.
_GENERAL_CAMPAIGN_KINDS = frozenset(
    {
        "campaign.created",
        "campaign.claim_bound",
        "campaign.claim_bypassed",
        "campaign.concluded",
    }
)

# Bookkeeping keys the legacy importer adds to a `campaign.imported` event's
# `data` alongside the campaign row's own fields (spec "Imported history"):
# never real campaign columns, so never let them enter the folded row.
_IMPORT_BOOKKEEPING_KEYS = frozenset(
    {"source_class", "source_locator", "source_sha256", "canon", "snapshot"}
)


def _tie_key(ev: dict) -> tuple[str, str]:
    return (ev.get("ts", ""), ev.get("eid", ""))


def _stage1_campaign_import_merge(imported_events: list[dict]) -> dict[str, Any]:
    """Stage 1 of the two-stage fold for campaigns (spec "Fold rules": "its
    `*.imported` events merge into a base state by the import merge rule"):
    merge every `campaign.imported` event's fields by source-class
    precedence then (ts, eid), keeping the first NON-EMPTY value per field
    ("Import merge (stage 1)"). Unlike the run fold's `GENERAL_FIELDS` (a
    fixed tuple), a `campaign.imported` event's `data` IS the legacy
    campaign row verbatim (whatever columns that source has), so this walks
    the events' own keys rather than a separate field list -- exactly
    mirroring `_general_merge`'s existing dynamic-key approach for live
    events, just precedence-ordered instead of (ts, eid)-ordered and
    filtered for the importer's own bookkeeping keys.

    *Campaigns:* `status="concluded"` is sticky -- "the base is concluded
    if any import says so" -- regardless of source precedence, so it is
    resolved separately from the rest of the fields.
    """
    ordered = sorted(imported_events, key=import_precedence_key)
    row: dict[str, Any] = {}
    seen_fields: set[str] = set()
    for ev in ordered:
        data = ev.get("data") or {}
        for key, value in data.items():
            if key in _IMPORT_BOOKKEEPING_KEYS or key in seen_fields:
                continue
            if is_empty(value):
                continue
            row[key] = value
            seen_fields.add(key)
    if any((ev.get("data") or {}).get("status") == "concluded" for ev in imported_events):
        row["status"] = "concluded"
    return row


def _general_merge(campaign_events: list[dict], base: dict[str, Any] | None = None) -> dict[str, Any]:
    """ "apply on top" in (ts, eid) order -- later events' present (non-None)
    keys win over earlier ones; a key an event never sets is left untouched
    (never blanked). `campaign.concluded`'s own data has no `status` key, so
    `status` is forced to `"concluded"` afterward whenever any such event
    exists (there is no "un-conclude" event, so this is trivially sticky).

    `base` is the stage-1 import-merge result (`_stage1_campaign_import_merge`),
    or `None`/omitted for a campaign with no imports at all -- this is stage
    2, the live events applying on top of whatever stage 1 produced.
    """
    row: dict[str, Any] = dict(base) if base else {}
    ordered = sorted(
        (e for e in campaign_events if e.get("kind") in _GENERAL_CAMPAIGN_KINDS),
        key=_tie_key,
    )
    for ev in ordered:
        data = ev.get("data") or {}
        for key, value in data.items():
            if value is not None:
                row[key] = value
    if any(e.get("kind") == "campaign.concluded" for e in campaign_events):
        row["status"] = "concluded"
    return row


def _sidecar_from_declaration(decl: dict | None):
    """Rebuild the `bathos.sidecar.Sidecar` frozen in `run.started.data["sidecar"]` (spec BC-3:
    "A run's e-value uses the sidecar declaration frozen in run.started.data") to call
    `compute_evalue` (which uses the pass-direction rule, debt #4342) against it. `None`/`{}` (no sidecar at run time,
    `sidecar_declaration_for_event(None)` in the emitter) means "no declaration" -- returns
    `None`. The rebuild is `Sidecar.from_declaration`, which keeps every field (it used to keep
    seven; spec 261026 D3).
    """
    if not decl:
        return None
    from bathos.sidecar import Sidecar

    return Sidecar.from_declaration(decl)


def member_sidecar_declaration(run_events: list[dict]) -> dict | None:
    """The sidecar declaration a member run's OWN `run.started`/`run.imported`
    event(s) carry (BC-3: frozen at run start, never re-read from a live
    sidecar file). Ties among several such events (should not occur in
    practice -- one run has one start) resolve the same way `fold_run`'s
    GENERAL_FIELDS do: `(ts, eid)` order, later wins."""
    sources = sorted(
        (e for e in run_events if e.get("kind") in ("run.started", "run.imported")),
        key=_tie_key,
    )
    decl: dict | None = None
    for ev in sources:
        candidate = (ev.get("data") or {}).get("sidecar")
        if candidate:
            decl = candidate
    return decl


def _resolve_prefix_campaign_id(cid: str | None, known_campaign_ids: set[str] | None) -> str | None:
    if not cid or not known_campaign_ids:
        return cid
    if cid in known_campaign_ids:
        return cid
    if len(cid) >= 4:
        matches = [k for k in known_campaign_ids if k.startswith(cid)]
        if len(matches) == 1:
            return matches[0]
    return cid


def resolve_run_campaign_id(
    run_events: list[dict],
    run_added_events_for_run: list[dict],
    *,
    known_campaign_ids: set[str] | None = None,
) -> str:
    """The single campaign a run currently belongs to, for the denormalized
    `runs.campaign_id` column (review finding, HIGH -- spec BC-6, lines
    374-379: "`add_run_to_campaign` overwrites the fragment's single
    `campaign_id` ... so the canonical state keeps only B").

    The LATEST assignment by `(ts, eid)` wins, taken across BOTH:
    - the run's own `run.started`/`run.imported` event(s)' `data.campaign_id`
      (its original assignment, at that event's own `(ts, eid)`), and
    - every `campaign.run_added` event naming this run (`entity[0]` is the
      newly-assigned campaign, at THAT event's own `(ts, eid)`).

    This does NOT decide `campaign_runs` membership -- that stays the union
    of the same sources (computed in `fold_campaign`, BC-6): a run started in
    A and later added to B is still a member of both, but `runs.campaign_id`
    (and, downstream, `runs.seq_position`/`runs.evalue`) follows only the
    latest assignment, matching the canonical legacy state's single
    `campaign_id` column.
    """
    candidates: list[tuple[str, str, str]] = []
    for ev in run_events:
        if ev.get("kind") not in ("run.started", "run.imported"):
            continue
        cid = (ev.get("data") or {}).get("campaign_id")
        if cid:
            candidates.append((ev.get("ts", ""), ev.get("eid", ""), cid))
    for ev in run_added_events_for_run:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            candidates.append((ev.get("ts", ""), ev.get("eid", ""), entity[0]))
    if not candidates:
        # AC-17 finding: the legacy `schema.Run.campaign_id` default is `""`
        # (never `NULL`) -- `compact.py`'s fresh-row INSERT always writes
        # `run.campaign_id` verbatim, so a run with no campaign assignment
        # gets the empty string, not NULL, in the canonical legacy state.
        # Returning `None` here (an earlier version of this function did)
        # left `runs.campaign_id` NULL for every unaffiliated run, diverging
        # from that default representation.
        return ""
    chosen = max(candidates, key=lambda c: (c[0], c[1]))[2]
    return _resolve_prefix_campaign_id(chosen, known_campaign_ids) or ""


def _run_sort_key(folded_run: dict) -> tuple[str, str]:
    """ "members are sorted by the folded run start time `runs.timestamp`
    (null sorts first, as `datetime.min` UTC), then `run_id`" -- RFC3339
    strings compare lexically in chronological order, so the empty string
    sorts before every real timestamp, matching `datetime.min`."""
    ts = folded_run.get("timestamp") or ""
    return (ts, folded_run.get("id") or "")


def fold_campaign(
    campaign_id: str,
    campaign_events: list[dict],
    run_added_events: list[dict],
    imported_member_events: list[dict],
    linked_run_ids: set[str],
    member_run_events: dict[str, list[dict]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fold one campaign entity into `(campaigns row, [campaign_runs rows])`.

    Args:
        campaign_id: the entity key.
        campaign_events: every event with `entity == [campaign_id]`.
        run_added_events: every `campaign.run_added` event with
            `entity[0] == campaign_id` (any `run_id`).
        imported_member_events: every `campaign_run.imported` event with
            `entity[0] == campaign_id`.
        linked_run_ids: run ids whose OWN `run.started`/`run.imported` event
            carries `data.campaign_id == campaign_id` (BC-6's third
            membership source).
        member_run_events: `{run_id: [every event for that run entity]}`,
            covering every run id this campaign's membership touches (from
            `run_added_events`, `imported_member_events`, and
            `linked_run_ids`).
    """
    # Snapshot chains (spec "Snapshots"): drop superseded import snapshots
    # for BOTH the campaign's own events and its members' campaign_run
    # imports before anything folds them (member run histories are deduped
    # inside `fold_run` itself, called below).
    campaign_events = dedup_import_snapshots(campaign_events)
    imported_member_events = dedup_import_snapshots(imported_member_events)

    imported_campaign_events = [e for e in campaign_events if e.get("kind") == "campaign.imported"]
    stage1_base = _stage1_campaign_import_merge(imported_campaign_events)
    row = _general_merge(campaign_events, base=stage1_base)
    row["id"] = campaign_id

    member_ids: set[str] = set(linked_run_ids)
    for ev in run_added_events:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            member_ids.add(entity[1])
    for ev in imported_member_events:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            member_ids.add(entity[1])

    # Imported evalue per run_id (spec: "an imported member keeps its stored
    # evalue"; latest by (ts, eid) if more than one such import exists).
    imported_by_run: dict[str, list[dict]] = {}
    for ev in imported_member_events:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            imported_by_run.setdefault(entity[1], []).append(ev)
    imported_evalue: dict[str, float | None] = {
        run_id: (max(evs, key=_tie_key).get("data") or {}).get("evalue")
        for run_id, evs in imported_by_run.items()
    }

    folded_members: dict[str, dict] = {}
    for run_id in member_ids:
        revents = member_run_events.get(run_id, [])
        folded_members[run_id] = fold_run(revents) if revents else {"id": run_id}

    ordered = sorted(member_ids, key=lambda rid: _run_sort_key(folded_members[rid]))

    mode = row.get("mode")
    if mode != "sequential":
        # "if not mode_row or mode_row[0] != 'sequential': continue" --
        # non-sequential campaigns get no evalue/seq_position walk at all,
        # and (review finding, LOW) `stopping_threshold` is left exactly as
        # the general merge produced it -- legacy `continue`s past the whole
        # walk without ever touching the column, so a non-sequential
        # campaign's stopping_threshold (however it got a value -- e.g. a
        # recovery-insert of a cool JSON snapshot) is never reset to NULL
        # here.
        campaign_runs_rows = [
            {"campaign_id": campaign_id, "run_id": rid, "evalue": None, "seq_position": None}
            for rid in ordered
        ]
        # `bth verify` (delivery step 4) needs to tell "genuinely no evalue
        # data" apart from "the threshold walk hit a mismatch and discarded
        # everything" (BC-12) -- non-sequential campaigns never run the walk
        # at all, so there is no mismatch to report here.
        row["_threshold_mismatch"] = False
        return row, campaign_runs_rows

    from bathos.sidecar import compute_evalue

    run_added_by_run: dict[str, list[dict]] = {}
    for ev in run_added_events:
        entity = ev.get("entity") or []
        if len(entity) >= 2:
            run_added_by_run.setdefault(entity[1], []).append(ev)

    pending_threshold: float | None = None
    mismatch = False
    planned: dict[str, dict[str, Any]] = {}
    for i, run_id in enumerate(ordered, start=1):
        folded = folded_members[run_id]
        outcome = folded.get("outcome")
        decl = member_sidecar_declaration(member_run_events.get(run_id, []))
        if not decl and run_id in run_added_by_run:
            latest_ra = max(run_added_by_run[run_id], key=_tie_key)
            ra_decl = (latest_ra.get("data") or {}).get("sidecar")
            if isinstance(ra_decl, dict) and ra_decl:
                decl = ra_decl
        sidecar_obj = _sidecar_from_declaration(decl)
        failed = run_failed_reason(folded.get("status"), folded.get("exit_code")) is not None
        if sidecar_obj is not None:
            result_values = (
                _extract_run_result_values(member_run_events.get(run_id, []))
                if sidecar_obj.popper_continuous is not None
                else None
            )
            evalue = compute_evalue(
                sidecar_obj,
                outcome or "unknown",
                result_values=result_values,
                run_failed=failed,
            )
            threshold_candidate = sidecar_obj.popper_stopping_threshold
        else:
            evalue = imported_evalue.get(run_id)
            if failed and evalue is not None:
                evalue = min(1.0, evalue)
            threshold_candidate = None

        is_neutral = outcome in NEUTRAL_OUTCOMES
        if not is_neutral and threshold_candidate is not None:
            if pending_threshold is None:
                # A failed run is no evidence, so it does not set the campaign's threshold.
                pending_threshold = None if failed else threshold_candidate
            elif threshold_candidate != pending_threshold:
                mismatch = True
                break

        planned[run_id] = {"evalue": evalue, "seq_position": i}

    if mismatch:
        # "the campaign is skipped as today" -- the whole planned batch
        # (including entries computed before the mismatch was hit) is
        # discarded, matching link_cool_runs_to_campaigns's own
        # `continue` before its UPDATE loop.
        row["stopping_threshold"] = None
        campaign_runs_rows = [
            {"campaign_id": campaign_id, "run_id": rid, "evalue": None, "seq_position": None}
            for rid in ordered
        ]
        # BC-12 / AC-24 ("threshold mismatch" finding): a NEW key, not a real
        # persisted column (`bathos.index.CAMPAIGNS_COLUMNS` does not list
        # it, so `_insert_row` never writes it and it never reaches
        # `idx.campaigns`) -- `bth verify` recomputes the fold directly to
        # read this flag rather than re-deriving the mismatch condition
        # itself, keeping one source of truth for "was there a mismatch".
        row["_threshold_mismatch"] = True
        return row, campaign_runs_rows

    # No candidate contributed (e.g. every member is import-only, so no live
    # sidecar declaration exists for the walk to recompute from -- the
    # importer never reads current sidecar files, so it cannot supply one
    # either): spec-ambiguity call, fold fix (AC-17 finding) -- leave
    # `stopping_threshold` exactly as the stage-1 import merge produced it,
    # mirroring the non-sequential branch above's existing "review finding,
    # LOW" precedent, rather than blanking a real imported value to NULL
    # just because this fold cannot re-derive it from a sidecar it
    # structurally cannot see. `setdefault` (not a bare assignment) so a
    # campaign with no import at all still gets the key, `None`, as before.
    if pending_threshold is not None:
        row["stopping_threshold"] = pending_threshold
    else:
        row.setdefault("stopping_threshold", None)
    row["_threshold_mismatch"] = False
    campaign_runs_rows = [
        {
            "campaign_id": campaign_id,
            "run_id": rid,
            "evalue": planned.get(rid, {}).get("evalue"),
            "seq_position": planned.get(rid, {}).get("seq_position"),
        }
        for rid in ordered
    ]
    return row, campaign_runs_rows


__all__ = ["fold_campaign", "member_sidecar_declaration", "resolve_run_campaign_id"]
