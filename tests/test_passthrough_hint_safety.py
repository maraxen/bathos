"""A passthrough hint is advisory: it costs nothing for plain commands and never stops a run."""

from __future__ import annotations

import pytest

from bathos import passthrough_hints as hints


def _boom() -> tuple[str, ...]:
    raise ImportError("mcp module cannot be imported")


@pytest.mark.parametrize(
    "call",
    [
        lambda: hints.passthrough_warnings(["x.py", "value", "-v"]),
        lambda: hints.submit_passthrough_warnings(["bth", "run", "x.py", "value"]),
    ],
    ids=["run", "submit"],
)
def test_no_option_list_is_built_without_a_long_option(monkeypatch, call) -> None:
    built = []
    monkeypatch.setattr(hints, "run_option_flags", lambda: built.append(True) or ())
    assert call() == []
    assert built == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: hints.passthrough_warnings(["x.py", "--campaign", "c"]),
        lambda: hints.submit_passthrough_warnings(["bth", "run", "x.py", "--campaign", "c"]),
    ],
    ids=["run", "submit"],
)
def test_a_failing_hint_does_not_raise(monkeypatch, call) -> None:
    monkeypatch.setattr(hints, "run_option_flags", _boom)
    assert call() == []
