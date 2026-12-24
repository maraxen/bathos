"""Join the tool calls of the collected transcripts to the hook decisions in the deny log.

A call and a decision are the same when they carry the same ``tool_use_id``: the hook logs it and
the transcript gives it as the id of the ``tool_use`` block. The argument digest is a second check.
A log entry without an id (an older hook) is matched one to one by digest.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

SPAWN_TOOLS = frozenset({"Agent", "Task"})

_TAG = "<tool_use_error>"

#: Error texts that the harness writes when it rejects a call before any hook or tool runs, and
#: when the user refuses one. Each must start the result.
_NEVER_RAN = re.compile(
    "|".join(
        [
            re.escape(_TAG + text)
            for text in (
                "InputValidationError:",
                "File has not been read yet.",
                "File has been modified since read",
                "String to replace not found in file.",
                "No changes to make:",
                "File is a Jupyter Notebook.",
                "Error: No such tool available:",
                "This call has not run, because",
                "Blocked: sleep ",
                "allowed_domains applies only",
                "This session is isolated in the worktree",
                "This background session hasn't isolated",
                "Agent type '",
                "No-op: there is no active EnterWorktree session.",
            )
        ]
        + [
            re.escape(_TAG) + r"Found \d+ matches of the string to replace",
            re.escape("The user doesn't want to proceed with this tool use."),
            re.escape("The user doesn't want to take this action right now."),
            re.escape("[Tool call skipped: the turn paused before this call ran."),
            re.escape(_TAG) + r"Cannot read '[^']*': this path names a device",
        ]
    )
)

#: More ways a subagent spawn ends without starting a subagent. These leave a hook decision.
_SPAWN_FAILED = re.compile(
    "|".join(
        re.escape(text)
        for text in (
            "PreToolUse:Agent hook error:",
            "PreToolUse:Task hook error:",
            "Permission for this action",
            "The server-side auto mode classifier gave no",
            "WorktreeCreate hook returned",
        )
    )
)


#: How a transcript record begins. Only these places are tried, so a long line stays cheap.
_RECORD_START = re.compile(r'\{"(?:parentUuid|logicalParentUuid|isSidechain|type|uuid|sessionId)"')

#: What a user can do about a line that is not JSON.
BROKEN_LINE_ADVICE = (
    "If the session was still running, end it and pass the finished file. A line that was "
    "written broken cannot be repaired, and a sealed copy cannot be replaced: do the work again "
    "under a new record. Do not edit the transcript."
)


def read_transcript_line(line: str) -> tuple[list[dict[str, Any]], bool]:
    """The records that one JSONL line holds, and whether they are the whole of it.

    Two or more complete objects written onto one line are read, and the line is whole. A line with
    a cut record is not whole; the complete records before or after the cut are still returned, so
    that what they show is not hidden.
    """
    decoder = json.JSONDecoder()
    text = line.strip()
    records: list[dict[str, Any]] = []
    at = 0
    while at < len(text):
        try:
            value, at = decoder.raw_decode(text, at)
        except ValueError:
            break
        if not isinstance(value, dict):
            return records, False
        records.append(value)
        while at < len(text) and text[at] in " \t\r":
            at += 1
    else:
        return records, bool(records)
    for found in _RECORD_START.finditer(text, at + 1):
        try:
            value, end = decoder.raw_decode(text, found.start())
        except ValueError:
            continue
        # a record of the transcript, not an object inside one
        if (
            end == len(text)
            and isinstance(value, dict)
            and "type" in value
            and ("sessionId" in value or "session_id" in value)
        ):
            records.append(value)
            break
    return records, False


def broken_lines_text(lines: Sequence[int]) -> str:
    """ "N broken line(s) at line(s) a, b", naming at most ten of them."""
    shown = ", ".join(str(n) for n in lines[:10])
    more = f" and {len(lines) - 10} more" if len(lines) > 10 else ""
    return f"{len(lines)} broken line(s) at line(s) {shown}{more}"


def never_ran(call: Mapping[str, Any]) -> bool:
    """Whether the result of *call* says that it was rejected before it ran.

    An MCP server writes its own error text, so no ``mcp__`` call is taken at its word.
    """
    result = call.get("result")
    if not isinstance(result, Mapping) or not result.get("is_error"):
        return False
    if str(call.get("tool_name") or "").startswith("mcp__"):
        return False
    return _NEVER_RAN.match(str(result.get("text") or "")) is not None


def spawn_failed(call: Mapping[str, Any]) -> bool:
    """Whether a subagent spawn ended in an error that started no subagent."""
    result = call.get("result")
    if not isinstance(result, Mapping) or not result.get("is_error") or result.get("agent_id"):
        return False
    text = str(result.get("text") or "")
    return _NEVER_RAN.match(text) is not None or _SPAWN_FAILED.match(text) is not None


def merge_decisions(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One row per hook decision: two entries with one ``tool_use_id`` are a hook wired twice."""
    rows: list[dict[str, Any]] = []
    by_id: dict[tuple[str, str], dict[str, Any]] = {}
    for e in entries:
        if e.get("event") != "decision" or e.get("is_probe"):
            continue
        sid = str(e.get("session_id") or "")
        tid = str(e.get("tool_use_id") or "")
        row: dict[str, Any] | None = by_id.get((sid, tid)) if tid else None
        if row is None:
            row = {
                "session_id": sid,
                "agent_id": str(e.get("agent_id") or ""),
                "tool": str(e.get("tool") or ""),
                "tool_use_id": tid,
                "digests": set(),
                "entries": [],
            }
            rows.append(row)
            if tid:
                by_id[(sid, tid)] = row
        row["digests"].add(str(e.get("argument_digest") or ""))
        row["entries"].append(e)
    return rows


def match_calls(
    calls: Sequence[dict[str, Any]], decisions: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Set ``decision``, ``by_digest`` and ``differs`` on each call; return the decisions left over.

    Calls need ``digest``. A call that never ran is matched last, so that with no ids it cannot
    take the decision of the retry that did run.
    """
    by_id = {(d["session_id"], d["tool_use_id"]): d for d in decisions if d["tool_use_id"]}
    taken: set[int] = set()
    for call in calls:
        row = by_id.get((call["session_id"], call["tool_use_id"])) if call["tool_use_id"] else None
        call["decision"] = row
        call["by_digest"] = False
        call["differs"] = bool(row) and (
            call["digest"] not in row["digests"] or call["tool_name"] != row["tool"]
        )
        if row is not None:
            taken.add(id(row))
    free: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for d in decisions:
        if id(d) not in taken:
            for digest in d["digests"]:
                free.setdefault((d["session_id"], d["agent_id"], d["tool"], digest), []).append(d)
    for call in sorted(calls, key=never_ran):
        if call["decision"] is not None:
            continue
        key = (call["session_id"], call["agent_id"], call["tool_name"], call["digest"])
        for row in free.get(key, []):
            # an entry that names a call takes a call that names none, and the other way round
            if id(row) not in taken and not (row["tool_use_id"] and call["tool_use_id"]):
                call["decision"] = row
                call["by_digest"] = True
                taken.add(id(row))
                break
    return [d for d in decisions if id(d) not in taken]


def name_calls(calls: Collection[Mapping[str, Any]], limit: int = 5) -> str:
    """The first few *calls* by tool and id, for a message."""
    listed = [f"{c['tool_name']} ({c['tool_use_id'] or 'no id'})" for c in list(calls)[:limit]]
    more = len(calls) - len(listed)
    return ", ".join(listed) + (f" and {more} more" if more > 0 else "")
