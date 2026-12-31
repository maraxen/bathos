"""Which control counts when the order of recording, the runs or the ledger do not tell it.

A bundle's ledger ends before a later amendment, one use can have several named controls, a first
control can be put back over a bad one, and the runs of a declaration's controls can be lost.
"""

from __future__ import annotations

import json
import tarfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

from bathos.catalog import read_runs, write_run
from bathos.parity.portable import PORTABLE_MANIFEST_FILENAME, _build_deterministic_pax_tar
from tests import test_claim_support_verifies_s211 as claims
from tests import test_control_choice_s211 as choice
from tests import test_control_pins_s211 as pins
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

_cli, _flat, _control = claims._cli, choice._flat, choice._control


def _first(fx: dict[str, Any]) -> str:
    return f"nc-{fx['record_id']}-score-main"


def _put_back(fx: dict[str, Any], run_id: str, stem: str = "score-main") -> None:
    """What recording an older run's control again writes: its snapshot over the active copy."""
    folder = fx["store"] / "negative_controls" / fx["record_id"]
    for end in (".json", ".arrays.npz"):
        (folder / f"{stem}{end}").write_bytes((folder / f"{stem}.{run_id}{end}").read_bytes())


# --- a bundle -----------------------------------------------------------------------------


def _export(fx: dict[str, Any], tar: Path) -> Path:
    pins._build(fx)
    code, out = pins._commands(fx, tar)["export"]
    assert code == 0, out
    return tar


def _import(tar: Path, store: Path, out_dir: Path | None = None) -> tuple[int, str]:
    more = ["--out-dir", out_dir] if out_dir else []
    return _cli("parity", "import", tar, "--parity-store", store, *more)


def _verify_import(where: Path, store: Path, cat: Path) -> tuple[int, str]:
    (decl,) = where.rglob("*.parity.bth.toml")
    return _cli(
        "parity", "grade", decl, "--verify", "--parity-store", store, "--catalog-dir", cat
    )  # fmt: skip


def _without_statement(tar: Path) -> Path:
    """The bundle as 0.24.1rc3 first wrote it."""
    with tarfile.open(tar) as src:
        members = {m.name: src.extractfile(m).read() for m in src.getmembers()}  # type: ignore[union-attr]
    manifest = json.loads(members[PORTABLE_MANIFEST_FILENAME])
    manifest.pop("negative_controls", None)
    members[PORTABLE_MANIFEST_FILENAME] = json.dumps(manifest).encode("utf-8")
    old = tar.with_name("old.tar")
    old.write_bytes(_build_deterministic_pax_tar(sorted(members.items())))
    return old


@pytest.mark.parametrize("out_dir", [True, False])
def test_a_bundle_exported_after_a_later_control(tmp_path, monkeypatch, out_dir) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-of-b", good=True, decl_sha=choice._amend(fx))
    tar = _export(fx, tmp_path / "x.tar")
    store, where = tmp_path / "s", tmp_path / "o" if out_dir else None
    code, out = _import(tar, store, where)
    assert code == 0, out
    code, out = _verify_import(where or store / "imported", store, tmp_path / "other")
    assert code == 0, out
    _control({**fx, "store": store, "cat": tmp_path / "other"}, "nc-local", good=False)
    code, out = _verify_import(where or store / "imported", store, tmp_path / "other")
    assert code != 0 and "nc-local" in out, out


def test_a_bundle_holds_the_controls_as_the_store_does(tmp_path, monkeypatch) -> None:
    """An import refuses a file that differs from its own, so bundles of both versions of a record
    must agree on the controls folder to fit in one store."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-of-b", good=True, decl_sha=choice._amend(fx))
    folder = fx["store"] / "negative_controls" / fx["record_id"]
    with tarfile.open(_export(fx, tmp_path / "x.tar")) as tar:
        held = {
            Path(m.name).name: tar.extractfile(m).read()  # type: ignore[union-attr]
            for m in tar.getmembers()
            if m.isfile() and f"negative_controls/{fx['record_id']}/" in m.name
        }
        manifest = json.loads(tar.extractfile(PORTABLE_MANIFEST_FILENAME).read())  # type: ignore[union-attr]
    assert held == {p.name: p.read_bytes() for p in folder.iterdir()}
    assert manifest["negative_controls"] == {
        "score-main": {"counts": _first(fx), "holds": sorted([_first(fx), "nc-of-b"])}
    }


def test_a_bundle_that_does_not_say_which_control_counts(tmp_path, monkeypatch) -> None:
    """It imports as before: also with a first control that was put back over another."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    tar = _export(fx, tmp_path / "x.tar")
    code, out = _import(_without_statement(tar), tmp_path / "s", tmp_path / "o")
    assert code == 0, out
    code, out = _verify_import(tmp_path / "o", tmp_path / "s", tmp_path / "other")
    assert code == 0, out


# --- named controls -----------------------------------------------------------------------


def _named_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from tests import test_parity_wp51_claim_binding as wp51

    render = wp51.render_test_declaration

    def two(*args: Any, **kw: Any) -> str:
        text = render(*args, **kw)
        line = next(ln for ln in text.splitlines() if ln.startswith("negative_control = "))
        table = line.split("= ", 1)[1].strip()[1:-1].strip()
        both = ", ".join(f'{{ id = "{c}", {table} }}' for c in ("c1", "c2"))
        return text.replace(line, f"negative_controls = [{both}]")

    monkeypatch.setattr(wp51, "render_test_declaration", two)
    monkeypatch.setattr(wp51, "seed_passing_nc", lambda *_a, **_k: None)
    return claims._workspace(tmp_path, monkeypatch, do_register=False)


def _named(
    fx: dict[str, Any], run_id: str, *names: str, good: bool = True, use: str = "score-main",
    decl_sha: str | None = None,
) -> None:  # fmt: skip
    """One run's control under each of *names*, as `bth parity nc record --nc-id` stores it."""
    from bathos.parity.grader_kinds import write_negative_control_evidence as write

    monkey = pytest.MonkeyPatch()
    for name in names:
        monkey.setattr(
            "bathos.parity.grader_kinds.write_negative_control_evidence",
            lambda _n=name, **kw: write(**{**kw, "use_id": use, "nc_id": _n}),
        )
        if name != names[0]:
            monkey.setattr("bathos.catalog.write_run", lambda *_a, **_k: None)
        _control(fx, run_id, good=good, decl_sha=decl_sha or fx["decl_sha"])
    monkey.undo()


def _bad_c2(fx: dict[str, Any]) -> None:
    _named(fx, "nc-shared", "c1", "c2")
    _named(fx, "nc-2", "c2", good=False)


def test_a_bad_named_control_is_not_replaced_by_the_older_one(tmp_path, monkeypatch) -> None:
    fx = _named_workspace(tmp_path, monkeypatch)
    _bad_c2(fx)
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "INCONCLUSIVE"
    assert choice._inputs(fx)["nc_run_ids_by_control"] == {
        "score-main__c1": "nc-shared", "score-main__c2": "nc-2",
    }  # fmt: skip
    _named(fx, "nc-of-b", "c1", "c2", decl_sha=choice._amend(fx))
    code, out = claims._verify(fx)
    assert code == 0, out
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "INCONCLUSIVE"
    code, out = claims._verify(fx)
    assert code == 0, out


def test_named_controls_in_a_bundle(tmp_path, monkeypatch) -> None:
    fx = _named_workspace(tmp_path, monkeypatch)
    _bad_c2(fx)
    assert choice._grade(fx)[0] == 0
    _named(fx, "nc-of-b", "c1", "c2", decl_sha=choice._amend(fx))
    code, out = _import(_export(fx, tmp_path / "x.tar"), tmp_path / "s", tmp_path / "o")
    assert code == 0, out


def test_a_result_that_does_not_say_which_control_is_whose(tmp_path, monkeypatch) -> None:
    """The first 0.24.1rc3 build wrote such results."""
    from bathos.parity.grader import serialize_result

    fx = _named_workspace(tmp_path, monkeypatch)
    _bad_c2(fx)
    assert choice._grade(fx)[0] == 0
    _named(fx, "nc-of-b", "c1", "c2", decl_sha=choice._amend(fx))
    old = json.loads(pins._result_path(fx).read_bytes())
    del old["grade_inputs"]["nc_run_ids_by_control"]
    pins._result_path(fx).write_bytes(serialize_result(old))
    code, out = claims._verify(fx)
    assert code == 0, out


def test_a_result_that_names_the_older_control_is_refused(tmp_path, monkeypatch) -> None:
    from bathos.parity.grader import serialize_result

    fx = _named_workspace(tmp_path, monkeypatch)
    _bad_c2(fx)
    assert choice._grade(fx)[0] == 0
    edited = json.loads(pins._result_path(fx).read_bytes())
    edited["grade_inputs"]["nc_run_ids_by_control"]["score-main__c2"] = "nc-shared"
    pins._result_path(fx).write_bytes(serialize_result(edited))
    code, out = claims._verify(fx)
    assert code != 0 and "c2" in out and "nc-2" in out, out


def test_a_named_control_put_back(tmp_path, monkeypatch) -> None:
    fx = _named_workspace(tmp_path, monkeypatch)
    _named(fx, "nc-shared", "c1", "c2")
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "PASSES"
    _named(fx, "nc-2", "c2", good=False)
    _put_back(fx, "nc-shared", "score-main__c2")
    code, out = claims._verify(fx)
    assert code != 0 and "nc-2" in out and "c2" in out, out
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "INCONCLUSIVE"
    assert claims._verify(fx)[0] == 0


def test_two_uses_with_controls_of_the_same_runs(tmp_path, monkeypatch) -> None:
    """The choice for one use does not reach the other."""
    fx = _named_workspace(tmp_path, monkeypatch)
    _bad_c2(fx)
    _named(fx, "nc-shared", "c1", "c2", use="score")
    _named(fx, "nc-2", "c1", use="score")
    _named(fx, "nc-of-b", "c1", "c2", decl_sha=choice._amend(fx))
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "INCONCLUSIVE"
    assert choice._inputs(fx)["nc_run_ids_by_control"] == {
        "score-main__c1": "nc-shared", "score-main__c2": "nc-2",
        "score__c1": "nc-2", "score__c2": "nc-shared",
    }  # fmt: skip
    code, out = claims._verify(fx)
    assert code == 0, out


# --- a first control put back -------------------------------------------------------------


def test_a_first_control_put_back_over_a_bad_one(tmp_path, monkeypatch) -> None:
    """The bad one counts, before and after an amendment gets a control."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    _put_back(fx, _first(fx))
    code, out = claims._verify(fx)
    assert code != 0 and "nc-bad" in out, out
    _control(fx, "nc-of-b", good=True, decl_sha=choice._amend(fx))
    code, out = claims._verify(fx)
    assert code != 0 and "nc-bad" in out and "nc-of-b" not in out, out


def test_the_way_out_after_a_control_was_put_back(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    _put_back(fx, _first(fx))
    code, out = choice._grade(fx)
    assert code == 0 and choice._value(fx) == "INCONCLUSIVE", out
    assert "nc-bad counts" in _flat(out) and "from a new finished run" in _flat(out), out
    _control(fx, "nc-new", good=True)
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "PASSES"
    assert claims._verify(fx)[0] == 0


# --- lost runs ----------------------------------------------------------------------------


def _lose(fx: dict[str, Any], *run_ids: str) -> None:
    kept = [r for r in read_runs(fx["cat"]) if r.id not in run_ids]
    for path in (fx["cat"] / "runs").rglob("*.parquet"):
        path.unlink()
    for run in kept:
        write_run(run, fx["cat"])
    db = duckdb.connect(str(fx["cat"] / "bathos.db"))
    db.executemany("DELETE FROM runs WHERE id = ?", [[r] for r in run_ids])
    db.close()


def test_a_later_control_does_not_stand_in_for_one_whose_run_is_lost(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-of-b", good=True, decl_sha=choice._amend(fx))
    _lose(fx, _first(fx))
    code, out = choice._grade(fx)
    assert code == 0 and choice._value(fx) == "INCONCLUSIVE", out
    assert _first(fx) in out and "record the control from a new finished run" in _flat(out), out
    _control(fx, "nc-new", good=True)
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "PASSES"
    code, out = claims._verify(fx)
    assert code == 0, out


# --- orders that a clock step leaves unknown ----------------------------------------------


def test_two_controls_that_a_clock_step_leaves_unordered(tmp_path, monkeypatch) -> None:
    """Their stamps would let the good one count over the bad one recorded after it."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    runs = {r.id: r for r in read_runs(fx["cat"])}
    _lose(fx, "nc-bad", _first(fx))
    for run_id, later in (("nc-bad", 0), (_first(fx), 5)):
        run = runs[run_id]
        run.timestamp = runs["nc-bad"].timestamp + timedelta(seconds=later)
        run.metadata = json.dumps({"run_order": {"jump_s": 30.0, "stamp_jump_s": 30.0}})
        write_run(run, fx["cat"])
    code, out = choice._grade(fx)
    assert code == 0 and choice._value(fx) == "INCONCLUSIVE", out
    result = json.loads(pins._result_path(fx).read_bytes())
    (why,) = [r for r in result["order_unknown"] if "which of the two counts" in r]
    assert "nc-bad" in why and _first(fx) in why
    code, out = claims._verify(fx)
    assert code == 0, out


def _stamped(fx: dict[str, Any], facts: dict[str, dict[str, Any]], bad_after_s: float) -> None:
    """Both control runs again, the bad one stamped *bad_after_s* after the first one."""
    runs = {r.id: r for r in read_runs(fx["cat"])}
    _lose(fx, "nc-bad", _first(fx))
    start = runs[_first(fx)].timestamp
    for run_id, later in ((_first(fx), 0.0), ("nc-bad", bad_after_s)):
        run = runs[run_id]
        run.timestamp = start + timedelta(seconds=later)
        run.metadata = json.dumps({"run_order": facts[run_id]} if facts else {})
        write_run(run, fx["cat"])


@pytest.mark.parametrize("hosts", [True, False])
def test_the_control_recorded_last_is_not_passed_over_on_stamps_alone(
    tmp_path, monkeypatch, hosts
) -> None:
    """Two hosts, or runs without clock facts: an earlier stamp does not show an earlier run."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    facts = {
        rid: {"boot_id": rid, "start_boot_s": 9.0, "jump_s": 0, "stamp_jump_s": 0}
        for rid in ("nc-bad", _first(fx))
    }
    _stamped(fx, facts if hosts else {}, -40.0)
    code, out = claims._verify(fx)
    assert code != 0 and "nc-bad" in out, out
    code, out = choice._grade(fx)
    assert code == 0 and choice._value(fx) == "INCONCLUSIVE", out
    (why,) = json.loads(pins._result_path(fx).read_bytes())["order_unknown"]
    assert "nc-bad" in why and _first(fx) in why and "recorded last" in why
    code, out = claims._verify(fx)
    assert code == 0, out
    _control(fx, "nc-new", good=True)
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "PASSES"
    assert claims._verify(fx)[0] == 0


def test_a_grade_that_knew_of_the_control_verifies_beside_a_hold_that_stays(
    tmp_path, monkeypatch
) -> None:
    """That hold hides the line on the controls: only the inputs say that the grade saw them."""
    from bathos.parity import grader, run_order

    real = grader.note_control_order

    def with_another(chosen: str, other: str, why: str) -> None:
        real(chosen, other, why)
        run_order.note("order unknown: something that stays", (chosen,), rerun=False)

    monkeypatch.setattr(grader, "note_control_order", with_another)
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    _stamped(fx, {}, -40.0)
    assert choice._grade(fx)[0] == 0
    result = json.loads(pins._result_path(fx).read_bytes())
    assert result["order_unknown"] == ["order unknown: something that stays"]
    assert result["grade_inputs"]["nc_runs_unordered"] == {"score-main": ["nc-bad"]}
    code, out = claims._verify(fx)
    assert code == 0, out


def test_three_controls_that_two_clocks_order_in_a_circle(tmp_path, monkeypatch) -> None:
    """One boot clock says bad after good; the stamps put a third run between them."""
    from bathos.parity import control_choice

    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    _control(fx, "nc-mid", good=True)
    boots = {
        rid: {"boot_id": "one", "start_boot_s": at, "jump_s": 0, "stamp_jump_s": 0}
        for rid, at in ((_first(fx), 5.0), ("nc-bad", 90.0))
    }
    _stamped(fx, boots, -40.0)
    runs = {r.id: r for r in read_runs(fx["cat"])}
    runs["nc-mid"].timestamp = runs[_first(fx)].timestamp - timedelta(seconds=20)
    runs["nc-mid"].metadata = "{}"
    seen: list[tuple[str, ...]] = []
    chosen = control_choice.controls_instead_of_active(
        fx["store"], fx["record_id"], fx["decl_sha"],
        lambda ids: {i: runs[i] for i in ids if i in runs},
        on_unknown=lambda *row: seen.append(row),
    )  # fmt: skip
    chosen_run = chosen.get("score-main", "nc-mid")
    later = {_first(fx): "nc-bad", "nc-bad": "nc-mid", "nc-mid": _first(fx)}[chosen_run]
    assert any(row[1:3] == (chosen_run, later) for row in seen), (chosen, seen)


def test_an_unordered_control_of_a_use_without_cells_holds_nothing() -> None:
    from bathos.parity.evidence_pins import declared_control_stems

    uses = {"use": [{"id": "a", "negative_control": {}}, {"id": "b", "negative_control": {}}]}
    assert declared_control_stems(uses, {"a"}) == {"a"}


def test_one_boot_clock_orders_two_controls_whatever_the_stamps_say(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _control(fx, "nc-bad", good=False)
    facts = {
        rid: {"boot_id": "one", "start_boot_s": at, "jump_s": 0, "stamp_jump_s": 0}
        for rid, at in ((_first(fx), 5.0), ("nc-bad", 90.0))
    }
    _stamped(fx, facts, -40.0)
    assert choice._grade(fx)[0] == 0
    assert choice._value(fx) == "INCONCLUSIVE"
    result = json.loads(pins._result_path(fx).read_bytes())
    assert not result.get("order_unknown")


def test_a_tightened_control_keeps_its_amendment_cleared(tmp_path, monkeypatch) -> None:
    """The amendment check reads the control that counts, not the one recorded last."""
    from bathos.parity.grader import grade_parity_record
    from tests.test_evidence_order_clock_ways_out import _nc_tighten

    decl, store, cat = _nc_tighten(tmp_path, monkeypatch, "none", 0.0)
    before = grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    _put_back({"store": store, "record_id": "rec-4127-am"}, "nc-v1", "u-bit")
    assert grade_parity_record(
        decl, parity_store=store, catalog_dir=cat, verify=True, track_run=False
    ).verified
    after = grade_parity_record(decl, parity_store=store, catalog_dir=cat, track_run=False)
    assert after.result["amendments"] == before.result["amendments"]
    assert "nc-v2" in str(before.result["amendments"])
