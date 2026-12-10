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
import json
import logging
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    session_ids: set[Any] = None  # type: ignore[assignment]
    has_top_agent_id: bool = False
    has_sidechain_true: bool = False
    versions: set[str] = None  # type: ignore[assignment]
    agent_ids: set[Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.session_ids = set()
        self.versions = set()
        self.agent_ids = set()


def _scan_transcript(transcript: Path) -> _TranscriptFacts:
    """Stream *transcript* line by line; never hold it whole.

    Raises ``ValueError`` for a file with no record, a line that is not JSON, or a line that is not a
    JSON object (a truncated last line is one such line).
    """
    facts = _TranscriptFacts()
    with open(transcript, "rb") as fh:
        for lineno, raw in enumerate(fh, start=1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f"{transcript}: line {lineno} is not valid JSON ({exc})") from exc
            if not isinstance(rec, dict):
                raise ValueError(f"{transcript}: line {lineno} is not a JSON object")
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
    if facts.n_records == 0:
        raise ValueError(f"{transcript}: transcript holds no record")
    return facts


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
    :data:`VERIFIED_TRANSCRIPT_VERSIONS`; changes no state."""
    versions = evidence.get("transcript_versions") or ()
    if any(v not in VERIFIED_TRANSCRIPT_VERSIONS for v in versions):
        return ("collector_version_unverified",)
    return ()


# --------------------------------------------------------------------------- dispatch records


def resolve_dispatch_records(explicit: Path | None, *, worktree: Path) -> Path | None:
    """Locate the praxia dispatch records. Explicit argument, else env ``BTH_PRAXIA_DISPATCH_RECORDS``
    (empty or ``none`` disables), else ``<primary checkout>/.praxia/dispatches.jsonl`` where the primary
    checkout is the parent of ``git rev-parse --git-common-dir`` (A28). ``None`` when disabled or the
    file is absent."""
    if explicit is not None:
        path = Path(explicit)
    else:
        env = os.environ.get(DISPATCH_RECORDS_ENV)
        if env is not None:
            if env.strip() == "" or env.strip().lower() == "none":
                return None
            path = Path(env)
        else:
            try:
                out = subprocess.run(
                    ["git", "rev-parse", "--git-common-dir"],
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("cannot locate the primary checkout from %s: %s", worktree, exc)
                return None
            if not out:
                return None
            common = Path(out)
            if not common.is_absolute():
                common = Path(worktree) / common
            path = common.resolve().parent / ".praxia" / "dispatches.jsonl"
    return path if path.is_file() else None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_dispatch_lines(
    records: Path, dispatch_id: str
) -> tuple[list[tuple[dict, bytes]], list[tuple[dict, bytes]]]:
    """(mints, joins) for *dispatch_id*, one pass over the file; malformed lines and lines whose
    ``kind`` is neither ``mint`` nor ``join`` are ignored. Each item is (record, raw line bytes
    without the newline)."""
    mints: list[tuple[dict, bytes]] = []
    joins: list[tuple[dict, bytes]] = []
    with open(records, "rb") as fh:
        for raw in fh:
            line = raw.rstrip(b"\r\n")
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("dispatch_id") != dispatch_id:
                continue
            kind = rec.get("kind")
            if kind == "mint":
                mints.append((rec, line))
            elif kind == "join":
                joins.append((rec, line))
    return mints, joins


def _read_meta(
    records: Path, join_rec: Mapping[str, Any]
) -> tuple[int | None, bool | None, str | None]:
    """(spawn_depth, parent_agent_id_present, meta_sha256); the first two are None when the meta file
    cannot be read or parsed, or lacks an integer ``spawnDepth``."""
    meta_path = join_rec.get("meta_path")
    if not isinstance(meta_path, str) or not meta_path:
        return None, None, None
    p = Path(meta_path)
    if not p.is_absolute():
        p = records.parent / p
    try:
        data = p.read_bytes()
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
    facts = _scan_transcript(transcript)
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
    if dispatch_records is not None:
        try:
            mints, joins = _read_dispatch_lines(Path(dispatch_records), pair.dispatch_id)
            mint_count, join_count = len(mints), len(joins)
        except OSError as exc:
            logger.warning("dispatch records %s unreadable: %s", dispatch_records, exc)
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
        depth, parent_present, meta_sha = _read_meta(Path(dispatch_records), join_rec)  # type: ignore[arg-type]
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
