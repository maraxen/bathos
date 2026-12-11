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
CLAIM_TEXT = re.compile(r'claim_text="(?:[^"\\]|\\.)*"')


def _has_word(text: str) -> bool:
    """AC-8.4 test: the whole-word regex outside delimited claim_text fields."""
    return WORD.search(CLAIM_TEXT.sub("", text)) is not None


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


def _write_mode_state(directory: Path, feature: str, stage: str) -> None:
    from bathos.parity.gate_ladder import render_gate_mode_state_template

    text = render_gate_mode_state_template(
        feature,
        description=f"{feature} test record",
        enforcer_symbol="tests/test_cleanroom_claim.py::test_refusal_is_the_same_at_shadow_advisory_enforce",
        threshold_basis="test basis",
        current_stage=stage,
        target_stage="advisory",
    )
    (directory / f"{feature}.toml").write_text(text, encoding="utf-8")


def _claim_file(confounds: list[dict[str, Any]], tmp_path: Path, sha: str = "a" * 64) -> Any:
    return claim_mod.ClaimFile(
        headline="h",
        kill_condition="k",
        kill_condition_satisfiable_by_null=False,
        regime=None,
        hypotheses=[{"id": "H1", "label": "one"}, {"id": "H2", "label": "two"}],
        assumptions=[],
        confounds=confounds,
        discriminability=[],
        union_gate_clauses=[],
        path=tmp_path / "claim.bth.toml",
        sha256=sha,
    )


def _campaign_db(claim_sha: str | None) -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(":memory:")
    db.execute("CREATE TABLE campaigns (id VARCHAR, claim_path VARCHAR, claim_sha256 VARCHAR)")
    db.execute("INSERT INTO campaigns VALUES ('camp1', 'claim.bth.toml', ?)", [claim_sha])
    return db


def _cr_lines(res: Any) -> list[str]:
    return [e.message for e in res.errors] + [str(i) for i in res.infos]


@pytest.mark.parametrize("confound", [c for c in FIVE_MAPPINGS if "reference_parity" not in c])
def test_validate_claim_refuses_confound_level_assertion_without_reference_parity(
    confound: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bathos.parity.store as store_mod

    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("no parity run is cited, so the store must not be resolved")

    monkeypatch.setattr(store_mod, "resolve_parity_store", boom)
    res = claim_mod.validate_claim(_claim_file([{"id": "C", **confound}], tmp_path))
    errs = [e.message for e in res.errors if "no_assessment" in e.message]
    assert errs, _cr_lines(res)
    assert errs[0].startswith(cc.LINE_NOT_EVIDENCED)
    assert any(cc.LINE_NOT_EVIDENCED in str(i) for i in res.infos), _cr_lines(res)
    assert res.ok is False


def test_validate_claim_refuses_reference_parity_assertion_without_run_id(tmp_path: Path) -> None:
    res = claim_mod.validate_claim(
        _claim_file([{"id": "C", "reference_parity": {"independent": True}}], tmp_path)
    )
    assert any("no_assessment" in str(e) for e in res.errors), _cr_lines(res)


def test_validate_claim_refuses_assertion_when_db_is_none(tmp_path: Path) -> None:
    res = claim_mod.validate_claim(
        _claim_file(
            [{"id": "C", "reference_parity": {"independent": True, "parity_run_id": "abc"}}],
            tmp_path,
        )
    )
    assert any("no_assessment" in str(e) for e in res.errors), _cr_lines(res)


def test_validate_claim_registered_means_this_claim(tmp_path: Path) -> None:
    confound = [{"id": "C", "independent": True}]
    same = claim_mod.validate_claim(
        _claim_file(confound, tmp_path, sha="a" * 64),
        db=_campaign_db("a" * 64),
        campaign_id="camp1",
    )
    assert any("legacy_claim_unassessed" in str(e) for e in same.errors), _cr_lines(same)
    other = claim_mod.validate_claim(
        _claim_file(confound, tmp_path, sha="b" * 64),
        db=_campaign_db("a" * 64),
        campaign_id="camp1",
    )
    assert any("no_assessment" in str(e) for e in other.errors), _cr_lines(other)
    assert not any("legacy_claim_unassessed" in str(e) for e in other.errors)
    fresh = claim_mod.validate_claim(
        _claim_file(confound, tmp_path, sha="b" * 64), db=_campaign_db(None), campaign_id="camp1"
    )
    assert any("no_assessment" in str(e) for e in fresh.errors)


def test_validate_claim_renders_author_label_as_claim_text_field(tmp_path: Path) -> None:
    label = 'an independent "check"'
    res = claim_mod.validate_claim(
        _claim_file([{"id": "C", "label": label, "clean_room": True}], tmp_path)
    )
    cr = [
        t
        for t in _cr_lines(res)
        if t.startswith(("independence:", "refusal:", "finding:")) or "no_assessment" in t
    ]
    assert cr
    for t in cr:
        assert not _has_word(t), t
    assert any('claim_text="an independent \\"check\\""' in t for t in cr), cr


def test_every_refusal_error_starts_with_the_fixed_line(store: Path) -> None:
    for meta in ({}, _meta(), _meta(record_id="")):
        errs, _notes = _check_port_provenance_for_claim(meta, _claim(), "run1")
        assert errs and all(e.startswith(cc.LINE_NOT_EVIDENCED) for e in errs), errs
    for registered in (False, True):
        chk = check_independence_claim(_meta(), "r", project_root=None, registered=registered)
        assert cc.refusal_error(chk, "r").startswith(cc.LINE_NOT_EVIDENCED)
    unavailable = cc.IndependenceCheck(True, "cleanroom_store_unavailable", (), (), "x")
    assert cc.refusal_error(unavailable, "r").startswith(cc.LINE_NOT_EVIDENCED)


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
        assert not _has_word(t), t
    # the scrub covers store detail text that is not ours
    scrubbed = cc.refusal_error(
        cc.IndependenceCheck(True, "cleanroom_store_unavailable", (), (), "an independent path"),
        "r",
    )
    assert not _has_word(scrubbed)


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
    store: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str
) -> None:
    """The check has no mode-state argument, so identity is asserted across three project roots.

    Each root holds a `parity.clean_room_hook` mode-state file at a different stage. The loaders
    are patched to raise, which proves the check does not read the stage at all.
    """
    import bathos.parity.gate_ladder as gl

    root = tmp_path / f"root_{stage}"
    root.mkdir()
    _write_mode_state(root, "parity.clean_room_hook", stage)
    stages, unconfigured = gl.load_cleanroom_gate_stages(root)
    assert stages["clean_room_hook"] == stage and "clean_room_hook" not in unconfigured

    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("the clean-room claim check must not read the gate stage")

    monkeypatch.setattr(gl, "load_parity_gate_stages", boom)
    monkeypatch.setattr(gl, "load_cleanroom_gate_stages", boom)
    results = {
        stage: check_independence_claim(_meta(), "run1", project_root=root),
        "errs": _check_port_provenance_for_claim(_meta(), _claim(), "run1", project_root=root),
    }
    chk = results[stage]
    assert (chk.refused, chk.code) == (True, "no_assessment")
    assert chk == check_independence_claim(_meta(), "run1", project_root=None)
    assert results["errs"] == _check_port_provenance_for_claim(_meta(), _claim(), "run1")
    assert any("no_assessment" in e for e in results["errs"][0])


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
    assert _claim_is_registered(db, "c1", "abc") is True
    assert _claim_is_registered(db, "c1", "other") is False
    assert _claim_is_registered(db, "c2", "abc") is False
    assert _claim_is_registered(db, "c3", "") is False
    assert _claim_is_registered(db, "missing", "abc") is False
    assert _claim_is_registered(db, None, "abc") is False
    assert _claim_is_registered(None, "c1", "abc") is False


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


def test_parity_confound_check_reports_confound_without_reference_parity(tmp_path: Path) -> None:
    path = tmp_path / "claim.bth.toml"
    path.write_text(
        '[claim]\nheadline = "h"\nkill_condition = "k"\nkill_condition_satisfiable_by_null = false\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n[[hypotheses]]\nid = "H2"\nlabel = "m"\n'
        '[[confounds]]\nid = "C"\nlabel = "plain"\nindependent = true\n'
        '[[confounds]]\nid = "D"\nlabel = "quiet"\n',
        encoding="utf-8",
    )
    got = claim_mod.parity_confound_check(path, db=None)["confounds"]
    assert [c["id"] for c in got] == ["C"]
    assert got[0]["status"] == "uncontrolled"
    assert got[0]["clean_room_lines"][0] == cc.LINE_NOT_EVIDENCED
    assert got[0]["port_provenance_errors"][0].startswith(cc.LINE_NOT_EVIDENCED)
    assert all(not _has_word(t) for t in got[0]["port_provenance_errors"])


def test_parity_confound_check_refuses_asserting_confound_when_no_run_is_checked(
    tmp_path: Path,
) -> None:
    path = tmp_path / "claim.bth.toml"
    path.write_text(
        '[claim]\nheadline = "h"\nkill_condition = "k"\nkill_condition_satisfiable_by_null = false\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n[[hypotheses]]\nid = "H2"\nlabel = "m"\n'
        '[[confounds]]\nid = "C"\nlabel = "plain"\n[confounds.reference_parity]\nclean_room = true\n',
        encoding="utf-8",
    )
    got = claim_mod.parity_confound_check(path, db=None)["confounds"][0]
    assert got["port_provenance_errors"][0].startswith(cc.LINE_NOT_EVIDENCED)
