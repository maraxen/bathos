"""A negative control recorded after a result was graded ends that result's support.

Like a newer cells run: verify, register, attest, validate and conclude refuse, and say to grade
again. Before, a control that did not fail, cited a failed run or raised was not noticed.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import read_runs, write_run
from bathos.parity.ledger import append_declaration_once
from bathos.parity.store import ParityStore
from tests import test_claim_support_verifies_s211 as claims
from tests import test_control_pins_s211 as pins
from tests._parity_compared_calls import seed_passing_nc
from tests.test_claim_newest_parity_result_4497 import _seeds  # noqa: F401  (autouse)

_cli = claims._cli
SAME = np.array([1.0, 2.0], dtype=np.float32)


def _record(fx: dict[str, Any], run_id: str = "nc-second", **kw: Any) -> None:
    kw.setdefault("decl_sha", fx["decl_sha"])
    seed_passing_nc(fx["store"], fx["cat"], fx["record_id"], nc_run_id=run_id, **kw)


def _does_not_fail(fx: dict[str, Any]) -> None:
    _record(fx, ours_arr=SAME, ref_arr=SAME)


def _failed_run(fx: dict[str, Any]) -> None:
    _record(fx)
    (run,) = [r for r in read_runs(fx["cat"]) if r.id == "nc-second"]
    write_run(dataclasses.replace(run, status="failed", exit_code=1), fx["cat"])


def _raised(fx: dict[str, Any]) -> None:
    _record(fx)
    for path in (fx["store"] / "negative_controls" / fx["record_id"]).glob("*.json"):
        obj = json.loads(path.read_text(encoding="utf-8"))
        if obj["nc_run_id"] == "nc-second":
            path.chmod(0o644)
            path.write_text(json.dumps({**obj, "n_crashed": 1}), encoding="utf-8")


def _good(fx: dict[str, Any]) -> None:
    _record(fx)


BAD: list[Callable[[dict[str, Any]], None]] = [_does_not_fail, _failed_run, _raised]


def _flat(out: str) -> str:
    return " ".join(out.split())


def _follow(out: str) -> list[tuple[int, str]]:
    """Run the commands that a refusal prints, in their order."""
    found = re.findall(r"`(bth parity [^`]+)`", _flat(out))
    assert [c.split()[2] for c in found] == ["grade", "report", "register"], out
    return [_cli(*shlex.split(c)[1:]) for c in found]


def _refused(out: str) -> bool:
    flat = _flat(out)
    return all(part in flat for part in ("nc-second", "grade again", "score-main"))


def test_every_command_refuses(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    unbound = Path(fx["claim"]).read_bytes()
    assert claims._attest(fx)[0] == 0
    pins._build(fx)
    _does_not_fail(fx)

    commands = pins._commands(fx, tmp_path / "x.tar")
    commands["validate"] = claims._validate(fx)
    label, out = claims._conclude(fx)
    assert label != "success", out
    Path(fx["claim"]).write_bytes(unbound)
    commands["attest"] = claims._attest(fx)
    for name, (code, out) in commands.items():
        assert code != 0 and _refused(out), (name, out)
    assert not (tmp_path / "x.tar").exists()


@pytest.mark.parametrize("control", [*BAD, _good])
def test_the_printed_commands_lead_on(tmp_path, monkeypatch, control) -> None:
    """To the verdict that the new control gives: a claim is supported only by a good one."""
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    control(fx)
    code, out = claims._verify(fx)
    assert code != 0 and _refused(out), out
    assert _follow(out)[0][0] == 0
    code, out = claims._verify(fx)
    assert code == 0, out
    code, out = claims._attest(fx)
    assert (code == 0) is (control is _good), out


def test_the_same_control_again_changes_nothing(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    _record(fx, f"nc-{fx['record_id']}-score-main")
    for code, out in (claims._verify(fx), claims._attest(fx), claims._validate(fx)):
        assert code == 0, out


def test_the_first_control_put_back_is_the_graded_one(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    _does_not_fail(fx)
    assert claims._verify(fx)[0] != 0
    _record(fx, f"nc-{fx['record_id']}-score-main")
    code, out = claims._verify(fx)
    assert code == 0, out


def test_a_control_that_no_cell_uses(tmp_path, monkeypatch) -> None:
    """Of a use the record does not declare, or under a name its use does not declare."""
    from bathos.parity.grader_kinds import write_negative_control_evidence

    fx = claims._workspace(tmp_path, monkeypatch)
    _record(fx, use_id="another-use")
    active = fx["store"] / "negative_controls" / fx["record_id"] / "score-main.json"
    actor = json.loads(active.read_text(encoding="utf-8"))["actor"]
    write_negative_control_evidence(
        store=fx["store"], record_id=fx["record_id"], use_id="score-main", run_id="nc-second",
        actor=actor, per_input={"in-1": {"agreed": True}}, nc_id="undeclared",
    )  # fmt: skip
    code, out = claims._verify(fx)
    assert code == 0, out


def test_a_record_that_fails_does_not_rest_on_its_control(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch, ours_scores=[5.0, 9.0], do_register=False)
    result = json.loads(Path(fx["graded"].result_path).read_text(encoding="utf-8"))
    assert {c["verdict"] for c in result["cells"]} == {"fail"}
    _record(fx)
    code, out = claims._verify(fx)
    assert code == 0, out


def test_a_control_recorded_where_there_was_none(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("tests.test_parity_wp51_claim_binding.seed_passing_nc", lambda *_a, **_k: 0)
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    code, out = claims._verify(fx)
    assert code == 0, out
    _record(fx)
    code, out = claims._verify(fx)
    assert code != 0 and "grade again" in _flat(out) and "nc-second" in out, out


def test_changed_evidence_is_named_first(tmp_path, monkeypatch) -> None:
    """Then a new grade alone would do harm."""
    fx = claims._workspace(tmp_path, monkeypatch)
    _good(fx)
    claims._lose_run(fx)
    code, out = claims._verify(fx)
    assert code != 0 and "Do not grade again without it" in _flat(out), out


def test_a_control_of_a_later_declaration(tmp_path, monkeypatch) -> None:
    """It belongs to the amended record: a claim on the declaration before it keeps its result."""
    fx = claims._workspace(tmp_path, monkeypatch)
    text = Path(fx["decl_path"]).read_bytes()
    store = ParityStore(fx["store"])
    later = store.put_bytes(text + b"\n# amended\n")
    append_declaration_once(
        store.root, record_id=fx["record_id"], declaration_sha256=later, pair_key="", payload={}
    )
    _record(fx, decl_sha=later)
    code, out = claims._verify(fx)
    assert code == 0, out
    _record(fx, "nc-of-the-old-one")
    code, out = claims._verify(fx)
    assert code != 0 and "nc-of-the-old-one" in out, out


def test_an_import_stays_checkable(tmp_path, monkeypatch) -> None:
    """Also when the exporter graded with a second control; then a local control ends it."""
    fx = claims._workspace(tmp_path, monkeypatch)
    _good(fx)
    assert _cli("parity", "grade", fx["decl_path"], *pins._args(fx))[0] == 0
    pins._build(fx)
    tar, store, out_dir = tmp_path / "x.tar", tmp_path / "s", tmp_path / "o"
    assert pins._commands(fx, tar)["export"][0] == 0
    code, out = _cli("parity", "import", tar, "--parity-store", store, "--out-dir", out_dir)
    assert code == 0, out
    (decl,) = out_dir.rglob("*.parity.bth.toml")

    def verify(where: Path, at: Path) -> tuple[int, str]:
        return _cli(
            "parity", "grade", at, "--verify", "--parity-store", where,
            "--catalog-dir", tmp_path / "other",
        )  # fmt: skip

    code, out = verify(store, decl)
    assert code == 0, out
    _record({**fx, "store": store, "cat": tmp_path / "other"}, "nc-local")
    code, out = verify(store, decl)
    flat = _flat(out)
    assert code != 0 and "nc-local" in flat, out
    assert "bth parity import" in flat and "--parity-store <new folder>" in flat, out
    code, out = _cli(
        "parity", "import", tar, "--parity-store", tmp_path / "s2", "--out-dir", tmp_path / "o2"
    )
    assert code == 0, out
    (decl2,) = (tmp_path / "o2").rglob("*.parity.bth.toml")
    code, out = verify(tmp_path / "s2", decl2)
    assert code == 0, out


def test_regrade_takes_the_new_control(tmp_path, monkeypatch) -> None:
    from bathos.parity.record_audit import record_dispatch_actor

    fx = claims._workspace(tmp_path, monkeypatch)
    record_dispatch_actor(fx["store"], "dsp_a1b2c3d4e5f60001", agent_name="seed-agent")
    record_dispatch_actor(fx["store"], "dsp_0000000000000099", agent_name="nc-runner-independent")
    pins._build(fx)
    _good(fx)
    code, out = pins._regrade(fx)
    assert code == 0, out
    (result,) = fx["repo"].glob("*.v2.parity.result.json")
    inputs = json.loads(result.read_text(encoding="utf-8"))["grade_inputs"]
    assert inputs["nc_run_ids_by_use"] == {"score-main": ["nc-second"]}


# --- the history does not check stored evidence, and says so ------------------------------


def test_history_says_that_it_checks_no_evidence(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    pins._build(fx)
    code, out = _cli("parity", "history", *pins._args(fx))
    assert code == 0, out
    lines = [line for line in out.splitlines() if "does not check the stored evidence" in line]
    assert len(lines) == 1 and out.rstrip().endswith(lines[0]), out
    (command,) = re.findall(r"`bth ([^`]+)`", lines[0])
    args = shlex.split(command.replace("<declaration>", shlex.quote(str(fx["decl_path"]))))
    code, out = _cli(*args)
    assert code == 0, out
    claims._lose_run(fx)
    code, out = _cli(*args)
    assert code != 0, out

    code, out = _cli("parity", "history", *pins._args(fx), "--json")
    assert code == 0 and json.loads(out)["evidence_note"] == lines[0], out


def test_an_empty_history_has_no_such_line(tmp_path) -> None:
    (tmp_path / "empty").mkdir()
    code, out = _cli("parity", "history", "--parity-store", tmp_path / "empty")
    assert code == 0 and "evidence" not in out, out
