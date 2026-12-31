"""Which negative control counts when a record was amended, and what a refusal tells to do.

The versions of a record share one folder of controls. Its active copy is the control recorded
last, so the control of an amendment hid a bad one of the declaration before it.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bathos.catalog import read_runs, write_run
from bathos.compact import compact
from bathos.parity.ledger import append_declaration_once
from bathos.parity.store import ParityStore
from tests import test_claim_support_verifies_s211 as claims
from tests import test_control_pins_s211 as pins
from tests import test_control_recorded_again_s211 as again
from tests._parity_clock import set_ledger_clock
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

_cli, _flat, SAME = claims._cli, again._flat, again.SAME
AMENDED = b"\n# amended\n"


def _control(fx: dict[str, Any], run_id: str, *, good: bool, **kw: Any) -> None:
    arrays = {} if good else {"ours_arr": SAME, "ref_arr": SAME}
    again._record(fx, run_id, **arrays, **kw)


def _amend(fx: dict[str, Any]) -> str:
    """Declare an amendment; the declaration file stays the one before it."""
    store = ParityStore(fx["store"])
    later = store.put_bytes(Path(fx["decl_path"]).read_bytes() + AMENDED)
    append_declaration_once(
        store.root, record_id=fx["record_id"], declaration_sha256=later, pair_key="", payload={}
    )
    return later


def _use_amended(fx: dict[str, Any], later: str) -> None:
    """Write the amendment into the declaration file, and run the cells under it."""
    path = Path(fx["decl_path"])
    path.write_bytes(path.read_bytes() + AMENDED)
    (run,) = [r for r in read_runs(fx["cat"]) if r.id == "r-ev-1"]
    when = datetime.now(UTC) + timedelta(minutes=1)
    write_run(dataclasses.replace(run, declaration_blob_sha256=later, timestamp=when), fx["cat"])
    (fx["cat"] / "bathos.db").unlink()  # it holds the run as it was
    compact(fx["cat"])


def _inputs(fx: dict[str, Any]) -> dict[str, Any]:
    return json.loads(pins._result_path(fx).read_text(encoding="utf-8"))["grade_inputs"]


def _value(fx: dict[str, Any]) -> str:
    clause = json.loads(pins._result_path(fx).read_text(encoding="utf-8"))["clauses"][0]
    return str(clause["axes"]["result"]["value"])


def _grade(fx: dict[str, Any]) -> tuple[int, str]:
    return _cli("parity", "grade", fx["decl_path"], *pins._args(fx))


# --- the control of an amendment ----------------------------------------------------------


def _bad_then_good(fx: dict[str, Any]) -> None:
    later = _amend(fx)
    _control(fx, "nc-bad-a", good=False)
    _control(fx, "nc-good-b", good=True, decl_sha=later)


def test_a_bad_control_behind_the_good_one_of_an_amendment(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    _bad_then_good(fx)
    code, out = claims._verify(fx)
    assert code != 0 and "nc-bad-a" in out and "grade again" in _flat(out), out
    assert claims._attest(fx)[0] != 0


def test_a_new_grade_takes_that_bad_control(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch, do_register=False))
    _bad_then_good(fx)
    assert _grade(fx)[0] == 0
    assert _inputs(fx)["nc_run_ids_by_use"] == {"score-main": ["nc-bad-a"]}
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _value(fx) != "PASSES"


def test_a_bad_control_of_an_amendment(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    later = _amend(fx)
    _control(fx, "nc-good-a", good=True)
    _control(fx, "nc-bad-b", good=False, decl_sha=later)
    code, out = claims._verify(fx)
    assert code != 0 and "nc-good-a" in out and "nc-bad-b" not in out, out
    assert _grade(fx)[0] == 0
    assert _inputs(fx)["nc_run_ids_by_use"] == {"score-main": ["nc-good-a"]}
    code, out = claims._verify(fx)
    assert code == 0, out
    assert _value(fx) == "PASSES"


@pytest.mark.parametrize("good", [True, False])
def test_the_amendment_is_judged_by_its_own_control(tmp_path, monkeypatch, good) -> None:
    """Also when a control of the declaration before it was recorded after it."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    later = _amend(fx)
    _control(fx, "nc-b", good=good, decl_sha=later)
    _control(fx, "nc-a", good=not good)
    _use_amended(fx, later)
    assert _grade(fx)[0] == 0
    assert _inputs(fx)["nc_run_ids_by_use"] == {"score-main": ["nc-b"]}
    assert (_value(fx) == "PASSES") is good
    code, out = claims._verify(fx)
    assert code == 0, out


def test_a_newer_control_of_the_amendment(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    later = _amend(fx)
    _control(fx, "nc-b", good=True, decl_sha=later)
    _use_amended(fx, later)
    assert _grade(fx)[0] == 0
    _control(fx, "nc-b2", good=True, decl_sha=later)
    code, out = claims._verify(fx)
    assert code != 0 and "nc-b2" in out, out


def test_an_amendment_without_a_control_uses_the_one_before(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _use_amended(fx, _amend(fx))
    assert _grade(fx)[0] == 0
    first = f"nc-{fx['record_id']}-score-main"
    assert _inputs(fx)["nc_run_ids_by_use"] == {"score-main": [first]}
    assert claims._verify(fx)[0] == 0


def test_a_control_that_names_no_declaration_is_placed_by_its_start(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)

    def at(run_id: str, when: datetime) -> None:
        (run,) = [r for r in read_runs(fx["cat"]) if r.id == run_id]
        write_run(dataclasses.replace(run, timestamp=when, declaration_blob_sha256=None), fx["cat"])

    now = datetime.now(UTC)  # the first control started two minutes from now
    set_ledger_clock(now + timedelta(minutes=10))
    _amend(fx)
    _control(fx, "nc-bad-a", good=False)  # started before the amendment, recorded after it
    at("nc-bad-a", now + timedelta(minutes=5))
    _control(fx, "nc-good-b", good=True)
    at("nc-good-b", now + timedelta(minutes=15))
    code, out = claims._verify(fx)
    assert code != 0 and "nc-bad-a" in out and "nc-good-b" not in out, out


def test_the_control_runs_of_ingested_bundles_are_placed_too(tmp_path, monkeypatch) -> None:
    """Their runs are in the store's receipts and not in the catalog."""
    from bathos.parity import grader

    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _bad_then_good(fx)
    runs = {r.id: r for r in read_runs(fx["cat"])}
    monkeypatch.setattr(grader, "_load_standalone_runs", lambda *_a, **_kw: (runs, []))
    args = (ParityStore(fx["store"]), fx["record_id"], fx["decl_sha"], tmp_path / "empty", None)
    assert grader.controls_that_count_instead(*args) == {"score-main": "nc-bad-a"}


# --- what to do next ----------------------------------------------------------------------


def _version(fx: dict[str, Any], number: int) -> Path:
    path = pins._result_path(fx)
    return path.with_name(path.name.replace(".parity.", f".v{number}.parity."))


def _regraded(fx: dict[str, Any]) -> None:
    from bathos.parity.record_audit import record_dispatch_actor

    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    record_dispatch_actor(fx["store"], "dsp_0000000000000099", agent_name="nc-runner-independent")
    code, out = pins._regrade(fx)
    assert code == 0, out


def _commands(out: str) -> list[list[str]]:
    return [shlex.split(c)[1:] for c in re.findall(r"`(bth parity [^`]+)`", _flat(out))]


def test_a_newer_version_with_the_control_is_named(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    pins._build(fx)
    _control(fx, "nc-second", good=True)
    _regraded(fx)
    first = pins._result_path(fx).read_bytes()

    code, out = claims._verify(fx)
    assert code != 0 and "nc-second" in out and str(_version(fx, 2)) in _flat(out), out
    (command,) = _commands(out)
    assert command[:2] == ["parity", "register"] and str(_version(fx, 2)) in command, out
    code, said = _cli(*command)
    assert code == 0, said
    assert pins._result_path(fx).read_bytes() == first
    for code, said in (claims._attest(fx), claims._validate(fx)):
        assert code == 0, said


class _Isinstance(type):
    def __instancecheck__(cls, obj: object) -> bool:
        return isinstance(obj, datetime)


class _Later(datetime, metaclass=_Isinstance):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return datetime.now(tz) + timedelta(minutes=5)


def _five_minutes_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """For the time of a grade."""
    monkeypatch.setattr("bathos.parity.grader.datetime", _Later)


def test_the_printed_commands_keep_the_versions_apart(tmp_path, monkeypatch) -> None:
    """Neither version was graded with the newest control."""
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    _control(fx, "nc-second", good=True)
    code, out = _cli("parity", "grade", fx["decl_path"], *pins._args(fx), "--out", _version(fx, 2))
    assert code == 0, out
    _control(fx, "nc-third", good=True)
    held = {p: p.read_bytes() for p in fx["repo"].glob("*.parity.re*.json")}
    assert len(held) == 2

    code, out = claims._verify(fx)
    assert code != 0 and "nc-third" in out, out
    commands = _commands(out)
    assert [c[1] for c in commands] == ["grade", "report", "register"], out
    assert "at least 60 seconds after the last grade" in _flat(out), out
    _five_minutes_later(monkeypatch)
    for command in commands:
        code, said = _cli(*command)
        assert code == 0, said
    assert _version(fx, 3).is_file()
    assert {p: p.read_bytes() for p in held} == held, "no older version was changed"
    for code, said in (claims._attest(fx), claims._validate(fx)):
        assert code == 0, said


# --- a control from before snapshots were kept --------------------------------------------


def _before_snapshots(fx: dict[str, Any]) -> Path:
    """Grade with a control that has only its active copy."""
    active, snapshot = pins._controls(fx)
    for path in (snapshot, snapshot.with_suffix(".arrays.npz")):
        path.unlink(missing_ok=True)
    code, out = _grade(fx)
    assert code == 0, out
    code, out = claims._verify(fx)
    assert code == 0, out
    return active


def test_a_new_control_over_one_without_a_snapshot(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    _before_snapshots(fx)
    _control(fx, "nc-second", good=True)
    code, out = claims._verify(fx)
    flat = _flat(out)
    assert code != 0 and "nc-second" in flat and "grade again" in flat, out
    assert "Restore" not in flat and f"nc-{fx['record_id']}-score-main" in flat, out
    breaks = pins._nc_breaks(fx)
    assert any("grade again" in line for line in breaks), breaks
    assert not any("Restore" in line for line in breaks), breaks
    assert _grade(fx)[0] == 0
    assert claims._verify(fx)[0] == 0


def test_a_damaged_control_without_a_snapshot(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    pins.ACTOR(_before_snapshots(fx))
    code, out = claims._verify(fx)
    assert code != 0 and "Restore" in out and "record the control again" in _flat(out), out


def test_a_new_control_or_damage(tmp_path, monkeypatch) -> None:
    """An older bathos wrote the new control without a snapshot: this looks like an edit."""
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    pins._run_id_of_active(_before_snapshots(fx), Path())
    code, out = claims._verify(fx)
    flat = _flat(out)
    assert code != 0 and "grade again, and nothing else is needed" in flat, out
    assert "If it did not, the file was changed" in flat and "Restore" in flat, out
