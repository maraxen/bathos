"""Tests for WP11 (#6957): alias-map review protocol, D5 independence, and PF5 alias_review."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from cisternal.shadow.mode_state import resolve_enforcer_symbol
from cisternal.telemetry.pipeline import shutdown_pipeline

from bathos import mcp_auth
from bathos.cli_cyclopts import app
from bathos.errors import BathosErrorCode
from bathos.mcp import mcp_registry_review_check_tool, mcp_registry_review_tool
from bathos.mcp_auth import get_or_create_token
from bathos.parity.gate_ladder import (
    check_gate_writes_isolated,
    flush_shadow_pipeline,
    load_gate_mode_state,
    render_gate_mode_state_template,
    validate_gate_mode_state,
)
from bathos.parity.judgement import (
    SCAFFOLD_RATIONALE,
    JudgementInvalidError,
    append_judgement,
    read_judgements,
    verify_judgement_chain,
)
from bathos.parity.store import ParityStore
from bathos.registry.models import AliasEntry, KnobEntry, ReferenceSurface, RegistrySnapshot
from bathos.registry.review import (
    ALIAS_REVIEW_FEATURE,
    AliasMapReviewError,
    AliasRowReview,
    alias_row_sha256,
    alias_row_subject,
    check_alias_review,
    diff_alias_maps,
    parse_alias_row_subject,
    record_alias_map_build,
    resolve_alias_proposer,
    review_alias_map,
)
from bathos.registry.store import save_registry

REPO_ROOT = Path(__file__).resolve().parents[1]

PROPOSER_AGENT = {
    "kind": "agent",
    "name": "mapper-agent",
    "model": "claude-x",
    "session_id": "sess-shared",
    "dispatch_id": "dsp_0000000000000001",
}
REVIEWER_AGENT = {
    "kind": "agent",
    "name": "reviewer-agent",
    "model": "claude-y",
    "session_id": "sess-shared",
    "dispatch_id": "dsp_0000000000000002",
}
PROPOSER_SESSION_ONLY = {
    "kind": "agent",
    "name": "session-main",
    "session_id": "sess-only-1",
}
PROPOSER_PERSON = {"kind": "person", "name": "Marielle Russo"}


def _make_knob(ref: str) -> KnobEntry:
    return KnobEntry(
        repo="demo",
        ref=ref,
        type="float",
        default_repr="1.0",
        source="cli.py",
        line=10,
        resolved=True,
    )


def _make_entry(
    ref: str,
    *,
    targets: tuple[str, ...] | None = None,
    equivalence: str = "identical",
    reason: str = "",
    parity_test_ids: tuple[str, ...] | None = None,
    note: str = "cli.py:10 verified",
    upstream: bool = True,
    kind: str = "semantics",
) -> AliasEntry:
    resolved_targets = (ref,) if targets is None else targets
    resolved_tests = (
        (f"tests/test_knobs.py::test_knob_semantics_{ref.replace('/', '_').replace('@', '_')}",)
        if parity_test_ids is None
        else parity_test_ids
    )
    return AliasEntry(
        ref=ref,
        targets=resolved_targets,
        equivalence=equivalence,
        reason=reason,
        parity_test_ids=resolved_tests,
        note=note,
        upstream=upstream,
        kind=kind,
    )


def _build_snapshot(
    store_dir: Path,
    entries: tuple[AliasEntry, ...],
    *,
    surface_refs: tuple[str, ...] | None = None,
    family: str = "demo",
) -> tuple[ParityStore, RegistrySnapshot]:
    store = ParityStore(store_dir)
    refs = surface_refs if surface_refs is not None else tuple(e.ref for e in entries if e.upstream)
    surface = ReferenceSurface(
        commits={"demo": "a" * 40},
        knobs=tuple(_make_knob(r) for r in refs),
        extractor="manual",
    )
    snap = RegistrySnapshot.build(
        surface=surface,
        alias_map=entries,
        axes=(),
        family=family,
        created_at="2026-12-07T08:00:00+00:00",
    )
    save_registry(store, snap)
    return store, snap


def _build_and_record(
    tmp_path: Path,
    entries: tuple[AliasEntry, ...] | None = None,
    *,
    proposer: dict[str, Any] | None = None,
    record_build: bool = True,
) -> tuple[ParityStore, RegistrySnapshot]:
    default_entries = (_make_entry("alpha"), _make_entry("beta"))
    store, snap = _build_snapshot(tmp_path / "store", entries or default_entries)
    if record_build:
        record_alias_map_build(
            snap.registry_id,
            proposer=proposer or PROPOSER_AGENT,
            rationale="Mapped extracted demo knobs against targets with semantics tests.",
            parity_store=store.root,
            mirror=None,
        )
    return store, snap


# ---------------------------------------------------------------------------
# Subject binding, hashing & diffing
# ---------------------------------------------------------------------------


def test_alias_row_subject_and_parser_handle_at_and_slash_in_ref(tmp_path: Path) -> None:
    entry = _make_entry("model/lr@schedule")
    _, snap = _build_snapshot(tmp_path / "store", (entry,))
    subj = alias_row_subject(snap.registry_id, entry)
    parsed = parse_alias_row_subject(subj)
    assert parsed is not None
    reg_id, ref, sha16 = parsed
    assert reg_id == snap.registry_id
    assert ref == "model/lr@schedule"
    assert sha16 == alias_row_sha256(entry)[:16]
    assert parse_alias_row_subject("registry:bad/row:x@1234") is None


def test_alias_row_sha256_covers_every_field() -> None:
    base = _make_entry("alpha")
    base_sha = alias_row_sha256(base)
    variants = [
        replace(base, targets=("alpha_v2",)),
        replace(base, equivalence="semantic"),
        replace(base, parity_test_ids=("tests/test_knobs.py::test_knob_semantics_other",)),
        replace(base, note="updated note"),
        replace(base, kind="inert", parity_test_ids=("tests/test_knobs.py::test_knob_inert_alpha",)),
        replace(base, upstream=False, equivalence="extension"),
        _make_entry("alpha", targets=(), equivalence="exclusion", reason="no_op", parity_test_ids=()),
    ]
    for variant in variants:
        assert alias_row_sha256(variant) != base_sha


# ---------------------------------------------------------------------------
# NC1 & NC2: D5 actor independence (same_actor verbatim)
# ---------------------------------------------------------------------------


def test_nc1_same_actor_refused_with_zero_writes(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path, record_build=False)

    # 1) Same dispatch_id
    with pytest.raises(JudgementInvalidError, match="same actor"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="Checked mapping.")],
            reviewer=PROPOSER_AGENT,
            proposer=PROPOSER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    assert read_judgements(store.root) == []

    # 2) Same session_id when neither has dispatch_id
    with pytest.raises(JudgementInvalidError, match="same actor"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="Checked mapping.")],
            reviewer={"kind": "agent", "name": "other-name", "session_id": "sess-only-1"},
            proposer=PROPOSER_SESSION_ONLY,
            parity_store=store.root,
            mirror=None,
        )
    assert read_judgements(store.root) == []

    # 3) Same person name modulo case & whitespace
    with pytest.raises(JudgementInvalidError, match="same actor"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="Checked mapping.")],
            reviewer={"kind": "person", "name": "  marielle   russo "},
            proposer=PROPOSER_PERSON,
            parity_store=store.root,
            mirror=None,
        )
    assert read_judgements(store.root) == []

    # 4) Missing proposer fails closed before writing
    with pytest.raises(JudgementInvalidError, match="Proposer actor is required"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="Checked mapping.")],
            reviewer=REVIEWER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    assert read_judgements(store.root) == []


def test_nc1_direct_self_review_in_ledger_caught_by_check(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path, entries=(_make_entry("alpha"),))
    append_judgement(
        store.root,
        {
            "id": f"jdg_{uuid.uuid4().hex[:16]}",
            "step": "review_alias_map",
            "subject": alias_row_subject(snap.registry_id, snap.alias_map[0]),
            "choice": "accept",
            "rationale": "Self-approved directly through judgement chain.",
            "actor": PROPOSER_AGENT,
            "created_at": "2026-12-07T08:05:00+00:00",
        },
        mirror=None,
    )
    chk = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk.ok is False
    assert chk.status == "flagged"
    assert chk.exit_code == 0
    assert chk.rows[0].status == "same_actor"
    assert chk.proposer_checked is True


def test_nc2_distinct_dispatch_ids_in_same_session_allowed(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path)
    res = review_alias_map(
        snap.registry_id,
        [
            AliasRowReview(ref="alpha", choice="accept", rationale="Verified alpha mapping and test."),
            AliasRowReview(ref="beta", choice="accept", rationale="Verified beta mapping and test."),
        ],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    assert len(res.recorded) == 2
    assert res.proposer.dispatch_id == PROPOSER_AGENT["dispatch_id"]
    assert res.reviewer.dispatch_id == REVIEWER_AGENT["dispatch_id"]
    chk = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk.ok is True
    assert chk.status == "pass"
    assert chk.flagged_rows == ()


# ---------------------------------------------------------------------------
# NC3 & NC4: lint-first, batch atomicity, choice & rationale validation
# ---------------------------------------------------------------------------


def test_nc3_lint_failure_refuses_before_any_write_and_threads_kwargs(tmp_path: Path) -> None:
    # 1) Empty note fails lint_alias_map before review write
    bad_entry = _make_entry("alpha", note="")
    store, snap = _build_and_record(tmp_path, entries=(bad_entry,))
    before = len(read_judgements(store.root))
    with pytest.raises(AliasMapReviewError, match="EMPTY_NOTE"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="Looks okay.")],
            reviewer=REVIEWER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    assert len(read_judgements(store.root)) == before

    # 2) Inert row + allowlist_scoped_targets / not_plumbed / proving_outcomes threaded
    inert_entry = _make_entry(
        "gamma",
        targets=("gamma_target",),
        kind="inert",
        parity_test_ids=("tests/test_knobs.py::test_knob_inert_gamma",),
    )
    store2, snap2 = _build_snapshot(tmp_path / "store2", (inert_entry,))
    with pytest.raises(AliasMapReviewError, match="INERT_NOT_IN_ALLOWLIST"):
        review_alias_map(
            snap2.registry_id,
            [AliasRowReview(ref="gamma", choice="accept", rationale="Inert verified.")],
            reviewer=REVIEWER_AGENT,
            proposer=PROPOSER_AGENT,
            not_plumbed=frozenset(),
            allowlist_scoped_targets=frozenset({"gamma_target"}),
            parity_store=store2.root,
            mirror=None,
        )
    assert read_judgements(store2.root) == []

    # Succeeds when not_plumbed + passing proving_outcomes + expected_targets threaded
    res = review_alias_map(
        snap2.registry_id,
        [AliasRowReview(ref="gamma", choice="accept", rationale="Inert proof passes.")],
        reviewer=REVIEWER_AGENT,
        proposer=PROPOSER_AGENT,
        not_plumbed=frozenset({"gamma_target"}),
        allowlist_scoped_targets=frozenset({"gamma_target"}),
        expected_targets=frozenset({"gamma_target"}),
        proving_outcomes={"tests/test_knobs.py::test_knob_inert_gamma": True},
        parity_store=store2.root,
        mirror=None,
    )
    assert len(res.recorded) == 1

    # check_alias_review also threads proving_outcomes / not_plumbed
    chk_fail = check_alias_review(
        snap2.registry_id,
        proposer=PROPOSER_AGENT,
        not_plumbed=frozenset({"gamma_target"}),
        allowlist_scoped_targets=frozenset({"gamma_target"}),
        proving_outcomes={"tests/test_knobs.py::test_knob_inert_gamma": False},
        parity_store=store2.root,
    )
    assert chk_fail.ok is False
    assert chk_fail.lint_ok is False
    assert any(i.code == "INERT_PROVING_TEST_FAILED" for i in chk_fail.lint_issues)


def test_nc4_invalid_choice_scaffold_rationale_and_atomic_batch(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path)
    baseline_count = len(read_judgements(store.root))

    with pytest.raises(AliasMapReviewError, match="Invalid review choice"):
        review_alias_map(
            snap.registry_id,
            [{"ref": "alpha", "choice": "approve", "rationale": "Wrong choice verb."}],
            reviewer=REVIEWER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    assert len(read_judgements(store.root)) == baseline_count

    with pytest.raises(JudgementInvalidError, match="scaffold"):
        review_alias_map(
            snap.registry_id,
            [
                AliasRowReview(ref="alpha", choice="accept", rationale="Valid first row."),
                AliasRowReview(ref="beta", choice="accept", rationale=SCAFFOLD_RATIONALE),
            ],
            reviewer=REVIEWER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    # Atomic pre-validation: first row was NOT written either
    assert len(read_judgements(store.root)) == baseline_count

    with pytest.raises(JudgementInvalidError, match="placeholder"):
        review_alias_map(
            snap.registry_id,
            [AliasRowReview(ref="alpha", choice="accept", rationale="see <placeholder>")],
            reviewer=REVIEWER_AGENT,
            parity_store=store.root,
            mirror=None,
        )
    assert len(read_judgements(store.root)) == baseline_count


# ---------------------------------------------------------------------------
# NC5, NC6, NC7, NC8, NC9: check_alias_review semantics & shadow mode
# ---------------------------------------------------------------------------


def test_nc5_unreviewed_initial_and_baseline_diff(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path)
    chk = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk.ok is False
    assert chk.status == "flagged"
    assert chk.exit_code == 0
    assert [r.status for r in chk.rows] == ["unreviewed", "unreviewed"]

    strict_chk = check_alias_review(snap.registry_id, strict=True, parity_store=store.root)
    assert strict_chk.ok is False
    assert strict_chk.exit_code == 1


def test_nc6_edited_row_becomes_stale_across_snapshot_and_live_file(tmp_path: Path) -> None:
    e_alpha = _make_entry("alpha")
    e_beta = _make_entry("beta")
    store, snap_v1 = _build_and_record(tmp_path, entries=(e_alpha, e_beta))

    review_alias_map(
        snap_v1.registry_id,
        [
            AliasRowReview(ref="alpha", choice="accept", rationale="Alpha verified."),
            AliasRowReview(ref="beta", choice="accept", rationale="Beta verified."),
        ],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    assert check_alias_review(snap_v1.registry_id, parity_store=store.root).ok is True

    # 1) New snapshot reg_v2 where beta's note/targets changed
    e_beta_edited = replace(e_beta, note="cli.py:10 edited rationale")
    snap_v2 = RegistrySnapshot.build(
        surface=snap_v1.surface,
        alias_map=(e_alpha, e_beta_edited),
        axes=(),
        family="demo",
        created_at="2026-12-07T08:10:00+00:00",
    )
    save_registry(store, snap_v2)

    chk_v2 = check_alias_review(
        snap_v2.registry_id,
        baseline_registry_id=snap_v1.registry_id,
        proposer=PROPOSER_AGENT,
        parity_store=store.root,
    )
    assert chk_v2.ok is False
    assert chk_v2.unchanged_refs == ("alpha",)
    assert [r.ref for r in chk_v2.rows] == ["beta"]
    assert chk_v2.rows[0].status == "stale"
    assert len(chk_v2.rows[0].stale_judgement_ids) == 1

    # 2) Live alias_map.toml override on snap_v1 catches uncommitted edit
    live_toml = tmp_path / "live_alias_map.toml"
    live_toml.write_text(
        """[[row]]
ref = "alpha"
targets = ["alpha"]
equivalence = "identical"
parity_test_ids = ["tests/test_knobs.py::test_knob_semantics_alpha"]
note = "cli.py:10 verified"

[[row]]
ref = "beta"
targets = ["beta_renamed"]
equivalence = "identical"
parity_test_ids = ["tests/test_knobs.py::test_knob_semantics_beta"]
note = "cli.py:10 verified"
""",
        encoding="utf-8",
    )
    chk_live = check_alias_review(
        snap_v1.registry_id,
        alias_map_path=live_toml,
        parity_store=store.root,
    )
    assert chk_live.ok is False
    by_ref = {r.ref: r for r in chk_live.rows}
    assert by_ref["alpha"].status == "accepted"
    assert by_ref["beta"].status == "stale"


def test_nc7_and_nc8_reject_comment_supersession_and_trailing_comment(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path)

    # NC7: reject on alpha, comment on beta
    res1 = review_alias_map(
        snap.registry_id,
        [
            AliasRowReview(ref="alpha", choice="reject", rationale="Target name mismatch."),
            AliasRowReview(ref="beta", choice="comment", rationale="Clarify edge-case default."),
        ],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    chk1 = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk1.ok is False
    by_ref1 = {r.ref: r for r in chk1.rows}
    assert by_ref1["alpha"].status == "rejected"
    assert by_ref1["beta"].status == "commented"

    # NC8 part 1: supersede both reject & comment with accept -> ok=True
    reject_id = next(r.id for r in res1.recorded if r.choice == "reject")
    comment_id = next(r.id for r in res1.recorded if r.choice == "comment")
    review_alias_map(
        snap.registry_id,
        [
            AliasRowReview(
                ref="alpha",
                choice="accept",
                rationale="Re-checked target mapping; verified accurate.",
                supersedes=reject_id,
            ),
            AliasRowReview(
                ref="beta",
                choice="accept",
                rationale="Clarification satisfied.",
                supersedes=comment_id,
            ),
        ],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    chk2 = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk2.ok is True
    assert all(r.status == "accepted" for r in chk2.rows)

    # NC8 part 2: trailing un-superseded comment after accept must flag commented
    review_alias_map(
        snap.registry_id,
        [
            AliasRowReview(
                ref="beta",
                choice="comment",
                rationale="Follow-up question raised after acceptance.",
            )
        ],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    chk3 = check_alias_review(snap.registry_id, parity_store=store.root)
    assert chk3.ok is False
    by_ref3 = {r.ref: r for r in chk3.rows}
    assert by_ref3["alpha"].status == "accepted"
    assert by_ref3["beta"].status == "commented"


def test_nc9_unchanged_row_ignored_vs_baseline_and_broken_chain_clean(tmp_path: Path) -> None:
    e_alpha = _make_entry("alpha")
    e_beta = _make_entry("beta")
    store, snap_v1 = _build_and_record(tmp_path, entries=(e_alpha,))

    # snap_v2 adds beta while leaving alpha unchanged
    snap_v2 = RegistrySnapshot.build(
        surface=ReferenceSurface(
            commits={"demo": "a" * 40},
            knobs=(_make_knob("alpha"), _make_knob("beta")),
            extractor="manual",
        ),
        alias_map=(e_alpha, e_beta),
        axes=(),
        family="demo",
        created_at="2026-12-07T08:15:00+00:00",
    )
    save_registry(store, snap_v2)

    # Only beta is changed; reviewing only beta passes when baseline_registry_id=snap_v1
    review_alias_map(
        snap_v2.registry_id,
        [AliasRowReview(ref="beta", choice="accept", rationale="Added beta row verified.")],
        reviewer=REVIEWER_AGENT,
        proposer=PROPOSER_AGENT,
        baseline_registry_id=snap_v1.registry_id,
        only_changed=True,
        parity_store=store.root,
        mirror=None,
    )
    chk_ok = check_alias_review(
        snap_v2.registry_id,
        baseline_registry_id=snap_v1.registry_id,
        proposer=PROPOSER_AGENT,
        parity_store=store.root,
    )
    assert chk_ok.ok is True
    assert chk_ok.unchanged_refs == ("alpha",)
    assert [r.ref for r in chk_ok.rows] == ["beta"]

    # Tamper with the judgement ledger file -> broken chain flagged cleanly without crashing CI
    ledger_dir = store.root / "judgements" / "ledger"
    entry_file = sorted(ledger_dir.glob("entry_*.parquet"))[0]
    entry_file.write_bytes(b"corrupted-parquet-bytes")
    assert verify_judgement_chain(store.root).ok is False

    chk_broken = check_alias_review(
        snap_v2.registry_id,
        baseline_registry_id=snap_v1.registry_id,
        proposer=PROPOSER_AGENT,
        parity_store=store.root,
    )
    assert chk_broken.ok is False
    assert chk_broken.chain_ok is False
    assert chk_broken.chain_reason != ""
    assert chk_broken.status == "flagged"
    assert chk_broken.exit_code == 0

    chk_broken_strict = check_alias_review(
        snap_v2.registry_id,
        baseline_registry_id=snap_v1.registry_id,
        proposer=PROPOSER_AGENT,
        strict=True,
        parity_store=store.root,
    )
    assert chk_broken_strict.exit_code == 1


def test_require_proposer_flags_missing_build_judgement(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path, entries=(_make_entry("alpha"),), record_build=False)
    append_judgement(
        store.root,
        {
            "id": f"jdg_{uuid.uuid4().hex[:16]}",
            "step": "review_alias_map",
            "subject": alias_row_subject(snap.registry_id, snap.alias_map[0]),
            "choice": "accept",
            "rationale": "Directly appended without build_alias_map.",
            "actor": REVIEWER_AGENT,
            "created_at": "2026-12-07T08:05:00+00:00",
        },
        mirror=None,
    )
    chk = check_alias_review(snap.registry_id, require_proposer=True, parity_store=store.root)
    assert chk.ok is False
    assert chk.proposer_checked is False
    assert chk.rows[0].status == "proposer_missing"


def test_resolve_alias_proposer_conflict_raises(tmp_path: Path) -> None:
    store, snap = _build_and_record(tmp_path)
    resolved = resolve_alias_proposer(store.root, snap.registry_id)
    assert resolved is not None
    assert resolved.dispatch_id == PROPOSER_AGENT["dispatch_id"]

    with pytest.raises(AliasMapReviewError, match="does not match recorded build_alias_map"):
        resolve_alias_proposer(store.root, snap.registry_id, proposer=REVIEWER_AGENT)


# ---------------------------------------------------------------------------
# NC10: Mode-state TOML & shadow write isolation enforcer
# ---------------------------------------------------------------------------


def test_nc10_mode_state_toml_valid_and_enforcer_resolves() -> None:
    ms_path = REPO_ROOT / ".praxia" / "mode_state" / "parity.alias_review.toml"
    data = load_gate_mode_state(ms_path)
    validate_gate_mode_state(data, where=str(ms_path))
    assert data["feature"]["name"] == ALIAS_REVIEW_FEATURE
    assert data["ladder"]["current_stage"] == "advisory"
    assert data["promotion"]["target_stage"] == "enforce"
    assert data["shadow"]["writes_isolated"] is True
    sym = data["shadow"]["writes_isolated_enforced_by"]
    fn = resolve_enforcer_symbol(sym, repo_root=REPO_ROOT)
    assert callable(fn)


def test_alias_review_shadow_writes_isolated(tmp_path: Path) -> None:
    """Enforcer proving PF5 alias_review shadow check writes nothing outside shadow_log_dir."""
    store, snap = _build_and_record(tmp_path, entries=(_make_entry("alpha"),))
    review_alias_map(
        snap.registry_id,
        [AliasRowReview(ref="alpha", choice="accept", rationale="Verified alpha mapping.")],
        reviewer=REVIEWER_AGENT,
        parity_store=store.root,
        mirror=None,
    )
    shadow_log = tmp_path / "shadow_log"

    def _baseline_fn() -> dict[str, Any]:
        res = check_alias_review(snap.registry_id, parity_store=store.root)
        return {"ok": res.ok, "status": res.status, "flagged": len(res.flagged_rows)}

    def _shadow_fn() -> dict[str, Any]:
        res = check_alias_review(
            snap.registry_id,
            shadow_log_dir=shadow_log,
            emit_shadow=True,
            parity_store=store.root,
        )
        flush_shadow_pipeline()
        return {"ok": res.ok, "status": res.status, "flagged": len(res.flagged_rows)}

    try:
        iso = check_gate_writes_isolated(
            _baseline_fn,
            _shadow_fn,
            live_roots=[store.root],
            shadow_log_dir=shadow_log,
            feature=ALIAS_REVIEW_FEATURE,
            enforced_by="tests/test_registry_review.py::test_alias_review_shadow_writes_isolated",
        )
    finally:
        shutdown_pipeline()

    assert iso.passed is True
    assert iso.live_output_identical is True
    assert iso.leaked_paths == []


# ---------------------------------------------------------------------------
# CLI & MCP integration (no mocks)
# ---------------------------------------------------------------------------


def test_cli_review_and_review_check_roundtrip(tmp_path: Path) -> None:
    from tests._cyclopts_runner import CyclopticRunner

    runner = CyclopticRunner()
    store, snap = _build_and_record(tmp_path)

    # Initial check in shadow mode: ok=False, exit_code=0
    res_init = runner.invoke(
        app,
        ["registry", "review-check", snap.registry_id, "--parity-store", str(store.root), "--json"],
    )
    assert res_init.exit_code == 0, res_init.output
    init_payload = json.loads(res_init.output)
    assert init_payload["ok"] is False
    assert init_payload["status"] == "flagged"

    # --strict exits 1 when flagged
    res_strict = runner.invoke(
        app,
        [
            "registry",
            "review-check",
            snap.registry_id,
            "--parity-store",
            str(store.root),
            "--strict",
            "--json",
        ],
    )
    assert res_strict.exit_code == 1

    # Batch review via --reviews TOML
    reviews_file = tmp_path / "reviews.toml"
    reviews_file.write_text(
        """[[reviews]]
ref = "alpha"
choice = "accept"
rationale = "Alpha mapping matches reference."

[[reviews]]
ref = "beta"
choice = "accept"
rationale = "Beta mapping matches reference."
""",
        encoding="utf-8",
    )
    res_rev = runner.invoke(
        app,
        [
            "registry",
            "review",
            snap.registry_id,
            "--reviews",
            str(reviews_file),
            "--reviewer-kind",
            "agent",
            "--reviewer-name",
            "reviewer-agent",
            "--reviewer-session-id",
            "sess-shared",
            "--reviewer-dispatch-id",
            "dsp_0000000000000002",
            "--parity-store",
            str(store.root),
            "--json",
        ],
    )
    assert res_rev.exit_code == 0, res_rev.output
    rev_payload = json.loads(res_rev.output)
    assert rev_payload["ok"] is True
    assert rev_payload["recorded_count"] == 2

    # Check with --strict and --shadow-log-dir passes (exit 0) and writes shadow verdict
    shadow_dir = tmp_path / "cli_shadow"
    try:
        res_pass = runner.invoke(
            app,
            [
                "registry",
                "review-check",
                snap.registry_id,
                "--parity-store",
                str(store.root),
                "--strict",
                "--shadow-log-dir",
                str(shadow_dir),
                "--json",
            ],
        )
    finally:
        shutdown_pipeline()
    assert res_pass.exit_code == 0, res_pass.output
    pass_payload = json.loads(res_pass.output)
    assert pass_payload["ok"] is True
    assert pass_payload["shadow_verdict_emitted"] is True


def test_mcp_registry_review_and_review_check_roundtrip(tmp_path: Path, monkeypatch) -> None:
    token_file = tmp_path / "mcp_token"
    monkeypatch.setenv("BTH_MCP_TOKEN_PATH", str(token_file))
    monkeypatch.setattr(mcp_auth, "_stdio_transport", False)
    monkeypatch.delenv("BTH_MCP_REQUIRE_TOKEN", raising=False)

    store, snap = _build_and_record(tmp_path)

    # Read-only registry_review_check needs no token
    chk0 = asyncio.run(
        mcp_registry_review_check_tool(registry_id=snap.registry_id, parity_store=str(store.root))
    )
    assert chk0["ok"] is False
    assert chk0["status"] == "flagged"

    # Write tool registry_review requires token
    unauth = asyncio.run(
        mcp_registry_review_tool(
            registry_id=snap.registry_id,
            reviews=[{"ref": "alpha", "choice": "accept", "rationale": "Verified."}],
            reviewer=REVIEWER_AGENT,
            parity_store=str(store.root),
        )
    )
    assert unauth["ok"] is False
    assert unauth["error_code"] == BathosErrorCode.AUTH_ERROR.value

    token = get_or_create_token()

    # Same-actor returns structured JudgementInvalidError envelope
    same_res = asyncio.run(
        mcp_registry_review_tool(
            registry_id=snap.registry_id,
            reviews=[{"ref": "alpha", "choice": "accept", "rationale": "Self-review."}],
            reviewer=PROPOSER_AGENT,
            parity_store=str(store.root),
            token=token,
        )
    )
    assert same_res["ok"] is False
    assert same_res["error_code"] == BathosErrorCode.DOCUMENT_INVALID.value

    # Independent reviewer succeeds
    ok_res = asyncio.run(
        mcp_registry_review_tool(
            registry_id=snap.registry_id,
            reviews=[
                {"ref": "alpha", "choice": "accept", "rationale": "Alpha verified."},
                {"ref": "beta", "choice": "accept", "rationale": "Beta verified."},
            ],
            reviewer=REVIEWER_AGENT,
            parity_store=str(store.root),
            token=token,
        )
    )
    assert ok_res["ok"] is True
    assert ok_res["recorded_count"] == 2

    chk1 = asyncio.run(
        mcp_registry_review_check_tool(registry_id=snap.registry_id, parity_store=str(store.root))
    )
    assert chk1["ok"] is True
    assert chk1["status"] == "pass"


def test_diff_alias_maps_reports_all_categories() -> None:
    a = _make_entry("a")
    b1 = _make_entry("b", note="v1")
    b2 = _make_entry("b", note="v2")
    c = _make_entry("c")
    d = _make_entry("d")

    diff = diff_alias_maps((a, b2, c), (a, b1, d))
    assert diff.added == ("c",)
    assert diff.modified == ("b",)
    assert diff.unchanged == ("a",)
    assert diff.removed == ("d",)
    assert diff.changed_refs == ("b", "c")


@pytest.mark.parametrize(
    ("stage", "target_stage", "expected_strict", "expected_exit"),
    [
        ("shadow", "advisory", False, 0),
        ("advisory", "enforce", False, 0),
        ("enforce", "enforce", True, 1),
    ],
)
def test_alias_review_stage_defaults_strict_only_in_enforce(
    tmp_path: Path,
    stage: str,
    target_stage: str,
    expected_strict: bool,
    expected_exit: int,
) -> None:
    store, snap = _build_and_record(tmp_path)
    ms_file = tmp_path / f"parity.alias_review.{stage}.toml"
    ms_file.write_text(
        render_gate_mode_state_template(
            ALIAS_REVIEW_FEATURE,
            description="Stage test",
            enforcer_symbol="tests/test_registry_review.py::test_alias_review_shadow_writes_isolated",
            threshold_basis="Stage test basis",
            current_stage=stage,
            target_stage=target_stage,
        ),
        encoding="utf-8",
    )
    chk = check_alias_review(snap.registry_id, parity_store=store.root, mode_state_path=ms_file)
    assert chk.ok is False
    assert chk.status == "flagged"
    assert chk.stage == stage
    assert chk.strict is expected_strict
    assert chk.exit_code == expected_exit
