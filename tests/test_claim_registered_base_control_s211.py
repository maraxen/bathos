"""A claim rests on a registered result, on bases that verify too, and never on a control.

Played with the real commands: grade, register, attest, validate, conclude, sprint-audit,
history, readiness, report.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from bathos.compact import compact
from bathos.parity.grader import grade_parity_record, serialize_result
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import build_parity_report
from bathos.parity.store import ParityStore
from tests import test_claim_support_verifies_s211 as claims
from tests import test_parity_headline_chain as chain
from tests import test_parity_wp51_claim_binding as wp51
from tests._parity_clock import freeze_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_s211_trial_refusals import _plant

LATER = "2026-12-05T12:00:00Z"


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("test_parity_wp51_claim_binding", "test_parity_headline_chain"):
        install_declare_seed(monkeypatch, sys.modules[f"tests.{name}"])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


def _flat(text: str) -> str:
    return " ".join(text.replace('\\"', '"').split())


def _bound(fx: dict[str, Any]) -> dict[str, Any]:
    """A campaign whose claim names the record already, as after an earlier attestation."""
    line = f'parity_record = "{fx["record_ref"]}"'
    db, cid, claim = wp51._create_claim_campaign(
        fx["repo"], fx["cat"], claim_text=wp51._make_claim_text(parity_line=line)
    )
    db.close()
    return {**fx, "campaign": cid, "claim": claim}


def _where(fx: dict[str, Any]) -> tuple[Any, ...]:
    return ("--parity-store", fx["store"], "--catalog-dir", fx["cat"])


def _refused(fx: dict[str, Any], *said: str) -> None:
    """Every command that gives claim support refuses, and says *said*."""
    for command in (claims._attest, claims._validate):
        code, out = command(fx)
        assert code != 0, out
        for text in said:
            assert text in _flat(out), out
    outcome, out = claims._conclude(fx)
    assert outcome == "confounded", out
    for text in said:
        assert text in _flat(out), out


# --- the registered bytes ------------------------------------------------------------------


def test_a_result_nobody_registered_supports_nothing(tmp_path, monkeypatch) -> None:
    fx = _bound(claims._workspace(tmp_path, monkeypatch, do_register=False))
    assert claims._verify(fx)[0] == 0

    _refused(fx, "is not registered in this store", "bth parity register")

    code, out = claims._cli("parity", "register", fx["decl_path"], *_where(fx))
    assert code == 0, out
    code, out = claims._validate(fx)
    assert code == 0, out


def test_sprint_audit_and_mcp_refuse_a_result_that_is_not_registered(tmp_path, monkeypatch) -> None:
    from bathos import config
    from bathos.mcp import claim_validate_tool

    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    assert claims._attest(fx)[0] == 0
    assert claims._conclude(fx)[0] == "pass"
    projects = [{"slug": "demo", "root": str(fx["repo"]), "catalog_dir": str(fx["cat"])}]
    monkeypatch.setattr(config, "list_registered_projects", lambda: projects)
    grade_parity_record(
        fx["decl_path"], parity_store=fx["store"], catalog_dir=fx["cat"], as_of=LATER,
        track_run=False,
    )  # fmt: skip

    _code, out = claims._cli("sprint-audit")
    assert "uncontrolled reference_parity" in out, out
    assert "is not the registered result" in _flat(out), out
    said = claim_validate_tool(
        path=str(fx["claim"]), catalog_dir=str(fx["cat"]), workspace_root=str(fx["repo"])
    )
    assert "is not the registered result" in _flat(str(said)), said


def test_a_regrade_says_that_it_is_not_the_registered_result(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    assert claims._attest(fx)[0] == 0
    path = Path(fx["graded"].result_path)
    before = path.read_bytes()
    grade_parity_record(
        fx["decl_path"], parity_store=fx["store"], catalog_dir=fx["cat"],
        as_of=LATER, output_path=path, track_run=False,
    )  # fmt: skip
    assert path.read_bytes() != before

    code, out = claims._verify(fx)
    assert code == 0 and "is not the registered result" in _flat(out), out
    assert "bth parity register" in out, out
    code, out = claims._cli("parity", "history", "--record", fx["record_id"], *_where(fx))
    assert "is not the registered result" in _flat(out), out
    code, out = claims._cli("parity", "readiness", fx["decl_path"], "--bar", "submission", *_where(fx))
    assert "is not the registered result" in _flat(out), out
    _refused(fx, "is not the registered result", "bth parity register")

    code, out = claims._cli(
        "parity", "register", fx["decl_path"], "--result-path", path, *_where(fx)
    )
    assert code == 0, out
    code, out = claims._validate(fx)
    assert code == 0, out
    code, out = claims._cli("parity", "history", "--record", fx["record_id"], *_where(fx))
    assert "is not the registered result" not in _flat(out), out


def test_an_input_moved_to_not_held_after_registration(tmp_path, monkeypatch) -> None:
    fx = claims._campaign(_with_input(tmp_path, monkeypatch, do_register=True))
    assert claims._attest(fx)[0] == 0
    _move_input(fx)
    _refused(fx)


def test_an_input_moved_to_not_held_before_registration(tmp_path, monkeypatch) -> None:
    """The result that was graded first, still beside the declaration, knows better."""
    fx = _with_input(tmp_path, monkeypatch, do_register=False)
    first = Path(fx["graded"].result_path)
    kept = first.read_bytes()
    _move_input(fx)
    first.with_name(first.name.replace(".parity.", ".v0.parity.")).write_bytes(kept)
    code, out = claims._verify(fx)
    assert code != 0, out


def _with_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> dict[str, Any]:
    data = b"an input"
    sha = hashlib.sha256(data).hexdigest()
    write = wp51.write_cell_evidence

    def with_input(**k: Any) -> Any:
        ParityStore(k["store"]).put_bytes(data)
        return write(**{**k, "input_sha256": {"ours": [sha], "reference": [sha]}})

    monkeypatch.setattr(wp51, "write_cell_evidence", with_input)
    return {**claims._workspace(tmp_path, monkeypatch, **kw), "input": sha}


def _move_input(fx: dict[str, Any]) -> None:
    """Lose the input, and write the result as if it had never been there."""
    ParityStore(fx["store"]).blob_path(fx["input"]).unlink()
    path = Path(fx["graded"].result_path)
    result = json.loads(path.read_bytes())
    inputs = result["grade_inputs"]
    assert inputs["inputs_held"] == [fx["input"]]
    inputs["inputs_held"], inputs["inputs_not_held"] = [], [fx["input"]]
    path.write_bytes(serialize_result(result))


# --- the bases of a chained record ---------------------------------------------------------


@pytest.fixture
def linked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """link-1 is chained to link-0, and link-0 to headline-v1; each passes in full."""
    ws = chain._two_cell_record(tmp_path, run_cells=(0, 1))
    base, graded = "headline-v1", ws["graded"]
    for n in range(2):
        graded = chain._chain_link(ws, f"link-{n}", base, graded, 2 * n + 1)
        base = f"link-{n}"
    decl = ws["repo"] / "link-1.parity.bth.toml"
    code, out = claims._cli("parity", "register", decl, *_where(ws))
    assert code == 0, out
    monkeypatch.setenv("BTH_PARITY_STORE", str(ws["store"]))
    compact(ws["cat"])
    sha = hashlib.sha256(decl.read_bytes()).hexdigest()
    return claims._campaign({**ws, "decl_path": decl, "record_ref": f"link-1@{sha[:12]}"})


def _lose_evidence(fx: dict[str, Any], record_id: str) -> None:
    folder = fx["store"] / "evidence" / record_id
    assert folder.is_dir()
    shutil.rmtree(folder)


def test_a_chain_whose_bases_verify_supports_a_claim(linked: dict[str, Any]) -> None:
    code, out = claims._attest(linked)
    assert code == 0, out
    code, out = claims._validate(linked)
    assert code == 0, out


@pytest.mark.parametrize("base", ["link-0", "headline-v1"])
def test_a_base_that_no_longer_verifies_ends_the_support(linked: dict[str, Any], base: str) -> None:
    assert claims._attest(linked)[0] == 0
    _lose_evidence(linked, base)
    code, out = claims._verify(linked)
    assert code == 0, out  # the record itself is as it was
    _refused(linked, f"it is chained to '{base}", "does not verify", "base_result_sha256")


def test_an_imported_chain_needs_the_bundles_of_its_bases(
    linked: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tars = {}
    for name in ("link-1", "link-0", "headline-v1"):
        (decl,) = [
            p for p in linked["repo"].glob("*.bth.toml") if f'"{name}"' in p.read_text("utf-8")[:900]
        ]
        result = decl.with_name(decl.name.replace(".bth.toml", ".result.json"))
        report, _ = build_parity_report(
            result, decl_path=decl, parity_store=linked["store"], catalog_dir=linked["cat"]
        )
        tars[name] = tmp_path / f"{name}.tar"
        export_portable_record(
            report, tars[name], parity_store=linked["store"], catalog_dir=linked["cat"]
        )
    store, repo, cat = (tmp_path / "importer" / n for n in ("store", "repo", "catalog"))
    for folder in (store, repo):
        folder.mkdir(parents=True)
    wp51._init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    wp51.init_catalog(cat)
    compact(cat)
    monkeypatch.setenv("BTH_PARITY_STORE", str(store))
    top = import_portable_record(tars["link-1"], parity_store=store)
    code, out = claims._cli(
        "parity", "register", top["decl_path"], "--result-path", top["result_path"],
        "--parity-store", store, "--catalog-dir", cat,
    )  # fmt: skip
    assert code == 0, out
    there = {**linked, "store": store, "repo": repo, "cat": cat}
    db, cid, claim = wp51._create_claim_campaign(
        repo, cat, claim_text=wp51._make_claim_text(), with_member_run=False
    )
    db.close()
    there.update(campaign=cid, claim=claim)

    code, out = claims._attest(there)
    assert code != 0 and "bundle is not imported yet, import it" in _flat(out), out

    for name in ("link-0", "headline-v1"):
        import_portable_record(tars[name], parity_store=store)
    code, out = claims._attest(there)
    assert code == 0, out


# --- a control record ----------------------------------------------------------------------


def test_a_control_supports_nothing_and_says_that_it_is_one(tmp_path, monkeypatch) -> None:
    render = wp51.render_test_declaration

    def control(*args: Any, **kw: Any) -> str:
        text = render(*args, **kw)
        assert "control = false" in text
        return text.replace("control = false", "control = true", 1)

    monkeypatch.setattr(wp51, "render_test_declaration", control)
    fx = _bound(claims._workspace(tmp_path, monkeypatch, do_register=False))
    code, out = claims._verify(fx)
    assert code == 0 and "PASSES · control record: gives no claim support" in out, out
    again = tmp_path / "again.parity.result.json"
    code, out = claims._cli(
        "parity", "grade", fx["decl_path"], "--out", again, "--no-track", *_where(fx)
    )
    assert code == 0 and "control record: gives no claim support" in out, out
    code, out = claims._cli("parity", "register", fx["decl_path"], *_where(fx))
    assert code == 0 and "control record: gives no claim support" in _flat(out), out
    assert "This is a control record" in _flat(out), out

    _refused(fx, "is a control ([parity] control = true)")

    code, out = claims._cli("parity", "history", "--record", fx["record_id"], *_where(fx))
    assert "control record: gives no claim support" in _flat(out), out
    code, out = claims._cli("parity", "report", "build", fx["graded"].result_path, *_where(fx))
    assert code == 0 and "control" in out, out


# --- what the cited result does not show ---------------------------------------------------


def test_disclosures_reach_whoever_binds_the_claim(tmp_path, monkeypatch) -> None:
    (tmp_path / "repo").mkdir()
    _plant(tmp_path / "repo", "shadow")
    fx = claims._campaign(claims._workspace(tmp_path, monkeypatch))
    result = json.loads(Path(fx["graded"].result_path).read_bytes())
    lines = result["what_this_run_can_and_cannot_establish"]["cannot_establish"]
    assert lines
    for command in (claims._attest, claims._validate):
        code, out = command(fx)
        assert code == 0, out
        for line in lines:
            assert _flat(line) in _flat(out), out
        assert "weaker gate" in out or "gates" in out, out
    outcome, out = claims._conclude(fx)
    assert outcome == "pass", out
    assert _flat(lines[0]) in _flat(out), out


# --- the report command --------------------------------------------------------------------


def test_report_build_on_a_declaration_names_the_result(tmp_path, monkeypatch) -> None:
    fx = claims._workspace(tmp_path, monkeypatch)
    code, out = claims._cli("parity", "report", "build", fx["decl_path"], *_where(fx))
    assert code != 0, out
    assert "is a declaration, and a report is built from a result file" in _flat(out), out
    assert Path(fx["graded"].result_path).name in out, out
