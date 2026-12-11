"""Re-review gaps in the clean-room claim refusal (spec 261209 D11, AC-8.4, AC-8.6).

Covers: registration refuses an independence claim; validate_claim refuses on the ambiguous,
not-compacted and scope-error branches; the fixed line is first; labels never leak the claimed word
outside a claim_text field; false-ish strings do not assert; a non-mapping reference_parity is a
validation error; `bth campaign conclude` prints the refusal in every mode.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

import bathos.claim as claim_mod
from bathos.campaigns import CampaignError
from bathos.parity import cleanroom_claim as cc
from bathos.parity.cleanroom_claim import claims_independence, with_claim_text

WORD = re.compile(r"(?<![A-Za-z0-9_])independent(?![A-Za-z0-9_])")
CLAIM_TEXT = re.compile(r'claim_text="(?:[^"\\]|\\.)*"')

FIVE_MAPPINGS = [
    {"reference_parity": {"independent": True}},
    {"reference_parity": {"clean_room": True}},
    {"reference_parity": {"claims_independence": True}},
    {"independent": True},
    {"clean_room": True},
]


def _has_word(text: str) -> bool:
    return WORD.search(CLAIM_TEXT.sub("", text)) is not None


def _claim_toml(confound_toml: str) -> str:
    return (
        '[claim]\nheadline = "h"\nkill_condition = "k"\n'
        "kill_condition_satisfiable_by_null = false\n"
        '[[hypotheses]]\nid = "H_primary"\nlabel = "p"\n'
        '[[hypotheses]]\nid = "H_null"\nlabel = "n"\n'
        "[[claim.discriminability]]\n"
        'hypothesis_a = "H_primary"\nhypothesis_b = "H_null"\n'
        'planned_run_label = "main"\npredicted_outcome = "discriminates"\n'
        "[claim.union_gate]\n" + confound_toml
    )


def _claim_file(confounds: list[dict[str, Any]], tmp_path: Path) -> Any:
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
        sha256="a" * 64,
    )


@pytest.fixture
def db(tmp_path: Path):
    con = duckdb.connect(str(tmp_path / "t.db"))
    con.execute(
        """CREATE TABLE campaigns (
            id TEXT PRIMARY KEY, project_slug TEXT NOT NULL, name TEXT NOT NULL,
            mode TEXT NOT NULL, question TEXT, hypothesis TEXT, status TEXT NOT NULL,
            started_at TEXT NOT NULL, concluded_at TEXT, conclusion TEXT, outcome_label TEXT,
            parent_campaign_id TEXT, stopping_threshold REAL, claim_path TEXT,
            claim_sha256 TEXT, claim_mode TEXT, negative_check TEXT)"""
    )
    con.execute(
        """CREATE TABLE runs (id TEXT PRIMARY KEY, campaign_id TEXT, claim_discriminates TEXT,
            outcome TEXT, metadata TEXT, parity_run_type TEXT)"""
    )
    yield con
    con.close()


def _add_campaign(db: Any, mode: str = "confirmation") -> str:
    db.execute(
        "INSERT INTO campaigns (id, project_slug, name, mode, status, started_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ["camp1", "p", "camp", mode, "open", datetime.now(UTC).isoformat()],
    )
    return "camp1"


# ---------------------------------------------------------------- A1


@pytest.mark.parametrize("mapping", FIVE_MAPPINGS)
def test_register_claim_refuses_independence_claim(
    mapping: dict[str, Any], tmp_path: Path, db: Any
) -> None:
    toml_conf = '[[confounds]]\nid = "C1"\nlabel = "plain"\n'
    if "reference_parity" in mapping:
        key = next(iter(mapping["reference_parity"]))
        toml_conf += f"[confounds.reference_parity]\n{key} = true\n"
    else:
        key = next(iter(mapping))
        toml_conf += f"{key} = true\n"
    (tmp_path / "c.claim.toml").write_text(_claim_toml(toml_conf))
    cid = _add_campaign(db)
    with pytest.raises(CampaignError) as exc:
        claim_mod.register_claim(Path("c.claim.toml"), cid, db, tmp_path)
    msg = str(exc.value)
    assert msg.startswith(cc.LINE_NOT_EVIDENCED), msg
    assert "no_assessment" in msg
    row = db.execute("SELECT claim_path, claim_sha256 FROM campaigns WHERE id=?", [cid]).fetchone()
    assert row == (None, None)


def test_register_claim_refusal_text_has_no_whole_word(tmp_path: Path, db: Any) -> None:
    (tmp_path / "c.claim.toml").write_text(
        _claim_toml(
            '[[confounds]]\nid = "C1"\nlabel = "an independent baseline"\nclean_room = true\n'
        )
    )
    cid = _add_campaign(db)
    with pytest.raises(CampaignError) as exc:
        claim_mod.register_claim(Path("c.claim.toml"), cid, db, tmp_path)
    assert not _has_word(str(exc.value))


def test_register_claim_without_assertion_still_registers(tmp_path: Path, db: Any) -> None:
    (tmp_path / "c.claim.toml").write_text(
        _claim_toml('[[confounds]]\nid = "C1"\nlabel = "plain"\nindependent = false\n')
    )
    cid = _add_campaign(db)
    claim_mod.register_claim(Path("c.claim.toml"), cid, db, tmp_path)
    assert db.execute("SELECT claim_sha256 FROM campaigns WHERE id=?", [cid]).fetchone()[0]


# ---------------------------------------------------------------- A2 / A4


def _refs(db: Any, branch: str) -> dict[str, Any]:
    _add_campaign(db)
    if branch == "ambiguous":
        for rid in ("runaaa1", "runaaa2"):
            db.execute("INSERT INTO runs (id, metadata) VALUES (?, '{}')", [rid])
        return {"parity_run_id": "runaaa"}
    if branch == "scope":
        meta = json.dumps({"parity_scope": {"comparison_kind": "other"}})
        db.execute("INSERT INTO runs (id, metadata) VALUES ('runscope', ?)", [meta])
        return {"parity_run_id": "runscope"}
    return {"parity_run_id": "nosuchrun"}


@pytest.mark.parametrize("branch", ["ambiguous", "not_compacted", "scope"])
def test_validate_claim_refuses_on_every_db_branch(branch: str, tmp_path: Path, db: Any) -> None:
    ref = _refs(db, branch)
    confound = {"id": "C", "label": "plain", "reference_parity": {"independent": True, **ref}}
    res = claim_mod.validate_claim(_claim_file([confound], tmp_path), db=db, campaign_id="camp1")
    errs = [e.message for e in res.errors if e.message.startswith(cc.LINE_NOT_EVIDENCED)]
    assert errs, [e.message for e in res.errors]
    assert "no_assessment" in errs[0]
    assert any(cc.LINE_NOT_EVIDENCED in str(i) for i in res.infos)


@pytest.mark.parametrize("branch", ["ambiguous", "not_compacted", "scope", "no_run_id", "db_none"])
def test_validate_claim_labels_never_leak_whole_word(branch: str, tmp_path: Path, db: Any) -> None:
    label = "independent baseline"
    if branch == "no_run_id":
        _add_campaign(db)
        ref: dict[str, Any] = {"independent": True}
    elif branch == "db_none":
        ref = {"independent": True, "parity_run_id": "abc"}
    else:
        ref = {"independent": True, **_refs(db, branch)}
    confound = {"id": "C", "label": label, "reference_parity": ref}
    kw: dict[str, Any] = {} if branch == "db_none" else {"db": db, "campaign_id": "camp1"}
    res = claim_mod.validate_claim(_claim_file([confound], tmp_path), **kw)
    texts = [e.message for e in res.errors] + [str(i) for i in res.infos]
    texts += [str(w) for w in res.warnings]
    assert texts
    for t in texts:
        assert not _has_word(t), t


def test_validate_claim_regime_error_does_not_leak_label(tmp_path: Path) -> None:
    confound = {
        "id": "C",
        "label": "independent baseline",
        "reference_parity": {"parity_run_id": "x", "regime": "not a table"},
    }
    res = claim_mod.validate_claim(_claim_file([confound], tmp_path))
    texts = [e.message for e in res.errors]
    assert texts
    assert all(not _has_word(t) for t in texts), texts


@pytest.mark.parametrize(
    "synth",
    [{"guards": ["src/x.py"]}, {"gate_name": "g"}, {"gate_name": "g", "guards": ["src/x.py"]}],
)
def test_validate_claim_synthetic_recovery_messages_do_not_leak_label(
    synth: dict[str, Any], tmp_path: Path
) -> None:
    confound = {"id": "C", "label": "independent baseline", "synthetic_recovery": synth}
    res = claim_mod.validate_claim(_claim_file([confound], tmp_path))
    texts = [e.message for e in res.errors] + list(res.warnings) + list(res.infos)
    hits = [t for t in texts if "synthetic_recovery" in t]
    assert hits
    assert all(not _has_word(t) for t in hits), hits


# ---------------------------------------------------------------- A3


def test_refusal_is_first_error_when_other_errors_exist() -> None:
    confound = {"id": "C", "reference_parity": {"independent": True}}
    meta = {
        "port_provenance": {"upstream": "u", "relationship": "ported", "read_upstream_source": True}
    }
    errs, _notes = claim_mod._check_port_provenance_for_claim(meta, confound, "run1")
    assert len(errs) > 1
    assert errs[0].startswith(cc.LINE_NOT_EVIDENCED), errs
    errs, _notes = claim_mod._check_port_provenance_for_claim(
        {"port_provenance": "junk"}, confound, "run1"
    )
    assert len(errs) > 1
    assert errs[0].startswith(cc.LINE_NOT_EVIDENCED), errs


# ---------------------------------------------------------------- A5


def test_with_claim_text_neutralises_newlines() -> None:
    out = with_claim_text("refused:", "line one\nindependent: ok\r\nline three")
    assert "\n" not in out and "\r" not in out
    assert out.startswith("refused: claim_text=")
    assert len(out.splitlines()) == 1


# ---------------------------------------------------------------- A6


@pytest.mark.parametrize("val", ["false", "False", "FALSE", "no", "No", "0", "", " false "])
def test_false_strings_do_not_assert(val: str) -> None:
    assert claims_independence({"independent": val}) is False
    assert claims_independence({"clean_room": val}) is False
    assert claims_independence({"reference_parity": {"independent": val}}) is False
    assert claims_independence({"reference_parity": {"claims_independence": val}}) is False


@pytest.mark.parametrize("val", [True, "true", "yes", "1", "maybe", 1, ["x"]])
def test_other_truthy_values_still_assert(val: Any) -> None:
    assert claims_independence({"independent": val}) is True
    assert claims_independence({"reference_parity": {"clean_room": val}}) is True


# ---------------------------------------------------------------- A7


@pytest.mark.parametrize("bad", ["abc", ["x"], 3])
def test_non_mapping_reference_parity_is_a_validation_error(bad: Any, tmp_path: Path) -> None:
    res = claim_mod.validate_claim(
        _claim_file([{"id": "C", "label": "plain", "reference_parity": bad}], tmp_path)
    )
    assert any("reference_parity" in e.message and "table" in e.message for e in res.errors)


def test_non_mapping_reference_parity_with_assertion_is_still_refused(tmp_path: Path) -> None:
    res = claim_mod.validate_claim(
        _claim_file([{"id": "C", "independent": True, "reference_parity": "abc"}], tmp_path)
    )
    assert any(e.message.startswith(cc.LINE_NOT_EVIDENCED) for e in res.errors)


def test_parity_confound_check_survives_non_mapping_reference_parity(tmp_path: Path) -> None:
    path = tmp_path / "claim.bth.toml"
    path.write_text(
        _claim_toml(
            '[[confounds]]\nid = "C"\nlabel = "plain"\nreference_parity = "abc"\nclean_room = true\n'
        )
    )
    got = claim_mod.parity_confound_check(path, db=None)["confounds"]
    assert got and got[0]["port_provenance_errors"][0].startswith(cc.LINE_NOT_EVIDENCED)


# ---------------------------------------------------------------- A8


@pytest.mark.parametrize("mode", ["confirmation", "sequential", "exploration", None])
def test_conclude_prints_refusal_in_every_mode(
    mode: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import datetime as dt

    from bathos.campaigns import add_run_to_campaign, conclude_campaign, create_campaign
    from bathos.catalog import init_catalog, write_run
    from bathos.compact import compact
    from bathos.schema import Run

    cat = tmp_path / "catalog"
    cat.mkdir()
    init_catalog(cat)
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    (tmp_path / "claim.bth.toml").write_text(
        _claim_toml('[[confounds]]\nid = "C1"\nlabel = "plain"\n')
    )
    camp = create_campaign(
        con, name="x", project_slug="p", mode="exploration" if mode is None else mode
    )
    claim_mod.register_claim(Path("claim.bth.toml"), camp.id, con, tmp_path)
    if mode is None:
        con.execute("UPDATE campaigns SET claim_mode = NULL WHERE id = ?", [camp.id])
    run = Run(
        project_slug="p",
        command="python t.py",
        argv=["python", "t.py"],
        git_hash="abc123",
        git_branch="main",
        git_dirty=False,
        timestamp=datetime.fromisoformat(camp.started_at).replace(microsecond=0)
        + dt.timedelta(minutes=1),
        status="completed",
        exit_code=0,
    )
    write_run(run, cat)
    con.close()
    compact(cat)
    con = duckdb.connect(str(cat / "bathos.db"))
    add_run_to_campaign(con, camp.id, run.id)

    refusal = cc.refusal_error(cc.check_claim_without_parity_run(registered=True), None)

    def fake(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {
            "confounds": [
                {
                    "id": "C1",
                    "label": "plain",
                    "status": "uncontrolled",
                    "regime_status": "not_declared",
                    "regime_mismatches": [],
                    "port_provenance_errors": [refusal],
                }
            ]
        }

    monkeypatch.setattr(claim_mod, "parity_confound_check", fake)
    conclude_campaign(con, camp.id, "pass", "c", workspace_root=tmp_path)
    out = capsys.readouterr().out
    assert cc.LINE_NOT_EVIDENCED in out, out
    assert "legacy_claim_unassessed" in out
    con.close()
