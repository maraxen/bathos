"""Login-node refusal and time limits for commands on a remote (backlog 7702, debt 4701)."""

from __future__ import annotations

import ast
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from bathos.config import ProjectConfig
from bathos.errors import RemoteLaunchError
from bathos.remote_exec import (
    LOGIN_NODE_EXIT,
    allowed_on_login_node,
    is_login_node_name,
    remote_command,
    run_bounded,
)

# Variables assigned from `remote_command`; the other two are the ssh options and `echo ok`.
_WRAPPED_NAMES = {"bounded", "make_dirs", "command", "cmd", "remote_cmd"} | {
    "'ConnectTimeout=10'",
    "'ok'",
}
LOGIN = ["login008", "orcd-login001", "orcd-login001.mit.edu", "login", "eofe-login-2", "LOGIN1"]
OTHER = ["node4007", "titanix", "mylogin", "loginova-laptop", "node1.login.cluster", ""]


@pytest.mark.parametrize("name", LOGIN)
def test_login_names(name):
    assert is_login_node_name(name)


@pytest.mark.parametrize("name", OTHER)
def test_other_names(name):
    assert not is_login_node_name(name)


@pytest.mark.parametrize(
    ("argv", "allowed"),
    [
        (["--version"], True),
        (["--help"], True),
        (["find", "--help"], True),
        (["parity", "grade", "-h"], True),
        (["run", "--help"], True),
        ([], True),
        (["find"], False),
        (["find", "--project", "--help"], False),
        (["run", "script.py", "--help"], False),
        (["run", "script", "--help"], False),
        (["compact"], False),
    ],
)
def test_only_help_and_version_are_allowed(argv, allowed):
    assert allowed_on_login_node(argv) is allowed


def _fake_host(tmp_path: Path, name: str) -> dict[str, str]:
    """PATH whose ``hostname`` prints *name*."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / "hostname"
    exe.write_text(f"#!/bin/sh\necho {name}\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


@pytest.mark.parametrize("name", [n for n in LOGIN + OTHER if n])
def test_shell_check_agrees_with_python(tmp_path, name):
    marker = tmp_path / "ran"
    proc = subprocess.run(
        ["sh", "-c", remote_command(f"touch {marker}", limit_s=20)],
        env=_fake_host(tmp_path, name),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (proc.returncode == LOGIN_NODE_EXIT) is is_login_node_name(name)
    assert marker.exists() is not is_login_node_name(name)


def test_copy_helpers_may_run_on_a_login_node(tmp_path):
    proc = subprocess.run(
        ["sh", "-c", remote_command("echo ok", limit_s=20, refuse_login_node=False)],
        env=_fake_host(tmp_path, "login008"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.stdout == "ok\n"


def test_remote_command_passes_stdin_exit_code_and_quotes(tmp_path):
    out = tmp_path / "a b's"
    proc = subprocess.run(
        ["sh", "-c", remote_command(f"cat > {shlex.quote(str(out))}; exit 44", limit_s=20)],
        input=b"data",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 44
    assert out.read_bytes() == b"data"


def test_remote_limit_ends_the_children_too(tmp_path):
    """Debt 4701: a helper and the commands it started outlived the ssh that began them."""
    pidfile = tmp_path / "pid"
    start = time.monotonic()
    proc = subprocess.run(
        ["sh", "-c", remote_command(f"sleep 60 & echo $! > {pidfile}; wait", limit_s=1)],
        timeout=30,
        check=False,
    )
    assert proc.returncode == 124
    assert time.monotonic() - start < 15
    pid = int(pidfile.read_text())
    for _ in range(50):
        stat_file = Path(f"/proc/{pid}/stat")
        if not stat_file.exists() or stat_file.read_text().split()[2] == "Z":
            return
        time.sleep(0.1)
    pytest.fail("the child is still running")


def test_an_interrupted_command_may_finish_saving(tmp_path):
    """`bth run` records a run as killed on SIGINT only, and needs a moment for it."""
    saved = tmp_path / "saved"
    prog = (
        "import pathlib, time\n"
        "try: time.sleep(30)\n"
        "except KeyboardInterrupt:\n"
        "    time.sleep(1)\n"
        f"    pathlib.Path({str(saved)!r}).touch()\n"
    )
    command = f"cd / && A=1 {shlex.join([sys.executable, '-c', prog])}"
    proc = subprocess.run(
        ["sh", "-c", remote_command(command, limit_s=2, save_s=20)], timeout=60, check=False
    )
    assert proc.returncode == 124
    assert saved.exists(), "returned before the command had saved"


@pytest.mark.parametrize("ignore", ["", "trap '' TERM; "], ids=["", "ignoring-term"])
def test_background_processes_end_with_an_interrupted_command(ignore):
    """A shell starts `&` jobs with SIGINT ignored; one of them would hold the ssh open."""
    start = time.monotonic()
    proc = subprocess.run(
        ["sh", "-c", remote_command(f"({ignore}sleep 40) & sleep 41", limit_s=1, save_s=30)],
        capture_output=True,  # returns only when no process holds the pipe any more
        timeout=60,
        check=False,
    )
    assert proc.returncode == 124
    assert time.monotonic() - start < 20


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_stopping_the_wrapper_stops_the_command(tmp_path, sig):
    """Otherwise the command would go on with nothing left to limit it."""
    (tmp_path / "subprocess.py").write_text("raise SystemExit('imported from the login folder')")
    command = remote_command("echo up; sleep 40", limit_s=50, save_s=5)
    with subprocess.Popen(
        shlex.split(f"exec {command}")[1:], cwd=tmp_path, stdout=subprocess.PIPE, text=True
    ) as proc:
        assert proc.stdout is not None
        assert proc.stdout.readline() == "up\n"
        start = time.monotonic()
        proc.send_signal(sig)
        proc.stdout.read()  # returns when no process holds the pipe any more
    assert proc.returncode == 128 + sig
    assert time.monotonic() - start < 15


def test_a_command_that_ends_in_time_is_left_alone():
    command = remote_command("(exit 44)", limit_s=20, save_s=5)
    env = {**os.environ, "stop": "x"}  # must not read as "was interrupted"
    proc = subprocess.run(["sh", "-c", f"trap 'exit 99' TERM; {command}"], env=env, timeout=30)
    assert proc.returncode == 44
    background = remote_command("(sleep 1; echo done) & true", limit_s=20, save_s=5)
    out = subprocess.run(
        ["sh", "-c", background], env=env, capture_output=True, text=True, timeout=30
    )
    assert out.stdout == "done\n"


def test_a_command_that_ignores_the_interrupt_is_killed():
    start = time.monotonic()
    proc = subprocess.run(
        ["sh", "-c", remote_command("trap '' INT; sleep 60", limit_s=1, save_s=1)],
        timeout=30,
        check=False,
    )
    assert proc.returncode == 124
    assert time.monotonic() - start < 15


def test_the_remote_run_gets_time_to_save_before_ssh_gives_up():
    from bathos import remote_run

    assert remote_run._RUN_SAVE_S >= 60
    assert remote_run._RUN_LIMIT_S + remote_run._RUN_SAVE_S < remote_run._RUN_TIMEOUT_S


def test_run_bounded_turns_a_timeout_into_a_message():
    with pytest.raises(RuntimeError, match=r"listing runs timed out after 1 s\. Try again\."):
        run_bounded(["sleep", "30"], timeout=1, what="listing runs", hint="Try again.")
    with pytest.raises(RemoteLaunchError):
        run_bounded(["sleep", "30"], timeout=1, what="x", error=RemoteLaunchError)


def _run_entry(code: str, argv: list[str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    prog = (
        "import socket, sys\n"
        "socket.gethostname = lambda: 'login008'\n"
        f"sys.argv = ['bth', *{argv!r}]\n"
        f"{code}\n"
    )
    env = {**os.environ, "HOME": str(tmp_path), "SLURM_JOB_ID": "1"}
    return subprocess.run(
        [sys.executable, "-c", prog], env=env, capture_output=True, text=True, timeout=60
    )


def test_bth_refuses_before_loading_bathos(tmp_path):
    code = (
        "import atexit\n"
        "atexit.register(lambda: print('heavy' if 'duckdb' in sys.modules else 'light'))\n"
        "from bathos.entry import main\nmain()"
    )
    proc = _run_entry(code, ["find"], tmp_path)
    assert proc.returncode == LOGIN_NODE_EXIT
    assert "login node" in proc.stderr
    assert "myxcel submit-job" in proc.stderr
    assert "do not look up runs in a job" in proc.stderr
    assert proc.stdout.strip() == "light"
    assert not (tmp_path / ".bth").exists()


def test_bth_version_works_on_a_login_node(tmp_path):
    from bathos import __version__

    proc = _run_entry("from bathos.entry import main\nmain()", ["--version"], tmp_path)
    assert (proc.returncode, proc.stdout.strip()) == (0, __version__)


def test_mcp_server_refuses_on_a_login_node(tmp_path):
    proc = _run_entry("from bathos.entry import mcp_main\nmcp_main()", [], tmp_path)
    assert proc.returncode == LOGIN_NODE_EXIT
    assert proc.stdout == ""


def _config(tmp_path: Path) -> ProjectConfig:
    return ProjectConfig(
        slug="p",
        root=tmp_path,
        remotes={"engaging": {"host": "engaging", "remote_root": "~/projects/p"}},
    )


def _login_ssh(argv, **_kwargs):
    """A login node, which only the wrapper from `remote_command` notices."""
    assert argv[0] == "ssh"
    assert f"exit {LOGIN_NODE_EXIT}" in argv[-1], "sent without the login-node check"
    return subprocess.CompletedProcess(argv, LOGIN_NODE_EXIT, stdout="", stderr="")


def test_selected_pull_from_a_login_node_uses_the_log(tmp_path):
    from bathos.sync import selective_pull_runs

    with (
        patch("bathos.sync.subprocess.run", side_effect=_login_ssh),
        patch("bathos.sync._mirror_fallback_selective_pull", return_value={"ok": True}) as local,
    ):
        res = selective_pull_runs("engaging", _config(tmp_path), tmp_path, run_ids=["abc"])
    assert res == {"ok": True}
    assert local.call_args.kwargs["run_ids"] == ["abc"]


def test_selected_pull_with_outputs_is_refused_on_a_login_node(tmp_path):
    from bathos.sync import selective_pull_runs

    with (
        patch("bathos.sync.subprocess.run", side_effect=_login_ssh),
        patch("bathos.sync._mirror_fallback_selective_pull") as local,
        pytest.raises(RuntimeError, match="myxcel pull"),
    ):
        selective_pull_runs(
            "engaging", _config(tmp_path), tmp_path, run_ids=["abc"], include_outputs=True
        )
    local.assert_not_called()


def test_selected_pull_that_hangs_says_so(tmp_path):
    from bathos.sync import selective_pull_runs

    def hang(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with (
        patch("bathos.sync.subprocess.run", side_effect=hang),
        pytest.raises(RuntimeError, match="timed out"),
    ):
        selective_pull_runs("engaging", _config(tmp_path), tmp_path, run_ids=["abc"])


def test_parity_store_probe_names_the_setting_on_a_login_node():
    from bathos.errors import ParityStoreError
    from bathos.parity.sync import _probe_remote_parity_store

    with (
        patch("bathos.remote_exec.subprocess.run", side_effect=_login_ssh),
        pytest.raises(ParityStoreError, match="--remote-store"),
    ):
        _probe_remote_parity_store("engaging", "~/p", allow_in_repo=False)


def test_submit_timeout_warns_that_the_job_may_exist():
    from bathos.cluster import submit_job

    with (
        patch(
            "bathos.cluster.subprocess.run",
            side_effect=lambda argv, **kw: (_ for _ in ()).throw(
                subprocess.TimeoutExpired(argv, kw["timeout"])
            ),
        ),
        pytest.raises(RuntimeError, match="may already be submitted"),
    ):
        submit_job("engaging", "p", "quicktest", "true")


def _log_pull(tmp_path, *, exists: str, rc: int = 0):
    """A selected pull from a login node where the log copy fails and the mirror copy works."""
    from bathos.sync import selective_pull_runs

    def ssh(argv, **_kwargs):
        if f"exit {LOGIN_NODE_EXIT}" in argv[-1]:
            return subprocess.CompletedProcess(argv, LOGIN_NODE_EXIT, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, rc, stdout=exists, stderr="")

    def copy(_host, src, _dest):
        if "log-mirror" not in src:
            raise RuntimeError("timed out")

    with (
        patch("bathos.sync.subprocess.run", side_effect=ssh),
        patch("bathos.cluster.pull_path", side_effect=copy),
    ):
        return selective_pull_runs("engaging", _config(tmp_path), tmp_path, since="1d", dry_run=True)


def test_a_partly_copied_log_is_not_reported_as_success(tmp_path):
    with pytest.raises(RuntimeError, match="Only part of the run log"):
        _log_pull(tmp_path, exists="exists\n")
    with pytest.raises(RuntimeError, match="Could not check"):
        _log_pull(tmp_path, exists="", rc=255)


def test_a_log_folder_that_was_never_written_is_fine(tmp_path):
    assert _log_pull(tmp_path, exists="")["matched_runs"] == []


def test_rsync_stops_when_no_data_moves():
    from bathos.sync import RSYNC_IO_TIMEOUT, RsyncOutput, _rsync_failure

    assert RSYNC_IO_TIMEOUT == "--timeout=60"
    assert "no data moved" in _rsync_failure(RsyncOutput(30, "", "", 0, 0))


def test_every_ssh_command_has_a_remote_limit():
    """A new `ssh` call must go through `remote_command` (debt 4701)."""
    src = Path(__file__).parents[1] / "src" / "bathos"
    missing = []
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.List) or not node.elts:
                continue
            first = ast.unparse(node.elts[0])
            if first not in ("*_SSH_BASE", "'ssh'") or len(node.elts) < 3:
                continue
            last = node.elts[-1]
            direct = isinstance(last, ast.Call) and ast.unparse(last.func) == "remote_command"
            if not direct and ast.unparse(last) not in _WRAPPED_NAMES:
                missing.append(f"{path.relative_to(src)}:{node.lineno} {ast.unparse(last)}")
    assert missing == []


def test_only_a_missing_folder_counts_as_never_written(tmp_path):
    from bathos.sync import _any_exists_on_remote

    real_run = subprocess.run

    def here(argv, **kwargs):
        return real_run(["sh", "-c", argv[-1]], **kwargs)

    (tmp_path / "there").mkdir()
    with patch("bathos.sync.subprocess.run", side_effect=here):
        assert _any_exists_on_remote("box", [f"{tmp_path}/no/", f"{tmp_path}/there/"])
        assert not _any_exists_on_remote("box", [f"{tmp_path}/no/"])
        # An error other than "no such file" must not read as missing.
        assert _any_exists_on_remote("box", [f"{tmp_path}/{'x' * 300}/"])
