"""Collector evidence, ``bound`` and lineage for clean-room sessions (spec 261209, CR-1, AC-1.6).

Pure logic: no ledger access and no git writes. ``resolve_dispatch_records`` may run
``git rev-parse --git-common-dir``.

What this proves. ``bound`` is corroboration, not proof: praxia's dispatch records and the transcripts
are forgeable outside the sandbox (A14). A session is ``bound`` when the stored evidence agrees with
what the opener stated; a match on ``session_id`` alone, or on ``dispatch_id`` alone, is not enough.
Nothing here reads a live collector once evidence is stored: every predicate takes the ``open`` payload
and the stored ``collector_evidence`` mapping.

Record shapes follow the fixtures under ``tests/fixtures/cleanroom/`` (Claude Code 2.1.341).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, cast

from bathos.parity.cleanroom_calls import (
    BROKEN_LINE_ADVICE,
    broken_lines_text,
    read_transcript_line,
)
from bathos.parity.cleanroom_git import scrubbed_git_env

logger = logging.getLogger(__name__)

EVIDENCE_VERSION = 1
VERIFIED_TRANSCRIPT_VERSIONS = frozenset({"2.1.341"})
DISPATCH_RECORDS_ENV = "BTH_PRAXIA_DISPATCH_RECORDS"


@dataclass(frozen=True)
class SessionPair:
    """An actor: (``session_id``, ``dispatch_id``), ``dispatch_id`` empty for a top-level session."""

    session_id: str
    dispatch_id: str = ""


# --------------------------------------------------------------------------- transcript scan


@dataclass
class _TranscriptFacts:
    n_records: int = 0
    session_ids: set[Any] = field(default_factory=set)
    has_top_agent_id: bool = False
    has_sidechain_true: bool = False
    versions: set[str] = field(default_factory=set)
    agent_ids: set[Any] = field(default_factory=set)


def _scan_stream(fh: BinaryIO, label: object) -> tuple[str, _TranscriptFacts]:
    """Stream *fh* line by line, never holding it whole, and return ``(sha256, facts)`` of the same
    bytes: the digest covers every byte read, including blank lines.

    Raises ``ValueError`` for a stream with no record, a line that is not JSON, or a line that is not a
    JSON object (a truncated last line is one such line).
    """
    facts = _TranscriptFacts()
    digest = hashlib.sha256()
    broken: list[int] = []
    for lineno, raw in enumerate(fh, start=1):
        digest.update(raw)
        if not raw.strip():
            continue
        try:
            records, whole = read_transcript_line(raw.decode("utf-8"))
        except UnicodeDecodeError:
            records, whole = [], False
        if not whole:
            broken.append(lineno)
            continue
        for rec in records:
            facts.n_records += 1
            if "sessionId" in rec:
                sid = rec["sessionId"]
                facts.session_ids.add(sid if isinstance(sid, str) else repr(sid))
            if "agentId" in rec:
                facts.has_top_agent_id = True
                aid = rec["agentId"]
                facts.agent_ids.add(aid if isinstance(aid, str) else repr(aid))
            if rec.get("isSidechain") is True:
                facts.has_sidechain_true = True
            ver = rec.get("version")
            if ver is not None:
                facts.versions.add(ver if isinstance(ver, str) else repr(ver))
    if broken:
        raise ValueError(
            f"{label}: {broken_lines_text(broken)} not valid JSON. {BROKEN_LINE_ADVICE}"
        )
    if facts.n_records == 0:
        raise ValueError(f"{label}: transcript holds no record")
    return digest.hexdigest(), facts


def _scan_transcript(transcript: Path) -> _TranscriptFacts:
    with open(transcript, "rb") as fh:
        return _scan_stream(fh, transcript)[1]


def _root_seen(facts: _TranscriptFacts, session_id: str) -> bool:
    return (
        bool(facts.session_ids)
        and facts.session_ids == {session_id}
        and not facts.has_top_agent_id
        and not facts.has_sidechain_true
    )


def _agent_match(facts: _TranscriptFacts, join_agent_id: str) -> bool:
    return facts.has_top_agent_id and facts.agent_ids == {join_agent_id}


def root_check(transcript: Path, session_id: str) -> bool:
    """A27: true only if at least one record has a top-level ``sessionId``, every record that has one
    carries *session_id*, and no record has a top-level ``agentId`` or a top-level ``isSidechain`` of
    true. Keys nested inside a record do not count."""
    return _root_seen(_scan_transcript(transcript), session_id)


def transcript_versions(transcript: Path) -> tuple[str, ...]:
    """Sorted distinct top-level ``version`` values; records without one are skipped."""
    return tuple(sorted(_scan_transcript(transcript).versions))


def transcript_agent_match(transcript: Path, join_agent_id: str) -> bool:
    """True when at least one record has a top-level ``agentId`` and every such value equals
    *join_agent_id*."""
    return _agent_match(_scan_transcript(transcript), join_agent_id)


def version_findings(evidence: Mapping[str, Any]) -> tuple[str, ...]:
    """``("collector_version_unverified",)`` when a stored transcript version is outside
    :data:`VERIFIED_TRANSCRIPT_VERSIONS`, or when no version was seen at all (no version is not a
    verified version, and this finding is the root check's only guard); changes no state."""
    versions = evidence.get("transcript_versions") or ()
    if not versions or any(v not in VERIFIED_TRANSCRIPT_VERSIONS for v in versions):
        return ("collector_version_unverified",)
    return ()


def dispatch_findings(evidence: Mapping[str, Any]) -> tuple[str, ...]:
    """``("dispatch_records_truncated",)`` when the dispatch-records JSONL had a truncated or
    unparsable last non-empty line; changes no state."""
    if evidence.get("dispatch_last_line_truncated") is True:
        return ("dispatch_records_truncated",)
    return ()


def evidence_findings(evidence: Mapping[str, Any]) -> tuple[str, ...]:
    """All non-state-changing findings on *evidence* (transcript version + dispatch truncation)."""
    return version_findings(evidence) + dispatch_findings(evidence)


# --------------------------------------------------------------------------- dispatch records


def _primary_dispatch_path(directory: Path) -> Path | None:
    """``<primary checkout>/.praxia/dispatches.jsonl`` for the repository containing *directory*,
    where the primary checkout is the parent of ``git rev-parse --git-common-dir`` (A28)."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env=scrubbed_git_env(),
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("cannot locate the primary checkout from %s: %s", directory, exc)
        return None
    if not out:
        return None
    common = Path(out)
    if not common.is_absolute():
        common = Path(directory) / common
    return common.resolve().parent / ".praxia" / "dispatches.jsonl"


def _has_dispatch(records: Path, dispatch_id: str) -> bool:
    """True when *records* holds a ``mint`` or ``join`` line for *dispatch_id*; an unreadable file has none."""
    try:
        mints, joins = _read_dispatch_lines(records, dispatch_id)
    except OSError:
        return False
    return bool(mints or joins)


def resolve_dispatch_records(
    explicit: Path | None,
    *,
    worktree: Path,
    cwd: Path | None = None,
    dispatch_id: str = "",
) -> Path | None:
    """Locate the praxia dispatch records. Order: explicit argument; env ``BTH_PRAXIA_DISPATCH_RECORDS``
    (empty or ``none`` disables); the primary checkout of *cwd* (the hooks write there, and it may be
    another repository than the worktree); then the primary checkout of *worktree*. The primary
    checkout is the parent of ``git rev-parse --git-common-dir`` (A28). ``None`` when disabled or no
    file exists.

    Among those two default candidates, when *dispatch_id* is given the first file with a ``mint`` or
    ``join`` line for it wins; when none has one, the first existing file is returned (so the evidence
    records a count of zero). An explicit path and the environment variable are used as given."""
    if explicit is not None:
        path = Path(explicit)
        return path if path.is_file() else None
    env = os.environ.get(DISPATCH_RECORDS_ENV)
    if env is not None:
        if env.strip() == "" or env.strip().lower() == "none":
            return None
        path = Path(env)
        return path if path.is_file() else None
    candidates: list[Path] = []
    if cwd is not None:
        candidates.append(Path(cwd))
    if Path(worktree) not in candidates:
        candidates.append(Path(worktree))
    existing: list[Path] = []
    for directory in candidates:
        found = _primary_dispatch_path(directory)
        if found is not None and found.is_file() and found not in existing:
            existing.append(found)
    if dispatch_id:
        for found in existing:
            if _has_dispatch(found, dispatch_id):
                return found
    return existing[0] if existing else None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _scan_dispatch_lines(
    records: Path, dispatch_id: str
) -> tuple[list[tuple[dict, bytes]], list[tuple[dict, bytes]], bool]:
    """(mints, joins, last_line_truncated) for *dispatch_id* in one pass over *records*.

    Malformed intermediate lines and lines whose ``kind`` is neither ``mint`` nor ``join`` are
    ignored for matching, while a malformed/non-object final non-empty line sets
    ``last_line_truncated=True`` so truncated JSONL tails are surfaced as a finding (#4081).
    """
    mints: list[tuple[dict, bytes]] = []
    joins: list[tuple[dict, bytes]] = []
    last_line_truncated = False
    with open(records, "rb") as fh:
        for raw in fh:
            line = raw.rstrip(b"\r\n")
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                last_line_truncated = True
                continue
            if not isinstance(rec, dict):
                last_line_truncated = True
                continue
            last_line_truncated = False
            if rec.get("dispatch_id") != dispatch_id:
                continue
            kind = rec.get("kind")
            if kind == "mint":
                mints.append((rec, line))
            elif kind == "join":
                joins.append((rec, line))
    return mints, joins, last_line_truncated


def _read_dispatch_lines(
    records: Path, dispatch_id: str
) -> tuple[list[tuple[dict, bytes]], list[tuple[dict, bytes]]]:
    """(mints, joins) for *dispatch_id*, one pass over the file; malformed lines and lines whose
    ``kind`` is neither ``mint`` nor ``join`` are ignored. Each item is (record, raw line bytes
    without the newline)."""
    mints, joins, _truncated = _scan_dispatch_lines(records, dispatch_id)
    return mints, joins


def _read_meta(
    records: Path, join_rec: Mapping[str, Any]
) -> tuple[int | None, bool | None, str | None]:
    """(spawn_depth, parent_agent_id_present, meta_sha256); the first two are None when the meta file
    cannot be read or parsed, lacks an integer ``spawnDepth``, or escapes *records*' directory."""
    meta_path = join_rec.get("meta_path")
    if not isinstance(meta_path, str) or not meta_path.strip():
        return None, None, None
    try:
        base = Path(records).resolve().parent
        raw_p = Path(meta_path)
        cand = (raw_p if raw_p.is_absolute() else base / raw_p).resolve()
    except (OSError, ValueError):
        return None, None, None
    if not cand.is_relative_to(base) or cand == base:
        logger.warning(
            "Refusing meta_path outside dispatch records directory %s: %s",
            base,
            meta_path,
        )
        return None, None, None
    try:
        data = cand.read_bytes()
    except OSError:
        return None, None, None
    sha = _sha256(data)
    try:
        meta = json.loads(data)
    except ValueError:
        return None, None, sha
    if not isinstance(meta, dict):
        return None, None, sha
    depth = meta.get("spawnDepth")
    if not isinstance(depth, int) or isinstance(depth, bool):
        return None, None, sha
    return depth, meta.get("parentAgentId") not in (None, ""), sha


# --------------------------------------------------------------------------- evidence


def read_collector_evidence(
    pair: SessionPair, *, transcript: Path, dispatch_records: Path | None
) -> dict[str, Any]:
    """Build the ``collector_evidence`` object (CR-1). Raises ``ValueError`` for an empty or unparsable
    transcript. The transcript is streamed once."""
    return _evidence_from_facts(pair, _scan_transcript(transcript), dispatch_records)


def read_collector_evidence_hashed(
    pair: SessionPair, *, transcript: Path, dispatch_records: Path | None
) -> tuple[str, dict[str, Any]]:
    """``(transcript_sha256, collector_evidence)`` from one streaming pass: the digest and the scan
    facts come from the same bytes, so a transcript that grows meanwhile cannot split them."""
    with open(transcript, "rb") as fh:
        sha, facts = _scan_stream(fh, transcript)
    return sha, _evidence_from_facts(pair, facts, dispatch_records)


def read_collector_evidence_from_bytes(
    pair: SessionPair, *, data: bytes, label: object, dispatch_records: Path | None
) -> tuple[str, dict[str, Any]]:
    """:func:`read_collector_evidence_hashed` over bytes the caller already read, so one read of the
    transcript serves the digest, the scan and whatever else the caller does with the bytes."""
    sha, facts = _scan_stream(io.BytesIO(data), label)
    return sha, _evidence_from_facts(pair, facts, dispatch_records)


def _evidence_from_facts(
    pair: SessionPair, facts: _TranscriptFacts, dispatch_records: Path | None
) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "evidence_version": EVIDENCE_VERSION,
        "transcript_versions": sorted(facts.versions),
    }
    if not pair.dispatch_id:
        evidence["root_seen"] = _root_seen(facts, pair.session_id)
        return evidence

    mint_count: int | None = None
    join_count: int | None = None
    mints: list[tuple[dict, bytes]] = []
    joins: list[tuple[dict, bytes]] = []
    last_line_truncated = False
    if dispatch_records is not None:
        try:
            mints, joins, last_line_truncated = _scan_dispatch_lines(
                Path(dispatch_records), pair.dispatch_id
            )
            mint_count, join_count = len(mints), len(joins)
        except OSError as exc:
            logger.warning("dispatch records %s unreadable: %s", dispatch_records, exc)
    if last_line_truncated:
        evidence["dispatch_last_line_truncated"] = True
    evidence["mint_count"] = mint_count
    evidence["join_count"] = join_count
    evidence["transcript_agent_match"] = None
    if join_count == 1:
        join_agent = joins[0][0].get("agent_id")
        evidence["transcript_agent_match"] = isinstance(join_agent, str) and _agent_match(
            facts, join_agent
        )
    if mint_count == 1 and join_count == 1:
        mint_rec, mint_line = mints[0]
        join_rec, join_line = joins[0]
        depth, parent_present, meta_sha = _read_meta(Path(cast(Path, dispatch_records)), join_rec)
        evidence.update(
            mint_session_id=mint_rec.get("session_id"),
            mint_prompt_sha256=mint_rec.get("prompt_sha256"),
            join_agent_id=join_rec.get("agent_id"),
            spawn_depth=depth,
            parent_agent_id_present=parent_present,
            mint_sha256=_sha256(mint_line),
            join_sha256=_sha256(join_line),
            meta_sha256=meta_sha,
        )
    return evidence


# --------------------------------------------------------------------------- predicates


def _is_subagent(open_payload: Mapping[str, Any]) -> bool:
    return bool(open_payload.get("dispatch_id"))


def _opened_by_session_id(open_payload: Mapping[str, Any]) -> str | None:
    ob = open_payload.get("opened_by")
    if isinstance(ob, Mapping) and ob.get("kind") == "session":
        return ob.get("session_id")
    return None


def _ids_agree(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    if evidence.get("mint_session_id") != open_payload.get("session_id"):
        return False
    given_agent = open_payload.get("agent_id")
    if given_agent and given_agent != evidence.get("join_agent_id"):
        return False
    opener = _opened_by_session_id(open_payload)
    if opener is not None and evidence.get("mint_session_id") != opener:
        return False
    if open_payload.get("role") != "implementer":
        return True
    return evidence.get("mint_prompt_sha256") == open_payload.get("prompt_sha256")


def is_bound(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    """CR-1 ``bound``: the segment's evidence satisfies the clause for the session's kind."""
    if not _is_subagent(open_payload):
        return evidence.get("root_seen") is True
    if evidence.get("mint_count") != 1 or evidence.get("join_count") != 1:
        return False
    if evidence.get("transcript_agent_match") is not True:
        return False
    return _ids_agree(open_payload, evidence)


def is_complete(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    """Evidence is complete when it makes the session ``bound`` and, for a subagent, ``spawn_depth``
    and ``parent_agent_id_present`` are not null."""
    if not is_bound(open_payload, evidence):
        return False
    if _is_subagent(open_payload):
        return (
            evidence.get("spawn_depth") is not None
            and evidence.get("parent_agent_id_present") is not None
        )
    return True


def known_parent(
    open_payload: Mapping[str, Any], evidence: Mapping[str, Any]
) -> SessionPair | None:
    """A subagent's parent is (``session_id``, empty) when it is ``bound``, ``spawn_depth`` is 1 and
    ``parent_agent_id_present`` is false (A25). Every other case has none, and a top-level session
    has no parent."""
    if not _is_subagent(open_payload) or not is_bound(open_payload, evidence):
        return None
    if evidence.get("spawn_depth") == 1 and evidence.get("parent_agent_id_present") is False:
        return SessionPair(str(open_payload.get("session_id")), "")
    return None


def has_known_lineage(open_payload: Mapping[str, Any], evidence: Mapping[str, Any]) -> bool:
    """A ``bound`` top-level session, or a subagent with a known parent."""
    if _is_subagent(open_payload):
        return known_parent(open_payload, evidence) is not None
    return is_bound(open_payload, evidence)


def lineage_unknown_cause(
    open_payload: Mapping[str, Any], evidence: Mapping[str, Any] | None
) -> str:
    """Why lineage is unknown: ``unsealed``, ``records_unread``, ``records_count``, ``nested``,
    ``unreadable``, ``root_check``, ``ids_mismatch`` or ``agent_mismatch``. Empty string when the
    lineage is known."""
    if evidence is None:
        return "unsealed"
    if not _is_subagent(open_payload):
        return "" if is_bound(open_payload, evidence) else "root_check"
    mint_count, join_count = evidence.get("mint_count"), evidence.get("join_count")
    if mint_count is None or join_count is None:
        return "records_unread"
    if mint_count != 1 or join_count != 1:
        return "records_count"
    if not _ids_agree(open_payload, evidence):
        return "ids_mismatch"
    if evidence.get("transcript_agent_match") is not True:
        return "agent_mismatch"
    depth, parent_present = evidence.get("spawn_depth"), evidence.get("parent_agent_id_present")
    if depth is None or parent_present is None:
        return "unreadable"
    if depth != 1 or parent_present is not False:
        return "nested"
    return ""
