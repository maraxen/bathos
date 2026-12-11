"""Collector evidence, ``bound`` and lineage (spec 261209 CR-1, AC-1.6).

Fixtures under ``tests/fixtures/cleanroom/`` are real records captured on Claude Code 2.1.341 with ids
replaced. Each test that needs a variant copies the fixtures into ``tmp_path`` and changes one field.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from bathos.parity import cleanroom_evidence as ce
from bathos.parity.cleanroom_evidence import SessionPair

FIX = Path(__file__).parent / "fixtures" / "cleanroom"
S = "11111111-1111-4111-8111-111111111111"
D1 = "dsp_aaaaaaaaaaaaaaaa"
MINT_SHA = "0" * 63 + "1"
AGENT1 = "a1111111111111111"


@pytest.fixture
def fx(tmp_path: Path) -> Path:
    """A writable copy of the fixture directory."""
    dst = tmp_path / "fx"
    shutil.copytree(FIX, dst)
    return dst


def _open(**kw):
    base = {
        "event": "open",
        "session_id": S,
        "dispatch_id": D1,
        "agent_id": AGENT1,
        "role": "implementer",
        "prompt_sha256": MINT_SHA,
        "opened_by": {"kind": "session", "session_id": S, "dispatch_id": ""},
    }
    base.update(kw)
    return base


def _evidence(
    fx: Path, *, transcript: str = "transcript_subagent.jsonl", pair: SessionPair | None = None
):
    return ce.read_collector_evidence(
        pair or SessionPair(S, D1),
        transcript=fx / transcript,
        dispatch_records=fx / "dispatches.jsonl",
    )


def _lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def _write_lines(path: Path, recs: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in recs))


def _edit_meta(fx: Path, name: str, **changes) -> None:
    p = fx / name
    meta = json.loads(p.read_text())
    for k, v in changes.items():
        if v is ...:
            meta.pop(k, None)
        else:
            meta[k] = v
    p.write_text(json.dumps(meta))


def _nested_setup(fx: Path) -> None:
    """Point the dispatch at the depth-2 meta and the nested transcript's agent."""
    recs = _lines(fx / "dispatches.jsonl")
    for r in recs:
        if r["kind"] == "join":
            r["agent_id"] = "a2222222222222222"
            r["meta_path"] = "agent-a2222222222222222.meta.json"
    _write_lines(fx / "dispatches.jsonl", recs)


# ------------------------------------------------------------------ identity and lineage


def test_two_subagents_of_one_session_are_different_actors():
    assert SessionPair(S, "dsp_1") != SessionPair(S, "dsp_2")
    assert SessionPair(S, "dsp_1") != SessionPair(S, "")


def test_depth_1_no_parent_agent_id_has_top_level_parent(fx):
    ev = _evidence(fx)
    assert ev["spawn_depth"] == 1 and ev["parent_agent_id_present"] is False
    assert ce.known_parent(_open(), ev) == SessionPair(S, "")
    assert ce.has_known_lineage(_open(), ev)
    assert ce.lineage_unknown_cause(_open(), ev) == ""


def test_depth_2_with_parent_agent_id_is_lineage_unknown(fx):
    _nested_setup(fx)
    ev = _evidence(fx, transcript="transcript_nested.jsonl")
    op = _open(agent_id="a2222222222222222")
    assert ev["spawn_depth"] == 2 and ev["parent_agent_id_present"] is True
    assert ce.is_bound(op, ev)
    assert ce.known_parent(op, ev) is None
    assert not ce.has_known_lineage(op, ev)
    assert ce.lineage_unknown_cause(op, ev) == "nested"


def test_two_join_records_not_bound(fx):
    recs = _lines(fx / "dispatches.jsonl")
    _write_lines(fx / "dispatches.jsonl", recs + [recs[1]])
    ev = _evidence(fx)
    assert ev["join_count"] == 2 and ev["mint_count"] == 1
    assert not ce.is_bound(_open(), ev)
    assert ce.lineage_unknown_cause(_open(), ev) == "records_count"


def test_no_mint_record_not_bound(fx):
    recs = [r for r in _lines(fx / "dispatches.jsonl") if r["kind"] != "mint"]
    _write_lines(fx / "dispatches.jsonl", recs)
    ev = _evidence(fx)
    assert ev["mint_count"] == 0 and ev["join_count"] == 1
    assert not ce.is_bound(_open(), ev)
    assert ce.lineage_unknown_cause(_open(), ev) == "records_count"


# ------------------------------------------------------------------ root check


def test_top_level_transcript_with_nested_agent_id_passes_root_check(fx):
    recs = _lines(fx / "transcript_top_level.jsonl")
    recs.append(
        {
            "type": "user",
            "sessionId": S,
            "isSidechain": False,
            "version": "2.1.341",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "content": {"agentId": "a1111111111111111"}}],
            },
        }
    )
    _write_lines(fx / "transcript_top_level.jsonl", recs)
    assert ce.root_check(fx / "transcript_top_level.jsonl", S) is True


def test_subagent_transcript_fails_root_check():
    assert ce.root_check(FIX / "transcript_subagent.jsonl", S) is False


def test_transcript_with_second_session_id_fails_root_check(fx):
    recs = _lines(fx / "transcript_top_level.jsonl")
    recs.append(
        {"type": "user", "sessionId": "22222222-2222-4222-8222-222222222222", "isSidechain": False}
    )
    _write_lines(fx / "transcript_top_level.jsonl", recs)
    assert ce.root_check(fx / "transcript_top_level.jsonl", S) is False


def test_top_level_unmodified_fixture_passes_root_check_and_is_bound():
    assert ce.root_check(FIX / "transcript_top_level.jsonl", S) is True
    ev = ce.read_collector_evidence(
        SessionPair(S, ""), transcript=FIX / "transcript_top_level.jsonl", dispatch_records=None
    )
    assert ev["root_seen"] is True
    op = _open(dispatch_id="", agent_id="", role="spec_reviewer")
    assert ce.is_bound(op, ev) and ce.has_known_lineage(op, ev) and ce.is_complete(op, ev)
    assert ce.known_parent(op, ev) is None


def test_top_level_with_other_session_id_not_bound(fx):
    ev = ce.read_collector_evidence(
        SessionPair("x", ""), transcript=fx / "transcript_top_level.jsonl", dispatch_records=None
    )
    assert ev["root_seen"] is False
    assert ce.lineage_unknown_cause(_open(dispatch_id="", session_id="x"), ev) == "root_check"


# ------------------------------------------------------------------ meta, ids


def test_meta_unreadable_is_bound_but_not_complete(fx):
    (fx / "agent-a1111111111111111.meta.json").unlink()
    ev = _evidence(fx)
    assert (
        ev["spawn_depth"] is None
        and ev["parent_agent_id_present"] is None
        and ev["meta_sha256"] is None
    )
    assert ce.is_bound(_open(), ev)
    assert not ce.is_complete(_open(), ev)
    assert ce.known_parent(_open(), ev) is None
    assert ce.lineage_unknown_cause(_open(), ev) == "unreadable"


def test_opener_session_must_equal_mint_session(fx):
    ev = _evidence(fx)
    assert not ce.is_bound(_open(session_id="22222222-2222-4222-8222-222222222222"), ev)
    other = {
        "kind": "session",
        "session_id": "22222222-2222-4222-8222-222222222222",
        "dispatch_id": "",
    }
    assert not ce.is_bound(_open(opened_by=other), ev)
    assert ce.is_bound(_open(opened_by={"kind": "person", "name": "m"}), ev)
    assert ce.lineage_unknown_cause(_open(opened_by=other), ev) == "ids_mismatch"


def test_implementer_prompt_sha_must_equal_mint():
    ev = _evidence(FIX)
    assert not ce.is_bound(_open(prompt_sha256="f" * 64), ev)
    # the clause is for an implementer only
    assert ce.is_bound(_open(role="spec_reviewer", prompt_sha256="f" * 64), ev)


def test_agent_id_given_at_open_must_equal_join():
    ev = _evidence(FIX)
    assert not ce.is_bound(_open(agent_id="a9999999999999999"), ev)
    assert ce.is_bound(_open(agent_id=""), ev)


# ------------------------------------------------------------------ input handling


def test_malformed_dispatch_line_is_skipped(fx):
    p = fx / "dispatches.jsonl"
    good = p.read_text().splitlines()
    p.write_text(
        "\n".join([good[0], "{not json", "[1,2]", good[1], '{"kind":"mint","dispatch_id":']) + "\n"
    )
    ev = _evidence(fx)
    assert (ev["mint_count"], ev["join_count"]) == (1, 1)
    assert ce.is_bound(_open(), ev)


def test_empty_or_truncated_transcript_raises(fx):
    empty = fx / "empty.jsonl"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        ce.root_check(empty, S)
    with pytest.raises(ValueError):
        ce.read_collector_evidence(SessionPair(S, ""), transcript=empty, dispatch_records=None)
    trunc = fx / "trunc.jsonl"
    trunc.write_bytes((FIX / "transcript_top_level.jsonl").read_bytes() + b'{"type":"user","sess')
    with pytest.raises(ValueError):
        ce.read_collector_evidence(SessionPair(S, ""), transcript=trunc, dispatch_records=None)
    notjson = fx / "notjson.jsonl"
    notjson.write_text("hello\n")
    with pytest.raises(ValueError):
        ce.transcript_versions(notjson)


def test_env_none_disables_dispatch_records(monkeypatch, fx, tmp_path):
    p = fx / "dispatches.jsonl"
    monkeypatch.setenv(ce.DISPATCH_RECORDS_ENV, str(p))
    assert ce.resolve_dispatch_records(None, worktree=tmp_path) == p
    for value in ("none", "NONE", ""):
        monkeypatch.setenv(ce.DISPATCH_RECORDS_ENV, value)
        assert ce.resolve_dispatch_records(None, worktree=tmp_path) is None
    # an explicit argument wins over the env var; an absent file gives None
    monkeypatch.setenv(ce.DISPATCH_RECORDS_ENV, "none")
    assert ce.resolve_dispatch_records(p, worktree=tmp_path) == p
    assert ce.resolve_dispatch_records(fx / "absent.jsonl", worktree=tmp_path) is None


def test_resolve_default_is_primary_checkout(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.delenv(ce.DISPATCH_RECORDS_ENV, raising=False)
    primary = tmp_path / "primary"
    primary.mkdir()
    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": __import__("os").environ["PATH"],
    }
    subprocess.run(["git", "init", "-q", str(primary)], check=True, env=env)
    (primary / ".praxia").mkdir()
    records = primary / ".praxia" / "dispatches.jsonl"
    sub = primary / "sub"
    sub.mkdir()
    assert ce.resolve_dispatch_records(None, worktree=sub) is None  # file absent
    records.write_text("")
    assert ce.resolve_dispatch_records(None, worktree=sub) == records.resolve()
    assert ce.resolve_dispatch_records(None, worktree=tmp_path) is None  # not a repository


def test_unread_records_give_null_counts_not_zero(fx):
    ev = ce.read_collector_evidence(
        SessionPair(S, D1), transcript=fx / "transcript_subagent.jsonl", dispatch_records=None
    )
    assert (
        ev["mint_count"] is None
        and ev["join_count"] is None
        and ev["transcript_agent_match"] is None
    )
    assert not ce.is_bound(_open(), ev)
    assert ce.lineage_unknown_cause(_open(), ev) == "records_unread"
    ev0 = _evidence(fx, pair=SessionPair(S, "dsp_unknown"))
    assert ev0["mint_count"] == 0 and ev0["join_count"] == 0


def test_record_with_unknown_kind_is_ignored(fx):
    recs = _lines(fx / "dispatches.jsonl")
    extra = dict(recs[0], kind="other")
    nokind = {k: v for k, v in recs[0].items() if k != "kind"}
    _write_lines(fx / "dispatches.jsonl", recs + [extra, nokind])
    ev = _evidence(fx)
    assert (ev["mint_count"], ev["join_count"]) == (1, 1)


def test_subagent_transcript_agent_id_must_equal_join(fx):
    recs = _lines(fx / "dispatches.jsonl")
    for r in recs:
        if r["kind"] == "join":
            r["agent_id"] = "a3333333333333333"
    _write_lines(fx / "dispatches.jsonl", recs)
    ev = _evidence(fx)
    assert ev["transcript_agent_match"] is False
    assert not ce.is_bound(_open(agent_id=""), ev)
    assert ce.lineage_unknown_cause(_open(agent_id=""), ev) == "agent_mismatch"


def test_subagent_transcript_without_agent_id_is_not_bound(fx):
    recs = [
        {k: v for k, v in r.items() if k != "agentId"}
        for r in _lines(fx / "transcript_subagent.jsonl")
    ]
    _write_lines(fx / "transcript_subagent.jsonl", recs)
    ev = _evidence(fx)
    assert ev["transcript_agent_match"] is False
    assert not ce.is_bound(_open(), ev)
    assert ce.lineage_unknown_cause(_open(), ev) == "agent_mismatch"
    assert ce.transcript_agent_match(fx / "transcript_subagent.jsonl", AGENT1) is False


def test_evidence_carries_version_and_transcript_versions(fx):
    ev = _evidence(fx)
    assert ev["evidence_version"] == 1
    assert tuple(ev["transcript_versions"]) == ("2.1.341",)
    assert ce.transcript_versions(fx / "transcript_subagent.jsonl") == ("2.1.341",)
    assert ce.version_findings(ev) == ()
    top = ce.read_collector_evidence(
        SessionPair(S, ""), transcript=fx / "transcript_top_level.jsonl", dispatch_records=None
    )
    assert top["evidence_version"] == 1 and tuple(top["transcript_versions"]) == ("2.1.341",)


def test_no_transcript_version_is_unverified():
    assert ce.version_findings({"transcript_versions": []}) == ("collector_version_unverified",)
    assert ce.version_findings({}) == ("collector_version_unverified",)


def _swap_later_reads(monkeypatch, target: Path, altered: bytes) -> list[str]:
    """Count every open of *target* (builtins.open, io.open, Path.open and Path.read_bytes all land
    here); the first open sees the real file, every later one sees *altered* bytes instead."""
    import builtins
    import io

    seen: list[str] = []
    real_open = io.open

    def spy(file, *args, **kwargs):
        if str(file) == str(target):
            seen.append(str(file))
            if len(seen) > 1:
                return io.BytesIO(altered)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    return seen


def test_hashed_read_reads_the_transcript_once_and_digests_what_it_scanned(fx, monkeypatch):
    import hashlib

    path = fx / "transcript_top_level.jsonl"
    original = path.read_bytes() + b"\n\n"  # trailing blank lines are bytes too
    path.write_bytes(original)
    # Any second read would see a different session id, so a two-pass implementation makes the digest
    # and the scan disagree (or reads the file twice, which the count catches).
    altered = original + b'{"sessionId": "someone-else"}\n'
    seen = _swap_later_reads(monkeypatch, path, altered)
    sha, ev = ce.read_collector_evidence_hashed(
        SessionPair(S, ""), transcript=path, dispatch_records=None
    )
    assert len(seen) == 1
    assert sha == hashlib.sha256(original).hexdigest()
    assert ev["root_seen"] is True


def test_hashed_read_reads_the_dispatch_records_once(fx, monkeypatch):
    records = fx / "dispatches.jsonl"
    seen = _swap_later_reads(monkeypatch, records, b"")
    ev = ce.read_collector_evidence_hashed(
        SessionPair(S, D1), transcript=fx / "transcript_subagent.jsonl", dispatch_records=records
    )[1]
    assert len(seen) == 1
    assert (ev["mint_count"], ev["join_count"]) == (1, 1)


def test_resolve_prefers_cwd_primary_checkout_then_worktree(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.delenv(ce.DISPATCH_RECORDS_ENV, raising=False)
    for name in ("proj", "other"):
        (tmp_path / name / ".praxia").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
    proj_records = tmp_path / "proj" / ".praxia" / "dispatches.jsonl"
    other_records = tmp_path / "other" / ".praxia" / "dispatches.jsonl"
    proj, other = tmp_path / "proj", tmp_path / "other"
    assert ce.resolve_dispatch_records(None, worktree=other, cwd=proj) is None
    other_records.write_text("")
    assert ce.resolve_dispatch_records(None, worktree=other, cwd=proj) == other_records.resolve()
    proj_records.write_text("")
    assert ce.resolve_dispatch_records(None, worktree=other, cwd=proj) == proj_records.resolve()


def _two_repos(tmp_path):
    import subprocess

    for name in ("proj", "other"):
        (tmp_path / name / ".praxia").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
    return (
        tmp_path / "proj",
        tmp_path / "other",
        tmp_path / "proj" / ".praxia" / "dispatches.jsonl",
        tmp_path / "other" / ".praxia" / "dispatches.jsonl",
    )


def test_resolve_skips_cwd_file_without_the_dispatch_for_the_worktree_file(monkeypatch, tmp_path):
    monkeypatch.delenv(ce.DISPATCH_RECORDS_ENV, raising=False)
    proj, other, proj_records, other_records = _two_repos(tmp_path)
    proj_records.write_text(json.dumps({"kind": "mint", "dispatch_id": "dsp_other"}) + "\n")
    other_records.write_text(json.dumps({"kind": "join", "dispatch_id": "dsp_wanted"}) + "\n")
    got = ce.resolve_dispatch_records(None, worktree=other, cwd=proj, dispatch_id="dsp_wanted")
    assert got == other_records.resolve()


def test_resolve_keeps_first_existing_when_no_file_has_the_dispatch(monkeypatch, tmp_path):
    monkeypatch.delenv(ce.DISPATCH_RECORDS_ENV, raising=False)
    proj, other, proj_records, other_records = _two_repos(tmp_path)
    proj_records.write_text(json.dumps({"kind": "mint", "dispatch_id": "dsp_a"}) + "\n")
    other_records.write_text(json.dumps({"kind": "mint", "dispatch_id": "dsp_b"}) + "\n")
    got = ce.resolve_dispatch_records(None, worktree=other, cwd=proj, dispatch_id="dsp_wanted")
    assert got == proj_records.resolve()


def test_resolve_cwd_file_with_the_dispatch_wins(monkeypatch, tmp_path):
    monkeypatch.delenv(ce.DISPATCH_RECORDS_ENV, raising=False)
    proj, other, proj_records, other_records = _two_repos(tmp_path)
    line = json.dumps({"kind": "mint", "dispatch_id": "dsp_wanted"}) + "\n"
    proj_records.write_text(line)
    other_records.write_text(line)
    got = ce.resolve_dispatch_records(None, worktree=other, cwd=proj, dispatch_id="dsp_wanted")
    assert got == proj_records.resolve()


def test_unlisted_transcript_version_gives_finding(fx):
    recs = _lines(fx / "transcript_subagent.jsonl")
    recs[-1]["version"] = "9.9.9"
    _write_lines(fx / "transcript_subagent.jsonl", recs)
    ev = _evidence(fx)
    assert tuple(ev["transcript_versions"]) == ("2.1.341", "9.9.9")
    assert ce.version_findings(ev) == ("collector_version_unverified",)
    assert ce.is_bound(_open(), ev)  # the finding changes no state


def test_unmodified_real_fixtures_are_bound_with_known_parent():
    ev = _evidence(FIX)
    assert (ev["mint_count"], ev["join_count"]) == (1, 1)
    assert ev["mint_session_id"] == S and ev["join_agent_id"] == AGENT1
    assert ev["mint_prompt_sha256"] == MINT_SHA
    assert ev["transcript_agent_match"] is True
    assert ev["spawn_depth"] == 1 and ev["parent_agent_id_present"] is False
    for key in ("mint_sha256", "join_sha256", "meta_sha256"):
        assert len(ev[key]) == 64
    assert ce.is_bound(_open(), ev) and ce.is_complete(_open(), ev)
    assert ce.known_parent(_open(), ev) == SessionPair(S, "")
    assert ce.has_known_lineage(_open(), ev)


def test_record_hashes_are_sha256_of_raw_line_without_newline():
    import hashlib

    lines = (FIX / "dispatches.jsonl").read_bytes().split(b"\n")
    ev = _evidence(FIX)
    assert ev["mint_sha256"] == hashlib.sha256(lines[0]).hexdigest()
    assert ev["join_sha256"] == hashlib.sha256(lines[1]).hexdigest()
    assert (
        ev["meta_sha256"]
        == hashlib.sha256((FIX / "agent-a1111111111111111.meta.json").read_bytes()).hexdigest()
    )


def test_unsealed_cause_and_relative_meta_path_resolves_against_records_dir(fx):
    assert ce.lineage_unknown_cause(_open(), None) == "unsealed"
    # the records file is read from another directory than the cwd: meta_path is relative to it
    ev = _evidence(fx)
    assert ev["spawn_depth"] == 1
