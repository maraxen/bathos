"""WP19: sidecar `[parity] record` key and run-start declaration anchoring (spec 261123 §7.3, §3.17)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from bathos.sidecar import SidecarError, parse_sidecar

_BASE_SIDECAR = textwrap.dedent(
    """\
    [experiment]
    stage_name = "exploration"
    hypothesis = "anchoring fixture"

    [outcomes.ok]
    condition = "score > 0"
    decision = "keep"
    """
)


def _write_sidecar(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "s.bth.toml"
    path.write_text(_BASE_SIDECAR + extra, encoding="utf-8")
    return path


def test_sidecar_parity_record_is_parsed(tmp_path: Path) -> None:
    path = _write_sidecar(tmp_path, '\n[parity]\nrecord = "aminx-ligandmpnn-score-v1"\n')
    assert parse_sidecar(path).parity_record == "aminx-ligandmpnn-score-v1"


def test_sidecar_without_parity_table_has_no_record(tmp_path: Path) -> None:
    # Ordinary sidecars keep the field empty: nothing about parity applies to them.
    assert parse_sidecar(_write_sidecar(tmp_path)).parity_record == ""


@pytest.mark.parametrize("bad", ['"../escape"', '"A-UPPER"', '"x"', '""'])
def test_malformed_parity_record_is_rejected(tmp_path: Path, bad: str) -> None:
    # Same shape as the declaration's record_id (§3.2): ^[a-z0-9][a-z0-9._-]{2,80}$.
    path = _write_sidecar(tmp_path, f"\n[parity]\nrecord = {bad}\n")
    with pytest.raises(SidecarError):
        parse_sidecar(path)


def test_parity_table_without_record_is_rejected(tmp_path: Path) -> None:
    path = _write_sidecar(tmp_path, "\n[parity]\n")
    with pytest.raises(SidecarError):
        parse_sidecar(path)
