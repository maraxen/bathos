"""Clean-room session records: ``open`` entries, structural refusals and lookups (spec 261209, CR-1).

Ledger kind ``cleanroom_session``. This module holds the ``open`` event, the refusals that act at
``open`` and the read-side lookups. ``seal_session`` and ``implementer_chain_findings`` (Task 5b) follow.

What an entry proves. An ``open`` entry records a statement by the opener (R8). Whether the session
was what the opener said is ``bound`` (see ``cleanroom_evidence``), computed from stored evidence.

Refusals here are structural (``CLEANROOM_ACTOR_CONFLICT``, ``CLEANROOM_SELF_REGISTRATION``) or input
validation; both refuse at every gate stage and write nothing (spec section 4, "Staging of refusals").
Every refusal is raised before the first write. The only writes are the refs-snapshot blob and one
``append_entry``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.parity import cleanroom_git as cg
from bathos.parity.cleanroom_evidence import (
    SessionPair,
    is_bound,
    is_complete,
    read_collector_evidence_from_bytes,
    read_collector_evidence_hashed,
    resolve_dispatch_records,
)
from bathos.parity.judgement import JudgementActor, JudgementInvalidError, parse_actor
from bathos.parity.ledger import (
    KIND_CLEANROOM_SESSION,
    ParityLedgerEntry,
    append_entry,
    latest_per_record,
    ledger_lock,
    pair_identity_key,
    pair_key_string,
    read_entries,
)
from bathos.parity.schema import _iter_provenance_modules, canonical_json, implementation_paths
from bathos.parity.store import ParityStore

logger = logging.getLogger(__name__)

ROLES = ("spec_author", "spec_reviewer", "implementer", "verifier")

# Roles that read upstream may share a lineage; the other two must be disjoint from every other role.
_MAY_SHARE_LINEAGE = frozenset({"spec_author", "verifier"})
_UPSTREAM_ROLES = frozenset({"spec_author", "verifier"})


class CleanroomSessionError(RuntimeError):
    """A session command was refused. ``code`` names the refusal, e.g. ``CLEANROOM_ACTOR_CONFLICT``."""

    def __init__(self, code: str, message: str) -> None:
        # Messages carry git-derived text (paths, ref names) that may hold lone surrogates.
        message = cg.safe_text(message)
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


# --------------------------------------------------------------------------- identity


def session_key(surface: str, pair: SessionPair) -> str:
    """sha256 of the canonical JSON of (``surface``, ``session_id``, ``dispatch_id``)."""
    body = canonical_json([surface, pair.session_id, pair.dispatch_id])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _same_pair(a: SessionPair, b: SessionPair) -> bool:
    """Pair rule: same actor when both have a ``dispatch_id`` and the ids are equal, or both have none
    and the ``session_id``s are equal. Otherwise different."""
    if a.dispatch_id and b.dispatch_id:
        return a.dispatch_id == b.dispatch_id
    if not a.dispatch_id and not b.dispatch_id:
        return a.session_id == b.session_id
    return False


def same_lineage(
    a: SessionPair,
    b: SessionPair,
    parents: Mapping[SessionPair, SessionPair | None],
    role_holders: Collection[SessionPair],
) -> bool:
    """True when ``a`` and ``b`` are the same actor; or the parent of ``a`` is ``b`` and ``b`` holds a
    role on the record; or the same with ``a`` and ``b`` exchanged."""
    if _same_pair(a, b):
        return True
    holders = set(role_holders)
    parent_a, parent_b = parents.get(a), parents.get(b)
    if parent_a is not None and parent_a == b and b in holders:
        return True
    return parent_b is not None and parent_b == a and a in holders


# --------------------------------------------------------------------------- lookups


def _payload(entry: ParityLedgerEntry) -> dict[str, Any]:
    return json.loads(entry.payload)


def session_entries(store: ParityStore, record_id: str) -> list[ParityLedgerEntry]:
    """Every ``cleanroom_session`` entry of the record, in append order."""
    return [
        e
        for e in read_entries(store.root)
        if e.kind == KIND_CLEANROOM_SESSION and e.record_id == record_id
    ]


def current_declaration(store: ParityStore, record_id: str) -> tuple[Mapping[str, Any], str, str]:
    """(declaration, declaration_sha256, pair_key string) of the record's latest declaration entry."""
    entry = latest_per_record(read_entries(store.root)).get(record_id)
    if entry is None:
        raise CleanroomSessionError(
            "record_not_found", f"no declaration entry for record {record_id!r}"
        )
    try:
        declaration = tomllib.loads(store.get_bytes(entry.declaration_sha256).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise CleanroomSessionError(
            "record_not_found",
            f"declaration blob {entry.declaration_sha256} of record {record_id!r} is unreadable: {exc}",
        ) from exc
    return declaration, entry.declaration_sha256, pair_key_string(pair_identity_key(declaration))


def _is_event(entry: ParityLedgerEntry, event: str) -> bool:
    return _payload(entry).get("event") == event


def _segment_id(payload: Mapping[str, Any]) -> tuple[str, str, int]:
    return str(payload.get("role")), str(payload.get("session_key")), int(payload.get("segment", 0))


def _opens(entries: Sequence[ParityLedgerEntry]) -> list[tuple[ParityLedgerEntry, dict[str, Any]]]:
    out = []
    for e in entries:
        p = _payload(e)
        if p.get("event") == "open":
            out.append((e, p))
    return out


def _seals(entries: Sequence[ParityLedgerEntry]) -> list[tuple[ParityLedgerEntry, dict[str, Any]]]:
    out = []
    for e in entries:
        p = _payload(e)
        if p.get("event") == "seal":
            out.append((e, p))
    return out


def find_open(
    store: ParityStore, *, record_id: str, role: str, key: str, segment: int
) -> ParityLedgerEntry | None:
    """The ``open`` entry for (record, role, session key, segment), or ``None``."""
    return _find_open_in(session_entries(store, record_id), role=role, key=key, segment=segment)


def _find_open_in(
    entries: Sequence[ParityLedgerEntry], *, role: str, key: str, segment: int
) -> ParityLedgerEntry | None:
    for e, p in _opens(entries):
        if _segment_id(p) == (role, key, segment):
            return e
    return None


def _latest_evidence(
    entries: Sequence[ParityLedgerEntry], role: str, key: str, segment: int
) -> Mapping[str, Any] | None:
    """The ``collector_evidence`` of the segment's latest ``seal`` entry, or ``None`` when unsealed."""
    latest: Mapping[str, Any] | None = None
    for _e, p in _seals(entries):
        if _segment_id(p) == (role, key, segment) and isinstance(
            p.get("collector_evidence"), Mapping
        ):
            latest = p["collector_evidence"]
    return latest


def _is_sealed(entries: Sequence[ParityLedgerEntry], role: str, key: str, segment: int) -> bool:
    return any(_segment_id(p) == (role, key, segment) for _e, p in _seals(entries))


@dataclass(frozen=True)
class KeyStatus:
    """State of a session key on a record. ``bound`` is computed, never stored."""

    registered: bool  # an open entry of this record has the key
    sealed: bool  # registered, and every opened segment of the key has a seal
    bound: bool  # registered, and every opened segment is sealed and ``is_bound`` over its evidence


def key_status(store: ParityStore, record_id: str, key: str) -> KeyStatus:
    """``registered``, ``sealed`` and ``bound`` for a key. A key held in several roles or segments is
    ``sealed`` and ``bound`` only when every one of them is: spec CR-1 defines the states per segment,
    and the stricter reading means a half-sealed key is never counted as bound."""
    return _key_status_in(session_entries(store, record_id), key)


def _key_status_in(entries: Sequence[ParityLedgerEntry], key: str) -> KeyStatus:
    opens = [(e, p) for e, p in _opens(entries) if p.get("session_key") == key]
    if not opens:
        return KeyStatus(False, False, False)
    sealed = True
    bound = True
    for _e, p in opens:
        role, _k, segment = _segment_id(p)
        evidence = _latest_evidence(entries, role, key, segment)
        if not _is_sealed(entries, role, key, segment):
            sealed = False
        if evidence is None or not is_bound(p, evidence):
            bound = False
    return KeyStatus(True, sealed, sealed and bound)


def session_counts(store: ParityStore, record_id: str) -> tuple[int, int]:
    """(registered, bound): distinct session keys opened on the record, and those that are ``bound``."""
    entries = session_entries(store, record_id)
    keys = sorted({str(p.get("session_key")) for _e, p in _opens(entries)})
    bound = sum(1 for k in keys if _key_status_in(entries, k).bound)
    return len(keys), bound


# --------------------------------------------------------------------------- open: helpers


def _actor_entry(actor: JudgementActor, field: str) -> dict[str, str]:
    try:
        parse_actor(actor.to_dict())
    except JudgementInvalidError as exc:
        raise CleanroomSessionError("invalid_input", f"{field}: {exc}") from exc
    if actor.kind == "person":
        return {"kind": "person", "name": actor.name}
    return {"kind": "session", "session_id": actor.session_id, "dispatch_id": actor.dispatch_id}


def _module_upstreams(declaration: Mapping[str, Any]) -> list[str]:
    prov = declaration.get("provenance")
    if not isinstance(prov, Mapping):
        return []
    found = []
    for _path, entry in _iter_provenance_modules(prov):
        if isinstance(entry, Mapping):
            upstream = entry.get("upstream")
            if isinstance(upstream, str) and upstream.strip():
                found.append(upstream.strip())
    return found


def _marked_worktree_cwd() -> bool:
    """WP24 marker check: cwd inside a worktree that carries `.bathos-cleanroom.toml`."""
    from bathos.parity.cleanroom_policy import find_cleanroom_marker

    return find_cleanroom_marker() is not None


def _record_exposure_at_open(
    store: ParityStore,
    *,
    record_id: str,
    role: str,
    pair: SessionPair,
    upstream_identities: Sequence[str],
) -> None:
    """CR-7: one exposure entry per upstream identity at a verifier or spec-author ``open``.

    Does nothing in this slice. The ``open`` entry stores ``upstream_identities[]`` and CR-7 counts the
    entry itself as a source, so nothing is lost by waiting.
    """


def _git_failure(worktree: Path, exc: cg.CleanroomGitError) -> tuple[str, str]:
    code = {
        "worktree_missing": "worktree_missing",
        "not_a_worktree": "not_a_worktree",
        "git_timeout": "git_timeout",
    }.get(exc.reason, "worktree_head_unreadable")
    return code, f"worktree {worktree}: {exc}"


def _parents_at_open(pairs: Collection[SessionPair]) -> dict[SessionPair, SessionPair | None]:
    """No collector evidence exists at ``open``, so the parent of a session with a ``dispatch_id`` is
    taken to be (``session_id``, empty). Conservative: ``assess`` reads stored evidence instead."""
    return {
        p: (SessionPair(p.session_id, "") if p.dispatch_id and p.session_id else None)
        for p in pairs
    }


def _check_role_disjointness(
    entries: Sequence[ParityLedgerEntry], *, role: str, pair: SessionPair
) -> None:
    existing = [
        (
            SessionPair(str(p.get("session_id", "")), str(p.get("dispatch_id", ""))),
            str(p.get("role")),
        )
        for _e, p in _opens(entries)
    ]
    holders = {pr for pr, _r in existing} | {pair}
    parents = _parents_at_open(holders)
    for other, other_role in existing:
        if other_role == role:
            continue  # segments and successive sessions of one role are not a role conflict
        if role in _MAY_SHARE_LINEAGE and other_role in _MAY_SHARE_LINEAGE:
            continue
        if same_lineage(pair, other, parents, holders):
            raise CleanroomSessionError(
                "CLEANROOM_ACTOR_CONFLICT",
                f"{role} session {pair.session_id!r}/{pair.dispatch_id!r} shares a lineage with the "
                f"{other_role} session {other.session_id!r}/{other.dispatch_id!r} on this record",
            )


def _check_same_inputs(
    existing: ParityLedgerEntry, stated: Mapping[str, Any], *, role: str
) -> ParityLedgerEntry:
    """Return *existing* when the stated inputs equal the stored ones; otherwise refuse
    ``CLEANROOM_OPEN_CONFLICT`` naming the fields that differ."""
    stored = _payload(existing)
    differ = sorted(
        name
        for name, value in stated.items()
        if (name != "worktree" or role == "implementer") and stored.get(name) != value
    )
    if differ:
        raise CleanroomSessionError(
            "CLEANROOM_OPEN_CONFLICT",
            "this session is already open for the record, role and segment with different "
            f"inputs; fields that differ: {', '.join(differ)}",
        )
    return existing


def _check_segment_order(
    entries: Sequence[ParityLedgerEntry], *, role: str, key: str, segment: int
) -> None:
    if segment == 0:
        return
    prior = segment - 1
    if _find_open_in(entries, role=role, key=key, segment=prior) is None or not _is_sealed(
        entries, role, key, prior
    ):
        raise CleanroomSessionError(
            "segment_out_of_order",
            f"segment {segment} of this session cannot open before segment {prior} is sealed",
        )


# --------------------------------------------------------------------------- open


def open_session(
    store: ParityStore,
    *,
    record_id: str,
    role: str,
    surface: str,
    pair: SessionPair,
    agent_id: str = "",
    model: str = "",
    opened_by: JudgementActor,
    segment: int = 0,
    worktree: Path | None = None,
    prompt_sha256: str = "",
    prompt_author: JudgementActor | None = None,
    deny_policy_sha256: str = "",
    spec_sha256: str = "",
    upstreams: Sequence[str] = (),
    caller_session_id: str = "",
) -> ParityLedgerEntry:
    """Append an ``open`` entry and return it; an identical ``open`` returns the existing entry.

    Identity of an ``open``: (``record_id``, ``role``, ``session_key``, ``segment``). The same identity
    with different stated inputs is refused ``CLEANROOM_OPEN_CONFLICT``. Every refusal
    raises :class:`CleanroomSessionError` before anything is written.
    """
    # --- input validation (every gate stage)
    if role not in ROLES:
        raise CleanroomSessionError("invalid_input", f"role must be one of {ROLES}, got {role!r}")
    if not isinstance(surface, str) or not surface.strip():
        raise CleanroomSessionError("invalid_input", "surface must be a non-empty string")
    if not pair.session_id and not pair.dispatch_id:
        raise CleanroomSessionError(
            "invalid_input", "a session needs a session_id or a dispatch_id"
        )
    if isinstance(segment, bool) or not isinstance(segment, int) or segment < 0:
        raise CleanroomSessionError(
            "invalid_input", f"segment must be an integer >= 0, got {segment!r}"
        )
    opened_by_entry = _actor_entry(opened_by, "opened_by")
    prompt_author_entry = _actor_entry(prompt_author, "prompt_author") if prompt_author else None
    if role == "implementer" and prompt_author_entry is None:
        raise CleanroomSessionError(
            "prompt_author_missing", "an implementer open requires prompt_author"
        )

    # --- structural: an implementer session does not register itself
    if (
        role == "implementer"
        and not pair.dispatch_id
        and caller_session_id
        and caller_session_id == pair.session_id
    ):
        raise CleanroomSessionError(
            "CLEANROOM_SELF_REGISTRATION",
            "an implementer session cannot run open for itself: its dispatcher or a person must",
        )
    if _marked_worktree_cwd():
        raise CleanroomSessionError(
            "CLEANROOM_SELF_REGISTRATION", "open was run from inside a marked implementer worktree"
        )

    key = session_key(surface, pair)
    stated: dict[str, Any] = {
        "prompt_sha256": prompt_sha256,
        "worktree": str((Path(worktree) if worktree is not None else Path.cwd()).resolve()),
        "opened_by": opened_by_entry,
        "prompt_author": prompt_author_entry,
        "agent_id": agent_id,
        "model": model,
        "deny_policy_sha256": deny_policy_sha256,
        "spec_sha256": spec_sha256,
        "upstreams": sorted({u.strip() for u in upstreams if u and u.strip()}),
    }
    existing = find_open(store, record_id=record_id, role=role, key=key, segment=segment)
    if existing is not None:
        return _check_same_inputs(existing, stated, role=role)

    declaration, declaration_sha256, pair_key = current_declaration(store, record_id)

    payload: dict[str, Any] = {
        "event": "open",
        "session_key": key,
        "role": role,
        "segment": segment,
        "surface": surface,
        "session_id": pair.session_id,
        "dispatch_id": pair.dispatch_id,
        "opened_by": opened_by_entry,
        "prompt_author": prompt_author_entry,
        "agent_id": agent_id,
        "model": model,
        "prompt_sha256": prompt_sha256,
        "deny_policy_sha256": deny_policy_sha256,
        "spec_sha256": spec_sha256,
        "upstreams": sorted({u.strip() for u in upstreams if u and u.strip()}),
        "upstream_identities": [],
    }

    snapshot: bytes | None = None
    if role == "implementer":
        paths = implementation_paths(declaration)
        if not paths:
            raise CleanroomSessionError(
                "record_has_no_impl_paths",
                f"record {record_id!r} declares no [implementation] paths",
            )
        wt = Path(worktree) if worktree is not None else Path.cwd()
        try:
            toplevel = cg.worktree_toplevel(wt)
            if wt.resolve() != toplevel:
                raise CleanroomSessionError(
                    "worktree_nested",
                    f"worktree {wt} is a subdirectory of enclosing repository {toplevel}; "
                    "pass an isolated worktree root",
                )
            head = cg.head_commit(wt)
            dirty = cg.dirty_paths(wt, paths)
            if dirty:
                raise CleanroomSessionError(
                    "worktree_dirty",
                    f"worktree {wt} has uncommitted changes under the declared paths: {', '.join(dirty)}",
                )
            tree = cg.impl_tree_sha256(wt, head, paths)
            snapshot = cg.refs_snapshot(wt)
        except cg.CleanroomGitError as exc:
            raise CleanroomSessionError(*_git_failure(wt, exc)) from exc
        payload.update(
            worktree=str(wt.resolve()),
            worktree_head=head,
            paths=list(paths),
            impl_tree_sha256=tree,
            refs_snapshot_sha256=hashlib.sha256(snapshot).hexdigest(),
        )
    elif role in _UPSTREAM_ROLES:
        identities = sorted(set(payload["upstreams"]) | set(_module_upstreams(declaration)))
        if not identities:
            raise CleanroomSessionError(
                "record_has_no_modules",
                f"record {record_id!r} has no module upstream and none was given",
            )
        payload["upstream_identities"] = identities

    # Checked once before the lock so a refusal never touches the ledger directory, and again under it.
    prior = session_entries(store, record_id)
    _check_segment_order(prior, role=role, key=key, segment=segment)
    _check_role_disjointness(prior, role=role, pair=pair)

    def _dedupe(entries: list[ParityLedgerEntry]) -> tuple[bool, str]:
        mine = [e for e in entries if e.kind == KIND_CLEANROOM_SESSION and e.record_id == record_id]
        return _find_open_in(mine, role=role, key=key, segment=segment) is not None, ""

    with ledger_lock(store.root):
        mine = session_entries(store, record_id)
        existing = _find_open_in(mine, role=role, key=key, segment=segment)
        if existing is not None:
            return _check_same_inputs(existing, stated, role=role)
        _check_segment_order(mine, role=role, key=key, segment=segment)
        _check_role_disjointness(mine, role=role, pair=pair)
        if snapshot is not None:
            stored = store.put_bytes(snapshot)
            if stored != payload["refs_snapshot_sha256"]:
                raise CleanroomSessionError(
                    "refs_snapshot_unstored", "refs snapshot hash changed on write"
                )
        # not part of ``stated``: a repeated identical open must stay identical
        from bathos.parity.cleanroom_policy import deny_log_position

        payload["deny_log_position"] = deny_log_position(store)
        entry = append_entry(
            store,
            kind=KIND_CLEANROOM_SESSION,
            record_id=record_id,
            declaration_sha256=declaration_sha256,
            pair_key=pair_key,
            payload=payload,
            dedupe_check=_dedupe,
        )
    if entry is None:  # another writer appended the same open first
        found = find_open(store, record_id=record_id, role=role, key=key, segment=segment)
        assert found is not None
        return _check_same_inputs(found, stated, role=role)
    _record_exposure_at_open(
        store,
        record_id=record_id,
        role=role,
        pair=pair,
        upstream_identities=payload["upstream_identities"],
    )
    return entry


# --------------------------------------------------------------------------- seal


def _first_seal(
    entries: Sequence[ParityLedgerEntry], role: str, key: str, segment: int
) -> dict[str, Any] | None:
    """Payload of the segment's first ``seal`` entry: the one every reader but the repeat-seal rule uses."""
    for _e, p in _seals(entries):
        if _segment_id(p) == (role, key, segment) and not p.get("evidence_only"):
            return p
    return None


def seal_session(
    store: ParityStore,
    *,
    record_id: str,
    role: str,
    key: str,
    segment: int,
    transcript: Path,
    dispatch_records: Path | None = None,
    caller_session_id: str = "",
) -> ParityLedgerEntry | None:
    """Append a ``seal`` entry for the ``open`` named by (record, role, key, segment).

    The first seal of a segment stores the git values of an implementer (``tip``, ``paths``,
    ``impl_tree_sha256``, ``commits``) and ``collector_evidence`` for every role. A repeat seal with the
    same ``transcript_sha256`` writes an ``evidence_only`` entry only when the stored evidence is not
    complete and the freshly read evidence is; otherwise it returns ``None`` and writes nothing. A
    different ``transcript_sha256`` is ``CLEANROOM_SEAL_CONFLICT``. Every refusal is raised before the
    first write; the writes are the implementer transcript blob and one ``append_entry``.
    """
    if role not in ROLES:
        raise CleanroomSessionError("invalid_input", f"role must be one of {ROLES}, got {role!r}")
    if isinstance(segment, bool) or not isinstance(segment, int) or segment < 0:
        raise CleanroomSessionError(
            "invalid_input", f"segment must be an integer >= 0, got {segment!r}"
        )

    entries = session_entries(store, record_id)
    open_entry = _find_open_in(entries, role=role, key=key, segment=segment)
    if open_entry is None:
        raise CleanroomSessionError(
            "open_not_found",
            f"no open entry for record {record_id!r}, role {role!r}, key {key!r}, segment {segment}",
        )
    open_payload = _payload(open_entry)
    pair = SessionPair(
        str(open_payload.get("session_id", "")), str(open_payload.get("dispatch_id", ""))
    )

    if (
        role == "implementer"
        and not pair.dispatch_id
        and caller_session_id
        and caller_session_id == pair.session_id
    ):
        raise CleanroomSessionError(
            "CLEANROOM_SELF_REGISTRATION",
            "an implementer session cannot run seal for itself: its dispatcher or a person must",
        )
    if _marked_worktree_cwd():
        raise CleanroomSessionError(
            "CLEANROOM_SELF_REGISTRATION", "seal was run from inside a marked implementer worktree"
        )

    transcript = Path(transcript)
    wt = Path(open_payload["worktree"]) if role == "implementer" else Path.cwd()
    # Dispatch records: the hooks write them in the primary checkout of the project the command runs
    # from, which may be another repository than the implementer's worktree.
    records = resolve_dispatch_records(
        dispatch_records, worktree=wt, cwd=Path.cwd(), dispatch_id=pair.dispatch_id
    )
    transcript_bytes: bytes | None = None
    try:
        # One read of the transcript: the digest, the scan facts and (for an implementer, whose
        # transcript is copied into the store) the stored bytes all come from the same bytes.
        if role == "implementer":
            transcript_bytes = transcript.read_bytes()
            transcript_sha, evidence = read_collector_evidence_from_bytes(
                pair, data=transcript_bytes, label=transcript, dispatch_records=records
            )
        else:
            transcript_sha, evidence = read_collector_evidence_hashed(
                pair, transcript=transcript, dispatch_records=records
            )
    except (ValueError, OSError) as exc:
        raise CleanroomSessionError(
            "transcript_invalid", f"transcript {transcript}: {exc}"
        ) from exc

    first = _first_seal(entries, role, key, segment)
    if first is not None and first.get("transcript_sha256") != transcript_sha:
        raise CleanroomSessionError(
            "CLEANROOM_SEAL_CONFLICT",
            f"segment {segment} of this session was sealed with transcript {first.get('transcript_sha256')}; "
            f"this transcript is {transcript_sha}",
        )

    payload: dict[str, Any] = {
        "event": "seal",
        "session_key": key,
        "role": role,
        "segment": segment,
        "surface": open_payload.get("surface", ""),
        "session_id": pair.session_id,
        "dispatch_id": pair.dispatch_id,
        "transcript_sha256": transcript_sha,
        "collector_evidence": evidence,
    }

    if first is not None:  # repeat seal: no git values
        transcript_bytes = None  # the first seal already stored the transcript
        stored = _latest_evidence(entries, role, key, segment)
        if stored is not None and is_complete(open_payload, stored):
            return None
        if not is_complete(open_payload, evidence):
            return None
        payload["evidence_only"] = True
    elif role == "implementer":
        declaration, _sha, _pk = current_declaration(store, record_id)
        paths = implementation_paths(declaration)
        if not paths:
            raise CleanroomSessionError(
                "record_has_no_impl_paths",
                f"record {record_id!r} declares no [implementation] paths",
            )
        try:
            tip = cg.head_commit(wt)
            absent = cg.missing_paths(wt, tip, paths)
            if absent:
                raise CleanroomSessionError(
                    "impl_path_missing",
                    f"declared paths with no entry at tip {tip}: {', '.join(absent)}",
                )
            dirty = cg.dirty_paths(wt, paths)
            if dirty:
                raise CleanroomSessionError(
                    "worktree_dirty",
                    f"worktree {wt} has uncommitted changes under the declared paths: {', '.join(dirty)}",
                )
            tree = cg.impl_tree_sha256(wt, tip, paths)
            snap_sha = str(open_payload.get("refs_snapshot_sha256", ""))
            try:
                snapshot = store.get_bytes(snap_sha)
            except (OSError, ValueError) as exc:
                raise CleanroomSessionError(
                    "refs_snapshot_missing", f"refs snapshot {snap_sha!r} is unreadable: {exc}"
                ) from exc
            commits, pruned = cg.commits_since_detail(wt, snapshot)
        except cg.CleanroomGitError as exc:
            raise CleanroomSessionError(*_git_failure(wt, exc)) from exc
        payload.update(
            snapshot_shas_pruned=pruned,
            retention="copied",
            tip=tip,
            paths=list(paths),
            impl_tree_sha256=tree,
            commits=list(commits),
        )
    else:
        payload["retention"] = "referenced"

    _decl, declaration_sha256, pair_key = current_declaration(store, record_id)
    prepared = "repeat" if first is not None else "first"
    entry: ParityLedgerEntry | None = None
    retry = False
    with ledger_lock(store.root):
        mine = session_entries(store, record_id)
        now = "repeat" if _first_seal(mine, role, key, segment) is not None else "first"
        if now != prepared:
            retry = True
        else:
            if transcript_bytes is not None and store.put_bytes(transcript_bytes) != transcript_sha:
                raise CleanroomSessionError(
                    "transcript_invalid", "transcript hash changed on write"
                )
            if not payload.get("evidence_only"):
                from bathos.parity.cleanroom_policy import deny_log_position

                payload["deny_log_position"] = deny_log_position(store)
            entry = append_entry(
                store,
                kind=KIND_CLEANROOM_SESSION,
                record_id=record_id,
                declaration_sha256=declaration_sha256,
                pair_key=pair_key,
                payload=payload,
            )
    if retry:  # another writer sealed the segment between our read and the lock; decide again
        return seal_session(
            store,
            record_id=record_id,
            role=role,
            key=key,
            segment=segment,
            transcript=transcript,
            dispatch_records=dispatch_records,
            caller_session_id=caller_session_id,
        )
    return entry


def implementer_chain_findings(entries: Sequence[ParityLedgerEntry]) -> tuple[str, ...]:
    """Chain rule over the implementer ``open`` and ``seal`` entries, ordered by ledger id.

    ``unsessioned_change``: an ``open`` whose ``impl_tree_sha256`` differs from the nearest preceding
    ``seal``'s. ``overlapping_segments``: an ``open`` whose nearest preceding event is another ``open``.
    ``segment_unsealed``: an implementer ``open`` with no ``seal``. Seals read are first seals; an
    ``evidence_only`` entry carries no git values and is skipped. Returns a sorted subset.

    The caller passes the entries of one record: the chain is per record, and this function does not
    filter by record. Entries spanning more than one ``record_id`` raise ``ValueError``.
    """
    record_ids = {e.record_id for e in entries if e.kind == KIND_CLEANROOM_SESSION}
    if len(record_ids) > 1:
        raise ValueError(
            f"implementer_chain_findings takes one record's entries, got {sorted(record_ids)}"
        )
    events: list[tuple[str, dict[str, Any]]] = []
    for e in sorted(entries, key=lambda x: x.entry_id):
        if e.kind != KIND_CLEANROOM_SESSION:
            continue
        p = _payload(e)
        if p.get("role") != "implementer" or p.get("event") not in ("open", "seal"):
            continue
        if p["event"] == "seal" and p.get("evidence_only"):
            continue
        events.append((p["event"], p))

    findings: set[str] = set()
    sealed = {_segment_id(p) for ev, p in events if ev == "seal"}
    prev: str | None = None
    last_seal_tree: str | None = None
    for ev, p in events:
        if ev == "open":
            if prev == "open":
                findings.add("overlapping_segments")
            if last_seal_tree is not None and p.get("impl_tree_sha256") != last_seal_tree:
                findings.add("unsessioned_change")
            if _segment_id(p) not in sealed:
                findings.add("segment_unsealed")
        else:
            last_seal_tree = p.get("impl_tree_sha256")
        prev = ev
    return tuple(sorted(findings))


__all__ = [
    "ROLES",
    "CleanroomSessionError",
    "KeyStatus",
    "current_declaration",
    "find_open",
    "implementer_chain_findings",
    "key_status",
    "open_session",
    "same_lineage",
    "seal_session",
    "session_counts",
    "session_entries",
    "session_key",
]
