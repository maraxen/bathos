# ruff: noqa: ARG001
"""Task 7 (clean-room evidence, first slice): claim refusal without an assessment (AC-8.6, AC-8.4)."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

import bathos.claim as claim_mod
from bathos.claim import _check_port_provenance_for_claim, _claim_is_registered
from bathos.parity import cleanroom_claim as cc
from bathos.parity.cleanroom_claim import (
    KIND_CLEANROOM_ASSESSMENT,
    check_independence_claim,
    claims_independence,
    label_without_claim,
)
from bathos.parity.ledger import append_entry
from bathos.sidecar import parse_sidecar

# AC-8.4: whole-word regex over every output line and error outside a quoted claim_text field.
WORD = re.compile(r"(?<![A-Za-z0-9_])independent(?![A-Za-z0-9_])")
SHA = "0" * 64
EXISTING_NOTE = "parity proves behaviour, never independence"

FIVE_MAPPINGS = [
    {"reference_parity": {"independent": True}},
    {"reference_parity": {"clean_room": True}},
    {"reference_parity": {"claims_independence": True}},
    {"independent": True},
    {"clean_room": True},
]


def _claim() -> dict[str, Any]:
    return {"id": "C_ref", "reference_parity": {"independent": True}}


def _meta(*, record_id: str = "rec-a", module_ids: list[str] | None = None) -> dict[str, Any]:
    pp: dict[str, Any] = {"upstream": "upstream/x", "relationship": "clean_room"}
    if record_id:
        pp["cleanroom_record_id"] = record_id
    if module_ids is not None:
        pp["modules"] = [
            {
                "module": f"m{i}",
                "upstream": "upstream/x",
                "relationship": "clean_room",
                **({"cleanroom_record_id": rid} if rid else {}),
            }
            for i, rid in enumerate(module_ids)
        ]
    return {"port_provenance": pp}


def _add(store: Path, kind: str = "declaration", record_id: str = "rec-other") -> None:
    append_entry(
        store, kind=kind, record_id=record_id, declaration_sha256=SHA, pair_key="[]", payload={}
    )


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "parity_store"
    root.mkdir()
    monkeypatch.setenv("BTH_PARITY_STORE", str(root))
    return root


def _all_text(errs: list[str], notes: list[str]) -> list[str]:
    return [*errs, *notes]


@pytest.mark.parametrize("confound", FIVE_MAPPINGS)
def test_claims_independence_true_for_each_key(confound: dict[str, Any]) -> None:
    assert claims_independence(confound) is True


@pytest.mark.parametrize(
    "confound",
    [
        {},
        {"reference_parity": {}},
        {"reference_parity": "not a mapping"},
        {"reference_parity": {"independent": False, "clean_room": None}},
        {"independent": False},
    ],
)
def test_claims_independence_false_otherwise(confound: dict[str, Any]) -> None:
    assert claims_independence(confound) is False


def test_predicate_is_the_one_claim_py_uses() -> None:
    tree = ast.parse(Path(claim_mod.__file__).read_text(encoding="utf-8"))
    keys = {"independent", "clean_room", "claims_independence"}
    second_tests = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "get"
        and n.args
        and isinstance(n.args[0], ast.Constant)
        and n.args[0].value in keys
    ]
    assert second_tests == [], f"claim.py reads the predicate keys itself at lines {second_tests}"
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "claims_independence" in names


def test_run_without_port_provenance_refused_no_assessment(store: Path) -> None:
    errs, notes = _check_port_provenance_for_claim({}, _claim(), "run1")
    assert any("no_assessment" in e for e in errs)
    assert notes[0] == cc.LINE_NOT_EVIDENCED


def test_port_provenance_with_no_entry_refused(store: Path) -> None:
    errs, _ = _check_port_provenance_for_claim(
        {"port_provenance": {"cleanroom_record_id": "r"}}, _claim(), "run1"
    )
    assert any("no_assessment" in e for e in errs)


def test_run_without_cleanroom_record_id_refused(store: Path) -> None:
    errs, _ = _check_port_provenance_for_claim(_meta(record_id=""), _claim(), "run1")
    assert any("no_assessment" in e for e in errs)


def test_one_module_without_record_id_refused(store: Path) -> None:
    meta = _meta(record_id="", module_ids=["rec-a", ""])
    errs, _ = _check_port_provenance_for_claim(meta, _claim(), "run1")
    assert any("no_assessment" in e for e in errs)


def test_record_id_not_in_store_refused(store: Path) -> None:
    _add(store, record_id="rec-other")
    chk = check_independence_claim(_meta(record_id="rec-missing"), "run1", project_root=None)
    assert chk.refused and chk.code == "no_assessment"


def test_stored_assessment_entry_is_not_trusted_yet(store: Path) -> None:
    _add(store, kind=KIND_CLEANROOM_ASSESSMENT, record_id="rec-a")
    chk = check_independence_claim(_meta(), "run1", project_root=None)
    assert chk.refused and chk.code == "no_assessment"


def test_store_unresolved_refused_store_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    chk = check_independence_claim(_meta(), "run1", project_root=None)
    assert chk.refused and chk.code == "cleanroom_store_unavailable"
    errs, _ = _check_port_provenance_for_claim(_meta(), _claim(), "run1")
    assert any("cleanroom_store_unavailable" in e for e in errs)


def test_broken_ledger_chain_refused_store_unavailable(store: Path) -> None:
    _add(store)
    _add(store)
    first = sorted((store / "ledger").glob("entry_*.parquet"))[0]
    first.unlink()
    chk = check_independence_claim(_meta(), "run1", project_root=None)
    assert chk.refused and chk.code == "cleanroom_store_unavailable"
    assert "verification" in chk.detail


def test_non_independence_claim_never_resolves_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import bathos.parity.store as store_mod

    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("resolve_parity_store must not be called")

    monkeypatch.setattr(store_mod, "resolve_parity_store", boom)
    plain = {"id": "C", "reference_parity": {"upstream_revision": "abc"}}
    errs, notes = _check_port_provenance_for_claim(_meta(), plain, "run1")
    assert errs == []
    # label present, claim silent: a finding, not a refusal
    assert cc.LINE_NOT_CLAIMED in notes


def test_output_has_no_whole_word_independent(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    texts: list[str] = []
    for meta in (_meta(), {}, _meta(record_id=""), _meta(record_id="r", module_ids=["r", ""])):
        errs, notes = _check_port_provenance_for_claim(meta, _claim(), "run1")
        texts += _all_text(errs, notes)
    monkeypatch.setenv("BTH_PARITY_STORE", "none")
    errs, notes = _check_port_provenance_for_claim(_meta(), _claim(), "run1")
    texts += _all_text(errs, notes)
    registered, _ = (check_independence_claim(_meta(), "r", project_root=None, registered=True), 0)
    texts += list(registered.lines) + [cc.refusal_error(registered, "r")]
    assert texts
    for t in texts:
        assert WORD.search(t) is None, t
    # the scrub covers store detail text that is not ours
    scrubbed = cc.refusal_error(
        cc.IndependenceCheck(True, "cleanroom_store_unavailable", (), (), "an independent path"),
        "r",
    )
    assert WORD.search(scrubbed) is None


def test_first_line_is_not_evidenced(store: Path) -> None:
    chk = check_independence_claim(_meta(), "run1", project_root=None)
    assert chk.lines[0] == "independence: not evidenced"


def test_module_entry_record_id_overrides_top_level() -> None:
    meta = _meta(record_id="top", module_ids=["own", ""])
    got = [rid for _e, rid in cc.port_provenance_entries(meta)]
    assert got == ["top", "own", "top"]


def test_run_metadata_carries_cleanroom_record_id() -> None:
    """The runner copies the id from the sidecar into run metadata (CR-8 run-to-record mapping)."""
    from types import SimpleNamespace

    from bathos.runner import _sidecar_port_provenance_dict

    module = SimpleNamespace(
        module="pkg.a", upstream="up", relationship="clean_room", cleanroom_record_id="own"
    )
    pp = SimpleNamespace(
        module="",
        upstream="up",
        relationship="clean_room",
        cleanroom_record_id="top",
        modules=(module,),
    )
    out = _sidecar_port_provenance_dict(SimpleNamespace(port_provenance=pp))  # type: ignore[arg-type]
    assert out is not None
    assert out["cleanroom_record_id"] == "top"
    assert out["modules"][0]["cleanroom_record_id"] == "own"
    assert [rid for _e, rid in cc.port_provenance_entries({"port_provenance": out})] == [
        "top",
        "own",
    ]


def test_top_level_record_id_alone_applies_without_module_entries() -> None:
    assert [rid for _e, rid in cc.port_provenance_entries(_meta(record_id="top"))] == ["top"]
    # a block with only a record id and no upstream/relationship yields no entry
    assert cc.port_provenance_entries({"port_provenance": {"cleanroom_record_id": "top"}}) == []


def test_registered_claim_refused_with_legacy_claim_unassessed(store: Path) -> None:
    chk = check_independence_claim(_meta(), "run1", project_root=None, registered=True)
    assert chk.refused and chk.code == "legacy_claim_unassessed"
    assert "legacy_claim_unassessed" in cc.refusal_error(chk, "run1")
    assert "no_assessment" not in cc.refusal_error(chk, "run1")
    assert chk.lines[0] == "independence: not evidenced"


def test_clean_room_label_without_claim_gives_finding_not_error(store: Path) -> None:
    plain = {"id": "C", "reference_parity": {}}
    errs, notes = _check_port_provenance_for_claim(_meta(), plain, "run1")
    assert errs == []
    assert notes[0] == EXISTING_NOTE
    assert cc.LINE_NOT_CLAIMED in notes
    assert any(cc.FINDING_LABEL_NOT_CLAIMED in n for n in notes)
    assert label_without_claim(_meta())
    vendored = {"port_provenance": {"upstream": "u", "relationship": "vendored"}}
    assert not label_without_claim(vendored)
    errs, notes = _check_port_provenance_for_claim(vendored, plain, "run1")
    assert notes == [EXISTING_NOTE]


def test_existing_note_stays_first(store: Path) -> None:
    errs, notes = _check_port_provenance_for_claim(_meta(), _claim(), "run1")
    assert notes[0] == EXISTING_NOTE
    assert notes[1] == cc.LINE_NOT_EVIDENCED
    assert errs  # refused


@pytest.mark.parametrize("stage", ["shadow", "advisory", "enforce"])
def test_refusal_is_the_same_at_shadow_advisory_enforce(
    store: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import bathos.parity.gate_ladder as gl

    calls: list[Any] = []

    def fake(*a: Any, **k: Any) -> dict[str, str]:
        calls.append(1)
        return {"clean_room_hook": stage}

    monkeypatch.setattr(gl, "load_parity_gate_stages", fake)
    chk = check_independence_claim(_meta(), "run1", project_root=None)
    assert (chk.refused, chk.code) == (True, "no_assessment")
    assert calls == []  # the stage is never consulted in this slice


def test_existing_independence_errors_unchanged(store: Path) -> None:
    meta = {
        "port_provenance": {"upstream": "u", "relationship": "ported", "read_upstream_source": True}
    }
    errs, notes = _check_port_provenance_for_claim(meta, _claim(), "run1")
    assert any("parity proves behaviour, never independence" in e for e in errs)
    assert notes[0] == EXISTING_NOTE


def test_non_independence_claim_unchanged_without_label() -> None:
    meta = {"port_provenance": {"upstream": "u", "relationship": "ported", "revision": "r1"}}
    plain = {"id": "C", "reference_parity": {"upstream_revision": "r2"}}
    errs, notes = _check_port_provenance_for_claim(meta, plain, "run1")
    assert len(errs) == 1 and "revision mismatch" in errs[0]
    assert notes == [EXISTING_NOTE]
    assert _check_port_provenance_for_claim({}, plain, "run1") == ([], [])


def test_claim_is_registered_reads_the_campaign_register() -> None:
    db = duckdb.connect(":memory:")
    db.execute("CREATE TABLE campaigns (id VARCHAR, claim_path VARCHAR, claim_sha256 VARCHAR)")
    db.execute(
        "INSERT INTO campaigns VALUES ('c1', '.bth/claims/a.toml', 'abc'), ('c2', NULL, NULL), ('c3', '', '')"
    )
    assert _claim_is_registered(db, "c1") is True
    assert _claim_is_registered(db, "c2") is False
    assert _claim_is_registered(db, "c3") is False
    assert _claim_is_registered(db, "missing") is False
    assert _claim_is_registered(db, None) is False
    assert _claim_is_registered(None, "c1") is False


def test_sidecar_parses_cleanroom_record_id(tmp_path: Path) -> None:
    sc = tmp_path / "s.bth.toml"
    sc.write_text(
        '[experiment]\nhypothesis = "h"\n[outcomes.pass]\ncondition = "x > 0"\ndecision = "go"\n'
        '[result_schema]\nx = "float"\n'
        '[port_provenance]\nupstream = "u"\nrelationship = "clean_room"\ncleanroom_record_id = "top"\n'
        '[[port_provenance.modules]]\nmodule = "m"\nupstream = "u"\nrelationship = "clean_room"\n'
        'cleanroom_record_id = "own"\n',
        encoding="utf-8",
    )
    pp = parse_sidecar(sc).port_provenance
    assert pp is not None
    assert pp.cleanroom_record_id == "top"
    assert pp.modules[0].cleanroom_record_id == "own"
    assert pp.unknown_keys == ()
