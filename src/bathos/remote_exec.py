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
# Same, but interrupts first and waits. The trap keeps this shell until the command has saved; then
# it ends what is left, since background jobs ignore an interrupt and would hold the ssh open.
_INTERRUPT_SH = (
    "if command -v timeout >/dev/null 2>&1; then "
    'exec timeout -s INT -k "$3" "$1" sh -c "stop=; trap stop=1 INT\n$2\n'
    'e=\\$?; if [ -n \\"\\$stop\\" ]; then trap \\"\\" TERM; kill -TERM 0; fi; exit \\$e"; fi; '
    'exec sh -c "$2"'
)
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
    With *save_s*, the limit is an interrupt (as from Ctrl-C) with that long to save before the kill.
    """
    script = (_REFUSE_SH if refuse_login_node else "") + (_INTERRUPT_SH if save_s else _LIMIT_SH)
    args = [str(limit_s), command, *([str(save_s)] if save_s else [])]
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
