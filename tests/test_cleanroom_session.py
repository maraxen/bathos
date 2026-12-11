"""Clean-room session records (spec 261209, CR-1; AC-1.1, AC-1.9).

Task 5a covers ``open``, the structural refusals and the lookups; Task 5b covers ``seal``, repeat
``seal`` and the chain findings.

Everything runs against a store and git repositories under ``tmp_path``; nothing reads the real
``~/.bth``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from bathos.parity import cleanroom_git as cg
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_session import (
    CleanroomSessionError,
    current_declaration,
    find_open,
    implementer_chain_findings,
    key_status,
    open_session,
    same_lineage,
    seal_session,
    session_counts,
    session_entries,
    session_key,
)
from bathos.parity.declare import declare_parity_record
from bathos.parity.judgement import JudgementActor
from bathos.parity.ledger import (
    KIND_CLEANROOM_SESSION,
    KIND_DECLARATION,
    append_entry,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.store import ParityStore
from tests._parity_judgements import render_test_declaration

FIX = Path(__file__).parent / "fixtures" / "cleanroom"
S_FIX = "11111111-1111-4111-8111-111111111111"  # the session id inside the fixture transcripts
S_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
S_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
D1 = "dsp_aaaaaaaaaaaaaaaa"  # the dispatch id inside the fixture dispatch records
D2 = "dsp_bbbbbbbbbbbbbbbb"
D3 = "dsp_cccccccccccccccc"
MINT_PROMPT_SHA = "0" * 63 + "1"  # prompt_sha256 of the fixture mint record
AGENT1 = "a1111111111111111"
SURFACE = "claude-code"
RECORD = "rec-1"

PERSON = JudgementActor(kind="person", name="Test Owner")


# --------------------------------------------------------------------------- helpers


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(root: Path, files: dict[str, str] | None = None, *, commit: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test Author")
    _git(root, "config", "user.email", "author@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    for rel, text in (files or {}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "init")
    return root


def _commit_change(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"change {rel}")


def _snapshot(root: Path) -> dict[str, bytes]:
    """Every file under *root* with its bytes, so a refusal can be shown to change nothing."""
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


@dataclass
class Env:
    store: ParityStore
    repo: Path
    tmp: Path

    def declare(self, record_id: str, *, paths: tuple[str, ...] | None = ("src/impl",)) -> None:
        text = render_test_declaration(record_id)
        if paths is not None:
            listed = ", ".join(json.dumps(p) for p in paths)
            text = text.replace("third_party = false", f"third_party = false\npaths = [{listed}]")
        path = self.tmp / f"{record_id}.parity.bth.toml"
        path.write_text(text)
        declare_parity_record(path, parity_store=self.store.root, repo_root=self.repo)

    def declare_raw(self, record_id: str, text: str) -> None:
        """Put a declaration straight into the store, skipping validation (for provenance modules)."""
        sha = self.store.put_bytes(text.encode("utf-8"))
        append_entry(
            self.store,
            kind=KIND_DECLARATION,
            record_id=record_id,
            declaration_sha256=sha,
            pair_key=pair_key_string(pair_identity_key(tomllib.loads(text))),
            payload={},
        )

    def open(self, role: str, session_id: str, dispatch_id: str = "", **kw: Any):
        kw.setdefault("record_id", RECORD)
        kw.setdefault("opened_by", PERSON)
        if role == "implementer":
            kw.setdefault("worktree", self.repo)
            kw.setdefault("prompt_author", PERSON)
        if role in ("spec_author", "verifier"):
            kw.setdefault("upstreams", ("pkg-a",))
        return open_session(
            self.store,
            role=role,
            surface=SURFACE,
            pair=SessionPair(session_id, dispatch_id),
            **kw,
        )

    def snapshot(self) -> dict[str, bytes]:
        return _snapshot(self.store.root)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    repo = _init_repo(tmp_path / "wt", {"src/impl/a.py": "a\n", "README.md": "readme\n"})
    e = Env(store=ParityStore(tmp_path / "store"), repo=repo, tmp=tmp_path)
    e.declare(RECORD)
    return e


def _payload(entry: Any) -> dict[str, Any]:
    return json.loads(entry.payload)


def _fix_copy(tmp: Path) -> Path:
    dst = tmp / "fx"
    shutil.copytree(FIX, dst)
    return dst


def _seal_top(env: Env, key: str, role: str = "implementer", **kw: Any):
    kw.setdefault("transcript", FIX / "transcript_top_level.jsonl")
    kw.setdefault("dispatch_records", FIX / "dispatches.jsonl")
    return seal_session(env.store, record_id=RECORD, role=role, key=key, segment=0, **kw)


# --------------------------------------------------------------------------- AC-1.1: open


def test_open_implementer_appends_entry_with_computed_git_values(env: Env) -> None:
    entry = env.open("implementer", S_A)
    p = _payload(entry)
    head = _git(env.repo, "rev-parse", "HEAD")
    _decl, decl_sha, pair_key = current_declaration(env.store, RECORD)

    assert entry.kind == KIND_CLEANROOM_SESSION
    assert entry.record_id == RECORD
    assert entry.declaration_sha256 == decl_sha
    assert entry.pair_key == pair_key
    assert p["event"] == "open"
    assert p["session_key"] == session_key(SURFACE, SessionPair(S_A, ""))
    assert (p["role"], p["segment"], p["surface"]) == ("implementer", 0, SURFACE)
    assert (p["session_id"], p["dispatch_id"]) == (S_A, "")
    assert p["opened_by"] == {"kind": "person", "name": "Test Owner"}
    assert p["prompt_author"] == {"kind": "person", "name": "Test Owner"}
    assert p["worktree"] == str(env.repo.resolve())
    assert p["worktree_head"] == head
    assert p["paths"] == ["src/impl"]
    assert p["impl_tree_sha256"] == cg.impl_tree_sha256(env.repo, head, ["src/impl"])
    snapshot = cg.refs_snapshot(env.repo)
    assert p["refs_snapshot_sha256"] == hashlib.sha256(snapshot).hexdigest()
    assert env.store.get_bytes(p["refs_snapshot_sha256"]) == snapshot
    assert session_entries(env.store, RECORD) == [entry]
    assert (
        find_open(env.store, record_id=RECORD, role="implementer", key=p["session_key"], segment=0)
        == entry
    )


def test_open_implementer_computes_values_without_caller_supplying_them() -> None:
    # open_session has no parameter for any derived value; the signature is the guarantee.
    import inspect

    params = set(inspect.signature(open_session).parameters)
    for derived in (
        "worktree_head",
        "tip",
        "impl_tree_sha256",
        "refs_snapshot_sha256",
        "commits",
        "paths",
    ):
        assert derived not in params


def test_seal_implementer_copies_and_verifies_transcript(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX)).get("session_key")
    transcript = FIX / "transcript_top_level.jsonl"
    entry = _seal_top(env, key)
    assert entry is not None
    p = _payload(entry)
    sha = hashlib.sha256(transcript.read_bytes()).hexdigest()
    assert p["event"] == "seal"
    assert p["transcript_sha256"] == sha
    assert p["retention"] == "copied"  # spec CR-1; the plan table's "stored" is superseded
    assert env.store.get_bytes(sha) == transcript.read_bytes()
    assert p["tip"] == _git(env.repo, "rev-parse", "HEAD")
    assert p["paths"] == ["src/impl"]
    assert p["impl_tree_sha256"] == cg.impl_tree_sha256(env.repo, p["tip"], ["src/impl"])
    assert p["commits"] == []
    assert p["collector_evidence"]["root_seen"] is True


# --------------------------------------------------------------------------- role disjointness


def test_lineage_related_implementer_and_reviewer_refused(env: Env) -> None:
    env.open("implementer", S_A)
    with pytest.raises(CleanroomSessionError) as top:
        env.open("spec_reviewer", S_A)
    assert top.value.code == "CLEANROOM_ACTOR_CONFLICT"
    # A subagent of the implementer's session is related through its parent.
    with pytest.raises(CleanroomSessionError) as sub:
        env.open("spec_reviewer", S_A, D2)
    assert sub.value.code == "CLEANROOM_ACTOR_CONFLICT"
    assert len(session_entries(env.store, RECORD)) == 1


def test_lineage_conflict_is_independent_of_open_order(env: Env) -> None:
    env.open("spec_reviewer", S_A, D2)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A)
    assert exc.value.code == "CLEANROOM_ACTOR_CONFLICT"


def test_roleless_orchestrator_may_dispatch_three_roles(env: Env) -> None:
    env.open("spec_author", S_A, D1)
    env.open("spec_reviewer", S_A, D2)
    env.open("implementer", S_A, D3)
    assert len(session_entries(env.store, RECORD)) == 3


def test_spec_author_and_verifier_may_share_a_lineage(env: Env) -> None:
    env.open("spec_author", S_A)
    env.open("verifier", S_A)
    assert len(session_entries(env.store, RECORD)) == 2


def test_spec_author_dispatching_its_reviewer_refused(env: Env) -> None:
    env.open("spec_author", S_A)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("spec_reviewer", S_A, D2)
    assert exc.value.code == "CLEANROOM_ACTOR_CONFLICT"


def test_same_lineage_pair_rule() -> None:
    top, sub1, sub2 = SessionPair(S_A, ""), SessionPair(S_A, D1), SessionPair(S_A, D2)
    none: dict = {}
    assert same_lineage(top, SessionPair(S_A, ""), none, [])
    assert same_lineage(sub1, SessionPair("other-session", D1), none, [])  # equal dispatch ids
    assert not same_lineage(sub1, sub2, none, [])  # two subagents of one session differ
    assert not same_lineage(top, sub1, none, [])  # a mixed pair differs
    parents = {sub1: top}
    assert not same_lineage(sub1, top, parents, [])  # the parent holds no role
    assert same_lineage(sub1, top, parents, [top])
    assert same_lineage(top, sub1, parents, [top])  # exchanged


# --------------------------------------------------------------------------- implementer paths


def test_open_without_impl_paths_refused(env: Env) -> None:
    env.declare("rec-nopaths", paths=None)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, record_id="rec-nopaths")
    assert exc.value.code == "record_has_no_impl_paths"


def test_open_with_empty_declared_path_is_allowed(env: Env) -> None:
    env.declare("rec-empty", paths=("src/not_there_yet",))
    entry = env.open("implementer", S_A, record_id="rec-empty")  # OD-CR17
    assert _payload(entry)["impl_tree_sha256"] == cg.empty_tree_sha256(["src/not_there_yet"])


def test_seal_with_empty_declared_path_refused(env: Env) -> None:
    env.declare("rec-empty", paths=("src/not_there_yet",))
    key = _payload(env.open("implementer", S_FIX, record_id="rec-empty"))["session_key"]
    with pytest.raises(CleanroomSessionError) as exc:
        seal_session(
            env.store,
            record_id="rec-empty",
            role="implementer",
            key=key,
            segment=0,
            transcript=FIX / "transcript_top_level.jsonl",
            dispatch_records=FIX / "dispatches.jsonl",
        )
    assert exc.value.code == "impl_path_missing"


def test_one_session_two_roles_seal_names_the_right_open(env: Env) -> None:
    key = _payload(env.open("spec_author", S_FIX))["session_key"]
    assert _payload(env.open("verifier", S_FIX))["session_key"] == key
    entry = _seal_top(env, key, role="verifier")
    assert entry is not None and _payload(entry)["role"] == "verifier"
    assert _payload(entry)["retention"] == "referenced"
    other = _seal_top(env, key, role="spec_author")
    assert other is not None and _payload(other)["role"] == "spec_author"


# --------------------------------------------------------------------------- upstreams


def test_open_stores_upstream_identities(env: Env) -> None:
    given = _payload(env.open("verifier", S_A, upstreams=("pkg-b", "pkg-a", "pkg-a")))
    assert given["upstreams"] == ["pkg-a", "pkg-b"]
    assert given["upstream_identities"] == ["pkg-a", "pkg-b"]

    # A record with module entries: the identities are the union, so naming one cannot hide another.
    text = render_test_declaration("rec-mods").replace(
        "third_party = false", 'third_party = false\npaths = ["src/impl"]'
    )
    text += (
        '\n[provenance]\nlevel_claimed = "L1"\n\n'
        '[[provenance.modules]]\nmodule = "core"\nupstream = "pkg-m"\nrelationship = "clean_room"\n'
    )
    env.declare_raw("rec-mods", text)
    union = _payload(env.open("verifier", S_B, record_id="rec-mods", upstreams=("pkg-a",)))
    assert union["upstreams"] == ["pkg-a"]
    assert union["upstream_identities"] == ["pkg-a", "pkg-m"]
    only_modules = _payload(env.open("spec_author", S_B, record_id="rec-mods", upstreams=()))
    assert only_modules["upstream_identities"] == ["pkg-m"]


def test_verifier_open_with_no_upstream_and_no_modules_refused(env: Env) -> None:
    for role in ("verifier", "spec_author"):
        with pytest.raises(CleanroomSessionError) as exc:
            env.open(role, S_A, upstreams=())
        assert exc.value.code == "record_has_no_modules"


# --------------------------------------------------------------------------- lookups


def test_key_status_registered_only(env: Env) -> None:
    key = _payload(env.open("implementer", S_A))["session_key"]
    status = key_status(env.store, RECORD, key)
    assert (status.registered, status.sealed, status.bound) == (True, False, False)
    absent = key_status(env.store, RECORD, "0" * 64)
    assert (absent.registered, absent.sealed, absent.bound) == (False, False, False)
    assert session_counts(env.store, RECORD) == (1, 0)


def test_key_status_registered_sealed_bound(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    assert not key_status(env.store, RECORD, key).sealed
    _seal_top(env, key)
    status = key_status(env.store, RECORD, key)
    assert (status.registered, status.sealed, status.bound) == (True, True, True)
    assert session_counts(env.store, RECORD) == (1, 1)


def test_current_declaration_unknown_record_refused(env: Env) -> None:
    with pytest.raises(CleanroomSessionError) as exc:
        current_declaration(env.store, "no-such-record")
    assert exc.value.code == "record_not_found"


def test_current_declaration_returns_latest_declaration(env: Env) -> None:
    decl, sha, pair_key = current_declaration(env.store, RECORD)
    assert decl["implementation"]["paths"] == ["src/impl"]
    assert sha == hashlib.sha256(env.store.get_bytes(sha)).hexdigest()
    assert pair_key == pair_key_string(pair_identity_key(decl))


# --------------------------------------------------------------------------- idempotence and segments


def test_second_open_same_key_role_segment_is_idempotent(env: Env) -> None:
    first = env.open("implementer", S_A)
    before = env.snapshot()
    again = env.open("implementer", S_A)
    assert again == first
    assert env.snapshot() == before
    assert len(session_entries(env.store, RECORD)) == 1


def test_open_with_different_stated_inputs_is_a_conflict_naming_the_fields(env: Env) -> None:
    env.open("implementer", S_A, model="model-a", agent_id="x")
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, model="model-b", agent_id="y", prompt_sha256="f" * 64)
    assert exc.value.code == "CLEANROOM_OPEN_CONFLICT"
    for name in ("model", "agent_id", "prompt_sha256"):
        assert name in str(exc.value)
    assert "spec_sha256" not in str(exc.value)
    assert env.snapshot() == before
    # Identical inputs stay idempotent.
    env.open("implementer", S_A, model="model-a", agent_id="x")
    assert len(session_entries(env.store, RECORD)) == 1


def test_same_key_in_another_role_is_a_different_open(env: Env) -> None:
    first = env.open("spec_author", S_A)
    other = env.open("verifier", S_A)  # spec author and verifier may share a lineage
    assert other.entry_id != first.entry_id
    assert _payload(other)["session_key"] == _payload(first)["session_key"]
    assert len(session_entries(env.store, RECORD)) == 2


def test_segment_1_before_segment_0_sealed_refused(env: Env) -> None:
    env.open("implementer", S_A)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, segment=1)
    assert exc.value.code == "segment_out_of_order"
    with pytest.raises(CleanroomSessionError):
        env.open("implementer", S_B, segment=1)  # no segment 0 at all


def test_seal_unknown_key_refused(env: Env) -> None:
    env.open("implementer", S_FIX)
    with pytest.raises(CleanroomSessionError):
        _seal_top(env, "0" * 64)


def test_seal_different_transcript_sha_is_seal_conflict(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    _seal_top(env, key)
    changed = env.tmp / "changed.jsonl"
    changed.write_bytes(
        (FIX / "transcript_top_level.jsonl").read_bytes()
        + (FIX / "transcript_top_level.jsonl").read_bytes()
    )
    with pytest.raises(CleanroomSessionError) as exc:
        _seal_top(env, key, transcript=changed)
    assert exc.value.code == "CLEANROOM_SEAL_CONFLICT"


def test_seal_after_worktree_removed_refused(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    shutil.rmtree(env.repo)
    with pytest.raises(CleanroomSessionError) as exc:
        _seal_top(env, key)
    assert exc.value.code == "worktree_missing"


def test_seal_with_refs_snapshot_missing_refused(env: Env) -> None:
    p = _payload(env.open("implementer", S_FIX))
    env.store.blob_path(p["refs_snapshot_sha256"]).unlink()
    with pytest.raises(CleanroomSessionError):
        _seal_top(env, p["session_key"])


def test_implementer_open_without_prompt_author_refused(env: Env) -> None:
    with pytest.raises(CleanroomSessionError) as exc:
        open_session(
            env.store,
            record_id=RECORD,
            role="implementer",
            surface=SURFACE,
            pair=SessionPair(S_A, ""),
            opened_by=PERSON,
            worktree=env.repo,
        )
    assert exc.value.code == "prompt_author_missing"


# --------------------------------------------------------------------------- AC-1.9: self-registration


def test_self_registration_refused_and_ledger_byte_identical(env: Env) -> None:
    env.open("spec_author", S_B)  # some prior state, so the listing is not empty
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, caller_session_id=S_A)
    assert exc.value.code == "CLEANROOM_SELF_REGISTRATION"
    assert env.snapshot() == before


def test_self_registration_applies_to_top_level_implementers_only(env: Env) -> None:
    # A subagent's shell reads its parent's id, which legitimately dispatches it.
    env.open("implementer", S_A, D1, caller_session_id=S_A)
    # Any other role's top-level session may register itself.
    env.open("verifier", S_B, caller_session_id=S_B)
    # A different caller id is not self-registration.
    env.open("implementer", S_FIX, caller_session_id=S_A)


def test_self_registration_seal_refused_and_ledger_byte_identical(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        _seal_top(env, key, caller_session_id=S_FIX)
    assert exc.value.code == "CLEANROOM_SELF_REGISTRATION"
    assert env.snapshot() == before


# --------------------------------------------------------------------------- repeat seal (5b)


def _subagent_setup(env: Env, *, hide_meta: bool) -> tuple[Path, str]:
    fx = _fix_copy(env.tmp)
    if hide_meta:
        (fx / "agent-a1111111111111111.meta.json").rename(fx / "meta.hidden")
    opener = JudgementActor(kind="agent", name="orchestrator", session_id=S_FIX)
    entry = env.open(
        "implementer",
        S_FIX,
        D1,
        agent_id=AGENT1,
        prompt_sha256=MINT_PROMPT_SHA,
        opened_by=opener,
    )
    return fx, _payload(entry)["session_key"]


def _seal_sub(env: Env, fx: Path, key: str):
    return seal_session(
        env.store,
        record_id=RECORD,
        role="implementer",
        key=key,
        segment=0,
        transcript=fx / "transcript_subagent.jsonl",
        dispatch_records=fx / "dispatches.jsonl",
    )


def _seal_count(env: Env) -> int:
    return sum(1 for e in session_entries(env.store, RECORD) if _payload(e)["event"] == "seal")


def test_repeat_seal_fills_incomplete_evidence_once(env: Env) -> None:
    fx, key = _subagent_setup(env, hide_meta=True)
    first = _seal_sub(env, fx, key)
    assert first is not None
    assert key_status(env.store, RECORD, key).bound  # bound, but evidence is not yet complete
    (fx / "meta.hidden").rename(fx / "agent-a1111111111111111.meta.json")
    second = _seal_sub(env, fx, key)
    assert second is not None
    p = _payload(second)
    assert p["evidence_only"] is True
    assert "tip" not in p and "commits" not in p
    assert p["collector_evidence"]["spawn_depth"] == 1
    assert _seal_count(env) == 2
    assert _seal_sub(env, fx, key) is None  # complete now: nothing more is written
    assert _seal_count(env) == 2


def test_repeat_seal_over_complete_evidence_writes_nothing(env: Env) -> None:
    fx, key = _subagent_setup(env, hide_meta=False)
    assert _seal_sub(env, fx, key) is not None
    before = env.snapshot()
    assert _seal_sub(env, fx, key) is None
    assert env.snapshot() == before


def test_repeat_seal_reading_incomplete_evidence_writes_nothing(env: Env) -> None:
    fx, key = _subagent_setup(env, hide_meta=True)
    assert _seal_sub(env, fx, key) is not None
    before = env.snapshot()
    assert _seal_sub(env, fx, key) is None  # still incomplete: evidence never gets worse
    assert env.snapshot() == before


# --------------------------------------------------------------------------- chain findings (5b)


def test_tree_hash_differs_from_previous_seal_is_unsessioned_change(env: Env) -> None:
    first = _payload(env.open("implementer", S_FIX))["session_key"]
    _seal_top(env, first)
    _commit_change(env.repo, "src/impl/a.py", "changed outside any session\n")
    env.open("implementer", S_B)
    findings = implementer_chain_findings(session_entries(env.store, RECORD))
    assert "unsessioned_change" in findings


def test_two_open_implementer_sessions_is_overlapping_segments(env: Env) -> None:
    env.open("implementer", S_A)
    env.open("implementer", S_B)
    findings = implementer_chain_findings(session_entries(env.store, RECORD))
    assert "overlapping_segments" in findings
    assert "segment_unsealed" in findings


def test_chain_findings_refuses_entries_of_more_than_one_record(env: Env) -> None:
    env.declare("rec-2")
    env.open("implementer", S_A)
    env.open("implementer", S_B, record_id="rec-2")
    both = [e for e in read_entries(env.store.root) if e.kind == KIND_CLEANROOM_SESSION]
    with pytest.raises(ValueError):
        implementer_chain_findings(both)
    implementer_chain_findings(session_entries(env.store, RECORD))  # one record is fine


def test_seal_reads_dispatch_records_from_cwd_primary_checkout(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.parity.cleanroom_evidence import DISPATCH_RECORDS_ENV

    fx, key = _subagent_setup(env, hide_meta=False)
    project = _init_repo(env.tmp / "project", {"README.md": "p\n"})
    (project / ".praxia").mkdir()
    shutil.copy(fx / "dispatches.jsonl", project / ".praxia" / "dispatches.jsonl")
    assert not (env.repo / ".praxia").exists()  # the implementer's worktree has no records
    monkeypatch.delenv(DISPATCH_RECORDS_ENV, raising=False)
    monkeypatch.chdir(project)
    entry = seal_session(
        env.store,
        record_id=RECORD,
        role="implementer",
        key=key,
        segment=0,
        transcript=fx / "transcript_subagent.jsonl",
    )
    assert entry is not None
    evidence = _payload(entry)["collector_evidence"]
    assert (evidence["mint_count"], evidence["join_count"]) == (1, 1)


def _count_reads(monkeypatch: pytest.MonkeyPatch, *targets: Path) -> dict[str, int]:
    """Count every open of each target through builtins.open, io.open, Path.open and Path.read_bytes."""
    import builtins
    import io

    counts = {str(t): 0 for t in targets}
    real_open = io.open

    def spy(file: Any, *args: Any, **kwargs: Any):
        if str(file) in counts:
            counts[str(file)] += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    return counts


@pytest.mark.parametrize("role", ["verifier", "implementer"])
def test_seal_reads_the_transcript_and_records_once(
    env: Env, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    transcript = env.tmp / "transcript.jsonl"
    shutil.copy(FIX / "transcript_top_level.jsonl", transcript)
    records = env.tmp / "dispatches.jsonl"
    shutil.copy(FIX / "dispatches.jsonl", records)
    key = _payload(env.open(role, S_FIX))["session_key"]
    counts = _count_reads(monkeypatch, transcript, records)
    entry = _seal_top(env, key, role=role, transcript=transcript, dispatch_records=records)
    assert entry is not None
    assert counts[str(transcript)] == 1
    assert counts[str(records)] <= 1  # a top-level session has no dispatch lines to read
    assert (
        _payload(entry)["transcript_sha256"] == hashlib.sha256(transcript.read_bytes()).hexdigest()
    )


def test_seal_hash_and_scan_agree_when_the_transcript_grows_between_reads(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import io

    transcript = env.tmp / "transcript.jsonl"
    original = (FIX / "transcript_top_level.jsonl").read_bytes()
    transcript.write_bytes(original)
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    seen: list[int] = []
    real_open = io.open

    def spy(file: Any, *args: Any, **kwargs: Any):
        if str(file) == str(transcript):
            seen.append(1)
            if len(seen) > 1:  # a second read sees another session's record
                return io.BytesIO(original + b'{"sessionId": "someone-else"}\n')
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy)
    entry = _seal_top(env, key, transcript=transcript)
    assert entry is not None and len(seen) == 1
    p = _payload(entry)
    assert p["transcript_sha256"] == hashlib.sha256(original).hexdigest()
    assert p["collector_evidence"]["root_seen"] is True
    assert env.store.get_bytes(p["transcript_sha256"]) == original


# --------------------------------------------------------------------------- B3, B5, B6, B8


def test_seal_records_zero_pruned_snapshot_shas_normally(env: Env) -> None:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    assert _payload(_seal_top(env, key))["snapshot_shas_pruned"] == 0


def test_seal_records_how_many_snapshot_shas_were_pruned(env: Env) -> None:
    _git(env.repo, "switch", "-q", "-c", "doomed")
    (env.repo / "doomed.txt").write_text("d\n")
    _git(env.repo, "add", "doomed.txt")
    _git(env.repo, "commit", "-q", "-m", "doomed")
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    _git(env.repo, "switch", "-q", "-")
    _git(env.repo, "branch", "-q", "-D", "doomed")
    _git(env.repo, "reflog", "expire", "--expire=now", "--all")
    _git(env.repo, "gc", "-q", "--prune=now")
    p = _payload(_seal_top(env, key))
    assert p["snapshot_shas_pruned"] >= 1
    assert p["commits"] == []


def test_git_timeout_is_refused_as_git_timeout_and_writes_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = cg.subprocess.run

    def boom(cmd: list[str], *args: Any, **kwargs: Any):
        if "status" in cmd:
            raise subprocess.TimeoutExpired(cmd="git", timeout=60)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(cg.subprocess, "run", boom)
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A)
    assert exc.value.code == "git_timeout"
    assert "git status timed out" in str(exc.value)
    assert env.snapshot() == before


def _non_utf8_branch(repo: Path) -> None:
    made = subprocess.run(
        ["git", "branch", b"bad-\xff\xfe"], cwd=repo, capture_output=True, check=False
    )
    if made.returncode != 0:
        pytest.skip(f"git refuses the branch name: {made.stderr!r}")


def test_open_and_seal_survive_a_non_utf8_branch_name(env: Env) -> None:
    _non_utf8_branch(env.repo)
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    assert _payload(_seal_top(env, key))["commits"] == []


def test_non_utf8_dirty_path_refusal_is_printable_and_json_safe(env: Env) -> None:
    bad = os.path.join(os.fsencode(env.repo), b"src", b"impl", b"\xff.py")
    try:
        with open(bad, "wb") as fh:
            fh.write(b"x\n")
    except OSError:
        pytest.skip("filesystem refuses non-UTF-8 file names")
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A)
    assert exc.value.code == "worktree_dirty"
    text = str(exc.value)
    text.encode("utf-8")
    json.dumps({"error": text}).encode("utf-8")
    assert "\\udcff" in text


def test_empty_dispatch_records_env_disables_the_records(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bathos.parity.cleanroom_evidence import DISPATCH_RECORDS_ENV

    fx, key = _subagent_setup(env, hide_meta=False)
    shutil.copy(fx / "dispatches.jsonl", env.tmp / "project-dispatches.jsonl")
    monkeypatch.setenv(DISPATCH_RECORDS_ENV, "")
    entry = seal_session(
        env.store,
        record_id=RECORD,
        role="implementer",
        key=key,
        segment=0,
        transcript=fx / "transcript_subagent.jsonl",
    )
    assert entry is not None
    evidence = _payload(entry)["collector_evidence"]
    assert evidence["mint_count"] is None and evidence["join_count"] is None
    assert not key_status(env.store, RECORD, key).bound


@pytest.mark.parametrize("via", ["explicit", "env"])
def test_empty_dispatch_records_file_counts_zero(
    env: Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    from bathos.parity.cleanroom_evidence import DISPATCH_RECORDS_ENV

    fx, key = _subagent_setup(env, hide_meta=False)
    empty = env.tmp / "empty-dispatches.jsonl"
    empty.write_text("")
    kw: dict[str, Any] = {}
    if via == "explicit":
        kw["dispatch_records"] = empty
    else:
        monkeypatch.setenv(DISPATCH_RECORDS_ENV, str(empty))
    entry = seal_session(
        env.store,
        record_id=RECORD,
        role="implementer",
        key=key,
        segment=0,
        transcript=fx / "transcript_subagent.jsonl",
        **kw,
    )
    assert entry is not None
    evidence = _payload(entry)["collector_evidence"]
    assert (evidence["mint_count"], evidence["join_count"]) == (0, 0)
    assert not key_status(env.store, RECORD, key).bound


def test_repeat_open_by_a_non_implementer_ignores_a_different_cwd_worktree(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    here, there = env.tmp / "cwd-a", env.tmp / "cwd-b"
    here.mkdir()
    there.mkdir()
    monkeypatch.chdir(here)
    first = env.open("verifier", S_A)
    monkeypatch.chdir(there)
    before = env.snapshot()
    again = env.open("verifier", S_A)  # the stated worktree (cwd) differs; verifier excludes it
    assert again == first
    assert env.snapshot() == before


def test_repeat_open_by_an_implementer_with_another_worktree_conflicts(env: Env) -> None:
    other = _init_repo(env.tmp / "wt2", {"src/impl/a.py": "a\n"})
    env.open("implementer", S_A)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, worktree=other)
    assert exc.value.code == "CLEANROOM_OPEN_CONFLICT"
    assert "worktree" in str(exc.value)


# --------------------------------------------------------------------------- git and concurrency


def test_open_outside_a_git_repository_refused(env: Env) -> None:
    plain = env.tmp / "plain"
    plain.mkdir()
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, worktree=plain)
    assert exc.value.code == "not_a_worktree"
    assert str(plain) in str(exc.value)
    assert env.snapshot() == before


def test_open_with_unborn_head_refused_naming_the_worktree(env: Env) -> None:
    unborn = _init_repo(env.tmp / "unborn", commit=False)
    with pytest.raises(CleanroomSessionError) as exc:
        env.open("implementer", S_A, worktree=unborn)
    assert exc.value.code == "worktree_head_unreadable"
    assert str(unborn) in str(exc.value)


def test_concurrent_open_yields_one_entry(env: Env) -> None:
    barrier = threading.Barrier(4)

    def run() -> str:
        barrier.wait()
        return env.open("implementer", S_A).entry_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _i: run(), range(4)))
    assert len(set(ids)) == 1
    assert len(session_entries(env.store, RECORD)) == 1
    kinds = [e.kind for e in read_entries(env.store.root)]
    assert kinds.count(KIND_CLEANROOM_SESSION) == 1


# --------------------------------------------------------------------------- every refusal writes nothing


def _case_no_impl_paths(env: Env) -> tuple[Callable[[], Any], str]:
    env.declare("rec-nopaths", paths=None)
    return lambda: env.open("implementer", S_A, record_id="rec-nopaths"), "record_has_no_impl_paths"


def _case_dirty(env: Env) -> tuple[Callable[[], Any], str]:
    (env.repo / "src/impl/untracked.py").write_text("x\n")
    return lambda: env.open("implementer", S_A), "worktree_dirty"


def _case_no_prompt_author(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("implementer", S_A, prompt_author=None), "prompt_author_missing"


def _case_no_modules(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("verifier", S_A, upstreams=()), "record_has_no_modules"


def _case_self_registration(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open(
        "implementer", S_A, caller_session_id=S_A
    ), "CLEANROOM_SELF_REGISTRATION"


def _case_actor_conflict(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("implementer", S_B)
    return lambda: env.open("spec_reviewer", S_B), "CLEANROOM_ACTOR_CONFLICT"


def _case_segment_order(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("implementer", S_A)
    return lambda: env.open("implementer", S_A, segment=1), "segment_out_of_order"


def _case_not_a_worktree(env: Env) -> tuple[Callable[[], Any], str]:
    plain = env.tmp / "plain"
    plain.mkdir()
    return lambda: env.open("implementer", S_A, worktree=plain), "not_a_worktree"


def _case_worktree_missing(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("implementer", S_A, worktree=env.tmp / "gone"), "worktree_missing"


def _case_unborn_head(env: Env) -> tuple[Callable[[], Any], str]:
    unborn = _init_repo(env.tmp / "unborn", commit=False)
    return lambda: env.open("implementer", S_A, worktree=unborn), "worktree_head_unreadable"


def _case_record_not_found(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("verifier", S_A, record_id="no-such-record"), "record_not_found"


def _case_invalid_role(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("auditor", S_A), "invalid_input"


def _case_empty_pair(env: Env) -> tuple[Callable[[], Any], str]:
    return lambda: env.open("spec_reviewer", "", ""), "invalid_input"


def _seal_case(env: Env, key: str, role: str = "implementer", **kw: Any) -> Callable[[], Any]:
    return lambda: _seal_top(env, key, role=role, **kw)


def _case_seal_unknown_key(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("implementer", S_FIX)
    return _seal_case(env, "0" * 64), "open_not_found"


def _case_seal_wrong_role(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    return _seal_case(env, key, role="verifier"), "open_not_found"


def _case_seal_invalid_role(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    return _seal_case(env, key, role="auditor"), "invalid_input"


def _case_seal_self_registration(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    return _seal_case(env, key, caller_session_id=S_FIX), "CLEANROOM_SELF_REGISTRATION"


def _case_seal_conflict(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    _seal_top(env, key)
    changed = env.tmp / "changed.jsonl"
    changed.write_bytes((FIX / "transcript_top_level.jsonl").read_bytes() * 2)
    return _seal_case(env, key, transcript=changed), "CLEANROOM_SEAL_CONFLICT"


def _case_seal_transcript_missing(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    return _seal_case(env, key, transcript=env.tmp / "nope.jsonl"), "transcript_invalid"


def _case_seal_transcript_empty(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    empty = env.tmp / "empty.jsonl"
    empty.write_bytes(b"")
    return _seal_case(env, key, transcript=empty), "transcript_invalid"


def _case_seal_transcript_truncated(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    cut = env.tmp / "cut.jsonl"
    cut.write_bytes((FIX / "transcript_top_level.jsonl").read_bytes() + b'{"type": "user", "sess')
    return _seal_case(env, key, transcript=cut), "transcript_invalid"


def _case_seal_worktree_missing(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    shutil.rmtree(env.repo)
    return _seal_case(env, key), "worktree_missing"


def _case_seal_refs_missing(env: Env) -> tuple[Callable[[], Any], str]:
    p = _payload(env.open("implementer", S_FIX))
    env.store.blob_path(p["refs_snapshot_sha256"]).unlink()
    return _seal_case(env, p["session_key"]), "refs_snapshot_missing"


def _case_seal_impl_path_missing(env: Env) -> tuple[Callable[[], Any], str]:
    env.declare("rec-empty", paths=("src/not_there_yet",))
    key = _payload(env.open("implementer", S_FIX, record_id="rec-empty"))["session_key"]
    return (
        lambda: seal_session(
            env.store,
            record_id="rec-empty",
            role="implementer",
            key=key,
            segment=0,
            transcript=FIX / "transcript_top_level.jsonl",
            dispatch_records=FIX / "dispatches.jsonl",
        ),
        "impl_path_missing",
    )


def _case_seal_dirty(env: Env) -> tuple[Callable[[], Any], str]:
    key = _payload(env.open("implementer", S_FIX))["session_key"]
    (env.repo / "src/impl/untracked.py").write_text("x\n")
    return _seal_case(env, key), "worktree_dirty"


_REFUSALS = {
    "record_has_no_impl_paths": _case_no_impl_paths,
    "worktree_dirty": _case_dirty,
    "prompt_author_missing": _case_no_prompt_author,
    "record_has_no_modules": _case_no_modules,
    "CLEANROOM_SELF_REGISTRATION": _case_self_registration,
    "CLEANROOM_ACTOR_CONFLICT": _case_actor_conflict,
    "segment_out_of_order": _case_segment_order,
    "not_a_worktree": _case_not_a_worktree,
    "worktree_missing": _case_worktree_missing,
    "worktree_head_unreadable": _case_unborn_head,
    "record_not_found": _case_record_not_found,
    "invalid_role": _case_invalid_role,
    "empty_pair": _case_empty_pair,
    "seal_open_not_found": _case_seal_unknown_key,
    "seal_wrong_role": _case_seal_wrong_role,
    "seal_invalid_role": _case_seal_invalid_role,
    "seal_self_registration": _case_seal_self_registration,
    "seal_conflict": _case_seal_conflict,
    "seal_transcript_missing": _case_seal_transcript_missing,
    "seal_transcript_empty": _case_seal_transcript_empty,
    "seal_transcript_truncated": _case_seal_transcript_truncated,
    "seal_worktree_missing": _case_seal_worktree_missing,
    "seal_refs_snapshot_missing": _case_seal_refs_missing,
    "seal_impl_path_missing": _case_seal_impl_path_missing,
    "seal_worktree_dirty": _case_seal_dirty,
}


def _case_open_conflict(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("implementer", S_A, model="model-a")
    return lambda: env.open("implementer", S_A, model="model-b"), "CLEANROOM_OPEN_CONFLICT"


def _case_seal_snapshot_content_mismatch(env: Env) -> tuple[Callable[[], Any], str]:
    p = _payload(env.open("implementer", S_FIX))
    env.store.blob_path(p["refs_snapshot_sha256"]).write_bytes(
        b"refs/heads/main " + b"0" * 40 + b"\n"
    )
    return _seal_case(env, p["session_key"]), "refs_snapshot_missing"


def _case_verifier_dispatches_implementer(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("verifier", S_A)
    return lambda: env.open("implementer", S_A, D1), "CLEANROOM_ACTOR_CONFLICT"


def _case_spec_author_dispatches_implementer(env: Env) -> tuple[Callable[[], Any], str]:
    env.open("spec_author", S_A)
    return lambda: env.open("implementer", S_A, D1), "CLEANROOM_ACTOR_CONFLICT"


_REFUSALS.update(
    {
        "open_conflict": _case_open_conflict,
        "seal_snapshot_content_mismatch": _case_seal_snapshot_content_mismatch,
        "verifier_dispatches_implementer": _case_verifier_dispatches_implementer,
        "spec_author_dispatches_implementer": _case_spec_author_dispatches_implementer,
    }
)


@pytest.mark.parametrize("case", list(_REFUSALS), ids=list(_REFUSALS))
def test_every_refusal_leaves_ledger_unchanged(env: Env, case: str) -> None:
    attempt, expected = _REFUSALS[case](env)
    before = env.snapshot()
    with pytest.raises(CleanroomSessionError) as exc:
        attempt()
    assert exc.value.code == expected
    assert env.snapshot() == before
