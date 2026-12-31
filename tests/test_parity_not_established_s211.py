"""A headline printed alone says when the record holds "cannot establish" lines of its own.

And: a claim refused for a lost input gives no advice that ends in the same refusal.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import Any

import pytest
from bathos_parity_runner.degradation import build_establish_statement
from fastapi.testclient import TestClient

from bathos.compact import compact
from bathos.parity.not_established import not_established_brief, not_established_note
from bathos.parity.portable import export_portable_record
from bathos.parity.report import build_parity_report
from bathos.parity.store import ParityStore
from tests import test_claim_registered_base_control_s211 as control
from tests import test_claim_support_verifies_s211 as claims

_seeds = control._seeds

OWN = "That the port ran its own code in cell 0123456789ab: nothing recorded its call."
COPY = "That no code of the reference ran in the port's call of cell 0123456789ab: not checked."
SHORT = "1 thing not established (not shown that the port ran its own code)"


def _record(*lines: str) -> dict[str, Any]:
    return {"what_this_run_can_and_cannot_establish": {"cannot_establish": list(lines)}}


def _standard_lines() -> list[str]:
    block = build_establish_statement(
        instrumentation="black_box",
        adapter_kind="cli",
        self_attested_ordering=True,
    )
    return block["cannot_establish"]


def test_the_brief() -> None:
    assert not_established_brief({}) == not_established_brief(_record()) == ""
    assert not_established_brief(_record(OWN)) == SHORT
    both = not_established_brief(
        _record(OWN, COPY, "`u`: this result comes from the project's own")
    )
    assert both == (
        "3 things not established (not shown that the port ran its own code; "
        "not shown that the port ran no code of the reference)"
    )


def test_lines_that_every_parity_run_record_carries_are_no_news() -> None:
    standard = _standard_lines()
    assert len(standard) == 5
    assert not_established_brief(_record(*standard)) == ""
    assert not_established_brief(_record(*standard, OWN)) == SHORT
    assert not_established_brief(_record("Equivalence for 2 planned cell(s) whose ...")) != ""


AVERAGES = [
    f"`u-1`: {subject} averages only. It does not show that the port and the reference have the "
    "same spread, shape or extremes. No values were compared."
    for subject in ("this result compares", "the built-in metric compares")
]
NUMPY = COPY.removesuffix("not checked.") + (
    "a function of the port's repository ran, and it also ran package numpy 2.0. "
    "Nothing to do unless some of it is a copy of the reference."
)


def test_lines_with_nothing_to_do_are_no_news() -> None:
    assert not_established_brief(_record(*AVERAGES, NUMPY)) == ""
    assert not_established_note(_record(*AVERAGES, NUMPY), result_path="r.result.json") == ""
    assert not_established_brief(_record(*AVERAGES, NUMPY, OWN)) == SHORT
    more = (
        NUMPY + " Also, whether an unmodified copy of the reference ran could not be checked: ..."
    )
    assert not_established_brief(_record(more)).startswith("1 thing not established (not shown")


def test_a_report_with_other_lines_is_not_named(tmp_path: Path) -> None:
    result = tmp_path / "r.parity.result.json"
    report = tmp_path / "r.parity.report.json"
    assert f"cannot_establish in {result}" in not_established_note(_record(OWN), result_path=result)
    report.write_text(json.dumps(_record(COPY)), encoding="utf-8")
    assert str(report) not in not_established_note(_record(OWN), result_path=result)
    report.write_text(json.dumps(_record(OWN)), encoding="utf-8")
    assert f"render {report}`" in not_established_note(_record(OWN), result_path=result)


# --- the commands and pages ----------------------------------------------------------------


@pytest.fixture
def graded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A passing record that holds one own-code line."""
    from bathos.parity import grader

    monkeypatch.setattr(grader, "own_path_lines", lambda _items: [OWN])
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    fx["result"] = Path(fx["graded"].result_path)
    assert OWN in fx["result"].read_text(encoding="utf-8")
    fx["where"] = control._where(fx)
    return fx


def _build(fx: dict[str, Any]) -> tuple[int, str]:
    return claims._cli(
        "parity", "report", "build", fx["result"], "--decl-path", fx["decl_path"], *fx["where"]
    )


def _named_command(out: str) -> list[str]:
    return shlex.split(re.search(r"see `bth ([^`]+)`", " ".join(out.split()))[1])


def test_every_command_that_prints_a_bare_headline(
    graded: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fx = graded
    verify = ("parity", "grade", fx["decl_path"], "--out", fx["result"], "--verify", *fx["where"])
    code, out = claims._cli(*verify)
    assert code == 0 and SHORT in out and "cannot_establish in" in out, out

    code, out = _build(fx)
    assert code == 0 and out.count(SHORT) == 1, out
    monkeypatch.chdir(tmp_path.parent)  # the command must work from any folder
    code, shown = claims._cli(*_named_command(out))
    assert code == 0 and f"Cannot establish: {OWN}" in shown, shown

    register = ("parity", "register", fx["decl_path"], "--result-path", fx["result"], *fx["where"])
    code, out = claims._cli(*register)
    assert code == 0 and SHORT in out and "parity report render" in out, out
    assert re.search(r"headline: PASSES \d+/\d+", out), out
    code, out = claims._cli(*register, "--json")
    assert code == 0 and json.loads(out)["not_established"].startswith(SHORT), out

    report_path = Path(str(fx["result"]).replace(".result.json", ".report.json"))
    verify_report = ("parity", "report", "verify", report_path, "--result-path", fx["result"])
    code, out = claims._cli(*verify_report, "--decl-path", fx["decl_path"], *fx["where"])
    assert code == 0 and out.count(SHORT) == 1, out

    report, _ = build_parity_report(
        fx["result"], decl_path=fx["decl_path"], parity_store=fx["store"], catalog_dir=fx["cat"]
    )
    tar = tmp_path / "r.tar"
    export_portable_record(report, tar, parity_store=fx["store"], catalog_dir=fx["cat"])
    code, out = claims._cli("parity", "import", tar, "--parity-store", tmp_path / "other")
    assert code == 0 and out.count(SHORT) == 1, out
    code, shown = claims._cli(*_named_command(out))
    assert code == 0 and OWN in shown, shown


def test_the_pages(graded: dict[str, Any]) -> None:
    from bathos.viz.server import create_app

    fx = graded
    assert _build(fx)[0] == 0
    code, out = claims._cli(
        "parity", "register", fx["decl_path"], "--result-path", fx["result"], *fx["where"]
    )
    assert code == 0, out
    compact(fx["cat"])
    client = TestClient(
        create_app([], workspace_root=fx["repo"], parity_store=str(fx["store"])),
        base_url="http://127.0.0.1",
    )
    record_id = json.loads(fx["result"].read_bytes())["record_id"]
    for page in ("/parity", f"/parity/records/{record_id}/history"):
        text = client.get(page).text
        assert "PASSES" in text and SHORT in text, text


def test_nothing_is_added_when_there_is_nothing_to_say(tmp_path, monkeypatch) -> None:
    from bathos.parity import grader

    monkeypatch.setattr(grader, "own_path_lines", lambda _items: [])
    fx = claims._workspace(tmp_path, monkeypatch, do_register=False)
    fx.update(result=Path(fx["graded"].result_path), where=control._where(fx))
    code, out = _build(fx)
    assert code == 0 and "not established" not in out, out
    code, out = claims._cli(
        "parity", "register", fx["decl_path"], "--result-path", fx["result"], *fx["where"]
    )
    assert code == 0 and "not established" not in out, out


# --- the advice for a lost input -----------------------------------------------------------


@pytest.mark.parametrize("altered", [False, True], ids=["missing", "altered"])
def test_a_lost_input_gets_only_advice_that_helps(tmp_path, monkeypatch, altered: bool) -> None:
    fx = claims._campaign(control._with_input(tmp_path, monkeypatch, do_register=True))
    blob = ParityStore(fx["store"]).blob_path(fx["input"])
    data = blob.read_bytes()
    assert hashlib.sha256(data).hexdigest() == fx["input"]
    blob.chmod(0o644)
    blob.unlink()
    if altered:
        blob.write_bytes(b"other")
    code, out = claims._attest(fx)
    said = " ".join(out.split())
    assert code != 0 and "Restore it: " in said, out
    assert "grade it here" not in said and "`bth parity register" not in said, out

    named = re.search(r"copy the original input file (?:\(same bytes\) )?to (\S+?)[;.]? ", said)
    assert named and Path(named[1]) == blob, out
    blob.unlink(missing_ok=True)
    blob.write_bytes(data)
    code, out = claims._attest(fx)
    assert code == 0, out


@pytest.mark.parametrize("cause", ["edited", "rule"])
def test_advice_to_grade_again_leads_on(tmp_path, monkeypatch, cause: str) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch, do_register=True))
    path = Path(fx["graded"].result_path)
    if cause == "edited":
        path.write_bytes(path.read_bytes().replace(b'"pass"', b'"fail"', 1))
    else:
        config = Path(fx["repo"]) / ".bth.toml"
        text = config.read_text(encoding="utf-8")
        config.write_text(
            f'{text}\n[parity]\nsame_agent_rule = "dispatch_only"\n', encoding="utf-8"
        )
    code, out = claims._attest(fx)
    said = " ".join(out.split())
    assert code != 0 and ("or grade it here with" in said) == (cause == "rule"), out
    commands = [c for c in re.findall(r"`bth ([^`]+)`", said) if c != "parity grade --verify"]
    assert any(c.startswith("parity register") for c in commands), out
    for command in commands:
        code, out = claims._cli(*shlex.split(command))
        assert code == 0, out
    compact(fx["cat"])
    code, out = claims._attest(fx)
    assert code == 0, out
