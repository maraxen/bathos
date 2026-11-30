"""The ``judgement_record`` MCP tool body (spec 261123 §10.2, WP14).

``bathos.mcp`` registers the tool and delegates here. Errors come back as the MCP envelope
``{"error", "error_code"}``, with codes from :data:`bathos.errors.EXCEPTION_TO_CODE`.

Limit on ``transcript_path``: it is a path on the server, chosen by the caller. The server opens it
to hash it, and only if it is a regular file; the file's content is streamed through a hash and is
never stored, copied or returned. Nothing is recorded when the hash fails. The caller can name any
regular file the server process can read, so the tool is for trusted callers only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bathos.errors import EXCEPTION_TO_CODE, BathosErrorCode
from bathos.parity.judgement import JudgementError, append_judgement, with_transcript
from bathos.parity.ledger import ParityLedgerError
from bathos.parity.store import (
    ParityStoreConfigError,
    ParityStoreUnavailableError,
    require_parity_store,
)


def record_judgement(
    judgement: Mapping[str, Any],
    *,
    transcript_path: str = "",
    parity_store: str = "",
) -> dict[str, Any]:
    """Validate and durably record one judgement. Returns ``{"id", "step"}`` or the error envelope."""
    try:
        data = with_transcript(judgement, transcript_path) if transcript_path else dict(judgement)
        store, _res = require_parity_store(explicit=parity_store or None)
        rec = append_judgement(store.root, data)
    except (
        JudgementError,
        ParityLedgerError,
        ParityStoreConfigError,
        ParityStoreUnavailableError,
        OSError,
        ValueError,
    ) as exc:
        code = EXCEPTION_TO_CODE.get(type(exc).__name__, BathosErrorCode.INVALID_PARAM)
        return {"error": str(exc), "error_code": code.value}
    return {"id": rec.id, "step": rec.step, "recorded": True}
