"""WP19: sidecar `[parity] record` and `declaration` keys, and the `[provenance] anchor_timeout_s`
budget (spec 261123 §3.13, §7.3)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from bathos.sidecar import DEFAULT_ANCHOR_TIMEOUT_S, Sidecar, SidecarError, parse_sidecar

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
def test_malformed_parity_record_parses_for_display_and_is_an_invalid_binding(
    tmp_path: Path, bad: str
) -> None:
    # Same shape as the declaration's record_id (§3.2). Reading never raises on it (review item 5).
    path = _write_sidecar(tmp_path, f'\n[parity]\nrecord = {bad}\ndeclaration = "d.toml"\n')
    sc = parse_sidecar(path)
    assert sc.parity_record == "" and sc.parity_binding_error == "record_invalid"


def test_existing_parity_run_type_table_still_parses(tmp_path: Path) -> None:
    # Stored sidecars predate WP19: `[parity] run_type = "literature_parity"` is what
    # tests/test_outputs_remote_binding.py writes for an imported parity run. It must parse,
    # with no record binding.
    sc = parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\nrun_type = "literature_parity"\n'))
    assert sc.parity_record == "" and sc.parity_declaration == ""


def test_parity_table_without_record_is_not_a_binding(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\ndeclaration = "d.toml"\n'))
    assert sc.parity_record == ""


def test_record_without_declaration_parses_for_display_with_a_binding_error(tmp_path: Path) -> None:
    # A stored sidecar with `record` and no `declaration` must still read back (review item 5).
    sc = parse_sidecar(_write_sidecar(tmp_path, '\n[parity]\nrecord = "demo-record-v1"\n'))
    assert sc.parity_record == "demo-record-v1"
    assert (sc.parity_declaration, sc.parity_binding_error) == ("", "declaration_missing")


def test_absolute_declaration_path_is_a_binding_error_not_a_read_error(tmp_path: Path) -> None:
    text = '\n[parity]\nrecord = "demo-record-v1"\ndeclaration = "/etc/passwd"\n'
    sc = parse_sidecar(_write_sidecar(tmp_path, text))
    assert sc.parity_binding_error == "declaration_absolute"


def test_absolute_path_is_detected_after_stripping_whitespace(tmp_path: Path) -> None:
    # Review item 2: strip first. " /etc/passwd" must not slip past the absolute check.
    text = '\n[parity]\nrecord = "demo-record-v1"\ndeclaration = " /etc/passwd "\n'
    sc = parse_sidecar(_write_sidecar(tmp_path, text))
    assert sc.parity_binding_error == "declaration_absolute"
    assert sc.parity_declaration == "/etc/passwd"


def test_parse_records_the_sha_of_the_bytes_it_parsed(tmp_path: Path) -> None:
    # Review item 7: one read, and the status is computed from these same bytes.
    import hashlib

    path = _write_sidecar(tmp_path, _GOOD_PARITY)
    assert parse_sidecar(path).source_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def test_unknown_parity_key_warns_and_names_the_allowed_keys(tmp_path: Path, caplog) -> None:
    text = _GOOD_PARITY + 'mode = "confirmatory"\n'
    with caplog.at_level("WARNING"):
        sc = parse_sidecar(_write_sidecar(tmp_path, text))
    assert sc.parity_record == "aminx-ligandmpnn-score-v1"
    assert (
        "allowed keys: allow_child_version_skew, comparison_kind, corpus_file, declaration, inputs, layer_under_test, min_parity_ring, oracle, record, regime, required_capabilities"
        in caplog.text
    )


def test_anchor_budget_defaults_to_ten_seconds(tmp_path: Path) -> None:
    assert (
        parse_sidecar(_write_sidecar(tmp_path)).anchor_timeout_s == DEFAULT_ANCHOR_TIMEOUT_S == 10.0
    )


def test_anchor_budget_is_read_from_provenance(tmp_path: Path) -> None:
    sc = parse_sidecar(_write_sidecar(tmp_path, "\n[provenance]\nanchor_timeout_s = 2.5\n"))
    assert sc.anchor_timeout_s == 2.5


@pytest.mark.parametrize("bad", ["0", "-1", "601", '"ten"', "true"])
def test_invalid_anchor_budget_warns_and_uses_the_default(tmp_path: Path, bad: str, caplog) -> None:
    # Reading must not fail on a budget (review item 5): the default applies, with a warning.
    path = _write_sidecar(tmp_path, f"\n[provenance]\nanchor_timeout_s = {bad}\n")
    with caplog.at_level("WARNING"):
        sc = parse_sidecar(path)
    assert sc.anchor_timeout_s == DEFAULT_ANCHOR_TIMEOUT_S
    assert "anchor_timeout_s" in caplog.text


def test_malformed_toml_still_raises(tmp_path: Path) -> None:
    with pytest.raises(SidecarError):
        parse_sidecar(_write_sidecar(tmp_path, "\n[parity\nrecord = \n"))


def test_parity_regime_parses_without_triggering_ring1_binding(tmp_path: Path) -> None:
    path = _write_sidecar(
        tmp_path,
        """
[parity.regime]
multichain = true
scored_scope = "designable_only"
decoding_order = ["random", "sequential"]
device = "gpu"
temperature = 0.1
""",
    )
    sc = parse_sidecar(path)
    assert sc.parity_regime_error == ""
    assert sc.parity_regime == {
        "multichain": True,
        "scored_scope": "designable_only",
        "decoding_order": ["random", "sequential"],
        "device": "gpu",
        "temperature": 0.1,
    }
    # [parity.regime] alone must not trigger Ring 1 parity_record / parity_binding_error gates.
    assert sc.parity_record == ""
    assert sc.parity_binding_error == ""

    round_tripped = Sidecar.from_declaration(sc.to_declaration())
    assert round_tripped.parity_regime == sc.parity_regime
    assert round_tripped.parity_regime_error == ""


@pytest.mark.parametrize(
    "bad_block",
    [
        '\n[parity]\nregime = "not_a_table"\n',
        '\n[parity.regime]\ndecoding_order = []\n',
        '\n[parity.regime]\nnested = { a = 1 }\n',
        '\n[parity.regime]\ntemperature = nan\n',
    ],
)
def test_parity_regime_lenient_parse_records_error_without_raising(
    tmp_path: Path,
    bad_block: str,
) -> None:
    path = _write_sidecar(tmp_path, bad_block)
    sc = parse_sidecar(path)
    assert sc.parity_regime == {}
    assert sc.parity_regime_error != ""
    round_tripped = Sidecar.from_declaration(sc.to_declaration())
    assert round_tripped.parity_regime_error == sc.parity_regime_error

