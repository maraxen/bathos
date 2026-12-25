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
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.cli_cyclopts import app
from bathos.parity.compared_call import compared_call
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.grader import compute_cell_id
from bathos.parity.judgement import SAME_AGENT_RULES, JudgementActor, independence_problem
from bathos.parity.nc_checks import unbroken_problem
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


def _with_use_line(text: str, line: str) -> str:
    """*text* with *line* added to its first ``[[use]]`` table."""
    return text.replace("[[use]]\n", f"[[use]]\n{line}\n", 1) if line else text


class Rec:
    """One declared record with passing cell evidence and no control yet."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        sealed: bool,
        extra_calls: list[dict[str, Any]] | None = None,
        use_extra: str = "",
    ) -> None:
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
            self.decl_path.write_text(_with_use_line(text, use_extra), encoding="utf-8")
            decl = tomllib.loads(text)
            declare_parity_record(self.decl_path, parity_store=self.store)
        else:
            self.repo, self.store, self.cat, self.decl_path, decl = (
                _grader.TestMinimalGraderAndNCs()._setup_workspace(tmp_path)
            )
            self.truth = np.array([1.0, 2.0, 3.0], dtype=np.float32)
            self.record_id = "demo-record-v1"
            if use_extra:
                text = _with_use_line(self.decl_path.read_text(encoding="utf-8"), use_extra)
                self.decl_path.write_text(text, encoding="utf-8")
                decl = tomllib.loads(text)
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
            )
            + (extra_calls or []),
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
        ours: np.ndarray | None = None,
        stamp: str = "",
    ) -> Any:
        """Record a control whose port output is zeros; ``calls`` is "none", "ours" or "both"."""
        ref = self.truth if ref is None else ref
        ours_p, ref_p = self.tmp / "nc_ours.npz", self.tmp / "nc_ref.npz"
        ours = self.zeros if ours is None else ours
        ours_p.write_bytes(encode_npz({"scores": ours}))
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
                {"scores": ours}, {"scores": ref} if calls == "both" else None
            )
            if stamp:
                records = [{**r, "bth_run_id": stamp} for r in records]
            args += ["--compared-calls", json.dumps(records)]
        res = self.cli(*args)
        assert res.exit_code == 0, res.output
        return res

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


BITWISE_METRIC = 'metric = { id = "exact", impl = "bathos.parity.metrics:compare_bitwise" }'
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


@pytest.mark.parametrize("ref", ["derived", "offset"])
def test_a_recorded_reference_call_does_not_lift_the_sealed_check(tmp_path: Path, ref: str) -> None:
    """A correct port against a wrong reference must not count as a failed control."""
    rec = Rec(tmp_path, sealed=True)
    wrong = rec.truth[:1] if ref == "derived" else rec.truth + 50
    rec.control(calls="both", ref=wrong, ours=rec.truth)
    _assert_refused(rec, "reference_not_sealed")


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


# -- the port must be broken, the calls must be this control's, the run must be this project's ------


def test_unbroken_port_against_an_altered_reference_does_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=False)
    rec.control(ours=rec.truth, ref=rec.truth + 50)
    _assert_refused(rec, "port_not_broken")


def test_call_stamped_with_another_run_is_refused(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(stamp="run-elsewhere")
    _assert_refused(rec, "calls_from_another_run")


@pytest.mark.parametrize("stamp", ["run-good", ""], ids=["stamped", "unstamped"])
def test_only_an_unstamped_control_is_marked_not_tied_to_a_run(tmp_path: Path, stamp: str) -> None:
    rec = Rec(tmp_path, sealed=True)
    rec.control(stamp=stamp)
    result = _assert_counts(rec)
    assert result.get("negative_controls_untied", []) == ([] if stamp else [{"use_id": "score-main"}])
    md = _report_markdown(rec)
    assert "do not prove that the code ran" in md
    assert ("not tied to a run" in md) is (stamp == "")
    _assert_html_and_show_say(rec, "do not prove that the code ran")


def test_compared_call_stores_the_run_it_was_made_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from bathos.parity.compared_call import compared_call

    for value, expected in (("run-x", "run-x"), ("", None)):
        monkeypatch.setenv("BTH_CHILD_RUN_ID", value)
        with compared_call(side="ours", frameworks=["none"]) as cc:
            cc.call(lambda x: x, 1)
        assert cc.records[0].get("bth_run_id") == expected


def test_control_citing_another_projects_run_does_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    write_run(
        Run(
            id="run-other-project",
            project_slug="elsewhere",
            command="bth run nc.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            exit_code=0,
            status="completed",
        ),
        rec.cat,
    )
    rec.control(run_id="run-other-project")
    _assert_refused(rec, "run_not_finished")


def test_distinct_finished_control_run_is_accepted(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    _run_row(rec.cat, "run-control", rec.decl_path)
    rec.control(nc_run_id="run-control", stamp="run-control")
    _assert_counts(rec)


def test_grade_output_names_the_control_that_did_not_count(tmp_path: Path) -> None:
    rec = Rec(tmp_path, sealed=True)
    res = rec.control(calls="none")
    assert "will not count" in res.output
    _, graded = rec.grade()
    assert "NEGATIVE CONTROL NOT COUNTED [score-main]" in graded.output


def test_misspelt_rule_setting_is_warned_about(tmp_path: Path) -> None:
    from bathos.parity.record_config import same_agent_rule_warnings

    cfg = tmp_path / ".bth.toml"
    cfg.write_text(
        'same_agent_rule = "session"\n[parity]\nsame_agent_rules = "x"\n'
        '[parity.records.r1]\nsame_agent_rule = "session"\n',
        encoding="utf-8",
    )
    assert len(same_agent_rule_warnings(tmp_path)) == 3
    cfg.write_text('[parity]\nsame_agent_rule = "session"\n', encoding="utf-8")
    assert same_agent_rule_warnings(tmp_path) == []


def test_amend_applies_the_rule_of_the_declarations_project(tmp_path: Path) -> None:
    from bathos.parity import amend
    from bathos.parity.judgement import active_same_agent_rule

    (tmp_path / ".bth.toml").write_text(
        '[parity]\nsame_agent_rule = "require_dispatch_id"\n', encoding="utf-8"
    )
    probe = amend._under_project_rule(lambda decl_path: active_same_agent_rule())  # noqa: ARG005  # type: ignore[arg-type,return-value]
    assert probe(tmp_path / "d.parity.bth.toml") == "require_dispatch_id"
    assert hasattr(amend.amend_parity_record, "__wrapped__")


def test_pinned_control_runs_are_matched_by_control_not_by_order(tmp_path: Path) -> None:
    from bathos.parity.grader_kinds import _pinned_rid_for, write_negative_control_evidence
    from bathos.parity.store import ParityStore

    for nc_id, rid in (("a-ctl", "run-a"), ("b-ctl", "run-b")):
        write_negative_control_evidence(
            store=tmp_path,
            record_id="rec",
            use_id="u",
            run_id=rid,
            actor=OTHER,
            per_input={"a": {"agreed": False}},
            nc_id=nc_id,
        )
    store = ParityStore(tmp_path)
    for nc_id, rid in (("a-ctl", "run-a"), ("b-ctl", "run-b")):
        assert _pinned_rid_for(store, "rec", "u", nc_id, ["run-b", "run-a"]) == rid


# -- the sealed pairing, the cell specs and the per-input form ---------------------------------


def test_sealed_reference_is_paired_by_name_with_one_cell() -> None:
    from bathos.parity.nc_checks import SealedReference, sealed_reference_problem

    x, y, inp = (np.array([v], dtype=np.float32) for v in (1.0, 2.0, 3.0))
    mapped = SealedReference(
        {"out_1": x, "out_2": y, "inputs": inp},
        {"c1": {"a": "out_1", "b": "out_1"}, "c2": {"a": "out_2", "b": "out_2"}},
    )
    assert sealed_reference_problem({"a": x, "b": x}, mapped) is None
    assert sealed_reference_problem({"a": y, "b": y}, mapped, cell_id="c2") is None
    for refused, cell in (({"a": y, "b": y}, "c1"), ({"a": x, "b": y}, None), ({"a": x}, "c1")):
        assert sealed_reference_problem(refused, mapped, cell_id=cell) is not None
    unmapped = SealedReference({"scores": x, "inputs": inp}, {"c1": None})
    assert sealed_reference_problem({"inputs": inp}, unmapped) is not None


def test_cell_spec_cannot_take_the_reference_from_the_port_side() -> None:
    from bathos.parity.grader_kinds import _extract_cell_nc_arrays

    raw = {"ours__bogus": np.array([1.0]), "ref__c1": np.array([2.0])}
    for spec in (
        {"array_keys": {"ref": "ours__bogus"}},
        {"array_keys": {"ref": ["ours__bogus"]}},
        {"array_keys": {"ref": {"s": "ours__bogus"}}},
    ):
        assert _extract_cell_nc_arrays("c1", spec, raw)[1] == {}
    sliced = {"cell_slice_spec": {"ref_key": "ours__bogus"}}
    assert "ours__bogus" not in _extract_cell_nc_arrays("c2", sliced, raw)[1]


def _direct_control(tmp_path: Path, **evidence: Any) -> tuple[dict[str, Any], Path]:
    from bathos.parity.grader_kinds import write_negative_control_evidence

    path = write_negative_control_evidence(
        store=tmp_path / "s",
        record_id="rec",
        use_id="u",
        run_id="run-a",
        actor=OTHER,
        **evidence,
    )
    return json.loads(path.read_text(encoding="utf-8")), path.with_suffix(".arrays.npz")


@pytest.mark.parametrize("form", ["cell_specs", "top"])
def test_per_cell_string_control_is_matched_cell_by_cell(tmp_path: Path, form: str) -> None:
    from bathos.parity.compared_call import compared_call
    from bathos.parity.grader_kinds import stored_control_problem
    from bathos.parity.npy_stdlib import StringArray

    truth = StringArray(shape=(2,), values=("A", "G"))
    broken = StringArray(shape=(2,), values=("G", "G"))
    with compared_call(side="ours", frameworks=["none"]) as ours_cc:
        ours_cc.call(lambda v: v, broken)
    with compared_call(side="reference", frameworks=["none"]) as ref_cc:
        ref_cc.call(lambda v: v, truth)
    records = ours_cc.records + ref_cc.records
    calls: dict[str, Any] = (
        {"cell_specs": [{"cell_id": "c1", "compared_calls": records}]}
        if form == "cell_specs"
        else {
            "compared_calls": [{**r, "cell_id": "c1"} for r in records],
            "tested_cell_ids": ["c1"],
        }
    )
    payload, npz = _direct_control(
        tmp_path, cell_arrays={"c1": {"ours": {"r": broken}, "ref": {"r": truth}}}, **calls
    )
    use = {"id": "u", "parity_kind": "bitwise", "negative_control": {"expect_cells": ["c1"]}}
    assert (
        stored_control_problem(
            payload, npz, use=use, use_cells=[{"cell_id": "c1"}], sealed=None
        )
        is None
    )


@pytest.mark.parametrize(
    ("kind", "outcome", "reason"),
    [
        ("within_tolerance", "returned", "per_input_not_accepted"),
        ("behavioural", "returned", None),
        ("behavioural", "raised", "control_crashed"),
    ],
)
@pytest.mark.parametrize("rejects_with", [None, ["ValueError"]], ids=["no-list", "other-listed"])
def test_per_input_statuses(
    tmp_path: Path, kind: str, outcome: str, reason: str | None, rejects_with: list[str] | None
) -> None:
    from bathos.parity.grader_kinds import control_call_problem

    payload, npz = _direct_control(
        tmp_path,
        per_input={"a": {"agreed": False}},
        compared_calls=[
            {"side": s, "outcome": outcome, "exception": "RuntimeError"}
            for s in ("ours", "reference")
        ],
    )
    use = {"id": "u", "parity_kind": kind, "rejects_with": rejects_with}
    found = control_call_problem(payload, npz, use=use, sealed=None)
    assert (found or {}).get("reason") == reason


@pytest.mark.parametrize(("version", "legacy"), [("0.24.0", True), ("0.24.1", False)])
def test_a_result_without_the_rule_verifies_only_if_its_grader_predates_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, legacy: bool
) -> None:
    monkeypatch.setattr("bathos.parity.grader._package_version", lambda: version)
    rec = Rec(tmp_path, sealed=True)
    rec.control(stamp="run-good")
    rec.grade()
    out = rec.decl_path.with_name("d.parity.result.json")
    from bathos.parity.grader import serialize_result

    old = json.loads(out.read_text(encoding="utf-8"))
    del old["grade_inputs"]["same_agent_rule"]
    out.write_bytes(serialize_result(old))
    _set_rule(rec, "require_dispatch_id")
    _, res = rec.grade("--verify")
    if legacy:
        assert res.exit_code == 0, res.output
    else:
        assert "missing grade_inputs.same_agent_rule" in res.output


def test_readiness_accepts_a_control_recorded_cell_by_cell(tmp_path: Path) -> None:
    from bathos.parity.compared_call import compared_call
    from bathos.parity.readiness import _evaluate_c4
    from bathos.parity.store import ParityStore

    truth, broken = np.array([1.0, 2.0]), np.array([0.0, 0.0])
    with compared_call(side="ours", frameworks=["none"]) as ours_cc:
        ours_cc.call(lambda v: v, broken)
    with compared_call(side="reference", frameworks=["none"]) as ref_cc:
        ref_cc.call(lambda v: v, truth)
    _direct_control(
        tmp_path,
        cell_arrays={"c1": {"ours": {"r": broken}, "ref": {"r": truth}}},
        cell_specs=[{"cell_id": "c1", "compared_calls": ours_cc.records + ref_cc.records}],
    )
    use = {"id": "u", "parity_kind": "bitwise", "negative_control": {"expect_cells": ["c1"]}}
    found = _evaluate_c4(
        bar="submission",  # type: ignore[arg-type]
        store=ParityStore(tmp_path / "s"),
        record_id="rec",
        declaration={"use": [use]},
        result_obj={"cells": [{"cell_id": "c1", "use_id": "u", "verdict": "pass"}]},
    )
    assert found["details"]["issues"] == []


def test_a_stored_bfloat16_control_is_checked_and_scored(tmp_path: Path) -> None:
    from bathos.parity.compared_call import compared_call
    from bathos.parity.grader_kinds import _arrays_fail_use_rule, _decode_nc_npz
    from bathos.parity.nc_checks import SealedReference, calls_problem
    from bathos.parity.npy_stdlib import RawArray

    truth = RawArray.from_sequence([1.0, 2.0], dtype="bfloat16")
    broken = RawArray.from_sequence([7.0, 8.0], dtype="bfloat16")
    path = tmp_path / "nc.npz"
    path.write_bytes(encode_npz({"ours": broken, "ref": truth}))
    stored = _decode_nc_npz(path)
    assert stored is not None
    with compared_call(side="ours", frameworks=["none"]) as cc:
        cc.call(lambda v: v, broken)
    ours, ref = {"y": stored["ours"]}, {"y": stored["ref"]}
    use = {"id": "u", "parity_kind": "within_tolerance"}
    # The sealed loader reads bfloat16 members as float32.
    sealed = SealedReference({"y": np.array([1.0, 2.0], dtype=np.float32)}, {"c": None})
    assert (
        calls_problem(
            cc.records,
            ours_arrays=ours,
            ref_arrays=ref,
            use=use,
            sealed=sealed,
            loaded_files=None,
        )
        is None
    )
    assert _arrays_fail_use_rule(ours, ref, use=use, tol=None)
    assert not _arrays_fail_use_rule(ref, ref, use=use, tol=None)


# -- the same faults, reached through the grader ----------------------------------------------


def _sealed_record(
    tmp_path: Path,
    dump: dict[str, Any],
    members: list[str],
    edit: Any = lambda text: text,
) -> tuple[Path, Path, Path, list[str]]:
    """A sealed record with one use over one cell per entry of *members*, each with passing evidence."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _grader._init_git_repo(repo)
    (repo / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    store, cat = tmp_path / "store", tmp_path / "catalog"
    init_catalog(cat)
    blob = encode_npz(dump)
    sha = hashlib.sha256(blob).hexdigest()
    (tmp_path / "dump.npz").write_bytes(blob)
    ingest_sealed_dump(tmp_path / "dump.npz", expected_sha256=sha, store=store, stem="d")
    text = edit(
        materialize_test_declaration(
            render_declaration_scaffold("nc-grade-v1").replace("0" * 64, sha, 1)
        )
    )
    head, rest = text.split("[[cell_plan]]")
    cell, tail = rest.split("[environment]")
    cells = "".join(
        "[[cell_plan]]"
        + cell.replace('input = "example"', f'input = "i{n}"').rstrip()
        + f'\nreference_members = {{ scores = "{member}" }}\n\n'
        for n, member in enumerate(members)
    )
    decl_path = repo / "d.parity.bth.toml"
    decl_path.write_text(head + cells + "[environment]" + tail, encoding="utf-8")
    declare_parity_record(decl_path, parity_store=store)
    _run_row(cat, "run-good", decl_path)
    cids: list[str] = []
    for n, plan in enumerate(tomllib.loads(decl_path.read_text(encoding="utf-8"))["cell_plan"]):
        cids.append(
            compute_cell_id(
                plan["component_id"],
                plan["use_id"],
                plan["knob_setting"],
                plan["axis_value"],
                plan["data_tier"],
                plan["pairing"],
            )
        )
        ours = dump[members[n]]
        write_cell_evidence(
            store=store,
            record_id="nc-grade-v1",
            cell_id=cids[-1],
            run_id="run-good",
            ours_arrays={"scores": ours},
            input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
            reference_dump_sha256=sha,
            reference_dump_keys={"scores": members[n]},
            compared_calls=matching_both_sides({"scores": ours}),
        )
    return store, cat, decl_path, cids


def _write_control(store: Path, ours: Any, ref: Any, **extra: Any) -> None:
    from bathos.parity.grader_kinds import write_negative_control_evidence

    write_negative_control_evidence(
        store=store,
        record_id="nc-grade-v1",
        use_id="score-main",
        actor=OTHER,
        ours_arrays={"scores": ours},
        reference_arrays={"scores": ref},
        compared_calls=matching_both_sides({"scores": ours}, {"scores": ref}),
        **{"run_id": "run-good", **extra},
    )


def _graded(store: Path, cat: Path, decl_path: Path, stem: str = "d") -> dict[str, Any]:
    res = CyclopticRunner().invoke(
        app,
        ["parity", "grade", str(decl_path), "--parity-store", str(store), "--catalog-dir", str(cat)],
    )
    assert res.exit_code == 0, res.output
    return json.loads(decl_path.with_name(f"{stem}.parity.result.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("wrong", ["out_2", "inputs"])
def test_correct_port_against_another_dump_member_is_refused(tmp_path: Path, wrong: str) -> None:
    dump = {
        "out_1": np.array([100.0, 200.0], dtype=np.float32),
        "out_2": np.array([300.0, 400.0], dtype=np.float32),
        "inputs": np.array([5.0, 6.0], dtype=np.float32),
    }
    store, cat, decl_path, _ = _sealed_record(tmp_path, dump, ["out_1", "out_2"])
    _write_control(store, dump["out_1"], dump[wrong])
    result = _graded(store, cat, decl_path)
    assert all("use_not_discriminated" in c["flags"] for c in result["cells"]), [
        (c["flags"], c["verdict"]) for c in result["cells"]
    ] + result.get("negative_control_problems", [])
    assert _problems(result) == ["port_not_broken" if wrong == "out_2" else "reference_not_sealed"]


def test_two_controls_in_reverse_run_order_pass_grade_and_verify(tmp_path: Path) -> None:
    def two_controls(text: str) -> str:
        one = next(ln for ln in text.splitlines() if ln.startswith("negative_control = "))
        table = one.split("= ", 1)[1].strip()[1:-1].strip()
        both = ", ".join(f'{{ id = "{i}", {table} }}' for i in ("b-ctl", "a-ctl"))
        return text.replace(one, f"negative_controls = [{both}]")

    dump = {"out_1": np.array([100.0, 200.0], dtype=np.float32)}
    store, cat, decl_path, _ = _sealed_record(tmp_path, dump, ["out_1"], edit=two_controls)
    for nc_id, rid in (("a-ctl", "run-z"), ("b-ctl", "run-a")):
        _run_row(cat, rid, decl_path)
        _write_control(store, np.zeros(2, dtype=np.float32), dump["out_1"], run_id=rid, nc_id=nc_id)
    result = _graded(store, cat, decl_path)
    assert result["cells"][0]["verdict"] == "pass", result.get("negative_control_problems")
    res = CyclopticRunner().invoke(
        app,
        [
            "parity", "grade", str(decl_path), "--verify",
            "--parity-store", str(store), "--catalog-dir", str(cat),
        ],
    )  # fmt: skip
    assert res.exit_code == 0, res.output


def test_expect_cells_string_control_counts_at_grade(tmp_path: Path) -> None:
    from bathos.parity.grader_kinds import write_negative_control_evidence
    from bathos.parity.npy_stdlib import StringArray

    truth = StringArray(shape=(2,), values=("A", "G"))
    broken = StringArray(shape=(2,), values=("G", "G"))
    _repo, store, cat, decl_path, _ = _grader.TestMinimalGraderAndNCs()._setup_workspace(tmp_path)
    text = decl_path.read_text(encoding="utf-8")
    one = next(ln for ln in text.splitlines() if ln.startswith("negative_control = "))
    lines = [
        one.rstrip()[:-1].rstrip() + ', expect_cells = [{ component_id = "model" }] }'
        if ln == one
        else ln
        for ln in text.splitlines()
        if not ln.startswith("tolerance_id = ")
    ]
    text = "\n".join(lines) + "\n"
    text = re.sub(r'(?m)^metric = .*$', BITWISE_METRIC, text, count=1)
    decl_path.write_text(
        text.replace('parity_kind = "within_tolerance"', 'parity_kind = "bitwise"'),
        encoding="utf-8",
    )
    declare_parity_record(decl_path, parity_store=store)
    decl = tomllib.loads(decl_path.read_text(encoding="utf-8"))
    cid = _grader._cell_id_from_decl(decl)
    _run_row(cat, "run-good", decl_path)
    write_cell_evidence(
        store=store,
        record_id="demo-record-v1",
        cell_id=cid,
        run_id="run-good",
        ours_arrays={"scores": truth},
        reference_arrays={"scores": truth},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": truth}, {"scores": truth}),
    )
    write_negative_control_evidence(
        store=store,
        record_id="demo-record-v1",
        use_id="score-main",
        run_id="run-good",
        actor=OTHER,
        cell_arrays={cid: {"ours": {"scores": broken}, "ref": {"scores": truth}}},
        cell_specs=[
            {
                "cell_id": cid,
                "compared_calls": matching_both_sides({"scores": broken}, {"scores": truth}),
            }
        ],
    )
    result = _graded(store, cat, decl_path, "demo")
    assert result["cells"][0]["verdict"] == "pass", (
        result["cells"][0]["flags"],
        result.get("negative_control_problems"),
    )


def _raised_call(side: str, exc: type[Exception] = ValueError, arg: Any = 7) -> dict[str, Any]:
    def boom(_x: Any) -> Any:
        raise exc("no")

    with compared_call(side=side, frameworks=["none"]) as cc, pytest.raises(exc):
        cc.call(boom, arg)
    return cc.records[0]


REJECTS = 'rejects_with = ["ValueError"]'


@pytest.mark.parametrize(
    ("use_extra", "exc", "counts"),
    [(REJECTS, ValueError, True), (REJECTS, RuntimeError, False), ("", ValueError, False)],
    ids=["listed", "unlisted", "no-list"],
)
def test_control_with_a_raised_call_beside_a_returned_one(
    tmp_path: Path, use_extra: str, exc: type[Exception], counts: bool
) -> None:
    rec = Rec(tmp_path, sealed=False, use_extra=use_extra)
    records = matching_both_sides({"scores": rec.zeros}, {"scores": rec.truth})
    ours_p, ref_p = tmp_path / "o.npz", tmp_path / "r.npz"
    ours_p.write_bytes(encode_npz({"scores": rec.zeros}))
    ref_p.write_bytes(encode_npz({"scores": rec.truth}))
    res = rec.cli(
        "parity", "nc", "record", rec.record_id, "--use-id", "score-main",
        "--run-id", "run-good", "--actor", json.dumps(OTHER),
        "--ours-npz", str(ours_p), "--reference-npz", str(ref_p),
        "--parity-store", str(rec.store),
        "--compared-calls", json.dumps([*records, _raised_call("ours", exc)]),
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    if counts:
        _assert_counts(rec)
    else:
        _assert_refused(rec, "control_crashed")


@pytest.mark.parametrize(
    ("control", "broken"),
    [
        ({"a": [2.0], "b": [1.0]}, True),
        ({"a": [1.0], "b": [2.0]}, False),
        ({"c": [2.0], "d": [1.0]}, False),
    ],
    ids=["swapped", "same", "only-renamed"],
)
def test_a_control_that_swaps_two_outputs_is_a_broken_port(
    control: dict[str, list[float]], broken: bool
) -> None:
    def arrays(spec: dict[str, list[float]]) -> dict[str, Any]:
        return {k: np.array(v, dtype=np.float32) for k, v in spec.items()}

    passing = arrays({"a": [1.0], "b": [2.0]})
    found = unbroken_problem(arrays(control), passing, [(passing, passing)])
    assert (found is None) == broken, found
