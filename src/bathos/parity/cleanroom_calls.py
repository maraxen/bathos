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


#: Every record, content-block and attachment type that the reader understands, with what it does
#: with it. A collected transcript with any other type gets no L2 and no clean search, so that a
#: new shape is never passed over in silence. Put a type here only after looking at what it holds.
UNDERSTOOD: dict[str, dict[str, str]] = {
    "record": {
        "assistant": "read: tool calls and server tool calls",
        "user": "read: tool results and `!` commands",
        "attachment": "read by its attachment type",
        "api-request-blob": "a request copy of a message: its calls are scanned",
        "tool_use": "a bare tool call (older transcript form): read",
        "tool_result": "a bare result (older transcript form): no access of its own",
        "call-started": "names a call that started: the call must be in the transcript",
        "agent-name": "label of the session",
        "agent-setting": "which agent type the session runs",
        "ai-title": "generated title",
        "api-request": "request settings and ids, no message content",
        "api-request-route": "provider and credential kind",
        "api-request-shape": "system prompt and tool schemas sent",
        "artifact-autoreact-ledger": "artifact comment bookkeeping",
        "artifact-comment-monitor": "artifact comment bookkeeping",
        "atis-latch": "harness state",
        "bridge-session": "remote connection ids",
        "cost-state": "cost totals",
        "custom-title": "title set by the user",
        "data-flow-incomplete": "harness data-flow codes",
        "data-flow-records": "harness data-flow ids, source and tool name",
        "derived-from": "ids of the sessions this one came from: each must be collected",
        "file-history-delta": "file backup bookkeeping",
        "file-history-snapshot": "file backup bookkeeping",
        "fork-context-ref": "the session a fork took its context from: it must be collected",
        "frame-link": "link to a published page",
        "history-suppression": "account bookkeeping",
        "last-prompt": "copy of the last prompt, which its user record also holds",
        "launched": "a workflow launch, with no agent or session id",
        "mode": "input mode",
        "permission-mode": "permission mode",
        "pr-link": "pull request link",
        "queue-operation": "input queue; a queued command shows again when it runs",
        "relocated": "new working directory",
        "result": "subagent run outcome",
        "session-owner": "account ids",
        "started": "a subagent that started: its transcript must be collected",
        "system": "harness notices and timing",
        "tools-used": "names of tools used",
        "worktree-state": "worktree of the session",
    },
    "block": {
        "text": "text of a message; pasted text is not searched",
        "thinking": "model reasoning",
        "redacted_thinking": "model reasoning, encrypted",
        "tool_use": "a tool call: read",
        "tool_result": "the result of a call",
        "tool_reference": "names a tool that was loaded",
        "tool_addition": "a tool made available",
        "tool_removal": "a tool taken away",
        "image": "an image, given by a person or returned by a call; not searched",
        "document": "a document given by a person or returned by a call; not searched",
        "fallback": "marks a change of model",
        "server_tool_use": "a call the API ran itself: listed and searched",
        "mcp_tool_use": "a call the API ran on an MCP server: listed and searched",
        "advisor_tool_result": "the advisor's reply to a listed call; not searched",
        "web_search_tool_result": "reply to a listed server call; not searched",
        "web_fetch_tool_result": "reply to a listed server call; not searched",
        "code_execution_tool_result": "reply to a listed server call; not searched",
        "bash_code_execution_tool_result": "reply to a listed server call; not searched",
        "text_editor_code_execution_tool_result": "reply to a listed server call; not searched",
        "mcp_tool_result": "reply to a listed server call; not searched",
    },
    "attachment": {
        "file": "a file put into the conversation: its path is read",
        "edited_text_file": "a file that changed: its path is read",
        "compact_file_reference": "a file named again after compaction: its path is read",
        "nested_memory": "a memory file loaded: its path is read",
        "instructions": "instruction files loaded: their paths are read",
        "diagnostics": "editor diagnostics: their file addresses are read",
        "invoked_skills": "skills loaded: their paths are read",
        "read_truncation_notice": "says that a read was cut",
        "queued_command": "input typed while busy; a queued shell command is searched",
        "hook_success": "hook output",
        "hook_additional_context": "hook output",
        "hook_non_blocking_error": "hook output",
        "hook_blocking_error": "hook output",
        "hook_error_during_execution": "hook output",
        "hook_permission_decision": "hook output",
        "hook_system_message": "hook output",
        "hook_cancelled": "hook output",
        "advisor_stripped": "says that advisor blocks were left out of a request",
        "advisor_tool": "says that the advisor is available",
        "agent_listing_delta": "list of agent types",
        "auto_mode": "permission mode text",
        "auto_mode_rules": "permission rules text",
        "command_permissions": "permissions of a command",
        "credential_org": "account id",
        "critical_system_reminder": "harness reminder",
        "date": "today's date",
        "deferred_tools_delta": "tool schemas",
        "deferred_tools_record": "tool schemas and copies of call inputs already in calls",
        "environment": "environment description",
        "fork_briefing": "what a forked session was told",
        "goal_status": "harness goal state",
        "mcp_instructions_delta": "MCP server instructions",
        "model": "model name",
        "prompt_snapshot": "system prompt and tool schemas",
        "remote_session_change": "remote connection state",
        "sandbox_instructions": "sandbox settings",
        "session_context": "session description",
        "session_cron_carry": "scheduled prompts carried over",
        "silent_turn_reminder": "harness reminder",
        "skill_listing": "list of skills",
        "skill_mention": "name of a skill",
        "structured_output": "output the model returned",
        "task_reminder": "task list",
        "task_status": "state of a background task",
        "thinking_drop": "says that reasoning was left out",
        "thinking_stripped": "says that reasoning was left out",
        "total_tokens_reminder": "token count",
    },
}

#: Server tools whose input says what they reached, and the hooked tool that reads the same input.
_SERVER_AS = {
    "web_search": "WebSearch",
    "web_fetch": "WebFetch",
    "code_execution": "Bash",
    "bash_code_execution": "Bash",
    "text_editor_code_execution": "Read",
}


def _blocks(rec: Mapping[str, Any]) -> list[Any]:
    """The content blocks of a record, without the parts inside them."""
    out: list[Any] = []
    msg = rec.get("message")
    for holder in (msg, rec):
        content = holder.get("content") if isinstance(holder, Mapping) else None
        if isinstance(content, list):
            out.extend(content)
    return out


def unknown_types(rec: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(kind, type) for each part of *rec* that is not in :data:`UNDERSTOOD`."""
    out: list[tuple[str, str]] = []

    def _check(kind: str, name: Any) -> None:
        text = str(name or "<none>")
        if text not in UNDERSTOOD[kind]:
            out.append((kind, text))

    kind = rec.get("type")
    # older transcripts and dispatch exports carry no record type
    if kind is not None or not any(k in rec for k in ("message", "tool_name", "tool", "event")):
        _check("record", kind)
    if kind == "attachment":
        att = rec.get("attachment")
        _check("attachment", att.get("type") if isinstance(att, Mapping) else None)
    for block in _blocks(rec):
        if not isinstance(block, Mapping):
            continue
        _check("block", block.get("type"))
        parts = block.get("content")
        if block.get("type") == "tool_result" and isinstance(parts, list):
            for part in parts:
                if isinstance(part, Mapping):
                    _check("block", part.get("type"))
    return out


def server_calls(rec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The calls in *rec* that the API ran itself, so that no hook saw them.

    ``searched_as`` is the (tool, input) to evaluate against the deny policy, or None when the
    input does not say what was reached.
    """
    out: list[dict[str, Any]] = []
    for block in _blocks(rec):
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind not in ("server_tool_use", "mcp_tool_use"):
            continue
        name = str(block.get("name") or "")
        given = block.get("input")
        searched: tuple[str, dict[str, Any]] | None = None
        # an input with no non-empty text names nothing that was reached
        if isinstance(given, Mapping) and any(
            isinstance(v, str) and v.strip() for v in given.values()
        ):
            if kind == "mcp_tool_use":
                searched = (f"mcp__{block.get('server_name') or 'server'}__{name}", dict(given))
            elif name.startswith("tool_search_tool"):
                searched = ("ToolSearch", dict(given))
            elif _SERVER_AS.get(name) == "Bash":
                code = str(given.get("code") or given.get("command") or "")
                searched = ("Bash", {"command": code}) if code else None
            elif _SERVER_AS.get(name) == "Read":
                path = given.get("path")
                searched = ("Read", {"file_path": path}) if path else None
            elif name in _SERVER_AS:
                searched = (_SERVER_AS[name], dict(given))
        out.append(
            {
                "kind": kind,
                "name": name,
                "id": str(block.get("id") or ""),
                "input": given,
                "searched_as": searched,
            }
        )
    return out


def is_advisor(call: Mapping[str, Any]) -> bool:
    """The advisor sees the conversation and opens nothing. A call only named like it does not."""
    return call["kind"] == "server_tool_use" and call["name"] == "advisor"


def server_result_ids(rec: Mapping[str, Any]) -> list[str]:
    """The call ids that the server tool replies in *rec* answer, the advisor's apart."""
    return [
        str(b.get("tool_use_id") or "")
        for b in _blocks(rec)
        if isinstance(b, Mapping)
        and str(b.get("type") or "").endswith("_tool_result")
        and b.get("type") != "advisor_tool_result"
    ]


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
