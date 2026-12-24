"""The campaign fold (spec "Campaign-derived values", AC-17 BC-6/BC-7/BC-9,
AC-22, AC-20). Pure-function tests: every event is a hand-built envelope
dict, no writer/DuckDB/ingest involved -- `test_ingest_wave_b.py` covers the
end-to-end (and real-emitter) path.

Every scenario below is deliberately built so a plausible WRONG rule (e.g.
"intersection of membership sources" instead of the union; "sort by the
membership event's own ts" instead of the member run's folded start time;
"the raw fragment outcome" instead of the postmortem-overridden folded
outcome; "keep whatever was locked before a mismatch" instead of resetting
the whole campaign to NULL) would produce a DIFFERENT result than the one
asserted -- these are this suite's negative controls, called out inline.
"""

from __future__ import annotations

import pytest

from bathos.runlog.fold_campaigns import fold_campaign


def ev(kind: str, entity: list[str], data: dict, ts: str, eid: str, origin: str = "live") -> dict:
    return {
        "v": 1,
        "eid": eid,
        "kind": kind,
        "entity": entity,
        "ts": ts,
        "project": "p",
        "project_id": None,
        "writer": "w",
        "seq": 1,
        "main_root": "/main",
        "worktree_root": "/main",
        "origin": origin,
        "data": data,
    }


T0 = "2026-01-01T00:00:00.000000Z"
T1 = "2026-01-01T01:00:00.000000Z"
T2 = "2026-01-01T02:00:00.000000Z"
T3 = "2026-01-01T03:00:00.000000Z"
T4 = "2026-01-01T04:00:00.000000Z"


def created(
    campaign_id="c1", ts=T0, eid="e_created", mode="sequential", name="camp", **extra
) -> dict:
    data = {
        "id": campaign_id,
        "project_slug": "proj",
        "name": name,
        "mode": mode,
        "question": None,
        "hypothesis": None,
        "status": "open",
        "started_at": ts,
        "concluded_at": None,
        "conclusion": None,
        "outcome_label": None,
        "parent_campaign_id": None,
        "stopping_threshold": None,
        "negative_check": None,
        "claim_path": None,
        "claim_sha256": None,
        "claim_mode": None,
    }
    data.update(extra)
    return ev("campaign.created", [campaign_id], data, ts, eid)


def concluded(campaign_id="c1", ts=T3, eid="e_concl", outcome_label="pass", **extra) -> dict:
    data = {
        "concluded_at": ts,
        "outcome_label": outcome_label,
        "conclusion": "done",
        "negative_check": None,
    }
    data.update(extra)
    return ev("campaign.concluded", [campaign_id], data, ts, eid)


def run_started(run_id, ts, eid, campaign_id=None, sidecar=None, **extra) -> dict:
    data = {
        "project_slug": "proj",
        "command": "python foo.py",
        "argv": ["python", "foo.py"],
        "git_hash": "abc",
        "git_branch": "main",
        "git_dirty": False,
        "timestamp": ts,
        "campaign_id": campaign_id,
        "agent_mode": "manual",
        "sidecar": sidecar or {},
    }
    data.update(extra)
    return ev("run.started", [run_id], data, ts, eid)


def run_finished(run_id, ts, eid, outcome="pass", **extra) -> dict:
    data = {
        "id": run_id,
        "status": "completed",
        "exit_code": 0,
        "duration_s": 1.0,
        "output_paths": [],
        "outcome": outcome,
        "outcome_error_reason": "",
        "outcome_is_residual": False,
        "adversarial_check_status": "",
    }
    data.update(extra)
    return ev("run.finished", [run_id], data, ts, eid)


def run_added(campaign_id, run_id, ts, eid, evalue=1.0, seq_position=1) -> dict:
    return ev(
        "campaign.run_added",
        [campaign_id, run_id],
        {
            "campaign_id": campaign_id,
            "run_id": run_id,
            "evalue": evalue,
            "seq_position": seq_position,
        },
        ts,
        eid,
    )


def campaign_run_imported(campaign_id, run_id, ts, eid, evalue) -> dict:
    return ev(
        "campaign_run.imported",
        [campaign_id, run_id],
        {"campaign_id": campaign_id, "run_id": run_id, "evalue": evalue},
        ts,
        eid,
        origin="migration",
    )


def sidecar_decl(null_rate=0.1, alt_rate=0.9, threshold=0.05, pass_labels=("pass",)) -> dict:
    """A minimal `run.started.data["sidecar"]` payload -- shaped like
    `dataclasses.asdict(Sidecar(...))` (see `fold_campaigns._sidecar_from_
    declaration`), with just the fields evalue computation touches."""
    outcomes = {
        label: {"condition": "true", "decision": "", "is_residual": False} for label in pass_labels
    }
    outcomes["marginal"] = {"condition": "", "decision": "", "is_residual": False}
    return {
        "kind": "experiment",
        "result_schema": {},
        "outcomes": outcomes,
        "popper_null_pass_rate": null_rate,
        "popper_alt_pass_rate": alt_rate,
        "popper_stopping_threshold": threshold,
        "popper_weights": {},
    }


def _fold(
    campaign_id,
    campaign_events,
    run_added_events=(),
    imported_member_events=(),
    linked_run_ids=(),
    member_run_events=None,
):
    return fold_campaign(
        campaign_id,
        list(campaign_events),
        list(run_added_events),
        list(imported_member_events),
        set(linked_run_ids),
        member_run_events or {},
    )


# --- general field merge ----------------------------------------------------


def test_general_fields_from_created():
    row, _ = _fold("c1", [created(name="my camp", mode="exploration")])
    assert row["name"] == "my camp"
    assert row["mode"] == "exploration"
    assert row["project_slug"] == "proj"
    assert row["status"] == "open"


def test_concluded_forces_status_and_sets_fields():
    row, _ = _fold("c1", [created(mode="exploration"), concluded(outcome_label="confounded")])
    assert row["status"] == "concluded"
    assert row["outcome_label"] == "confounded"
    assert row["concluded_at"] == T3


def test_claim_bypassed_sets_claim_mode():
    claim_bypassed = ev("campaign.claim_bypassed", ["c1"], {"claim_mode": "bypassed"}, T1, "e_byp")
    row, _ = _fold("c1", [created(mode="exploration"), claim_bypassed])
    assert row["claim_mode"] == "bypassed"


def test_threshold_set_event_is_not_a_general_field():
    """Spec-ambiguity resolution (module docstring): `campaign.threshold_set`
    plays no role in the fold's OWN `stopping_threshold` -- it is recomputed
    fresh by the member walk every time, never read back from this event.
    Negative control: a rule that folded `stopping_threshold` as an ordinary
    general field would return 0.99 here; the member walk (no members at
    all) instead yields None."""
    threshold_set = ev("campaign.threshold_set", ["c1"], {"stopping_threshold": 0.99}, T1, "e_ts")
    row, _ = _fold("c1", [created(mode="sequential"), threshold_set])
    assert row["stopping_threshold"] is None
    assert row["stopping_threshold"] != 0.99


# --- BC-6 membership union ---------------------------------------------------


def test_bc6_membership_is_union_of_all_three_sources():
    """Three distinct runs, one per membership source -- a rule using only
    ONE source (e.g. intersection, or "run_added only") would miss at least
    one of them."""
    member_events = {
        "r-added": [run_started("r-added", T1, "e1", campaign_id=None)],
        "r-imported": [run_started("r-imported", T2, "e2", campaign_id=None)],
        "r-linked": [run_started("r-linked", T3, "e3", campaign_id="c1")],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="exploration")],
        run_added_events=[run_added("c1", "r-added", T1, "e_ra")],
        imported_member_events=[campaign_run_imported("c1", "r-imported", T2, "e_ci", evalue=0.5)],
        linked_run_ids={"r-linked"},
        member_run_events=member_events,
    )
    ids = {cr["run_id"] for cr in campaign_runs}
    assert ids == {"r-added", "r-imported", "r-linked"}


# --- ordering (start time, then run_id) -------------------------------------


def test_members_sorted_by_folded_start_time_not_membership_event_ts():
    """r-late's `campaign.run_added` event arrives (ts) BEFORE r-early's, but
    r-early's run actually STARTED earlier -- the spec sorts by the folded
    run's own start time, never the membership event's ts. A rule that
    sorted by the run_added event's own ts would order these the other way
    around, producing a different seq_position assignment."""
    member_events = {
        "r-early": [
            run_started("r-early", T1, "e1", sidecar=sidecar_decl()),
            run_finished("r-early", T1, "e1f", outcome="pass"),
        ],
        "r-late": [
            run_started("r-late", T2, "e2", sidecar=sidecar_decl()),
            run_finished("r-late", T2, "e2f", outcome="pass"),
        ],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        run_added_events=[
            run_added("c1", "r-late", T0, "e_ra_late"),  # arrives first...
            run_added("c1", "r-early", T3, "e_ra_early"),  # ...but ts is later
        ],
        member_run_events=member_events,
    )
    by_run = {cr["run_id"]: cr["seq_position"] for cr in campaign_runs}
    assert by_run["r-early"] == 1
    assert by_run["r-late"] == 2


def test_null_start_time_sorts_first():
    """A member with no folded timestamp (no run.started ever indexed for it,
    only a bare campaign_run.imported) sorts BEFORE every real timestamp."""
    member_events = {
        "r-no-ts": [],
        "r-ts": [run_started("r-ts", T1, "e1", sidecar=sidecar_decl())],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        imported_member_events=[campaign_run_imported("c1", "r-no-ts", T0, "e_ci", evalue=1.0)],
        linked_run_ids={"r-ts"},
        member_run_events=member_events,
    )
    by_run = {cr["run_id"]: cr["seq_position"] for cr in campaign_runs}
    assert by_run["r-no-ts"] == 1
    assert by_run["r-ts"] == 2


# --- evalue ------------------------------------------------------------------


def test_evalue_computed_from_declaration_when_present():
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(null_rate=0.1, alt_rate=0.9)),
            run_finished("r1", T2, "e1f", outcome="pass"),
        ],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        linked_run_ids={"r1"},
        member_run_events=member_events,
    )
    assert campaign_runs[0]["evalue"] == 9.0  # alt/null = 0.9/0.1


def test_evalue_none_without_declaration_and_without_import():
    """Spec: "a live member with no declaration has evalue NULL" -- NOT the
    live single-add path's 1.0 default. Negative control: a rule mirroring
    `_add_run_to_campaign_impl`'s OWN default (1.0) would fail this."""
    member_events = {"r1": [run_started("r1", T1, "e1", sidecar=None)]}
    row, campaign_runs = _fold(
        "c1", [created(mode="sequential")], linked_run_ids={"r1"}, member_run_events=member_events
    )
    assert campaign_runs[0]["evalue"] is None
    assert campaign_runs[0]["evalue"] != 1.0


def test_evalue_keeps_imported_value_without_declaration():
    """ "a member without one keeps its stored evalue from campaign_run.
    imported if imported" -- mirrors `evalue = COALESCE(?, evalue)`."""
    member_events = {"r1": [run_started("r1", T1, "e1", sidecar=None)]}
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        imported_member_events=[campaign_run_imported("c1", "r1", T0, "e_ci", evalue=0.42)],
        member_run_events=member_events,
    )
    assert campaign_runs[0]["evalue"] == 0.42


def test_bc7_evalue_uses_folded_outcome_not_raw():
    """BC-7: "campaign e-values ... use the member's folded (postmortem-
    overridden) outcome; the legacy campaign pass always sees the fragment's
    raw outcome." Build a run whose RAW outcome is 'fail' but whose
    postmortem overrides it to 'pass' -- pass_labels=('pass',) means a
    'fail'-outcome evalue would be (1-alt)/(1-null), while a 'pass'-outcome
    evalue is alt/null. These differ (9.0 vs ~0.111), so using the wrong
    outcome is a hard failure here, not a coincidental match."""
    pm = ev(
        "run.postmortem_applied",
        ["r1"],
        {
            "sha256": "s",
            "status": "validated",
            "verdict_override": "pass",
            "author": "a",
            "path": "p.toml",
            "hypothesis_status": "held",
            "has_anomalies": False,
            "summary": "",
            "asset_links": {},
        },
        T3,
        "e_pm",
    )
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(null_rate=0.1, alt_rate=0.9)),
            run_finished("r1", T2, "e1f", outcome="fail"),
            pm,
        ],
    }
    row, campaign_runs = _fold(
        "c1", [created(mode="sequential")], linked_run_ids={"r1"}, member_run_events=member_events
    )
    assert campaign_runs[0]["evalue"] == 9.0
    assert campaign_runs[0]["evalue"] != 1.0 / 9.0  # what the RAW 'fail' outcome would give


# --- threshold lock + mismatch ------------------------------------------------


def test_threshold_locks_on_first_non_neutral_member_with_declaration():
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r1", T2, "e1f", outcome="pass"),
        ],
    }
    row, _ = _fold(
        "c1", [created(mode="sequential")], linked_run_ids={"r1"}, member_run_events=member_events
    )
    assert row["stopping_threshold"] == 0.05


def test_neutral_outcome_member_does_not_lock_threshold_but_still_gets_seq_position():
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r1", T2, "e1f", outcome="unknown"),
        ],
        "r2": [
            run_started("r2", T3, "e2", sidecar=sidecar_decl(threshold=0.07)),
            run_finished("r2", T4, "e2f", outcome="pass"),
        ],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        linked_run_ids={"r1", "r2"},
        member_run_events=member_events,
    )
    # r1 (neutral) never locks -- r2 (first non-neutral) does.
    assert row["stopping_threshold"] == 0.07
    by_run = {cr["run_id"]: cr for cr in campaign_runs}
    assert by_run["r1"]["seq_position"] == 1
    assert by_run["r2"]["seq_position"] == 2
    assert by_run["r1"]["evalue"] is not None  # still computed despite neutrality


def test_threshold_mismatch_resets_whole_campaign_to_none():
    """A second non-neutral member's sidecar disagrees with the first's
    locked threshold -- "the campaign is skipped as today": every member's
    evalue/seq_position resets to NULL, not just the mismatching one, and the
    stopping_threshold reverts to None. Negative control: a rule that kept
    the FIRST member's already-"planned" evalue/seq_position (rather than
    discarding the whole batch) would show a non-None value for r1."""
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r1", T2, "e1f", outcome="pass"),
        ],
        "r2": [
            run_started("r2", T3, "e2", sidecar=sidecar_decl(threshold=0.10)),
            run_finished("r2", T4, "e2f", outcome="pass"),
        ],
    }
    row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        linked_run_ids={"r1", "r2"},
        member_run_events=member_events,
    )
    assert row["stopping_threshold"] is None
    for cr in campaign_runs:
        assert cr["evalue"] is None
        assert cr["seq_position"] is None


# --- non-sequential mode ------------------------------------------------------


def test_non_sequential_mode_never_computes_evalue_or_threshold():
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r1", T2, "e1f", outcome="pass"),
        ],
    }
    row, campaign_runs = _fold(
        "c1", [created(mode="exploration")], linked_run_ids={"r1"}, member_run_events=member_events
    )
    # LOW review finding: non-sequential campaigns leave stopping_threshold
    # exactly as the general merge produced it (absent here, since
    # created(mode="exploration")'s own stopping_threshold is None) --
    # never forced to None by this branch. See
    # test_non_sequential_campaign_keeps_general_merge_stopping_threshold
    # for the discriminating case (a non-null general-merge value).
    assert row.get("stopping_threshold") is None
    assert campaign_runs[0]["evalue"] is None
    assert campaign_runs[0]["seq_position"] is None


def test_non_sequential_campaign_keeps_general_merge_stopping_threshold():
    """LOW review finding: legacy `link_cool_runs_to_campaigns` `continue`s
    past the ENTIRE walk for a non-sequential campaign ("if not mode_row or
    mode_row[0] != 'sequential': continue") without ever touching
    `stopping_threshold` -- it is left at whatever the column already held
    (here, whatever the general merge produced from `campaign.created`'s own
    data, e.g. a recovery-insert of a cool JSON snapshot that already
    carried a value). Negative control: a rule that forces
    `stopping_threshold = None` for every non-sequential campaign (this
    module's own prior behavior) would return None here instead of 0.05."""
    row, campaign_runs = _fold("c1", [created(mode="exploration", stopping_threshold=0.05)])
    assert row["stopping_threshold"] == 0.05
    assert row["stopping_threshold"] is not None
    assert campaign_runs == []


# --- AC-20: arrival-order independence ---------------------------------------


def test_ac20_arrival_order_independence():
    member_events = {
        "r1": [
            run_started("r1", T1, "e1", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r1", T2, "e1f", outcome="pass"),
        ],
        "r2": [
            run_started("r2", T3, "e2", sidecar=sidecar_decl(threshold=0.05)),
            run_finished("r2", T4, "e2f", outcome="pass"),
        ],
    }
    campaign_events = [created(mode="sequential"), concluded()]
    run_added_events = [run_added("c1", "r1", T1, "e_ra1"), run_added("c1", "r2", T3, "e_ra2")]

    forward = _fold(
        "c1",
        campaign_events,
        run_added_events=run_added_events,
        member_run_events=member_events,
    )
    backward = _fold(
        "c1",
        list(reversed(campaign_events)),
        run_added_events=list(reversed(run_added_events)),
        member_run_events={k: list(reversed(v)) for k, v in member_events.items()},
    )
    assert forward == backward
    assert forward[0]["status"] == "concluded"
    assert forward[0]["stopping_threshold"] == 0.05


def test_ac17_resolve_run_campaign_id_defaults_to_empty_string_not_none():
    """AC-17 finding: the legacy `schema.Run.campaign_id` default is `""`,
    never NULL -- `compact.py`'s fresh-row INSERT always writes
    `run.campaign_id` verbatim (there is no "unset" case in the warm
    schema). A run with no campaign assignment at all (no `run.started.data.
    campaign_id`, no `campaign.run_added`) must resolve to `""`, matching
    that default; an earlier version of this function returned `None`,
    which would have made `runs.campaign_id` NULL for every unaffiliated
    run after cut-over -- a representation change for the common case."""
    from bathos.runlog.fold_campaigns import resolve_run_campaign_id

    assert resolve_run_campaign_id([], []) == ""


# --- import stage-1 precedence (spec "Import merge (stage 1)") -------------


def _imported_campaign(
    campaign_id="c1",
    ts=T0,
    eid="e_imp",
    source_class="warm",
    source_locator="warm:campaigns",
    snapshot=0,
    source_sha256="s",
    **extra,
) -> dict:
    data = {
        "id": campaign_id,
        "project_slug": "proj",
        "name": "camp",
        "mode": "exploration",
        "status": "open",
        "started_at": ts,
        "source_class": source_class,
        "source_locator": source_locator,
        "canon": 1,
        "snapshot": snapshot,
        "source_sha256": source_sha256,
    }
    data.update(extra)
    return ev("campaign.imported", [campaign_id], data, ts, eid, origin="migration")


def test_import_stage1_precedence_beats_later_timestamp():
    """Stage 1 (spec "Import merge (stage 1)"): source-class precedence
    decides which import's value wins, not (ts, eid) alone. NEGATIVE
    CONTROL: `campaign_json_ev` has a LATER ts than `warm_ev`; a plain
    (ts, eid) merge across every `campaign.imported` event together
    (sorting by ts and letting the later one win, which is the behaviour
    before the two-stage rewrite) would pick `campaign_json_ev`'s
    hypothesis ("from json, late"). The correct precedence-first merge
    keeps `warm_ev`'s value ("from warm, early") because `warm` outranks
    `campaign_json` regardless of timestamp.
    """
    warm_ev = _imported_campaign(
        ts=T0,
        eid="e_warm",
        source_class="warm",
        source_locator="warm:campaigns",
        hypothesis="from warm, early",
    )
    campaign_json_ev = _imported_campaign(
        ts=T2,
        eid="e_json",
        source_class="campaign_json",
        source_locator="campaigns/c1.json",
        hypothesis="from json, late",
    )
    row, _ = _fold("c1", [warm_ev, campaign_json_ev])
    assert row["hypothesis"] == "from warm, early"

    # Sanity: a plain (ts, eid) merge (the negative control) really would
    # have picked the LATER event -- proves this test is discriminating.
    assert sorted([warm_ev, campaign_json_ev], key=lambda e: (e["ts"], e["eid"]))[-1] is campaign_json_ev


def test_import_stage1_first_non_empty_falls_through_precedence():
    """"keeps the first non-empty value in order of source precedence" --
    when the highest-precedence source's own value is empty (spec: `""`
    counts as empty), the merge falls through to the next-precedence
    source's non-empty value rather than leaving the field unset just
    because the highest-precedence source technically carried the key.
    """
    warm_ev = _imported_campaign(
        ts=T0, eid="e_warm", source_class="warm", source_locator="warm:campaigns", question=""
    )
    campaign_json_ev = _imported_campaign(
        ts=T0,
        eid="e_json",
        source_class="campaign_json",
        source_locator="campaigns/c1.json",
        question="does it replicate?",
    )
    row, _ = _fold("c1", [warm_ev, campaign_json_ev])
    assert row["question"] == "does it replicate?"


def test_import_stage1_concluded_status_sticky_regardless_of_precedence():
    """spec: "status='concluded' is sticky: the base is concluded if ANY
    import says so" -- even the LOWEST-precedence import's `concluded`
    status forces the base to `concluded`, not just the highest-precedence
    one."""
    warm_ev = _imported_campaign(
        ts=T0, eid="e_warm", source_class="warm", source_locator="warm:campaigns", status="open"
    )
    campaign_json_ev = _imported_campaign(
        ts=T1,
        eid="e_json",
        source_class="campaign_json",
        source_locator="campaigns/c1.json",
        status="concluded",
    )
    row, _ = _fold("c1", [warm_ev, campaign_json_ev])
    assert row["status"] == "concluded"


def test_import_snapshot_chain_only_highest_ordinal_folds():
    """spec "Snapshots": "Only the highest ordinal of each chain takes part
    in the fold." NEGATIVE CONTROL: ordinal 0 (the original, superseded
    snapshot) has an EARLIER ts (T0) than ordinal 1 (the update, T1) --
    both share the SAME source_class, so a plain "first non-empty in
    precedence order, then ts" merge with no snapshot-chain filtering
    (ties broken by ascending ts, "first" wins) would pick ordinal 0's
    STALE value ("orig-branch"), since it sorts first. With snapshot-chain
    dedup, ordinal 0 is dropped from the merge entirely (it is no longer
    the newest snapshot of its chain) and ordinal 1's value
    ("updated-branch") wins.
    """
    original = _imported_campaign(
        ts=T0,
        eid="e0",
        source_class="warm",
        source_locator="warm:campaigns",
        snapshot=0,
        source_sha256="s0",
        hypothesis="orig-branch",
    )
    updated = _imported_campaign(
        ts=T1,
        eid="e1",
        source_class="warm",
        source_locator="warm:campaigns",
        snapshot=1,
        source_sha256="s1",
        hypothesis="updated-branch",
    )
    row, _ = _fold("c1", [original, updated])
    assert row["hypothesis"] == "updated-branch"

    # Sanity: the naive (no-dedup) merge really would pick the OTHER value.
    assert sorted([original, updated], key=lambda e: (e["ts"], e["eid"]))[0] is original


def test_continuous_popper_extracts_result_values_from_run_finished_and_imported():
    """Log-mode campaign fold passes numeric result_values from run.finished/run.imported metadata."""
    import json
    import math

    cont_sidecar = sidecar_decl(null_rate=0.25, alt_rate=0.75, threshold=20.0)
    cont_sidecar["popper_continuous"] = {
        "metric": "score",
        "null_mean": 0.5,
        "alt_mean": 0.7,
        "std": 0.1,
        "method": "gaussian",
    }
    nested_sidecar = sidecar_decl(null_rate=0.25, alt_rate=0.75, threshold=20.0)
    nested_sidecar["popper_continuous"] = {
        "metric": "metrics.score",
        "null_mean": 0.5,
        "alt_mean": 0.7,
        "std": 0.1,
        "method": "gaussian",
    }

    member_events = {
        "r-live": [
            run_started("r-live", T1, "e1", campaign_id="c1", sidecar=cont_sidecar),
            run_finished("r-live", T2, "e2", outcome="pass", metadata=json.dumps({"score": 0.7})),
        ],
        "r-imported": [
            ev(
                "run.imported",
                ["r-imported"],
                {
                    "id": "r-imported",
                    "status": "completed",
                    "outcome": "pass",
                    "timestamp": T2,
                    "campaign_id": "c1",
                    "sidecar": nested_sidecar,
                    "metadata": json.dumps({"metrics": {"score": 0.7}}),
                },
                T2,
                "e3",
                origin="migration",
            ),
        ],
        "r-err": [
            run_started("r-err", T3, "e4", campaign_id="c1", sidecar=cont_sidecar),
            run_finished("r-err", T4, "e5", outcome="error", metadata=json.dumps({"score": 0.7})),
        ],
    }

    _, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        linked_run_ids={"r-live", "r-imported", "r-err"},
        member_run_events=member_events,
    )
    by_id = {cr["run_id"]: cr["evalue"] for cr in campaign_runs}
    assert math.isclose(by_id["r-live"], math.exp(2.0), rel_tol=1e-6)
    assert math.isclose(by_id["r-imported"], math.exp(2.0), rel_tol=1e-6)
    assert by_id["r-err"] == 1.0


@pytest.mark.parametrize(
    ("status", "exit_code", "expected"),
    [("completed", 0, 8.0), ("failed", 3, 1.0), ("completed", 3, 1.0)],
    ids=["completed-keeps-it", "failed", "nonzero-exit"],
)
def test_imported_evalue_of_a_failed_run_is_capped(status, exit_code, expected):
    """An imported member carries its own e-value and has no sidecar declaration."""
    member_events = {
        "r1": [
            run_started("r1", T1, "e1"),
            run_finished("r1", T2, "e2", outcome="confirmed", status=status, exit_code=exit_code),
        ]
    }
    _row, campaign_runs = _fold(
        "c1",
        [created(mode="sequential")],
        imported_member_events=[campaign_run_imported("c1", "r1", T3, "e_ci", evalue=8.0)],
        member_run_events=member_events,
    )
    assert [cr["evalue"] for cr in campaign_runs] == [expected]
