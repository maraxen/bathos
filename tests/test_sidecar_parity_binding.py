"""WP19: sidecar `[parity] record` and `declaration` keys, and the `[provenance] anchor_timeout_s`
budget (spec 261123 §3.13, §7.3)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from bathos.sidecar import DEFAULT_ANCHOR_TIMEOUT_S, SidecarError, parse_sidecar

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

_GOOD_PARITY = (
    '\n[parity]\nrecord = "aminx-ligandmpnn-score-v1"\ndeclaration = "decl/aminx.parity.bth.toml"\n'
)


def _write_sidecar(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "s.bth.toml"
    path.write_text(_BASE_SIDECAR + extra, encoding="utf-8")
    return path


def test_parity_record_and_declaration_are_parsed(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path, _GOOD_PARITY))
    assert sc.parity_record == "aminx-ligandmpnn-score-v1"
    assert sc.parity_declaration == "decl/aminx.parity.bth.toml"


def test_sidecar_without_parity_table_has_no_binding(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path))
    assert sc.parity_record == "" and sc.parity_declaration == ""


@pytest.mark.parametrize("bad", ['"../escape"', '"A-UPPER"', '"x"', '""', "7"])
def test_malformed_parity_record_is_rejected(tmp_path: Path, bad: str) -> None:
    # Same shape as the declaration's record_id (§3.2): ^[a-z0-9][a-z0-9._-]{2,80}$.
    path = _write_sidecar(tmp_path, f'\n[parity]\nrecord = {bad}\ndeclaration = "d.toml"\n')
    with pytest.raises(SidecarError):
        parse_sidecar(path)


def test_existing_parity_run_type_table_still_parses(tmp_path: Path) -> None:
    # Stored sidecars predate WP19: `[parity] run_type = "literature_parity"` is what
    # tests/test_outputs_remote_binding.py writes for an imported parity run. It must parse,
    # with no record binding.
    sc = parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\nrun_type = "literature_parity"\n'))
    assert sc.parity_record == "" and sc.parity_declaration == ""


def test_parity_table_without_record_is_not_a_binding(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\ndeclaration = "d.toml"\n'))
    assert sc.parity_record == ""


def test_record_without_declaration_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SidecarError, match="declaration is required"):
        parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\nrecord = "demo-record-v1"\n'))


def test_absolute_declaration_path_is_rejected(tmp_path: Path) -> None:
    text = '\n[parity]\nrecord = "demo-record-v1"\ndeclaration = "/etc/passwd"\n'
    with pytest.raises(SidecarError, match="relative to the sidecar"):
        parse_sidecar(_write_sidecar(tmp_path, text))


def test_unknown_parity_key_warns_and_names_the_allowed_keys(tmp_path: Path, caplog) -> None:
    text = _GOOD_PARITY + 'mode = "confirmatory"\n'
    with caplog.at_level("WARNING"):
        sc = parse_sidecar(_write_sidecar(tmp_path, text))
    assert sc.parity_record == "aminx-ligandmpnn-score-v1"
    assert "allowed keys: declaration, record" in caplog.text


def test_anchor_budget_defaults_to_ten_seconds(tmp_path: Path) -> None:
    assert (
        parse_sidecar(_write_sidecar(tmp_path)).anchor_timeout_s == DEFAULT_ANCHOR_TIMEOUT_S == 10.0
    )


def test_anchor_budget_is_read_from_provenance(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path, "\n[provenance]\nanchor_timeout_s = 2.5\n"))
    assert sc.anchor_timeout_s == 2.5


@pytest.mark.parametrize("bad", ["0", "-1", "601", '"ten"', "true"])
def test_invalid_anchor_budget_is_rejected(tmp_path: Path, bad: str) -> None:
    path = _write_sidecar(tmp_path, f"\n[provenance]\nanchor_timeout_s = {bad}\n")
    with pytest.raises(SidecarError, match="anchor_timeout_s"):
        parse_sidecar(path)
