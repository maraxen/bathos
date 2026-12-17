"""Tests for Spec 261214 Part 1 Task 2 (G26 input_class/input_assertion) and Debt #4133 (G21 known_from with prior_runs)."""

from __future__ import annotations

import copy
import json
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from bathos.catalog import write_run
from bathos.parity.amend import amend_parity_record
from bathos.parity.amendments_g26 import classify_declaration_diff
from bathos.parity.badge import lint_rendered_text, validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.discrepancy import (
    parse_discrepancies_toml,
    redact_discrepancies_for_implementer,
    register_discrepancies,
    validate_discrepancy_entry,
)
from bathos.parity.g21 import (
    FLAG_DEVIATION_AFTER_RESULTS,
    FLAG_DEVIATION_UNEVIDENCED,
    FLAG_DISCREPANCY_BASIS_MISMATCH,
)
from bathos.parity.grader import grade_parity_record
from bathos.parity.judgement import append_judgement
from bathos.parity.record_audit import audit_parity_record
from bathos.parity.report import (
    build_parity_report,
    render_report_html,
    render_report_markdown,
    verify_parity_report,
)
from bathos.parity.schema import compute_cell_id, validate_declaration, validate_result_structure
from bathos.parity.store import ParityStore
from tests._parity_clock import freeze_ledger_clock, set_ledger_clock
from tests._parity_env_seed import install_code_key_seed
from tests._parity_judgements import install_declare_seed
from tests.test_parity_wp44 import (
    _JUDGE_ACTOR,
    _TEST_RUN_ACTOR_ID,
    _base_upstream_decl,
    _init_repo,
    _make_run,
    _setup_two_cell_workspace,
    _write_array_evidence,
)

_LEDGER_T0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    install_declare_seed(monkeypatch, sys.modules[__name__])
    freeze_ledger_clock(monkeypatch)
    set_ledger_clock(_LEDGER_T0)
    install_code_key_seed(monkeypatch)


def _cell_id(decl: dict, idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"],
        c["use_id"],
        c["knob_setting"],
        c["axis_value"],
        c["data_tier"],
        c["pairing"],
    )


class TestTask2AmendmentsInputClass:
    """Spec 261214 Part 1 Task 2: G26 diffing on input_class / input_assertion / added labelled cells."""

    def _base_decl(self) -> dict:
        return {
            "use": [{"id": "score-main", "parity_kind": "within_tolerance"}],
            "cell_plan": [
                {
                    "component_id": "scorer",
                    "use_id": "score-main",
                    "knob_setting": "default",
                    "axis_value": 1,
                    "data_tier": "toy",
                    "pairing": "fixture",
                    "pooling_rule": "all_runs",
                }
            ],
        }

    def test_input_class_diff_situations_and_negative_controls(self) -> None:
        base = self._base_decl()
        cid0 = _cell_id(base, 0)

        # 1. Label added to existing cell
        added_lbl = copy.deepcopy(base)
        added_lbl["cell_plan"][0]["input_class"] = "random"
        ents_add = classify_declaration_diff(base, added_lbl)
        assert [e.entry_id for e in ents_add] == [f"cell_plan:{cid0}.input_class"]
        assert ents_add[0].kind == "cell_plan_changed"
        assert ents_add[0].route is None
        assert ents_add[0].status == "uncleared"

        # 2. Label changed on existing cell
        changed_lbl = copy.deepcopy(added_lbl)
        changed_lbl["cell_plan"][0]["input_class"] = "exemplar"
        ents_chg = classify_declaration_diff(added_lbl, changed_lbl)
        assert [e.entry_id for e in ents_chg] == [f"cell_plan:{cid0}.input_class"]
        assert ents_chg[0].route is None

        # 3. Label removed from existing cell
        ents_rem = classify_declaration_diff(added_lbl, base)
        assert [e.entry_id for e in ents_rem] == [f"cell_plan:{cid0}.input_class"]
        assert ents_rem[0].route is None

        # 4. input_assertion added or covers/not_covers text edited
        rep_decl = copy.deepcopy(base)
        rep_decl["cell_plan"][0]["input_class"] = "representative"
        rep_decl["cell_plan"][0]["input_assertion"] = {
            "asserter": "Alice",
            "role": "record_user",
            "covers": "core benchmarks",
            "not_covers": "outliers",
        }
        rep_edited = copy.deepcopy(rep_decl)
        rep_edited["cell_plan"][0]["input_assertion"]["not_covers"] = "none"
        ents_ia = classify_declaration_diff(rep_decl, rep_edited)
        assert [e.entry_id for e in ents_ia] == [f"cell_plan:{cid0}.input_assertion"]
        assert ents_ia[0].route is None
        assert ents_ia[0].status == "uncleared"

        # 5. New cell added WITH input_class -> cell_added_labelled:<cid>
        new_labelled = copy.deepcopy(base)
        new_cell_lbl = copy.deepcopy(base["cell_plan"][0])
        new_cell_lbl["axis_value"] = 2
        new_cell_lbl["input_class"] = "bounded_random"
        new_labelled["cell_plan"].append(new_cell_lbl)
        cid1 = _cell_id(new_labelled, 1)
        ents_new_lbl = classify_declaration_diff(base, new_labelled)
        assert [e.entry_id for e in ents_new_lbl] == [f"cell_added_labelled:{cid1}"]
        assert ents_new_lbl[0].route is None
        assert ents_new_lbl[0].status == "uncleared"

        # Negative controls:
        # - New cell added WITHOUT label -> no entry
        new_unlabelled = copy.deepcopy(base)
        new_cell_plain = copy.deepcopy(base["cell_plan"][0])
        new_cell_plain["axis_value"] = 2
        new_unlabelled["cell_plan"].append(new_cell_plain)
        assert classify_declaration_diff(base, new_unlabelled) == []

        # - unlabelled_paper_declarations self-diff -> empty list
        assert classify_declaration_diff(base, base) == []

        # - rerun_declarations (labelled self-diff) -> empty list
        assert classify_declaration_diff(rep_decl, rep_decl) == []

    def test_input_class_post_results_amendment_reads_amended(self, tmp_path: Path) -> None:
        ws = _setup_two_cell_workspace(tmp_path, record_id="ic-amend-v1")
        decl_path: Path = ws["decl_path"]
        store: Path = ws["store"]
        cat: Path = ws["cat"]

        decl_raw = decl_path.read_text(encoding="utf-8")
        decl_obj = tomllib.loads(decl_raw)
        cid0 = _cell_id(decl_obj, 0)
        cid1 = _cell_id(decl_obj, 1)
        declare_parity_record(decl_path, parity_store=store)

        t_run = _LEDGER_T0 + timedelta(minutes=2)
        for cid, rid in ((cid0, "r-ic-0"), (cid1, "r-ic-1")):
            _write_array_evidence(
                store=store,
                cat=cat,
                decl_path=decl_path,
                record_id="ic-amend-v1",
                cell_id=cid,
                run_id=rid,
                ours_arr=np.array([1.0], dtype=np.float32),
                ref_arr=np.array([1.0], dtype=np.float32),
                input_ours="1" * 64,
                input_ref="1" * 64,
                timestamp=t_run,
            )

        g_before = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        assert g_before.result["clauses"][0]["axes"]["registration"]["value"] == "prospective"

        # Amend after results to add input_class to cell 1 (axis_value = 2)
        from bathos.observations import create_observation

        write_run(
            _make_run(
                decl_path,
                "r-ic-obs",
                epistemic_class="exploratory",
                timestamp=t_run + timedelta(seconds=5),
            ),
            cat,
        )
        obs = create_observation(
            run_id="r-ic-obs",
            text="Observed input class on cell 1 after initial run.",
            bears_on=f"cell_plan:{cid1}.input_class",
            catalog_dir=cat,
            project_root=ws["repo"],
        )
        append_judgement(
            store,
            {
                "id": "jdg_1c4a000000000001",
                "step": "amend",
                "subject": "amendment",
                "choice": "amend",
                "rationale": "Add input class label after results.",
                "alternatives": [{"option": "redeclare", "why_set_aside": "testing G26"}],
                "wrong_if": "label invalid",
                "observed": [obs.id],
                "evidence": [
                    {"observation_id": obs.id, "bears_on": [f"cell_plan:{cid1}.input_class"]}
                ],
                "why_original_wrong": "Missing input_class label on original declaration.",
                "actor": _JUDGE_ACTOR,
                "created_at": "2026-12-01T09:05:00+00:00",
            },
        )
        set_ledger_clock(_LEDGER_T0 + timedelta(minutes=5))
        updated_raw = decl_raw.replace(
            "axis_value = 2\n", 'axis_value = 2\ninput_class = "exemplar"\n', 1
        )
        assert 'input_class = "exemplar"' in updated_raw
        decl_path.write_text(updated_raw, encoding="utf-8")
        amend_parity_record(
            decl_path,
            judgement_id="jdg_1c4a000000000001",
            reason="post-result label addition",
            phase="post_results",
            parity_store=store,
            catalog_dir=cat,
        )

        # Re-run cell evidence under amended declaration
        t_run2 = _LEDGER_T0 + timedelta(minutes=6)
        for cid, rid in ((cid0, "r-ic-0-v2"), (cid1, "r-ic-1-v2")):
            _write_array_evidence(
                store=store,
                cat=cat,
                decl_path=decl_path,
                record_id="ic-amend-v1",
                cell_id=cid,
                run_id=rid,
                ours_arr=np.array([1.0], dtype=np.float32),
                ref_arr=np.array([1.0], dtype=np.float32),
                input_ours="1" * 64,
                input_ref="1" * 64,
                timestamp=t_run2,
            )

        g_after = grade_parity_record(
            decl_path, parity_store=store, catalog_dir=cat, track_run=False
        )
        assert g_after.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
        am_ids = {a["entry_id"] for a in g_after.result["amendments"]}
        assert f"cell_plan:{cid1}.input_class" in am_ids
        assert all(
            a["status"] == "uncleared"
            for a in g_after.result["amendments"]
            if a["entry_id"] == f"cell_plan:{cid1}.input_class"
        )


def _setup_source_established_defect(
    tmp_path: Path,
    *,
    src_record_id: str = "src-clean-v1",
    src_disc_id: str = "D-ORIG",
    prior_runs: list[str] | None = None,
    src_pb: str = "pre_results",
    src_kind: str = "code_defect",
    src_loc: str = "upstream_mod.py:42",
    grade_source: bool = True,
    post_results_disc: bool = False,
) -> dict:
    """Create a source record workspace that establishes a code_defect (or defective negative variant)."""
    src_ws_dir = tmp_path / "src_ws"
    src_ws_dir.mkdir(parents=True, exist_ok=True)
    ws = _setup_two_cell_workspace(src_ws_dir, record_id=src_record_id)
    decl_path: Path = ws["decl_path"]
    store: Path = ws["store"]
    cat: Path = ws["cat"]

    raw_text = decl_path.read_text(encoding="utf-8")
    if prior_runs:
        raw_text = raw_text.replace("prior_runs = []", f"prior_runs = {json.dumps(prior_runs)}")
    parts = raw_text.split("axis_value = 2\n", 1)
    if src_kind == "code_defect":
        raw_text = (
            parts[0]
            + "axis_value = 2\n"
            + parts[1].replace(
                'tolerance_id = "f32-owner"\n',
                f'tolerance_id = "f32-owner"\nincompatibility = {{ class = "reference_defect", discrepancy_id = "{src_disc_id}", behaviour = "corrected" }}\n',
                1,
            )
        )
    else:
        raw_text = (
            parts[0]
            + "axis_value = 2\n"
            + parts[1].replace(
                'tolerance_id = "f32-owner"\n',
                f'tolerance_id = "f32-owner"\ndiscrepancy_id = "{src_disc_id}"\n',
                1,
            )
        )
    decl_path.write_text(raw_text, encoding="utf-8")
    decl = tomllib.loads(raw_text)
    cid0 = _cell_id(decl, 0)
    cid1 = _cell_id(decl, 1)

    set_ledger_clock(_LEDGER_T0)
    declare_parity_record(decl_path, parity_store=store)

    disc_path = decl_path.with_name(f"{src_record_id}.discrepancies.bth.toml")
    pb_line = f'prediction_basis = "{src_pb}"\n' if src_pb else ""
    disc_toml = (
        "[[discrepancy]]\n"
        f'id = "{src_disc_id}"\n'
        'topic = "upstream off-by-one bug"\n'
        f'kind = "{src_kind}"\n'
        'we_follow = "upstream-ref"\n'
        + pb_line
        + 'reproduction_run_id = "r-src-repro"\n'
        + 'our_test_run_id = "r-src-our"\n'
        + f'normal_cell_ids = ["{cid0}"]\n'
        + "[[discrepancy.locations]]\n"
        + 'source = "upstream-ref"\n'
        + f'at = "{src_loc}"\n'
        + 'says = "off-by-one window"\n'
        + "[discrepancy.effect]\n"
        + "measured = false\n"
    )
    disc_path.write_text(disc_toml, encoding="utf-8")

    t_runs = _LEDGER_T0 + timedelta(minutes=2)
    if post_results_disc:
        set_ledger_clock(_LEDGER_T0 + timedelta(minutes=3))
        reg = register_discrepancies(
            disc_path, record_id=src_record_id, parity_store=store, decl_path=decl_path
        )
    else:
        set_ledger_clock(_LEDGER_T0 + timedelta(seconds=10))
        reg = register_discrepancies(
            disc_path, record_id=src_record_id, parity_store=store, decl_path=decl_path
        )

    write_run(_make_run(decl_path, "r-src-repro", timestamp=t_runs, outcome="pass"), cat)
    write_run(
        _make_run(decl_path, "r-src-our", timestamp=t_runs, metadata={"actor": _TEST_RUN_ACTOR_ID}),
        cat,
    )
    _write_array_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=src_record_id,
        cell_id=cid0,
        run_id="r-src-c0",
        ours_arr=np.array([1.0], dtype=np.float32),
        ref_arr=np.array([1.0], dtype=np.float32),
        input_ours="1" * 64,
        input_ref="2" * 64,
        timestamp=t_runs,
    )
    _write_array_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=src_record_id,
        cell_id=cid1,
        run_id="r-src-c1",
        ours_arr=np.array([1.0], dtype=np.float32),
        ref_arr=np.array([9.0], dtype=np.float32),
        input_ours="3" * 64,
        input_ref="4" * 64,
        timestamp=t_runs + timedelta(seconds=1),
    )

    res_sha = None
    res_obj = None
    if grade_source:
        g_src = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, track_run=False)
        res_obj = g_src.result
        res_sha = ParityStore(store).put_bytes(g_src.result_path.read_bytes())

    return {
        "ws": ws,
        "store": store,
        "cat": cat,
        "src_record_id": src_record_id,
        "src_disc_id": src_disc_id,
        "src_created": reg.created_by_id[src_disc_id],
        "src_result_sha256": res_sha,
        "src_result": res_obj,
        "src_decl_path": decl_path,
        "cid0": cid0,
        "cid1": cid1,
    }


def _setup_target_with_prior_runs(
    base_dir: Path,
    *,
    store: Path,
    cat: Path,
    target_record_id: str = "tgt-prior-v1",
    prior_runs: list[str] | None = None,
    disc_id: str = "D-NEW",
    kind: str = "code_defect",
    loc_at: str = "upstream_mod.py:42",
    known_from: dict | None = None,
    target_pb: str = "pre_results",
    declare_at: datetime | None = None,
    disc_at: datetime | None = None,
    run_at: datetime | None = None,
    include_repro_and_test: bool = True,
    incompat_known_from: dict | None = None,
) -> dict:
    """Create a target record sharing *store* and *cat* with honest prior_runs."""
    base_dir.mkdir(parents=True, exist_ok=True)
    repo = _init_repo(base_dir)
    decl_path = repo / f"{target_record_id}.parity.bth.toml"
    raw_text = _base_upstream_decl(target_record_id).replace(
        'applies_to = ["model"]',
        'applies_to = ["model", "decoder", "scorer"]',
    ) + (
        "\n[[cell_plan]]\n"
        'use_id = "score-main"\n'
        'component_id = "decoder"\n'
        'knob_setting = "default"\n'
        "axis_value = 2\n"
        'data_tier = "toy"\n'
        'pairing = "fixture"\n'
        'pooling_rule = "all_runs"\n'
        'tolerance_id = "f32-owner"\n'
    )
    eff_prior = ["prior-run-001"] if prior_runs is None else prior_runs
    raw_text = raw_text.replace("prior_runs = []", f"prior_runs = {json.dumps(eff_prior)}")
    parts = raw_text.split("axis_value = 2\n", 1)
    if kind == "code_defect":
        incompat_extra = (
            f", known_from = {{ record_id = {json.dumps(incompat_known_from['record_id'])}, discrepancy_id = {json.dumps(incompat_known_from['discrepancy_id'])} }}"
            if incompat_known_from is not None
            else ""
        )
        raw_text = (
            parts[0]
            + "axis_value = 2\n"
            + parts[1].replace(
                'tolerance_id = "f32-owner"\n',
                f'tolerance_id = "f32-owner"\nincompatibility = {{ class = "reference_defect", discrepancy_id = "{disc_id}", behaviour = "corrected"{incompat_extra} }}\n',
                1,
            )
        )
    else:
        raw_text = (
            parts[0]
            + "axis_value = 2\n"
            + parts[1].replace(
                'tolerance_id = "f32-owner"\n',
                f'tolerance_id = "f32-owner"\ndiscrepancy_id = "{disc_id}"\n',
                1,
            )
        )
    decl_path.write_text(raw_text, encoding="utf-8")
    decl = tomllib.loads(raw_text)
    cid0 = _cell_id(decl, 0)
    cid1 = _cell_id(decl, 1)

    t_decl = declare_at or (_LEDGER_T0 + timedelta(minutes=10))
    t_disc = disc_at or (_LEDGER_T0 + timedelta(minutes=11))
    t_run = run_at or (_LEDGER_T0 + timedelta(minutes=12))

    set_ledger_clock(t_decl)
    declare_parity_record(decl_path, parity_store=store)

    disc_path = decl_path.with_name(f"{target_record_id}.discrepancies.bth.toml")
    kf_block = ""
    if known_from is not None:
        kf_lines = ["[discrepancy.known_from]"]
        for k, v in known_from.items():
            if v is not None:
                kf_lines.append(f"{k} = {json.dumps(v)}")
        kf_block = "\n".join(kf_lines) + "\n"
    pb_line = f'prediction_basis = "{target_pb}"\n' if target_pb else ""
    extra_pol = (
        'reason = "policy"\njudgement_id = "jdg_pol_4133_0001"\n'
        if kind == "policy_difference"
        else ""
    )
    disc_toml = (
        "[[discrepancy]]\n"
        f'id = "{disc_id}"\n'
        'topic = "upstream off-by-one bug"\n'
        f'kind = "{kind}"\n'
        + (
            'we_follow = "neither"\n'
            if kind == "policy_difference"
            else 'we_follow = "upstream-ref"\n'
        )
        + extra_pol
        + pb_line
        + (
            f'reproduction_run_id = "r-tgt-repro-{target_record_id}"\n'
            f'our_test_run_id = "r-tgt-our-{target_record_id}"\n'
            if include_repro_and_test
            else ""
        )
        + f'normal_cell_ids = ["{cid0}"]\n'
        + "[[discrepancy.locations]]\n"
        + 'source = "upstream-ref"\n'
        + f'at = "{loc_at}"\n'
        + 'says = "off-by-one window"\n'
        + "[discrepancy.effect]\n"
        + "measured = false\n"
        + kf_block
    )
    disc_path.write_text(disc_toml, encoding="utf-8")

    set_ledger_clock(t_disc)
    reg = register_discrepancies(
        disc_path, record_id=target_record_id, parity_store=store, decl_path=decl_path
    )

    if include_repro_and_test:
        write_run(
            _make_run(
                decl_path, f"r-tgt-repro-{target_record_id}", timestamp=t_run, outcome="pass"
            ),
            cat,
        )
        write_run(
            _make_run(
                decl_path,
                f"r-tgt-our-{target_record_id}",
                timestamp=t_run,
                metadata={"actor": _TEST_RUN_ACTOR_ID},
            ),
            cat,
        )

    _write_array_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=target_record_id,
        cell_id=cid0,
        run_id=f"r-tgt-c0-{target_record_id}",
        ours_arr=np.array([1.0], dtype=np.float32),
        ref_arr=np.array([1.0], dtype=np.float32),
        input_ours="5" * 64,
        input_ref="6" * 64,
        timestamp=t_run,
    )
    _write_array_evidence(
        store=store,
        cat=cat,
        decl_path=decl_path,
        record_id=target_record_id,
        cell_id=cid1,
        run_id=f"r-tgt-c1-{target_record_id}",
        ours_arr=np.array([1.0], dtype=np.float32),
        ref_arr=np.array([9.0], dtype=np.float32),
        input_ours="7" * 64,
        input_ref="8" * 64,
        timestamp=t_run + timedelta(seconds=1),
    )

    return {
        "repo": repo,
        "decl_path": decl_path,
        "disc_path": disc_path,
        "decl": decl,
        "cid0": cid0,
        "cid1": cid1,
        "created_id": reg.created_by_id[disc_id],
    }


class TestDebt4133G21PriorRunsCredit:
    """Debt #4133: credit a pre-registered, independently established code_defect from another record."""

    def test_positive_credit_with_honest_prior_runs_report_verify_and_audit(
        self, tmp_path: Path
    ) -> None:
        src = _setup_source_established_defect(tmp_path)
        src_dev_cell = next(c for c in src["src_result"]["cells"] if c["cell_id"] == src["cid1"])
        assert src_dev_cell["verdict"] == "declared_deviation"

        tgt = _setup_target_with_prior_runs(
            tmp_path / "tgt_ok",
            store=src["store"],
            cat=src["cat"],
            known_from={
                "record_id": src["src_record_id"],
                "discrepancy_id": src["src_disc_id"],
                "result_sha256": src["src_result_sha256"],
            },
        )

        g = grade_parity_record(
            tgt["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        by_cid = {c["cell_id"]: c for c in g.result["cells"]}
        assert by_cid[tgt["cid0"]]["verdict"] == "pass"
        dev_cell = by_cid[tgt["cid1"]]
        assert dev_cell["verdict"] == "declared_deviation"
        assert dev_cell["deviation_category"] == "defect"
        assert dev_cell["known_from"]["record_id"] == src["src_record_id"]
        assert dev_cell["known_from"]["discrepancy_id"] == src["src_disc_id"]
        assert dev_cell["known_from"]["result_sha256"] == src["src_result_sha256"]
        assert FLAG_DEVIATION_AFTER_RESULTS not in dev_cell["flags"]
        assert FLAG_DISCREPANCY_BASIS_MISMATCH not in dev_cell["flags"]
        assert g.result["cell_counts"]["known_defect_deviations"] == 1
        assert g.result["clauses"][0]["axes"]["registration"]["value"] == "retrospective"
        assert not any(a["entry_id"].startswith("discrepancy:") for a in g.result["amendments"])
        assert validate_result_structure(g.result) == []
        parsed_ok_disc = parse_discrepancies_toml(tgt["disc_path"].read_bytes())
        red = redact_discrepancies_for_implementer(parsed_ok_disc)
        assert red.document["discrepancy"][0]["known_from"]["record_id"] == src["src_record_id"]

        # Verify grade --verify replay reproduces deterministically
        g_ver = grade_parity_record(
            tgt["decl_path"],
            parity_store=src["store"],
            catalog_dir=src["cat"],
            output_path=g.result_path,
            verify=True,
            track_run=False,
        )
        assert g_ver.verified is True

        # Report + T0/T1 badge + ReportLintError compliance + verify_parity_report
        rep_path, rep = build_parity_report(
            g.result_path,
            decl_path=tgt["decl_path"],
            parity_store=src["store"],
            catalog_dir=src["cat"],
        )
        assert "known-defect deviations (1)" in rep["badge"]["t1"]
        assert "known-defect deviations" not in rep["badge"]["t0"]
        assert "deviations: defect 1 (1 of 2 inputs)" in rep["badge"]["t0"]
        assert (
            validate_badge(
                rep["badge"]["t0"],
                rep["badge"]["t1"],
                {k: v for k, v in rep.items() if k != "badge"},
            )
            == []
        )
        checks_pending = any(
            cl["axes"]["assurance"]["value"] == "PROVISIONAL" for cl in rep["clauses"]
        )
        assert lint_rendered_text(rep["badge"]["t0"], checks_pending=checks_pending) == []
        assert lint_rendered_text(rep["badge"]["t1"], checks_pending=checks_pending) == []
        md = render_report_markdown(rep)
        html_doc = render_report_html(rep)
        assert "D-NEW" in json.dumps(rep["discrepancies"])
        assert rep["discrepancies"]["entries"][0]["known_from"]["record_id"] == src["src_record_id"]
        assert (
            verify_parity_report(rep_path, parity_store=src["store"], catalog_dir=src["cat"])[
                "verified"
            ]
            is True
        )
        assert md and html_doc

        # Audit passes cleanly with zero breaks
        audit = audit_parity_record(
            g.result_path,
            decl_path=tgt["decl_path"],
            report_path=rep_path,
            parity_store=src["store"],
            catalog_dir=src["cat"],
            track_run=False,
        )
        assert audit["ok"] is True, audit["breaks"]
        assert audit["breaks"] == []

    def test_negative_controls_fail_closed(self, tmp_path: Path) -> None:
        src = _setup_source_established_defect(tmp_path / "base_src")

        # NC1: prior_runs non-empty WITHOUT known_from still fails closed
        nc1 = _setup_target_with_prior_runs(
            tmp_path / "nc1",
            store=src["store"],
            cat=src["cat"],
            target_record_id="tgt-nc1",
            known_from=None,
        )
        g1 = grade_parity_record(
            nc1["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c1 = next(c for c in g1.result["cells"] if c["cell_id"] == nc1["cid1"])
        assert c1["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c1["flags"]

        # NC2: policy_difference with known_from rejected by validator AND fails G21
        bad_pol = {
            "id": "D-POL",
            "topic": "policy",
            "kind": "policy_difference",
            "we_follow": "neither",
            "reason": "different policy",
            "known_from": {"record_id": src["src_record_id"], "discrepancy_id": src["src_disc_id"]},
        }
        assert any("known_from" in iss for iss in validate_discrepancy_entry(bad_pol))

        # NC3: Self-crediting (known_from.record_id == target_record_id) fails G21 & audit
        nc3 = _setup_target_with_prior_runs(
            tmp_path / "nc3",
            store=src["store"],
            cat=src["cat"],
            target_record_id="tgt-nc3",
            known_from={
                "record_id": "tgt-nc3",
                "discrepancy_id": "D-NEW",
            },
        )
        g3 = grade_parity_record(
            nc3["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c3 = next(c for c in g3.result["cells"] if c["cell_id"] == nc3["cid1"])
        assert c3["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c3["flags"]
        aud3 = audit_parity_record(
            g3.result_path,
            decl_path=nc3["decl_path"],
            parity_store=src["store"],
            catalog_dir=src["cat"],
            track_run=False,
        )
        assert aud3["ok"] is False

        # NC4: Source record itself had non-empty prior_runs -> fails closed
        src_dirty = _setup_source_established_defect(
            tmp_path / "src_dirty",
            src_record_id="src-prior-v1",
            prior_runs=["older-run-1"],
        )
        nc4 = _setup_target_with_prior_runs(
            tmp_path / "nc4",
            store=src_dirty["store"],
            cat=src_dirty["cat"],
            target_record_id="tgt-nc4",
            known_from={
                "record_id": src_dirty["src_record_id"],
                "discrepancy_id": src_dirty["src_disc_id"],
                "result_sha256": src_dirty["src_result_sha256"],
            },
        )
        g4 = grade_parity_record(
            nc4["decl_path"],
            parity_store=src_dirty["store"],
            catalog_dir=src_dirty["cat"],
            track_run=False,
        )
        c4 = next(c for c in g4.result["cells"] if c["cell_id"] == nc4["cid1"])
        assert c4["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c4["flags"]

        # NC5: Ungraded source record (no result in store) -> fails closed
        src_ungraded = _setup_source_established_defect(
            tmp_path / "src_ungraded",
            src_record_id="src-ungraded-v1",
            grade_source=False,
        )
        nc5 = _setup_target_with_prior_runs(
            tmp_path / "nc5",
            store=src_ungraded["store"],
            cat=src_ungraded["cat"],
            target_record_id="tgt-nc5",
            known_from={
                "record_id": src_ungraded["src_record_id"],
                "discrepancy_id": src_ungraded["src_disc_id"],
            },
        )
        g5 = grade_parity_record(
            nc5["decl_path"],
            parity_store=src_ungraded["store"],
            catalog_dir=src_ungraded["cat"],
            track_run=False,
        )
        c5 = next(c for c in g5.result["cells"] if c["cell_id"] == nc5["cid1"])
        assert c5["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c5["flags"]

        # NC6: Source discrepancy was post_hoc -> fails closed
        src_ph = _setup_source_established_defect(
            tmp_path / "src_ph",
            src_record_id="src-ph-v1",
            src_pb="post_hoc",
        )
        nc6 = _setup_target_with_prior_runs(
            tmp_path / "nc6",
            store=src_ph["store"],
            cat=src_ph["cat"],
            target_record_id="tgt-nc6",
            known_from={
                "record_id": src_ph["src_record_id"],
                "discrepancy_id": src_ph["src_disc_id"],
                "result_sha256": src_ph["src_result_sha256"],
            },
        )
        g6 = grade_parity_record(
            nc6["decl_path"],
            parity_store=src_ph["store"],
            catalog_dir=src_ph["cat"],
            track_run=False,
        )
        c6 = next(c for c in g6.result["cells"] if c["cell_id"] == nc6["cid1"])
        assert c6["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c6["flags"]

        # NC7: Mismatched defect locations -> fails closed
        nc7 = _setup_target_with_prior_runs(
            tmp_path / "nc7",
            store=src["store"],
            cat=src["cat"],
            target_record_id="tgt-nc7",
            loc_at="completely_different.py:999",
            known_from={
                "record_id": src["src_record_id"],
                "discrepancy_id": src["src_disc_id"],
                "result_sha256": src["src_result_sha256"],
            },
        )
        g7 = grade_parity_record(
            nc7["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c7 = next(c for c in g7.result["cells"] if c["cell_id"] == nc7["cid1"])
        assert c7["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c7["flags"]

        # NC8: Target discrepancy registered AFTER target's graded cell runs -> fails closed
        nc8 = _setup_target_with_prior_runs(
            tmp_path / "nc8",
            store=src["store"],
            cat=src["cat"],
            target_record_id="tgt-nc8",
            declare_at=_LEDGER_T0 + timedelta(minutes=20),
            run_at=_LEDGER_T0 + timedelta(minutes=21),
            disc_at=_LEDGER_T0 + timedelta(minutes=25),
            known_from={
                "record_id": src["src_record_id"],
                "discrepancy_id": src["src_disc_id"],
                "result_sha256": src["src_result_sha256"],
            },
        )
        g8 = grade_parity_record(
            nc8["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c8 = next(c for c in g8.result["cells"] if c["cell_id"] == nc8["cid1"])
        assert c8["verdict"] == "fail"
        assert (
            FLAG_DISCREPANCY_BASIS_MISMATCH in c8["flags"]
            or FLAG_DEVIATION_AFTER_RESULTS in c8["flags"]
        )

        # NC9: Missing reproduction/our_test runs on target -> still fails deviation_unevidenced
        nc9 = _setup_target_with_prior_runs(
            tmp_path / "nc9",
            store=src["store"],
            cat=src["cat"],
            target_record_id="tgt-nc9",
            include_repro_and_test=False,
            known_from={
                "record_id": src["src_record_id"],
                "discrepancy_id": src["src_disc_id"],
                "result_sha256": src["src_result_sha256"],
            },
        )
        g9 = grade_parity_record(
            nc9["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c9 = next(c for c in g9.result["cells"] if c["cell_id"] == nc9["cid1"])
        assert c9["verdict"] == "fail"
        assert FLAG_DEVIATION_UNEVIDENCED in c9["flags"]

        # NC10: Chaining R3 -> R2 -> R1 (where R2 credited from R1) -> R3 fails closed!
        tgt_r2 = _setup_target_with_prior_runs(
            tmp_path / "r2_chain",
            store=src["store"],
            cat=src["cat"],
            target_record_id="r2-credited-v1",
            prior_runs=[],
            declare_at=_LEDGER_T0 + timedelta(minutes=30),
            disc_at=_LEDGER_T0 + timedelta(minutes=31),
            run_at=_LEDGER_T0 + timedelta(minutes=32),
            known_from={
                "record_id": src["src_record_id"],
                "discrepancy_id": src["src_disc_id"],
                "result_sha256": src["src_result_sha256"],
            },
        )
        g_r2 = grade_parity_record(
            tgt_r2["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        r2_sha = ParityStore(src["store"]).put_bytes(g_r2.result_path.read_bytes())
        tgt_r3 = _setup_target_with_prior_runs(
            tmp_path / "r3_chain",
            store=src["store"],
            cat=src["cat"],
            target_record_id="r3-launder-v1",
            declare_at=_LEDGER_T0 + timedelta(minutes=40),
            disc_at=_LEDGER_T0 + timedelta(minutes=41),
            run_at=_LEDGER_T0 + timedelta(minutes=42),
            known_from={
                "record_id": "r2-credited-v1",
                "discrepancy_id": "D-NEW",
                "result_sha256": r2_sha,
            },
        )
        g_r3 = grade_parity_record(
            tgt_r3["decl_path"], parity_store=src["store"], catalog_dir=src["cat"], track_run=False
        )
        c_r3 = next(c for c in g_r3.result["cells"] if c["cell_id"] == tgt_r3["cid1"])
        assert c_r3["verdict"] == "fail"
        assert FLAG_DISCREPANCY_BASIS_MISMATCH in c_r3["flags"]

        # NC11: schema.py incompatibility.known_from forbidden on non-reference_defect & clean-room redaction
        bad_decl = copy.deepcopy(tomllib.loads(nc1["decl_path"].read_text(encoding="utf-8")))
        bad_decl["cell_plan"][1]["incompatibility"] = {
            "class": "convention",
            "evidence": "some note",
            "fallback_use": copy.deepcopy(bad_decl["use"][0]),
            "known_from": {"record_id": "other-v1", "discrepancy_id": "D-1"},
        }
        assert any(i.code == "G01_FORBIDDEN_FIELD" for i in validate_declaration(bad_decl))

        parsed_nc_disc = parse_discrepancies_toml(nc7["disc_path"].read_bytes())
        red = redact_discrepancies_for_implementer(parsed_nc_disc)
        assert red.document["discrepancy"][0]["known_from"]["record_id"] == src["src_record_id"]
