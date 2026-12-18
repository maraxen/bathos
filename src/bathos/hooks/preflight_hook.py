"""PreToolUse backstop: run the [requires]/[budget] preflight before a job submission that bypasses ``bth submit``.

Registered in ``.praxia/manifest.toml`` as ``[[plugin.hook_specs]]`` (event ``PreToolUse``, matcher
``Bash|mcp__.*__submit_job``) and installed as the console script ``bth-preflight-hook``. It is a
backstop, not the gate: ``bth submit`` runs the same check in-process, and ``bth submit`` itself is
skipped here.

What it looks at:

* ``Bash``: each command segment (split on ``; && || | &`` and newlines) whose command word is
  ``sbatch``, or ``myxcel submit-job`` / ``myxcel submit_job``. For myxcel the job command is the
  value of ``--command``; for ``sbatch`` the segment itself is the job command.
* ``mcp__*__submit_job`` (the myxcel MCP tool): ``tool_input.command`` is the job command.

The job command is passed to ``bth preflight --command <cmd> --json``, which uses the same sidecar
discovery as ``bth submit``. Subprocess cwd is the payload's ``cwd``.

Output contract (Claude Code hook JSON on stdout, exit 0 always):

* preflight block (exit 1), or sidecar not found (exit 2): a deny decision with the reason
* preflight warn (exit 0): ``{"systemMessage": "..."}``, shown to the user, not a deny
* pass, or no submission in the call: no stdout
* any internal failure (no ``bth`` on PATH, timeout, unparseable preflight output, bad payload):
  one stderr line ``bth-preflight-hook: internal error: ...``, no stdout, exit 0 (allow)

Exit code 2 is never used: a deny is a JSON decision.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any

PREFLIGHT_TIMEOUT_S = 30
BASH_TOOL = "Bash"
MCP_SUBMIT = re.compile(r"^mcp__.*__submit_job$")
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAPPERS = {"env", "nohup", "time", "exec", "nice", "sudo", "timeout", "command", "builtin"}
_WRAPPER_VALUE_FLAGS: dict[str, set[str]] = {
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "sudo": {
        "-u",
        "--user",
        "-g",
        "--group",
        "-C",
        "--close-from",
        "-h",
        "--host",
        "-p",
        "--prompt",
        "-r",
        "--role",
        "-t",
        "--type",
        "-U",
        "--other-user",
    },
}
_LEADING_SHELL = {
    "then",
    "do",
    "else",
    "elif",
    "if",
    "while",
    "for",
    "time",
    "!",
    "{",
    "(",
}
_UV_VALUE_FLAGS = {
    "--from",
    "--with",
    "--with-editable",
    "--python",
    "--directory",
    "--project",
    "--index-url",
    "--extra-index-url",
    "--find-links",
    "--color",
}
_PYTHON_VALUE_FLAGS = {"-W", "-X"}
_MYXCEL_BOOL_FLAGS = {"-v", "--verbose", "-q", "--quiet", "--json", "--debug", "--dry-run"}
CONTROL = {";", "&&", "||", "|", "&", "(", ")", "{", "}", ";;", "|&"}
MYXCEL_SUBMIT = {"submit-job", "submit_job"}
_SHELLS = {"sh", "bash", "zsh", "dash"}


class HookInternalError(Exception):
    """Any failure of the hook itself. Reported on stderr, and the call is allowed."""


def _segment_tokens(text: str) -> list[list[str]]:
    """Split a shell command text into per-command token lists, dropping control operators."""
    segments: list[list[str]] = []
    for line in text.split("\n"):
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            tokens = line.split()
        current: list[str] = []
        for tok in tokens:
            if tok in CONTROL or (tok and set(tok) <= set(";&|(){}")):
                if current:
                    segments.append(current)
                current = []
            else:
                current.append(tok)
        if current:
            segments.append(current)
    return segments


def _skip_launcher_flags(tokens: list[str], i: int, value_flags: set[str]) -> int:
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return i + 1
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    return i


def _command_word_index(tokens: list[str]) -> int | None:
    """Index of the command word in a segment, skipping env assignments and launchers."""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        base = os.path.basename(tok)
        if tok in _LEADING_SHELL:
            i += 1
            continue
        if ENV_ASSIGN.match(tok):
            i += 1
            continue
        if base in WRAPPERS:
            i += 1
            i = _skip_launcher_flags(tokens, i, _WRAPPER_VALUE_FLAGS.get(base, set()))
            # `timeout <duration> <cmd>` / `nice -10 <cmd>` positional argument
            if (
                base == "timeout"
                and i < len(tokens)
                and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[i])
            ):
                i += 1
            continue
        if base == "uv" and i + 1 < len(tokens) and tokens[i + 1] == "run":
            i = _skip_launcher_flags(tokens, i + 2, _UV_VALUE_FLAGS)
            continue
        if (
            base == "uv"
            and i + 2 < len(tokens)
            and tokens[i + 1] == "tool"
            and tokens[i + 2] == "run"
        ):
            i = _skip_launcher_flags(tokens, i + 3, _UV_VALUE_FLAGS)
            continue
        if base == "uvx":
            i = _skip_launcher_flags(tokens, i + 1, _UV_VALUE_FLAGS)
            continue
        return i
    return None


def _myxcel_subcommand_index(tokens: list[str], start: int) -> int | None:
    """Find the `myxcel` subcommand index in `tokens[start:]`, handling pre-subcommand flags."""
    k = start
    while k < len(tokens):
        tok = tokens[k]
        if tok == "--":
            return None
        if tok in MYXCEL_SUBMIT:
            return k
        if tok.startswith("-"):
            if (
                "=" not in tok
                and tok not in _MYXCEL_BOOL_FLAGS
                and k + 1 < len(tokens)
                and not tokens[k + 1].startswith("-")
                and tokens[k + 1] not in MYXCEL_SUBMIT
            ):
                k += 2
            else:
                k += 1
            continue
        return None
    return None


def _job_command_for_segment(tokens: list[str]) -> str | None:
    """The job command string for a submission segment, or None when the segment is not one."""
    idx = _command_word_index(tokens)
    if idx is None:
        return None
    word = os.path.basename(tokens[idx])
    if word == "sbatch":
        rest = tokens[idx + 1 :]
        for j, tok in enumerate(rest):
            if tok == "--wrap" and j + 1 < len(rest):
                return rest[j + 1]
            if tok.startswith("--wrap="):
                return tok.split("=", 1)[1]
        return " ".join(shlex.quote(t) for t in tokens[idx:])

    myxcel_args_start: int | None = None
    if word == "myxcel":
        myxcel_args_start = idx + 1
    elif word == "python" or word.startswith("python3"):
        # Walk explicitly so `-m` is not skipped as an opaque flag.
        k = idx + 1
        while k < len(tokens):
            tok = tokens[k]
            if tok == "-m" and k + 1 < len(tokens):
                mod = tokens[k + 1]
                if mod == "myxcel" or mod.startswith("myxcel."):
                    myxcel_args_start = k + 2
                break
            if tok in _PYTHON_VALUE_FLAGS:
                k += 2
                continue
            if tok.startswith("-") and tok != "--":
                k += 1
                continue
            break

    if myxcel_args_start is not None:
        sub_idx = _myxcel_subcommand_index(tokens, myxcel_args_start)
        if sub_idx is not None:
            rest = tokens[sub_idx + 1 :]
            for j, tok in enumerate(rest):
                if tok == "--command" and j + 1 < len(rest):
                    return rest[j + 1]
                if tok.startswith("--command="):
                    return tok.split("=", 1)[1]
            return " ".join(shlex.quote(t) for t in rest)
    return None


def _command_substitutions(text: str) -> list[str]:
    """Return inner command strings from `$(...)` and backtick substitutions."""
    found: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("$(", i):
            depth = 1
            j = i + 2
            while j < n and depth:
                if text.startswith("$(", j):
                    depth += 1
                    j += 2
                    continue
                if text[j] == ")":
                    depth -= 1
                    if depth == 0:
                        found.append(text[i + 2 : j])
                        break
                j += 1
            i = j + 1
            continue
        if text[i] == "`":
            j = text.find("`", i + 1)
            if j != -1:
                found.append(text[i + 1 : j])
                i = j + 1
                continue
        i += 1
    return found


def _eval_command(tokens: list[str]) -> str | None:
    """The concatenated argument string of `eval`, or None when this is not an eval."""
    idx = _command_word_index(tokens)
    if idx is None:
        return None
    if os.path.basename(tokens[idx]) != "eval":
        return None
    rest = tokens[idx + 1 :]
    if not rest:
        return None
    return " ".join(rest)


def _nested_shell_command(tokens: list[str]) -> str | None:
    """The `-c` script of `sh`/`bash`/`zsh`/`dash`, including combined flags like `-lc`."""
    idx = _command_word_index(tokens)
    if idx is None:
        return None
    word = os.path.basename(tokens[idx])
    if word not in _SHELLS:
        return None
    k = idx + 1
    while k < len(tokens):
        tok = tokens[k]
        if tok == "--":
            return None
        if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
            if k + 1 < len(tokens):
                return tokens[k + 1]
            return None
        if tok.startswith("-"):
            k += 1
            continue
        return None
    return None


def submission_commands(tool_name: str, tool_input: dict[str, Any]) -> list[str]:
    """Job command strings for every submission this tool call makes. Empty when there are none."""
    if tool_name == BASH_TOOL:
        command = tool_input.get("command")
        if not isinstance(command, str):
            return []
        found: list[str] = []
        for inner in _command_substitutions(command):
            found.extend(submission_commands(BASH_TOOL, {"command": inner}))
        for tokens in _segment_tokens(command):
            nested = _nested_shell_command(tokens)
            if nested:
                found.extend(submission_commands(BASH_TOOL, {"command": nested}))
            evaluated = _eval_command(tokens)
            if evaluated:
                found.extend(submission_commands(BASH_TOOL, {"command": evaluated}))
            job = _job_command_for_segment(tokens)
            if job is not None:
                found.append(job)
        return found
    if MCP_SUBMIT.match(tool_name):
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            return [command]
    return []


def _run_preflight(job_command: str, cwd: str) -> subprocess.CompletedProcess[str]:
    bth = shutil.which("bth")
    if bth is None:
        raise HookInternalError("bth is not on PATH; cannot run the preflight")
    try:
        return subprocess.run(
            [bth, "preflight", "--command", job_command, "--json"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=PREFLIGHT_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise HookInternalError(f"bth preflight timed out after {PREFLIGHT_TIMEOUT_S} s") from e


def _reason(payload: dict[str, Any]) -> str:
    errors = payload.get("errors") or []
    hint = payload.get("hint") or ""
    text = "bathos preflight blocked this job submission: " + (
        "; ".join(map(str, errors)) or "see bth preflight"
    )
    if hint:
        text += f" (hint: {hint})"
    return text + ". Run the job through `bth submit` after fixing the sidecar, or ask the user."


def decide(job_command: str, cwd: str) -> dict[str, Any] | None:
    """The hook JSON for one submission, or None to allow silently. Raises HookInternalError."""
    proc = _run_preflight(job_command, cwd)
    if proc.returncode == 2:
        detail = (proc.stderr or proc.stdout or "").strip() or "script or sidecar not found"
        return _deny(
            f"bathos preflight: {detail}. The job runs in an enforced directory and "
            "needs its sidecar beside the script; run it through `bth submit` or ask the user."
        )
    if proc.returncode not in (0, 1):
        raise HookInternalError(
            f"bth preflight exited {proc.returncode}: {proc.stderr.strip()[:300]}"
        )
    try:
        payload = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError) as e:
        raise HookInternalError(f"unparseable bth preflight output: {e}") from e
    if not isinstance(payload, dict) or "status" not in payload:
        raise HookInternalError("bth preflight output has no status field")
    status = payload["status"]
    if proc.returncode == 1 or status == "block":
        if status != "block":
            raise HookInternalError(f"bth preflight exit 1 with status {status!r}")
        return _deny(_reason(payload))
    if status == "warn":
        errors = "; ".join(map(str, payload.get("errors") or [])) or "requires table not met"
        return {"systemMessage": f"bathos preflight warning: {errors}"}
    return None


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def run(payload: Any) -> dict[str, Any] | None:
    """The hook output for a parsed stdin payload. Raises HookInternalError on any failure."""
    if not isinstance(payload, dict):
        raise HookInternalError("stdin payload is not a JSON object")
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return None
    jobs = submission_commands(tool_name, tool_input)
    if not jobs:
        return None
    cwd = payload.get("cwd") or os.getcwd()
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        raise HookInternalError(f"payload cwd is not a directory: {cwd!r}")
    outputs = [out for out in (decide(job, cwd) for job in jobs) if out is not None]
    denied = [o for o in outputs if "hookSpecificOutput" in o]
    if denied:
        return denied[0]
    warnings = [o["systemMessage"] for o in outputs if "systemMessage" in o]
    if warnings:
        return {"systemMessage": " | ".join(warnings)}
    return None


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read())
        out = run(payload)
    except HookInternalError as e:
        sys.stderr.write(f"bth-preflight-hook: internal error: {e}\n")
        return
    except Exception as e:  # noqa: BLE001 - backstop: never block on a hook bug
        sys.stderr.write(f"bth-preflight-hook: internal error: {type(e).__name__}: {e}\n")
        return
    if out is not None:
        sys.stdout.write(json.dumps(out) + "\n")


if __name__ == "__main__":
    main()
