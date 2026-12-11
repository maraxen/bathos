"""Tests for WP05e (#6958): G08, G09, G19, axes.py:348 waiver dedup, badge, evidence, portable."""

from __future__ import annotations

import ast
import hashlib
import importlib.resources
import json
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np
import pytest

from bathos.catalog import init_catalog, write_run
from bathos.errors import ParityVerifyError
from bathos.parity.axes import ACTIVE_G_CODES, compute_axes_and_clauses
from bathos.parity.badge import render_t0, render_t1, validate_badge
from bathos.parity.declare import declare_parity_record
from bathos.parity.evidence import (
    CellEvidenceError,
    load_cell_evidence_for_record,
    validate_cell_evidence,
    write_cell_evidence,
)
from bathos.parity.grader import grade_parity_record
from bathos.parity.judgement import append_judgement
from bathos.parity.portable import export_portable_record, import_portable_record
from bathos.parity.report import build_parity_report
from bathos.parity.schema import compute_cell_id
from bathos.parity.store import ParityStore
from bathos.registry.alias_map import RefusalWaiver, alias_map_sha256
from bathos.registry.models import (
    AliasEntry,
    AxisBounds,
    AxisEntry,
    DriftRecord,
    KnobEntry,
    ReferenceSurface,
    RegistrySnapshot,
)
from bathos.registry.proving import ProvingEntryResult, ProvingRecord
from bathos.registry.store import save_drift_record, save_proving_record, save_registry
from bathos.schema import Run
from tests._parity_clock import freeze_ledger_clock, set_ledger_clock
from tests._parity_compared_calls import both_sides, matching_both_sides, seed_passing_nc
from tests._parity_env_seed import install_code_key_seed, without_declared_frameworks
from tests._parity_judgements import (
    install_declare_seed,
    render_test_declaration,
)
from tests._parity_registry_seed import seed_verified_registry

AS_OF_FIXED = "2026-12-01T12:00:00+00:00"


@pytest.fixture(autouse=True)
def _seed_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_ledger_clock(monkeypatch)
    install_code_key_seed(monkeypatch)
    install_declare_seed(monkeypatch, sys.modules[__name__])


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".bth.toml").write_text('[project]\nslug = "demo"\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "a.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "--no-verify", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def _cell_id(decl: dict[str, Any], idx: int = 0) -> str:
    c = decl["cell_plan"][idx]
    return compute_cell_id(
        c["component_id"], c["use_id"], c["knob_setting"], c["axis_value"], c["data_tier"], c["pairing"]
    )


def _write_demo_decl(
    repo: Path,
    *,
    record_id: str,
    registry_id: str,
    drift_max_age: int = 30,
    extra_toml: str = "",
) -> Path:
    raw = without_declared_frameworks(
        render_test_declaration(record_id, impl_name="aminx").replace(
            'kind = "sealed_dump"\n'
            'identity = { dump_sha256 = "9f8e7d6c5b4a392817263544536271809f8e7d6c5b4a39281726354453627180", producer_run_id = "run_prod_71c2", upstream_commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
            'kind = "upstream_live"\n'
            'identity = { repo = "https://bathos-tests.invalid/u", commit = "4f8e2c1a9b7d6e5f4a3c2b1d0e9f8a7b6c5d4e3f" }',
        )
    )
    parsed = tomllib.loads(raw)
    old_reg_id = parsed["registry"]["registry_id"]
    raw = raw.replace(f'registry_id = "{old_reg_id}"', f'registry_id = "{registry_id}"')
    raw = raw.replace("drift_status_max_age_days = 30", f"drift_status_max_age_days = {drift_max_age}")
    if extra_toml:
        raw = raw + "\n" + extra_toml
    decl_path = repo / f"{record_id}.parity.bth.toml"
    decl_path.write_text(raw, encoding="utf-8")
    return decl_path


def _add_passing_run_and_evidence(
    store: Path,
    cat: Path,
    decl_path: Path,
    record_id: str,
    cell_id: str,
    run_id: str,
    *,
    ours_val: float = 1.0,
    ref_val: float = 1.0,
    input_shapes: dict[str, int] | None = None,
    timestamp: str = "2026-11-30T12:00:00+00:00",
) -> None:
    decl_sha = hashlib.sha256(decl_path.read_bytes()).hexdigest()
    write_run(
        Run(
            id=run_id,
            project_slug="demo",
            command="bth run ev.py",
            argv=[],
            git_hash="0" * 40,
            git_branch="main",
            git_dirty=False,
            declaration_blob_sha256=decl_sha,
            epistemic_class="confirmatory",
            stage_name="validation",
            env_completeness="complete",
            exit_code=0,
            status="completed",
            outcome="pass",
            timestamp=timestamp,
        ),
        cat,
    )
    _oa = np.array([ours_val], dtype=np.float32)
    _ra = np.array([ref_val], dtype=np.float32)
    write_cell_evidence(
        store=store,
        record_id=record_id,
        cell_id=cell_id,
        run_id=run_id,
        ours_arrays={"scores": _oa},
        reference_arrays={"scores": _ra},
        input_sha256={"ours": ["a" * 64], "reference": ["a" * 64]},
        compared_calls=matching_both_sides({"scores": _oa}, {"scores": _ra}),
        input_shapes=input_shapes,
    )
    seed_passing_nc(store, cat, record_id, "score-main", nc_run_id=f"nc-{record_id}")


def _seed_waiver_judgement(store: Path, jid: str) -> None:
    append_judgement(
        store,
        {
            "id": jid,
            "step": "choose_metric",
            "subject": f"waiver:{jid}",
            "choice": "waive out of scope knob",
            "rationale": "Out of scope for this record.",
            "alternatives": [{"option": "implement knob", "why_set_aside": "out of scope for Ring 2"}],
            "wrong_if": "the knob is needed by consumers",
            "actor": {
                "kind": "agent",
                "name": "spec",
                "model": "claude-x",
                "session_id": "s1",
                "dispatch_id": "dsp_a1b2c3d4e5f60001",
                "agent_id": "a1",
            },
            "created_at": "2026-11-20T00:00:00+00:00",
        },
        mirror=None,
    )


def _make_knob(ref: str, *, repo: str = "frustra") -> KnobEntry:
    slug, _, dest = ref.partition("__")
    return KnobEntry(
        repo=repo,
        ref=ref,
        type="bool",
        default_repr="False",
        source="src.py",
        line=1,
        resolved=True,
        slug=slug,
        dest=dest,
    )


class TestNC1AndNC2G08RegistryAndDrift:
    def test_nc1_missing_corrupt_drift_statuses_and_stale_age(self, tmp_path: Path) -> None:
        # 1. Missing registry -> pass flips to inconclusive (registry_unverified), T1 emits qualifier
        r_miss = tmp_path / "missing"
        _init_repo(r_miss / "repo")
        store_m = r_miss / "store"
        cat_m = r_miss / "cat"
        init_catalog(cat_m)
        unseeded_reg = hashlib.sha256(b"never-seeded").hexdigest()
        decl_m = _write_demo_decl(r_miss / "repo", record_id="nc1-miss-v1", registry_id=unseeded_reg)
        declare_parity_record(decl_m, parity_store=store_m)
        cid_m = _cell_id(tomllib.loads(decl_m.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(store_m, cat_m, decl_m, "nc1-miss-v1", cid_m, "r-miss-1")

        g_miss = grade_parity_record(decl_m, parity_store=store_m, catalog_dir=cat_m, as_of=AS_OF_FIXED, track_run=False)
        assert g_miss.result["cells"][0]["verdict"] == "inconclusive"
        assert "registry_unverified" in g_miss.result["cells"][0]["flags"]
        assert g_miss.result["grade_inputs"]["drift_run_id"] is None
        assert g_miss.result["grade_inputs"]["drift_result_sha256"] is None
        _, rep_miss = build_parity_report(g_miss.result_path, decl_path=decl_m, parity_store=store_m, catalog_dir=cat_m)
        assert "registry unverified" in rep_miss["badge"]["t1"]
        assert "registry unverified" not in rep_miss["badge"]["t0"]

        # 2. Corrupt registry manifest -> inconclusive + registry_unverified
        r_corr = tmp_path / "corrupt"
        _init_repo(r_corr / "repo")
        store_c = r_corr / "store"
        cat_c = r_corr / "cat"
        init_catalog(cat_c)
        snap_c, _ = seed_verified_registry(store_c, drift_timestamp="2026-11-30T10:00:00+00:00")
        (store_c / "registries" / snap_c.registry_id / "manifest.json").write_text("{broken", encoding="utf-8")
        decl_c = _write_demo_decl(r_corr / "repo", record_id="nc1-corr-v1", registry_id=snap_c.registry_id)
        declare_parity_record(decl_c, parity_store=store_c)
        cid_c = _cell_id(tomllib.loads(decl_c.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(store_c, cat_c, decl_c, "nc1-corr-v1", cid_c, "r-corr-1")
        g_corr = grade_parity_record(decl_c, parity_store=store_c, catalog_dir=cat_c, as_of=AS_OF_FIXED, track_run=False)
        assert g_corr.result["cells"][0]["verdict"] == "inconclusive"
        assert "registry_unverified" in g_corr.result["cells"][0]["flags"]

        # 3. Missing drift, not_run, drift(pinned), and stale drift age (> max_age_days)
        # Also verify fail and not_run cells keep their verdict while gaining registry_unverified!
        for case_name, drift_status, drift_ts in (
            ("drift_missing", None, None),
            ("not_run", "not_run", "2026-12-01T10:00:00+00:00"),
            ("drift_pinned", "drift(pinned)", "2026-12-01T10:00:00+00:00"),
            ("stale_age", "pass", "2026-10-31T11:59:59+00:00"),  # > 30d at 2026-12-01T12:00:00
        ):
            sub = tmp_path / case_name
            _init_repo(sub / "repo")
            st = sub / "store"
            ct = sub / "cat"
            init_catalog(ct)
            snap_s = RegistrySnapshot.build(ReferenceSurface(commits={"u": "a" * 40}, knobs=()), (), ())
            save_registry(ParityStore(st), snap_s)
            if drift_status is not None and drift_ts is not None:
                save_drift_record(
                    ParityStore(st),
                    DriftRecord(
                        drift_run_id=f"d-{case_name}",
                        registry_id=snap_s.registry_id,
                        status=drift_status,
                        status_detail=drift_status,
                        timestamp=drift_ts,
                    ),
                )
            extra_cells = (
                '[[cell_plan]]\nuse_id = "score-main"\ncomponent_id = "model"\n'
                'knob_setting = { mode = "fail_cell" }\naxis_value = { input = "example" }\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n\n'
                '[[cell_plan]]\nuse_id = "score-main"\ncomponent_id = "model"\n'
                'knob_setting = { mode = "not_run_cell" }\naxis_value = { input = "example" }\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\ntolerance_id = "f32-owner"\n'
            )
            dpath = _write_demo_decl(
                sub / "repo",
                record_id=f"nc1-{case_name.replace('_', '-')}-v1",
                registry_id=snap_s.registry_id,
                extra_toml=extra_cells,
            )
            declare_parity_record(dpath, parity_store=st)
            parsed = tomllib.loads(dpath.read_text(encoding="utf-8"))
            cid_pass = _cell_id(parsed, 0)
            cid_fail = _cell_id(parsed, 1)
            cid_nr = _cell_id(parsed, 2)
            _add_passing_run_and_evidence(st, ct, dpath, parsed["parity"]["record_id"], cid_pass, "r-pass", ours_val=1.0, ref_val=1.0)
            _add_passing_run_and_evidence(st, ct, dpath, parsed["parity"]["record_id"], cid_fail, "r-fail", ours_val=1.0, ref_val=5.0)
            gr = grade_parity_record(dpath, parity_store=st, catalog_dir=ct, as_of=AS_OF_FIXED, track_run=False)
            by_cid = {c["cell_id"]: c for c in gr.result["cells"]}
            assert by_cid[cid_pass]["verdict"] == "inconclusive", case_name
            assert by_cid[cid_fail]["verdict"] == "fail", case_name
            assert by_cid[cid_nr]["verdict"] == "not_run", case_name
            for cid in (cid_pass, cid_fail, cid_nr):
                assert "registry_unverified" in by_cid[cid]["flags"], (case_name, cid)

    def test_nc2_future_drift_ignored_upstream_moved_replay_and_amended_registry(self, tmp_path: Path) -> None:
        sub = tmp_path / "nc2"
        _init_repo(sub / "repo")
        store = sub / "store"
        cat = sub / "cat"
        init_catalog(cat)

        snap1, _ = seed_verified_registry(
            store,
            commits={"u": "a" * 40},
            drift_status="upstream_moved",
            drift_timestamp="2026-11-25T12:00:00+00:00",
            drift_run_id="drift-ok-1",
        )
        # Future drift run (> as_of) has drift(pinned); MUST be ignored at AS_OF_FIXED!
        save_drift_record(
            ParityStore(store),
            DriftRecord(
                drift_run_id="drift-future-bad",
                registry_id=snap1.registry_id,
                status="drift(pinned)",
                status_detail="drift(pinned)",
                timestamp="2026-12-02T00:00:00+00:00",
            ),
        )
        decl_path = _write_demo_decl(sub / "repo", record_id="nc2-rec-v1", registry_id=snap1.registry_id)
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id(tomllib.loads(decl_path.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(store, cat, decl_path, "nc2-rec-v1", cid, "r-1")

        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, as_of=AS_OF_FIXED, track_run=False)
        assert graded.result["cells"][0]["verdict"] == "pass"
        assert "registry_unverified" not in graded.result["cells"][0]["flags"]
        assert graded.result["grade_inputs"]["drift_run_id"] == "drift-ok-1"
        pinned_sha = graded.result["grade_inputs"]["drift_result_sha256"]
        assert isinstance(pinned_sha, str) and len(pinned_sha) == 64

        # Append a newer bad drift run BEFORE as_of AFTER grading; --verify must still replay drift-ok-1!
        save_drift_record(
            ParityStore(store),
            DriftRecord(
                drift_run_id="drift-later-bad",
                registry_id=snap1.registry_id,
                status="drift(pinned)",
                status_detail="drift(pinned)",
                timestamp="2026-12-01T11:00:00+00:00",
            ),
        )
        verified = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        assert verified.verified is True

        # Mutate the pinned drift record -> ParityVerifyError!
        drift_file = store / "drifts" / "drift-ok-1.json"
        orig_drift_bytes = drift_file.read_bytes()
        mutated = json.loads(orig_drift_bytes.decode("utf-8"))
        mutated["status"] = "pass"
        drift_file.write_text(json.dumps(mutated), encoding="utf-8")
        with pytest.raises(ParityVerifyError, match="drift_result_sha256"):
            grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True)
        drift_file.write_bytes(orig_drift_bytes)

        # Amend [registry].registry_id -> registration == "amended" + dual_display_result
        snap2, _ = seed_verified_registry(
            store,
            commits={"u": "b" * 40},
            knobs=[_make_knob("u__k1")],
            alias_map=[AliasEntry(ref="u__k1", targets=("k1",), equivalence="identical", note="ok")],
            drift_status="pass",
            drift_timestamp="2026-11-28T00:00:00+00:00",
            drift_run_id="drift-ok-2",
        )
        raw_v2 = decl_path.read_text(encoding="utf-8").replace(snap1.registry_id, snap2.registry_id)
        raw_v2 = raw_v2.replace("knob_setting = {}", "knob_setting = { k1 = true }")
        decl_path.write_text(raw_v2, encoding="utf-8")
        # Declare v2 AFTER r-1 (2026-11-30T12:00Z) so snap1 stays the registered declaration (§3.17.3).
        set_ledger_clock(datetime(2026, 11, 30, 18, 0, 0, tzinfo=UTC))
        declare_parity_record(decl_path, parity_store=store)
        cid2 = _cell_id(tomllib.loads(raw_v2))
        _add_passing_run_and_evidence(
            store, cat, decl_path, "nc2-rec-v1", cid2, "r-2", timestamp="2026-12-01T00:00:00+00:00"
        )

        g_amend = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, as_of=AS_OF_FIXED, track_run=False)
        assert g_amend.result["clauses"][0]["axes"]["registration"]["value"] == "amended"
        dual = g_amend.result["dual_display_result"]
        assert dual is not None
        # Registered declaration (snap1) had 0 knobs and latest drift <= AS_OF_FIXED was drift-later-bad (drift(pinned)),
        # while graded decl has 1 knob (snap2) and passes!
        assert dual["basis"] == "registered"
        assert dual["cell_counts"]["registry_knobs_non_excluded"] == 0
        assert dual["clauses"][0]["axes"]["result"]["value"] == "INCONCLUSIVE"
        assert g_amend.result["clauses"][0]["axes"]["result"]["value"] == "PASSES"
        assert g_amend.result["cell_counts"]["registry_knobs_non_excluded"] == 1
        assert g_amend.result["grade_inputs"]["first_drift_run_id"] == "drift-later-bad"
        assert grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, verify=True).verified is True
        _, rep_amend = build_parity_report(g_amend.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
        assert "amended" in rep_amend["badge"]["t1"]
        assert "as registered:" in rep_amend["badge"]["t1"]


class TestNC3AndNC4G09KnobCoverage:
    def test_nc3_unmapped_surface_knob_exclusion_and_extension_separation(self, tmp_path: Path) -> None:
        sub = tmp_path / "nc3"
        _init_repo(sub / "repo")
        store = sub / "store"
        cat = sub / "cat"
        init_catalog(cat)

        snap, _ = seed_verified_registry(
            store,
            knobs=[
                _make_knob("frustra__covered_k"),
                _make_knob("frustra__unmapped_k"),
                _make_knob("frustra__excluded_k"),
            ],
            alias_map=[
                AliasEntry(ref="frustra__covered_k", targets=("covered_k",), equivalence="identical", note="ok"),
                AliasEntry(
                    ref="frustra__excluded_k",
                    targets=(),
                    equivalence="exclusion",
                    reason="io_only",
                    note="io only",
                ),
                AliasEntry(
                    ref="__aminx_only__ext_k",
                    targets=("ext_k",),
                    equivalence="extension",
                    upstream=False,
                    note="extension",
                ),
            ],
            drift_timestamp="2026-11-30T00:00:00+00:00",
        )
        decl_path = _write_demo_decl(sub / "repo", record_id="nc3-rec-v1", registry_id=snap.registry_id)
        decl_path.write_text(
            decl_path.read_text(encoding="utf-8").replace("knob_setting = {}", "knob_setting = { covered_k = true }"),
            encoding="utf-8",
        )
        declare_parity_record(decl_path, parity_store=store)
        cid = _cell_id(tomllib.loads(decl_path.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(store, cat, decl_path, "nc3-rec-v1", cid, "r-1")

        graded = grade_parity_record(decl_path, parity_store=store, catalog_dir=cat, as_of=AS_OF_FIXED, track_run=False)
        cc = graded.result["cell_counts"]
        # Denominator = 2 (covered_k + unmapped_k); excluded_k and __aminx_only__ext_k excluded from denominator!
        assert cc["registry_knobs_non_excluded"] == 2
        assert cc["registry_knobs_covered"] == 1
        assert cc["unplanned_knobs"] == 1
        assert cc["registry_knobs_excluded"] == 1
        assert cc["registry_knobs_extension"] == 1
        _, rep = build_parity_report(graded.result_path, decl_path=decl_path, parity_store=store, catalog_dir=cat)
        assert "knobs 1/2" in rep["badge"]["t1"]
        assert "partial (1 knob uncovered)" in rep["badge"]["t0"]

    def test_nc4_inert_refused_black_box_and_frustrampnn_four_knobs(self, tmp_path: Path) -> None:
        # 1. inert and refused without ProvingRecord -> u = 2
        sub1 = tmp_path / "unproved"
        _init_repo(sub1 / "repo")
        st1 = sub1 / "store"
        cat1 = sub1 / "cat"
        init_catalog(cat1)
        snap1, _ = seed_verified_registry(
            st1,
            knobs=[_make_knob("u__k_sem"), _make_knob("u__k_inert"), _make_knob("u__k_ref")],
            alias_map=[
                AliasEntry(ref="u__k_sem", targets=("k_sem",), equivalence="identical", note="ok"),
                AliasEntry(ref="u__k_inert", targets=("k_inert",), equivalence="divergence", kind="inert", parity_test_ids=("t.py::test_knob_inert_k",), note="inert"),
                AliasEntry(ref="u__k_ref", targets=("k_ref",), equivalence="divergence", kind="refused", parity_test_ids=("t.py::test_refused_k",), note="refused"),
            ],
            drift_timestamp="2026-11-30T00:00:00+00:00",
        )
        d1 = _write_demo_decl(sub1 / "repo", record_id="nc4-unproved-v1", registry_id=snap1.registry_id)
        d1.write_text(
            d1.read_text(encoding="utf-8").replace("knob_setting = {}", "knob_setting = { k_sem = true }"),
            encoding="utf-8",
        )
        declare_parity_record(d1, parity_store=st1)
        cid1 = _cell_id(tomllib.loads(d1.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(st1, cat1, d1, "nc4-unproved-v1", cid1, "r-1")

        g_unproved = grade_parity_record(d1, parity_store=st1, catalog_dir=cat1, as_of=AS_OF_FIXED, track_run=False)
        assert g_unproved.result["cell_counts"]["unplanned_knobs"] == 2
        assert g_unproved.result["cell_counts"]["registry_knobs_covered"] == 1
        assert g_unproved.result["grade_inputs"]["proving_run_id"] is None

        # 2. Save ProvingRecord verifying both inert (proved_inert) and refused (refused_by_design)
        prec = ProvingRecord(
            proving_run_id="prove-1",
            registry_id=snap1.registry_id,
            alias_map_sha256=alias_map_sha256(snap1.alias_map),
            status="pass",
            rows=(
                ProvingEntryResult(
                    ref="u__k_inert",
                    kind="inert",
                    targets=("k_inert",),
                    parity_test_ids=("t.py::test_knob_inert_k",),
                    status="proved_inert",
                    passed_tests=("t.py::test_knob_inert_k",),
                ),
                ProvingEntryResult(
                    ref="u__k_ref",
                    kind="refused",
                    targets=("k_ref",),
                    parity_test_ids=("t.py::test_refused_k",),
                    status="refused_by_design",
                    passed_tests=("t.py::test_refused_k",),
                ),
            ),
            waivers=(
                RefusalWaiver(
                    ref="u__k_ref",
                    targets=("k_ref",),
                    cell_selector="k_ref",
                    reason_code="refused_by_design",
                    label="refused by design",
                    reason_text="unsupported",
                ),
            ),
            not_covered=(),
            timestamp="2026-11-30T12:00:00+00:00",
        )
        save_proving_record(ParityStore(st1), prec)
        g_proved = grade_parity_record(d1, parity_store=st1, catalog_dir=cat1, as_of=AS_OF_FIXED, track_run=False)
        assert g_proved.result["cell_counts"]["registry_knobs_covered"] == 3
        assert g_proved.result["cell_counts"]["unplanned_knobs"] == 0
        assert g_proved.result["cell_counts"]["waived"] == 1
        assert g_proved.result["grade_inputs"]["proving_run_id"] == "prove-1"
        assert grade_parity_record(d1, parity_store=st1, catalog_dir=cat1, verify=True).verified is True

        # 3. Black-box not_exposed cell -> cell verdict not_covered + flag not_exposed; u stays 0
        sub_bb = tmp_path / "black_box"
        _init_repo(sub_bb / "repo")
        st_bb = sub_bb / "store"
        cat_bb = sub_bb / "cat"
        init_catalog(cat_bb)
        snap_bb, _ = seed_verified_registry(
            st_bb,
            knobs=[_make_knob("u__k_main"), _make_knob("u__k_hidden")],
            alias_map=[
                AliasEntry(ref="u__k_main", targets=("k_main",), equivalence="identical", note="ok"),
                AliasEntry(ref="u__k_hidden", targets=("k_hidden",), equivalence="identical", note="hidden"),
            ],
            drift_timestamp="2026-11-30T00:00:00+00:00",
        )
        d_bb = _write_demo_decl(
            sub_bb / "repo",
            record_id="nc4-bb-v1",
            registry_id=snap_bb.registry_id,
            extra_toml=(
                '[[cell_plan]]\nuse_id = "score-main"\ncomponent_id = "model"\n'
                'knob_setting = { k_hidden = true }\naxis_value = { input = "example" }\n'
                'data_tier = "toy"\npairing = "fixture"\npooling_rule = "all_runs"\n'
                'tolerance_id = "f32-owner"\nnot_exposed = true\n'
            ),
        )
        d_bb.write_text(
            d_bb.read_text(encoding="utf-8")
            .replace('instrumentation = "instrumented"', 'instrumentation = "black_box"')
            .replace("knob_setting = {}", "knob_setting = { k_main = true }"),
            encoding="utf-8",
        )
        declare_parity_record(d_bb, parity_store=st_bb)
        parsed_bb = tomllib.loads(d_bb.read_text(encoding="utf-8"))
        _add_passing_run_and_evidence(st_bb, cat_bb, d_bb, "nc4-bb-v1", _cell_id(parsed_bb, 0), "r-bb-1")
        g_bb = grade_parity_record(d_bb, parity_store=st_bb, catalog_dir=cat_bb, as_of=AS_OF_FIXED, track_run=False)
        bb_cells = {c["cell_id"]: c for c in g_bb.result["cells"]}
        hidden_cell = bb_cells[_cell_id(parsed_bb, 1)]
        assert hidden_cell["verdict"] == "not_covered"
        assert "not_exposed" in hidden_cell["flags"]
        assert g_bb.result["cell_counts"]["unplanned_knobs"] == 0
        assert g_bb.result["cell_counts"]["not_covered"] == 1

        # 4. FrustraMPNN 4-knob fixture -> knobs 1/4 + waived (3)
        sub_f = tmp_path / "frustra"
        _init_repo(sub_f / "repo")
        st_f = sub_f / "store"
        cat_f = sub_f / "cat"
        init_catalog(cat_f)
        exclusions = [
            AliasEntry(ref=f"frustra_cli__excl_{i}", targets=(), equivalence="exclusion", reason="io_only", note="io")
            for i in range(12)
        ]
        frustra_knobs = [
            _make_knob("frustra_model__subtract_mut"),
            _make_knob("frustra_cli__checkpoint"),
            _make_knob("frustra_cli__chains"),
            _make_knob("frustra_cli__positions"),
            *[_make_knob(f"frustra_cli__excl_{i}") for i in range(12)],
        ]
        frustra_aliases = [
            AliasEntry(ref="frustra_model__subtract_mut", targets=("subtract_mut",), equivalence="identical", note="ok"),
            AliasEntry(ref="frustra_cli__checkpoint", targets=("checkpoint",), equivalence="identical", note="waived"),
            AliasEntry(ref="frustra_cli__chains", targets=("chains",), equivalence="identical", note="waived"),
            AliasEntry(ref="frustra_cli__positions", targets=("positions",), equivalence="identical", note="waived"),
            *exclusions,
            AliasEntry(ref="__aminx_only__frustra_dtype", targets=("dtype",), equivalence="extension", upstream=False, note="ext"),
        ]
        snap_f, _ = seed_verified_registry(
            st_f,
            knobs=frustra_knobs,
            alias_map=frustra_aliases,
            family="frustra",
            drift_timestamp="2026-11-30T00:00:00+00:00",
        )
        for jid in ("jdg_a100000000000001", "jdg_a100000000000002", "jdg_a100000000000003"):
            _seed_waiver_judgement(st_f, jid)
        waivers_toml = (
            '[[waiver]]\ncell_selector = "knob:frustra_cli__checkpoint"\nreason_code = "out_of_scope"\n'
            'reason_text = "canonical checkpoint only"\njudgement_id = "jdg_a100000000000001"\n\n'
            '[[waiver]]\ncell_selector = "knob:frustra_cli__chains"\nreason_code = "out_of_scope"\n'
            'reason_text = "single chain 1ubq only"\njudgement_id = "jdg_a100000000000002"\n\n'
            '[[waiver]]\ncell_selector = "knob:frustra_cli__positions"\nreason_code = "out_of_scope"\n'
            'reason_text = "all positions only"\njudgement_id = "jdg_a100000000000003"\n'
        )
        df = _write_demo_decl(sub_f / "repo", record_id="aminx-frustra-test-v1", registry_id=snap_f.registry_id, extra_toml=waivers_toml)
        df.write_text(
            df.read_text(encoding="utf-8").replace("knob_setting = {}", "knob_setting = { subtract_mut = false }"),
            encoding="utf-8",
        )
        declare_parity_record(df, parity_store=st_f)
        cid_f = _cell_id(tomllib.loads(df.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(st_f, cat_f, df, "aminx-frustra-test-v1", cid_f, "r-f-1")
        gf = grade_parity_record(df, parity_store=st_f, catalog_dir=cat_f, as_of=AS_OF_FIXED, track_run=False)
        assert gf.result["cell_counts"]["registry_knobs_non_excluded"] == 4
        assert gf.result["cell_counts"]["registry_knobs_covered"] == 1
        assert gf.result["cell_counts"]["unplanned_knobs"] == 0
        assert gf.result["cell_counts"]["waived"] == 3
        assert gf.result["cell_counts"]["registry_knobs_excluded"] == 12
        assert gf.result["cell_counts"]["registry_knobs_extension"] == 1
        _, rep_f = build_parity_report(gf.result_path, decl_path=df, parity_store=st_f, catalog_dir=cat_f)
        assert "knobs 1/4" in rep_f["badge"]["t1"]
        assert "waived (3)" in rep_f["badge"]["t1"]
        assert "PROVISIONAL" not in rep_f["badge"]["t1"]
        assert "0 not active" in rep_f["badge"]["t1"]


class TestNC5G19TierBounds:
    def _setup_prod_case(
        self,
        tmp_path: Path,
        name: str,
        *,
        axes: tuple[AxisEntry, ...],
        manifest_shapes: list[dict[str, int] | None],
        corpus_sha: str | None = None,
    ) -> dict[str, Any]:
        sub = tmp_path / name
        _init_repo(sub / "repo")
        st = sub / "store"
        ct = sub / "cat"
        init_catalog(ct)
        snap, _ = seed_verified_registry(
            st,
            axes=axes,
            drift_timestamp="2026-11-30T00:00:00+00:00",
        )
        assump_toml = (
            '[[assumption]]\nid = "a1"\ntext = "bounded length"\n'
            'load_bearing = false\nstatus = "probed"\nevidence = "checked"\n'
        )
        dpath = _write_demo_decl(
            sub / "repo",
            record_id=f"nc5-{name.replace('_', '-')}-v1",
            registry_id=snap.registry_id,
            extra_toml=assump_toml,
        )
        txt = (
            dpath.read_text(encoding="utf-8")
            .replace('data_tier = "toy"', 'data_tier = "production_shape"')
            .replace('badge_min_tier = "toy"', 'badge_min_tier = "production_shape"')
        )
        if corpus_sha is not None:
            txt = txt.replace('pooling_rule = "all_runs"', f'pooling_rule = "all_runs"\ncorpus_sha256 = "{corpus_sha}"')
        dpath.write_text(txt, encoding="utf-8")
        declare_parity_record(dpath, parity_store=st)
        parsed = tomllib.loads(txt)
        cid = _cell_id(parsed)
        for idx, shapes in enumerate(manifest_shapes):
            _add_passing_run_and_evidence(
                st,
                ct,
                dpath,
                parsed["parity"]["record_id"],
                cid,
                f"r-{idx}",
                input_shapes=shapes,
            )
        return grade_parity_record(dpath, parity_store=st, catalog_dir=ct, as_of=AS_OF_FIXED, track_run=False).result

    def test_nc5_production_shape_fail_closed_and_pass(self, tmp_path: Path) -> None:
        prod_axis = AxisEntry(
            name="input",
            kind="sequence_length",
            tier="production_shape",
            values=("example",),
            bounds=AxisBounds(shapes={"n_res": (128, 512)}, batch_sizes=(1, 4), dataset_sha256="a" * 64),
        )
        # 1. Missing AxisEntry/AxisBounds in registry -> fail + tier_shortfall
        res_no_axes = self._setup_prod_case(tmp_path, "no_axes", axes=(), manifest_shapes=[{"n_res": 256, "batch_size": 1}])
        assert res_no_axes["cells"][0]["verdict"] == "fail"
        assert "tier_shortfall" in res_no_axes["cells"][0]["flags"]

        # 2. Toy shapes below min bound -> fail + tier_shortfall
        res_toy = self._setup_prod_case(tmp_path, "toy_shapes", axes=(prod_axis,), manifest_shapes=[{"n_res": 32, "batch_size": 1}])
        assert res_toy["cells"][0]["verdict"] == "fail"
        assert "tier_shortfall" in res_toy["cells"][0]["flags"]

        # 3. Pooled manifests: first missing input_shapes, latest valid -> MUST fail closed!
        res_pooled_miss = self._setup_prod_case(
            tmp_path,
            "pooled_miss",
            axes=(prod_axis,),
            manifest_shapes=[None, {"n_res": 256, "batch_size": 1}],
        )
        assert res_pooled_miss["cells"][0]["verdict"] == "fail"
        assert "tier_shortfall" in res_pooled_miss["cells"][0]["flags"]

        # 4. dataset_sha256 mismatch -> fail + tier_shortfall
        bad_ds_axis = AxisEntry(
            name="input",
            kind="sequence_length",
            tier="production_shape",
            bounds=AxisBounds(shapes={"n_res": (128, 512)}, dataset_sha256="f" * 64),
        )
        res_sha_mm = self._setup_prod_case(
            tmp_path,
            "sha_mm",
            axes=(bad_ds_axis,),
            manifest_shapes=[{"n_res": 256}],
        )
        assert res_sha_mm["cells"][0]["verdict"] == "fail"
        assert "tier_shortfall" in res_sha_mm["cells"][0]["flags"]

        # 5. All pooled manifests valid -> pass!
        res_ok = self._setup_prod_case(
            tmp_path,
            "all_ok",
            axes=(prod_axis,),
            manifest_shapes=[{"n_res": 128, "batch_size": 1}, {"n_res": 512, "batch_size": 4}],
        )
        assert res_ok["cells"][0]["verdict"] == "pass"
        assert "tier_shortfall" not in res_ok["cells"][0]["flags"]


class TestNC6AxesWaiverDedup:
    def test_nc6_waived_cell_plus_knob_waivers_plus_refused_dedup(self) -> None:
        decl = tomllib.loads(render_test_declaration("nc6-v1", impl_name="aminx"))
        cid_waived = "0" * 16
        cid_pass = "1" * 16
        cells = [
            {
                "cell_id": cid_waived,
                "component_id": "model",
                "use_id": "score-main",
                "knob_setting": {"k_cell": True},
                "axis_value": {"input": "ex"},
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "waived",
                "overlays": [],
                "exploratory": False,
            },
            {
                "cell_id": cid_pass,
                "component_id": "model",
                "use_id": "score-main",
                "knob_setting": {"k_ok": True},
                "axis_value": {"input": "ex"},
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "pass",
                "overlays": [],
                "exploratory": False,
            },
        ]
        # Explicit [[waiver]] matches waived cell + 2 knob waivers -> 3 explicit waivers
        decl["waiver"] = [
            {
                "cell_selector": f"cell:{cid_waived}",
                "reason_code": "out_of_scope",
                "reason_text": "cell waived",
                "judgement_id": "jdg_1",
            },
            {
                "cell_selector": "knob:k1",
                "reason_code": "out_of_scope",
                "reason_text": "k1 waived",
                "judgement_id": "jdg_2",
            },
            {
                "cell_selector": "knob:k2",
                "reason_code": "out_of_scope",
                "reason_text": "k2 waived",
                "judgement_id": "jdg_3",
            },
        ]
        refused_w = [
            {"ref": "u__k3", "targets": ["k3"], "cell_selector": "k3", "reason_code": "refused_by_design"}
        ]
        _cl, _g, counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=ACTIVE_G_CODES,
            refused_waivers=refused_w,
        )
        assert counts["waived"] == 4

        # Adding an explicit [[waiver]] targeting k3 (same knob as refused_by_design) must NOT double-count!
        decl["waiver"].append(
            {
                "cell_selector": "knob:k3",
                "reason_code": "refused_by_design",
                "reason_text": "also declared",
                "judgement_id": "jdg_4",
            }
        )
        _cl2, _g2, counts2 = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=ACTIVE_G_CODES,
            refused_waivers=refused_w,
        )
        assert counts2["waived"] == 4


class TestNC7BadgeRegistryUnverified:
    def test_nc7_validate_badge_enforces_registry_unverified_presence_and_order(self) -> None:
        decl = tomllib.loads(render_test_declaration("nc7-v1", impl_name="aminx"))
        cells = [
            {
                "cell_id": "a" * 16,
                "data_tier": "toy",
                "pairing": "fixture",
                "declared_kind": "within_tolerance",
                "verdict": "inconclusive",
                "overlays": [],
                "flags": ["registry_unverified"],
                "exploratory": False,
            }
        ]
        clauses, gates, counts = compute_axes_and_clauses(
            declaration=decl,
            cells=cells,
            active_g_codes=ACTIVE_G_CODES,
            knobs_uncovered=0,
            knobs_non_excluded=1,
            knobs_covered=1,
        )
        body = {
            "standard_version": "1.0.0",
            "parity_metadata": {
                "layer_under_test": "model",
                "badge_min_tier": "toy",
                "instrumentation": "instrumented",
                "mode": "confirmatory",
                "has_owner_stated_tolerance": True,
                "weights_attested_only": True,
                "weights_status": "attested_only_source_deleted",
                "registry_unverified": True,
                "control": False,
            },
            "tool": {"name": "aminx", "revision": "1234567890ab" + "0" * 28, "third_party": False},
            "references": decl["reference"],
            "cells": cells,
            "cell_counts": counts,
            "clauses": clauses,
            "gates": gates,
            "dual_display_result": None,
            "amendments": [],
        }
        h2 = "b" * 64
        t1 = render_t1(body, h2)
        h1 = hashlib.sha256(t1.encode("utf-8")).hexdigest()
        t0 = render_t0(body, h1)
        assert validate_badge(t0, t1, body) == []
        assert "registry unverified" in t1.split(" · ")
        assert "registry unverified" not in t0.split(" · ")
        segs = t1.split(" · ")
        assert segs.index("owner-stated tolerance") < segs.index("registry unverified") < segs.index("weights attested-only")

        # 1. T1 missing 'registry unverified' when unverified -> fails
        t1_missing = t1.replace(" · registry unverified", "")
        assert any("T1 missing 'registry unverified'" in e for e in validate_badge(t0, t1_missing, body))

        # 2. T1 out of §9.3.4 order (placed before owner-stated tolerance) -> fails
        t1_oob = t1.replace("owner-stated tolerance · registry unverified", "registry unverified · owner-stated tolerance")
        assert any("must appear after 'owner-stated tolerance'" in e for e in validate_badge(t0, t1_oob, body))

        # 3. T1 out of §9.3.4 order (placed after weights attested-only) -> fails
        t1_oob2 = t1.replace("registry unverified · weights attested-only", "weights attested-only · registry unverified")
        assert any("must appear before 'weights attested-only'" in e for e in validate_badge(t0, t1_oob2, body))

        # 4. Leaked to T0 -> fails
        t0_leak = t0.replace(" · self-reported", " · registry unverified · self-reported")
        assert any("T0 must not contain 'registry unverified'" in e for e in validate_badge(t0_leak, t1, body))


class TestNC8EvidenceInputShapesStdlib:
    def test_nc8_input_shapes_stdlib_roundtrip_legacy_and_rejections(self, tmp_path: Path) -> None:
        src_dir = Path(__file__).resolve().parent.parent / "src"
        # AST check: evidence.py imports zero numpy/jax/torch
        ev_tree = ast.parse((src_dir / "bathos" / "parity" / "evidence.py").read_text(encoding="utf-8"))
        for node in ast.walk(ev_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in {"numpy", "jax", "torch"}
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in {"numpy", "jax", "torch"}

        # Fresh subprocess blocking numpy/jax/torch writes top-level and per_input input_shapes
        store_dir = tmp_path / "store"
        script = f"""
import sys
from pathlib import Path

class BlockML:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in ("numpy", "jax", "torch"):
            raise ImportError("blocked in stdlib test")
        return None

sys.meta_path.insert(0, BlockML())
sys.path.insert(0, {str(src_dir)!r})

from bathos.parity.compared_call import compared_call
from bathos.parity.evidence import write_cell_evidence
from bathos.parity.npy_stdlib import RawArray

arr = RawArray.from_sequence([1.0, 2.0], dtype="<f4")
with compared_call(side="ours", frameworks=["none"]) as cc:
    cc.call(lambda x: x, 0)

write_cell_evidence(
    store=Path({str(store_dir)!r}),
    record_id="nc8-rec",
    cell_id="c1",
    run_id="r1",
    ours_arrays={{"scores": arr}},
    input_sha256={{"ours": ["a" * 64], "reference": ["b" * 64]}},
    compared_calls=cc.records,
    input_shapes={{"n_residues": 76, "batch_size": 1}},
)
write_cell_evidence(
    store=Path({str(store_dir)!r}),
    record_id="nc8-rec",
    cell_id="c2",
    run_id="r2",
    per_input={{
        "a" * 64: {{
            "ours": {{"status": "accepted", "arrays": {{"scores": arr}}}},
            "input_shapes": {{"n_residues": 128, "batch_size": 2}},
        }}
    }},
    input_sha256={{"ours": ["a" * 64], "reference": ["b" * 64]}},
    compared_calls=cc.records,
)
"""
        subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True)
        store = ParityStore(store_dir)
        loaded = load_cell_evidence_for_record(store, "nc8-rec")
        assert len(loaded) == 2
        ce_schema = json.loads(
            importlib.resources.files("bathos").joinpath("schemas", "cell_evidence.v1.json").read_text(encoding="utf-8")
        )
        m1, m2 = loaded[0], loaded[1]
        assert m1["input_shapes"] == {"batch_size": 1, "n_residues": 76}
        assert m2["per_input"]["a" * 64]["input_shapes"] == {"batch_size": 2, "n_residues": 128}
        for m in (m1, m2):
            body = {k: v for k, v in m.items() if k != "manifest_sha256"}
            assert validate_cell_evidence(body, store=store) == []
            jsonschema.validate(instance=body, schema=ce_schema)

        # Reject invalid input_shapes: bool, negative, empty dict, empty dim name
        for bad_shapes in (
            {"n_res": True},
            {"n_res": -1},
            {},
            {"": 10},
        ):
            with pytest.raises(CellEvidenceError):
                write_cell_evidence(
                    store=store,
                    record_id="nc8-bad",
                    cell_id="c1",
                    run_id="r1",
                    ours_arrays={"scores": np.array([1.0], dtype=np.float32)},
                    input_sha256={"ours": ["a" * 64], "reference": ["b" * 64]},
                    compared_calls=both_sides(),
                    input_shapes=bad_shapes,  # type: ignore[arg-type]
                )
            bad_manifest = json.loads(json.dumps({k: v for k, v in m1.items() if k != "manifest_sha256"}))
            bad_manifest["input_shapes"] = bad_shapes
            assert validate_cell_evidence(bad_manifest, store=store)
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(instance=bad_manifest, schema=ce_schema)


class TestPortableWP05eRoundTrip:
    def test_portable_export_import_with_registry_drift_and_proving_in_clean_store(self, tmp_path: Path) -> None:
        sub = tmp_path / "port"
        _init_repo(sub / "repo")
        store = sub / "store"
        cat = sub / "cat"
        init_catalog(cat)

        snap, _ = seed_verified_registry(
            store,
            knobs=[_make_knob("u__k1"), _make_knob("u__k_inert")],
            alias_map=[
                AliasEntry(ref="u__k1", targets=("k1",), equivalence="identical", note="ok"),
                AliasEntry(ref="u__k_inert", targets=("k_inert",), equivalence="divergence", kind="inert", parity_test_ids=("t.py::test_knob_inert_k",), note="inert"),
            ],
            drift_timestamp="2026-11-30T00:00:00+00:00",
            drift_run_id="drift-port-1",
        )
        save_proving_record(
            ParityStore(store),
            ProvingRecord(
                proving_run_id="prove-port-1",
                registry_id=snap.registry_id,
                alias_map_sha256=alias_map_sha256(snap.alias_map),
                status="pass",
                rows=(
                    ProvingEntryResult(
                        ref="u__k_inert",
                        kind="inert",
                        targets=("k_inert",),
                        parity_test_ids=("t.py::test_knob_inert_k",),
                        status="proved_inert",
                        passed_tests=("t.py::test_knob_inert_k",),
                    ),
                ),
                waivers=(),
                not_covered=(),
                timestamp="2026-11-30T01:00:00+00:00",
            ),
        )
        dpath = _write_demo_decl(sub / "repo", record_id="port-wp05e-v1", registry_id=snap.registry_id)
        dpath.write_text(
            dpath.read_text(encoding="utf-8").replace("knob_setting = {}", "knob_setting = { k1 = true }"),
            encoding="utf-8",
        )
        declare_parity_record(dpath, parity_store=store)
        cid = _cell_id(tomllib.loads(dpath.read_text(encoding="utf-8")))
        _add_passing_run_and_evidence(store, cat, dpath, "port-wp05e-v1", cid, "r-port-1")

        graded = grade_parity_record(dpath, parity_store=store, catalog_dir=cat, as_of=AS_OF_FIXED, track_run=False)
        rep_path, rep = build_parity_report(graded.result_path, decl_path=dpath, parity_store=store, catalog_dir=cat)

        tar_path = tmp_path / "portable.tar"
        exp = export_portable_record(rep_path, tar_path, result_path=graded.result_path, decl_path=dpath, parity_store=store, catalog_dir=cat)
        assert exp["bundle_sha256"] == rep["bundle_sha256"]

        clean_store = tmp_path / "clean_store"
        imp = import_portable_record(tar_path, parity_store=clean_store)
        assert imp["verified"] is True
        assert imp["bundle_sha256"] == rep["bundle_sha256"]
        assert "knobs 2/2" in imp["t1"]
        assert "registry unverified" not in imp["t1"]
