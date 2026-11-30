"""Shadow pre-commit check: judgement-bearing blocks without a judgement_id (spec WP14, §3.6-3.10)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bathos.parity.judgement_check import judgement_shadow_flags
from bathos.parity.judgement_cli import judgement_check_cmd


def test_use_without_judgement_id_is_flagged() -> None:
    flags = judgement_shadow_flags({"use": [{"kind": "bitwise"}, {"judgement_id": "jdg_0123456789abcdef"}]})
    assert [f["path"] for f in flags] == ["use[0]"]


def test_blank_judgement_id_counts_as_missing() -> None:
    flags = judgement_shadow_flags({"use": [{"judgement_id": "   "}]})
    assert [f["path"] for f in flags] == ["use[0]"]


def test_waiver_without_judgement_id_is_flagged() -> None:
    flags = judgement_shadow_flags({"waiver": [{"reason_code": "out_of_scope"}]})
    assert [f["path"] for f in flags] == ["waiver[0]"]


def test_owner_stated_tolerance_without_judgement_id_is_flagged() -> None:
    flags = judgement_shadow_flags({"tolerance": [{"basis": "owner_stated", "judgement_id": ""}]})
    assert [f["path"] for f in flags] == ["tolerance[0]"]


def test_other_tolerance_bases_are_not_flagged() -> None:
    assert judgement_shadow_flags({"tolerance": [{"basis": "upstream_f64"}]}) == []


def test_clean_declaration_has_no_flags() -> None:
    decl = {
        "use": [{"judgement_id": "jdg_0123456789abcdef"}],
        "waiver": [{"judgement_id": "jdg_1111111111111111"}],
        "tolerance": [{"basis": "owner_stated", "judgement_id": "jdg_2222222222222222"}],
    }
    assert judgement_shadow_flags(decl) == []


def test_check_command_reports_and_never_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    decl = tmp_path / "x.parity.bth.toml"
    decl.write_text('[[use]]\nkind = "bitwise"\n', encoding="utf-8")
    judgement_check_cmd(str(decl), json_out=True)  # must not raise SystemExit (shadow)
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["shadow"] is True
    assert payload["flags"][0]["path"] == "use[0]"


def test_check_command_text_output_names_the_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    decl = tmp_path / "x.parity.bth.toml"
    decl.write_text('[[waiver]]\nreason_code = "out_of_scope"\n', encoding="utf-8")
    judgement_check_cmd(str(decl))
    out = capsys.readouterr().out
    assert "SHADOW FLAG waiver[0]" in out
    assert "does not block" in out


def test_table_form_use_is_read_like_the_array_form() -> None:
    flags = judgement_shadow_flags({"use": {"kind": "bitwise"}})
    assert [f["path"] for f in flags] == ["use"]
    assert judgement_shadow_flags({"use": {"judgement_id": "jdg_0123456789abcdef"}}) == []


def test_a_block_that_is_not_a_table_is_flagged() -> None:
    flags = judgement_shadow_flags({"use": ["bitwise"]})
    assert [f["path"] for f in flags] == ["use[0]"]
    assert "not a table" in flags[0]["message"]


def test_unreadable_declaration_exits_zero_with_the_problem_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "broken.parity.bth.toml"
    broken.write_text('[[use\nkind = "bitwise"\n', encoding="utf-8")
    judgement_check_cmd(str(broken))  # advisory: must return, not raise SystemExit
    out = capsys.readouterr().out
    assert "ADVISORY" in out
    assert "could not be read" in out


def test_missing_declaration_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    judgement_check_cmd(str(tmp_path / "absent.parity.bth.toml"), json_out=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["readable"] is False
    assert payload["flags"] == []
