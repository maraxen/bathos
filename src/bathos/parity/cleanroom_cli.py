"""``bth cleanroom session open`` and ``bth cleanroom session seal <key>`` (spec 261209, CR-1).

Thin layer over :mod:`bathos.parity.cleanroom_session`; the shared logic is in
:mod:`bathos.parity.cleanroom_mcp`, so the MCP tools return the same payload. A refusal exits 1 with
its code in the message (``CODE: detail``). ``seal`` that writes nothing (a repeat seal) exits 0 and
says so.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Annotated, Any

import cyclopts

from bathos.parity.cleanroom_mcp import (
    SESSION_ENV,
    SESSION_ERRORS,
    error_envelope,
    open_payload,
    seal_payload,
)

cleanroom_app = cyclopts.App(
    name="cleanroom",
    help="Clean-room evidence: session records (spec 261209).",
)
session_app = cyclopts.App(name="session", help="Open and seal clean-room sessions (CR-1).")
cleanroom_app.command(session_app)


def _fail(exc: Exception, *, json_out: bool) -> None:
    if json_out:
        print(json.dumps({"ok": False, **error_envelope(exc)}, sort_keys=True))
    else:
        print(f"Error: {exc}", file=sys.stderr)
    raise SystemExit(1) from None


def _warn_unguarded(role: str) -> None:
    """The self-registration guard reads the caller from the environment; say so when it cannot fire."""
    if role == "implementer" and not os.environ.get(SESSION_ENV):
        print(
            f"warning: {SESSION_ENV} is not set, so the check that an implementer session does not "
            "register or seal itself cannot run",
            file=sys.stderr,
        )


def _emit(payload: dict[str, Any], *, json_out: bool, text: str) -> None:
    print(json.dumps(payload, sort_keys=True) if json_out else text)


@session_app.command(name="open")
def session_open_cmd(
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
    upstream: Annotated[list[str] | None, cyclopts.Parameter(name="--upstream")] = None,
    opened_by_person: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Open a clean-room session on a record and print its session_key.

    Without --opened-by-person, opened_by is the session in CLAUDE_CODE_SESSION_ID. Derived git
    values are computed here, never passed. --prompt-file is hashed (sha256 of its bytes).
    The prompt author is a person (--prompt-author) or the session that wrote the prompt
    (--prompt-author-session, with --prompt-author-dispatch when it is a dispatch); give one.
    """
    _warn_unguarded(
        role
    )  # the guard reads the caller from the environment even with a person given
    try:
        payload = open_payload(
            record=record,
            role=role,
            surface=surface,
            session_id=session_id,
            dispatch_id=dispatch_id,
            agent_id=agent_id,
            model=model,
            segment=segment,
            worktree=worktree,
            prompt_file=prompt_file,
            prompt_author=prompt_author,
            prompt_author_session=prompt_author_session,
            prompt_author_dispatch=prompt_author_dispatch,
            deny_policy_sha256=deny_policy_sha256,
            spec_sha256=spec_sha256,
            upstream=tuple(upstream or ()),
            opened_by_person=opened_by_person,
            parity_store=parity_store,
        )
    except SESSION_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    _emit(payload, json_out=json_out, text=payload["session_key"])


@session_app.command(name="seal")
def session_seal_cmd(
    key: str,
    *,
    record: str,
    role: str,
    segment: int,
    transcript: str,
    dispatch_records: str = "",
    parity_store: str = "",
    json_out: Annotated[bool, cyclopts.Parameter(name="--json")] = False,
) -> None:
    """Seal the segment of the open named by (record, role, key, segment).

    A repeat seal that adds nothing writes nothing, says so, and exits 0.
    """
    _warn_unguarded(role)
    try:
        payload = seal_payload(
            key=key,
            record=record,
            role=role,
            segment=segment,
            transcript=transcript,
            dispatch_records=dispatch_records,
            parity_store=parity_store,
        )
    except SESSION_ERRORS as exc:
        _fail(exc, json_out=json_out)
        return
    text = (
        f"sealed {key}"
        if payload["written"]
        else f"nothing written: {key} already sealed with this transcript"
    )
    _emit(payload, json_out=json_out, text=text)
