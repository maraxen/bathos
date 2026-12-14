"""The ``cleanroom_session_open`` and ``cleanroom_session_seal`` MCP tool bodies (spec 261209, CR-1).

``bathos.mcp`` registers the tools and delegates here. The ``*_payload`` functions hold the logic
shared with ``bth cleanroom session``: they return the success payload or raise. The tool bodies turn
a raise into the MCP envelope ``{"error", "error_code"}``, with codes from
:data:`bathos.errors.EXCEPTION_TO_CODE`.

Limit on file arguments (``prompt_file``, ``transcript``, ``dispatch_records``, ``worktree``): they are
paths on the server, chosen by the caller, so the tools are for trusted callers only.

``opened_by``: a person (``opened_by_person``), else the session in ``caller_session_id``, else the
server process's ``CLAUDE_CODE_SESSION_ID``. With none of them the call is refused.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode, ParityStoreError
from bathos.parity.cleanroom_evidence import SessionPair
from bathos.parity.cleanroom_git import CleanroomGitError
from bathos.parity.cleanroom_session import (
    CleanroomSessionError,
    open_session,
    seal_session,
    session_key,
)
from bathos.parity.judgement import JudgementActor
from bathos.parity.ledger import ParityLedgerError
from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
)

SESSION_ENV = "CLAUDE_CODE_SESSION_ID"

#: Every failure a session command or tool can meet.
SESSION_ERRORS = (
    CleanroomSessionError,
    CleanroomGitError,
    ParityLedgerError,
    ParityStoreError,
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    OSError,
    ValueError,
)


def caller_session(explicit: str = "") -> str:
    """The calling session's id: *explicit*, else the environment."""
    return explicit or os.environ.get(SESSION_ENV, "")


def _file_sha256(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise CleanroomSessionError(
            "invalid_input", f"cannot read prompt file {path}: {exc}"
        ) from exc


def _opened_by(person: str, caller: str) -> JudgementActor:
    if person:
        return JudgementActor(kind="person", name=person)
    if caller:
        return JudgementActor(kind="agent", name="session", session_id=caller)
    raise CleanroomSessionError(
        "invalid_input",
        f"opened_by is unknown: pass --opened-by-person NAME, or run inside a session with {SESSION_ENV} set",
    )


def _prompt_author(person: str, session: str, dispatch: str) -> JudgementActor | None:
    """The prompt author as an actor: a person, or the session (and dispatch) that wrote the prompt.

    Exactly one form may be given. Neither gives ``None`` (``open_session`` refuses that for an
    implementer).
    """
    if person and (session or dispatch):
        raise CleanroomSessionError(
            "invalid_input",
            "prompt author: give a person (--prompt-author) or a session "
            "(--prompt-author-session), not both",
        )
    if dispatch and not session:
        raise CleanroomSessionError(
            "invalid_input", "--prompt-author-dispatch needs --prompt-author-session"
        )
    if person:
        return JudgementActor(kind="person", name=person)
    if session:
        return JudgementActor(
            kind="agent", name="session", session_id=session, dispatch_id=dispatch
        )
    return None


def open_payload(
    *,
    record: str,
    role: str,
    surface: str = "claude_code",
    session_id: str = "",
    dispatch_id: str = "",
    agent_id: str = "",
    model: str = "",
    segment: int = 0,
    worktree: str = "",
    prompt_file: str = "",
    prompt_author: str = "",
    prompt_author_session: str = "",
    prompt_author_dispatch: str = "",
    deny_policy_sha256: str = "",
    spec_sha256: str = "",
    upstream: Sequence[str] = (),
    opened_by_person: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Run ``open`` and return ``{"ok", "event", "session_key", "record_id", "role", "segment"}``.

    ``prompt_author`` is a person's name; ``prompt_author_session`` (with an optional
    ``prompt_author_dispatch``) names the session that wrote the prompt. Give one form, not both.
    """
    caller = caller_session(caller_session_id)
    opened_by = _opened_by(opened_by_person, caller)
    author = _prompt_author(prompt_author, prompt_author_session, prompt_author_dispatch)
    prompt_sha = _file_sha256(prompt_file) if prompt_file else ""
    store, _res = require_parity_store(explicit=parity_store or None)
    pair = SessionPair(session_id, dispatch_id)
    open_session(
        store,
        record_id=record,
        role=role,
        surface=surface,
        pair=pair,
        agent_id=agent_id,
        model=model,
        opened_by=opened_by,
        segment=segment,
        worktree=Path(worktree) if worktree else None,
        prompt_sha256=prompt_sha,
        prompt_author=author,
        deny_policy_sha256=deny_policy_sha256,
        spec_sha256=spec_sha256,
        upstreams=tuple(upstream),
        caller_session_id=caller,
    )
    return {
        "ok": True,
        "event": "open",
        "session_key": session_key(surface, pair),
        "record_id": record,
        "role": role,
        "segment": segment,
    }


def seal_payload(
    *,
    key: str,
    record: str,
    role: str,
    segment: int,
    transcript: str,
    dispatch_records: str = "",
    caller_session_id: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Run ``seal``. ``written`` is false for a repeat seal that adds nothing."""
    store, _res = require_parity_store(explicit=parity_store or None)
    entry = seal_session(
        store,
        record_id=record,
        role=role,
        key=key,
        segment=segment,
        transcript=Path(transcript),
        dispatch_records=Path(dispatch_records) if dispatch_records else None,
        caller_session_id=caller_session(caller_session_id),
    )
    return {
        "ok": True,
        "event": "seal",
        "written": entry is not None,
        "session_key": key,
        "record_id": record,
        "role": role,
        "segment": segment,
    }


def error_envelope(exc: Exception) -> dict[str, Any]:
    """``{"error", "error_code"}``, plus ``refusal_code`` for a session refusal.

    ``error_code`` is the registry's code for the exception class (``invalid_param`` for every
    ``CleanroomSessionError``); ``refusal_code`` is the refusal's own code, such as
    ``CLEANROOM_ACTOR_CONFLICT``, so a caller can branch on it.
    """
    code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
    envelope: dict[str, Any] = {"error": str(exc), "error_code": code.value}
    if isinstance(exc, CleanroomSessionError):
        envelope["refusal_code"] = exc.code
    return envelope


def cleanroom_session_open(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_open``: the ``open`` payload or the error envelope."""
    try:
        return open_payload(**kwargs)
    except SESSION_ERRORS as exc:
        return error_envelope(exc)


def cleanroom_session_seal(**kwargs: Any) -> dict[str, Any]:
    """Tool body for ``cleanroom_session_seal``: the ``seal`` payload or the error envelope."""
    try:
        return seal_payload(**kwargs)
    except SESSION_ERRORS as exc:
        return error_envelope(exc)
