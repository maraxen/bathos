"""Refusals, missing inputs and local gate stages: findings of the 0.24.1rc1 trial."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tomllib
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import bathos.parity.gate_ladder as gate_ladder
from bathos.catalog import init_catalog, write_run
from bathos.parity.corpus import store_corpus_list
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import ParityVerifyError, compute_cell_id
from bathos.parity.headline import record_headline, safe_qualifier
from bathos.parity.record_audit import record_dispatch_actor
from bathos.parity.regrade import regrade_parity_record
from bathos.parity.report import render_report_html, render_report_markdown
from bathos.parity.store import ParityStore
from tests import test_parity_nc_controls as _nc
from tests import test_parity_wp44 as _wp44
from tests import test_parity_wp59 as _wp59
from tests._parity_clock import LEDGER_CLOCK, freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules["tests.test_parity_nc_controls"])
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


CORPUS = sorted(hashlib.sha256(f"case-{i}".encode()).hexdigest() for i in range(8))


class PerInput(_nc.Rec):
    """A behavioural per-input record (threshold 0.5); *port*/*both* list refused inputs."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        port: tuple[int, ...] = (),
        both: tuple[int, ...] = (),
        rejects_with: list[str] | None = None,
        record_raises: bool = True,
        refusal_cell: bool = False,
        multiplicity: str = "none",
        threshold: float = 0.5,
    ) -> None:
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        _wp59._init_git_repo(self.repo)
        self.store, self.cat = tmp_path / "store", tmp_path / "cat"
        init_catalog(self.cat)
        csha = store_corpus_list(ParityStore(self.store), CORPUS)
        self.record_id = "pi-v1"
        self.decl_path = self.repo / "pi.parity.bth.toml"
        self.decl_path.write_text(
            _wp59._base_decl_toml(
                record_id=self.record_id,
                parity_kind="behavioural",
                pooling_rule="per_input",
                corpus_sha256=csha,
                rejects_with=rejects_with,
            ).replace("threshold = 1.0", f'threshold = {threshold}\nmin_n = 4\nmultiplicity = "{multiplicity}"'),
            encoding="utf-8",
        )
        bad = sorted(hashlib.sha256(f"malformed-{i}".encode()).hexdigest() for i in range(8))
        if refusal_cell:
            bad_csha = store_corpus_list(ParityStore(self.store), bad)
            text = self.decl_path.read_text(encoding="utf-8")
            cell = text[text.index("[[cell_plan]]") : text.index("[environment]")]
            second = cell.replace("k = 1", "k = 2").replace(csha, bad_csha)
            self.decl_path.write_text(
                text.replace("[environment]", second + "[environment]"), encoding="utf-8"
            )
        declare_parity_record(self.decl_path, parity_store=self.store)
        per_input, calls = {}, []
        for i, sha in enumerate(CORPUS):
            labels = np.array([i, i + 1], dtype=np.int64)
            ok = {"accepted": True, "arrays": {"y": labels}}
            sides = dict(zip(("ours", "reference"), matching_both_sides({"y": labels}, {"y": labels})))
            entry: dict[str, Any] = {"ours": ok, "reference": ok}
            refusing = ("ours", "reference") if i in both else ("ours",) if i in port else ()
            for side in refusing:
                entry[side] = {"accepted": False, "crashed": False, "reason": "PortRefuses"}
                sides[side] = {**_nc._raised_call(side), "exception": "PortRefuses"}
                if not record_raises:
                    del sides[side]
            per_input[sha] = entry
            calls += [{**c, "input_sha256": sha} for c in sides.values()]
        write_run(
            _wp44._make_run(
                self.decl_path, "r-pi", project_slug="repo",
                timestamp=LEDGER_CLOCK + timedelta(minutes=5),
            ),
            self.cat,
        )  # fmt: skip
        write_cell_evidence(
            store=self.store,
            record_id=self.record_id,
            cell_id=compute_cell_id("root", "u1", {"k": 1}, {"len": 4}, "smoke", "live"),
            run_id="r-pi",
            per_input=per_input,
            corpus_sha256=csha,
            input_sha256={"ours": CORPUS, "reference": CORPUS},
            compared_calls=calls,
        )
        if refusal_cell:
            refused = {"accepted": False, "crashed": False, "reason": "PortRefuses"}
            write_cell_evidence(
                store=self.store,
                record_id=self.record_id,
                cell_id=compute_cell_id("root", "u1", {"k": 2}, {"len": 4}, "smoke", "live"),
                run_id="r-pi",
                per_input={sha: {"ours": refused, "reference": refused} for sha in bad},
                corpus_sha256=bad_csha,
                input_sha256={"ours": bad, "reference": bad},
                compared_calls=[
                    {**_nc._raised_call(side), "exception": "PortRefuses", "input_sha256": sha}
                    for sha in bad
                    for side in ("ours", "reference")
                ],
            )
        seed_passing_nc(self.store, self.cat, self.record_id, "u1", project_slug="repo")


def _run(rec: _nc.Rec, *args: str, ok: bool = True) -> str:
    res = rec.cli(*args)
    assert (res.exit_code == 0) is ok, (res.exit_code, res.output, res.exception)
    return res.output


def _where(rec: _nc.Rec) -> list[str]:
    return ["--parity-store", str(rec.store), "--catalog-dir", str(rec.cat)]


def _grade(rec: _nc.Rec) -> tuple[dict[str, Any], str]:
    result, res = rec.grade()
    assert res.exit_code == 0, (res.output, res.exception)
    return result, res.output


def _verify(rec: _nc.Rec, ok: bool = True) -> str:
    return _run(rec, "parity", "grade", str(rec.decl_path), *_where(rec), "--verify", ok=ok)


def _register(rec: _nc.Rec, ok: bool = True) -> str:
    return _run(rec, "parity", "register", str(rec.decl_path), *_where(rec), ok=ok)


def _result_path(rec: _nc.Rec) -> Path:
    name = rec.decl_path.name.removesuffix(".bth.toml") + ".result.json"
    return rec.decl_path.with_name(name)


def _shown(rec: _nc.Rec) -> str:
    """The report's Markdown and HTML, and the history output."""
    path, report = _nc._build_report(rec)
    history = _run(rec, "parity", "history", "--record", rec.record_id,
                   "--parity-store", str(rec.store))  # fmt: skip
    return "\n".join([render_report_markdown(report), render_report_html(report), history])


# --- an unlisted refusal is a crash -----------------------------------------------------------


@pytest.mark.parametrize("rejects_with", [None, []], ids=["no-list", "empty-list"])
@pytest.mark.parametrize("record_raises", [True, False], ids=["raised", "hand-written"])
@pytest.mark.parametrize("who", ["port", "both"])
def test_a_rejection_without_a_list_counts_as_a_crash(
    tmp_path: Path, who: str, record_raises: bool, rejects_with: list[str] | None
) -> None:
    rec = PerInput(
        tmp_path, rejects_with=rejects_with, record_raises=record_raises, **{who: (0,)}
    )
    result, out = _grade(rec)
    cell = result["cells"][0]
    assert cell["verdict"] == "fail", cell
    assert cell["input_counts"]["crashed"] == 1
    assert cell["per_input_results"][CORPUS[0]]["status"] == "crashed"
    said = " ".join(p["detail"] for p in result["raised_calls"])
    assert "PortRefuses" in said and "rejects_with" in said and "before any result" in said, said
    assert "PortRefuses" in out
    _verify(rec)
    assert "before any result" in render_report_markdown(_nc._build_report(rec)[1])


def test_a_declared_refusal_by_the_port_keeps_its_headline(tmp_path: Path) -> None:
    result, _ = _grade(PerInput(tmp_path, port=(0,), rejects_with=["PortRefuses"]))
    status = result["cells"][0]["per_input_results"][CORPUS[0]]["status"]
    assert status == "rejection_mismatch"  # a mismatch, as before
    assert result["cells"][0]["input_counts"]["crashed"] == 0


# --- a refusal by both is named ---------------------------------------------------------------


def test_a_refusal_by_both_is_named_on_every_surface(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, both=(0,), rejects_with=["PortRefuses"])
    result, out = _grade(rec)
    head = "PASSES (1 input refused by both)"
    assert record_headline(result) == head
    assert head in out
    assert head in _verify(rec)
    shown = _shown(rec)
    assert head in shown
    assert not re.search(r"PASSES(?! \()", shown), re.findall(r".{60}PASSES(?! \().{60}", shown)
    _register(rec)


def test_a_result_stored_without_the_count_still_names_it(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, both=(0, 1), rejects_with=["PortRefuses"])
    result, _ = _grade(rec)
    del result["headline_counts"]["both_refusals"]
    assert record_headline(result) == "PASSES (2 inputs refused by both)"


def test_every_input_refused_by_both_is_not_a_pass(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, both=tuple(range(8)), rejects_with=["PortRefuses"])
    result, out = _grade(rec)
    cell = result["cells"][0]
    assert cell["verdict"] == "inconclusive", cell
    assert cell["achieved_kinds"] == []
    assert "compared an output, so it cannot pass" in out
    assert "PASSES" not in out
    _verify(rec)


def test_refusal_only_cell_beside_a_comparing_cell_keeps_the_pass(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, rejects_with=["PortRefuses"], refusal_cell=True)
    result, out = _grade(rec)
    assert [c["verdict"] for c in result["cells"]] == ["pass", "pass"]
    assert "PASSES (8 inputs refused by both)" in out
    _verify(rec)
    assert "refused by both" in render_report_markdown(_nc._build_report(rec)[1])


@pytest.mark.parametrize("multiplicity", ["holm", "none"])
def test_multiplicity_cannot_pass_a_use_that_compared_nothing(
    tmp_path: Path, multiplicity: str
) -> None:
    rec = PerInput(
        tmp_path, both=tuple(range(8)), rejects_with=["PortRefuses"], multiplicity=multiplicity
    )
    result, out = _grade(rec)
    assert result["cells"][0]["verdict"] == "inconclusive", result["cells"][0]
    assert "PASSES" not in out
    _verify(rec)


def test_holm_keeps_a_refusal_cell_beside_a_comparing_cell(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, rejects_with=["PortRefuses"], refusal_cell=True, multiplicity="holm")
    result, _out = _grade(rec)
    assert [c["verdict"] for c in result["cells"]] == ["pass", "pass"], result["cells"]
    _verify(rec)


def test_a_comparing_cell_that_is_inconclusive_still_counts_as_compared(tmp_path: Path) -> None:
    # One refusal by the port alone leaves 7 of 8 agreeing, too few to clear 0.5.
    rec = PerInput(tmp_path, port=(0,), rejects_with=["PortRefuses"], refusal_cell=True)
    result, out = _grade(rec)
    assert sorted(c["verdict"] for c in result["cells"]) == ["inconclusive", "pass"]
    assert "compared an output, so it cannot pass" not in out
    _verify(rec)


def test_both_kinds_of_refusal_are_named_together(tmp_path: Path) -> None:
    rec = PerInput(tmp_path, port=(0,), both=(1,), rejects_with=["PortRefuses"], threshold=0.3)
    result, _out = _grade(rec)
    headline = record_headline(result)
    assert "1 input refused by the port" in headline and "refused by both" in headline, headline
    assert "refused by both" in safe_qualifier(result)  # what the explorer and claims show
    _verify(rec)


# --- input blobs ------------------------------------------------------------------------------

DATA = b"the input bytes"
SHA = hashlib.sha256(DATA).hexdigest()


def _with_input(tmp_path: Path, *, held: bool) -> tuple[_nc.Rec, Path]:
    rec = _nc.Rec(tmp_path, sealed=False)
    decl = tomllib.loads(rec.decl_path.read_text(encoding="utf-8"))
    for old in (rec.store / "evidence").rglob("*.json"):
        old.unlink()
    store = ParityStore(rec.store)
    if held:
        assert store.put_bytes(DATA) == SHA
    write_cell_evidence(
        store=store,
        record_id=rec.record_id,
        cell_id=_nc._grader._cell_id_from_decl(decl),
        run_id="run-good",
        ours_arrays={"scores": rec.truth},
        reference_arrays={"scores": rec.truth},
        input_sha256={"ours": [SHA], "reference": [SHA]},
        compared_calls=matching_both_sides({"scores": rec.truth}, {"scores": rec.truth}),
    )
    rec.control()
    return rec, store.blob_path(SHA)


def test_a_regrade_keeps_an_input_held_after_it_is_lost(tmp_path: Path) -> None:
    rec, blob = _with_input(tmp_path, held=True)
    record_dispatch_actor(rec.store, "dsp_a1b2c3d4e5f60001", agent_name="metric-author")
    rec.grade()
    v1 = rec.decl_path.parent / f"{rec.decl_path.name.removesuffix('.parity.bth.toml')}.parity.result.json"
    old = json.loads(v1.read_text(encoding="utf-8"))
    old["grade_inputs"].pop("inputs_held")  # as a result graded before presence was recorded
    v1.write_text(json.dumps(old), encoding="utf-8")

    def regrade() -> Any:
        return regrade_parity_record(
            decl_path=rec.decl_path, parity_store=rec.store, catalog_dir=rec.cat,
            accept_changes=True, reason="upgrade", track_run=False,
        )  # fmt: skip

    second = regrade()
    assert json.loads(second.result_path.read_text())["grade_inputs"]["inputs_held"] == [SHA]
    blob.unlink()
    with pytest.raises(ParityVerifyError, match="was in the parity store") as refused:
        regrade()
    assert SHA in str(refused.value)
    assert not list(rec.decl_path.parent.glob("*.v3.parity.result.json"))


@pytest.mark.parametrize("damage", ["missing", "altered"])
def test_a_lost_input_is_refused_by_verify_and_register(tmp_path: Path, damage: str) -> None:
    rec, blob = _with_input(tmp_path, held=True)
    result, out = _grade(rec)
    assert result["grade_inputs"]["inputs_held"] == [SHA]
    assert "INPUTS" not in out
    _verify(rec)
    blob.unlink()
    if damage == "altered":
        blob.write_bytes(b"other bytes")
    for text in (_verify(rec, ok=False), _register(rec, ok=False)):
        assert SHA in text and str(blob) in text and "Restore it" in text, text
    blob.unlink(missing_ok=True)
    blob.write_bytes(DATA)  # the restore the refusal asks for
    _verify(rec)
    _register(rec)


def test_a_fresh_grade_after_a_loss_passes_says_so_and_cannot_be_registered(
    tmp_path: Path,
) -> None:
    rec, blob = _with_input(tmp_path, held=True)
    _grade(rec)
    blob.unlink()
    result, out = _grade(rec)
    assert result["cells"][0]["verdict"] == "pass"
    assert "INPUTS" in out and SHA in out
    assert SHA in _register(rec, ok=False)


def test_an_input_named_by_digest_only_verifies_and_is_disclosed(tmp_path: Path) -> None:
    rec, _ = _with_input(tmp_path, held=False)
    result, out = _grade(rec)
    assert result["grade_inputs"]["inputs_not_held"] == [SHA]
    assert "named by digest only" in out
    assert record_headline(result) == "PASSES"
    assert "named by digest only" in _verify(rec)
    assert "named by digest only" in _register(rec)
    assert "named by digest only" in _shown(rec)


def test_a_result_that_lost_its_record_of_presence_is_refused(tmp_path: Path) -> None:
    from bathos.parity.grader import serialize_result

    rec, _ = _with_input(tmp_path, held=False)
    result, _ = _grade(rec)
    del result["grade_inputs"]["inputs_not_held"]
    _result_path(rec).write_bytes(serialize_result(result))
    assert "bth parity grade" in _verify(rec, ok=False)


# --- gate stages ------------------------------------------------------------------------------


def _plant(folder: Path, stage: str) -> Path:
    shipped = gate_ladder.shipped_mode_state_dir()
    assert shipped is not None
    target = folder / ".praxia" / "mode_state"
    target.mkdir(parents=True)
    for path in shipped.glob("parity.*.toml"):
        text = re.sub(r'current_stage = "\w+"', f'current_stage = "{stage}"', path.read_text())
        (target / path.name).write_text(text)
    return target


@pytest.mark.parametrize("above", [False, True], ids=["project", "above"])
@pytest.mark.parametrize("stage", ["enforce", "shadow", "off"])
def test_a_record_graded_beside_a_local_folder_verifies_without_it(
    tmp_path: Path, stage: str, above: bool
) -> None:
    rec = _nc.Rec(tmp_path, sealed=False)
    rec.control()
    folder = _plant(tmp_path if above else rec.repo, stage)
    result, out = _grade(rec)
    assert str(folder) in out
    # A result stores "off" as "shadow"; G17 and G18 have no file and are always shadow.
    stored = "shadow" if stage == "off" else stage
    assert result["grade_inputs"]["gate_stages"]["G01"] == stored
    weak = stage != "enforce"
    assert ("weaker gate stages than shipped" in record_headline(result)) is weak
    assert ("weaker gate stages than shipped" in out) is weak
    shutil.rmtree(folder.parent)
    _verify(rec)
    _register(rec)
    assert ("weaker gate stages than shipped" in _shown(rec)) is weak


def test_a_grade_with_shipped_stages_says_nothing_of_them(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=False)
    rec.control()
    result, out = _grade(rec)
    assert "GATE STAGES" not in out
    assert "relaxed_gates" not in result["headline_counts"]
    assert record_headline(result) == "PASSES"
    _plant(rec.repo, "shadow")  # appears afterwards: a verify does not read it
    _verify(rec)
    _register(rec)


def test_stages_edited_to_be_weaker_do_not_verify(tmp_path: Path) -> None:
    from bathos.parity.grader import serialize_result

    rec = _nc.Rec(tmp_path, sealed=False)
    rec.control()
    result, _ = _grade(rec)
    for stages in (result["grade_inputs"]["gate_stages"],):
        stages.update(dict.fromkeys(stages, "shadow"))
    for gate in result["gates"]:
        gate["stage"] = "shadow"
    _result_path(rec).write_bytes(serialize_result(result))
    assert "weaker than shipped" in _verify(rec, ok=False)


def test_the_explicit_folder_still_overrides_on_verify(tmp_path: Path) -> None:
    rec = _nc.Rec(tmp_path, sealed=False)
    rec.control()
    _grade(rec)
    folder = _plant(tmp_path / "elsewhere", "enforce")
    text = _run(rec, "parity", "grade", str(rec.decl_path), *_where(rec), "--verify",
                "--mode-state-dir", str(folder), ok=False)  # fmt: skip
    assert "gate stages differ" in text and str(folder) in text


# --- another machine --------------------------------------------------------------------------


@pytest.mark.parametrize("withheld", [False, True], ids=["all", "input-withheld"])
def test_an_imported_record_verifies_and_registers(tmp_path: Path, withheld: bool) -> None:
    """Graded beside a local gate folder, and imported where there is none."""
    rec, _ = _with_input(tmp_path, held=True)
    folder = _plant(rec.repo, "enforce")
    _grade(rec)
    path, _report = _nc._build_report(rec)
    tar, dest, out = tmp_path / "r.tar", tmp_path / "imported-store", tmp_path / "imported"
    extra = ["--withheld", f"{SHA}=private"] if withheld else []
    _run(rec, "parity", "export", str(path), "--out", str(tar), *_where(rec), *extra)
    shutil.rmtree(folder.parent)
    _run(rec, "parity", "import", str(tar), "--parity-store", str(dest), "--out-dir", str(out))
    [decl], [result] = list(out.rglob("*.parity.bth.toml")), list(out.rglob("*.result.json"))
    assert ParityStore(dest).has(SHA) is not withheld
    args = [str(decl), "--parity-store", str(dest)]
    _run(rec, "parity", "grade", *args, "--verify", "--out", str(result))
    _run(rec, "parity", "register", *args, "--result-path", str(result))
