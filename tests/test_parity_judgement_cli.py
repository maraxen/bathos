"""``bth judgement`` commands (spec 261123 §10.2, WP14)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bathos.parity.judgement import (
    SCAFFOLD_RATIONALE,
    SCAFFOLD_WRONG_IF,
    JudgementRecord,
    judgement_template_text,
    load_judgement,
)
from bathos.parity.judgement_cli import judgement_add_cmd, judgement_show_cmd

VALID_TOML = """\
[judgement]
id = "jdg_0123456789abcdef"
step = "choose_metric"
subject = "record:rec-1/use:use-1"
choice = "spearman_rho >= 0.98"
rationale = "Rank agreement is what the selection depends on."
wrong_if = "top-10 overlap drops below 0.9 while rho stays above 0.98"
created_at = "2026-11-30T10:00:00+00:00"

[[judgement.alternatives]]
option = "max_abs_diff <= 1e-4"
why_set_aside = "too strict for float32"

[judgement.actor]
kind = "agent"
name = "specification-specialist"
session_id = "sess-1"
dispatch_id = "dsp_0000000000000001"
"""


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir()
    return root


def _write(tmp_path: Path, text: str, name: str = "judgement.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_template_is_printed_with_the_scaffold_text_and_is_refused_as_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    judgement_add_cmd("")
    out = capsys.readouterr().out
    assert SCAFFOLD_RATIONALE in out
    assert SCAFFOLD_WRONG_IF in out
    assert "jdg_<16 hex digits>" in out
    assert judgement_template_text() == out

    store = _store(tmp_path)
    template = _write(tmp_path, out, "template.toml")
    with pytest.raises(SystemExit):
        judgement_add_cmd(str(template), parity_store=str(store))


def test_add_records_a_valid_judgement_and_show_prints_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    judgement_add_cmd(str(_write(tmp_path, VALID_TOML)), parity_store=str(store))
    assert "recorded jdg_0123456789abcdef (choose_metric)" in capsys.readouterr().out

    loaded = load_judgement(store, "jdg_0123456789abcdef")
    assert isinstance(loaded, JudgementRecord)

    judgement_show_cmd("jdg_0123456789abcdef", parity_store=str(store))
    shown = json.loads(capsys.readouterr().out)
    assert shown["id"] == "jdg_0123456789abcdef"
    assert shown["actor"]["dispatch_id"] == "dsp_0000000000000001"


def test_add_with_a_transcript_records_its_hash_and_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    store = _store(tmp_path)
    transcript = tmp_path / "session.jsonl"
    transcript.write_bytes(b"session text\n")
    judgement_add_cmd(
        str(_write(tmp_path, VALID_TOML)),
        transcript=str(transcript),
        parity_store=str(store),
    )
    capsys.readouterr()
    rec = load_judgement(store, "jdg_0123456789abcdef")
    assert rec.trace["transcript_archive_sha256"] == hashlib.sha256(b"session text\n").hexdigest()
    assert rec.trace["transcript_source_path"] == str(transcript.resolve())


def test_missing_transcript_is_an_error_and_records_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(SystemExit):
        judgement_add_cmd(
            str(_write(tmp_path, VALID_TOML)),
            transcript=str(tmp_path / "absent.jsonl"),
            parity_store=str(store),
        )
    assert not (store / "judgements").exists()


def test_show_of_an_unknown_id_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        judgement_show_cmd("jdg_0123456789abcdef", parity_store=str(_store(tmp_path)))


def test_the_judgement_command_is_registered_on_the_bth_app() -> None:
    from bathos.cli_cyclopts import app

    assert "judgement" in {str(name) for name in app.resolved_commands()} or any(
        "judgement" in str(name) for name in app.resolved_commands()
    )
