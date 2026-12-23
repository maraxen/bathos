"""A G23 negative control counts only when its records show it ran, against the declared reference.

Debt 4440: a control with no recorded call (arrays of zeros, made-up run label) was accepted, and an
honest control that recorded only its own side was ignored under a sealed reference.
Debt 4441: an agent with a dispatch_id and one without compared as different, even in one session.

Run rows are written with ``write_run`` (as elsewhere in the parity tests); controls, grades and the
report go through the ``bth`` CLI.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.judgement import SAME_AGENT_RULES, JudgementActor, independence_problem
from bathos.parity.npy_stdlib import encode_npz
from bathos.parity.schema import render_declaration_scaffold
from bathos.parity.sealed_dump import ingest_sealed_dump
from bathos.schema import Run
from tests import test_parity_grader as _grader
from tests._cyclopts_runner import CyclopticRunner
from tests._parity_clock import freeze_ledger_clock
from tests._parity_compared_calls import matching_both_sides
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed, materialize_test_declaration


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    install_code_key_seed(monkeypatch)
    freeze_ledger_clock(monkeypatch)


# The seeded metric chooser is session "sess-1", dispatch "dsp_a1b2c3d4e5f60001".
OTHER = {
    "kind": "agent",
    "name": "control-runner",
    "model": "script",
    "session_id": "sess-2",
    "dispatch_id": "dsp_0000000000000099",
}


def _run_row(cat: Path, run_id: str, decl_path: Path, status: str = "completed") -> None:
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=hashlib.sha256(decl_path.read_bytes()).hexdigest(),
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0 if status == "completed" else -1,
            status=status,
            outcome="pass" if status == "completed" else "",
        ),
        cat,
    )


class Rec:
    """One declared record with passing cell evidence and no control yet."""

    def __init__(self, tmp_path: Path, *, sealed: bool) -> None:
        self.tmp = tmp_path
        self.sealed = sealed
        if sealed:
            repo = tmp_path / "repo"
            repo.mkdir()
            _grader._init_git_repo(repo)
            (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
            self.repo, self.store, self.cat = repo, tmp_path / "store", tmp_path / "catalog"
            init_catalog(self.cat)
            self.truth = np.array([100.0, 200.0], dtype=np.float32)
            blob = encode_npz({"scores": self.truth})
            sha = hashlib.sha256(blob).hexdigest()
            (tmp_path / "dump.npz").write_bytes(blob)
            ingest_sealed_dump(tmp_path / "dump.npz", expected_sha256=sha, store=self.store, stem="d")
            self.record_id = "nc-sealed-v1"
            text = materialize_test_declaration(
                render_declaration_scaffold(self.record_id).replace("0" * 64, sha, 1)
            )
            self.decl_path = repo / "d.parity.bth.toml"
            self.decl_path.write_text(text, encoding="utf-8")
            decl = tomllib.loads(text)
            declare_parity_record(self.decl_path, parity_store=self.store)
        else:
            self.repo, self.store, self.cat, self.decl_path, decl = (
                _grader.TestMinimalGraderAndNCs()._setup_workspace(tmp_path)
            )
            self.truth = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            self.record_id = "demo-record-v1"
            declare_parity_record(self.decl_path, parity_store=self.store)
        self.zeros = np.zeros_like(self.truth)
        _run_row(self.cat, "run-good", self.decl_path)
        extra: dict[str, Any] = (
            {"reference_dump_sha256": sha} if sealed else {"reference_arrays": {"scores": self.truth}}
        )
        write_cell_evidence(
            store=self.store,
            record_id=self.record_id,
            cell_id=_grader._cell_id_from_decl(decl),
            run_id="run-good",
            ours_arrays={"scores": self.truth},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            compared_calls=matching_both_sides(
                {"scores": self.truth}, None if sealed else {"scores": self.truth}
            ),
            **extra,
        )

    def cli(self, *args: str) -> Any:
        res = CyclopticRunner().invoke(app, list(args))
        return res

    def control(
        self,
        *,
        calls: str = "both",
        actor: dict[str, Any] | None = None,
        run_id: str = "run-good",
        nc_run_id: str = "",
        ref: np.ndarray | None = None,
    ) -> None:
        """Record a control whose port output is zeros; ``calls`` is "none", "ours" or "both"."""
        ref = self.truth if ref is None else ref
        ours_p, ref_p = self.tmp / "nc_ours.npz", self.tmp / "nc_ref.npz"
        ours_p.write_bytes(encode_npz({"scores": self.zeros}))
        ref_p.write_bytes(encode_npz({"scores": ref}))
        args = [
            "parity", "nc", "record", self.record_id,
            "--use-id", "score-main",
            "--run-id", run_id,
            "--actor", json.dumps(actor or OTHER),
            "--ours-npz", str(ours_p),
            "--reference-npz", str(ref_p),
            "--parity-store", str(self.store),
        ]  # fmt: skip
        if nc_run_id:
            args += ["--nc-run-id", nc_run_id]
        if calls != "none":
            records = matching_both_sides(
                {"scores": self.zeros}, {"scores": ref} if calls == "both" else None
            )
            args += ["--compared-calls", json.dumps(records)]
        res = self.cli(*args)
        assert res.exit_code == 0, res.output

    def grade(self, *extra: str) -> tuple[dict[str, Any], Any]:
        res = self.cli(
            "parity", "grade", str(self.decl_path),
            "--parity-store", str(self.store),
            "--catalog-dir", str(self.cat),
            *extra,
        )  # fmt: skip
        out = self.decl_path.with_name(
            self.decl_path.name.removesuffix(".bth.toml") + ".result.json"
        )
        result = json.loads(out.read_text(encoding="utf-8")) if out.is_file() else {}
        return result, res


def _cell(result: dict[str, Any]) -> dict[str, Any]:
    return result["cells"][0]


def _problems(result: dict[str, Any]) -> list[str]:
    return [p["reason"] for p in result.get("negative_control_problems", [])]


def _assert_counts(rec: Rec) -> dict[str, Any]:
    result, res = rec.grade()
    assert res.exit_code == 0, res.output
    assert _cell(result)["verdict"] == "pass", (_cell(result), result.get("negative_control_problems"))
    assert _problems(result) == []
    return result


def _assert_refused(rec: Rec, reason: str) -> dict[str, Any]:
    result, res = rec.grade()
    assert res.exit_code == 0, res.output
    assert _cell(result)["verdict"] == "inconclusive", _cell(result)
    assert "use_not_discriminated" in _cell(result)["flags"]
    assert _problems(result) == [reason], result.get("negative_control_problems")
    return result


SEALED = pytest.mark.parametrize("sealed", [False, True], ids=["unsealed", "sealed"])


@SEALED
def test_control_with_no_recorded_call_does_not_count(tmp_path: Path, sealed: bool) -> None:
    rec = Rec(tmp_path, sealed=sealed)
    rec.control(calls="none", nc_run_id="")
    _assert_refused(rec, "no_recorded_calls")


@SEALED
def test_honest_control_recording_both_sides_counts(tmp_path: Path, sealed: bool) -> None:
    rec = Rec(tmp_path, sealed=sealed)
    rec.control(calls="both")
    _assert_counts(rec)


def test_sealed_control_recording_only_its_own_side_counts(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(calls="ours")
    _assert_counts(rec)


def test_unsealed_control_without_reference_call_says_what_to_record(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=False)
    rec.control(calls="ours")
    result = _assert_refused(rec, "calls_do_not_match")
    assert "side='reference'" in result["negative_control_problems"][0]["detail"]


def test_control_against_another_reference_than_the_sealed_one_does_not_count(
    tmp_path: Path,
) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(calls="ours", ref=rec.truth + 1)
    _assert_refused(rec, "reference_not_sealed")


def test_recorded_reference_call_is_still_accepted_for_a_derived_reference(tmp_path: Path) -> None:
    """A control that records its reference call is checked against that call, not against the dump."""
    rec = Rec(tmp_path, sealed=True)
    rec.control(calls="both", ref=rec.truth[:1])
    result, res = rec.grade()
    assert res.exit_code == 0, res.output
    assert "reference_not_sealed" not in _problems(result)


def test_real_regrade_command_applies_the_current_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The audit that follows a regrade cannot resolve this fixture's seeded judgements, so it is stubbed.
    monkeypatch.setattr(
        "bathos.parity.regrade.audit_parity_record", lambda *_a, **_k: {"ok": True}
    )
    rec = Rec(tmp_path, sealed=True)
    _set_rule(rec, "dispatch_only")
    rec.control(actor=NO_DISPATCH_SAME_SESSION)
    _assert_counts(rec)
    _set_rule(rec, "session")
    res = rec.cli(
        "parity", "regrade", "--decl-path", str(rec.decl_path),
        "--project-root", str(rec.repo),
        "--parity-store", str(rec.store),
        "--catalog-dir", str(rec.cat),
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    (new_result,) = rec.repo.glob("*v[0-9]*.result.json")
    result = json.loads(new_result.read_text(encoding="utf-8"))
    assert result["grade_inputs"]["same_agent_rule"] == "session"
    assert _problems(result) == ["actor_not_independent"]


@SEALED
def test_control_citing_an_unknown_run_does_not_count(tmp_path: Path, sealed: bool) -> None:
    rec = Rec(tmp_path, sealed=sealed)
    rec.control(run_id="never-ran")
    _assert_refused(rec, "run_not_finished")


def test_control_citing_an_unfinished_run_does_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    _run_row(rec.cat, "run-open", rec.decl_path, status="running")
    rec.control(run_id="run-open")
    _assert_refused(rec, "run_not_finished")


def test_invented_control_run_id_beside_a_real_run_does_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(nc_run_id="made-up")
    _assert_refused(rec, "run_not_finished")


def test_use_with_no_control_says_so(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    _assert_refused(rec, "no_control_recorded")


# -- same agent ------------------------------------------------------------------------------

NO_DISPATCH_SAME_SESSION = {k: v for k, v in OTHER.items() if k != "dispatch_id"} | {
    "session_id": "sess-1"
}
NO_DISPATCH_OTHER_SESSION = {k: v for k, v in OTHER.items() if k != "dispatch_id"}


def _set_rule(rec: Rec, value: str) -> None:
    (rec.repo / ".bth.toml").write_text(
        f'[project]\nslug = "demo"\n\n[parity]\nsame_agent_rule = "{value}"\n', encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("rule", "actor", "counts"),
    [
        (None, NO_DISPATCH_SAME_SESSION, False),
        (None, NO_DISPATCH_OTHER_SESSION, True),
        ("session", NO_DISPATCH_SAME_SESSION, False),
        ("require_dispatch_id", NO_DISPATCH_OTHER_SESSION, False),
        ("require_dispatch_id", OTHER, True),
        ("dispatch_only", NO_DISPATCH_SAME_SESSION, True),
    ],
)
def test_same_agent_rule(
    tmp_path: Path, rule: str | None, actor: dict[str, Any], counts: bool
) -> None:
    rec = Rec(tmp_path, sealed=True)
    if rule:
        _set_rule(rec, rule)
    rec.control(actor=actor)
    result = _assert_counts(rec) if counts else _assert_refused(rec, "actor_not_independent")
    assert result["grade_inputs"]["same_agent_rule"] == (rule or "session")


def test_unknown_same_agent_rule_is_refused(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control()
    _set_rule(rec, "anything")
    result, res = rec.grade()
    assert res.exit_code != 0
    assert "same_agent_rule" in res.output
    assert result == {}


def test_looser_rule_is_shown_in_grade_output_and_report(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    _set_rule(rec, "dispatch_only")
    rec.control(actor=NO_DISPATCH_SAME_SESSION)
    _result, res = rec.grade()
    assert "dispatch_only" in res.output and "looser" in res.output.lower()
    md = _report_markdown(rec)
    assert "dispatch_only" in md and "LOOSER" in md
    _assert_html_and_show_say(rec, "LOOSER")


def test_report_says_why_a_control_did_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(calls="none")
    rec.grade()
    md = _report_markdown(rec)
    assert "Negative controls that did not count" in md
    assert "no recorded call" in md
    _assert_html_and_show_say(rec, "no recorded call")


def _assert_html_and_show_say(rec: Rec, text: str) -> None:
    from bathos.parity.report import render_report_html, show_parity_report

    path, report = _build_report(rec)
    assert text in render_report_html(report)
    shown = show_parity_report(path, layer="L0", project_root=rec.tmp)
    assert text in json.dumps(shown["l0"])


def _build_report(rec: Rec) -> tuple[Path, Any]:
    from bathos.parity.report import build_parity_report

    result_p = rec.decl_path.with_name(
        rec.decl_path.name.removesuffix(".bth.toml") + ".result.json"
    )
    return build_parity_report(
        result_p, decl_path=rec.decl_path, parity_store=rec.store, catalog_dir=rec.cat
    )


def _report_markdown(rec: Rec) -> str:
    from bathos.parity.report import render_report_markdown

    return render_report_markdown(_build_report(rec)[1])


def test_verify_refuses_after_the_rule_changes_and_regrade_uses_the_new_one(
    tmp_path: Path,
) -> None:
    rec = Rec(tmp_path, sealed=True)
    _set_rule(rec, "dispatch_only")
    rec.control(actor=NO_DISPATCH_SAME_SESSION)
    _assert_counts(rec)
    _result, res = rec.grade("--verify")
    assert res.exit_code == 0, res.output
    _set_rule(rec, "session")
    _result, res = rec.grade("--verify")
    assert res.exit_code != 0
    assert "same_agent_rule" in res.output
    _assert_refused(rec, "actor_not_independent")


def _actor(name: str, session: str = "", dispatch: str = "") -> JudgementActor:
    return JudgementActor(
        kind="agent",
        name=name,
        model="m",
        session_id=session,
        dispatch_id=dispatch,
        agent_id="",
    )


@pytest.mark.parametrize(
    ("a", "b", "independent"),
    [
        # (session, require_dispatch_id, dispatch_only)
        (("s1", "d1"), ("s1", "d2"), (True, True, True)),
        (("s1", "d1"), ("s2", "d1"), (False, False, False)),
        (("s1", ""), ("s1", ""), (False, False, False)),
        (("s1", ""), ("s2", ""), (True, False, True)),
        (("s1", ""), ("s1", "d2"), (False, False, True)),
        (("s1", ""), ("s2", "d2"), (True, False, True)),
        (("s1", ""), ("", "d2"), (False, False, True)),
    ],
)
def test_independence_under_each_rule(
    a: tuple[str, str], b: tuple[str, str], independent: tuple[bool, bool, bool]
) -> None:
    pair = (_actor("first", *a), _actor("second", *b))
    for rule, expected in zip(SAME_AGENT_RULES, independent, strict=True):
        for x, y in (pair, pair[::-1]):
            assert (independence_problem(x, y, rule) is None) is expected, (rule, x, y)


def test_refusal_names_the_missing_id() -> None:
    why = independence_problem(_actor("main", "s1"), _actor("chooser", "", "d2"), "session")
    assert why is not None
    assert "'main' has no dispatch_id" in why
    assert "'chooser' has no session_id" in why


@pytest.mark.parametrize("shape", [(4,), (2, 2)])
def test_string_output_control_is_matched_against_its_recorded_call(
    tmp_path: Path, shape: tuple[int, ...]
) -> None:
    from bathos.parity.compared_call import compared_call
    from bathos.parity.grader_kinds import control_call_problem, write_negative_control_evidence
    from bathos.parity.nc_checks import SealedReference
    from bathos.parity.npy_stdlib import StringArray

    truth = StringArray(shape=shape, values=("A", "G", "L", "K"))
    broken = StringArray(shape=shape, values=("G", "G", "G", "G"))
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(lambda x: x, broken)
    path = write_negative_control_evidence(
        store=tmp_path / "store",
        record_id="nc-str",
        use_id="u1",
        run_id="run_nc_str",
        actor={"kind": "person", "name": "someone"},
        ours_arrays={"residues": broken},
        reference_arrays={"residues": truth},
        compared_calls=cc.records,
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    args = {"use": {"id": "u1", "parity_kind": "bitwise"}, "loaded_files": None}
    npz = path.with_suffix(".arrays.npz")
    assert npz.is_file()
    sealed = SealedReference({"residues": truth})
    assert control_call_problem(payload, npz, sealed=sealed, **args) is None
    wrong = SealedReference({"residues": broken})
    found = control_call_problem(payload, npz, sealed=wrong, **args)
    assert found is not None and found["reason"] == "reference_not_sealed"


def test_zero_filled_arrays_with_calls_that_returned_something_else_do_not_count(
    tmp_path: Path,
) -> None:
    """Both sides recorded, but the arrays stored for the port are not what its call returned."""
    rec = Rec(tmp_path, sealed=True)
    ours_p, ref_p = rec.tmp / "nc_ours.npz", rec.tmp / "nc_ref.npz"
    ours_p.write_bytes(encode_npz({"scores": rec.zeros}))
    ref_p.write_bytes(encode_npz({"scores": rec.truth}))
    records = matching_both_sides({"scores": rec.truth + 1}, {"scores": rec.truth})
    res = rec.cli(
        "parity", "nc", "record", rec.record_id,
        "--use-id", "score-main",
        "--run-id", "run-good",
        "--actor", json.dumps(OTHER),
        "--ours-npz", str(ours_p),
        "--reference-npz", str(ref_p),
        "--compared-calls", json.dumps(records),
        "--parity-store", str(rec.store),
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    _assert_refused(rec, "calls_do_not_match")
