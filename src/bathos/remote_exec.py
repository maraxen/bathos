"""Commands on a remote host: never bth on a cluster login node, never without a time limit.

Standard library only: `bathos.entry` imports this before anything else, so that a refused command
costs the login node nothing.
"""

from __future__ import annotations

import re
import shlex
import socket
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

LOGIN_NODE_EXIT = 77
REMOTE_TIMEOUT_EXIT = 124  # from coreutils `timeout`
_KILL_AFTER_S = 10

# First label of the host name: login, login008, orcd-login001. The `case` patterns below say the same.
_LOGIN_NAME_RE = re.compile(r"(?:.*-)?login(?:-?[0-9].*)?")

# A fixed script with the limit and the command as arguments, so the remote user's own shell parses
# only one quoted word. `timeout` gives the command its own process group and ends all of it.
_LIMIT_SH = (
    f'if command -v timeout >/dev/null 2>&1; then exec timeout -k {_KILL_AFTER_S} "$1" sh -c "$2"; fi; '
    'exec sh -c "$2"'
)
# Interrupts, waits for the command to save, then ends what is left: background jobs ignore an
# interrupt and would hold the ssh open. Not with `timeout -s INT -k`: the uutils version (Ubuntu
# 26.04) kills right after the interrupt. The trap keeps the shell until its command has ended.
# Being stopped itself counts as the limit, as the command would go on without one.
_INTERRUPT_PY = f"""
import os, signal, subprocess, sys, time
limit, save, command = float(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
p = subprocess.Popen(["sh", "-c", "trap : INT\\n" + command], start_new_session=True)
def tell(sig):
    try:
        os.killpg(p.pid, sig)
        return True
    except ProcessLookupError:
        return False
class Stopped(Exception):
    pass
def stopped(sig, frame):
    raise Stopped(sig)
ends = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
try:
    for sig in ends:
        signal.signal(sig, stopped)
    code = p.wait(limit)
except (subprocess.TimeoutExpired, Stopped) as exc:
    for sig in ends:
        signal.signal(sig, signal.SIG_IGN)
    code = 128 + exc.args[0] if isinstance(exc, Stopped) else {REMOTE_TIMEOUT_EXIT}
    tell(signal.SIGINT)
    try:
        p.wait(save)
    except subprocess.TimeoutExpired:
        pass
    if tell(signal.SIGTERM):
        time.sleep(2)
        tell(signal.SIGKILL)
sys.exit(code if code >= 0 else 128 - code)
"""
_INTERRUPT_SH = 'exec python3 -I -c "$4" "$1" "$3" "$2"'
_REFUSE_SH = (
    "h=$(hostname 2>/dev/null | tr '[:upper:]' '[:lower:]'); "
    'case "${h%%.*}" in '
    "login|login[0-9]*|login-[0-9]*|*-login|*-login[0-9]*|*-login-[0-9]*) "
    f'echo "bathos: $h is a login node" >&2; exit {LOGIN_NODE_EXIT};; esac; '
)

_HELP_FLAGS = frozenset({"--help", "-h"})
_COMMAND_WORD_RE = re.compile(r"[a-z][a-z0-9-]*")


def is_login_node_name(hostname: str) -> bool:
    return _LOGIN_NAME_RE.fullmatch(hostname.split(".", 1)[0].lower()) is not None


def allowed_on_login_node(argv: Sequence[str]) -> bool:
    """Only help and the version. A help flag after `bth run <script>` belongs to the script."""
    if not argv or argv[0] == "--version":
        return True
    at = next((i for i, arg in enumerate(argv) if arg in _HELP_FLAGS), None)
    if at is None or (argv[0] == "run" and at > 1):
        return False
    return all(_COMMAND_WORD_RE.fullmatch(arg) for arg in argv[:at])


def refuse_on_login_node(argv: Sequence[str]) -> None:
    """Exit when this host is a login node. The host name decides alone: `SLURM_JOB_ID` is also set
    in a shell that `salloc` opens on the login node."""
    host = socket.gethostname()
    if not is_login_node_name(host) or allowed_on_login_node(argv):
        return
    print(
        f"bth does not run on a cluster login node ({host}).\n"
        "  Look up runs: `bth sync --machine <cluster>` on your own machine, then `bth find` there.\n"
        "  Run something here: `bth submit` from your own machine, or\n"
        '    myxcel submit-job <cluster> <project> --preset quicktest --command "bth run ..."\n'
        "  But do not look up runs in a job: jobs never refresh the run index, so newer runs are missing.",
        file=sys.stderr,
    )
    raise SystemExit(LOGIN_NODE_EXIT)


def remote_command(
    command: str, *, limit_s: int, refuse_login_node: bool = True, save_s: int = 0
) -> str:
    """*command* for `ssh <host>`, ended with all its children after *limit_s* seconds.

    Killing the local ssh does not end the remote command (debt 4701), so the limit has to be there.
    Exits `LOGIN_NODE_EXIT` without running *command* when *refuse_login_node* and the host is one.
    With *save_s*, the limit is an interrupt (as from Ctrl-C) with that long to save before the kill;
    this needs python3 there.
    """
    script = (_REFUSE_SH if refuse_login_node else "") + (_INTERRUPT_SH if save_s else _LIMIT_SH)
    args = [str(limit_s), command, *([str(save_s), _INTERRUPT_PY] if save_s else [])]
    return shlex.join(["sh", "-c", script, "bth-remote", *args])


def run_bounded(
    argv: Sequence[str],
    *,
    timeout: float,
    what: str,
    hint: str = "",
    error: type[Exception] = RuntimeError,
    text: bool = True,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """`subprocess.run` with captured output, raising *error* with a readable message on a timeout."""
    timed_out = error(f"{what} timed out after {timeout:g} s." + (f" {hint}" if hint else ""))
    try:
        proc = subprocess.run(argv, capture_output=True, text=text, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise timed_out from exc
    if proc.returncode == REMOTE_TIMEOUT_EXIT and argv[0] == "ssh":
        raise timed_out
    return proc
