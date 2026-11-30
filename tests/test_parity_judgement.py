"""Judgement records: schema, validator, own chain, same-actor rule (spec 261123 §10.2, WP14)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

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
    append_judgement,
    load_judgement,
    parse_judgement,
    read_judgements,
    same_actor,
    validate_judgement_for_step,
    verify_judgement_chain,
)
from bathos.parity.ledger import append_entry, check_index_against_scan
from bathos.parity.store import ParityStore

SHA = "a" * 64
AGENT = {
    "kind": "agent",
    "name": "specification-specialist",
    "model": "claude-model-x",
    "session_id": "sess-1",
    "dispatch_id": "dsp_0000000000000001",
    "agent_id": "agt-1",
}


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


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir()
    return root


# --- schema ----------------------------------------------------------------


def test_valid_choose_metric_round_trips_through_parse() -> None:
    rec = parse_judgement(_record())
    assert rec.step == "choose_metric"
    assert rec.actor.dispatch_id == "dsp_0000000000000001"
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


def test_rationale_equal_to_scaffold_text_is_refused_after_strip() -> None:
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(rationale=f"  {SCAFFOLD_RATIONALE}\n"))


def test_wrong_if_equal_to_scaffold_text_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="scaffold"):
        parse_judgement(_record(wrong_if=SCAFFOLD_WRONG_IF))


def test_unknown_step_is_refused() -> None:
    with pytest.raises(JudgementInvalidError, match="step"):
        parse_judgement(_record(step="choose_something_else"))


def test_every_listed_step_is_accepted_with_its_own_requirements() -> None:
    for step in jd.JUDGEMENT_STEPS:
        if step == "amend":
            continue
        data = _record(step=step, wrong_if="an observation", alternatives=[{"option": "o", "why_set_aside": "w"}])
        assert parse_judgement(data).step == step


def test_free_text_with_a_secret_pattern_is_refused_and_not_echoed() -> None:
    token = "ghp_" + "A" * 36
    with pytest.raises(JudgementSecretError) as info:
        parse_judgement(_record(rationale=f"used {token} to fetch"))
    assert "rationale" in str(info.value)
    assert token not in str(info.value)


def test_amend_requires_observation_ids_and_why_original_wrong() -> None:
    amend = _record(step="amend", alternatives=None, wrong_if=None)
    with pytest.raises(JudgementInvalidError, match="derived_from_observation"):
        parse_judgement(amend)
    amend["derived_from_observation"] = ["obs_1"]
    with pytest.raises(JudgementInvalidError, match="why_original_wrong"):
        parse_judgement(amend)
    amend["why_original_wrong"] = "the old tolerance was looser than the floor"
    assert parse_judgement(amend).amend["derived_from_observation"] == ["obs_1"]


def test_amend_only_fields_are_refused_on_other_steps() -> None:
    with pytest.raises(JudgementInvalidError, match="unknown field"):
        parse_judgement(_record(derived_from_observation=["obs_1"]))


def test_reason_is_not_accepted_as_a_name_for_rationale() -> None:
    data = _record(rationale=None)
    data["reason"] = "the stub's name"
    with pytest.raises(JudgementInvalidError, match="unknown field.*reason"):
        parse_judgement(data)
    with pytest.raises(JudgementInvalidError, match="rationale is required"):
        parse_judgement(_record(rationale=None))


def test_agent_actor_missing_both_ids_is_invalid_not_different() -> None:
    actor = {"kind": "agent", "name": "x", "model": "m"}
    with pytest.raises(JudgementInvalidError, match="dispatch_id or session_id"):
        parse_judgement(_record(actor=actor))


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


# --- same actor (owner decision 2026-11-30) ---------------------------------


def _actor(**over: Any) -> JudgementActor:
    data = {k: v for k, v in {**AGENT, **over}.items() if v is not None}
    return parse_judgement(_record(actor=data)).actor


def test_same_dispatch_id_is_the_same_actor() -> None:
    assert same_actor(_actor(session_id="s1", dispatch_id="dsp_1"), _actor(session_id="s2", dispatch_id="dsp_1"))


def test_different_dispatch_ids_in_one_session_are_different_actors() -> None:
    assert not same_actor(_actor(dispatch_id="dsp_1"), _actor(dispatch_id="dsp_2"))


def test_no_dispatch_ids_and_same_session_is_the_same_actor() -> None:
    a = _actor(dispatch_id=None, session_id="main-session")
    b = _actor(dispatch_id=None, session_id="main-session")
    assert same_actor(a, b)


def test_one_side_with_a_dispatch_id_is_different_from_one_without() -> None:
    assert not same_actor(_actor(dispatch_id="dsp_1"), _actor(dispatch_id=None, session_id="sess-1"))


def test_persons_are_the_same_by_name() -> None:
    p = parse_judgement(_record(actor={"kind": "person", "name": "Marielle"})).actor
    q = parse_judgement(_record(actor={"kind": "person", "name": "Marielle"})).actor
    r = parse_judgement(_record(actor={"kind": "person", "name": "Someone"})).actor
    assert same_actor(p, q)
    assert not same_actor(p, r)


def test_agent_and_person_are_never_the_same() -> None:
    person = parse_judgement(_record(actor={"kind": "person", "name": "specification-specialist"})).actor
    assert not same_actor(_actor(), person)


def test_validate_refuses_the_same_actor_as_not_actor() -> None:
    rec = parse_judgement(_record())
    with pytest.raises(JudgementInvalidError, match="same actor"):
        validate_judgement_for_step(rec, "choose_metric", not_actor=dict(AGENT, session_id="other"))
    other = dict(AGENT, dispatch_id="dsp_0000000000000009")
    assert validate_judgement_for_step(rec, "choose_metric", not_actor=other) is rec


def test_validate_refuses_a_wrong_step() -> None:
    with pytest.raises(JudgementInvalidError, match="for step"):
        validate_judgement_for_step(_record(), "set_tolerance")


# --- the judgement chain -----------------------------------------------------


def test_append_then_load_returns_the_same_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record())
    loaded = load_judgement(store, rec.id)
    assert loaded == rec
    assert [r.id for r in read_judgements(store)] == [rec.id]
    assert verify_judgement_chain(store).ok


def test_judgement_survives_a_rebuild_of_the_declaration_index(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = append_judgement(store, _record())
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
    append_judgement(store, _record())
    assert [e.kind for e in pl.read_entries(store)] == [pl.KIND_DECLARATION]
    verdict = check_index_against_scan(store, lambda _s, _d, _r: 0)
    assert verdict.ok, verdict


def test_duplicate_id_is_refused_as_append_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record())
    with pytest.raises(JudgementConflictError):
        append_judgement(store, _record(choice="a different choice"))
    assert len(read_judgements(store)) == 1


def test_supersedes_must_name_a_recorded_judgement(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(JudgementInvalidError, match="supersedes"):
        append_judgement(store, _record(supersedes="jdg_ffffffffffffffff"))
    first = append_judgement(store, _record())
    second = append_judgement(store, _record(id="jdg_1111111111111111", supersedes=first.id))
    assert [r.id for r in read_judgements(store)] == [first.id, second.id]


def test_editing_a_stored_entry_breaks_the_chain_and_load_refuses(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record())
    second = append_judgement(store, _record(id="jdg_1111111111111111"))
    assert second.id
    entry = next((store / "judgements" / "ledger").glob("entry_*0002.parquet"))
    import pyarrow.parquet as pq

    table = pq.read_table(entry).to_pydict()
    table["payload"][0] = table["payload"][0].replace("Rank agreement", "Edited text")
    pq.write_table(_as_table(table), entry)
    assert not verify_judgement_chain(store).ok
    with pytest.raises(JudgementInvalidError):
        load_judgement(store, "jdg_1111111111111111")


def test_deleted_middle_entry_is_a_gap(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record())
    append_judgement(store, _record(id="jdg_1111111111111111"))
    append_judgement(store, _record(id="jdg_2222222222222222"))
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
        append_judgement(store, _record())
    monkeypatch.undo()
    with pytest.raises(JudgementNotFoundError):
        load_judgement(store, "jdg_0123456789abcdef")


def test_load_of_an_unknown_or_malformed_id_is_not_found(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(JudgementNotFoundError):
        load_judgement(store, "jdg_0123456789abcdef")
    with pytest.raises(JudgementNotFoundError):
        load_judgement(store, "not-an-id")


def _as_table(columns: dict[str, list[Any]]) -> Any:
    import pyarrow as pa

    return pa.table(columns, schema=pl._SCHEMA)


def test_payload_digest_matches_the_stored_column(tmp_path: Path) -> None:
    store = _store(tmp_path)
    append_judgement(store, _record())
    (entry,) = pl.read_entries(store / "judgements")
    assert jd._payload_sha256(entry.payload) == entry.declaration_sha256
    assert json.loads(entry.payload)["id"] == "jdg_0123456789abcdef"


# --- telemetry mirror (b) -----------------------------------------------------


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


# --- transcript hash (c) ------------------------------------------------------

TRANSCRIPT_TEXT = b'{"event": "the full session text, which must not be copied"}\n'


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "session.jsonl"
    path.write_bytes(TRANSCRIPT_TEXT)
    return path


def test_with_transcript_records_the_sha_and_the_source_path(tmp_path: Path) -> None:
    import hashlib

    src = _transcript(tmp_path)
    data = jd.with_transcript(_record(), src)
    trace = data["trace"]
    assert trace["transcript_archive_sha256"] == hashlib.sha256(TRANSCRIPT_TEXT).hexdigest()
    assert trace["transcript_source_path"] == str(src.resolve())
    rec = parse_judgement(data)
    assert rec.trace["transcript_archive_sha256"] == trace["transcript_archive_sha256"]


def test_with_transcript_accepts_the_wrapped_form(tmp_path: Path) -> None:
    data = jd.with_transcript({"judgement": _record()}, _transcript(tmp_path))
    assert parse_judgement(data).trace["transcript_archive_sha256"]


def test_missing_transcript_path_is_an_error_naming_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "gone.jsonl"
    with pytest.raises(jd.JudgementTranscriptError, match="gone.jsonl"):
        jd.with_transcript(_record(), missing)


def test_directory_as_transcript_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(jd.JudgementTranscriptError):
        jd.with_transcript(_record(), tmp_path)


def test_judgement_without_a_transcript_is_allowed_with_empty_trace(tmp_path: Path) -> None:
    rec = append_judgement(_store(tmp_path), _record())
    assert rec.trace == {}


def test_transcript_text_is_never_copied_into_the_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    src = _transcript(tmp_path)
    append_judgement(store, jd.with_transcript(_record(), src))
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
