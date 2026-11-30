"""Judgement records: schema, content rules, same-actor rule, own chain, supersession (spec 261123 §10.2, WP14)."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

import bathos.env_capture as env_capture
from bathos.parity import judgement as jd
from bathos.parity import ledger as pl
from bathos.parity.judgement import (
    SCAFFOLD_RATIONALE,
    SCAFFOLD_WRONG_IF,
    JudgementActor,
    JudgementAppendError,
    JudgementConflictError,
    JudgementInvalidError,
    JudgementNotFoundError,
    JudgementSecretError,
    JudgementTranscriptError,
    append_judgement,
    load_judgement,
    parse_actor,
    parse_judgement,
    read_judgements,
    same_actor,
    superseded_by,
    validate_judgement_for_step,
    validate_judgement_without_actor_check,
    validate_recorded_judgement,
    verify_judgement_chain,
)
from bathos.parity.ledger import append_entry, check_index_against_scan
from bathos.parity.store import ParityStore

SHA = "a" * 64
DISPATCH = "dsp_0000000000000001"
AGENT = {
    "kind": "agent",
    "name": "specification-specialist",
    "model": "claude-model-x",
    "session_id": "sess-1",
    "dispatch_id": DISPATCH,
    "agent_id": "agt-1",
}
OTHER_AGENT = {"kind": "agent", "name": "reviewer", "session_id": "sess-2", "dispatch_id": "dsp_0000000000000002"}


def _record(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "jdg_0123456789abcdef",
        "step": "choose_metric",
        "subject": "record:rec-1/use:use-1",
        "choice": "spearman_rho >= 0.98",
        "rationale": "Rank agreement is what the downstream selection depends on.",
        "alternatives": [{"option": "max_abs_diff <= 1e-4", "why_set_aside": "too strict for float32"}],
        "wrong_if": "top-10 overlap drops below 0.9 while rho stays above 0.98",
        "actor": dict(AGENT),
        "created_at": "2026-11-30T10:00:00+00:00",
    }
    for key, value in over.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _amend(**over: Any) -> dict[str, Any]:
    base = _record(
        id="jdg_2222222222222222",
        step="amend",
        subject="record:rec-1/use:use-1",
        wrong_if=None,
        observed=["obs-1"],
        evidence=[{"observation_id": "obs-1", "bears_on": ["entry-1"]}],
        why_original_wrong="the old tolerance was looser than the floor",
    )
    for key, value in over.items():
        if value is None:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir()
    return root


def _actor(**over: Any) -> JudgementActor:
    data = {k: v for k, v in {**AGENT, **over}.items() if v is not None}
    return parse_actor(data)


# --- schema and content rules ----------------------------------------------


def test_valid_choose_metric_round_trips_through_parse() -> None:
    rec = parse_judgement(_record())
    assert rec.step == "choose_metric"
    assert rec.actor.dispatch_id == DISPATCH
    assert parse_judgement(rec.to_dict()) == rec


def test_wrapped_judgement_table_is_accepted() -> None:
    assert parse_judgement({"judgement": _record()}).id == "jdg_0123456789abcdef"


def test_choose_metric_without_alternatives_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="alternative"):
        parse_judgement(_record(alternatives=[]))


def test_choose_rng_without_alternatives_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="alternative"):
        parse_judgement(_record(step="choose_rng", alternatives=[], wrong_if=None))


def test_choose_metric_without_wrong_if_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="wrong_if"):
        parse_judgement(_record(wrong_if=None))


def test_set_tolerance_without_wrong_if_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="wrong_if"):
        parse_judgement(_record(step="set_tolerance", wrong_if=None))


def test_exact_scaffold_rationale_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(rationale=SCAFFOLD_RATIONALE))


def test_scaffold_rationale_differing_in_case_space_and_punctuation_is_refused() -> None:
    variant = "  " + SCAFFOLD_RATIONALE.upper().replace("REQUIRED:", "required:").replace(".", "") + "   "
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(rationale=variant))


def test_wrong_if_equal_to_scaffold_text_is_refused_after_normalising() -> None:
    variant = SCAFFOLD_WRONG_IF.replace("name", "Name").replace("  ", " ") + "!!"
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(wrong_if=variant))


def test_unknown_step_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="step"):
        parse_judgement(_record(step="choose_something_else"))


def test_every_listed_step_is_accepted_with_its_own_requirements() -> None:
    for step in jd.JUDGEMENT_STEPS:
        if step == "amend":
            continue
        data = _record(step=step, wrong_if="an observation", alternatives=[{"option": "o", "why_set_aside": "w"}])
        assert parse_judgement(data).step == step


def test_secret_in_free_text_is_refused_and_not_echoed() -> None:
    token = "ghp_" + "A" * 36
    with pytest.raises(JudgementSecretError) as info:
        parse_judgement(_record(rationale=f"used {token} to fetch"))
    assert "rationale" in str(info.value)
    assert token not in str(info.value)


def test_secret_in_actor_precedent_and_departure_reason_is_refused() -> None:
    token = "ghp_" + "D" * 36
    with pytest.raises(JudgementSecretError, match="actor.name"):
        parse_judgement(_record(actor={"kind": "person", "name": token}))
    with pytest.raises(JudgementSecretError, match="precedent.followed"):
        parse_judgement(_record(precedent={"followed": [token], "departure_reason": ""}))
    with pytest.raises(JudgementSecretError, match="precedent.departure_reason"):
        parse_judgement(_record(precedent={"followed": [], "departure_reason": token}))


def test_the_secret_scan_uses_the_shared_pattern_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env_capture, "_SECRET_VALUE_RE", re.compile(r"CANARY-XYZ"))
    with pytest.raises(JudgementSecretError, match="choice"):
        parse_judgement(_record(choice="uses CANARY-XYZ here"))
    # The default pattern no longer applies: a GitHub-shaped token passes once the shared pattern is replaced.
    parse_judgement(_record(choice="ghp_" + "E" * 36))


def test_rationale_is_the_only_name_for_the_reason() -> None:
    data = _record(rationale=None)
    data["reason"] = "the stub's name"
    with pytest.raises(JudgementInvalidError, match="unknown field.*reason"):
        parse_judgement(data)
    with pytest.raises(JudgementInvalidError, match="rationale is required"):
        parse_judgement(_record(rationale=None))


def test_agent_actor_missing_both_ids_is_invalid_not_different() -> None:
    with pytest.raises(JudgementInvalidError, match="dispatch_id or session_id"):
        parse_judgement(_record(actor={"kind": "agent", "name": "x", "model": "m"}))


def test_actor_kind_must_be_agent_or_person() -> None:
    with pytest.raises(JudgementInvalidError, match="actor.kind"):
        parse_judgement(_record(actor={"kind": "robot", "name": "x"}))


def test_bad_id_and_unknown_top_level_field_are_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="id"):
        parse_judgement(_record(id="jdg_XYZ"))
    data = _record()
    data["reasn"] = "typo"
    with pytest.raises(JudgementInvalidError, match="unknown field"):
        parse_judgement(data)


def test_unedited_placeholders_are_refused_in_any_field() -> None:
    with pytest.raises(JudgementInvalidError, match="placeholder"):
        parse_judgement(_record(subject="record:<record id>/use:<use id>"))
    with pytest.raises(JudgementInvalidError, match="placeholder"):
        parse_judgement(_record(actor={"kind": "agent", "name": "x", "dispatch_id": "<dispatch id>"}))
    with pytest.raises(JudgementInvalidError, match="scaffold text"):
        parse_judgement(_record(choice="REQUIRED: fill this in"))


# --- amend record shape (spec §3.17.4) --------------------------------------


def test_a_complete_amend_record_is_accepted() -> None:
    rec = parse_judgement(_amend())
    assert rec.amend["observed"] == ["obs-1"]
    assert rec.amend["evidence"] == [{"observation_id": "obs-1", "bears_on": ["entry-1"]}]


def test_amend_requires_observed() -> None:
    with pytest.raises(JudgementInvalidError, match="observed"):
        parse_judgement(_amend(observed=None))


def test_amend_evidence_must_be_items_not_strings() -> None:
    with pytest.raises(JudgementInvalidError, match="evidence"):
        parse_judgement(_amend(evidence=["obs-1"]))


def test_amend_evidence_item_needs_exactly_observation_id_and_bears_on() -> None:
    with pytest.raises(JudgementInvalidError, match="observation_id and bears_on"):
        parse_judgement(_amend(evidence=[{"observation_id": "obs-1"}]))
    with pytest.raises(JudgementInvalidError, match="observation_id and bears_on"):
        parse_judgement(_amend(evidence=[{"observation_id": "obs-1", "bears_on": ["e"], "extra": 1}]))


def test_amend_evidence_bears_on_must_name_entries() -> None:
    with pytest.raises(JudgementInvalidError, match="bears_on"):
        parse_judgement(_amend(evidence=[{"observation_id": "obs-1", "bears_on": []}]))


def test_amend_requires_why_original_wrong_and_alternatives() -> None:
    with pytest.raises(JudgementInvalidError, match="why_original_wrong"):
        parse_judgement(_amend(why_original_wrong=None))
    with pytest.raises(JudgementInvalidError, match="alternative"):
        parse_judgement(_amend(alternatives=[]))


def test_derived_from_observation_is_not_an_amend_field() -> None:
    with pytest.raises(JudgementInvalidError, match="unknown field.*derived_from_observation"):
        parse_judgement(_amend(derived_from_observation=["obs-1"]))


def test_amend_only_fields_are_refused_on_other_steps() -> None:
    with pytest.raises(JudgementInvalidError, match="unknown field"):
        parse_judgement(_record(observed=["obs-1"]))


# --- actors and the same-actor rule (owner decision 2026-11-30) -------------


def test_dispatch_id_is_stripped_and_stored_stripped() -> None:
    assert parse_actor(dict(AGENT, dispatch_id="  " + DISPATCH + "  ")).dispatch_id == DISPATCH


def test_whitespace_only_dispatch_id_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="dispatch_id must not be empty"):
        parse_actor(dict(AGENT, dispatch_id="   "))


def test_dispatch_id_must_have_the_minted_form() -> None:
    with pytest.raises(JudgementInvalidError, match="dsp_"):
        parse_actor(dict(AGENT, dispatch_id="DSP_0000000000000001"))
    with pytest.raises(JudgementInvalidError, match="dsp_"):
        parse_actor(dict(AGENT, dispatch_id="dsp_xyz"))


def test_placeholder_dispatch_id_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="placeholder"):
        parse_actor(dict(AGENT, dispatch_id="<dispatch id>"))


def test_control_characters_in_an_actor_field_are_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="control character"):
        parse_actor(dict(AGENT, session_id="sess\x00-1"))


def test_same_dispatch_id_is_the_same_actor() -> None:
    assert same_actor(_actor(session_id="s1", dispatch_id=DISPATCH), _actor(session_id="s2", dispatch_id=DISPATCH))


def test_different_dispatch_ids_in_one_session_are_different_actors() -> None:
    assert not same_actor(_actor(dispatch_id=DISPATCH), _actor(dispatch_id="dsp_0000000000000002"))


def test_dispatch_ids_are_compared_exactly_after_stripping() -> None:
    a = _actor(dispatch_id=DISPATCH)
    b = parse_actor(dict(AGENT, dispatch_id=" " + DISPATCH + " "))
    assert same_actor(a, b)
    upper = JudgementActor(kind="agent", name="x", dispatch_id=DISPATCH.upper())
    assert not same_actor(a, upper)


def test_session_ids_differing_in_case_are_different_actors() -> None:
    a = _actor(dispatch_id=None, session_id="Sess-1")
    b = _actor(dispatch_id=None, session_id="sess-1")
    assert not same_actor(a, b)


def test_no_dispatch_ids_and_same_session_is_the_same_actor() -> None:
    a = _actor(dispatch_id=None, session_id="main-session")
    b = _actor(dispatch_id=None, session_id="main-session")
    assert same_actor(a, b)


def test_one_side_with_a_dispatch_id_is_different_from_one_without() -> None:
    assert not same_actor(_actor(dispatch_id=DISPATCH), _actor(dispatch_id=None, session_id="sess-1"))


def test_persons_are_the_same_when_names_differ_only_in_case_and_spacing() -> None:
    p = parse_actor({"kind": "person", "name": "Marielle Russo"})
    q = parse_actor({"kind": "person", "name": "marielle  russo"})
    r = parse_actor({"kind": "person", "name": "Someone Else"})
    assert same_actor(p, q)
    assert not same_actor(p, r)


def test_agent_and_person_are_never_the_same() -> None:
    person = parse_actor({"kind": "person", "name": "specification-specialist"})
    assert not same_actor(_actor(), person)


def test_validate_refuses_the_same_actor_as_not_actor() -> None:
    rec = parse_judgement(_record())
    with pytest.raises(JudgementInvalidError, match="same actor"):
        validate_judgement_for_step(rec, "choose_metric", not_actor=dict(AGENT, session_id="other"))
    other = dict(AGENT, dispatch_id="dsp_0000000000000009")
    assert validate_judgement_for_step(rec, "choose_metric", not_actor=other) is rec


def test_not_actor_is_required() -> None:
    rec = parse_judgement(_record())
    with pytest.raises(TypeError):
        validate_judgement_for_step(rec, "choose_metric")  # type: ignore[call-arg]


def test_an_unidentifiable_not_actor_object_raises_rather_than_comparing_as_different() -> None:
    rec = parse_judgement(_record())
    no_ids = JudgementActor(kind="agent", name="x")
    with pytest.raises(JudgementInvalidError, match="dispatch_id or session_id"):
        validate_judgement_for_step(rec, "choose_metric", not_actor=no_ids)


def test_an_unidentifiable_recorded_actor_raises() -> None:
    bad = JudgementActor(kind="agent", name="x")
    rec = jd.JudgementRecord(
        **{**parse_judgement(_record()).__dict__, "actor": bad},
    )
    with pytest.raises(JudgementInvalidError, match="dispatch_id or session_id"):
        validate_judgement_for_step(rec, "choose_metric", not_actor=dict(AGENT, dispatch_id="dsp_0000000000000009"))


def test_validate_refuses_a_wrong_step() -> None:
    with pytest.raises(JudgementInvalidError, match="for step"):
        validate_judgement_for_step(_record(), "set_tolerance", not_actor=OTHER_AGENT)


def test_the_no_independence_function_checks_step_only() -> None:
    rec = validate_judgement_without_actor_check(_record(), "choose_metric")
    assert rec.step == "choose_metric"
    with pytest.raises(JudgementInvalidError, match="for step"):
        validate_judgement_without_actor_check(_record(), "set_tolerance")


def test_a_never_appended_record_passes_the_pure_validator(tmp_path: Path) -> None:
    rec = validate_judgement_for_step(_record(), "choose_metric", not_actor=OTHER_AGENT)
    assert rec.id == "jdg_0123456789abcdef"
    assert not (tmp_path / "judgements").exists()


# --- the judgement chain ----------------------------------------------------


def test_append_then_load_returns_the_same_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record(), mirror=None)
    assert load_judgement(store, rec.id) == rec
    assert [r.id for r in read_judgements(store)] == [rec.id]
    assert verify_judgement_chain(store).ok


def test_amend_record_round_trips_through_the_chain(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _amend(), mirror=None)
    assert load_judgement(store, rec.id) == rec


def test_judgement_survives_a_rebuild_of_the_declaration_index(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record(), mirror=None)
    (store / "ledger_index.json").write_text("{}", encoding="utf-8")
    pl.refresh_index(store, persist=True)
    assert load_judgement(store, rec.id) == rec


def test_judgements_live_in_their_own_chain_not_the_declaration_chain(tmp_path: Path) -> None:
    store = _store(tmp_path)
    decl_sha = ParityStore(store).put_bytes(b'[parity]\nrecord_id = "rec-1"\n')
    append_entry(
        store,
        kind=pl.KIND_DECLARATION,
        record_id="rec-1",
        declaration_sha256=decl_sha,
        pair_key='["x","wheel","{}"]',
        payload={},
    )
    append_judgement(store, _record(), mirror=None)
    assert [e.kind for e in pl.read_entries(store)] == [pl.KIND_DECLARATION]
    verdict = check_index_against_scan(store, lambda _s, _d, _r: 0)
    assert verdict.ok, verdict


def test_duplicate_id_is_refused_as_append_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record(), mirror=None)
    with pytest.raises(JudgementConflictError):
        append_judgement(store, _record(choice="a different choice"), mirror=None)
    assert len(read_judgements(store)) == 1


def test_supersedes_must_name_a_recorded_judgement(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(JudgementInvalidError, match="not recorded"):
        append_judgement(store, _record(supersedes="jdg_ffffffffffffffff"), mirror=None)
    first = append_judgement(store, _record(), mirror=None)
    second = append_judgement(store, _record(id="jdg_1111111111111111", supersedes=first.id), mirror=None)
    assert [r.id for r in read_judgements(store)] == [first.id, second.id]
    assert superseded_by(store, first.id) == second.id


def test_supersedes_must_match_step_and_subject(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = append_judgement(store, _record(), mirror=None)
    with pytest.raises(JudgementInvalidError, match="same step and subject"):
        append_judgement(
            store,
            _record(id="jdg_1111111111111111", subject="record:other/use:x", supersedes=first.id),
            mirror=None,
        )


def test_one_record_cannot_be_superseded_twice(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111", supersedes=first.id), mirror=None)
    with pytest.raises(JudgementConflictError, match="superseded"):
        append_judgement(store, _record(id="jdg_2222222222222222", supersedes=first.id), mirror=None)


def test_validate_recorded_refuses_a_superseded_judgement_unless_history_is_asked_for(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111", supersedes=first.id), mirror=None)
    with pytest.raises(JudgementInvalidError, match="superseded by jdg_1111111111111111"):
        validate_recorded_judgement(store, first.id, "choose_metric", not_actor=OTHER_AGENT)
    rec = validate_recorded_judgement(
        store, first.id, "choose_metric", not_actor=OTHER_AGENT, allow_superseded=True
    )
    assert rec.id == first.id


def test_validate_recorded_refuses_an_unrecorded_id_and_a_wrong_actor(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(JudgementNotFoundError):
        validate_recorded_judgement(store, "jdg_0123456789abcdef", "choose_metric", not_actor=OTHER_AGENT)
    rec = append_judgement(store, _record(), mirror=None)
    with pytest.raises(JudgementInvalidError, match="same actor"):
        validate_recorded_judgement(store, rec.id, "choose_metric", not_actor=AGENT)
    assert validate_recorded_judgement(store, rec.id, "choose_metric", not_actor=OTHER_AGENT) == rec


def test_validate_recorded_refuses_a_broken_chain(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111"), mirror=None)
    _edit_entry_payload(store, 1, "Rank agreement", "Edited text")
    with pytest.raises(JudgementInvalidError, match="broken"):
        validate_recorded_judgement(store, rec.id, "choose_metric", not_actor=OTHER_AGENT)


def _edit_entry_payload(store: Path, seq: int, old: str, new: str) -> None:
    entry = next((store / "judgements" / "ledger").glob(f"entry_{seq:012d}.parquet"))
    table = pq.read_table(entry).to_pydict()
    table["payload"][0] = table["payload"][0].replace(old, new)
    pq.write_table(_as_table(table), entry)


def _as_table(columns: dict[str, list[Any]]) -> Any:
    import pyarrow as pa

    return pa.table(columns, schema=pl._SCHEMA)


def test_append_refuses_to_write_to_a_broken_chain(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111"), mirror=None)
    _edit_entry_payload(store, 1, "Rank agreement", "Edited text")
    with pytest.raises(JudgementAppendError, match="broken"):
        append_judgement(store, _record(id="jdg_2222222222222222"), mirror=None)
    assert [e.record_id for e in pl.read_entries(store / "judgements")] == [
        "jdg_0123456789abcdef",
        "jdg_1111111111111111",
    ]


def test_editing_a_stored_entry_breaks_the_chain_and_load_refuses(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111"), mirror=None)
    _edit_entry_payload(store, 2, "Rank agreement", "Edited text")
    assert not verify_judgement_chain(store).ok
    with pytest.raises(JudgementInvalidError):
        load_judgement(store, "jdg_1111111111111111")


def test_deleted_middle_entry_is_a_gap(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record(), mirror=None)
    append_judgement(store, _record(id="jdg_1111111111111111"), mirror=None)
    append_judgement(store, _record(id="jdg_2222222222222222"), mirror=None)
    (store / "judgements" / "ledger" / "entry_000000000002.parquet").unlink()
    verdict = verify_judgement_chain(store)
    assert not verdict.ok
    assert verdict.first_broken == "000000000002"


def test_failed_durable_append_raises_and_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)

    def boom(*_args: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(jd, "append_entry", boom)
    with pytest.raises(JudgementAppendError):
        append_judgement(store, _record(), mirror=None)
    monkeypatch.undo()
    with pytest.raises(JudgementNotFoundError):
        load_judgement(store, "jdg_0123456789abcdef")


def test_read_only_store_raises_append_error_not_a_traceback(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    store = _store(tmp_path)
    os.chmod(store, 0o500)
    try:
        with pytest.raises(JudgementAppendError, match="durable append|cannot"):
            append_judgement(store, _record(), mirror=None)
    finally:
        os.chmod(store, 0o700)


def test_unreadable_ledger_entry_raises_append_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ledger = store / "judgements" / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "entry_000000000001.parquet").write_bytes(b"not parquet at all")
    with pytest.raises(JudgementAppendError):
        append_judgement(store, _record(), mirror=None)


def test_read_path_does_not_reapply_content_rules_after_the_scan_is_widened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record(rationale="a note with widened-marker in it"), mirror=None)
    monkeypatch.setattr(env_capture, "_SECRET_VALUE_RE", re.compile(r"widened-marker"))
    assert load_judgement(store, rec.id) == rec
    assert [r.id for r in read_judgements(store)] == [rec.id]
    with pytest.raises(JudgementSecretError):
        append_judgement(store, _record(id="jdg_3333333333333333", rationale="widened-marker again"), mirror=None)


def _append_worker(store: str, record_json: str, barrier: Any, queue: Any) -> None:
    barrier.wait()
    try:
        append_judgement(store, json.loads(record_json), mirror=None)
        queue.put("ok")
    except JudgementConflictError:
        queue.put("conflict")
    except Exception as exc:  # noqa: BLE001 - the test reports what the worker met
        queue.put(f"error:{type(exc).__name__}")


def test_two_processes_appending_the_same_id_yield_exactly_one_success(tmp_path: Path) -> None:
    store = _store(tmp_path)
    ctx = multiprocessing.get_context("spawn")  # fork warns in a multi-threaded pytest process
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    payload = json.dumps(_record())
    procs = [ctx.Process(target=_append_worker, args=(str(store), payload, barrier, queue)) for _ in range(2)]
    for p in procs:
        p.start()  # both workers wait on the barrier, so both reach append_judgement together
    outcomes = sorted(queue.get() for _ in procs)
    for p in procs:
        p.join()
    assert outcomes == ["conflict", "ok"]
    assert [r.id for r in read_judgements(store)] == ["jdg_0123456789abcdef"]


def test_a_record_object_built_directly_is_still_scanned_before_append_and_mirror(tmp_path: Path) -> None:
    store = _store(tmp_path)
    token = "ghp_" + "F" * 36
    built = jd.JudgementRecord(
        id="jdg_4444444444444444",
        step="choose_metric",
        subject="record:rec-1/use:use-1",
        choice="spearman_rho >= 0.98",
        rationale=f"smuggled {token}",
        alternatives=({"option": "o", "why_set_aside": "w"},),
        wrong_if="an observation",
        actor=JudgementActor(kind="agent", name="x", dispatch_id=DISPATCH),
        trace={},
        precedent={"followed": [], "departure_reason": ""},
        supersedes="",
        created_at="2026-11-30T10:00:00+00:00",
        amend={},
    )
    mirrored: list[Any] = []
    with pytest.raises(JudgementSecretError):
        append_judgement(store, built, mirror=mirrored.append)
    assert mirrored == []
    assert read_judgements(store) == []


def test_telemetry_down_leaves_the_judgement_durably_recorded(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def down(_fields: Any) -> None:
        raise ConnectionError("telemetry pipeline down")

    rec = append_judgement(store, _record(), mirror=down)
    assert load_judgement(store, rec.id) == rec
    assert verify_judgement_chain(store).ok


def test_failed_durable_append_raises_even_with_the_mirror_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    mirrored: list[Any] = []

    def boom(*_args: Any, **_kw: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(jd, "append_entry", boom)
    with pytest.raises(JudgementAppendError):
        append_judgement(store, _record(), mirror=mirrored.append)
    assert mirrored == []


def test_mirror_success_is_called_once_with_ids_and_no_free_text(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seen: list[dict[str, Any]] = []
    rec = append_judgement(store, _record(), mirror=lambda f: seen.append(dict(f)))
    assert len(seen) == 1
    fields = seen[0]
    assert fields["judgement_id"] == rec.id
    assert fields["actor_kind"] == "agent"
    assert fields["session_id"] == "sess-1"
    assert len(fields["record_sha256"]) == 64
    flat = json.dumps(fields)
    assert "Rank agreement" not in flat
    assert "top-10 overlap" not in flat


def test_default_mirror_goes_through_bathos_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import bathos.telemetry as telemetry

    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(telemetry, "event", lambda name, **kw: calls.append((name, kw)))
    append_judgement(_store(tmp_path), _record())
    assert calls and calls[0][0] == "judgement.recorded"
    assert calls[0][1]["judgement_id"] == "jdg_0123456789abcdef"


def test_entry_hash_matches_the_stored_payload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record(), mirror=None)
    (entry,) = pl.read_entries(store / "judgements")
    assert pl.entry_hash_of(asdict(entry)) == entry.entry_hash
    assert json.loads(entry.payload)["id"] == "jdg_0123456789abcdef"
    assert entry.declaration_sha256 == ""


# --- transcripts: hash and path only (item 5) -------------------------------

TRANSCRIPT_TEXT = b'{"event": "the full session text, which must not be copied"}\n'


def _transcript(tmp_path: Path, name: str = "session.jsonl") -> Path:
    path = tmp_path / name
    path.write_bytes(TRANSCRIPT_TEXT)
    return path


def test_with_transcript_records_the_sha_and_the_path_as_given(tmp_path: Path) -> None:
    import hashlib

    src = _transcript(tmp_path)
    data = jd.with_transcript(_record(), src)
    trace = data["trace"]
    assert trace["transcript_archive_sha256"] == hashlib.sha256(TRANSCRIPT_TEXT).hexdigest()
    assert trace["transcript_source_path"] == str(src)
    rec = parse_judgement(data)
    assert rec.trace["transcript_archive_sha256"] == trace["transcript_archive_sha256"]


def test_home_directory_is_collapsed_to_tilde_and_symlinks_are_not_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "logs").mkdir(parents=True)
    real = home / "logs" / "real.jsonl"
    real.write_bytes(TRANSCRIPT_TEXT)
    link = home / "logs" / "link.jsonl"
    link.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    data = jd.with_transcript(_record(), link)
    assert data["trace"]["transcript_source_path"] == "~/logs/link.jsonl"
    assert str(home) not in json.dumps(data)


def test_expanded_home_path_in_a_record_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "expanded-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    data = _record(trace={"transcript_source_path": str(home / "session.jsonl"), "transcript_archive_sha256": SHA})
    with pytest.raises(JudgementInvalidError, match="home directory"):
        parse_judgement(data)


def test_missing_transcript_path_is_an_error_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "gone.jsonl"
    with pytest.raises(JudgementTranscriptError, match="gone.jsonl"):
        jd.with_transcript(_record(), missing)


def test_directory_as_transcript_is_refused_as_not_a_regular_file(tmp_path: Path) -> None:
    with pytest.raises(JudgementTranscriptError, match="not a regular file"):
        jd.hash_transcript(tmp_path)


def test_a_transcript_hash_without_a_transcript_file_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="no transcript file was given"):
        parse_judgement(_record(trace={"transcript_archive_sha256": SHA}))


def test_excerpt_hash_and_event_range_are_allowed_without_a_transcript_file() -> None:
    rec = parse_judgement(_record(trace={"excerpt_sha256": SHA, "event_range": [120, 188]}))
    assert rec.trace == {"excerpt_sha256": SHA, "event_range": [120, 188]}


def test_hashing_is_streamed_in_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _transcript(tmp_path)
    monkeypatch.setattr(jd, "_CHUNK", 7)
    sha, _ = jd.hash_transcript(src)
    import hashlib

    assert sha == hashlib.sha256(TRANSCRIPT_TEXT).hexdigest()


def test_judgement_without_a_transcript_is_allowed_with_empty_trace(tmp_path: Path) -> None:
    rec = append_judgement(_store(tmp_path), _record(), mirror=None)
    assert rec.trace == {}


def test_transcript_text_is_never_copied_into_the_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    src = _transcript(tmp_path)
    append_judgement(store, jd.with_transcript(_record(), src), mirror=None)
    needle = b"must not be copied"
    for path in store.rglob("*"):
        if path.is_file():
            assert needle not in path.read_bytes(), path


def test_verify_transcript_checks_a_given_file_against_the_hash(tmp_path: Path) -> None:
    src = _transcript(tmp_path)
    rec = parse_judgement(jd.with_transcript(_record(), src))
    assert jd.verify_transcript(rec, src) is True
    src.write_bytes(TRANSCRIPT_TEXT + b"edited\n")
    assert jd.verify_transcript(rec, src) is False
    assert jd.verify_transcript(rec, tmp_path / "absent.jsonl") is False


def test_verify_transcript_without_a_recorded_transcript_is_invalid(tmp_path: Path) -> None:
    rec = parse_judgement(_record())
    with pytest.raises(JudgementInvalidError, match="names no transcript"):
        jd.verify_transcript(rec, _transcript(tmp_path))


def test_secret_pattern_in_the_transcript_path_is_refused(tmp_path: Path) -> None:
    token = "ghp_" + "B" * 36
    src = tmp_path / f"{token}.jsonl"
    src.write_bytes(TRANSCRIPT_TEXT)
    with pytest.raises(JudgementSecretError):
        parse_judgement(jd.with_transcript(_record(), src))


# --- review round 2: normalisation (A) ---------------------------------------


def test_a_name_with_a_zero_width_space_is_the_same_person_as_its_plain_form() -> None:
    plain = parse_actor({"kind": "person", "name": "Marielle Russo"})
    hidden = parse_actor({"kind": "person", "name": "Marielle​ Russo"})
    assert same_actor(plain, hidden)


def test_a_full_width_look_alike_name_is_the_same_person_as_its_ascii_form() -> None:
    ascii_form = parse_actor({"kind": "person", "name": "Marielle Russo"})
    full_width = parse_actor({"kind": "person", "name": "Ｍａｒｉｅｌｌｅ Ｒｕｓｓｏ"})
    assert same_actor(ascii_form, full_width)


def test_a_session_id_with_a_format_character_is_refused_at_parse() -> None:
    with pytest.raises(JudgementInvalidError, match="format character"):
        parse_actor(dict(AGENT, session_id="sess​-1"))


def test_scaffold_rationale_with_a_zero_width_character_inside_is_still_refused() -> None:
    hidden = SCAFFOLD_RATIONALE.replace("say", "sa​y")
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(rationale=hidden))


def test_scaffold_wrong_if_with_a_zero_width_character_inside_is_still_refused() -> None:
    hidden = SCAFFOLD_WRONG_IF.replace("name", "na‍me")
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(wrong_if=hidden))


def test_a_placeholder_split_by_a_newline_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="placeholder"):
        parse_judgement(_record(subject="record:<record\nid>/use:use-1"))


def test_a_secret_shaped_value_with_a_zero_width_character_inside_is_refused() -> None:
    hidden = "ghp_​" + "A" * 36
    with pytest.raises(JudgementSecretError):
        parse_judgement(_record(choice=f"used {hidden}"))


def test_a_secret_shaped_key_is_not_echoed_in_the_refusal() -> None:
    token = "ghp_" + "K" * 36
    data = _record()
    data[token] = "x"
    with pytest.raises(JudgementInvalidError) as info:
        parse_judgement(data)
    assert token not in str(info.value)
    assert "<redacted key>" in str(info.value)


def test_a_padded_dispatch_id_is_stored_stripped(tmp_path: Path) -> None:
    store = _store(tmp_path)
    padded = _record(actor=dict(AGENT, dispatch_id="  " + DISPATCH + "  "))
    rec = append_judgement(store, padded, mirror=None)
    assert rec.actor.dispatch_id == DISPATCH
    assert load_judgement(store, rec.id).actor.dispatch_id == DISPATCH


# --- review round 2: validate_recorded re-checks structure (B) ---------------


def test_an_entry_appended_without_a_required_field_loads_but_validation_names_the_field(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _record()
    payload.pop("wrong_if")  # choose_metric requires wrong_if
    append_entry(
        jd.judgement_root(store),
        kind=jd.KIND_JUDGEMENT,
        record_id=payload["id"],
        declaration_sha256="",
        pair_key="",
        payload=payload,
        supersedes="",
    )
    assert load_judgement(store, payload["id"]).wrong_if == ""
    with pytest.raises(JudgementInvalidError, match="wrong_if"):
        validate_recorded_judgement(store, payload["id"], "choose_metric", not_actor=OTHER_AGENT)


def test_an_entry_appended_without_alternatives_for_a_choose_step_is_refused_on_validation(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _record(alternatives=[])
    append_entry(
        jd.judgement_root(store),
        kind=jd.KIND_JUDGEMENT,
        record_id=payload["id"],
        declaration_sha256="",
        pair_key="",
        payload=payload,
        supersedes="",
    )
    with pytest.raises(JudgementInvalidError, match="alternatives"):
        validate_recorded_judgement(store, payload["id"], "choose_metric", not_actor=OTHER_AGENT)


def test_content_rules_are_not_reapplied_when_a_stored_record_is_validated(tmp_path: Path) -> None:
    store = _store(tmp_path)
    payload = _record(rationale=SCAFFOLD_RATIONALE)  # refused on append, readable and valid on read
    append_entry(
        jd.judgement_root(store),
        kind=jd.KIND_JUDGEMENT,
        record_id=payload["id"],
        declaration_sha256="",
        pair_key="",
        payload=payload,
        supersedes="",
    )
    rec = validate_recorded_judgement(store, payload["id"], "choose_metric", not_actor=OTHER_AGENT)
    assert rec.rationale == SCAFFOLD_RATIONALE


# --- review round 2: home collapse is lexical and never expanded (C) ---------


def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "userhome"
    (home / "x").mkdir(parents=True)
    (home / "y").mkdir()
    (home / "y" / "t.jsonl").write_bytes(TRANSCRIPT_TEXT)
    monkeypatch.setenv("HOME", str(home))
    return home


def test_a_tilde_path_with_dot_dot_is_stored_collapsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home(tmp_path, monkeypatch)
    data = jd.with_transcript(_record(), "~/x/../y/t.jsonl")
    assert data["trace"]["transcript_source_path"] == "~/y/t.jsonl"


def test_a_doubled_separator_path_is_stored_collapsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch)
    data = jd.with_transcript(_record(), f"{home}//y//t.jsonl")
    assert data["trace"]["transcript_source_path"] == "~/y/t.jsonl"


def test_a_relative_path_that_points_into_home_is_stored_collapsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch)
    monkeypatch.chdir(home)
    data = jd.with_transcript(_record(), "y/t.jsonl")
    assert data["trace"]["transcript_source_path"] == "~/y/t.jsonl"


def test_no_error_message_carries_the_expanded_home_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home(tmp_path, monkeypatch)
    with pytest.raises(JudgementTranscriptError) as info:
        jd.hash_transcript(home / "gone.jsonl")
    assert "~/gone.jsonl" in str(info.value)
    assert str(home) not in str(info.value)


def test_a_record_naming_an_expanded_home_path_is_refused_even_when_it_is_not_a_plain_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home(tmp_path, monkeypatch)
    for path in (f"{home}/x/../y/t.jsonl", f"{home}//y/t.jsonl"):
        with pytest.raises(JudgementInvalidError, match="collapsed form"):
            parse_judgement(_record(trace={"transcript_source_path": path, "transcript_archive_sha256": SHA}))


# --- review round 2: failure after the durable write (E) --------------------


def test_an_entry_linked_before_the_ledger_raised_is_treated_as_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    real_append = jd.append_entry
    mirrored: list[Any] = []

    def write_then_raise(*args: Any, **kwargs: Any) -> Any:
        real_append(*args, **kwargs)
        raise RuntimeError("telemetry event failed after the entry was linked")

    monkeypatch.setattr(jd, "append_entry", write_then_raise)
    rec = append_judgement(store, _record(), mirror=mirrored.append)
    monkeypatch.setattr(jd, "append_entry", real_append)
    assert load_judgement(store, rec.id) == rec
    assert [m["judgement_id"] for m in mirrored] == [rec.id]
    with pytest.raises(JudgementConflictError):  # a retry is a conflict, not a second record
        append_judgement(store, _record(), mirror=None)
    assert [r.id for r in read_judgements(store)] == [rec.id]


def test_a_raise_with_nothing_linked_is_still_an_append_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)

    def raise_before_write(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("failed before the entry was linked")

    monkeypatch.setattr(jd, "append_entry", raise_before_write)
    with pytest.raises(JudgementAppendError, match="failed"):
        append_judgement(store, _record(), mirror=None)
