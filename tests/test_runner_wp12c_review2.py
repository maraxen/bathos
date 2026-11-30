"""Runner timing and interrupt handling around the WP12c post-exit block (review 2, item 3).

Real child processes. The post-exit shim step is replaced with a stand-in where the test needs to
control its time or observe that it ran.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import bathos.parity.exit_shim as exit_shim
from bathos.catalog import read_runs
from bathos.runner import run_script

_REAL_POPEN = subprocess.Popen


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    monkeypatch.delenv("BTH_SHIM_DIR", raising=False)
    path = tmp_path / "repo"
    path.mkdir()
    return path


def test_recorded_duration_does_not_include_a_slow_finish_shim(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = repo / "quick.py"
    script.write_text("pass\n", encoding="utf-8")

    def slow_finish(*_a: Any, **_k: Any) -> str:
        time.sleep(1.0)
        return "skipped"

    monkeypatch.setattr(exit_shim, "finish_shim", slow_finish)
    rc = run_script(
        [sys.executable, str(script)], "testproj", tmp_path / "catalog", [], [], cwd=repo, no_sidecar=True
    )
    assert rc == 0
    (run,) = read_runs(tmp_path / "catalog")
    assert run.duration_s < 0.9, run.duration_s


def test_second_interrupt_during_terminate_still_reaches_the_shim_step(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = repo / "interrupted.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    children: list[subprocess.Popen[Any]] = []
    shim_calls: list[Any] = []

    class _Interrupting:
        """A child whose first wait() and whose terminate() both receive a KeyboardInterrupt."""

        def __init__(self, real: subprocess.Popen[Any]) -> None:
            self._real = real
            self.pid = real.pid

        def wait(self, timeout: float | None = None) -> int:
            if timeout is None:
                raise KeyboardInterrupt
            return self._real.wait(timeout)

        def terminate(self) -> None:
            raise KeyboardInterrupt

    def fake_popen(argv: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        real = _REAL_POPEN(argv, *args, **kwargs)
        if argv and str(argv[-1]).endswith("interrupted.py"):
            children.append(real)
            return _Interrupting(real)  # type: ignore[return-value]
        return real

    def record_finish(shim_dir: Any, **_k: Any) -> str:
        shim_calls.append(shim_dir)
        return "skipped"

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(exit_shim, "finish_shim", record_finish)
    try:
        try:
            run_script(
                [sys.executable, str(script)], "testproj", tmp_path / "catalog", [], [], cwd=repo, no_sidecar=True
            )
        except KeyboardInterrupt:
            pytest.fail("second interrupt escaped run_script")
    finally:
        for child in children:
            child.kill()
            child.wait()
    assert len(shim_calls) == 1
    (run,) = read_runs(tmp_path / "catalog")
    assert run.status == "killed"
    assert run.exit_code == 130
